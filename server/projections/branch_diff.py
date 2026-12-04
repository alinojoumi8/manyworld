"""Deterministic, policy-filtered Multiverse branch diff projection.

Compares two read-only SQLite run stores (`base_store` and `branch_store`) in
the same lineage family, producing:
1. Tick-aligned macro metric series and summary deltas.
2. Entity fate diffs (banks, firms, citizens) + a 3D City Delta Overlay map
   keyed by `"bank:<id>"`, `"firm:<id>"`, `"agent:<id>"`.
3. First-Divergence Causal Trace rooted at the earliest diverging event on or
   after `fork_tick`, strictly filtered through `CommunicationPolicy`.
"""
from __future__ import annotations

import math
from typing import Any

from communications.policy import CommunicationPolicy, MessageField, Principal
from engine.store import Store, load_json
from server.projections.causal import build_causal_projection

MACRO_METRIC_SPECS: tuple[tuple[str, str, str, int], ...] = (
    # (metric_key, display_label, unit, favorable_sign: +1 higher better, -1 lower better, 0 neutral)
    ("gdp_proxy", "GDP proxy", "currency", 1),
    ("unemployment", "Unemployment", "ratio", -1),
    ("cpi", "CPI", "index", 0),
    ("money_supply", "Money supply", "currency", 1),
    ("sentiment", "Citizen sentiment", "score", 1),
    ("gini", "Inequality (Gini)", "ratio", -1),
    ("policy_rate", "Policy rate", "bps", 0),
    ("index", "Market index", "index", 1),
)

_PRIVATE_EVENT_KINDS = frozenset({
    "comm_message_sent",
    "comm_message_delivered",
    "comm_message_read",
    "message_sent",
    "message_delivered",
    "private_message",
    "llm_call",
    "agent_decision",
})
_REDACTED_PAYLOAD_KEYS = frozenset({
    "body",
    "body_text",
    "text",
    "message",
    "subject",
    "rationale",
    "rationale_summary",
    "prompt",
    "response",
    "content",
    "secret",
})
_SAFE_EVENT_SUMMARY_KEYS = (
    "kind",
    "label",
    "bank_id",
    "firm_id",
    "agent_id",
    "rate_bps",
    "multiplier",
    "amount_cents",
    "n_agents",
    "reason",
    "status",
)


def _finite_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _round_num(value: float | None, digits: int = 4) -> float | None:
    return round(value, digits) if value is not None else None


def _metric_direction(delta: float | None, favorable_sign: int, *, unit: str = "number") -> str:
    eps = 5e-4 if unit in {"ratio", "score"} else 1e-2
    if delta is None or abs(delta) < eps or favorable_sign == 0:
        return "neutral"
    return "improved" if (delta * favorable_sign) > 0 else "distressed"


def _load_metrics(store: Store, names: list[str], max_tick: int) -> dict[str, dict[int, float]]:
    if not names:
        return {}
    marks = ",".join("?" for _ in names)
    rows = store.query(
        f"SELECT tick, name, value FROM metrics WHERE tick<=? AND name IN ({marks}) ORDER BY tick ASC, id ASC",
        (int(max_tick), *names),
    )
    series: dict[str, dict[int, float]] = {name: {} for name in names}
    for row in rows:
        val = _finite_float(row["value"])
        if val is not None:
            series[str(row["name"])][int(row["tick"])] = val
    return series


def _latest_at_or_before(points: dict[int, float], tick: int) -> float | None:
    best_tick = -1
    best_val: float | None = None
    for t, val in points.items():
        if t <= tick and t >= best_tick:
            best_tick = t
            best_val = val
    return best_val


def _infer_fork_tick(base_meta: dict[str, Any], branch_meta: dict[str, Any]) -> int:
    base_id = str(base_meta["run_id"])
    branch_id = str(branch_meta["run_id"])
    if str(branch_meta.get("parent_run_id") or "") == base_id and branch_meta.get("fork_tick") is not None:
        return int(branch_meta["fork_tick"])
    if str(base_meta.get("parent_run_id") or "") == branch_id and base_meta.get("fork_tick") is not None:
        return int(base_meta["fork_tick"])
    if branch_meta.get("fork_tick") is not None and base_meta.get("fork_tick") is not None:
        return min(int(branch_meta["fork_tick"]), int(base_meta["fork_tick"]))
    if branch_meta.get("fork_tick") is not None:
        return int(branch_meta["fork_tick"])
    if base_meta.get("fork_tick") is not None:
        return int(base_meta["fork_tick"])
    return 0


def _build_macro_diff(
    base_store: Store,
    branch_store: Store,
    compare_tick: int,
) -> dict[str, Any]:
    bank_metric_rows = set()
    for store in (base_store, branch_store):
        for row in store.query(
            "SELECT DISTINCT name FROM metrics WHERE tick<=? AND name LIKE 'bank_reserve_ratio:%'",
            (compare_tick,),
        ):
            bank_metric_rows.add(str(row["name"]))
    dynamic_bank_metrics = sorted(bank_metric_rows)

    specs: list[tuple[str, str, str, int]] = list(MACRO_METRIC_SPECS)
    for mkey in dynamic_bank_metrics:
        bid = mkey.split(":", 1)[1]
        specs.append((mkey, f"Bank #{bid} reserve ratio", "ratio", 1))

    metric_names = [s[0] for s in specs]
    base_metrics = _load_metrics(base_store, metric_names, compare_tick)
    branch_metrics = _load_metrics(branch_store, metric_names, compare_tick)

    summary_cards: list[dict[str, Any]] = []
    for key, label, unit, favorable_sign in specs:
        base_val = _latest_at_or_before(base_metrics.get(key, {}), compare_tick)
        branch_val = _latest_at_or_before(branch_metrics.get(key, {}), compare_tick)
        if base_val is None and branch_val is None:
            continue
        delta = (branch_val - base_val) if (base_val is not None and branch_val is not None) else None
        pct_delta = (
            (delta / abs(base_val)) * 100.0
            if (delta is not None and base_val is not None and abs(base_val) > 1e-9)
            else None
        )
        summary_cards.append({
            "metric": key,
            "label": label,
            "unit": unit,
            "base_value": _round_num(base_val),
            "branch_value": _round_num(branch_val),
            "delta": _round_num(delta),
            "pct_delta": _round_num(pct_delta, 2),
            "direction": _metric_direction(delta, favorable_sign, unit=unit),
        })

    all_ticks = sorted({
        t
        for m in (base_metrics, branch_metrics)
        for points in m.values()
        for t in points.keys()
        if t <= compare_tick
    })
    series: list[dict[str, Any]] = []
    for t in all_ticks:
        base_row: dict[str, float | None] = {}
        branch_row: dict[str, float | None] = {}
        delta_row: dict[str, float | None] = {}
        for key, _, _, _ in specs:
            bv = base_metrics.get(key, {}).get(t)
            fv = branch_metrics.get(key, {}).get(t)
            if bv is None and fv is None:
                continue
            base_row[key] = _round_num(bv)
            branch_row[key] = _round_num(fv)
            delta_row[key] = _round_num(fv - bv) if (bv is not None and fv is not None) else None
        series.append({
            "tick": t,
            "base": base_row,
            "branch": branch_row,
            "delta": delta_row,
        })

    return {
        "summary_cards": summary_cards,
        "series": series,
    }


def _ledger_balances_as_of(store: Store, owner_type: str, max_tick: int) -> dict[int, int]:
    """Exact historical balance per owner as of `max_tick` via ledger_entries."""
    rows = store.query(
        "SELECT a.owner_id, COALESCE(SUM(le.delta_cents), 0) AS total_cents "
        "FROM accounts a "
        "LEFT JOIN ledger_entries le ON le.account_id=a.id AND le.tick<=? "
        "WHERE a.owner_type=? AND a.owner_id IS NOT NULL "
        "GROUP BY a.owner_id",
        (int(max_tick), owner_type),
    )
    return {int(row["owner_id"]): int(row["total_cents"] or 0) for row in rows}


def _build_entity_fate_diff(
    base_store: Store,
    branch_store: Store,
    compare_tick: int,
) -> tuple[dict[str, Any], dict[str, str]]:
    overlay_map: dict[str, str] = {}
    items: list[dict[str, Any]] = []
    counts = {"improved": 0, "distressed": 0, "unchanged": 0}

    # 1. Banks
    base_banks = {int(r["id"]): dict(r) for r in base_store.query("SELECT id, name, status, failed_tick FROM banks")}
    branch_banks = {int(r["id"]): dict(r) for r in branch_store.query("SELECT id, name, status, failed_tick FROM banks")}
    bank_ids = sorted(set(base_banks) | set(branch_banks))
    bank_ratio_keys = [f"bank_reserve_ratio:{bid}" for bid in bank_ids]
    base_bank_ratios = _load_metrics(base_store, bank_ratio_keys, compare_tick)
    branch_bank_ratios = _load_metrics(branch_store, bank_ratio_keys, compare_tick)

    for bid in bank_ids:
        b = base_banks.get(bid)
        f = branch_banks.get(bid)
        name = str((f or b)["name"])
        b_failed = bool(b and b["failed_tick"] is not None and int(b["failed_tick"]) <= compare_tick)
        f_failed = bool(f and f["failed_tick"] is not None and int(f["failed_tick"]) <= compare_tick)
        b_ratio = _latest_at_or_before(base_bank_ratios.get(f"bank_reserve_ratio:{bid}", {}), compare_tick)
        f_ratio = _latest_at_or_before(branch_bank_ratios.get(f"bank_reserve_ratio:{bid}", {}), compare_tick)
        ratio_delta = (f_ratio - b_ratio) if (b_ratio is not None and f_ratio is not None) else None

        fate = "unchanged"
        severity = 0.0
        reason = "No material change"
        if b_failed and not f_failed:
            fate = "improved"
            severity = 100.0
            reason = "Bank survived (failed in base)"
        elif not b_failed and f_failed:
            fate = "distressed"
            severity = 100.0
            reason = f"Bank failed on Day {f['failed_tick']}"
        elif ratio_delta is not None and abs(ratio_delta) >= 0.01:
            fate = "improved" if ratio_delta > 0 else "distressed"
            severity = min(90.0, abs(ratio_delta) * 100.0)
            reason = f"Reserve ratio {ratio_delta * 100:+.1f} pp"

        key = f"bank:{bid}"
        overlay_map[key] = fate
        counts[fate] += 1
        items.append({
            "key": key,
            "entity_type": "bank",
            "entity_id": bid,
            "name": name,
            "fate": fate,
            "severity": round(severity, 3),
            "base_status": "failed" if b_failed else ("open" if b else "absent"),
            "branch_status": "failed" if f_failed else ("open" if f else "absent"),
            "base_metric": _round_num(b_ratio),
            "branch_metric": _round_num(f_ratio),
            "delta_metric": _round_num(ratio_delta),
            "metric_unit": "ratio",
            "reason": reason,
        })

    # 2. Firms
    base_firms = {
        int(r["id"]): dict(r)
        for r in base_store.query("SELECT id, name, sector, status, founded_tick, bankrupt_tick FROM firms")
        if int(r["founded_tick"] or 0) <= compare_tick
    }
    branch_firms = {
        int(r["id"]): dict(r)
        for r in branch_store.query("SELECT id, name, sector, status, founded_tick, bankrupt_tick FROM firms")
        if int(r["founded_tick"] or 0) <= compare_tick
    }
    base_firm_cash = _ledger_balances_as_of(base_store, "firm", compare_tick)
    branch_firm_cash = _ledger_balances_as_of(branch_store, "firm", compare_tick)

    for fid in sorted(set(base_firms) | set(branch_firms)):
        b = base_firms.get(fid)
        f = branch_firms.get(fid)
        name = str((f or b)["name"])
        b_bankrupt = bool(b and b["bankrupt_tick"] is not None and int(b["bankrupt_tick"]) <= compare_tick)
        f_bankrupt = bool(f and f["bankrupt_tick"] is not None and int(f["bankrupt_tick"]) <= compare_tick)
        b_cash = base_firm_cash.get(fid, 0)
        f_cash = branch_firm_cash.get(fid, 0)
        cash_delta = f_cash - b_cash
        pct = (cash_delta / max(1, abs(b_cash))) * 100.0

        fate = "unchanged"
        severity = 0.0
        reason = "No material change"
        if b_bankrupt and not f_bankrupt:
            fate = "improved"
            severity = 95.0
            reason = "Firm survived (bankrupt in base)"
        elif not b_bankrupt and f_bankrupt:
            fate = "distressed"
            severity = 95.0
            reason = f"Firm bankrupt on Day {f['bankrupt_tick']}"
        elif b is None and f is not None:
            fate = "improved"
            severity = 50.0
            reason = f"New firm founded on Day {f['founded_tick']}"
        elif abs(cash_delta) >= 500 and abs(pct) >= 5.0:
            fate = "improved" if cash_delta > 0 else "distressed"
            severity = min(80.0, abs(pct))
            reason = f"Operating cash {cash_delta / 100:+.2f} ({pct:+.1f}%)"

        key = f"firm:{fid}"
        overlay_map[key] = fate
        counts[fate] += 1
        items.append({
            "key": key,
            "entity_type": "firm",
            "entity_id": fid,
            "name": name,
            "fate": fate,
            "severity": round(severity, 3),
            "base_status": "bankrupt" if b_bankrupt else (str(b["status"]) if b else "absent"),
            "branch_status": "bankrupt" if f_bankrupt else (str(f["status"]) if f else "absent"),
            "base_metric": b_cash,
            "branch_metric": f_cash,
            "delta_metric": cash_delta,
            "metric_unit": "cents",
            "reason": reason,
        })

    # 3. Citizens / Agents
    base_agents = {
        int(r["id"]): dict(r)
        for r in base_store.query(
            "SELECT id, name, employer_id, model_tier, alive, died_tick, arrived_tick FROM agents"
        )
        if int(r["arrived_tick"] or 0) <= compare_tick
    }
    branch_agents = {
        int(r["id"]): dict(r)
        for r in branch_store.query(
            "SELECT id, name, employer_id, model_tier, alive, died_tick, arrived_tick FROM agents"
        )
        if int(r["arrived_tick"] or 0) <= compare_tick
    }
    base_agent_cash = _ledger_balances_as_of(base_store, "agent", compare_tick)
    branch_agent_cash = _ledger_balances_as_of(branch_store, "agent", compare_tick)

    for aid in sorted(set(base_agents) | set(branch_agents)):
        b = base_agents.get(aid)
        f = branch_agents.get(aid)
        name = str((f or b)["name"])
        b_dead = bool(b and b["died_tick"] is not None and int(b["died_tick"]) <= compare_tick)
        f_dead = bool(f and f["died_tick"] is not None and int(f["died_tick"]) <= compare_tick)
        b_cash = base_agent_cash.get(aid, 0)
        f_cash = branch_agent_cash.get(aid, 0)
        cash_delta = f_cash - b_cash
        pct = (cash_delta / max(1, abs(b_cash))) * 100.0
        b_tier = str((b or {}).get("model_tier") or "citizen")
        f_tier = str((f or {}).get("model_tier") or "citizen")

        fate = "unchanged"
        severity = 0.0
        reason = "No material change"
        if b_dead and not f_dead:
            fate = "improved"
            severity = 90.0
            reason = "Survived (deceased in base)"
        elif not b_dead and f_dead:
            fate = "distressed"
            severity = 90.0
            reason = f"Deceased on Day {f['died_tick']}"
        elif abs(cash_delta) >= 500 and abs(pct) >= 3.0:
            fate = "improved" if cash_delta > 0 else "distressed"
            severity = min(75.0, abs(pct))
            reason = f"Liquid cash {cash_delta / 100:+.2f} ({pct:+.1f}%)"
        elif b_tier != f_tier:
            reason = f"Model tier {b_tier} → {f_tier}"
            severity = 5.0

        key = f"agent:{aid}"
        overlay_map[key] = fate
        counts[fate] += 1
        items.append({
            "key": key,
            "entity_type": "agent",
            "entity_id": aid,
            "name": name,
            "fate": fate,
            "severity": round(severity, 3),
            "base_status": "deceased" if b_dead else ("alive" if b else "absent"),
            "branch_status": "deceased" if f_dead else ("alive" if f else "absent"),
            "base_metric": b_cash,
            "branch_metric": f_cash,
            "delta_metric": cash_delta,
            "metric_unit": "cents",
            "reason": reason,
        })

    items.sort(key=lambda item: (
        0 if item["fate"] != "unchanged" else 1,
        -float(item["severity"]),
        item["entity_type"],
        int(item["entity_id"]),
    ))
    return (
        {
            "counts": counts,
            "total": len(items),
            "items": items[:200],
            "truncated": len(items) > 200,
        },
        overlay_map,
    )


def _safe_event_summary(
    store: Store,
    row: dict[str, Any] | None,
    policy: CommunicationPolicy,
    principal: Principal,
    as_of_tick: int,
) -> dict[str, Any] | None:
    if row is None:
        return None
    kind = str(row["kind"] or "")
    payload = load_json(row["payload_json"], {}) or {}
    safe_details: dict[str, Any] = {}
    if isinstance(payload, dict) and kind not in _PRIVATE_EVENT_KINDS:
        msg_id = payload.get("message_id")
        if msg_id is not None:
            # Never leak subject/body of any communication event unless BODY-authorized.
            if not policy.can_read_field(principal, int(msg_id), MessageField.BODY, as_of_tick).allowed:
                payload = {}
        for k in _SAFE_EVENT_SUMMARY_KEYS:
            if k in payload and k not in _REDACTED_PAYLOAD_KEYS and payload[k] is not None:
                val = payload[k]
                if isinstance(val, (str, int, float, bool)):
                    safe_details[k] = val
    return {
        "id": int(row["id"]),
        "tick": int(row["tick"]),
        "phase": str(row["phase"] or ""),
        "kind": kind,
        "subject_type": row["subject_type"],
        "subject_id": int(row["subject_id"]) if row["subject_id"] is not None else None,
        "details": safe_details,
    }


def _canonical_event_signature(row: dict[str, Any]) -> tuple[Any, ...]:
    return (
        int(row["tick"]),
        str(row["phase"] or ""),
        str(row["kind"] or ""),
        row["subject_type"],
        row["subject_id"],
        str(row["payload_json"] or ""),
    )


def _build_first_divergence(
    base_store: Store,
    branch_store: Store,
    principal: Principal,
    *,
    fork_tick: int,
    compare_tick: int,
    truth_audit=None,
) -> dict[str, Any]:
    base_events = [
        dict(r)
        for r in base_store.query(
            "SELECT id, tick, phase, kind, subject_type, subject_id, payload_json "
            "FROM events WHERE tick>=? AND tick<=? AND kind<>'research_checkpoint_branch' "
            "ORDER BY tick ASC, id ASC",
            (fork_tick, compare_tick),
        )
    ]
    branch_events = [
        dict(r)
        for r in branch_store.query(
            "SELECT id, tick, phase, kind, subject_type, subject_id, payload_json "
            "FROM events WHERE tick>=? AND tick<=? AND kind<>'research_checkpoint_branch' "
            "ORDER BY tick ASC, id ASC",
            (fork_tick, compare_tick),
        )
    ]

    first_base: dict[str, Any] | None = None
    first_branch: dict[str, Any] | None = None
    common = min(len(base_events), len(branch_events))
    for idx in range(common):
        if _canonical_event_signature(base_events[idx]) != _canonical_event_signature(branch_events[idx]):
            first_base = base_events[idx]
            first_branch = branch_events[idx]
            break
    if first_base is None and first_branch is None and len(base_events) != len(branch_events):
        if len(base_events) > common:
            first_base = base_events[common]
        if len(branch_events) > common:
            first_branch = branch_events[common]

    base_policy = CommunicationPolicy(base_store, truth_audit=truth_audit)
    branch_policy = CommunicationPolicy(branch_store, truth_audit=truth_audit)
    diverged = first_base is not None or first_branch is not None
    div_tick: int | None = None
    if diverged:
        ticks = [int(ev["tick"]) for ev in (first_base, first_branch) if ev is not None]
        div_tick = min(ticks)

    causal_trace = None
    causal_path = None
    if first_branch is not None:
        causal_trace = build_causal_projection(
            branch_store,
            principal,
            "event",
            int(first_branch["id"]),
            as_of_tick=compare_tick,
            depth=3,
            truth_audit=truth_audit,
        )
        causal_path = f"/api/v2/causal/event/{int(first_branch['id'])}"
    elif first_base is not None:
        causal_trace = build_causal_projection(
            base_store,
            principal,
            "event",
            int(first_base["id"]),
            as_of_tick=compare_tick,
            depth=3,
            truth_audit=truth_audit,
        )
        causal_path = f"/api/v2/causal/event/{int(first_base['id'])}"

    downstream_events: list[dict[str, Any]] = []
    if div_tick is not None:
        for row in branch_events:
            if int(row["tick"]) < div_tick:
                continue
            if str(row["kind"] or "") in _PRIVATE_EVENT_KINDS:
                continue
            downstream_events.append(
                _safe_event_summary(branch_store, row, branch_policy, principal, compare_tick)
            )
            if len(downstream_events) >= 12:
                break

    return {
        "diverged": diverged,
        "tick": div_tick,
        "base_event": _safe_event_summary(base_store, first_base, base_policy, principal, compare_tick),
        "branch_event": _safe_event_summary(branch_store, first_branch, branch_policy, principal, compare_tick),
        "causal_path": causal_path,
        "causal_trace": causal_trace,
        "downstream_events": downstream_events,
        "event_counts": {
            "base_events_since_fork": len(base_events),
            "branch_events_since_fork": len(branch_events),
        },
    }


def build_branch_diff(
    base_store: Store,
    branch_store: Store,
    principal: Principal,
    *,
    as_of_tick: int | None = None,
    truth_audit=None,
) -> dict[str, Any]:
    """Build a complete, deterministic, policy-filtered diff between two runs."""
    base_meta = dict(base_store.get_meta())
    branch_meta = dict(branch_store.get_meta())
    base_tick = int(base_meta["tick"])
    branch_tick = int(branch_meta["tick"])
    fork_tick = _infer_fork_tick(base_meta, branch_meta)
    overlap_end_tick = min(base_tick, branch_tick)
    max_available = max(base_tick, branch_tick)

    if as_of_tick is None:
        compare_tick = overlap_end_tick if overlap_end_tick > fork_tick else max_available
    else:
        compare_tick = max(0, min(int(as_of_tick), max_available))

    base_cfg = load_json(base_meta["config_json"], {}) or {}
    branch_cfg = load_json(branch_meta["config_json"], {}) or {}
    base_mv = base_cfg.get("multiverse") if isinstance(base_cfg.get("multiverse"), dict) else {}
    branch_mv = branch_cfg.get("multiverse") if isinstance(branch_cfg.get("multiverse"), dict) else {}

    macro = _build_macro_diff(base_store, branch_store, compare_tick)
    entity_fates, overlay_map = _build_entity_fate_diff(base_store, branch_store, compare_tick)
    first_divergence = _build_first_divergence(
        base_store,
        branch_store,
        principal,
        fork_tick=fork_tick,
        compare_tick=compare_tick,
        truth_audit=truth_audit,
    )

    return {
        "base": {
            "run_id": str(base_meta["run_id"]),
            "label": str(base_mv.get("label") or "Base timeline"),
            "tick": base_tick,
            "seed": int(base_meta["seed"]),
            "parent_run_id": str(base_meta["parent_run_id"]) if base_meta["parent_run_id"] else None,
            "fork_tick": int(base_meta["fork_tick"]) if base_meta["fork_tick"] is not None else None,
        },
        "branch": {
            "run_id": str(branch_meta["run_id"]),
            "label": str(branch_mv.get("label") or f"Fork @ Day {fork_tick}"),
            "tick": branch_tick,
            "seed": int(branch_meta["seed"]),
            "parent_run_id": str(branch_meta["parent_run_id"]) if branch_meta["parent_run_id"] else None,
            "fork_tick": int(branch_meta["fork_tick"]) if branch_meta["fork_tick"] is not None else None,
            "interventions": list(branch_mv.get("interventions") or []),
            "policy_overrides": dict(branch_mv.get("policy_overrides") or {}),
        },
        "fork_tick": fork_tick,
        "compare_tick": compare_tick,
        "overlap_end_tick": overlap_end_tick,
        "comparison_mode": "aligned_tick" if compare_tick <= overlap_end_tick else "branch_ahead",
        "macro": macro,
        "entity_fates": entity_fates,
        "overlay_map": overlay_map,
        "first_divergence": first_divergence,
    }
