"""Policy-filtered deterministic causal neighborhoods and semantic rows."""
from __future__ import annotations

from causal import CausalLinkService
from communications.policy import CommunicationPolicy, MessageField, Principal
from engine.store import load_json
from .decisions import observer_event_payload, redact_firm_finance_action_result
from .education import (PRIVATE_ACTION_TYPES, PRIVATE_EVENT_TYPES, HOUSING_PRIVATE_ACTION_TYPES,
                        is_private_housing_event, private_action_receipt)


def _message_for_memory(store, memory_id: int) -> int | None:
    value = store.scalar(
        "SELECT message_id FROM comm_deliveries WHERE memory_id=?", (int(memory_id),),
        default=None)
    return int(value) if value is not None else None


def _housing_private_node(store, kind, object_id):
    if kind == "action_proposal":
        return store.scalar("SELECT action_type FROM action_proposals WHERE id=?", (object_id,)) in HOUSING_PRIVATE_ACTION_TYPES
    if kind == "ledger_transaction":
        return store.scalar("SELECT kind FROM transactions WHERE id=?", (object_id,)) == "construction_home_rent"
    if kind == "event":
        row = store.query_one("SELECT kind,payload_json FROM events WHERE id=?", (object_id,))
        return bool(row and is_private_housing_event(row["kind"], load_json(row["payload_json"], {}) or {}))
    return False


def _firm_finance_private_node(store, kind, object_id):
    if kind != "ledger_transaction":
        return False
    transaction = store.query_one("SELECT kind,tick FROM transactions WHERE id=?", (object_id,))
    if transaction is None or transaction["kind"] not in {"vc_investment", "equity_trade", "merger_close"}:
        return False
    event_kind = {"vc_investment": "vc_funded", "equity_trade": "trade",
                  "merger_close": "merger_closed"}[transaction["kind"]]
    predicate = (
        "kind=? AND json_extract(payload_json,'$.transaction_id')=? "
        "AND (kind='vc_funded' OR (kind='trade' AND json_type(payload_json,'$.trade_id') IS NOT NULL) "
        "OR (kind='merger_closed' AND (json_type(payload_json,'$.ownership_frontiers') IS NOT NULL "
        "OR json_type(payload_json,'$.settlement_payouts') IS NOT NULL "
        "OR json_type(payload_json,'$.closing_shares') IS NOT NULL)))")
    # Normal receipts share the settlement tick. A damaged finance receipt
    # can still carry a private marker; retain the conservative fallback only
    # for these three kinds, never search the journal for unrelated ledger legs.
    return bool(store.scalar(
        f"SELECT 1 FROM events WHERE tick=? AND {predicate} LIMIT 1",
        (transaction["tick"], event_kind, object_id)) or store.scalar(
        f"SELECT 1 FROM events WHERE {predicate} LIMIT 1", (event_kind, object_id)))


def _node_allowed(store, policy, principal, node: dict, as_of_tick: int) -> bool:
    kind = str(node["kind"])
    object_id = int(node["id"])
    if _housing_private_node(store, kind, object_id) or _firm_finance_private_node(store, kind, object_id):
        return False
    if kind == "message":
        return policy.can_read_field(
            principal, object_id, MessageField.EXISTENCE, as_of_tick).allowed
    if kind == "memory":
        message_id = _message_for_memory(store, object_id)
        if message_id is not None:
            return policy.can_read_field(
                principal, message_id, MessageField.EXISTENCE, as_of_tick).allowed
    return True


def _semantic_row(
    store,
    node: dict,
    *,
    policy: CommunicationPolicy | None = None,
    principal: Principal | None = None,
    as_of_tick: int | None = None,
) -> dict:
    kind = str(node["kind"])
    object_id = int(node["id"])
    base = {"stable_ref": node, "kind": kind, "id": object_id}
    if kind == "event":
        row = store.query_one(
            "SELECT tick,phase,kind,subject_type,subject_id,importance,payload_json "
            "FROM events WHERE id=?", (object_id,))
        if row:
            anonymous = row["kind"] in PRIVATE_EVENT_TYPES or is_private_housing_event(
                row["kind"], load_json(row["payload_json"], {}) or {})
            base.update({
                "tick": int(row["tick"]), "phase": row["phase"], "label": row["kind"],
                "subject_type": None if anonymous else row["subject_type"], "subject_id": None if anonymous else row["subject_id"],
                "importance": float(row["importance"]),
                "payload": observer_event_payload(row["kind"], load_json(row["payload_json"], {}) or {}),
            })
    elif kind == "action_proposal":
        row = store.query_one(
            "SELECT tick,actor_id,action_type,validation_status,result_json "
            "FROM action_proposals WHERE id=?", (object_id,))
        if row:
            result = load_json(row["result_json"], None)
            result = redact_firm_finance_action_result(store, row["action_type"], result)
            if row["action_type"] in PRIVATE_ACTION_TYPES:
                _, result = private_action_receipt(row["action_type"], result)
            base.update({
                "tick": int(row["tick"]), "label": row["action_type"],
                "actor_id": int(row["actor_id"]), "status": row["validation_status"],
                "result": result,
            })
    elif kind == "ledger_transaction":
        row = store.query_one(
            "SELECT tick,kind,memo,currency_code FROM transactions WHERE id=?", (object_id,))
        if row:
            # Exclude interbank reserve settlement legs posted alongside cross-bank transfers
            # so a single customer transfer is never double-counted; fall back to full positive
            # sum for pure bank-reserve transactions.
            non_reserve_amount = int(store.scalar(
                "SELECT COALESCE(SUM(CASE WHEN le.delta_cents > 0 THEN le.delta_cents ELSE 0 END), 0) "
                "FROM ledger_entries le JOIN accounts a ON a.id=le.account_id "
                "WHERE le.txn_id=? AND NOT (a.owner_type='bank' AND a.kind='reserve')",
                (object_id,),
                default=0,
            ) or 0)
            amount_cents = (
                non_reserve_amount
                if non_reserve_amount > 0
                else int(store.scalar(
                    "SELECT COALESCE(SUM(CASE WHEN delta_cents > 0 THEN delta_cents ELSE 0 END), 0) "
                    "FROM ledger_entries WHERE txn_id=?",
                    (object_id,),
                    default=0,
                ) or 0)
            )
            base.update({
                "tick": int(row["tick"]),
                "label": row["kind"],
                "memo": row["memo"],
                "amount_cents": amount_cents,
                "currency_code": str(row["currency_code"] or "USD"),
            })
    elif kind == "message":
        row = store.query_one(
            "SELECT m.created_tick,m.sender_agent_id,m.visibility,m.status,t.subject,"
            "a.name AS sender_name "
            "FROM comm_messages m JOIN comm_threads t ON t.id=m.thread_id "
            "LEFT JOIN agents a ON a.id=m.sender_agent_id WHERE m.id=?",
            (object_id,),
        )
        if row:
            subject_ok = (
                policy is None or principal is None or as_of_tick is None
                or policy.can_read_field(principal, object_id, MessageField.SUBJECT, int(as_of_tick)).allowed
            )
            participants_ok = (
                policy is None or principal is None or as_of_tick is None
                or policy.can_read_field(principal, object_id, MessageField.PARTICIPANTS, int(as_of_tick)).allowed
            )
            base.update({
                "tick": int(row["created_tick"]),
                "label": str(row["subject"] or f"message #{object_id}") if subject_ok else "message",
                "visibility": str(row["visibility"]),
            })
            if subject_ok:
                base["subject"] = str(row["subject"] or "")
            if participants_ok:
                base["sender_agent_id"] = int(row["sender_agent_id"])
                base["sender_name"] = str(row["sender_name"] or f"Agent {row['sender_agent_id']}")
    elif kind == "memory":
        # Enrich memory excerpts ONLY when linked to a BODY-authorized communication
        # (or explicit audited operator truth) so ordinary decision reasoning and
        # unlinked private memories never leak into causal projections.
        allow_excerpt = False
        if policy is not None and principal is not None and as_of_tick is not None:
            message_id = _message_for_memory(store, object_id)
            if message_id is not None:
                allow_excerpt = policy.can_read_field(
                    principal, message_id, MessageField.BODY, int(as_of_tick),
                ).allowed
        if allow_excerpt:
            row = store.query_one(
                "SELECT m.tick,m.agent_id,m.kind,m.importance,m.text,a.name AS agent_name "
                "FROM memories m LEFT JOIN agents a ON a.id=m.agent_id WHERE m.id=?",
                (object_id,),
            )
            if row:
                text = str(row["text"] or "")
                excerpt = text[:160] + ("…" if len(text) > 160 else "")
                base.update({
                    "tick": int(row["tick"]),
                    "label": f"memory ({row['kind']})",
                    "agent_id": int(row["agent_id"]),
                    "agent_name": str(row["agent_name"] or f"Agent {row['agent_id']}"),
                    "memory_kind": str(row["kind"]),
                    "importance": float(row["importance"]),
                    "excerpt": excerpt,
                })
            else:
                base.update({"tick": int(node["tick"]), "label": "memory"})
        else:
            base.update({"tick": int(node["tick"]), "label": "memory"})
    elif kind == "belief":
        row = store.query_one(
            "SELECT b.updated_tick,b.agent_id,b.key,b.value,a.name AS agent_name "
            "FROM beliefs b LEFT JOIN agents a ON a.id=b.agent_id WHERE b.id=?",
            (object_id,),
        )
        node_tick = int(node["tick"])
        if row:
            base.update({
                "tick": node_tick,
                "label": str(row["key"]),
                "agent_id": int(row["agent_id"]),
                "agent_name": str(row["agent_name"] or f"Agent {row['agent_id']}"),
                "key": str(row["key"]),
            })
            # Only emit mutable belief value if it was not overwritten after as_of_tick.
            if as_of_tick is None or int(row["updated_tick"]) <= int(as_of_tick):
                base["value"] = round(float(row["value"]), 4)
        else:
            base.update({"tick": node_tick, "label": "belief"})
    else:
        base.update({"tick": int(node["tick"]), "label": kind.replace("_", " ")})
    return base


def build_causal_projection(
    store,
    principal: Principal,
    kind: str,
    object_id: int,
    *,
    as_of_tick: int,
    depth: int = 3,
    relations: tuple[str, ...] = (),
    authorities: tuple[str, ...] = (),
    truth_audit=None,
) -> dict:
    if _housing_private_node(store, kind, object_id) or _firm_finance_private_node(store, kind, object_id):
        # A denied private root must not disclose adjacent evidence.
        return {"root": None, "nodes": [], "edges": [], "semantic_rows": [], "cycles": [], "truncated": False}
    raw = CausalLinkService(store).neighborhood(kind, object_id, depth=int(depth))
    policy = CommunicationPolicy(store, truth_audit=truth_audit)
    cutoff_tick = int(as_of_tick)
    # Use immutable link-recorded source_tick/target_tick when present so mutable
    # entities (such as beliefs updated on later ticks) never vanish from past-day traces.
    immutable_ticks: dict[tuple[str, str], int] = {}
    for row in raw["edges"]:
        created = row.get("created_tick")
        if created is not None and int(created) > cutoff_tick:
            continue
        for prefix in ("source", "target"):
            tk = row.get(f"{prefix}_tick")
            if tk is None:
                continue
            key = (str(row[f"{prefix}_kind"]), str(row[f"{prefix}_id"]))
            tk_int = int(tk)
            if key not in immutable_ticks or tk_int < immutable_ticks[key]:
                immutable_ticks[key] = tk_int
    nodes = []
    for node in raw["nodes"]:
        nkey = (str(node["kind"]), str(node["id"]))
        effective_tick = immutable_ticks.get(nkey, int(node["tick"]))
        if effective_tick > cutoff_tick:
            continue
        if not _node_allowed(store, policy, principal, node, cutoff_tick):
            continue
        if effective_tick != int(node["tick"]):
            raw_order_key = str(node.get("order_key") or "")
            fixed_order_key = (
                f"{effective_tick:012d}:{raw_order_key.split(':', 1)[1]}"
                if ":" in raw_order_key else raw_order_key
            )
            nodes.append({**node, "tick": effective_tick, "order_key": fixed_order_key})
        else:
            nodes.append(node)
    allowed = {(str(node["kind"]), str(node["id"])) for node in nodes}
    time_eligible_edges = []
    for row in raw["edges"]:
        created = row.get("created_tick")
        if created is not None and int(created) > cutoff_tick:
            continue
        src_tick = row.get("source_tick")
        tgt_tick = row.get("target_tick")
        if (src_tick is not None and int(src_tick) > cutoff_tick) or (
            tgt_tick is not None and int(tgt_tick) > cutoff_tick
        ):
            continue
        if (str(row["source_kind"]), str(row["source_id"])) not in allowed:
            continue
        if (str(row["target_kind"]), str(row["target_id"])) not in allowed:
            continue
        time_eligible_edges.append(row)
    root_key = (str(raw["root"]["kind"]), str(raw["root"]["id"]))
    if root_key in allowed:
        adj: dict[tuple[str, str], list[tuple[str, str]]] = {}
        for row in time_eligible_edges:
            s = (str(row["source_kind"]), str(row["source_id"]))
            t = (str(row["target_kind"]), str(row["target_id"]))
            adj.setdefault(s, []).append(t)
            adj.setdefault(t, []).append(s)
        reachable: set[tuple[str, str]] = {root_key}
        frontier = [root_key]
        while frontier:
            cur = frontier.pop(0)
            for nxt in adj.get(cur, ()):
                if nxt not in reachable:
                    reachable.add(nxt)
                    frontier.append(nxt)
        nodes = [n for n in nodes if (str(n["kind"]), str(n["id"])) in reachable]
        allowed = reachable
    edges = []
    for row in time_eligible_edges:
        if (str(row["source_kind"]), str(row["source_id"])) not in allowed:
            continue
        if (str(row["target_kind"]), str(row["target_id"])) not in allowed:
            continue
        if relations and str(row["relation"]) not in relations:
            continue
        if authorities and str(row["authority"]) not in authorities:
            continue
        provenance = load_json(row["provenance_json"], {}) or {}
        if isinstance(provenance, dict) and "action_result" in provenance:
            provenance = {**provenance, "action_result": redact_firm_finance_action_result(
                store, provenance.get("action_type"), provenance["action_result"])}
        edge = {
            "id": int(row["id"]),
            "source": {"kind": str(row["source_kind"]), "id": str(row["source_id"])},
            "target": {"kind": str(row["target_kind"]), "id": str(row["target_id"])},
            "relation": str(row["relation"]),
            "authority": str(row["authority"]),
            "confidence": float(row["confidence"]),
            "method": row["method"],
            "provenance": provenance,
            "evidence": load_json(row["evidence_json"], {}) or {},
        }
        edges.append(edge)
    filtered_cycles = [
        item for item in raw["cycles"]
        if (str(item.get("kind")), str(item.get("id"))) in allowed
    ]
    nodes_by_key = {(str(n["kind"]), str(n["id"])): n for n in nodes}
    return {
        "root": nodes_by_key.get(root_key),
        "nodes": nodes,
        "edges": edges,
        "semantic_rows": [
            _semantic_row(store, node, policy=policy, principal=principal, as_of_tick=cutoff_tick)
            for node in nodes
        ],
        "cycles": filtered_cycles,
        "truncated": raw["truncated"],
    }
