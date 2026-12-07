"""Read-only decision telemetry; never expose observations or private menus."""
import json
from engine.semantics import FIRM_FINANCE_SEMANTICS_VERSION
from engine.store import load_json

from .education import PRIVATE_ACTION_TYPES, PRIVATE_EVENT_TYPES, HOUSING_PRIVATE_ACTION_TYPES, housing_private_action_type, is_private_housing_event, private_action_receipt


def decision_summary(payload):
    calls = payload.get("calls", [])
    outcomes = payload.get("outcomes", [])
    selected = next((c for c in payload.get("candidates", [])
                     if c.get("id") == payload.get("selected_candidate")), {})
    return {"status": payload.get("status"), "reason": payload.get("reason"),
        "domains": payload.get("domains", ["citizen_routine"]),
        "controller": payload.get("controller", "native"),
        "candidate_count": payload.get("candidate_count", len(payload.get("candidates", []))),
        "coverage_excluded_count": len(payload.get("coverage_exclusions", [])),
        "confidence": payload.get("confidence"), "escalated": payload.get("escalated") is True,
        "confidence_meaning": "Answer concentration, not probability of economic success",
        "action_types": [a.get("type") for a in selected.get("actions", [])
                         if a.get("type") not in HOUSING_PRIVATE_ACTION_TYPES],
        "accepted": sum(o.get("ok") is True for o in outcomes), "attempted": len(outcomes),
        "provider_calls": len(calls), "cost_usd": sum(c.get("cost_usd", 0) for c in calls),
        "models": sorted({c.get("resolved_model") or c.get("requested_model", "unknown") for c in calls}),
        "latency_ms": sum(c.get("latency_ms", 0) for c in calls)}


def is_private_bank_funding_event(kind, payload):
    """New underwriting receipts contain private borrower/account evidence."""
    if kind in {"bank_underwriting", "bank_loan_payment", "bank_capital_liquidity_support"}:
        return True
    if isinstance(payload, dict) and ((kind == "loan_default" and "bank_after" in payload)
            or (kind == "liquidity_support_requested" and ("bank_funding_regime" in payload
                or "required_outflow_cents" in payload))):
        return True
    if isinstance(payload, dict) and kind in {"action_rejected", "participant_action_queued", "participant_action_replaced"}:
        action = payload.get("action")
        return (isinstance(action, dict) and action.get("type") == "apply_loan"
                and "cash_collateral_cents" in action)
    return False


# Semantics 26 links are private accounting provenance, not newly public facts.
_FIRM_FINANCE_PROVENANCE = {
    "firm_disclosure_published": {"ledger_entry_frontier"},
    "trade": {"trade_id", "transaction_id", "buyer_account_id", "seller_account_id"},
    "vc_funded": {"transaction_id"},
    "merger_closed": {"settlement_payouts", "closing_shares", "ownership_frontiers", "transaction_id"},
}


def is_private_firm_finance_event(kind, payload):
    if not isinstance(payload, dict):
        return False
    if kind == "merger_closed":
        # Legacy merger events already had transaction_id; preserve their
        # observer contract, only redact the new versioned receipt shape.
        return bool({"settlement_payouts", "ownership_frontiers", "closing_shares"} & payload.keys())
    return bool(_FIRM_FINANCE_PROVENANCE.get(kind, set()) & payload.keys())


def redact_firm_finance_provenance(kind, payload):
    if is_private_firm_finance_event(kind, payload):
        return {k: v for k, v in payload.items() if k not in _FIRM_FINANCE_PROVENANCE[kind]}
    return payload


def redact_firm_finance_action_result(store, action_type, result):
    """Expose public action status, not private or not-yet-published facts."""
    if action_type not in {"close_merger", "publish_disclosure"} or not isinstance(result, dict):
        return result
    kind, key = (("merger_closed", "merger_id") if action_type == "close_merger"
                 else ("firm_disclosure_published", "disclosure_id"))
    # An explicitly upgraded fork can retain legacy actions. Use the
    # producer's recorded event shape rather than the fork's current version.
    events = store.query("SELECT payload_json FROM events WHERE kind=? AND json_extract(payload_json,?)=?",
                         (kind, f"$.{key}", result.get(key))) if result.get(key) is not None else []
    if events:
        modern = any(is_private_firm_finance_event(kind, load_json(row["payload_json"], {})) for row in events)
    else:
        config = load_json(store.get_meta()["config_json"], {})
        modern = int(config.get("engine_semantics_version", 1)) >= FIRM_FINANCE_SEMANTICS_VERSION
    if modern:
        hidden = (_FIRM_FINANCE_PROVENANCE["merger_closed"] if action_type == "close_merger"
                  else {"facts", "ledger_entry_frontier", "source_event_ids"})
        return {key: value for key, value in result.items()
                if key not in hidden}
    return result


def uncommitted_firm_disclosure(store, kind, tick, payload):
    """A modern publication enters public views only after the day commits."""
    return (kind == "firm_disclosure_published" and isinstance(payload, dict)
            and "ledger_entry_frontier" in payload and int(tick) > int(store.tick))


def observer_event_payload(kind, payload):
    if is_private_firm_finance_event(kind, payload):
        return redact_firm_finance_provenance(kind, payload)
    if is_private_bank_funding_event(kind, payload):
        allowed = {
            "bank_underwriting": ("bank_id", "regime", "reason"),
            # The exact amount can itself reveal a fully exhausted capital wallet.
            "bank_capital_liquidity_support": ("bank_id",),
            "liquidity_support_requested": ("bank_id", "source"),
            "loan_default": ("loan_id", "bank_id", "borrower_type", "borrower_id", "charged_off_cents",
                             "recovered_cents", "net_charged_off_cents"),
        }.get(kind, ("bank_id",))
        return {**{k: payload[k] for k in allowed if isinstance(payload, dict) and k in payload},
                "visibility": "private_bank_funding"}
    if kind in PRIVATE_EVENT_TYPES:
        return {"visibility": "aggregate_only"}
    if kind == "typed_decision":
        return decision_summary(payload)
    housing_action = housing_private_action_type(kind, payload)
    if housing_action:
        return {"action": {"type": housing_action}, "visibility": "private_housing"}
    if isinstance(payload, dict) and kind in {"action_rejected", "participant_action_queued", "participant_action_replaced"}:
        action = payload.get("action")
        if isinstance(action, dict) and action.get("type") in PRIVATE_ACTION_TYPES:
            _, redacted = private_action_receipt(action["type"], None)
            return {"action": {"type": action["type"]}, "visibility": redacted["visibility"]}
    if kind == "bounded_selection":
        return {"service": payload.get("service"), "controller": payload.get("controller"),
                "provider_calls": len(payload.get("calls", [])),
                "cost_usd": sum(c.get("cost_usd", 0) for c in payload.get("calls", []))}
    if kind == "lobbying_activity" and isinstance(payload, dict) and "message_id" in payload:
        return {k: v for k, v in payload.items() if k != "message_id"}
    return payload


def build_decision_workspace(store, *, as_of_tick):
    total = store.scalar("SELECT COUNT(*) FROM events WHERE kind='typed_decision' AND tick<=?", (as_of_tick,))
    rows = store.query("SELECT id,tick,subject_id,payload_json FROM events "
        "WHERE kind='typed_decision' AND tick<=? ORDER BY tick DESC,id DESC LIMIT 200", (as_of_tick,))
    # Aggregate inside SQLite; only the bounded display window is decoded in
    # Python. Separate nested arrays avoid multiplying calls by outcomes.
    totals = dict(store.query_one("""
        SELECT COALESCE(SUM(json_array_length(payload_json, '$.calls')),0) AS provider_calls,
          COALESCE(SUM((SELECT SUM(COALESCE(json_extract(c.value,'$.cost_usd'),0))
                        FROM json_each(payload_json,'$.calls') c)),0.0) AS cost_usd,
          COALESCE(SUM((SELECT COUNT(*) FROM json_each(payload_json,'$.outcomes') o
                        WHERE json_type(o.value,'$.ok')='true')),0) AS accepted,
          COALESCE(SUM(json_array_length(payload_json,'$.outcomes')),0) AS attempted
        FROM events WHERE kind='typed_decision' AND tick<=?
        """, (as_of_tick,)))
    services = [dict(row) for row in store.query("""
        SELECT json_extract(payload_json,'$.service') AS service, COUNT(*) AS selections,
          COALESCE(SUM(json_array_length(payload_json,'$.calls')),0) AS provider_calls,
          COALESCE(SUM((SELECT SUM(COALESCE(json_extract(c.value,'$.cost_usd'),0))
                        FROM json_each(payload_json,'$.calls') c)),0.0) AS cost_usd
        FROM events WHERE kind='bounded_selection' AND tick<=?
        GROUP BY json_extract(payload_json,'$.service') ORDER BY service
        """, (as_of_tick,))]
    items = []
    for row in rows:
        payload = json.loads(row["payload_json"])
        items.append({"id": row["id"], "tick": row["tick"],
            "agent_id": None if is_private_housing_event("typed_decision", payload) else row["subject_id"],
            **decision_summary(payload)})
    return {"total": total, "window": 200, "totals": totals, "totals_scope": "all_decisions_through_as_of_tick",
        "services": services, "items": items}
