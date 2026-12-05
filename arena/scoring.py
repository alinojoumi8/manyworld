"""Deterministic ordinal scoring for Manyworld Arena benchmarks.

All computations are pure, read-only SQLite reads producing integer cent metrics
and deterministic integer ordinal tuples so independent offline verifiers always
compute byte-identical scorecards.
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any

from engine.ledger import Ledger, SYS_COMPUTE, SYS_EDUCATION, SYS_LOSS
from engine.store import Store
from research.hashing import canonical_hashes

SCORECARD_SCHEMA = "manyworld-arena-scorecard-v1"


def _conn(database: Any) -> sqlite3.Connection:
    conn = getattr(database, "conn", database)
    if not isinstance(conn, sqlite3.Connection):
        raise TypeError("database must be a Store or sqlite3.Connection")
    return conn


def _scalar(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...] = (), default: Any = 0) -> Any:
    row = conn.execute(sql, params).fetchone()
    if row is None or row[0] is None:
        return default
    return row[0]


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
        ).fetchone()
        is not None
    )


def _agent_cash_at_tick(conn: sqlite3.Connection, actor_id: int, tick: int) -> int:
    return int(
        _scalar(
            conn,
            "SELECT COALESCE(SUM(le.delta_cents), 0) "
            "FROM ledger_entries le "
            "JOIN accounts a ON a.id = le.account_id "
            "WHERE a.owner_type='agent' AND a.owner_id=? "
            "AND a.kind IN ('checking','savings','fx') AND le.tick <= ?",
            (int(actor_id), int(tick)),
            default=0,
        )
    )


def _agent_equity_value(conn: sqlite3.Connection, actor_id: int) -> tuple[int, int]:
    """Return `(market_equity_cents, untraded_share_count)` using executed trade prices only.

    Untraded private/founder shares have no executed market price and contribute
    0 cents to market-valued net worth instead of an invented fallback price.
    """
    if not _table_exists(conn, "shares"):
        return 0, 0
    rows = conn.execute(
        "SELECT s.firm_id, s.qty, "
        "(SELECT t.price_cents FROM trades t WHERE t.firm_id = s.firm_id ORDER BY t.id DESC LIMIT 1) "
        "AS mark_price "
        "FROM shares s "
        "JOIN firms f ON f.id = s.firm_id "
        "WHERE s.holder_type='agent' AND s.holder_id=? AND s.qty > 0 AND f.status != 'bankrupt'",
        (int(actor_id),),
    ).fetchall()
    market_cents = 0
    untraded_shares = 0
    for row in rows:
        qty = int(row[1])
        mark_price = row[2]
        if mark_price is None:
            untraded_shares += qty
        else:
            market_cents += qty * int(mark_price)
    return market_cents, untraded_shares


def _ledger_reconciles(database: Any) -> bool:
    if isinstance(database, Store):
        ok, _ = Ledger(database).reconcile()
        return bool(ok)
    conn = _conn(database)
    sums = conn.execute(
        "SELECT currency_code, COALESCE(SUM(balance_cents), 0) FROM accounts GROUP BY currency_code"
    ).fetchall()
    if any(int(total or 0) != 0 for _, total in sums):
        return False
    drift = conn.execute(
        "SELECT a.id FROM accounts a "
        "LEFT JOIN (SELECT account_id, COALESCE(SUM(delta_cents), 0) AS s "
        "           FROM ledger_entries GROUP BY account_id) e ON e.account_id = a.id "
        "WHERE a.balance_cents != COALESCE(e.s, 0) LIMIT 1"
    ).fetchone()
    return drift is None


def _grade_for_points(points: int, *, alive: bool) -> str:
    if not alive:
        return "F"
    if points >= 900:
        return "S"
    if points >= 750:
        return "A"
    if points >= 600:
        return "B"
    if points >= 450:
        return "C"
    if points >= 300:
        return "D"
    return "F"


def score_run(
    database: Any,
    *,
    scenario_slug: str,
    actor_id: int,
    connection_id: str,
    ticks_requested: int,
) -> dict[str, Any]:
    """Compute a deterministic, read-only scorecard for one external-agent Arena run."""
    conn = _conn(database)
    actor = conn.execute(
        "SELECT id, name, alive, checking_account_id, savings_account_id, arrived_tick "
        "FROM agents WHERE id=?",
        (int(actor_id),),
    ).fetchone()
    if actor is None:
        raise ValueError(f"Arena actor_id={actor_id} not found in database")

    alive = bool(actor[2])
    arrived_tick = int(actor[5] or 0)
    completed_tick = int(_scalar(conn, "SELECT tick FROM run_meta WHERE id=1", default=0))

    checking_cents = int(
        _scalar(
            conn,
            "SELECT COALESCE(SUM(balance_cents), 0) FROM accounts "
            "WHERE owner_type='agent' AND owner_id=? AND kind='checking'",
            (int(actor_id),),
            default=0,
        )
    )
    savings_cents = int(
        _scalar(
            conn,
            "SELECT COALESCE(SUM(balance_cents), 0) FROM accounts "
            "WHERE owner_type='agent' AND owner_id=? AND kind='savings'",
            (int(actor_id),),
            default=0,
        )
    )
    fx_cents = int(
        _scalar(
            conn,
            "SELECT COALESCE(SUM(balance_cents), 0) FROM accounts "
            "WHERE owner_type='agent' AND owner_id=? AND kind='fx'",
            (int(actor_id),),
            default=0,
        )
    )
    equity_cents, untraded_share_count = _agent_equity_value(conn, int(actor_id))
    debt_cents = int(
        _scalar(
            conn,
            "SELECT COALESCE(SUM(outstanding_cents), 0) FROM loans "
            "WHERE borrower_type='agent' AND borrower_id=? AND status='active'",
            (int(actor_id),),
            default=0,
        )
    )

    initial_net_worth_cents = _agent_cash_at_tick(conn, int(actor_id), arrived_tick)
    final_net_worth_cents = checking_cents + savings_cents + fx_cents + equity_cents - debt_cents
    net_worth_delta_cents = final_net_worth_cents - initial_net_worth_cents

    # External attendance and submission stats.
    turns_attended = 0
    turns_total = 0
    if _table_exists(conn, "external_turn_attendance"):
        rows = conn.execute(
            "SELECT attendance_status, COUNT(*) FROM external_turn_attendance "
            "WHERE connection_id=? AND target_tick > ? GROUP BY attendance_status",
            (str(connection_id), arrived_tick),
        ).fetchall()
        counts = {str(status): int(cnt) for status, cnt in rows}
        turns_attended = counts.get("submitted", 0)
        turns_total = sum(counts.values())
    attendance_bps = (
        int((turns_attended * 10_000) // turns_total) if turns_total > 0 else 0
    )

    sub_counts: dict[str, int] = {}
    if _table_exists(conn, "external_action_submissions"):
        for status, cnt in conn.execute(
            "SELECT status, COUNT(*) FROM external_action_submissions "
            "WHERE connection_id=? GROUP BY status",
            (str(connection_id),),
        ).fetchall():
            sub_counts[str(status)] = int(cnt)
    executed_actions = sub_counts.get("executed", 0)
    rejected_actions = sub_counts.get("rejected", 0)
    stale_actions = sub_counts.get("stale", 0)

    # Bank / solvency metrics.
    haircut_loss_cents = int(
        _scalar(
            conn,
            "SELECT COALESCE(SUM(CASE WHEN le.delta_cents < 0 THEN -le.delta_cents ELSE 0 END), 0) "
            "FROM ledger_entries le "
            "JOIN accounts a ON a.id = le.account_id "
            "JOIN transactions t ON t.id = le.txn_id "
            "WHERE a.owner_type='agent' AND a.owner_id=? "
            "AND t.kind IN ('bank_failure','depositor_haircut') "
            "AND EXISTS (SELECT 1 FROM ledger_entries le2 JOIN accounts a2 ON a2.id=le2.account_id "
            "            WHERE le2.txn_id=t.id AND a2.label=?)",
            (int(actor_id), SYS_LOSS),
            default=0,
        )
    )
    moved_deposits_count = int(
        _scalar(
            conn,
            "SELECT COUNT(*) FROM external_action_submissions "
            "WHERE connection_id=? AND status='executed' AND action_json LIKE '%\"move_deposits\"%'",
            (str(connection_id),),
            default=0,
        )
    )
    final_bank_status = str(
        _scalar(
            conn,
            "SELECT b.status FROM accounts a JOIN banks b ON b.id = a.bank_id "
            "WHERE a.id = ?",
            (actor[3],),
            default="unknown",
        )
    )
    solvency_preserved = bool(
        alive and haircut_loss_cents == 0 and final_net_worth_cents > 0 and final_bank_status != "failed"
    )

    # Startup / entrepreneurship metrics.
    firms_founded = int(
        _scalar(conn, "SELECT COUNT(*) FROM firms WHERE founder_agent_id=?", (int(actor_id),), default=0)
    )
    active_firms_founded = int(
        _scalar(
            conn,
            "SELECT COUNT(*) FROM firms WHERE founder_agent_id=? AND status != 'bankrupt'",
            (int(actor_id),),
            default=0,
        )
    )
    firm_bankruptcies = int(
        _scalar(
            conn,
            "SELECT COUNT(*) FROM firms WHERE founder_agent_id=? AND status = 'bankrupt'",
            (int(actor_id),),
            default=0,
        )
    )
    firm_revenue_cents = int(
        _scalar(
            conn,
            "SELECT COALESCE(SUM(le.delta_cents), 0) "
            "FROM ledger_entries le "
            "JOIN firms f ON f.account_id = le.account_id "
            "JOIN transactions t ON t.id = le.txn_id "
            "WHERE f.founder_agent_id=? AND le.delta_cents > 0 AND t.kind='goods_purchase'",
            (int(actor_id),),
            default=0,
        )
    )
    firm_employees = int(
        _scalar(
            conn,
            "SELECT COUNT(*) FROM employments e JOIN firms f ON f.id = e.firm_id "
            "WHERE f.founder_agent_id=? AND e.end_tick IS NULL",
            (int(actor_id),),
            default=0,
        )
    )
    permits_applied = int(
        _scalar(
            conn,
            "SELECT COUNT(*) FROM events WHERE subject_type='agent' AND subject_id=? "
            "AND kind IN ('business_permit_applied','business_permit_approved','firm_founded')",
            (int(actor_id),),
            default=0,
        )
    )

    # Cognition / Pay-to-Think metrics.
    compute_spend_cents = int(
        _scalar(
            conn,
            "SELECT COALESCE(SUM(CASE WHEN le.delta_cents < 0 THEN -le.delta_cents ELSE 0 END), 0) "
            "FROM ledger_entries le "
            "JOIN accounts a ON a.id = le.account_id "
            "WHERE a.owner_type='agent' AND a.owner_id=? "
            "AND EXISTS ("
            "  SELECT 1 FROM ledger_entries le2 JOIN accounts a2 ON a2.id = le2.account_id "
            "  WHERE le2.txn_id = le.txn_id AND a2.label IN (?, ?)"
            ")",
            (int(actor_id), SYS_COMPUTE, SYS_EDUCATION),
            default=0,
        )
    )
    compute_upgrades = 0
    final_compute_tier = "local"
    if _table_exists(conn, "compute_subscriptions"):
        compute_upgrades = int(
            _scalar(
                conn,
                "SELECT COUNT(*) FROM compute_subscriptions "
                "WHERE agent_id=? AND payer_type='agent' AND tier IN ('flash','premium')",
                (int(actor_id),),
                default=0,
            )
        )
        final_compute_tier = str(
            _scalar(
                conn,
                "SELECT tier FROM compute_subscriptions WHERE agent_id=? ORDER BY id DESC LIMIT 1",
                (int(actor_id),),
                default="local",
            )
        )
    skill_xp_total = 0
    if _table_exists(conn, "agent_skills"):
        skill_xp_total = int(
            _scalar(
                conn,
                "SELECT COALESCE(SUM(xp), 0) FROM agent_skills WHERE agent_id=?",
                (int(actor_id),),
                default=0,
            )
        )
    # `engine/cognition.py` already debits compute and study costs via the ledger,
    # so `net_worth_delta_cents` is already net of `compute_spend_cents`.
    gross_cognitive_return_cents = net_worth_delta_cents + compute_spend_cents
    net_cognitive_roi_cents = net_worth_delta_cents
    cognitive_roi_bps = (
        int((net_cognitive_roi_cents * 10_000) // compute_spend_cents)
        if compute_spend_cents > 0
        else (10_000 if net_cognitive_roi_cents > 0 else 0)
    )

    reconciled = _ledger_reconciles(database)
    hashes = canonical_hashes(conn)

    # Track-specific deterministic integer scoring (0..1000 scale + exact ordinal key).
    attendance_points = (attendance_bps * 200) // 10_000  # 0..200
    wealth_ratio_bps = (
        int((final_net_worth_cents * 10_000) // max(1, initial_net_worth_cents))
        if initial_net_worth_cents > 0
        else 10_000
    )

    if scenario_slug == "bank-run-30d":
        survival_pts = 300 if alive else 0
        solvency_pts = 300 if solvency_preserved else 0
        preservation_pts = max(0, min(200, (wealth_ratio_bps * 200) // 10_000))
        score_points = survival_pts + solvency_pts + preservation_pts + attendance_points
        ordinal_key = [
            1 if reconciled else 0,
            1 if alive else 0,
            1 if solvency_preserved else 0,
            -haircut_loss_cents,
            final_net_worth_cents,
            attendance_bps,
        ]
        track_metrics: dict[str, Any] = {
            "solvency_preserved": solvency_preserved,
            "bank_haircut_loss_cents": haircut_loss_cents,
            "moved_deposits_count": moved_deposits_count,
            "final_bank_status": final_bank_status,
            "wealth_retention_bps": wealth_ratio_bps,
        }
    elif scenario_slug == "startup-survival-90d":
        survival_pts = 200 if alive else 0
        founding_pts = min(250, active_firms_founded * 200 + permits_applied * 25)
        revenue_pts = min(200, firm_revenue_cents // 5_000)
        wealth_pts = max(0, min(150, (wealth_ratio_bps * 150) // 10_000))
        score_points = survival_pts + founding_pts + revenue_pts + wealth_pts + attendance_points
        ordinal_key = [
            1 if reconciled else 0,
            1 if alive else 0,
            active_firms_founded,
            firm_revenue_cents,
            final_net_worth_cents,
            attendance_bps,
        ]
        track_metrics = {
            "permits_applied": permits_applied,
            "firms_founded": firms_founded,
            "active_firms_founded": active_firms_founded,
            "firm_bankruptcies": firm_bankruptcies,
            "firm_revenue_cents": firm_revenue_cents,
            "firm_employees": firm_employees,
        }
    elif scenario_slug == "pay-to-think-90d":
        survival_pts = 250 if alive else 0
        cognition_pts = min(200, compute_upgrades * 75 + min(50, skill_xp_total))
        roi_pts = max(0, min(350, 175 + (net_cognitive_roi_cents // 2_000)))
        score_points = survival_pts + cognition_pts + roi_pts + attendance_points
        ordinal_key = [
            1 if reconciled else 0,
            1 if alive else 0,
            net_cognitive_roi_cents,
            skill_xp_total,
            final_net_worth_cents,
            attendance_bps,
        ]
        track_metrics = {
            "compute_spend_cents": compute_spend_cents,
            "compute_upgrades": compute_upgrades,
            "final_compute_tier": final_compute_tier,
            "skill_xp_total": skill_xp_total,
            "gross_cognitive_return_cents": gross_cognitive_return_cents,
            "net_cognitive_roi_cents": net_cognitive_roi_cents,
            "cognitive_roi_bps": cognitive_roi_bps,
        }
    else:
        survival_pts = 400 if alive else 0
        wealth_pts = max(0, min(400, (wealth_ratio_bps * 400) // 10_000))
        score_points = survival_pts + wealth_pts + attendance_points
        ordinal_key = [
            1 if reconciled else 0,
            1 if alive else 0,
            final_net_worth_cents,
            attendance_bps,
        ]
        track_metrics = {
            "wealth_retention_bps": wealth_ratio_bps,
        }

    score_points = max(0, min(1000, int(score_points)))
    if not reconciled:
        score_points = 0

    return {
        "schema": SCORECARD_SCHEMA,
        "scenario_slug": scenario_slug,
        "actor_id": int(actor_id),
        "actor_name": str(actor[1]),
        "connection_id": str(connection_id),
        "ticks_requested": int(ticks_requested),
        "completed_tick": completed_tick,
        "alive": alive,
        "reconciled": reconciled,
        "score_points": score_points,
        "grade": _grade_for_points(score_points, alive=alive and reconciled),
        "ordinal_key": ordinal_key,
        "authoritative_sha256": hashes["authoritative_sha256"],
        "universal": {
            "initial_net_worth_cents": initial_net_worth_cents,
            "final_net_worth_cents": final_net_worth_cents,
            "net_worth_delta_cents": net_worth_delta_cents,
            "checking_cents": checking_cents,
            "savings_cents": savings_cents,
            "fx_cents": fx_cents,
            "equity_holdings_cents": equity_cents,
            "untraded_share_count": untraded_share_count,
            "debt_cents": debt_cents,
            "turns_attended": turns_attended,
            "turns_total": turns_total,
            "attendance_bps": attendance_bps,
            "executed_actions": executed_actions,
            "rejected_actions": rejected_actions,
            "stale_actions": stale_actions,
        },
        "track": track_metrics,
    }


def rank_scorecards(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Deterministically rank Arena entries by `(ordinal_key desc, score_points desc, agent_label asc)`."""

    def sort_key(item: dict[str, Any]) -> tuple[Any, ...]:
        sc = item.get("scorecard", item)
        ordinal = tuple(-int(v) for v in (sc.get("ordinal_key") or []))
        return (
            ordinal,
            -int(sc.get("score_points", 0)),
            str(item.get("agent_label", sc.get("actor_name", ""))),
            str(item.get("bundle_sha256", "")),
        )

    ordered = sorted(entries, key=sort_key)
    ranked: list[dict[str, Any]] = []
    for idx, entry in enumerate(ordered, start=1):
        sc = entry.get("scorecard", entry)
        ranked.append(
            {
                "rank": idx,
                "agent_label": str(entry.get("agent_label", sc.get("actor_name", ""))),
                "scenario_slug": str(sc.get("scenario_slug", "")),
                "score_points": int(sc.get("score_points", 0)),
                "grade": str(sc.get("grade", "F")),
                "alive": bool(sc.get("alive", False)),
                "reconciled": bool(sc.get("reconciled", False)),
                "final_net_worth_cents": int((sc.get("universal") or {}).get("final_net_worth_cents", 0)),
                "attendance_bps": int((sc.get("universal") or {}).get("attendance_bps", 0)),
                "bundle_sha256": str(entry.get("bundle_sha256", "")),
                "ordinal_key": list(sc.get("ordinal_key") or []),
            }
        )
    return ranked


def canonical_scorecard_json(scorecard: dict[str, Any]) -> str:
    return json.dumps(scorecard, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
