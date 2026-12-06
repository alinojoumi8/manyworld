"""W8 firm cash-flow and public securities observations (integer minor units).

Private books are an operator/controller input; public investment observations
are built only from completed prior-day listing, execution and disclosure receipts.
"""
from __future__ import annotations

from .bank_funding import FIRM_OPERATING_KINDS
from .store import load_json

EQUITY_FUNDING_KINDS = frozenset({"equity_investment", "vc_investment", "startup_funding", "ipo_subscription"})
DEBT_KINDS = frozenset({"loan_disburse", "loan_payment", "bankruptcy_recovery", "collateral_seizure"})
CASH_FLOW_FIELDS = ("opening_cash_cents", "operating_inflow_cents", "operating_outflow_cents",
                    "equity_funding_cents", "debt_proceeds_cents", "debt_settlement_cents",
                    "other_net_cents", "closing_cash_cents")
DISCLOSED_FIELDS = ("cash_cents", "revenue_cents", "employees", "shares_outstanding",
                    "registered_ip", "active_contracts", "open_legal_matters", *CASH_FLOW_FIELDS)


def firm_cash_flow(store, account_id: int, start: int, end: int, *, ledger_frontier: int | None = None) -> dict[str, int]:
    """Classify actual legs, never treating financing or secondary trades as sales."""
    if not 0 <= start <= end:
        raise ValueError("invalid cash-flow period")
    result = dict.fromkeys(CASH_FLOW_FIELDS, 0)
    frontier = ledger_frontier if ledger_frontier is not None else store.scalar("SELECT COALESCE(MAX(id),0) FROM ledger_entries")
    result["opening_cash_cents"] = int(store.scalar(
        "SELECT COALESCE(SUM(delta_cents),0) FROM ledger_entries WHERE account_id=? AND tick<? AND id<=?",
        (account_id, start, frontier), default=0))
    for row in store.query(
        "SELECT t.kind,l.delta_cents FROM ledger_entries l JOIN transactions t ON t.id=l.txn_id "
        "WHERE l.account_id=? AND l.tick BETWEEN ? AND ? AND l.id<=? ORDER BY l.id", (account_id, start, end, frontier)):
        kind, amount = row["kind"], int(row["delta_cents"])
        if kind in FIRM_OPERATING_KINDS:
            field = "operating_inflow_cents" if amount >= 0 else "operating_outflow_cents"
        elif kind in EQUITY_FUNDING_KINDS:
            field = "equity_funding_cents"
        elif kind == "loan_disburse":
            field = "debt_proceeds_cents"
        elif kind in DEBT_KINDS:
            field = "debt_settlement_cents"
        else:
            field = "other_net_cents"
        result[field] += amount
    result["closing_cash_cents"] = sum(result.values())
    return result


def public_listings(store, decision_tick: int, currency_code: str | None = None) -> list[dict]:
    """Morning information set. Same-day disclosures/prices are not observable yet.

    No private balance, inventory, holder IDs, financing terms or loan state is
    read into the public catalog. IPO price and distinct-party executions are
    observations, not fair values; an absent observation stays absent.
    """
    boundary = int(decision_tick) - 1
    firms = store.query(
        "SELECT f.id,f.name,f.currency_code,d.id AS disclosure_id,d.tick AS disclosure_tick,"
        "d.period_start_tick,d.period_end_tick,d.facts_json,"
        "t.id AS trade_id,t.tick AS trade_tick,t.price_cents AS trade_price,"
        "i.id AS ipo_id,i.closed_tick AS ipo_tick,i.clearing_price_cents AS ipo_price "
        "FROM firms f LEFT JOIN firm_disclosures d ON d.id=(SELECT x.id FROM firm_disclosures x "
        "WHERE x.firm_id=f.id AND x.tick<=? AND x.period_start_tick>=0 "
        "AND x.period_end_tick BETWEEN x.period_start_tick AND x.tick ORDER BY x.tick DESC,x.id DESC LIMIT 1) "
        "LEFT JOIN trades t ON t.id=(SELECT x.id FROM trades x WHERE x.firm_id=f.id AND x.tick<=? "
        "AND x.buyer_id<>x.seller_id AND x.qty>0 AND x.price_cents>0 ORDER BY x.tick DESC,x.id DESC LIMIT 1) "
        "LEFT JOIN ipo_offerings i ON i.id=(SELECT x.id FROM ipo_offerings x WHERE x.firm_id=f.id "
        "AND x.closed_tick<=? AND x.shares_sold>0 AND x.clearing_price_cents>0 ORDER BY x.closed_tick DESC,x.id DESC LIMIT 1) "
        "WHERE f.listed_tick<=? AND f.founded_tick<=? AND (f.bankrupt_tick IS NULL OR f.bankrupt_tick>?) "
        "AND NOT EXISTS (SELECT 1 FROM mergers m WHERE m.target_firm_id=f.id AND m.closed_tick<=?) "
        "ORDER BY f.id", (boundary,) * 7)
    result = []
    for firm in firms:
        if currency_code is not None and firm["currency_code"] != currency_code:
            continue
        fid = firm["id"]
        price = None
        if firm["ipo_id"] is not None:
            price = (firm["ipo_tick"], firm["ipo_price"], "ipo", firm["ipo_id"])
        if firm["trade_id"] is not None and (price is None or firm["trade_tick"] >= price[0]):
            price = (firm["trade_tick"], firm["trade_price"], "trade", firm["trade_id"])
        disclosure = None
        cash_per_share = None
        if firm["disclosure_id"] is not None:
            raw = load_json(firm["facts_json"], {})
            facts = {key: raw[key] for key in DISCLOSED_FIELDS if isinstance(raw, dict) and type(raw.get(key)) is int}
            disclosure = {"id": firm["disclosure_id"], "published_tick": firm["disclosure_tick"],
                          "period_start_tick": firm["period_start_tick"], "period_end_tick": firm["period_end_tick"], "facts": facts}
            if facts.get("shares_outstanding", 0) > 0 and "cash_cents" in facts:
                cash_per_share = max(0, facts["cash_cents"] // facts["shares_outstanding"])
        result.append({"firm_id": fid, "name": firm["name"], "currency_code": firm["currency_code"],
            "information_boundary_tick": boundary, "last_price": price[1] if price else None,
            "price_observation": {"tick": price[0], "kind": price[2], "id": price[3]} if price else None,
            "disclosed_cash_per_share_cents": cash_per_share, "disclosure": disclosure})
    return result


def valuation_anchor(listing: dict) -> int:
    """Existing policy heuristic, or a strictly observable new-semantics anchor."""
    if "information_boundary_tick" in listing:
        return int(listing.get("last_price") or listing.get("disclosed_cash_per_share_cents") or 0)
    return int(listing.get("last_price") or max(int(listing.get("book_value_per_share") or 0),
                                                 int(listing.get("goods_price") or 0)))


def cancel_open_ipo_books(store, firm_id: int, tick: int) -> None:
    """Retire unclosed IPO commitments when an issuer ceases to operate."""
    store.execute("UPDATE ipo_bids SET status='cancelled' WHERE status='open' AND offering_id IN "
                  "(SELECT id FROM ipo_offerings WHERE firm_id=? AND status='building')", (firm_id,))
    store.execute("UPDATE ipo_offerings SET status='cancelled',closed_tick=? WHERE firm_id=? AND status='building'", (tick, firm_id))
