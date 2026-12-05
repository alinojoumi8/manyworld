"""Read-only Narrative Director and Daily Unsealing Dossier builder for AgentsCity seasons.

Strictly post-tick and read-only:
- Performs zero writes to any canonical simulation table (opens file paths with SQLite
  ``mode=ro`` and wraps live connections in a SELECT-only adapter).
- Preserves bit-identical replay hashes and never influences in-world agent observations.
- Enforces ``CommunicationPolicy`` lag-based unsealing on every private message and causal
  node so sealed message bodies never leak prior to ``unseal_lag_ticks``.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
from html import escape
import json
import math
from pathlib import Path
import re
import sqlite3
from typing import Any

from causal import CausalLinkService
from communications.policy import AccessBasis, CommunicationPolicy, MessageField, Principal
from communications.projections import public_communication_summary
from engine.ledger import SYS_COMPUTE, SYS_EDUCATION
from engine.store import load_json
from research.hashing import canonical_hashes

DOSSIER_SCHEMA = "manyworld-daily-dossier-v1"
SEASON_BROADCAST_SCHEMA = "manyworld-season-broadcast-v1"

SALIENT_EVENT_KINDS: frozenset[str] = frozenset({
    "bank_failure",
    "bank_distress",
    "bank_run",
    "depositor_haircut",
    "bankruptcy",
    "firm_bankrupt",
    "firm_founded",
    "merger",
    "acquisition",
    "permit_denied",
    "permit_approved",
    "business_permit_approved",
    "compute_downgrade",
    "compute_upgrade",
    "compute_plan_purchased",
    "legislation_enacted",
    "bill_enacted",
    "election_result",
    "policy_rate_changed",
    "shock",
    "rumor",
})

_SAFE_EVENT_PAYLOAD_KEYS: frozenset[str] = frozenset({
    "bank_id",
    "firm_id",
    "agent_id",
    "amount_cents",
    "currency_code",
    "tier",
    "previous_tier",
    "new_tier",
    "sector",
    "status",
    "reason",
    "label",
    "kind",
    "tick",
    "qty",
    "price_cents",
    "rate_bps",
    "reserve_ratio",
})

_PUBLIC_MACRO_METRIC_KEYS: tuple[str, ...] = (
    "gdp",
    "nominal_gdp",
    "inflation",
    "cpi",
    "unemployment_rate",
    "unemployment",
    "money_supply",
    "policy_rate",
    "avg_wage",
    "bank_reserve_ratio",
    "gini",
)


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


_SQL_WRITE_KEYWORD_RE = re.compile(
    r"\b(?:INSERT|UPDATE|DELETE|REPLACE|DROP|ALTER|CREATE|ATTACH|DETACH|VACUUM|REINDEX|SAVEPOINT|RELEASE|ROLLBACK|COMMIT|BEGIN)\b",
    re.IGNORECASE,
)


def _assert_read_only_sql(sql: str) -> None:
    stripped = sql.strip()
    if ";" in stripped.rstrip(";"):
        raise PermissionError(f"NarrativeDirector refused multi-statement SQL: {stripped[:40]!r}")
    upper = stripped[:18].upper()
    if upper.startswith("PRAGMA TABLE_INFO") or upper.startswith("PRAGMA QUERY_ONLY"):
        return
    if not (
        upper.startswith("SELECT ")
        or upper.startswith("SELECT\n")
        or upper.startswith("WITH ")
        or upper.startswith("WITH\n")
    ):
        raise PermissionError(f"NarrativeDirector refused non-read-only SQL: {stripped[:40]!r}")
    if _SQL_WRITE_KEYWORD_RE.search(stripped):
        raise PermissionError(f"NarrativeDirector refused write-capable SQL: {stripped[:40]!r}")


class _ReadOnlyStore:
    """SELECT-only Store-compatible adapter guaranteeing zero simulation writes."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        *,
        owns_connection: bool = False,
        in_read_tx: bool = False,
    ) -> None:
        self.conn = conn
        self._owns_connection = owns_connection
        self._in_read_tx = in_read_tx

    def close(self) -> None:
        if self._owns_connection:
            try:
                if self._in_read_tx:
                    self.conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            self.conn.close()

    def query(self, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        _assert_read_only_sql(sql)
        cur = self.conn.execute(sql, params)
        return cur.fetchall()

    def query_one(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Row | None:
        _assert_read_only_sql(sql)
        cur = self.conn.execute(sql, params)
        return cur.fetchone()

    def scalar(self, sql: str, params: tuple[Any, ...] = (), default: Any = None) -> Any:
        row = self.query_one(sql, params)
        if row is None or row[0] is None:
            return default
        return row[0]

    def get_meta(self) -> sqlite3.Row | None:
        return self.query_one("SELECT * FROM run_meta WHERE id=1")

    @property
    def tick(self) -> int:
        return int(self.scalar("SELECT tick FROM run_meta WHERE id=1", default=0) or 0)

    def execute(self, *_args: Any, **_kwargs: Any) -> Any:
        raise PermissionError("NarrativeDirector is strictly read-only")

    def commit(self) -> None:
        raise PermissionError("NarrativeDirector is strictly read-only")


def _open_dedicated_ro_file(path: Path) -> _ReadOnlyStore:
    resolved = path.resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"Simulation database does not exist: {resolved}")
    conn = sqlite3.connect(f"{resolved.as_uri()}?mode=ro", uri=True, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA query_only = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("BEGIN DEFERRED")
    except BaseException:
        conn.close()
        raise
    return _ReadOnlyStore(conn, owns_connection=True, in_read_tx=True)


def _connection_main_db_path(conn: sqlite3.Connection) -> Path | None:
    """Return SQLite's actual opened main database file path (immune to os.chdir)."""
    try:
        for row in conn.execute("PRAGMA database_list").fetchall():
            name = row[1] if not isinstance(row, sqlite3.Row) else row["name"]
            file_path = row[2] if not isinstance(row, sqlite3.Row) else row["file"]
            if name == "main":
                if file_path:
                    candidate = Path(str(file_path))
                    if candidate.is_file():
                        return candidate
                return None
    except sqlite3.Error:
        return None
    return None


def _open_read_only(database: Any) -> tuple[_ReadOnlyStore, bool]:
    if isinstance(database, _ReadOnlyStore):
        return database, False
    if isinstance(database, (str, Path)):
        return _open_dedicated_ro_file(Path(database)), True
    raw_conn = getattr(database, "conn", database)
    if isinstance(raw_conn, sqlite3.Connection):
        actual_path = _connection_main_db_path(raw_conn)
        if actual_path is not None:
            return _open_dedicated_ro_file(actual_path), True
    else:
        db_path = getattr(database, "path", None)
        if db_path is None:
            db_path = getattr(database, "db_path", None)
        if isinstance(db_path, (str, Path)) and str(db_path) != ":memory:":
            candidate = Path(db_path)
            if candidate.is_file():
                return _open_dedicated_ro_file(candidate), True
    if not isinstance(raw_conn, sqlite3.Connection):
        raise TypeError("database must be a database path, Store, or sqlite3.Connection")
    if raw_conn.row_factory is None:
        raw_conn.row_factory = sqlite3.Row
    return _ReadOnlyStore(raw_conn, owns_connection=False), False


def _table_exists(store: _ReadOnlyStore, name: str) -> bool:
    return (
        store.query_one(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
        )
        is not None
    )


def _table_columns(store: _ReadOnlyStore, name: str) -> set[str]:
    if not _table_exists(store, name):
        return set()
    return {str(row["name"]) for row in store.query(f"PRAGMA table_info({name})")}


def _resolved_unseal_lag(
    config: dict[str, Any],
    override: int | None,
    *,
    store: Any = None,
    as_of_tick: int | None = None,
) -> int | None:
    if override is not None:
        lag = int(override)
        return lag if lag >= 1 else None
    if store is not None and as_of_tick is not None:
        from engine.packs.constitutional_rules import effective_unseal_lag_as_of

        return effective_unseal_lag_as_of(store, config, int(as_of_tick))
    raw = (config.get("communications") or {}).get("unseal_lag_ticks")
    if raw is None:
        return None
    try:
        lag = int(raw)
    except (TypeError, ValueError):
        return None
    return lag if lag >= 1 else None


def _safe_event_payload(raw_json: Any) -> dict[str, Any]:
    parsed = load_json(raw_json, {})
    if not isinstance(parsed, dict):
        return {}
    clean: dict[str, Any] = {}
    for key, value in parsed.items():
        if str(key) in _SAFE_EVENT_PAYLOAD_KEYS and isinstance(
            value, (str, int, float, bool, type(None))
        ):
            clean[str(key)] = value
    return clean


def _ledger_reconciles(store: _ReadOnlyStore) -> bool:
    sums = store.query(
        "SELECT currency_code, COALESCE(SUM(balance_cents), 0) FROM accounts GROUP BY currency_code"
    )
    if any(int(row[1] or 0) != 0 for row in sums):
        return False
    drift = store.query_one(
        "SELECT a.id FROM accounts a "
        "LEFT JOIN (SELECT account_id, COALESCE(SUM(delta_cents), 0) AS s "
        "           FROM ledger_entries GROUP BY account_id) e ON e.account_id = a.id "
        "WHERE a.balance_cents != COALESCE(e.s, 0) LIMIT 1"
    )
    return drift is None


def _txn_flow_cents(store: _ReadOnlyStore, txn_id: int) -> tuple[int, str]:
    row = store.query_one(
        "SELECT currency_code FROM transactions WHERE id=?", (int(txn_id),)
    )
    currency = str(row["currency_code"] or "USD").upper() if row is not None else "USD"
    non_reserve = int(
        store.scalar(
            "SELECT COALESCE(SUM(CASE WHEN le.delta_cents > 0 THEN le.delta_cents ELSE 0 END), 0) "
            "FROM ledger_entries le JOIN accounts a ON a.id=le.account_id "
            "WHERE le.txn_id=? AND NOT (a.owner_type='bank' AND a.kind='reserve')",
            (int(txn_id),),
            default=0,
        )
        or 0
    )
    if non_reserve > 0:
        return non_reserve, currency
    full = int(
        store.scalar(
            "SELECT COALESCE(SUM(CASE WHEN delta_cents > 0 THEN delta_cents ELSE 0 END), 0) "
            "FROM ledger_entries WHERE txn_id=?",
            (int(txn_id),),
            default=0,
        )
        or 0
    )
    return full, currency


def _message_for_memory(store: _ReadOnlyStore, memory_id: int) -> int | None:
    if not _table_exists(store, "comm_deliveries"):
        return None
    value = store.scalar(
        "SELECT message_id FROM comm_deliveries WHERE memory_id=?",
        (int(memory_id),),
        default=None,
    )
    return int(value) if value is not None else None


def _node_allowed(
    store: _ReadOnlyStore,
    policy: CommunicationPolicy,
    principal: Principal,
    node: dict[str, Any],
    as_of_tick: int,
) -> bool:
    kind = str(node["kind"])
    obj_id = int(node["id"])
    if kind == "message":
        return bool(
            policy.can_read_field(principal, obj_id, MessageField.EXISTENCE, as_of_tick).allowed
        )
    if kind == "memory":
        msg_id = _message_for_memory(store, obj_id)
        if msg_id is not None:
            return bool(
                policy.can_read_field(principal, msg_id, MessageField.EXISTENCE, as_of_tick).allowed
            )
    return True


def _causal_impact_summary(
    store: _ReadOnlyStore,
    policy: CommunicationPolicy,
    principal: Principal,
    root_kind: str,
    root_id: int,
    *,
    as_of_tick: int,
    depth: int = 4,
) -> dict[str, Any]:
    """Compute policy-filtered causal receipt metrics and steps for one root entity."""
    if not _table_exists(store, "causal_links"):
        return {
            "max_depth": 0,
            "node_count": 1,
            "edge_count": 0,
            "ledger_flow_cents": 0,
            "ledger_totals_by_currency": {},
            "belief_delta_sum": 0.0,
            "institutional_events": [],
            "authority_labels": [],
            "event_ids": [int(root_id)] if root_kind == "event" else [],
            "txn_ids": [],
            "chain_steps": [],
            "truncated": False,
        }

    raw = CausalLinkService(store).neighborhood(root_kind, int(root_id), depth=int(depth))
    cutoff = int(as_of_tick)
    immutable_ticks: dict[tuple[str, str], int] = {}
    for row in raw["edges"]:
        created = row.get("created_tick")
        if created is not None and int(created) > cutoff:
            continue
        for prefix in ("source", "target"):
            tk = row.get(f"{prefix}_tick")
            if tk is None:
                continue
            key = (str(row[f"{prefix}_kind"]), str(row[f"{prefix}_id"]))
            tk_int = int(tk)
            if key not in immutable_ticks or tk_int < immutable_ticks[key]:
                immutable_ticks[key] = tk_int

    allowed_nodes: dict[tuple[str, str], dict[str, Any]] = {}
    for node in raw["nodes"]:
        key = (str(node["kind"]), str(node["id"]))
        eff_tick = immutable_ticks.get(key, int(node["tick"]))
        if eff_tick > cutoff:
            continue
        if not _node_allowed(store, policy, principal, node, cutoff):
            continue
        allowed_nodes[key] = {**node, "tick": eff_tick}

    root_key = (str(root_kind), str(int(root_id)))
    time_edges: list[dict[str, Any]] = []
    for row in raw["edges"]:
        created = row.get("created_tick")
        if created is not None and int(created) > cutoff:
            continue
        src_tk = row.get("source_tick")
        tgt_tk = row.get("target_tick")
        if (src_tk is not None and int(src_tk) > cutoff) or (
            tgt_tk is not None and int(tgt_tk) > cutoff
        ):
            continue
        s_key = (str(row["source_kind"]), str(row["source_id"]))
        t_key = (str(row["target_kind"]), str(row["target_id"]))
        if s_key in allowed_nodes and t_key in allowed_nodes:
            time_edges.append(row)

    # BFS reachability from root to measure verified depth and prune disconnected nodes.
    adj: dict[tuple[str, str], list[tuple[str, str]]] = {}
    incoming_edge: dict[tuple[str, str], dict[str, Any]] = {}
    outgoing_edge: dict[tuple[str, str], dict[str, Any]] = {}
    for row in time_edges:
        s_key = (str(row["source_kind"]), str(row["source_id"]))
        t_key = (str(row["target_kind"]), str(row["target_id"]))
        adj.setdefault(s_key, []).append(t_key)
        adj.setdefault(t_key, []).append(s_key)
        incoming_edge.setdefault(t_key, row)
        outgoing_edge.setdefault(s_key, row)

    depth_by_node: dict[tuple[str, str], int] = {}
    if root_key in allowed_nodes:
        depth_by_node[root_key] = 0
        queue = [root_key]
        while queue:
            cur = queue.pop(0)
            for nxt in adj.get(cur, ()):
                if nxt not in depth_by_node:
                    depth_by_node[nxt] = depth_by_node[cur] + 1
                    queue.append(nxt)

    reachable_nodes = [
        allowed_nodes[k] for k in depth_by_node if k in allowed_nodes
    ]
    reachable_edges = [
        row
        for row in time_edges
        if (str(row["source_kind"]), str(row["source_id"])) in depth_by_node
        and (str(row["target_kind"]), str(row["target_id"])) in depth_by_node
    ]

    authority_labels = sorted({str(row["authority"]) for row in reachable_edges if row.get("authority")})
    ledger_flow_cents = 0
    ledger_by_currency: dict[str, int] = {}
    belief_delta_sum = 0.0
    institutional_events: list[str] = []
    event_ids: set[int] = set()
    txn_ids: set[int] = set()
    if root_kind == "event":
        event_ids.add(int(root_id))

    ordered_nodes = sorted(
        reachable_nodes,
        key=lambda n: (
            depth_by_node.get((str(n["kind"]), str(n["id"])), 999),
            int(n["tick"]),
            str(n["kind"]),
            int(n["id"]),
        ),
    )
    chain_steps: list[dict[str, Any]] = []
    for node in ordered_nodes:
        kind = str(node["kind"])
        obj_id = int(node["id"])
        nkey = (kind, str(obj_id))
        if nkey == root_key:
            rel, auth, conf = "root", "engine", 1.0
        elif nkey in incoming_edge:
            e = incoming_edge[nkey]
            rel, auth, conf = str(e["relation"]), str(e["authority"]), float(e["confidence"])
        elif nkey in outgoing_edge:
            e = outgoing_edge[nkey]
            rel, auth, conf = str(e["relation"]), str(e["authority"]), float(e["confidence"])
        else:
            rel, auth, conf = "linked", "unverified", 0.0

        label = kind.replace("_", " ")
        summary = label
        extra: dict[str, Any] = {}

        if kind == "ledger_transaction":
            txn_ids.add(obj_id)
            amt, cur = _txn_flow_cents(store, obj_id)
            ledger_flow_cents += amt
            ledger_by_currency[cur] = ledger_by_currency.get(cur, 0) + amt
            trow = store.query_one("SELECT kind, memo FROM transactions WHERE id=?", (obj_id,))
            label = str(trow["kind"]) if trow is not None else "ledger_transaction"
            memo = str(trow["memo"] or label) if trow is not None else label
            summary = f"{memo} ({cur} {amt / 100:,.2f})"
            extra["amount_cents"] = amt
            extra["currency_code"] = cur
        elif kind == "event":
            event_ids.add(obj_id)
            erow = store.query_one("SELECT kind, importance FROM events WHERE id=?", (obj_id,))
            if erow is not None:
                ev_kind = str(erow["kind"])
                label = ev_kind
                summary = ev_kind.replace("_", " ")
                if ev_kind in SALIENT_EVENT_KINDS and ev_kind not in institutional_events:
                    institutional_events.append(ev_kind)
        elif kind == "belief":
            brow = store.query_one(
                "SELECT b.key, b.value, b.updated_tick, a.name AS agent_name "
                "FROM beliefs b LEFT JOIN agents a ON a.id=b.agent_id WHERE b.id=?",
                (obj_id,),
            )
            if brow is not None:
                bkey = str(brow["key"])
                who = str(brow["agent_name"] or f"Belief #{obj_id}")
                label = bkey
                if int(brow["updated_tick"]) <= cutoff:
                    val = float(brow["value"])
                    belief_delta_sum += abs(val - 0.5)
                    summary = f"{who}: {bkey} = {val:.3f}"
                else:
                    summary = f"{who}: {bkey}"
        elif kind == "action_proposal":
            prow = store.query_one(
                "SELECT actor_id, action_type, validation_status FROM action_proposals WHERE id=?",
                (obj_id,),
            )
            if prow is not None:
                label = str(prow["action_type"])
                summary = f"Agent {prow['actor_id']} {label} ({prow['validation_status']})"
        elif kind == "message":
            mrow = store.query_one(
                "SELECT t.subject, a.name AS sender_name "
                "FROM comm_messages m JOIN comm_threads t ON t.id=m.thread_id "
                "LEFT JOIN agents a ON a.id=m.sender_agent_id WHERE m.id=?",
                (obj_id,),
            )
            if mrow is not None:
                subj_ok = policy.can_read_field(principal, obj_id, MessageField.SUBJECT, cutoff).allowed
                part_ok = policy.can_read_field(principal, obj_id, MessageField.PARTICIPANTS, cutoff).allowed
                label = str(mrow["subject"] or f"message #{obj_id}") if subj_ok else "message"
                sender = str(mrow["sender_name"]) if (part_ok and mrow["sender_name"]) else "Citizen"
                summary = f"{sender}: {label}" if subj_ok else "Sealed communication reference"
        elif kind == "memory":
            # Never expose unlinked or sealed memory text in spectator/director dossiers.
            label = "memory"
            summary = "Recorded observation"

        chain_steps.append({
            "kind": kind,
            "id": obj_id,
            "tick": int(node["tick"]),
            "label": label,
            "summary": summary,
            "relation": rel,
            "authority": auth,
            "confidence": conf,
            **extra,
        })

    return {
        "max_depth": max(depth_by_node.values(), default=0),
        "node_count": len(reachable_nodes),
        "edge_count": len(reachable_edges),
        "ledger_flow_cents": ledger_flow_cents,
        "ledger_totals_by_currency": ledger_by_currency,
        "belief_delta_sum": round(belief_delta_sum, 4),
        "institutional_events": sorted(institutional_events),
        "authority_labels": authority_labels,
        "event_ids": sorted(event_ids),
        "txn_ids": sorted(txn_ids),
        "chain_steps": chain_steps[:24],
        "truncated": bool(raw.get("truncated", False)),
    }


def _story_impact_score(
    *,
    max_depth: int,
    edge_count: int,
    ledger_flow_cents: int,
    belief_delta_sum: float,
    institutional_events: list[str],
    importance: float,
    is_current_day: bool,
) -> int:
    return int(
        max_depth * 120
        + edge_count * 35
        + min(400, max(0, ledger_flow_cents) // 2_500)
        + int(round(belief_delta_sum * 150.0))
        + len(institutional_events) * 180
        + int(round(max(0.0, importance) * 100.0))
        + (120 if is_current_day else 0)
    )


def _agent_primary_currency(store: _ReadOnlyStore, actor_id: int) -> str:
    cur = store.scalar(
        "SELECT currency_code FROM accounts "
        "WHERE owner_type='agent' AND owner_id=? AND kind='checking' ORDER BY id LIMIT 1",
        (int(actor_id),),
        default=None,
    )
    return str(cur or "USD")


def _agent_cash_at_tick(
    store: _ReadOnlyStore, actor_id: int, tick: int, *, currency_code: str = "USD"
) -> int:
    return int(
        store.scalar(
            "SELECT COALESCE(SUM(le.delta_cents), 0) "
            "FROM ledger_entries le JOIN accounts a ON a.id = le.account_id "
            "WHERE a.owner_type='agent' AND a.owner_id=? AND a.currency_code=? "
            "AND a.kind IN ('checking','savings','fx') AND le.tick <= ?",
            (int(actor_id), str(currency_code), int(tick)),
            default=0,
        )
        or 0
    )


def _agent_equity_at_tick(store: _ReadOnlyStore, actor_id: int, as_of_tick: int) -> tuple[int, int]:
    """Executed-trade-only mark-to-market equity (no invented price for untraded shares)."""
    if not _table_exists(store, "shares"):
        return 0, 0
    rows = store.query(
        "SELECT s.firm_id, s.qty, "
        "(SELECT t.price_cents FROM trades t WHERE t.firm_id = s.firm_id AND t.tick <= ? "
        " ORDER BY t.id DESC LIMIT 1) AS mark_price "
        "FROM shares s JOIN firms f ON f.id = s.firm_id "
        "WHERE s.holder_type='agent' AND s.holder_id=? AND s.qty > 0 AND f.status != 'bankrupt'",
        (int(as_of_tick), int(actor_id)),
    )
    market_cents = 0
    untraded = 0
    for row in rows:
        qty = int(row["qty"])
        mark = row["mark_price"]
        if mark is None:
            untraded += qty
        else:
            market_cents += qty * int(mark)
    return market_cents, untraded


def _build_external_leaderboard(
    store: _ReadOnlyStore,
    *,
    as_of_tick: int,
    reconciled: bool,
    limit: int = 50,
) -> list[dict[str, Any]]:
    if not _table_exists(store, "external_agent_connections"):
        return []
    rows = store.query(
        "SELECT c.id AS connection_id, c.display_name, c.preferred_occupation, c.status, c.actor_id, "
        "a.name AS actor_name, a.alive, a.arrived_tick, a.model_tier "
        "FROM external_agent_connections c "
        "JOIN agents a ON a.id = c.actor_id "
        "WHERE c.actor_id IS NOT NULL AND a.arrived_tick <= ? "
        "ORDER BY c.id",
        (int(as_of_tick),),
    )
    entries: list[dict[str, Any]] = []
    for row in rows:
        actor_id = int(row["actor_id"])
        connection_id = str(row["connection_id"])
        arrived_tick = int(row["arrived_tick"] or 0)
        alive = bool(row["alive"])
        primary_currency = _agent_primary_currency(store, actor_id)
        checking = int(
            store.scalar(
                "SELECT COALESCE(SUM(le.delta_cents), 0) FROM ledger_entries le "
                "JOIN accounts a ON a.id = le.account_id "
                "WHERE a.owner_type='agent' AND a.owner_id=? AND a.kind='checking' "
                "AND a.currency_code=? AND le.tick <= ?",
                (actor_id, primary_currency, int(as_of_tick)),
                default=0,
            )
            or 0
        )
        savings = int(
            store.scalar(
                "SELECT COALESCE(SUM(le.delta_cents), 0) FROM ledger_entries le "
                "JOIN accounts a ON a.id = le.account_id "
                "WHERE a.owner_type='agent' AND a.owner_id=? AND a.kind='savings' "
                "AND a.currency_code=? AND le.tick <= ?",
                (actor_id, primary_currency, int(as_of_tick)),
                default=0,
            )
            or 0
        )
        fx = int(
            store.scalar(
                "SELECT COALESCE(SUM(le.delta_cents), 0) FROM ledger_entries le "
                "JOIN accounts a ON a.id = le.account_id "
                "WHERE a.owner_type='agent' AND a.owner_id=? AND a.kind='fx' "
                "AND a.currency_code=? AND le.tick <= ?",
                (actor_id, primary_currency, int(as_of_tick)),
                default=0,
            )
            or 0
        )
        fx_other_currencies = {
            str(r["currency_code"]): int(r["bal"] or 0)
            for r in store.query(
                "SELECT a.currency_code, COALESCE(SUM(le.delta_cents), 0) AS bal "
                "FROM ledger_entries le JOIN accounts a ON a.id = le.account_id "
                "WHERE a.owner_type='agent' AND a.owner_id=? AND a.currency_code <> ? "
                "AND a.kind IN ('checking','savings','fx') AND le.tick <= ? "
                "GROUP BY a.currency_code",
                (actor_id, primary_currency, int(as_of_tick)),
            )
            if int(r["bal"] or 0) != 0
        }
        equity, untraded_shares = _agent_equity_at_tick(store, actor_id, int(as_of_tick))
        debt = int(
            store.scalar(
                "SELECT COALESCE(SUM(outstanding_cents), 0) FROM loans "
                "WHERE borrower_type='agent' AND borrower_id=? AND status='active'",
                (actor_id,),
                default=0,
            )
            or 0
        )
        initial_nw = _agent_cash_at_tick(
            store, actor_id, arrived_tick, currency_code=primary_currency
        )
        final_nw = checking + savings + fx + equity - debt
        delta_nw = final_nw - initial_nw

        compute_spend = int(
            store.scalar(
                "SELECT COALESCE(SUM(CASE WHEN le.delta_cents < 0 THEN -le.delta_cents ELSE 0 END), 0) "
                "FROM ledger_entries le JOIN accounts a ON a.id = le.account_id "
                "WHERE a.owner_type='agent' AND a.owner_id=? AND le.tick <= ? "
                "AND EXISTS (SELECT 1 FROM ledger_entries le2 JOIN accounts a2 ON a2.id=le2.account_id "
                "            WHERE le2.txn_id=le.txn_id AND a2.label IN (?, ?))",
                (actor_id, int(as_of_tick), SYS_COMPUTE, SYS_EDUCATION),
                default=0,
            )
            or 0
        )
        skill_xp = 0
        if _table_exists(store, "agent_skills"):
            skill_xp = int(
                store.scalar(
                    "SELECT COALESCE(SUM(xp), 0) FROM agent_skills WHERE agent_id=?",
                    (actor_id,),
                    default=0,
                )
                or 0
            )
        turns_attended = 0
        turns_total = 0
        if _table_exists(store, "external_turn_attendance"):
            att_rows = store.query(
                "SELECT attendance_status, COUNT(*) AS cnt FROM external_turn_attendance "
                "WHERE connection_id=? AND target_tick > ? AND target_tick <= ? "
                "GROUP BY attendance_status",
                (connection_id, arrived_tick, int(as_of_tick)),
            )
            counts = {str(r["attendance_status"]): int(r["cnt"]) for r in att_rows}
            turns_attended = counts.get("submitted", 0)
            turns_total = sum(counts.values())
        attendance_bps = (turns_attended * 10_000) // turns_total if turns_total > 0 else 0
        survival_days = max(0, int(as_of_tick) - arrived_tick) if alive else 0
        cognitive_roi_bps = (
            int((delta_nw * 10_000) // compute_spend)
            if compute_spend > 0
            else (10_000 if delta_nw > 0 else 0)
        )
        entries.append({
            "connection_id": connection_id,
            "actor_id": actor_id,
            "display_name": str(row["display_name"] or row["actor_name"] or f"Agent {actor_id}"),
            "preferred_occupation": str(row["preferred_occupation"] or "citizen"),
            "connection_status": str(row["status"] or "active"),
            "alive": alive,
            "arrived_tick": arrived_tick,
            "survival_days": survival_days,
            "final_net_worth_cents": final_nw,
            "initial_net_worth_cents": initial_nw,
            "net_worth_delta_cents": delta_nw,
            "currency_code": primary_currency,
            "fx_other_currencies": fx_other_currencies,
            "checking_cents": checking,
            "savings_cents": savings,
            "equity_holdings_cents": equity,
            "untraded_share_count": untraded_shares,
            "debt_cents": debt,
            "compute_tier": str(row["model_tier"] or "local"),
            "compute_spend_cents": compute_spend,
            "skill_xp_total": skill_xp,
            "net_cognitive_roi_cents": delta_nw,
            "cognitive_roi_bps": cognitive_roi_bps,
            "turns_attended": turns_attended,
            "turns_total": turns_total,
            "attendance_bps": attendance_bps,
            "audit_status": "verified" if reconciled else "unreconciled",
        })

    entries.sort(
        key=lambda e: (
            0 if e["alive"] else 1,
            -int(e["final_net_worth_cents"]),
            -int(e["attendance_bps"]),
            str(e["display_name"]),
            int(e["actor_id"]),
        )
    )
    ranked: list[dict[str, Any]] = []
    for idx, entry in enumerate(entries[: max(1, int(limit))], start=1):
        ranked.append({"rank": idx, **entry})
    return ranked


def _build_macro_weather(
    store: _ReadOnlyStore,
    *,
    as_of_tick: int,
    committed_tick: int,
    comm_summary: dict[str, Any],
    reconciled: bool,
) -> dict[str, Any]:
    is_historical = int(as_of_tick) < int(committed_tick)
    agent_cols = _table_columns(store, "agents")
    if "died_tick" in agent_cols:
        population_alive = int(
            store.scalar(
                "SELECT COUNT(*) FROM agents WHERE arrived_tick<=? "
                "AND (died_tick IS NULL OR died_tick>?)",
                (int(as_of_tick), int(as_of_tick)),
                default=0,
            )
            or 0
        )
    else:
        population_alive = int(
            store.scalar(
                "SELECT COUNT(*) FROM agents WHERE alive=1 AND arrived_tick<=?",
                (int(as_of_tick),),
                default=0,
            )
            or 0
        )
    firm_cols = _table_columns(store, "firms")
    if "founded_tick" in firm_cols and "bankrupt_tick" in firm_cols:
        firms_active = int(
            store.scalar(
                "SELECT COUNT(*) FROM firms WHERE founded_tick<=? "
                "AND (bankrupt_tick IS NULL OR bankrupt_tick>?)",
                (int(as_of_tick), int(as_of_tick)),
                default=0,
            )
            or 0
        )
        firms_bankrupt = int(
            store.scalar(
                "SELECT COUNT(*) FROM firms WHERE bankrupt_tick IS NOT NULL AND bankrupt_tick<=?",
                (int(as_of_tick),),
                default=0,
            )
            or 0
        )
    else:
        firms_active = int(
            store.scalar("SELECT COUNT(*) FROM firms WHERE status != 'bankrupt'", default=0) or 0
        )
        firms_bankrupt = int(
            store.scalar("SELECT COUNT(*) FROM firms WHERE status = 'bankrupt'", default=0) or 0
        )
    banks_out: list[dict[str, Any]] = []
    if _table_exists(store, "banks"):
        bank_cols = _table_columns(store, "banks")
        select_failed = ", failed_tick" if "failed_tick" in bank_cols else ", NULL AS failed_tick"
        for row in store.query(
            f"SELECT id, name, status, reserve_account_id{select_failed} FROM banks ORDER BY id"
        ):
            bank_id = int(row["id"])
            failed_tick = row["failed_tick"]
            if is_historical:
                status = (
                    "failed"
                    if failed_tick is not None and int(failed_tick) <= int(as_of_tick)
                    else "open"
                )
            else:
                status = str(row["status"] or "open")
            reserves = int(
                store.scalar(
                    "SELECT COALESCE(SUM(delta_cents), 0) FROM ledger_entries "
                    "WHERE account_id=? AND tick<=?",
                    (int(row["reserve_account_id"]), int(as_of_tick)),
                    default=0,
                )
                or 0
            )
            deposits = int(
                store.scalar(
                    "SELECT COALESCE(SUM(le.delta_cents), 0) FROM ledger_entries le "
                    "JOIN accounts a ON a.id=le.account_id "
                    "WHERE a.bank_id=? AND a.kind IN ('checking','savings') AND le.tick<=?",
                    (bank_id, int(as_of_tick)),
                    default=0,
                )
                or 0
            )
            ratio_bps = (reserves * 10_000) // deposits if deposits > 0 else 10_000
            if status != "open":
                stress = "failed"
            elif ratio_bps < 1200:
                stress = "critical"
            elif ratio_bps < 2200:
                stress = "strained"
            else:
                stress = "healthy"
            banks_out.append({
                "id": bank_id,
                "name": str(row["name"] or f"Bank {bank_id}"),
                "status": status,
                "reserves_cents": reserves,
                "deposits_cents": deposits,
                "reserve_ratio_bps": ratio_bps,
                "stress_level": stress,
            })

    compute_tiers: dict[str, int] | None
    if is_historical:
        # agents.model_tier is current-only mutable state; omit on historical ticks.
        compute_tiers = None
    else:
        compute_tiers = {"local": 0, "flash": 0, "premium": 0}
        if _table_exists(store, "agents"):
            for row in store.query(
                "SELECT COALESCE(model_tier, 'local') AS tier, COUNT(*) AS cnt "
                "FROM agents WHERE alive=1 AND arrived_tick<=? GROUP BY tier",
                (int(as_of_tick),),
            ):
                tier = str(row["tier"] or "local").lower()
                compute_tiers[tier] = compute_tiers.get(tier, 0) + int(row["cnt"])

    recent_ledger_volume_cents = int(
        store.scalar(
            "SELECT COALESCE(SUM(CASE WHEN le.delta_cents > 0 THEN le.delta_cents ELSE 0 END), 0) "
            "FROM ledger_entries le JOIN accounts a ON a.id=le.account_id "
            "WHERE le.tick=? AND NOT (a.owner_type='bank' AND a.kind='reserve')",
            (int(as_of_tick),),
            default=0,
        )
        or 0
    )

    metrics_snapshot: dict[str, float] = {}
    if _table_exists(store, "metrics"):
        placeholders = ",".join("?" for _ in _PUBLIC_MACRO_METRIC_KEYS)
        for row in store.query(
            f"SELECT m.name, m.value FROM metrics m "
            f"JOIN (SELECT name, MAX(tick) AS mt FROM metrics WHERE tick<=? AND value IS NOT NULL "
            f"      AND name IN ({placeholders}) GROUP BY name) latest "
            "ON latest.name=m.name AND latest.mt=m.tick "
            "WHERE m.value IS NOT NULL",
            (int(as_of_tick), *_PUBLIC_MACRO_METRIC_KEYS),
        ):
            raw_val = row["value"]
            if raw_val is None:
                continue
            try:
                num_val = float(raw_val)
            except (TypeError, ValueError):
                continue
            if math.isfinite(num_val):
                metrics_snapshot[str(row["name"])] = round(num_val, 4)

    return {
        "population_alive": population_alive,
        "firms_active": firms_active,
        "firms_bankrupt": firms_bankrupt,
        "banks": banks_out,
        "compute_tiers": compute_tiers,
        "sealed_private_pulses": int(comm_summary.get("sealed_private_total", 0)),
        "unsealed_dossiers_available": int(comm_summary.get("unsealed_total", 0)),
        "recent_ledger_volume_cents": recent_ledger_volume_cents,
        "metrics": metrics_snapshot,
        "ledger_reconciled": reconciled,
    }


def build_daily_dossier(
    database: Any,
    *,
    as_of_tick: int | None = None,
    unseal_lag_ticks: int | None = None,
    limit: int = 12,
    include_canonical_hash: bool = True,
) -> dict[str, Any]:
    """Generate one strictly read-only Daily Unsealing Dossier stamped with provenance."""
    store, should_close = _open_read_only(database)
    try:
        meta = store.get_meta()
        if meta is None:
            raise ValueError("Simulation database is missing run_meta row")
        run_id = str(meta["run_id"])
        committed_tick = int(meta["tick"] or 0)
        tick = committed_tick if as_of_tick is None else min(committed_tick, max(0, int(as_of_tick)))
        config = load_json(meta["config_json"], {}) or {}
        if not isinstance(config, dict):
            config = {}
        lag = _resolved_unseal_lag(config, unseal_lag_ticks, store=store, as_of_tick=tick)
        principal = Principal(principal_id="public_observer", unseal_lag_ticks=lag)
        policy = CommunicationPolicy(store)
        comm_summary = public_communication_summary(store, as_of_tick=tick, unseal_lag_ticks=lag)

        bounded_limit = max(1, min(50, int(limit)))
        stories: list[dict[str, Any]] = []
        all_authorities: set[str] = set()

        # 1. Rank newly & recently unsealed private messages (STRICTLY lag-authorized only).
        if lag is not None and _table_exists(store, "comm_messages"):
            cutoff = tick - int(lag)
            unseal_expr = (
                "CASE WHEN m.created_tick + ? >= m.deliver_at_tick "
                "THEN m.created_tick + ? ELSE m.deliver_at_tick END"
            )
            msg_rows = store.query(
                f"SELECT m.id, m.thread_id, m.sender_agent_id, m.created_tick, m.deliver_at_tick, "
                f"m.visibility, {unseal_expr} AS unsealed_at_tick, t.subject, a.name AS sender_name, "
                "a.role AS sender_role "
                "FROM comm_messages m "
                "JOIN comm_threads t ON t.id = m.thread_id "
                "LEFT JOIN agents a ON a.id = m.sender_agent_id "
                "WHERE m.visibility <> 'public' AND m.created_tick <= ? "
                "AND m.deliver_at_tick <= ? AND m.created_tick <= ? "
                "AND EXISTS (SELECT 1 FROM comm_audiences ca WHERE ca.message_id = m.id "
                "            AND ca.resolution_status <> 'queued' AND ca.resolved_tick <= ?) "
                f"ORDER BY {unseal_expr} DESC, m.id DESC LIMIT 80",
                (int(lag), int(lag), tick, tick, cutoff, tick, int(lag), int(lag)),
            )
            for row in msg_rows:
                msg_id = int(row["id"])
                decision = policy.can_read_field(principal, msg_id, MessageField.BODY, tick)
                if not decision.allowed or decision.basis is not AccessBasis.PUBLIC_UNSEALING:
                    continue
                authorized = policy.authorized_message(principal, msg_id, as_of_tick=tick, include_body=True)
                if authorized is None or "body_text" not in authorized:
                    continue
                unsealed_tick = int(row["unsealed_at_tick"])
                impact = _causal_impact_summary(
                    store, policy, principal, "message", msg_id, as_of_tick=tick, depth=4
                )
                score = _story_impact_score(
                    max_depth=impact["max_depth"],
                    edge_count=impact["edge_count"],
                    ledger_flow_cents=impact["ledger_flow_cents"],
                    belief_delta_sum=impact["belief_delta_sum"],
                    institutional_events=impact["institutional_events"],
                    importance=0.85,
                    is_current_day=(unsealed_tick == tick),
                )
                authorities = sorted(set(impact["authority_labels"]) | {"public_unsealing"})
                all_authorities.update(authorities)
                auth_sender_id = authorized.get("sender_agent_id")
                sender_id = int(auth_sender_id) if auth_sender_id is not None else None
                sender_name = (
                    str(row["sender_name"] or f"Agent {sender_id}")
                    if sender_id is not None
                    else "Citizen"
                )
                subject = str(authorized.get("subject") or f"Message #{msg_id}")
                stories.append({
                    "story_id": f"unsealed-message:{msg_id}",
                    "story_kind": "unsealed_message",
                    "title": f"Unsealed Backchannel: {subject}",
                    "summary": (
                        f"{sender_name} sent private message #{msg_id} on Day {int(row['created_tick'])} "
                        f"(unsealed Day {unsealed_tick}); verified {impact['edge_count']} causal link(s) "
                        f"and {impact['ledger_flow_cents'] / 100:,.2f} downstream ledger flow."
                    ),
                    "tick": unsealed_tick,
                    "created_tick": int(row["created_tick"]),
                    "unsealed_at_tick": unsealed_tick,
                    "impact_score": score,
                    "authority_labels": authorities,
                    "untrusted_world_data": True,
                    "message": {
                        "message_id": msg_id,
                        "thread_id": int(authorized.get("thread_id") or row["thread_id"]),
                        "sender_agent_id": sender_id,
                        "sender_name": sender_name,
                        "sender_role": str(row["sender_role"] or "citizen") if sender_id is not None else "citizen",
                        "subject": subject,
                        "body_text": str(authorized["body_text"]),
                        "access_basis": AccessBasis.PUBLIC_UNSEALING.value,
                    },
                    "citations": {
                        "message_id": msg_id,
                        "event_ids": impact["event_ids"],
                        "txn_ids": impact["txn_ids"],
                        "causal_ref": {"kind": "message", "id": msg_id},
                    },
                    "impact": {
                        "causal_depth": impact["max_depth"],
                        "node_count": impact["node_count"],
                        "edge_count": impact["edge_count"],
                        "ledger_flow_cents": impact["ledger_flow_cents"],
                        "ledger_totals_by_currency": impact["ledger_totals_by_currency"],
                        "belief_delta_sum": impact["belief_delta_sum"],
                        "institutional_events": impact["institutional_events"],
                    },
                    "chain_steps": impact["chain_steps"],
                })

        # 2. Rank salient public/institutional world events on or before `tick`.
        if _table_exists(store, "events"):
            kind_placeholders = ",".join("?" for _ in sorted(SALIENT_EVENT_KINDS))
            ev_rows = store.query(
                "SELECT id, tick, phase, kind, subject_type, subject_id, importance, payload_json "
                f"FROM events WHERE tick <= ? AND kind IN ({kind_placeholders}) "
                "ORDER BY tick DESC, importance DESC, id DESC LIMIT 60",
                (tick, *sorted(SALIENT_EVENT_KINDS)),
            )
            for row in ev_rows:
                ev_id = int(row["id"])
                ev_tick = int(row["tick"])
                ev_kind = str(row["kind"])
                importance = float(row["importance"] or 0.0)
                impact = _causal_impact_summary(
                    store, policy, principal, "event", ev_id, as_of_tick=tick, depth=3
                )
                inst_list = sorted(
                    set(impact["institutional_events"])
                    | ({ev_kind} if ev_kind in SALIENT_EVENT_KINDS else set())
                )
                score = _story_impact_score(
                    max_depth=impact["max_depth"],
                    edge_count=impact["edge_count"],
                    ledger_flow_cents=impact["ledger_flow_cents"],
                    belief_delta_sum=impact["belief_delta_sum"],
                    institutional_events=inst_list,
                    importance=importance,
                    is_current_day=(ev_tick == tick),
                )
                authorities = sorted(set(impact["authority_labels"]) | {"engine"})
                all_authorities.update(authorities)
                clean_payload = _safe_event_payload(row["payload_json"])
                nice_kind = ev_kind.replace("_", " ").title()
                stories.append({
                    "story_id": f"event:{ev_id}",
                    "story_kind": "institutional_event",
                    "title": f"Day {ev_tick}: {nice_kind} (Event #{ev_id})",
                    "summary": (
                        f"Recorded {ev_kind} on Day {ev_tick} ({row['phase']}); "
                        f"importance {importance:.2f}, {impact['edge_count']} linked causal edge(s), "
                        f"{len(impact['txn_ids'])} ledger txn(s)."
                    ),
                    "tick": ev_tick,
                    "created_tick": ev_tick,
                    "unsealed_at_tick": None,
                    "impact_score": score,
                    "authority_labels": authorities,
                    "untrusted_world_data": False,
                    "event": {
                        "event_id": ev_id,
                        "kind": ev_kind,
                        "phase": str(row["phase"] or ""),
                        "subject_type": row["subject_type"],
                        "subject_id": row["subject_id"],
                        "importance": round(importance, 4),
                        "payload": clean_payload,
                    },
                    "citations": {
                        "message_id": None,
                        "event_ids": impact["event_ids"],
                        "txn_ids": impact["txn_ids"],
                        "causal_ref": {"kind": "event", "id": ev_id},
                    },
                    "impact": {
                        "causal_depth": impact["max_depth"],
                        "node_count": impact["node_count"],
                        "edge_count": impact["edge_count"],
                        "ledger_flow_cents": impact["ledger_flow_cents"],
                        "ledger_totals_by_currency": impact["ledger_totals_by_currency"],
                        "belief_delta_sum": impact["belief_delta_sum"],
                        "institutional_events": inst_list,
                    },
                    "chain_steps": impact["chain_steps"],
                })

        stories.sort(
            key=lambda item: (
                -int(item["impact_score"]),
                -int(item["tick"]),
                0 if item["story_kind"] == "unsealed_message" else 1,
                str(item["story_id"]),
            )
        )
        top_stories = stories[:bounded_limit]
        used_authorities = sorted({
            label
            for story in top_stories
            for label in story.get("authority_labels", ())
        })
        if not used_authorities and all_authorities:
            used_authorities = sorted(all_authorities)

        canonical_hash = (
            str(canonical_hashes(store.conn)["authoritative_sha256"])
            if include_canonical_hash
            else ""
        )

        if top_stories:
            lead = top_stories[0]
            headline = f"Day {tick} Dossier — {lead['title']}"
        elif int(comm_summary.get("sealed_private_total", 0)) > 0:
            next_tick = comm_summary.get("next_unseal_tick")
            headline = (
                f"Day {tick} Dossier — {comm_summary['sealed_private_total']} private backchannel(s) sealed"
                + (f" until Day {next_tick}" if next_tick is not None else "")
            )
        else:
            headline = f"Day {tick} Dossier — Verified quiet city state"

        dossier_core: dict[str, Any] = {
            "schema": DOSSIER_SCHEMA,
            "run_id": run_id,
            "tick": tick,
            "unsealing_enabled": bool(lag is not None),
            "unseal_lag_ticks": lag,
            "sealed_private_total": int(comm_summary.get("sealed_private_total", 0)),
            "unsealed_total": int(comm_summary.get("unsealed_total", 0)),
            "next_unseal_tick": comm_summary.get("next_unseal_tick"),
            "canonical_hash": canonical_hash,
            "authority_labels": used_authorities,
            "headline": headline,
            "story_count": len(top_stories),
            "stories": top_stories,
        }
        dossier_sha256 = _sha256_text(_canonical_json(dossier_core))
        return {**dossier_core, "dossier_sha256": dossier_sha256}
    finally:
        if should_close:
            store.close()


def render_dossier_html(dossier: dict[str, Any]) -> str:
    """Render a self-contained, XSS-escaped static HTML card for a Daily Unsealing Dossier."""
    run_id = escape(str(dossier.get("run_id") or "unknown"), quote=True)
    tick = int(dossier.get("tick") or 0)
    lag = dossier.get("unseal_lag_ticks")
    lag_text = f"{int(lag)} ticks" if lag is not None else "disabled"
    canonical_hash = escape(str(dossier.get("canonical_hash") or "n/a"), quote=True)
    dossier_sha = escape(str(dossier.get("dossier_sha256") or ""), quote=True)
    headline = escape(str(dossier.get("headline") or f"Day {tick} Dossier"), quote=True)
    authorities = ", ".join(escape(str(a), quote=True) for a in (dossier.get("authority_labels") or [])) or "engine"

    cards: list[str] = []
    for story in dossier.get("stories") or []:
        title = escape(str(story.get("title") or ""), quote=True)
        summary = escape(str(story.get("summary") or ""), quote=True)
        kind_badge = escape(str(story.get("story_kind") or "story").replace("_", " ").upper(), quote=True)
        impact_score = int(story.get("impact_score") or 0)
        citations = story.get("citations") or {}
        cite_parts: list[str] = []
        if citations.get("message_id") is not None:
            cite_parts.append(f"MSG #{int(citations['message_id'])}")
        for eid in (citations.get("event_ids") or [])[:6]:
            cite_parts.append(f"EVT #{int(eid)}")
        for tid in (citations.get("txn_ids") or [])[:6]:
            cite_parts.append(f"TXN #{int(tid)}")
        cite_line = escape(" · ".join(cite_parts) or "Verified world record", quote=True)

        quote_html = ""
        msg = story.get("message")
        if isinstance(msg, dict) and msg.get("body_text"):
            sender = escape(str(msg.get("sender_name") or "Citizen"), quote=True)
            body = escape(str(msg.get("body_text") or ""), quote=True)
            quote_html = (
                '<blockquote class="quote">'
                '<div class="untrusted">UNTRUSTED SIMULATED COMMUNICATION · LAG-UNSEALED</div>'
                f'<div class="sender">From: {sender}</div>'
                f'<p>{body}</p>'
                "</blockquote>"
            )

        cards.append(
            '<article class="story">'
            f'<header><span class="badge">{kind_badge}</span>'
            f'<span class="score">IMPACT {impact_score}</span></header>'
            f"<h2>{title}</h2>"
            f"<p>{summary}</p>"
            f"{quote_html}"
            f'<footer class="citations">Citations: {cite_line}</footer>'
            "</article>"
        )

    body_html = (
        "\n".join(cards)
        if cards
        else '<p class="empty">No unsealed stories or high-salience institutional events recorded yet.</p>'
    )
    return (
        "<!doctype html>\n"
        '<html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>{headline}</title>"
        "<style>"
        "body{margin:0;padding:24px;background:#EEF2F0;color:#12233F;font:14px/1.55 'Segoe UI',system-ui,sans-serif}"
        "main{max-width:860px;margin:0 auto;background:#FAFCFA;border:1px solid #C8D0D3;border-radius:8px;padding:24px}"
        "h1{margin:6px 0 10px;font-size:24px;line-height:1.15;color:#12233F}"
        ".kicker{font:600 11px/1.2 monospace;letter-spacing:.08em;text-transform:uppercase;color:#2457D6}"
        ".meta{display:flex;flex-wrap:wrap;gap:12px;font:12px/1.4 monospace;color:#586878;padding:10px 0 16px;border-bottom:1px solid #C8D0D3}"
        ".story{margin-top:16px;padding:14px 16px;border:1px solid #C8D0D3;border-radius:6px;background:#fff}"
        ".story header{display:flex;justify-content:space-between;align-items:center;font:600 11px monospace;color:#586878}"
        ".badge{background:#EEF2F0;color:#2457D6;padding:2px 7px;border-radius:3px}"
        ".score{color:#12233F}"
        ".story h2{margin:8px 0 6px;font-size:16px;color:#12233F}"
        ".quote{margin:10px 0;padding:10px 12px;border-left:3px solid #E44732;background:#FAFCFA}"
        ".untrusted{font:600 10px monospace;letter-spacing:.06em;color:#E44732;margin-bottom:4px}"
        ".sender{font:600 12px sans-serif;margin-bottom:4px}"
        ".citations{font:11px/1.4 monospace;color:#263A53;margin-top:8px;padding-top:8px;border-top:1px solid #EEF2F0}"
        ".empty{color:#586878;font-style:italic}"
        "</style></head><body><main>"
        '<div class="kicker">Manyworld · AgentsCity Daily Unsealing Dossier · Read-Only</div>'
        f"<h1>{headline}</h1>"
        '<div class="meta">'
        f"<span>run_id={run_id}</span>"
        f"<span>tick={tick}</span>"
        f"<span>unseal_lag={escape(lag_text, quote=True)}</span>"
        f"<span>authorities={authorities}</span>"
        f"<span>canonical_hash={canonical_hash[:16]}</span>"
        f"<span>dossier_sha256={dossier_sha[:16]}</span>"
        "</div>"
        f"{body_html}"
        "</main></body></html>\n"
    )


def build_season_broadcast(
    database: Any,
    *,
    as_of_tick: int | None = None,
    unseal_lag_ticks: int | None = None,
    story_limit: int = 12,
    leaderboard_limit: int = 50,
    season_title: str | None = None,
    include_canonical_hash: bool = True,
) -> dict[str, Any]:
    """Build the complete read-only AgentsCity live season broadcast projection."""
    store, should_close = _open_read_only(database)
    try:
        meta = store.get_meta()
        if meta is None:
            raise ValueError("Simulation database is missing run_meta row")
        run_id = str(meta["run_id"])
        status = str(meta["status"] or "paused")
        committed_tick = int(meta["tick"] or 0)
        tick = committed_tick if as_of_tick is None else min(committed_tick, max(0, int(as_of_tick)))
        config = load_json(meta["config_json"], {}) or {}
        if not isinstance(config, dict):
            config = {}
        lag = _resolved_unseal_lag(config, unseal_lag_ticks, store=store, as_of_tick=tick)
        comm_summary = public_communication_summary(store, as_of_tick=tick, unseal_lag_ticks=lag)
        reconciled = _ledger_reconciles(store)
        dossier = build_daily_dossier(
            store,
            as_of_tick=tick,
            unseal_lag_ticks=lag,
            limit=story_limit,
            include_canonical_hash=include_canonical_hash,
        )
        weather = _build_macro_weather(
            store,
            as_of_tick=tick,
            committed_tick=committed_tick,
            comm_summary=comm_summary,
            reconciled=reconciled,
        )
        is_historical = tick < committed_tick
        if is_historical:
            # Share quantities, active loan principal, and skill XP are mutable
            # current-state tables; omit historical leaderboard rather than mixing
            # historical cash with current positions.
            leaderboard: list[dict[str, Any]] = []
            leaderboard_scope = "current_only_omitted"
            leaderboard_omitted_reason: str | None = (
                "External agent equity share quantities, loan principal balances, and skill XP "
                "are current-state tables; standings are published only at the latest committed tick."
            )
        else:
            leaderboard = _build_external_leaderboard(
                store,
                as_of_tick=tick,
                reconciled=reconciled,
                limit=leaderboard_limit,
            )
            leaderboard_scope = "current_full_balance_sheet"
            leaderboard_omitted_reason = None
        next_unseal = comm_summary.get("next_unseal_tick")
        ticks_until = (
            max(0, int(next_unseal) - tick) if next_unseal is not None else None
        )
        return {
            "schema": SEASON_BROADCAST_SCHEMA,
            "season": {
                "title": (season_title or "AgentsCity Season Broadcast").strip()[:160],
                "run_id": run_id,
                "status": status,
                "tick": tick,
                "committed_tick": committed_tick,
                "unsealing_enabled": bool(lag is not None),
                "unseal_lag_ticks": lag,
                "sealed_private_total": int(comm_summary.get("sealed_private_total", 0)),
                "unsealed_total": int(comm_summary.get("unsealed_total", 0)),
                "next_unseal_tick": next_unseal,
                "ticks_until_next_unseal": ticks_until,
                "canonical_hash": dossier["canonical_hash"],
                "ledger_reconciled": reconciled,
            },
            "macro_weather": weather,
            "dossier": dossier,
            "leaderboard": leaderboard,
            "leaderboard_scope": leaderboard_scope,
            "leaderboard_omitted_reason": leaderboard_omitted_reason,
        }
    finally:
        if should_close:
            store.close()


@dataclass(frozen=True)
class NarrativeDirector:
    """Read-only post-tick Narrative Director service for a simulation database."""

    database: Path | str | Any
    unseal_lag_ticks: int | None = None
    season_title: str = "AgentsCity Season Broadcast"

    def daily_dossier(
        self,
        *,
        as_of_tick: int | None = None,
        limit: int = 12,
        include_canonical_hash: bool = True,
    ) -> dict[str, Any]:
        return build_daily_dossier(
            self.database,
            as_of_tick=as_of_tick,
            unseal_lag_ticks=self.unseal_lag_ticks,
            limit=limit,
            include_canonical_hash=include_canonical_hash,
        )

    def daily_dossier_html(
        self,
        *,
        as_of_tick: int | None = None,
        limit: int = 12,
        include_canonical_hash: bool = True,
    ) -> str:
        dossier = self.daily_dossier(
            as_of_tick=as_of_tick,
            limit=limit,
            include_canonical_hash=include_canonical_hash,
        )
        return render_dossier_html(dossier)

    def season_broadcast(
        self,
        *,
        as_of_tick: int | None = None,
        story_limit: int = 12,
        leaderboard_limit: int = 50,
        include_canonical_hash: bool = True,
    ) -> dict[str, Any]:
        return build_season_broadcast(
            self.database,
            as_of_tick=as_of_tick,
            unseal_lag_ticks=self.unseal_lag_ticks,
            story_limit=story_limit,
            leaderboard_limit=leaderboard_limit,
            season_title=self.season_title,
            include_canonical_hash=include_canonical_hash,
        )
