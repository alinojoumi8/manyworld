"""Deterministic, policy-filtered Multiverse branch diff projection.

Compares two read-only SQLite run stores (`base_store` and `branch_store`) in
the same lineage family at a strictly aligned committed tick (`compare_tick <=
min(base_tick, branch_tick)`), producing:
1. Tick-aligned macro metric series and summary deltas (+ optional branch-only
   continuation ticks when one branch ran ahead of a paused base).
2. Pre-fork entity fate diffs (banks, firms, citizens) using liquid accounts
   separated by currency + a 3D City Delta Overlay map keyed by
   `"bank:<id>"`, `"firm:<id>"`, `"agent:<id>"`.
3. Policy-filtered First-Divergence Causal Trace rooted at the earliest
   diverging event on or after the exact LCA `fork_tick`.
"""
from __future__ import annotations

import math
from typing import Any

from communications.policy import CommunicationPolicy, MessageField, Principal
from engine.store import Store, load_json
from server.projections.causal import build_causal_projection
from server.projections.envelope import ordinary_principal_for_store

MACRO_METRIC_SPECS: tuple[tuple[str, str, str, int], ...] = (
    ("gdp_proxy", "GDP proxy", "currency", 1),
    ("unemployment", "Unemployment", "ratio", -1),
    ("cpi", "CPI", "index", 0),
    ("money_supply", "Money supply", "currency", 1),
    ("sentiment", "Citizen sentiment", "score", 1),
    ("gini", "Inequality (Gini)", "ratio", -1),
    ("policy_rate", "Policy rate", "bps", 0),
    ("index", "Market index", "index", 1),
)

_COMMUNICATION_EVENT_KINDS = frozenset({
    "communication_queued",
    "communication_published",
    "communication_delivery_resolved",
    "communication_read",
    "comm_message_sent",
    "comm_message_delivered",
    "comm_message_read",
    "message_sent",
    "message_delivered",
    "private_message",
})
_PRIVATE_INTERNAL_EVENT_KINDS = frozenset({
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


def _fallback_fork_tick(base_meta: dict[str, Any], branch_meta: dict[str, Any]) -> int:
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
    branch_max_tick: int,
) -> dict[str, Any]:
    bank_metric_rows: set[str] = set()
    for store, cap in ((base_store, compare_tick), (branch_store, max(compare_tick, branch_max_tick))):
        for row in store.query(
            "SELECT DISTINCT name FROM metrics WHERE tick<=? AND name LIKE 'bank_reserve_ratio:%'",
            (cap,),
        ):
            bank_metric_rows.add(str(row["name"]))
    dynamic_bank_metrics = sorted(bank_metric_rows)

    specs: list[tuple[str, str, str, int]] = list(MACRO_METRIC_SPECS)
    for mkey in dynamic_bank_metrics:
        bid = mkey.split(":", 1)[1]
        specs.append((mkey, f"Bank #{bid} reserve ratio", "ratio", 1))

    metric_names = [s[0] for s in specs]
    base_metrics = _load_metrics(base_store, metric_names, compare_tick)
    branch_metrics = _load_metrics(branch_store, metric_names, max(compare_tick, branch_max_tick))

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
        if t <= max(compare_tick, branch_max_tick)
    })
    series: list[dict[str, Any]] = []
    for t in all_ticks:
        base_row: dict[str, float | None] = {}
        branch_row: dict[str, float | None] = {}
        delta_row: dict[str, float | None] = {}
        for key, _, _, _ in specs:
            bv = base_metrics.get(key, {}).get(t) if t <= compare_tick else None
            fv = branch_metrics.get(key, {}).get(t)
            if bv is None and fv is None:
                continue
            base_row[key] = _round_num(bv)
            branch_row[key] = _round_num(fv)
            delta_row[key] = _round_num(fv - bv) if (bv is not None and fv is not None) else None
        series.append({
            "tick": t,
            "aligned": t <= compare_tick,
            "base": base_row,
            "branch": branch_row,
            "delta": delta_row,
        })

    return {
        "summary_cards": summary_cards,
        "series": series,
    }


def _liquid_balances_by_currency(
    store: Store,
    owner_type: str,
    max_tick: int,
    *,
    kinds: tuple[str, ...],
) -> dict[int, dict[str, int]]:
    """Exact historical liquid cash per owner separated by currency_code.

    Uses INNER JOIN on ledger_entries <= max_tick so accounts opened/funded
    after max_tick never inject a synthetic zero balance in an earlier day.
    """
    marks = ",".join("?" for _ in kinds)
    rows = store.query(
        f"SELECT a.owner_id, COALESCE(a.currency_code, 'USD') AS currency_code, "
        "COALESCE(SUM(le.delta_cents), 0) AS total_cents "
        "FROM accounts a "
        "INNER JOIN ledger_entries le ON le.account_id=a.id AND le.tick<=? "
        f"WHERE a.owner_type=? AND a.owner_id IS NOT NULL AND a.kind IN ({marks}) "
        "GROUP BY a.owner_id, COALESCE(a.currency_code, 'USD')",
        (int(max_tick), owner_type, *kinds),
    )
    out: dict[int, dict[str, int]] = {}
    for row in rows:
        oid = int(row["owner_id"])
        cur = str(row["currency_code"] or "USD").upper()
        out.setdefault(oid, {})[cur] = int(row["total_cents"] or 0)
    return out


def _comparable_cash(
    base_balances: dict[int, dict[str, int]],
    branch_balances: dict[int, dict[str, int]],
    owner_id: int,
    preferred_currency: str = "USD",
) -> tuple[int | None, int | None, str]:
    """Compare liquid balances strictly in one shared currency; never subtract unlike currencies."""
    b_map = base_balances.get(owner_id) or {}
    f_map = branch_balances.get(owner_id) or {}
    pref = preferred_currency.upper()
    if pref in b_map and pref in f_map:
        return b_map[pref], f_map[pref], pref
    shared = sorted(set(b_map) & set(f_map))
    if shared:
        cur = shared[0]
        return b_map[cur], f_map[cur], cur
    if not b_map and not f_map:
        return 0, 0, pref
    if b_map and not f_map:
        cur = pref if pref in b_map else sorted(b_map)[0]
        return b_map[cur], 0, cur
    if f_map and not b_map:
        cur = pref if pref in f_map else sorted(f_map)[0]
        return 0, f_map[cur], cur
    # Both sides hold only disjoint currencies — never subtract unlike currencies.
    cur = pref if pref in b_map else sorted(b_map)[0]
    return b_map[cur], None, cur


def _historical_firm_status(row: dict[str, Any] | None, compare_tick: int) -> str:
    if row is None:
        return "absent"
    if row.get("bankrupt_tick") is not None and int(row["bankrupt_tick"]) <= compare_tick:
        return "bankrupt"
    if row.get("listed_tick") is not None and int(row["listed_tick"]) <= compare_tick:
        return "listed"
    return "private"


def _build_entity_fate_diff(
    base_store: Store,
    branch_store: Store,
    *,
    fork_tick: int,
    compare_tick: int,
) -> tuple[dict[str, Any], dict[str, str]]:
    overlay_map: dict[str, str] = {}
    items: list[dict[str, Any]] = []
    counts = {"improved": 0, "distressed": 0, "unchanged": 0}

    # 1. Banks (always pre-fork shared identities)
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
        if b is None and f is not None:
            fate = "improved"
            severity = 50.0
            reason = "Bank chartered only in branch"
        elif f is None and b is not None:
            fate = "distressed"
            severity = 50.0
            reason = "Bank absent in branch"
        elif b_failed and not f_failed:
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
            "currency_code": None,
            "reason": reason,
        })

    # 2. Firms: match pre-fork firms by shared ID; keep post-fork firms timeline-scoped
    # because each DB allocates auto-increment IDs independently after fork_tick.
    base_firms_all = {
        int(r["id"]): dict(r)
        for r in base_store.query(
            "SELECT id, name, sector, status, founded_tick, listed_tick, bankrupt_tick, "
            "COALESCE(currency_code, 'USD') AS currency_code FROM firms"
        )
        if int(r["founded_tick"] or 0) <= compare_tick
    }
    branch_firms_all = {
        int(r["id"]): dict(r)
        for r in branch_store.query(
            "SELECT id, name, sector, status, founded_tick, listed_tick, bankrupt_tick, "
            "COALESCE(currency_code, 'USD') AS currency_code FROM firms"
        )
        if int(r["founded_tick"] or 0) <= compare_tick
    }
    base_firm_cash = _liquid_balances_by_currency(base_store, "firm", compare_tick, kinds=("checking", "savings", "operating"))
    branch_firm_cash = _liquid_balances_by_currency(branch_store, "firm", compare_tick, kinds=("checking", "savings", "operating"))

    shared_firm_ids = sorted(
        fid for fid in (set(base_firms_all) | set(branch_firms_all))
        if (fid in base_firms_all and int(base_firms_all[fid]["founded_tick"] or 0) <= fork_tick)
        or (fid in branch_firms_all and int(branch_firms_all[fid]["founded_tick"] or 0) <= fork_tick)
    )
    for fid in shared_firm_ids:
        b = base_firms_all.get(fid)
        f = branch_firms_all.get(fid)
        if b is not None and int(b["founded_tick"] or 0) > fork_tick:
            b = None
        if f is not None and int(f["founded_tick"] or 0) > fork_tick:
            f = None
        if b is None and f is None:
            continue
        name = str((f or b)["name"])
        pref_cur = str((f or b)["currency_code"] or "USD")
        b_status = _historical_firm_status(b, compare_tick)
        f_status = _historical_firm_status(f, compare_tick)
        b_bankrupt = b_status == "bankrupt"
        f_bankrupt = f_status == "bankrupt"
        if b is not None and f is not None:
            b_cash, f_cash, cur = _comparable_cash(base_firm_cash, branch_firm_cash, fid, pref_cur)
        elif b is not None:
            b_map = base_firm_cash.get(fid) or {}
            cur = pref_cur.upper() if pref_cur.upper() in b_map else (sorted(b_map)[0] if b_map else pref_cur.upper())
            b_cash, f_cash = b_map.get(cur, 0), None
        else:
            f_map = branch_firm_cash.get(fid) or {}
            cur = pref_cur.upper() if pref_cur.upper() in f_map else (sorted(f_map)[0] if f_map else pref_cur.upper())
            b_cash, f_cash = None, f_map.get(cur, 0)
        cash_delta = (f_cash - b_cash) if (b_cash is not None and f_cash is not None) else None
        pct = (cash_delta / max(1, abs(b_cash))) * 100.0 if (cash_delta is not None and b_cash is not None) else 0.0

        fate = "unchanged"
        severity = 0.0
        reason = "No material change"
        if b is None and f is not None:
            fate = "improved"
            severity = 45.0
            reason = f"Founded on Day {f['founded_tick']} (absent in base)"
        elif f is None and b is not None:
            fate = "distressed"
            severity = 45.0
            reason = "Not present in branch"
        elif b_bankrupt and not f_bankrupt:
            fate = "improved"
            severity = 95.0
            reason = "Firm survived (bankrupt in base)"
        elif not b_bankrupt and f_bankrupt:
            fate = "distressed"
            severity = 95.0
            reason = f"Firm bankrupt on Day {f['bankrupt_tick']}"
        elif cash_delta is not None and abs(cash_delta) >= 500 and abs(pct) >= 5.0:
            fate = "improved" if cash_delta > 0 else "distressed"
            severity = min(80.0, abs(pct))
            reason = f"Operating cash ({cur}) {cash_delta / 100:+.2f} ({pct:+.1f}%)"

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
            "base_status": b_status,
            "branch_status": f_status,
            "base_metric": b_cash,
            "branch_metric": f_cash,
            "delta_metric": cash_delta,
            "metric_unit": "cents",
            "currency_code": cur,
            "reason": reason,
        })

    # Post-fork firms (timeline-scoped keys, never merged by colliding ID or placed in base overlay_map)
    for timeline, firms_dict, cash_dict, fate_tag, note in (
        ("branch", branch_firms_all, branch_firm_cash, "improved", "Founded post-fork in branch"),
        ("base", base_firms_all, base_firm_cash, "distressed", "Founded post-fork only in base"),
    ):
        for fid, row in sorted(firms_dict.items()):
            if int(row["founded_tick"] or 0) <= fork_tick:
                continue
            pref_cur = str(row["currency_code"] or "USD").upper()
            c_map = cash_dict.get(fid) or {}
            cur = pref_cur if pref_cur in c_map else (sorted(c_map)[0] if c_map else pref_cur)
            cash_val = c_map.get(cur, 0)
            st = _historical_firm_status(row, compare_tick)
            counts[fate_tag] += 1
            items.append({
                "key": f"{timeline}:firm:{fid}",
                "entity_type": "firm",
                "entity_id": fid,
                "name": str(row["name"]),
                "fate": fate_tag,
                "severity": 40.0,
                "base_status": st if timeline == "base" else "absent",
                "branch_status": st if timeline == "branch" else "absent",
                "base_metric": cash_val if timeline == "base" else None,
                "branch_metric": cash_val if timeline == "branch" else None,
                "delta_metric": None,
                "metric_unit": "cents",
                "currency_code": cur,
                "reason": f"{note} (Day {row['founded_tick']})",
            })

    # 3. Citizens / Agents: match pre-fork agents by shared ID; keep post-fork arrivals timeline-scoped.
    base_agents_all = {
        int(r["id"]): dict(r)
        for r in base_store.query(
            "SELECT id, name, employer_id, model_tier, alive, died_tick, arrived_tick FROM agents"
        )
        if int(r["arrived_tick"] or 0) <= compare_tick
    }
    branch_agents_all = {
        int(r["id"]): dict(r)
        for r in branch_store.query(
            "SELECT id, name, employer_id, model_tier, alive, died_tick, arrived_tick FROM agents"
        )
        if int(r["arrived_tick"] or 0) <= compare_tick
    }
    base_agent_cash = _liquid_balances_by_currency(base_store, "agent", compare_tick, kinds=("checking", "savings"))
    branch_agent_cash = _liquid_balances_by_currency(branch_store, "agent", compare_tick, kinds=("checking", "savings"))

    shared_agent_ids = sorted(
        aid for aid in (set(base_agents_all) | set(branch_agents_all))
        if (aid in base_agents_all and int(base_agents_all[aid]["arrived_tick"] or 0) <= fork_tick)
        or (aid in branch_agents_all and int(branch_agents_all[aid]["arrived_tick"] or 0) <= fork_tick)
    )
    for aid in shared_agent_ids:
        b = base_agents_all.get(aid)
        f = branch_agents_all.get(aid)
        if b is not None and int(b["arrived_tick"] or 0) > fork_tick:
            b = None
        if f is not None and int(f["arrived_tick"] or 0) > fork_tick:
            f = None
        if b is None and f is None:
            continue
        name = str((f or b)["name"])
        b_dead = bool(b and b["died_tick"] is not None and int(b["died_tick"]) <= compare_tick)
        f_dead = bool(f and f["died_tick"] is not None and int(f["died_tick"]) <= compare_tick)
        if b is not None and f is not None:
            b_cash, f_cash, cur = _comparable_cash(base_agent_cash, branch_agent_cash, aid, "USD")
        elif b is not None:
            b_map = base_agent_cash.get(aid) or {}
            cur = "USD" if "USD" in b_map else (sorted(b_map)[0] if b_map else "USD")
            b_cash, f_cash = b_map.get(cur, 0), None
        else:
            f_map = branch_agent_cash.get(aid) or {}
            cur = "USD" if "USD" in f_map else (sorted(f_map)[0] if f_map else "USD")
            b_cash, f_cash = None, f_map.get(cur, 0)
        cash_delta = (f_cash - b_cash) if (b_cash is not None and f_cash is not None) else None
        pct = (cash_delta / max(1, abs(b_cash))) * 100.0 if (cash_delta is not None and b_cash is not None) else 0.0
        b_tier = str((b or {}).get("model_tier") or "citizen")
        f_tier = str((f or {}).get("model_tier") or "citizen")

        fate = "unchanged"
        severity = 0.0
        reason = "No material change"
        if b is None and f is not None:
            fate = "improved"
            severity = 35.0
            reason = f"Arrived on Day {f['arrived_tick']} (absent in base)"
        elif f is None and b is not None:
            fate = "distressed"
            severity = 35.0
            reason = "Not present in branch"
        elif b_dead and not f_dead:
            fate = "improved"
            severity = 90.0
            reason = "Survived (deceased in base)"
        elif not b_dead and f_dead:
            fate = "distressed"
            severity = 90.0
            reason = f"Deceased on Day {f['died_tick']}"
        elif cash_delta is not None and abs(cash_delta) >= 500 and abs(pct) >= 3.0:
            fate = "improved" if cash_delta > 0 else "distressed"
            severity = min(75.0, abs(pct))
            reason = f"Liquid cash ({cur}) {cash_delta / 100:+.2f} ({pct:+.1f}%)"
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
            "currency_code": cur,
            "reason": reason,
        })

    # Post-fork citizen arrivals (timeline-scoped rows, kept out of shared overlay_map)
    for timeline, agents_dict, cash_dict, fate_tag, note in (
        ("branch", branch_agents_all, branch_agent_cash, "improved", "Arrived post-fork in branch"),
        ("base", base_agents_all, base_agent_cash, "distressed", "Arrived post-fork only in base"),
    ):
        for aid, row in sorted(agents_dict.items()):
            if int(row["arrived_tick"] or 0) <= fork_tick:
                continue
            c_map = cash_dict.get(aid) or {}
            cur = "USD" if "USD" in c_map else (sorted(c_map)[0] if c_map else "USD")
            cash_val = c_map.get(cur, 0)
            dead = bool(row["died_tick"] is not None and int(row["died_tick"]) <= compare_tick)
            st = "deceased" if dead else "alive"
            counts[fate_tag] += 1
            items.append({
                "key": f"{timeline}:agent:{aid}",
                "entity_type": "agent",
                "entity_id": aid,
                "name": str(row["name"]),
                "fate": fate_tag,
                "severity": 35.0,
                "base_status": st if timeline == "base" else "absent",
                "branch_status": st if timeline == "branch" else "absent",
                "base_metric": cash_val if timeline == "base" else None,
                "branch_metric": cash_val if timeline == "branch" else None,
                "delta_metric": None,
                "metric_unit": "cents",
                "currency_code": cur,
                "reason": f"{note} (Day {row['arrived_tick']})",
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


def _parse_int_id(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = int(value)
    except (TypeError, ValueError):
        return None
    return num if num > 0 else None


def _is_communication_authorized(
    row: dict[str, Any],
    policy: CommunicationPolicy,
    principal: Principal,
    as_of_tick: int,
) -> bool:
    payload = load_json(row["payload_json"], {}) or {}
    msg_id = _parse_int_id(payload.get("message_id") if isinstance(payload, dict) else None)
    if msg_id is None and str(row.get("subject_type") or "") == "message":
        msg_id = _parse_int_id(row.get("subject_id"))
    if msg_id is None:
        return False
    return bool(policy.can_read_field(principal, msg_id, MessageField.BODY, as_of_tick).allowed)


def _safe_event_summary(
    row: dict[str, Any] | None,
    policy: CommunicationPolicy,
    principal: Principal,
    as_of_tick: int,
) -> dict[str, Any] | None:
    if row is None:
        return None
    kind = str(row["kind"] or "")
    if kind in _PRIVATE_INTERNAL_EVENT_KINDS:
        return {
            "id": int(row["id"]),
            "tick": int(row["tick"]),
            "phase": str(row["phase"] or ""),
            "kind": "private_event_redacted",
            "subject_type": None,
            "subject_id": None,
            "details": {},
            "redacted": True,
        }
    if kind in _COMMUNICATION_EVENT_KINDS:
        if not _is_communication_authorized(row, policy, principal, as_of_tick):
            return {
                "id": int(row["id"]),
                "tick": int(row["tick"]),
                "phase": str(row["phase"] or ""),
                "kind": "private_communication_redacted",
                "subject_type": None,
                "subject_id": None,
                "details": {},
                "redacted": True,
            }
    payload = load_json(row["payload_json"], {}) or {}
    safe_details: dict[str, Any] = {}
    if isinstance(payload, dict):
        msg_id = _parse_int_id(payload.get("message_id"))
        if msg_id is not None and not policy.can_read_field(
            principal, msg_id, MessageField.BODY, as_of_tick
        ).allowed:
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
        "redacted": False,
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
    base_principal: Principal,
    branch_principal: Principal,
    *,
    fork_tick: int,
    compare_tick: int,
    active_run_id: str | None = None,
    truth_audit=None,
) -> dict[str, Any]:
    base_id = str(base_store.get_meta()["run_id"])
    branch_id = str(branch_store.get_meta()["run_id"])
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
    div_idx: int | None = None
    common = min(len(base_events), len(branch_events))
    for idx in range(common):
        if _canonical_event_signature(base_events[idx]) != _canonical_event_signature(branch_events[idx]):
            first_base = base_events[idx]
            first_branch = branch_events[idx]
            div_idx = idx
            break
    if first_base is None and first_branch is None and len(base_events) != len(branch_events):
        div_idx = common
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

    base_summary = _safe_event_summary(first_base, base_policy, base_principal, compare_tick)
    branch_summary = _safe_event_summary(first_branch, branch_policy, branch_principal, compare_tick)

    causal_trace = None
    causal_source_run_id: str | None = None
    if first_branch is not None and branch_summary and not branch_summary.get("redacted"):
        causal_trace = build_causal_projection(
            branch_store,
            branch_principal,
            "event",
            int(first_branch["id"]),
            as_of_tick=compare_tick,
            depth=3,
            truth_audit=truth_audit,
        )
        causal_source_run_id = branch_id
    elif first_base is not None and base_summary and not base_summary.get("redacted"):
        causal_trace = build_causal_projection(
            base_store,
            base_principal,
            "event",
            int(first_base["id"]),
            as_of_tick=compare_tick,
            depth=3,
            truth_audit=truth_audit,
        )
        causal_source_run_id = base_id

    # Only publish an active-run Evidence workspace causal_path when the event actually
    # belongs to the active run; never point /investigations?event=X at a sibling DB's ID.
    active_evidence_event_id: int | None = None
    if active_run_id is not None:
        if active_run_id == base_id and first_base is not None and base_summary and not base_summary.get("redacted"):
            active_evidence_event_id = int(first_base["id"])
        elif active_run_id == branch_id and first_branch is not None and branch_summary and not branch_summary.get("redacted"):
            active_evidence_event_id = int(first_branch["id"])
    causal_path = f"/api/v2/causal/event/{active_evidence_event_id}" if active_evidence_event_id is not None else None

    downstream_events: list[dict[str, Any]] = []
    if div_idx is not None:
        for row in branch_events[div_idx:]:
            summary = _safe_event_summary(row, branch_policy, branch_principal, compare_tick)
            if summary is None or summary.get("redacted"):
                continue
            downstream_events.append(summary)
            if len(downstream_events) >= 12:
                break

    return {
        "diverged": diverged,
        "tick": div_tick,
        "base_event": base_summary,
        "branch_event": branch_summary,
        "causal_source_run_id": causal_source_run_id,
        "active_evidence_event_id": active_evidence_event_id,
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
    principal: Principal | None = None,
    *,
    base_principal: Principal | None = None,
    branch_principal: Principal | None = None,
    as_of_tick: int | None = None,
    fork_tick: int | None = None,
    active_run_id: str | None = None,
    truth_audit=None,
) -> dict[str, Any]:
    """Build a deterministic, aligned-tick, policy-filtered diff between two runs."""
    base_meta = dict(base_store.get_meta())
    branch_meta = dict(branch_store.get_meta())
    base_tick = int(base_meta["tick"])
    branch_tick = int(branch_meta["tick"])
    resolved_fork_tick = (
        int(fork_tick) if fork_tick is not None else _fallback_fork_tick(base_meta, branch_meta)
    )
    # Strictly align comparisons to the committed overlap `min(base_tick, branch_tick)`
    # so neither store is ever queried past its own committed tick.
    overlap_end_tick = min(base_tick, branch_tick)

    if as_of_tick is None:
        compare_tick = overlap_end_tick
    else:
        compare_tick = max(0, min(int(as_of_tick), overlap_end_tick))

    comparison_mode = (
        "same_boundary_only"
        if (compare_tick <= resolved_fork_tick and branch_tick > overlap_end_tick)
        else "aligned_tick"
    )

    base_cfg = load_json(base_meta["config_json"], {}) or {}
    branch_cfg = load_json(branch_meta["config_json"], {}) or {}
    base_mv = base_cfg.get("multiverse") if isinstance(base_cfg.get("multiverse"), dict) else {}
    branch_mv = branch_cfg.get("multiverse") if isinstance(branch_cfg.get("multiverse"), dict) else {}

    # Cap historical macro series strictly at compare_tick when an explicit as_of_tick
    # was requested; retain branch-only continuation points only for live views.
    macro_branch_cap = branch_tick if as_of_tick is None else compare_tick
    macro = _build_macro_diff(base_store, branch_store, compare_tick, macro_branch_cap)
    entity_fates, overlay_map = _build_entity_fate_diff(
        base_store, branch_store, fork_tick=resolved_fork_tick, compare_tick=compare_tick
    )
    resolved_base_principal = (
        base_principal
        if base_principal is not None
        else (
            principal
            if principal is not None
            else ordinary_principal_for_store(base_store, as_of_tick=compare_tick)
        )
    )
    resolved_branch_principal = (
        branch_principal
        if branch_principal is not None
        else (
            principal
            if principal is not None
            else ordinary_principal_for_store(branch_store, as_of_tick=compare_tick)
        )
    )
    first_divergence = _build_first_divergence(
        base_store,
        branch_store,
        resolved_base_principal,
        resolved_branch_principal,
        fork_tick=resolved_fork_tick,
        compare_tick=compare_tick,
        active_run_id=active_run_id,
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
            "label": str(branch_mv.get("label") or f"Fork @ Day {resolved_fork_tick}"),
            "tick": branch_tick,
            "seed": int(branch_meta["seed"]),
            "parent_run_id": str(branch_meta["parent_run_id"]) if branch_meta["parent_run_id"] else None,
            "fork_tick": int(branch_meta["fork_tick"]) if branch_meta["fork_tick"] is not None else None,
            "interventions": list(branch_mv.get("interventions") or []),
            "policy_overrides": dict(branch_mv.get("policy_overrides") or {}),
        },
        "fork_tick": resolved_fork_tick,
        "compare_tick": compare_tick,
        "overlap_end_tick": overlap_end_tick,
        "branch_ahead_ticks": max(0, branch_tick - overlap_end_tick),
        "comparison_mode": comparison_mode,
        "macro": macro,
        "entity_fates": entity_fates,
        "overlay_map": overlay_map,
        "first_divergence": first_divergence,
    }
