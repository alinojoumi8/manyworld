"""Private operator receipt linking the issuer's existing financial journals.

Never feed this receipt to a trader or public projection. Historical holdings
are reconstructed from dated journals; the mutable cap table is used only as
an independent terminal check. Unsupported or missing evidence fails closed.
"""
from __future__ import annotations

from collections import Counter, defaultdict

from engine.firm_finance import CASH_FLOW_FIELDS, firm_cash_flow, public_listings
from engine.store import Store, load_json
from engine.semantics import FIRM_FINANCE_SEMANTICS_VERSION


def _assert_firm_leg(store, transaction_id, account_id, tick, kind, amount):
    row = store.query_one("SELECT tick,kind FROM transactions WHERE id=?", (transaction_id,))
    if row is None or (row["tick"], row["kind"]) != (tick, kind):
        raise ValueError(f"missing {kind} transaction {transaction_id}")
    legs = store.query("SELECT account_id,delta_cents FROM ledger_entries WHERE txn_id=?", (transaction_id,))
    if sum(r["delta_cents"] for r in legs) or sum(r["delta_cents"] for r in legs if r["account_id"] == account_id) != amount:
        raise ValueError(f"{kind} cash mismatch: transaction {transaction_id}")


def firm_finance_receipt(store, firm_id: int, tick: int) -> dict:
    """Read one consistent SQLite snapshot; never commit or alter the source."""
    with store.transaction_lock(), store.savepoint("read_firm_finance_receipt"):
        return _firm_finance_receipt(store, firm_id, tick)


def _firm_finance_receipt(store, firm_id: int, tick: int) -> dict:
    meta = store.get_meta()
    if type(tick) is not int or not 0 <= tick <= meta["tick"] or (meta["active_tick"] is not None and tick >= meta["active_tick"]):
        raise ValueError("firm receipt requires a committed tick")
    config = load_json(meta["config_json"], {})
    if int(config.get("engine_semantics_version", 1)) < FIRM_FINANCE_SEMANTICS_VERSION:
        raise ValueError("firm finance receipt requires Semantics 26")
    firm = store.query_one("SELECT * FROM firms WHERE id=? AND founded_tick<=?", (firm_id, tick))
    if firm is None:
        raise ValueError("firm does not exist at requested tick")
    account = firm["account_id"]
    positions = defaultdict(int)
    actions = []
    founder_issuance = 0
    ipo_shares = 0
    ipo_cash = 0
    for r in store.query("SELECT * FROM share_movements WHERE firm_id=? AND tick<=? ORDER BY id", (firm_id, tick)):
        qty = r["qty"]
        if qty <= 0:
            raise ValueError("invalid share movement quantity")
        if r["from_holder_type"] is not None:
            positions[(r["from_holder_type"], r["from_holder_id"])] -= qty
        positions[(r["to_holder_type"], r["to_holder_id"])] += qty
        if r["movement_type"] == "founder_issuance":
            founder_issuance += 1
            if r["amount_cents"]:
                _assert_firm_leg(store, r["transaction_id"], account, r["tick"], "equity_investment", r["amount_cents"])
        if r["movement_type"] == "ipo_primary_issuance":
            if r["price_cents"] * qty != r["amount_cents"]:
                raise ValueError("IPO quantity and consideration mismatch")
            _assert_firm_leg(store, r["transaction_id"], account, r["tick"], "ipo_subscription", r["amount_cents"])
            ipo_shares += qty
            ipo_cash += r["amount_cents"]
        actions.append({"source": f"share_movements:{r['id']}", "tick": r["tick"], "kind": r["movement_type"], "quantity": qty})
    if founder_issuance != 1:
        raise ValueError("exactly one recorded founder issuance is required")
    for r in store.query("SELECT * FROM funding_rounds WHERE firm_id=? AND tick<=? ORDER BY id", (firm_id, tick)):
        _assert_firm_leg(store, r["transaction_id"], account, r["tick"], "startup_funding", r["amount_cents"])
        positions[("agent", r["investor_agent_id"])] += r["shares_issued"]
        actions.append({"source": f"funding_rounds:{r['id']}", "tick": r["tick"], "kind": "primary_funding", "quantity": r["shares_issued"], "amount_cents": r["amount_cents"]})
    for r in store.query("SELECT id,tick,payload_json FROM events WHERE kind='vc_funded' AND tick<=? "
                         "AND json_extract(payload_json,'$.firm_id')=? ORDER BY id", (tick, firm_id)):
        p = load_json(r["payload_json"], {})
        _assert_firm_leg(store, p.get("transaction_id"), account, r["tick"], "vc_investment", p["amount_cents"])
        positions[("agent", p["vc_agent_id"])] += p["shares_issued"]
        actions.append({"source": f"events:{r['id']}", "tick": r["tick"], "kind": "vc_issuance", "quantity": p["shares_issued"], "amount_cents": p["amount_cents"]})
    # New-semantics fills link directly to their immutable balanced transaction.
    trade_receipts = {}
    for event in store.query("SELECT id,tick,payload_json FROM events WHERE kind='trade' AND tick<=? "
                             "AND json_extract(payload_json,'$.firm_id')=? ORDER BY id", (tick, firm_id)):
        payload = load_json(event["payload_json"], {})
        trade_id = payload.get("trade_id")
        if type(trade_id) is not int or trade_id in trade_receipts:
            raise ValueError("missing or duplicate share-trade receipt")
        trade_receipts[trade_id] = (event["tick"], payload)
    transaction_ids = set()
    for r in store.query("SELECT * FROM trades WHERE firm_id=? AND tick<=? ORDER BY id", (firm_id, tick)):
        positions[("agent", r["buyer_id"])] += r["qty"]
        positions[("agent", r["seller_id"])] -= r["qty"]
        observed = trade_receipts.pop(r["id"], None)
        if observed is None:
            raise ValueError("missing share-trade cash receipt")
        etick, payload = observed
        amount = r["qty"] * r["price_cents"]
        if etick != r["tick"] or any(payload.get(a) != r[b] for a, b in (("qty", "qty"), ("price_cents", "price_cents"), ("buyer", "buyer_id"), ("seller", "seller_id"))):
            raise ValueError("share-trade receipt differs from execution")
        tx = payload.get("transaction_id")
        buyer, seller = payload.get("buyer_account_id"), payload.get("seller_account_id")
        if tx in transaction_ids or account in (buyer, seller):
            raise ValueError("duplicate settlement or issuer cash in secondary trade")
        transaction_ids.add(tx)
        _assert_firm_leg(store, tx, account, r["tick"], "equity_trade", 0)
        expected = Counter([(buyer, -amount), (seller, amount)])
        actual = Counter((leg["account_id"], leg["delta_cents"]) for leg in store.query("SELECT account_id,delta_cents FROM ledger_entries WHERE txn_id=?", (tx,)))
        if expected != actual:
            raise ValueError("secondary trade cash does not reconcile")
        actions.append({"source": f"trades:{r['id']}", "tick": r["tick"], "kind": "secondary_trade", "quantity": r["qty"], "amount_cents": amount, "transaction_id": tx})
    if trade_receipts:
        raise ValueError("share-trade receipts have no matching execution")
    ipo = store.query_one("SELECT id,closed_tick,shares_sold,proceeds_cents FROM ipo_offerings WHERE firm_id=? AND closed_tick<=? AND shares_sold>0", (firm_id, tick))
    if (ipo_shares, ipo_cash) != ((ipo["shares_sold"], ipo["proceeds_cents"]) if ipo else (0, 0)):
        raise ValueError("IPO book does not reconcile to issued shares and proceeds")
    if any(qty < 0 for qty in positions.values()):
        raise ValueError("share journal reconstructed negative ownership")
    merger = store.query_one("SELECT id,closed_tick,price_cents,acquirer_firm_id FROM mergers WHERE target_firm_id=? AND closed_tick<=? ORDER BY closed_tick,id LIMIT 1", (firm_id, tick))
    if merger:
        receipt = store.query_one("SELECT id,payload_json FROM events WHERE kind='merger_closed' AND tick=? AND json_extract(payload_json,'$.merger_id')=?", (merger["closed_tick"], merger["id"]))
        if receipt is None:
            raise ValueError("merger lacks a closing receipt")
        payload = load_json(receipt["payload_json"], {})
        payouts = payload.get("settlement_payouts")
        if not isinstance(payouts, list) or not payouts or sum(p["quantity"] for p in payouts) != payload.get("closing_shares"):
            raise ValueError("missing reconciled merger ownership receipt")
        closing_shares = payload["closing_shares"]
        allocated = 0
        for index, payout in enumerate(payouts):
            expected = merger["price_cents"] - allocated if index == len(payouts) - 1 else merger["price_cents"] * payout["quantity"] // closing_shares
            if payout["amount_cents"] != expected or payout["quantity"] <= 0:
                raise ValueError("merger consideration allocation mismatch")
            allocated += expected
        acquirer_account = store.scalar("SELECT account_id FROM firms WHERE id=?", (merger["acquirer_firm_id"],))
        txn = payload["transaction_id"]
        _assert_firm_leg(store, txn, acquirer_account, merger["closed_tick"], "merger_close",
                         -merger["price_cents"] + sum(p["amount_cents"] for p in payouts if p["account_id"] == acquirer_account))
        expected_legs = Counter([(acquirer_account, -merger["price_cents"]), *[(p["account_id"], p["amount_cents"]) for p in payouts]])
        actual_legs = Counter((r["account_id"], r["delta_cents"]) for r in store.query("SELECT account_id,delta_cents FROM ledger_entries WHERE txn_id=?", (txn,)))
        if expected_legs != actual_legs:
            raise ValueError("merger consideration legs do not reconcile")
        actions.append({"source": f"mergers:{merger['id']}", "tick": merger["closed_tick"], "kind": "cash_merger", "amount_cents": merger["price_cents"]})
    if firm["bankrupt_tick"] is not None and firm["bankrupt_tick"] <= tick:
        actions.append({"source": f"firms:{firm_id}", "tick": firm["bankrupt_tick"], "kind": "bankruptcy_extinguishment", "quantity": sum(positions.values())})
        positions.clear()
        status = "bankrupt"
    elif merger:
        status = "acquired"  # Existing cash merger retains the historical cap table.
    else:
        status = "listed" if firm["listed_tick"] is not None and firm["listed_tick"] <= tick else "private"
    holdings = {key: qty for key, qty in positions.items() if qty}
    cash_flow = firm_cash_flow(store, account, 0, tick)
    disclosures = []
    for row in store.query("SELECT * FROM firm_disclosures WHERE firm_id=? AND tick<=? ORDER BY tick,id", (firm_id, tick)):
        event = store.query_one("SELECT id,payload_json FROM events WHERE kind='firm_disclosure_published' "
                                "AND tick=? AND json_extract(payload_json,'$.disclosure_id')=?", (row["tick"], row["id"]))
        if event is None:
            raise ValueError("missing disclosure publication receipt")
        payload = load_json(event["payload_json"], {})
        facts = load_json(row["facts_json"], {})
        frontier = payload.get("ledger_entry_frontier")
        if type(frontier) is not int or frontier < 0 or payload.get("facts") != facts:
            raise ValueError("disclosure lacks matching publication and ledger frontier")
        frontier_tick = store.scalar("SELECT tick FROM ledger_entries WHERE id=? AND account_id=?", (frontier, account)) if frontier else 0
        if row["period_end_tick"] != row["tick"] or frontier_tick is None or frontier_tick > row["tick"]:
            raise ValueError("invalid disclosure publication boundary")
        ids = load_json(row["source_event_ids_json"], [])
        sales = store.query("SELECT id,json_extract(payload_json,'$.total_cents') AS total FROM events "
                            "WHERE kind='goods_sale' AND tick BETWEEN ? AND ? AND id<? "
                            "AND json_extract(payload_json,'$.firm_id')=? ORDER BY id",
                            (row["period_start_tick"], row["period_end_tick"], event["id"], firm_id))
        if ids != [r["id"] for r in sales] or ids != payload.get("source_event_ids") or facts.get("revenue_cents") != sum(int(r["total"] or 0) for r in sales):
            raise ValueError("published revenue does not reconcile to recorded sales")
        measured = firm_cash_flow(store, account, row["period_start_tick"], row["period_end_tick"], ledger_frontier=frontier)
        if any(facts.get(key) != measured[key] for key in CASH_FLOW_FIELDS) or facts.get("cash_cents") != measured["closing_cash_cents"]:
            raise ValueError("published cash flow does not reconcile to publication frontier")
        disclosures.append({"id": row["id"], "event_id": event["id"], "published_tick": row["tick"],
                            "ledger_entry_frontier": frontier, "cash_flow": measured})
    # Credit journal: principal is distinct from cash payments plus interest.
    principal = {}
    for r in store.query("SELECT id,principal_cents FROM loans WHERE borrower_type='firm' AND borrower_id=? AND origin_tick<=? ORDER BY id", (firm_id, tick)):
        principal[r["id"]] = r["principal_cents"]
    if principal and not config.get("bank_funding"):
        raise ValueError("historical credit reconciliation requires the recorded bank funding contract")
    origin_receipts = set()
    for r in store.query("SELECT tick,payload_json FROM events WHERE kind='bank_underwriting' AND tick<=? ORDER BY id", (tick,)):
        p = load_json(r["payload_json"], {})
        loan_id = p.get("loan_id")
        if loan_id not in principal:
            continue
        if loan_id in origin_receipts or p["amount_cents"] != principal[loan_id]:
            raise ValueError("loan origination receipt mismatch")
        _assert_firm_leg(store, p["disbursement_transaction_id"], account, r["tick"], "loan_disburse", principal[loan_id])
        origin_receipts.add(loan_id)
    if origin_receipts != set(principal):
        raise ValueError("missing loan origination receipt")
    for r in store.query("SELECT tick,kind,payload_json FROM events WHERE kind IN ('bank_loan_payment','loan_default') AND tick<=? ORDER BY tick,id", (tick,)):
        p = load_json(r["payload_json"], {})
        loan_id = p.get("loan_id")
        if loan_id not in principal:
            continue
        if r["kind"] == "bank_loan_payment":
            principal[loan_id] -= p["principal_cents"]
            _assert_firm_leg(store, p["transaction_id"], account, r["tick"], "loan_payment", -p["principal_cents"] - p["interest_cents"])
            if principal[loan_id] != p["remaining_principal_cents"]:
                raise ValueError("loan principal after payment does not reconcile")
        else:
            if principal[loan_id] != p["recovered_cents"] + p["charged_off_cents"]:
                raise ValueError("default principal does not reconcile")
            if p["recovered_cents"]:
                _assert_firm_leg(store, p["recovery_transaction_id"], account, r["tick"],
                                 "bankruptcy_recovery" if p["bankruptcy"] else "collateral_seizure", -p["recovered_cents"])
            principal[loan_id] = 0
    terminal = tick == meta["tick"] and meta["active_tick"] is None
    if terminal:
        current = {(r["holder_type"], r["holder_id"]): r["qty"] for r in store.query("SELECT * FROM shares WHERE firm_id=? AND qty<>0", (firm_id,))}
        if current != holdings or sum(holdings.values()) != firm["shares_outstanding"]:
            raise ValueError("committed ownership does not reconcile")
        if cash_flow["closing_cash_cents"] != store.scalar("SELECT balance_cents FROM accounts WHERE id=?", (account,)):
            raise ValueError("committed issuer cash does not reconcile")
        actual = store.scalar("SELECT COALESCE(SUM(outstanding_cents),0) FROM loans WHERE borrower_type='firm' AND borrower_id=? AND status='active'", (firm_id,))
        if sum(principal.values()) != actual:
            raise ValueError("committed active credit principal does not reconcile")
    if any(qty < 0 for qty in principal.values()):
        raise ValueError("negative principal")
    return {"firm_id": firm_id, "as_of_tick": tick, "status": status, "currency_code": firm["currency_code"],
        "cash_flow": cash_flow, "active_principal_cents": sum(principal.values()),
        "shares_outstanding": sum(holdings.values()), "holdings": [{"type": key[0], "id": key[1], "quantity": qty} for key, qty in sorted(holdings.items())],
        "corporate_actions": sorted(actions, key=lambda x: (x["tick"], x["source"])), "disclosures": disclosures,
        "public_listing": next((x for x in public_listings(store, tick + 1) if x["firm_id"] == firm_id), None),
        "terminal_reconciled": terminal, "visibility": "operator_only",
        "limitations": ["Cash merger preserves recorded target cap table, but target is no longer tradable.", "No dividend, split-adjusted total return, or intrinsic-value inference."]}


if __name__ == "__main__":
    import argparse
    import json

    parser = argparse.ArgumentParser(description="Private read-only firm finance receipt")
    parser.add_argument("--database", required=True)
    parser.add_argument("--firm-id", required=True, type=int)
    parser.add_argument("--tick", required=True, type=int)
    args = parser.parse_args()
    source = Store(args.database, read_only=True)
    try:
        print(json.dumps(firm_finance_receipt(source, args.firm_id, args.tick), indent=2, sort_keys=True))
    finally:
        source.close()
