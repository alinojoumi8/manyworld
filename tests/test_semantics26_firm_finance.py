"""Known-answer disclosure boundaries and issuer cash/share receipt checks."""
from __future__ import annotations

import pytest

from engine.actions import ActionExecutor
from engine.credit import LoanTerms
from engine.firm_finance import public_listings, valuation_anchor
from engine.ledger import SYS_EXTERNAL
from research.firm_finance import firm_finance_receipt
from research.production_network_experiment import _open
from run_config import load_config
from tests.test_semantics20_estate_cases import estate_case  # noqa: F401 (pytest fixture)


@pytest.fixture
def world(tmp_path):
    w = _open(tmp_path / "world.db", load_config("runs/firm-finance-rehearsal.yaml"))
    yield w
    w.close()


def _actors(w):
    owner = w.economy.business_control.operator_at(1)
    other = w.store.scalar("SELECT id FROM agents WHERE kind='citizen' AND age>=18 AND id<>? ORDER BY id LIMIT 1", (owner,))
    account = w.economy.firms.get(1)["account_id"]
    return owner, other, account


def _listing(w, tick):
    return next(r for r in public_listings(w.store, tick) if r["firm_id"] == 1)


def _publish(w, tick, owner, firm_id=1):
    previous = w.store.active_tick
    w.store.set_meta(active_tick=tick)
    try:
        return w.economy.startups.publish_disclosure(tick, owner, firm_id)
    finally:
        w.store.set_meta(active_tick=previous)


def test_public_disclosure_uses_prior_day_and_never_live_private_books(world):
    w = world
    owner, other, account = _actors(w)
    e, s = w.economy, w.store
    # Bootstrap no execution price, no implicitly disclosed balance.
    if e.firms.get(1)["status"] == "private":
        e.firms.list_firm(0, 1, None, 10)
    first = _listing(w, 1)
    assert first["last_price"] is None and first["disclosure"] is None and valuation_anchor(first) == 0
    assert not ({"cash", "inventory", "recent_revenue_7", "book_value_per_share"} & first.keys())
    buyer = e.ledger.agent_checking_id(other)
    e.ledger.transfer(1, buyer, account, 30_000, kind="goods_purchase")
    s.log_event(1, "goods_sale", {"firm_id": 1, "total_cents": 30_000})
    executor = ActionExecutor(e)
    action = {"type":"publish_disclosure", "firm_id":1, "lookback_ticks":30}
    assert not executor.execute_action(1, owner, action)["ok"]  # Future publication outside execution.
    s.set_meta(active_tick=1)
    assert not executor.execute_action(1, other, action)["ok"]
    assert not executor.execute_action(1, owner, action, phase="MORNING")["ok"]
    disclosure = executor.execute_action(1, owner, action)
    s.set_meta(active_tick=None)
    assert disclosure["ok"]
    assert disclosure["facts"]["operating_inflow_cents"] == 30_000
    assert _listing(w, 1) == first
    s.set_meta(tick=1)
    assert not executor.execute_action(1, owner, action)["ok"]  # Cannot rewrite a committed day.
    published = _listing(w, 2)
    assert published["disclosure"]["facts"]["revenue_cents"] == 30_000
    e.ledger.transfer(2, account, e.ledger.system_account(SYS_EXTERNAL), 500, kind="production_input")
    s.update("firms", 1, inventory=999)
    assert _listing(w, 3)["disclosure"] == published["disclosure"]
    assert _listing(w, 1) == first
    assert _publish(w, 3, owner)["ok"]
    assert _listing(w, 3)["disclosure"] == published["disclosure"]
    assert _listing(w, 4)["disclosure"]["facts"]["operating_outflow_cents"] == -500
    assert e.ledger.reconcile()[0]


@pytest.mark.parametrize("orphan", [False,True])
def test_publication_events_and_disclosures_match_one_to_one(world, orphan):
    import json
    w = world
    s = w.store
    owner, _, _ = _actors(w)
    assert _publish(w, 1, owner)["ok"]
    s.set_meta(tick=1)
    assert firm_finance_receipt(s, 1, 1)["terminal_reconciled"]
    payload = json.loads(s.scalar("SELECT payload_json FROM events WHERE kind='firm_disclosure_published'"))
    if orphan:
        payload["disclosure_id"] += 10000
    s.log_event(1, "firm_disclosure_published", payload, subject_type="firm", subject_id=1)
    with pytest.raises(ValueError, match="no matching disclosure" if orphan else "duplicate or invalid disclosure"):
        firm_finance_receipt(s, 1, 1)


def test_secondary_trade_changes_ownership_not_issuer_cash_then_delisting(world):
    w = world
    e, s = w.economy, w.store
    owner, other, account = _actors(w)
    if e.firms.get(1)["status"] == "private":
        e.firms.list_firm(0, 1, None, 10)
    s.set_meta(tick=0)
    initial = firm_finance_receipt(s, 1, 0)
    e.exchange.place_order(1, owner, 1, "sell", 2, 200)
    e.exchange.place_order(1, other, 1, "buy", 2, 200)
    assert sum(fill.qty for fill in e.exchange.match_firm(1, 1)) == 2
    s.set_meta(tick=1)
    after = firm_finance_receipt(s, 1, 1)
    assert after["shares_outstanding"] == initial["shares_outstanding"]
    assert after["cash_flow"] == initial["cash_flow"]
    assert after["public_listing"]["last_price"] == 200
    assert _listing(w, 1)["last_price"] is None
    e.firms.bankrupt_firm(2, 1)
    s.set_meta(tick=2)
    closed = firm_finance_receipt(s, 1, 2)
    assert closed["public_listing"] is None and closed["shares_outstanding"] == 0
    assert closed["status"] == "bankrupt"
    assert firm_finance_receipt(s, 1, 1)["public_listing"] == after["public_listing"]
    assert firm_finance_receipt(s, 1, 1)["holdings"] == after["holdings"]
    assert e.ledger.reconcile()[0]


@pytest.mark.parametrize("version", [25, 26])
def test_trade_provenance_uses_recorded_engine_version(tmp_path, version):
    import json
    config = load_config("runs/firm-finance-rehearsal.yaml")
    config["engine_semantics_version"] = version
    w = _open(tmp_path / "world.db", config)
    try:
        e, s = w.economy, w.store
        owner, buyer, _ = _actors(w)
        e.exchange.place_order(1, owner, 1, "sell", 1, 100)
        e.exchange.place_order(1, buyer, 1, "buy", 1, 100)
        assert e.exchange.match_firm(1, 1)
        payload = json.loads(s.scalar("SELECT payload_json FROM events WHERE kind='trade'"))
        private = {"trade_id", "transaction_id", "buyer_account_id", "seller_account_id"}
        assert private & payload.keys() == (private if version == 26 else set())
    finally:
        w.close()


def test_missing_round_trip_fills_are_rejected_at_terminal_boundary(world):
    w = world
    e, s = w.economy, w.store
    owner, buyer, _ = _actors(w)
    sell = e.exchange.place_order(1, owner, 1, "sell", 2, 100)
    e.exchange.place_order(1, buyer, 1, "buy", 1, 100)
    assert e.exchange.match_firm(1, 1)
    assert s.scalar("SELECT qty_remaining FROM orders WHERE id=?", (sell,)) == 1
    e.exchange._cancel_order(sell)
    e.exchange.place_order(2, buyer, 1, "sell", 1, 100)
    e.exchange.place_order(2, owner, 1, "buy", 1, 100)
    assert e.exchange.match_firm(2, 1)
    s.set_meta(tick=2)
    assert firm_finance_receipt(s, 1, 1)["holdings"] != firm_finance_receipt(s, 1, 2)["holdings"]
    assert firm_finance_receipt(s, 1, 2)["terminal_reconciled"]
    # A disposable contradictory artifact with both missing, offsetting fills
    # still has a balanced cap table and the original order and cash records.
    s.execute("DELETE FROM trades WHERE firm_id=1")
    s.execute("DELETE FROM events WHERE kind='trade' AND json_extract(payload_json,'$.firm_id')=1")
    with pytest.raises(ValueError, match="recorded order fills"):
        firm_finance_receipt(s, 1, 2)


@pytest.mark.parametrize("side,limit", [("buy",99),("sell",101)])
def test_execution_must_respect_recorded_order_limits(world, side, limit):
    w = world
    e, s = w.economy, w.store
    owner, buyer, _ = _actors(w)
    e.exchange.place_order(1, owner, 1, "sell", 1, 100)
    e.exchange.place_order(1, buyer, 1, "buy", 1, 100)
    assert e.exchange.match_firm(1, 1)
    s.set_meta(tick=1)
    assert firm_finance_receipt(s, 1, 1)["terminal_reconciled"]
    s.execute("UPDATE orders SET limit_price_cents=? WHERE firm_id=1 AND side=?", (limit, side))
    with pytest.raises(ValueError, match="recorded order limits"):
        firm_finance_receipt(s, 1, 1)


def test_market_order_without_limit_still_reconciles(world):
    w = world
    e, s = w.economy, w.store
    owner, buyer, _ = _actors(w)
    e.exchange.place_order(1, owner, 1, "sell", 1, 100)
    e.exchange.place_order(1, buyer, 1, "buy", 1, None, order_type="market")
    assert e.exchange.match_firm(1, 1)
    s.set_meta(tick=1)
    assert firm_finance_receipt(s, 1, 1)["terminal_reconciled"]


def test_trade_receipt_rejects_other_currency_even_with_same_owners_and_amount(world):
    import json
    w = world
    e, s = w.economy, w.store
    owner, buyer, _ = _actors(w)
    e.exchange.place_order(1, owner, 1, "sell", 1, 100)
    e.exchange.place_order(1, buyer, 1, "buy", 1, 100)
    assert e.exchange.match_firm(1, 1)
    s.set_meta(tick=1)
    assert firm_finance_receipt(s, 1, 1)["terminal_reconciled"]
    eur_buyer = e.ledger.create_account("agent", buyer, "checking", currency_code="EUR", opening_cents=1000)
    eur_seller = e.ledger.create_account("agent", owner, "checking", currency_code="EUR")
    transaction = e.ledger.transfer(1, eur_buyer, eur_seller, 100, kind="equity_trade")
    event = s.query_one("SELECT id,payload_json FROM events WHERE kind='trade'")
    payload = json.loads(event["payload_json"])
    payload.update(transaction_id=transaction, buyer_account_id=eur_buyer, seller_account_id=eur_seller)
    s.update("events", event["id"], payload_json=json.dumps(payload))
    assert e.ledger.reconcile()[0]
    with pytest.raises(ValueError, match="settlement currency differs from issuer"):
        firm_finance_receipt(s, 1, 1)


def test_identical_trades_across_issuers_need_distinct_settlement_transactions(world):
    import json
    w = world
    e, s = w.economy, w.store
    owner, buyer, _ = _actors(w)
    issuer2 = e.business_control.operator_at(2)
    e.business_control.distribute_shares(0, issuer2, [(owner,1)], firm_id=2)
    e.firms.list_firm(0, 2, None, 10)
    for firm_id in (1,2):
        e.exchange.place_order(1, owner, firm_id, "sell", 1, 100)
        e.exchange.place_order(1, buyer, firm_id, "buy", 1, 100)
        assert e.exchange.match_firm(1, firm_id)
    s.set_meta(tick=1)
    assert all(firm_finance_receipt(s, fid, 1)["terminal_reconciled"] for fid in (1,2))
    first, second = s.query("SELECT id,payload_json FROM events WHERE kind='trade' ORDER BY id")
    payload = json.loads(second["payload_json"])
    payload["transaction_id"] = json.loads(first["payload_json"])["transaction_id"]
    s.update("events", second["id"], payload_json=json.dumps(payload))
    for firm_id in (1,2):
        with pytest.raises(ValueError, match="not uniquely claimed across issuers"):
            firm_finance_receipt(s, firm_id, 1)


def test_cash_credit_and_share_receipt_distinguish_operating_and_financing(world):
    w = world
    owner, other, account = _actors(w)
    e, s = w.economy, w.store
    buyer = e.ledger.agent_checking_id(other)
    bank_id = s.scalar("SELECT bank_id FROM accounts WHERE id=?", (account,))
    e.ledger.transfer(1, buyer, account, 30_000, kind="goods_purchase")
    loan = e.bank.disburse_loan(2, bank_id, "firm", 1, LoanTerms(10_000, 0, 30), collateral={"cash":1000})
    assert loan is not None
    s.set_meta(tick=2)
    receipt = firm_finance_receipt(s, 1, 2)
    assert receipt["active_principal_cents"] == 10_000
    assert receipt["cash_flow"]["operating_inflow_cents"] == 30_000
    assert receipt["cash_flow"]["debt_proceeds_cents"] == 10_000
    e.bank.process_due_loans(32)
    s.set_meta(tick=32)
    paid = firm_finance_receipt(s, 1, 32)
    assert paid["active_principal_cents"] == 0
    assert paid["cash_flow"]["debt_settlement_cents"] == -10_000
    assert firm_finance_receipt(s, 1, 2)["active_principal_cents"] == 10_000
    assert e.ledger.reconcile()[0]
    with pytest.raises(ValueError, match="committed tick"):
        firm_finance_receipt(s, 1, 33)
    s.execute("UPDATE shares SET qty=qty+1 WHERE firm_id=1")
    with pytest.raises(ValueError, match="ownership"):
        firm_finance_receipt(s, 1, 32)


def test_issuer_without_loans_still_rejects_unlinked_credit_cash(world):
    w = world
    e, s = w.economy, w.store
    _, _, account = _actors(w)
    assert firm_finance_receipt(s, 1, 0)["terminal_reconciled"]
    e.ledger.transfer(1, e.ledger.system_account(SYS_EXTERNAL), account, 10, kind="loan_disburse")
    s.set_meta(tick=1)
    with pytest.raises(ValueError, match="credit cash has no matching loan receipt"):
        firm_finance_receipt(s, 1, 1)


def test_context_cache_and_typed_menu_use_same_public_facts(world):
    from agents.decision_candidates import compile_candidates
    from agents.memory import Memory
    from agents.prompts import ContextBuilder
    from llm.decision_config import decision_policy
    from tests.test_jev_candidates import observation
    from tests.test_jev_domains import domain_config

    w = world
    e, s = w.economy, w.store
    owner, _, _ = _actors(w)
    assert _publish(w, 1, owner)["ok"]
    builder = ContextBuilder(e, Memory(s, w.config), w.config)
    direct = builder._listed_firms(2, "USD")
    e.world_state.hydrate(2, semantics_version=26)
    cached = builder._listed_firms(2, "USD")
    assert cached == direct
    e.world_state.invalidate()
    context = observation()
    context.update(tick=2, portfolio_day=True, listed_firms=[{**direct[0], "currency_code":"CAD"}])
    context["listed_firms"][0]["cash"] = 999999999
    context["listed_firms"][0]["disclosure"]["facts"]["private_bank_state"] = 777777777
    menu = compile_candidates(context, 2, decision_policy(domain_config("investment")))
    market = menu.evaluation["state"]["investment_market"]["listed_firms"][0]
    assert market["disclosure"]["published_tick"] == 1
    assert "private_bank_state" not in menu.evaluation_json and "999999999" not in menu.evaluation_json
    assert market["disclosed_cash_per_share_cents"] == direct[0]["disclosed_cash_per_share_cents"]


def test_primary_ipo_cash_and_dilution_are_dated(world):
    import json
    w = world
    e, s = w.economy, w.store
    issuer = e.business_control.operator_at(2)
    bidder = e.business_control.operator_at(1)
    executor = ActionExecutor(e)
    before = firm_finance_receipt(s, 2, 0)
    open_result = executor.execute_action(30, issuer, {"type":"open_ipo", "firm_id":2, "shares_offered":100, "reserve_price":100})
    assert open_result["ok"], open_result
    offering = open_result["offering_id"]
    assert executor.execute_action(31, bidder, {"type":"place_ipo_bid", "offering_id":offering, "qty":100, "max_price":120})["ok"]
    result = executor.execute_action(32, issuer, {"type":"close_ipo", "offering_id":offering})
    assert result["ok"], result
    s.set_meta(tick=32)
    closed = firm_finance_receipt(s, 2, 32)
    assert closed["shares_outstanding"] == before["shares_outstanding"] + 100
    assert closed["cash_flow"]["equity_funding_cents"] == before["cash_flow"]["equity_funding_cents"] + 12000
    assert closed["cash_flow"]["operating_inflow_cents"] == before["cash_flow"]["operating_inflow_cents"]
    assert closed["public_listing"]["price_observation"]["kind"] == "ipo"
    assert closed["public_listing"]["last_price"] == 120
    assert all(row["firm_id"] != 2 for row in public_listings(s, 32))
    assert firm_finance_receipt(s, 2, 31)["shares_outstanding"] == before["shares_outstanding"]
    assert e.ledger.reconcile()[0]
    event=s.query_one("SELECT id,payload_json FROM events WHERE kind='ipo' AND json_extract(payload_json,'$.offering_id')=?", (offering,))
    payload=json.loads(event["payload_json"]);payload["shares_sold"]+=1
    s.update("events",event["id"],payload_json=json.dumps(payload))
    with pytest.raises(ValueError,match="IPO event differs"):
        firm_finance_receipt(s,2,32)
    s.update("events",event["id"],payload_json=event["payload_json"])
    s.update("ipo_offerings", offering, clearing_price_cents=121)
    with pytest.raises(ValueError, match="IPO allocation reference"):
        firm_finance_receipt(s, 2, 32)
    s.update("ipo_offerings",offering,clearing_price_cents=120)
    assert firm_finance_receipt(s,2,32)["terminal_reconciled"]
    bid=s.scalar("SELECT id FROM ipo_bids WHERE offering_id=?", (offering,))
    s.update("ipo_bids",bid,max_price_cents=119)
    with pytest.raises(ValueError,match="IPO allocation reference"):
        firm_finance_receipt(s,2,32)


def test_disclosure_cash_flow_reconciles_to_publication_not_same_day_close(world):
    w = world
    owner, other, account = _actors(w)
    e, s = w.economy, w.store
    e.ledger.transfer(1, e.ledger.agent_checking_id(other), account, 30000, kind="goods_purchase")
    assert _publish(w, 1, owner)["ok"]
    e.ledger.transfer(1, account, e.ledger.system_account(SYS_EXTERNAL), 500, kind="production_input")
    s.set_meta(tick=1)
    receipt = firm_finance_receipt(s, 1, 1)
    disclosed = receipt["disclosures"][0]["cash_flow"]
    assert disclosed["closing_cash_cents"] - receipt["cash_flow"]["closing_cash_cents"] == 500
    assert disclosed["operating_outflow_cents"] == 0
    assert receipt["cash_flow"]["operating_outflow_cents"] == -500


def test_cash_merger_reconciles_holder_payouts_and_cancels_resting_orders(world):
    w = world
    e, s = w.economy, w.store
    target, acquirer = 1, 2
    acquirer_owner = e.business_control.operator_at(acquirer)
    target_owner = e.business_control.operator_at(target)
    # Use the existing approved-merger closing interface after the separate
    # competition policy has approved a declared fixture.
    proposed = e.startups.propose_merger(1, acquirer_owner, {"acquirer_firm_id":acquirer, "target_firm_id":target, "price_cents":10001})
    assert proposed["ok"]
    merger = proposed["merger_id"]
    assert e.startups.approve_merger(1, target_owner, merger)["ok"]
    s.update("mergers", merger, status="approved")
    order = e.exchange.place_order(1, acquirer_owner, target, "buy", 5, 100)
    e.exchange.place_order(1, target_owner, target, "sell", 2, 100)
    assert sum(fill.qty for fill in e.exchange.match_firm(1, target)) == 2
    assert s.scalar("SELECT status FROM orders WHERE id=?", (order,)) == "partial"
    s.set_meta(tick=1)
    before = firm_finance_receipt(s, target, 1)
    assert e.startups.close_merger(2, acquirer_owner, merger)["ok"]
    assert s.scalar("SELECT status FROM orders WHERE id=?", (order,)) == "cancelled"
    assert not s.scalar("SELECT SUM(qty_remaining) FROM orders WHERE firm_id=? AND status IN ('open','partial')", (target,))
    assert not e.exchange.match_firm(2, target)
    s.set_meta(tick=2)
    after = firm_finance_receipt(s, target, 2)
    assert after["status"] == "acquired" and after["public_listing"] is None
    assert after["holdings"] == before["holdings"]  # Existing non-tradable cap-table contract.
    assert any(row["kind"] == "cash_merger" and row["amount_cents"] == 10001 for row in after["corporate_actions"])
    assert firm_finance_receipt(s, target, 1)["public_listing"] == before["public_listing"]
    # A later same-day succession receipt may change the retained cap table,
    # but cannot retroactively change who was paid at closing.
    beneficiary = s.scalar("SELECT id FROM agents WHERE kind='citizen' AND id<>? AND age>=18 ORDER BY id LIMIT 1", (target_owner,))
    e.business_control.distribute_shares(2, target_owner, [(beneficiary, 1)], firm_id=target)
    later = firm_finance_receipt(s, target, 2)
    assert later["holdings"] != after["holdings"]
    assert not e.startups.close_merger(3, acquirer_owner, merger)["ok"]
    assert _publish(w,3,target_owner,target) == {"ok":False,"reason":"firm is no longer operating"}
    assert e.ledger.reconcile()[0]


def test_merger_currency_must_match_agreement_and_actual_settlements(world):
    w = world
    e, s = w.economy, w.store
    owner, _, _ = _actors(w)
    acquirer = e.business_control.operator_at(2)
    terms = {"acquirer_firm_id":2, "target_firm_id":1, "price_cents":10001}
    assert not e.startups.propose_merger(1, acquirer, {**terms, "currency_code":"CAD"})["ok"]
    assert not s.scalar("SELECT COUNT(*) FROM mergers")
    proposal = e.startups.propose_merger(1, acquirer, terms)
    assert proposal["ok"]
    merger = proposal["merger_id"]
    assert e.startups.approve_merger(1, owner, merger)["ok"]
    s.update("mergers", merger, status="approved", currency_code="CAD")
    assert not e.startups.close_merger(2, acquirer, merger)["ok"]
    assert s.scalar("SELECT status FROM mergers WHERE id=?", (merger,)) == "approved"
    assert not s.scalar("SELECT COUNT(*) FROM transactions WHERE kind='merger_close'")
    s.update("mergers", merger, currency_code="USD")
    assert e.startups.close_merger(2, acquirer, merger)["ok"]
    s.set_meta(tick=2)
    assert firm_finance_receipt(s, 1, 2)["terminal_reconciled"]
    s.update("mergers", merger, currency_code="CAD")
    with pytest.raises(ValueError, match="currency differs from the agreement"):
        firm_finance_receipt(s, 1, 2)


def test_merger_defaults_to_eur_and_pays_escheated_treasury_shares(world):
    import json
    from engine.ledger import SYS_GOV
    from tests.test_credit_semantics7 import _make_agent, _make_bank
    w = world
    e, s = w.economy, w.store
    bank, _, _ = _make_bank(e, "EUR")
    owner, owner_account = _make_agent(e, bank, "EUR", "EUR target controller")
    acquirer, acquirer_account = _make_agent(e, bank, "EUR", "EUR acquirer controller")
    for actor, account in ((owner,owner_account),(acquirer,acquirer_account)):
        e.households.register_person(0, actor, "genesis")
        e.ledger.transfer(1, e.ledger.system_account(SYS_EXTERNAL, currency_code="EUR"), account, 100000)
    target = e.firms.found_firm(1, owner, "EUR target", "services", shares=2)
    buyer = e.firms.found_firm(1, acquirer, "EUR buyer", "services", opening_capital_cents=10000)
    treasury = e.ledger.system_account(SYS_GOV, currency_code="EUR")
    # One share goes to a living beneficiary; the other is a real escheat receipt.
    e.business_control.distribute_shares(1, owner, [(acquirer,1),(None,1)], firm_id=target)
    terms = {"acquirer_firm_id":buyer, "target_firm_id":target, "price_cents":1}
    executor = ActionExecutor(e)
    assert not executor.execute_action(1, acquirer, {"type":"propose_merger", **terms, "currency_code":"USD"})["ok"]
    proposal = executor.execute_action(1, acquirer, {"type":"propose_merger", **terms})
    assert proposal["ok"]
    merger = proposal["merger_id"]
    assert s.scalar("SELECT currency_code FROM mergers WHERE id=?", (merger,)) == "EUR"
    assert e.startups.approve_merger(1, owner, merger)["ok"]
    s.update("mergers", merger, status="approved")
    before = e.ledger.balance(treasury)
    assert e.startups.close_merger(2, acquirer, merger)["ok"]
    s.set_meta(tick=2)
    assert firm_finance_receipt(s, target, 2)["terminal_reconciled"]
    payload = json.loads(s.scalar("SELECT payload_json FROM events WHERE kind='merger_closed'"))
    escheat = next(p for p in payload["settlement_payouts"] if p["holder_type"]=="system")
    assert (escheat["holder_id"],escheat["account_id"],escheat["amount_cents"]) == (0,treasury,1)
    assert e.ledger.balance(treasury)==before+1
    assert s.scalar("SELECT COUNT(*) FROM ledger_entries WHERE txn_id=? AND delta_cents=0", (payload["transaction_id"],))==1
    assert e.ledger.reconcile()[0]


def test_eur_merger_pays_holder_with_usd_primary_and_existing_eur_checking(world):
    from tests.test_credit_semantics7 import _make_agent, _make_bank
    w = world
    e, s = w.economy, w.store
    _, holder, _ = _actors(w)
    primary = e.ledger.agent_checking_id(holder)
    assert s.scalar("SELECT currency_code FROM accounts WHERE id=?", (primary,)) == "USD"
    bank, _, _ = _make_bank(e, "EUR")
    eur_wallet = e.ledger.create_account("agent", holder, "checking", bank_id=bank,
                                         currency_code="EUR", label="retained EUR checking")
    owner, owner_account = _make_agent(e, bank, "EUR", "EUR target")
    acquirer, acquirer_account = _make_agent(e, bank, "EUR", "EUR buyer")
    for actor, aid in ((owner, owner_account), (acquirer, acquirer_account)):
        e.households.register_person(0, actor, "genesis")
        e.ledger.transfer(1, e.ledger.system_account(SYS_EXTERNAL, currency_code="EUR"), aid, 100000)
    target = e.firms.found_firm(1, owner, "Target with foreign heir", "services")
    buyer = e.firms.found_firm(1, acquirer, "EUR cash buyer", "services", opening_capital_cents=10000)
    e.business_control.distribute_shares(1, owner, [(holder,1)], firm_id=target)
    merger = e.startups.propose_merger(1, acquirer, {"acquirer_firm_id":buyer, "target_firm_id":target,
        "price_cents":1000})["merger_id"]
    assert e.startups.approve_merger(1, owner, merger)["ok"]
    s.update("mergers", merger, status="approved")
    before_primary, before_eur = e.ledger.balance(primary), e.ledger.balance(eur_wallet)
    assert e.startups.close_merger(2, acquirer, merger)["ok"]
    s.set_meta(tick=2)
    assert e.ledger.balance(primary) == before_primary
    assert e.ledger.balance(eur_wallet) == before_eur + 1000
    assert firm_finance_receipt(s, target, 2)["terminal_reconciled"]
    assert e.ledger.reconcile()[0]


def test_acquired_status_needs_merger_and_closing_event(world):
    w = world
    e, s = w.economy, w.store
    owner, _, _ = _actors(w)
    acquirer = e.business_control.operator_at(2)
    merger = e.startups.propose_merger(1, acquirer, {"acquirer_firm_id":2,"target_firm_id":1,"price_cents":1000})["merger_id"]
    assert e.startups.approve_merger(1, owner, merger)["ok"]
    s.update("mergers", merger, status="approved")
    assert e.startups.close_merger(2, acquirer, merger)["ok"]
    s.set_meta(tick=2)
    assert firm_finance_receipt(s, 1, 2)["terminal_reconciled"]
    s.update("mergers", merger, closed_tick=None)
    with pytest.raises(ValueError, match="target closing event lacks a matching merger"):
        firm_finance_receipt(s, 1, 2)
    s.update("mergers", merger, closed_tick=2)
    assert firm_finance_receipt(s, 1, 2)["terminal_reconciled"]
    s.execute("DELETE FROM events WHERE kind='merger_closed'")
    with pytest.raises(ValueError, match="exactly one dated closing receipt"):
        firm_finance_receipt(s, 1, 2)


def test_usd_merger_pays_real_escheated_position(world):
    w = world
    e, s = w.economy, w.store
    owner, _, _ = _actors(w)
    acquirer = e.business_control.operator_at(2)
    holder = s.scalar("SELECT holder_id FROM shares WHERE firm_id=1 AND holder_type='agent' AND holder_id<>? AND qty>0 ORDER BY id LIMIT 1", (owner,))
    e.business_control.distribute_shares(1, holder, [(None,1)], firm_id=1)
    merger = e.startups.propose_merger(1, acquirer, {"acquirer_firm_id":2,"target_firm_id":1,"price_cents":10000})["merger_id"]
    assert e.startups.approve_merger(1, owner, merger)["ok"]
    s.update("mergers", merger, status="approved")
    assert e.startups.close_merger(2, acquirer, merger)["ok"]
    s.set_meta(tick=2)
    assert firm_finance_receipt(s, 1, 2)["terminal_reconciled"]


@pytest.mark.parametrize("different_merger", [False, True])
def test_duplicate_merger_closing_receipts_reject_distinct_balanced_payments(world, different_merger):
    import json
    from engine.ledger import Leg
    w = world
    e, s = w.economy, w.store
    owner, _, _ = _actors(w)
    acquirer = e.business_control.operator_at(2)
    merger = e.startups.propose_merger(1, acquirer, {"acquirer_firm_id":2, "target_firm_id":1,
        "price_cents":10001})["merger_id"]
    assert e.startups.approve_merger(1, owner, merger)["ok"]
    s.update("mergers", merger, status="approved")
    assert e.startups.close_merger(2, acquirer, merger)["ok"]
    s.set_meta(tick=2)
    assert firm_finance_receipt(s, 1, 2)["terminal_reconciled"]
    payload = json.loads(s.scalar("SELECT payload_json FROM events WHERE kind='merger_closed'"))
    legs = [Leg(r["account_id"], r["delta_cents"]) for r in s.query(
        "SELECT account_id,delta_cents FROM ledger_entries WHERE txn_id=?", (payload["transaction_id"],))]
    if different_merger:
        duplicate = dict(s.query_one("SELECT * FROM mergers WHERE id=?", (merger,)))
        duplicate.pop("id")
        duplicate.update(acquirer_firm_id=3, proposer_agent_id=e.business_control.operator_at(3))
        source = e.firms.get(3)["account_id"]
        legs = [Leg(source if leg.delta_cents < 0 else leg.account_id, leg.delta_cents) for leg in legs]
        payload["acquirer_firm_id"] = 3
        payload["merger_id"] = s.insert("mergers", **duplicate)
    payload["transaction_id"] = e.ledger.post(2, "merger_close", legs)
    s.log_event(2, "merger_closed", payload)
    assert e.ledger.reconcile()[0]
    with pytest.raises(ValueError, match="multiple dated merger closings" if different_merger else "exactly one dated closing receipt"):
        firm_finance_receipt(s, 1, 2)


@pytest.mark.parametrize("field,value", [("target_firm_id",3),("acquirer_firm_id",3),("price_cents",999)])
def test_merger_closing_event_must_match_agreement(world, field, value):
    import json
    w = world
    e,s = w.economy,w.store
    owner, _, _ = _actors(w)
    acquirer = e.business_control.operator_at(2)
    merger = e.startups.propose_merger(1, acquirer, {"acquirer_firm_id":2,"target_firm_id":1,"price_cents":1000})["merger_id"]
    assert e.startups.approve_merger(1, owner, merger)["ok"]
    s.update("mergers", merger, status="approved")
    assert e.startups.close_merger(2, acquirer, merger)["ok"]
    s.set_meta(tick=2)
    assert firm_finance_receipt(s, 1, 2)["terminal_reconciled"]
    row = s.query_one("SELECT id,payload_json FROM events WHERE kind='merger_closed'")
    payload = json.loads(row["payload_json"])
    payload[field] = value
    s.update("events", row["id"], payload_json=json.dumps(payload))
    with pytest.raises(ValueError, match="closing event parties or consideration"):
        firm_finance_receipt(s, 1, 2)


def test_merger_frontier_cannot_use_inheritance_that_happened_after_closing(world):
    w = world
    e, s = w.economy, w.store
    owner, _, _ = _actors(w)
    acquirer = e.business_control.operator_at(2)
    a, b = [r["id"] for r in s.query(
        "SELECT id FROM agents WHERE kind='citizen' AND id NOT IN "
        "(SELECT holder_id FROM shares WHERE firm_id=1 AND holder_type='agent') ORDER BY id LIMIT 2")]
    merger = e.startups.propose_merger(1, acquirer, {"acquirer_firm_id":2,"target_firm_id":1,"price_cents":1000})["merger_id"]
    assert e.startups.approve_merger(1, owner, merger)["ok"]
    s.update("mergers", merger, status="approved")
    # Contradictory disposable artifact: pre-close round trip has no opening shares.
    e.exchange._adjust_shares(1, "agent", a, 1)
    for seller, buyer in ((a,b),(b,a)):
        e.exchange.place_order(2, seller, 1, "sell", 1, 100)
        e.exchange.place_order(2, buyer, 1, "buy", 1, 100)
        assert e.exchange.match_firm(2, 1)
    e.exchange._adjust_shares(1, "agent", a, -1)
    assert e.startups.close_merger(2, acquirer, merger)["ok"]
    # The closing payout is valid for the retained cap table, but the later
    # succession cannot supply the earlier round-trip sale.
    e.business_control.distribute_shares(2, owner, [(a,1)], firm_id=1)
    s.set_meta(tick=2)
    with pytest.raises(ValueError, match="impossible ownership at merger frontier"):
        firm_finance_receipt(s, 1, 2)


def test_merger_replay_ignores_intervening_offline_report(tmp_path):
    from copy import deepcopy
    from reports.generate import generate_report
    from research.firm_finance_experiment import _script
    from research.production_network_experiment import _advance, _declare
    from world.replay_verify import verify_replay

    config = load_config("runs/firm-finance-rehearsal.yaml")

    def prepare(w):
        baseline = _declare(w)
        e, s = w.economy, w.store
        owner, acquirer = baseline["owners"][:2]
        merger = e.startups.propose_merger(0, acquirer, {
            "acquirer_firm_id":2, "target_firm_id":1, "price_cents":10001})["merger_id"]
        assert e.startups.approve_merger(0, owner, merger)["ok"]
        s.update("mergers", merger, status="approved")
        return baseline, acquirer, merger

    source_path, replay_path = tmp_path / "source.db", tmp_path / "replay.db"
    source = _open(source_path, deepcopy(config))
    try:
        baseline, acquirer, merger = prepare(source)
        _script(source, baseline, 4)

        def decide(ctx):
            action = ({"type":"close_merger", "merger_id":merger}
                      if ctx["tick"] == 2 and ctx["agent"]["id"] == acquirer else {"type":"do_nothing"})
            return {"reasoning":"Declared merger replay fixture", "actions":[action]}

        for purpose in ("decision", "citizen", "founder"):
            source.gateway.scripted.register(purpose, decide)
        _advance(source)
        generate_report(source.store, out_dir=str(tmp_path / "report"))
        assert source.store.scalar("SELECT COUNT(*) FROM events WHERE kind='report_generated'") == 1
        _advance(source)
        assert source.store.scalar("SELECT status FROM mergers WHERE id=?", (merger,)) == "closed"
        expected = firm_finance_receipt(source.store, 1, 2)
    finally:
        source.close()

    replay = _open(replay_path, {**deepcopy(config), "replay_source_path":str(source_path)}, replay=True)
    try:
        assert prepare(replay) == (baseline, acquirer, merger)
        _advance(replay)
        _advance(replay)
        assert not replay.store.scalar("SELECT COUNT(*) FROM events WHERE kind='report_generated'")
        assert firm_finance_receipt(replay.store, 1, 2) == expected
    finally:
        replay.close()
    assert verify_replay(source_path, replay_path)["exact"]


def test_founder_only_publication_choice_and_funding_round(world):
    import json
    from copy import deepcopy
    from agents.decision_candidates import compile_candidates
    from agents.domain_options import options_for
    from agents.memory import Memory
    from agents.participant import ParticipantService
    from agents.policies import founder_decision
    from agents.prompts import ContextBuilder
    from llm.decision_config import decision_policy
    from tests.test_jev_candidates import observation
    from tests.test_jev_domains import domain_config

    w = world
    e, s = w.economy, w.store
    listed_owner, outsider, _ = _actors(w)
    builder = w.runtime.ctx
    context = builder.build(s.query_one("SELECT * FROM agents WHERE id=?", (listed_owner,)), 1, read_only=True)
    assert context["firm_finance_rules"] is True
    assert context["firm_disclosure_action"]["firm_id"] == 1
    other_context = builder.build(s.query_one("SELECT * FROM agents WHERE id=?", (outsider,)), 1, read_only=True)
    assert not other_context.get("firm_disclosure_action")
    assert any(a["type"] == "publish_disclosure" for a in founder_decision(context)["actions"])
    participant = ParticipantService(s, builder, w.config)
    descriptor = next(a for a in participant.action_catalog(listed_owner) if a["type"] == "publish_disclosure")
    assert descriptor["enabled"]
    assert participant.normalize_action(listed_owner, descriptor["action"]) == context["firm_disclosure_action"]
    assert not any(a["type"] == "publish_disclosure" for a in participant.action_catalog(outsider))
    typed_config = deepcopy(w.config)
    typed_config["llm"]["decision_policy"] = domain_config("mergers_ip")["llm"]["decision_policy"]
    typed_config["llm"]["decision_policy"]["strategic_review_interval_ticks"] = 0
    typed_builder = ContextBuilder(e, Memory(s, typed_config), typed_config)
    menu_context = typed_builder.build(s.query_one("SELECT * FROM agents WHERE id=?", (listed_owner,)), 1, read_only=True)
    policy = decision_policy(typed_config)
    options, _ = options_for(menu_context, policy)
    assert any(a == context["firm_disclosure_action"] for c in options for a in c["actions"])
    # A production decision correctly retains its existing route. Isolate the
    # prepared disclosure to verify it can also compile in a delegated menu.
    isolated = observation()
    isolated["firm_disclosure_action"] = context["firm_disclosure_action"]
    isolated["prepared_decision_options"] = [
        option for option in menu_context["prepared_decision_options"]
        if option["action"] == context["firm_disclosure_action"]
    ]
    menu = compile_candidates(isolated, isolated["tick"], policy)
    assert any(a == context["firm_disclosure_action"] for c in menu.candidates for a in c["actions"])

    issuer = e.business_control.operator_at(2)
    investor = s.scalar("SELECT id FROM agents WHERE role='vc_partner'")
    lawyer = s.scalar("SELECT id FROM agents WHERE role='lawyer'")
    before = firm_finance_receipt(s, 2, 0)
    proposal = e.startups.propose_term_sheet(1, investor, {"firm_id":2, "instrument_type":"common_equity",
        "amount_cents":10000, "equity_bps":2000, "pre_money_cents":40000})
    assert proposal["ok"], proposal
    sheet = proposal["term_sheet_id"]
    assert e.startups.accept_term_sheet(1, issuer, sheet)["ok"]
    assert e.startups.run_due_diligence(1, lawyer, sheet)["ok"]
    close = e.startups.close_funding_round(2, investor, sheet)
    assert close["ok"], close
    s.set_meta(tick=2)
    receipt = firm_finance_receipt(s, 2, 2)
    assert receipt["shares_outstanding"] == before["shares_outstanding"] + 250
    assert receipt["cash_flow"]["equity_funding_cents"] == before["cash_flow"]["equity_funding_cents"] + 10000
    assert receipt["cash_flow"]["operating_inflow_cents"] == before["cash_flow"]["operating_inflow_cents"]
    assert receipt["public_listing"] is None
    assert e.ledger.reconcile()[0]
    event=s.query_one("SELECT id,payload_json FROM events WHERE kind='funding_round_closed'")
    payload=json.loads(event["payload_json"]);payload["amount_cents"]+=1
    s.update("events",event["id"],payload_json=json.dumps(payload))
    with pytest.raises(ValueError,match="primary issuance event differs"):
        firm_finance_receipt(s,2,2)
    s.update("events",event["id"],payload_json=event["payload_json"])
    s.update("funding_rounds", close["funding_round_id"], currency_code="EUR")
    with pytest.raises(ValueError, match="primary funding currency"):
        firm_finance_receipt(s, 2, 2)
    s.update("funding_rounds",close["funding_round_id"],currency_code="USD")
    assert firm_finance_receipt(s,2,2)["terminal_reconciled"]
    s.update("term_sheets",sheet,currency_code="EUR")
    with pytest.raises(ValueError,match="primary funding currency differs from recorded agreement"):
        firm_finance_receipt(s,2,2)
    s.update("term_sheets",sheet,currency_code="USD",amount_cents=9999)
    with pytest.raises(ValueError,match="primary funding terms"):
        firm_finance_receipt(s,2,2)


def test_term_sheet_currency_is_checked_before_proposal_and_settlement(world):
    w = world
    e, s = w.economy, w.store
    issuer = e.business_control.operator_at(2)
    investor = s.scalar("SELECT id FROM agents WHERE role='vc_partner'")
    lawyer = s.scalar("SELECT id FROM agents WHERE role='lawyer'")
    terms = {"firm_id":2, "instrument_type":"common_equity", "amount_cents":10000,
             "equity_bps":2000, "pre_money_cents":40000}
    assert not e.startups.propose_term_sheet(1, investor, {**terms, "currency_code":"EUR"})["ok"]
    sheet = e.startups.propose_term_sheet(1, investor, terms)["term_sheet_id"]
    assert e.startups.accept_term_sheet(1, issuer, sheet)["ok"]
    assert e.startups.run_due_diligence(1, lawyer, sheet)["ok"]
    s.update("term_sheets", sheet, currency_code="EUR")
    before = dict(e.firms.get(2))
    balance = e.ledger.balance(before["account_id"])
    assert not e.startups.close_funding_round(2, investor, sheet)["ok"]
    assert dict(e.firms.get(2)) == before and e.ledger.balance(before["account_id"]) == balance
    assert not s.scalar("SELECT COUNT(*) FROM funding_rounds WHERE term_sheet_id=?", (sheet,))
    s.update("term_sheets", sheet, currency_code="USD")
    assert e.startups.close_funding_round(2, investor, sheet)["ok"]
    s.set_meta(tick=2)
    assert firm_finance_receipt(s, 2, 2)["terminal_reconciled"]


@pytest.mark.parametrize("retirement", ["acquired","bankrupt"])
def test_accepted_funding_cannot_close_after_issuer_retires(world, retirement):
    w = world
    e, s = w.economy, w.store
    issuer = e.business_control.operator_at(2)
    investor = s.scalar("SELECT id FROM agents WHERE role='vc_partner'")
    lawyer = s.scalar("SELECT id FROM agents WHERE role='lawyer'")
    sheet = e.startups.propose_term_sheet(1, investor, {"firm_id":2, "instrument_type":"common_equity",
        "amount_cents":10000, "equity_bps":2000, "pre_money_cents":40000})["term_sheet_id"]
    assert e.startups.accept_term_sheet(1, issuer, sheet)["ok"]
    assert e.startups.run_due_diligence(1, lawyer, sheet)["ok"]
    if retirement == "acquired":
        acquirer = e.business_control.operator_at(3)
        merger = e.startups.propose_merger(1, acquirer, {"acquirer_firm_id":3,"target_firm_id":2,"price_cents":1000})["merger_id"]
        assert e.startups.approve_merger(1, issuer, merger)["ok"]
        s.update("mergers", merger, status="approved")
        assert e.startups.close_merger(2, acquirer, merger)["ok"]
    else:
        e.firms.bankrupt_firm(2, 2)
    before = dict(e.firms.get(2))
    balance = e.ledger.balance(before["account_id"])
    result = ActionExecutor(e).execute_action(3, investor, {"type":"close_funding_round", "term_sheet_id":sheet})
    assert not result["ok"] and "no longer operating" in result["reason"]
    assert dict(e.firms.get(2)) == before and e.ledger.balance(before["account_id"]) == balance
    assert not s.scalar("SELECT COUNT(*) FROM funding_rounds WHERE term_sheet_id=?", (sheet,))


def test_new_accounting_provenance_is_not_an_observer_payload(world):
    from server.projections.decisions import observer_event_payload, is_private_firm_finance_event
    from server.projections.events import build_events

    w = world
    owner, other, _ = _actors(w)
    e, s = w.economy, w.store
    assert _publish(w, 1, owner)["ok"]
    e.exchange.place_order(1, owner, 1, "sell", 2, 200)
    e.exchange.place_order(1, other, 1, "buy", 2, 200)
    assert e.exchange.match_firm(1, 1)
    s.set_meta(tick=1)
    page = build_events(s, as_of_tick=1, after_id=0, limit=500, kinds=("firm_disclosure_published", "trade"))
    items = {item["id"]: item for item in page["items"]}
    for kind, fields in (("firm_disclosure_published", {"ledger_entry_frontier"}),
                         ("trade", {"trade_id", "transaction_id", "buyer_account_id", "seller_account_id"})):
        from engine.store import load_json
        row = s.query_one("SELECT id,payload_json FROM events WHERE kind=? ORDER BY id DESC LIMIT 1", (kind,))
        raw = load_json(row["payload_json"], {})
        assert fields <= raw.keys() and is_private_firm_finance_event(kind, raw)
        projected = observer_event_payload(kind, raw)
        assert not fields & projected.keys()
        assert items[row["id"]]["payload"] == projected
        assert projected["firm_id"] == raw["firm_id"] and not fields & items[row["id"]]["payload"].keys()


def test_active_tick_does_not_compare_uncommitted_cap_table(world):
    w = world
    s = w.store
    original = firm_finance_receipt(s, 1, 0)
    s.set_meta(active_tick=1)
    s.execute("UPDATE shares SET qty=qty+1 WHERE firm_id=1")
    historical = firm_finance_receipt(s, 1, 0)
    assert historical["holdings"] == original["holdings"]
    assert not historical["terminal_reconciled"]
    with pytest.raises(ValueError, match="committed tick"):
        firm_finance_receipt(s, 1, 1)


def test_bankruptcy_credit_recovery_is_dated_and_reconciled(world):
    w = world
    owner, other, account = _actors(w)
    e, s = w.economy, w.store
    e.ledger.transfer(1, e.ledger.agent_checking_id(other), account, 30_000, kind="goods_purchase")
    bank_id = s.scalar("SELECT bank_id FROM accounts WHERE id=?", (account,))
    loan = e.bank.disburse_loan(2, bank_id, "firm", 1, LoanTerms(10000, 0, 30), collateral={"cash":1000})
    assert loan is not None
    e.ledger.transfer(3, account, e.ledger.system_account(SYS_EXTERNAL), e.ledger.balance(account)-500, kind="production_input")
    e.firms.bankrupt_firm(4, 1)
    s.set_meta(tick=4)
    receipt = firm_finance_receipt(s, 1, 4)
    assert receipt["active_principal_cents"] == 0
    assert receipt["cash_flow"]["debt_settlement_cents"] == -500
    assert receipt["shares_outstanding"] == 0 and receipt["public_listing"] is None
    assert firm_finance_receipt(s, 1, 3)["active_principal_cents"] == 10000
    assert e.ledger.reconcile()[0]


def test_post_bankruptcy_ownership_cannot_use_extinguished_shares(world):
    w = world
    e, s = w.economy, w.store
    owner, other, _ = _actors(w)
    e.firms.bankrupt_firm(2, 1)
    s.set_meta(tick=2)
    closed = firm_finance_receipt(s, 1, 2)
    assert closed["shares_outstanding"] == 0 and closed["status"] == "bankrupt"
    # Disposable contradictory artifact, only mutable holdings temporarily
    # supply the later estate share movement.
    e.exchange._adjust_shares(1, "agent", owner, 1)
    e.business_control.distribute_shares(3, owner, [(other,1)], firm_id=1)
    e.exchange._adjust_shares(1, "agent", other, -1)
    s.set_meta(tick=3)
    with pytest.raises(ValueError, match="after bankruptcy extinguishment"):
        firm_finance_receipt(s, 1, 3)


def test_loan_chargeoff_cannot_credit_government_instead_of_loss_sink(world):
    import json
    from engine.ledger import Leg, SYS_GOV
    w = world
    e, s = w.economy, w.store
    _, other, account = _actors(w)
    e.ledger.transfer(1, e.ledger.agent_checking_id(other), account, 30000, kind="goods_purchase")
    bank_id = s.scalar("SELECT bank_id FROM accounts WHERE id=?", (account,))
    assert e.bank.disburse_loan(2, bank_id, "firm", 1, LoanTerms(10000, 0, 30), collateral={"cash":1000})
    e.ledger.transfer(3, account, e.ledger.system_account(SYS_EXTERNAL), e.ledger.balance(account)-500, kind="production_input")
    e.firms.bankrupt_firm(4, 1)
    s.set_meta(tick=4)
    assert firm_finance_receipt(s, 1, 4)["terminal_reconciled"]
    row = s.query_one("SELECT id,payload_json FROM events WHERE kind='loan_default'")
    payload = json.loads(row["payload_json"])
    absorbed = payload["ledger_charged_off_cents"]
    assert absorbed > 0
    equity = s.scalar("SELECT equity_account_id FROM banks WHERE id=?", (bank_id,))
    treasury = e.ledger.system_account(SYS_GOV)
    payload["chargeoff_transaction_id"] = e.ledger.post(4, "loan_loss_chargeoff", [
        Leg(equity, -absorbed), Leg(treasury, absorbed)])
    s.update("events", row["id"], payload_json=json.dumps(payload))
    assert e.ledger.reconcile()[0]
    with pytest.raises(ValueError, match="bank charge-off does not reconcile"):
        firm_finance_receipt(s, 1, 4)


def test_historical_zero_recovery_default_requires_dated_closure_evidence(world):
    import json
    w = world
    e,s = w.economy,w.store
    _,other,account = _actors(w)
    e.ledger.transfer(1, e.ledger.agent_checking_id(other), account, 30000, kind="goods_purchase")
    bank_id = s.scalar("SELECT bank_id FROM accounts WHERE id=?", (account,))
    assert e.bank.disburse_loan(2, bank_id, "firm", 1, LoanTerms(10000,0,30), collateral={"cash":1000})
    e.ledger.transfer(3, account, e.ledger.system_account(SYS_EXTERNAL), e.ledger.balance(account), kind="production_input")
    s.set_meta(tick=3,active_tick=4)
    e.firms.bankrupt_firm(4, 1)
    with pytest.raises(ValueError,match="closed loan lacks matching dated closure evidence"):
        firm_finance_receipt(s,1,3)
    s.set_meta(tick=5,active_tick=None)
    row = s.query_one("SELECT id,payload_json FROM events WHERE kind='loan_default'")
    assert json.loads(row["payload_json"])["recovered_cents"] == 0
    assert firm_finance_receipt(s, 1, 3)["active_principal_cents"] == 10000
    assert firm_finance_receipt(s, 1, 4)["active_principal_cents"] == 0
    payload = json.loads(row["payload_json"])
    s.update("events",row["id"],payload_json=json.dumps({"loan_id":payload["loan_id"],"bank_id":payload["bank_id"]}))
    with pytest.raises(ValueError,match="required dated closure evidence"):
        firm_finance_receipt(s,1,3)
    s.update("events",row["id"],payload_json=row["payload_json"])
    assert firm_finance_receipt(s,1,3)["active_principal_cents"] == 10000
    s.set_meta(active_tick=6)
    assert firm_finance_receipt(s,1,3)["active_principal_cents"] == 10000
    assert firm_finance_receipt(s,1,4)["active_principal_cents"] == 0
    s.execute("DELETE FROM events WHERE id=?", (row["id"],))
    with pytest.raises(ValueError, match="closed loan lacks matching dated closure evidence"):
        firm_finance_receipt(s, 1, 4)
    s.set_meta(active_tick=None)
    with pytest.raises(ValueError, match="closed loan lacks matching dated closure evidence"):
        firm_finance_receipt(s, 1, 4)


def test_equal_chargeoffs_at_same_bank_need_distinct_default_transaction_claims(world):
    import json
    w = world
    e, s = w.economy, w.store
    _, other, _ = _actors(w)
    for firm_id in (1,2):
        account = e.firms.get(firm_id)["account_id"]
        e.ledger.transfer(1, e.ledger.agent_checking_id(other), account, 30000, kind="goods_purchase")
        bank_id = s.scalar("SELECT bank_id FROM accounts WHERE id=?", (account,))
        assert e.bank.disburse_loan(2, bank_id, "firm", firm_id, LoanTerms(10000, 0, 30), collateral={"cash":1000})
        e.ledger.transfer(3, account, e.ledger.system_account(SYS_EXTERNAL), e.ledger.balance(account)-500, kind="production_input")
    for firm_id in (1,2):
        e.firms.bankrupt_firm(4, firm_id)
    s.set_meta(tick=4)
    assert all(firm_finance_receipt(s, fid, 4)["terminal_reconciled"] for fid in (1,2))
    first,second = s.query("SELECT id,payload_json FROM events WHERE kind='loan_default' ORDER BY id")
    a,b = [json.loads(row["payload_json"]) for row in (first,second)]
    assert a["bank_id"] == b["bank_id"] and a["ledger_charged_off_cents"] == b["ledger_charged_off_cents"] > 0
    b["chargeoff_transaction_id"] = a["chargeoff_transaction_id"]
    s.update("events", second["id"], payload_json=json.dumps(b))
    for firm_id in (1,2):
        with pytest.raises(ValueError, match="not uniquely claimed across borrowers"):
            firm_finance_receipt(s, firm_id, 4)


def test_legacy_vc_receipt_and_founder_paid_issuance(world):
    w = world
    owner, _, _ = _actors(w)
    e, s = w.economy, w.store
    vc = s.scalar("SELECT id FROM agents WHERE role='vc_partner'")
    firm = e.firms.found_firm(1, owner, "New local venture", "services", opening_capital_cents=5000)
    pitch = e.vc.pitch(1, owner, firm, 10000, "declared financing")
    result = e.vc.fund(2, pitch, vc, 10000, 2000)
    assert result["ok"], result
    s.set_meta(tick=2)
    receipt = firm_finance_receipt(s, firm, 2)
    assert receipt["shares_outstanding"] == 1250
    assert receipt["cash_flow"]["equity_funding_cents"] == 15000
    assert receipt["cash_flow"]["operating_inflow_cents"] == 0
    assert firm_finance_receipt(s, firm, 1)["shares_outstanding"] == 1000
    assert e.ledger.reconcile()[0]


def test_primary_receipt_rejects_reused_identical_funding_transaction(world):
    w = world
    e, s = w.economy, w.store
    issuer = e.business_control.operator_at(2)
    investor = s.scalar("SELECT id FROM agents WHERE role='vc_partner'")
    lawyer = s.scalar("SELECT id FROM agents WHERE role='lawyer'")
    for _ in range(2):
        proposal = e.startups.propose_term_sheet(1, investor, {"firm_id":2, "instrument_type":"common_equity", "amount_cents":10000, "equity_bps":2000, "pre_money_cents":40000})
        assert proposal["ok"]
        sheet = proposal["term_sheet_id"]
        assert e.startups.accept_term_sheet(1, issuer, sheet)["ok"]
        assert e.startups.run_due_diligence(1, lawyer, sheet)["ok"]
        assert e.startups.close_funding_round(2, investor, sheet)["ok"]
    s.set_meta(tick=2)
    assert firm_finance_receipt(s, 2, 2)["terminal_reconciled"]
    first, second = s.query("SELECT id,transaction_id FROM funding_rounds WHERE firm_id=2 ORDER BY id")
    assert first["transaction_id"] != second["transaction_id"]
    s.update("funding_rounds", second["id"], transaction_id=first["transaction_id"])
    with pytest.raises(ValueError, match="duplicate or invalid primary"):
        firm_finance_receipt(s, 2, 2)


def test_trade_receipt_checks_cash_payer_owner(world):
    import json
    w = world
    e, s = w.economy, w.store
    owner, buyer, _ = _actors(w)
    e.exchange.place_order(1, owner, 1, "sell", 1, 100)
    e.exchange.place_order(1, buyer, 1, "buy", 1, 100)
    assert e.exchange.match_firm(1, 1)
    s.set_meta(tick=1)
    assert firm_finance_receipt(s, 1, 1)["terminal_reconciled"]
    event = s.query_one("SELECT id,payload_json FROM events WHERE kind='trade' ORDER BY id DESC LIMIT 1")
    payload = json.loads(event["payload_json"])
    wrong_actor = s.scalar("SELECT id FROM agents WHERE kind='citizen' AND id NOT IN (?,?) ORDER BY id LIMIT 1", (owner, buyer))
    wrong_account = e.ledger.agent_checking_id(wrong_actor)
    s.execute("UPDATE ledger_entries SET account_id=? WHERE txn_id=? AND delta_cents<0", (wrong_account,payload["transaction_id"]))
    payload["buyer_account_id"] = wrong_account
    s.update("events", event["id"], payload_json=json.dumps(payload))
    with pytest.raises(ValueError, match="buyer settlement account ownership"):
        firm_finance_receipt(s, 1, 1)


def test_unrecognized_share_movement_fails_closed(world):
    w = world
    s = w.store
    movement = s.scalar("SELECT id FROM share_movements WHERE firm_id=1 AND movement_type='bootstrap_distribution' ORDER BY id LIMIT 1")
    s.update("share_movements", movement, movement_type="unregistered_transfer")
    with pytest.raises(ValueError, match="unsupported share movement"):
        firm_finance_receipt(s, 1, 0)


@pytest.mark.parametrize("hosted", [False, True])
def test_api_and_live_tick_redact_new_finance_provenance(world, hosted):
    import json
    from fastapi.testclient import TestClient
    from server.app import create_app
    from server.controller import build_tick_payload

    w = world
    s = w.store
    owner, buyer, _ = _actors(w)
    e = w.economy
    e.exchange.place_order(1, owner, 1, "sell", 2, 200)
    e.exchange.place_order(1, buyer, 1, "buy", 2, 200)
    assert e.exchange.match_firm(1, 1)
    result = e.startups.propose_merger(1, e.business_control.operator_at(2), {"acquirer_firm_id":2,"target_firm_id":1,"price_cents":10001})
    assert result["ok"]
    merger = result["merger_id"]
    assert e.startups.approve_merger(1, owner, merger)["ok"]
    s.update("mergers", merger, status="approved")
    assert e.startups.close_merger(1, e.business_control.operator_at(2), merger)["ok"]
    s.set_meta(tick=1)
    rows = s.query("SELECT id,kind,payload_json FROM events WHERE kind IN ('trade','merger_closed') ORDER BY id")
    assert len(rows) == 2
    with TestClient(create_app(w, hosted_safe=hosted)) as client:
        response = client.get("/api/events?limit=500")
        assert response.status_code == 200
        events = {row["id"]:row["payload"] for row in response.json()}
        for row in rows:
            raw = json.loads(row["payload_json"])
            keys = {"settlement_payouts", "ownership_frontiers", "transaction_id", "closing_shares"} if row["kind"] == "merger_closed" else {"trade_id", "transaction_id", "buyer_account_id", "seller_account_id"}
            assert keys <= raw.keys() and not keys & events[row["id"]].keys()
            causal = client.get(f"/api/v2/causal/{row['id']}")
            assert causal.status_code == 200
            event = causal.json()["source_event"]
            assert "payload_json" not in event and not keys & event["payload"].keys()
        tick = build_tick_payload(w, 1, {})
        live = {event["id"]: event["payload"] for event in tick["events"]}
        for row in rows:
            assert row["id"] in live
            assert live[row["id"]] == events[row["id"]]


@pytest.mark.parametrize("hosted", [False,True])
def test_linked_merger_action_result_redacts_new_private_provenance(world, hosted):
    import json
    from fastapi.testclient import TestClient
    from server.app import create_app
    w = world
    e,s = w.economy,w.store
    acquirer = e.business_control.operator_at(2)
    source_event = None
    for target, tick in ((1,1),(3,2)):
        owner = e.business_control.operator_at(target)
        merger = e.startups.propose_merger(tick, acquirer, {"acquirer_firm_id":2,"target_firm_id":target,"price_cents":1000})["merger_id"]
        assert e.startups.approve_merger(tick, owner, merger)["ok"]
        s.update("mergers", merger, status="approved")
        action = {"type":"close_merger", "merger_id":merger}
        if source_event is not None:
            action["evidence_event_ids"] = [source_event]
        result = ActionExecutor(e).execute_action(tick, acquirer, action)
        assert result["ok"]
        if source_event is None:
            source_event = s.scalar("SELECT id FROM events WHERE kind='merger_closed'")
    s.set_meta(tick=2)
    proposal = s.query_one("SELECT id,result_json FROM action_proposals WHERE action_type='close_merger' ORDER BY id DESC LIMIT 1")
    raw = json.loads(proposal["result_json"])
    assert raw["transaction_id"] == result["transaction_id"]
    with TestClient(create_app(w, hosted_safe=hosted)) as c:
        response = c.get(f"/api/v2/causal/{source_event}")
        assert response.status_code == 200
        linked = next(row for row in response.json()["actions"] if row["id"] == proposal["id"])
        safe = json.loads(linked["result_json"])
        assert safe["ok"] and safe["merger_id"] == merger and "transaction_id" not in safe
        response = c.get(f"/api/agents/{acquirer}/outputs?kind=action&limit=20")
        assert response.status_code == 200
        row = next(item for item in response.json()["items"] if item["id"] == proposal["id"])
        assert row["result"] == safe
        response = c.get(f"/api/v2/causal/action_proposal/{proposal['id']}")
        assert response.status_code == 200
        neighborhood = response.json()["data"]
        row = next(item for item in neighborhood["semantic_rows"]
                   if item["kind"] == "action_proposal" and str(item["id"]) == str(proposal["id"]))
        assert row["result"] == safe
        assert not any(n["kind"] == "ledger_transaction" for n in neighborhood["nodes"])
        assert not any("transaction_id" in edge["evidence"] or "entry_ids" in edge["evidence"]
                       for edge in neighborhood["edges"])
        results = [edge["provenance"]["action_result"] for edge in neighborhood["edges"]
                   if edge["provenance"].get("action_type") == "close_merger" and "action_result" in edge["provenance"]]
        assert results and all("transaction_id" not in r for r in results)
        assert c.get(f"/api/v2/causal/ledger_transaction/{raw['transaction_id']}").status_code == 404
        # A damaged modern record remains private even if only other
        # modern receipt markers survive; never misclassify it as legacy.
        event=s.query_one("SELECT id,payload_json FROM events WHERE kind='merger_closed' AND json_extract(payload_json,'$.transaction_id')=?",(raw["transaction_id"],))
        payload=json.loads(event["payload_json"])
        del payload["ownership_frontiers"]
        s.update("events",event["id"],payload_json=json.dumps(payload))
        assert c.get(f"/api/v2/causal/ledger_transaction/{raw['transaction_id']}").status_code == 404
    assert json.loads(s.scalar("SELECT result_json FROM action_proposals WHERE id=?", (proposal["id"],))) == raw
    # The recorded event, not a mutable configuration label, determines
    # whether this modern result carries private settlement identity.
    from server.projections.decisions import redact_firm_finance_action_result
    config = json.loads(s.get_meta()["config_json"])
    config["engine_semantics_version"] = 25
    s.set_meta(config_json=json.dumps(config))
    assert redact_firm_finance_action_result(s, "close_merger", raw) == safe


def test_upgraded_fork_preserves_legacy_merger_action_result(tmp_path):
    import hashlib,json
    from engine.store import Store
    from run import fork_run
    from server.projections.decisions import redact_firm_finance_action_result
    config = load_config("runs/firm-finance-rehearsal.yaml")
    config["engine_semantics_version"] = 25
    source = tmp_path/"legacy.db"
    w = _open(source, config)
    try:
        e,s = w.economy,w.store
        owner,_,_ = _actors(w)
        acquirer = e.business_control.operator_at(2)
        merger = e.startups.propose_merger(1, acquirer, {"acquirer_firm_id":2,"target_firm_id":1,"price_cents":1000})["merger_id"]
        assert e.startups.approve_merger(1, owner, merger)["ok"]
        s.update("mergers", merger, status="approved")
        result = ActionExecutor(e).execute_action(1, acquirer, {"type":"close_merger","merger_id":merger})
        assert result["ok"]
        s.set_meta(tick=1)
        s.commit()
        assert redact_firm_finance_action_result(s, "close_merger", result) == result
    finally:
        w.close()
    before = hashlib.sha256(source.read_bytes()).hexdigest()
    fork_root = tmp_path/"forked"
    fork = fork_run(str(source), data_dir=fork_root, upgrade_semantics=26)
    s = Store(str(fork_root/f"{fork}.db"), read_only=True)
    try:
        assert json.loads(s.get_meta()["config_json"])["engine_semantics_version"] == 26
        raw = json.loads(s.scalar("SELECT result_json FROM action_proposals WHERE action_type='close_merger'"))
        assert raw == result and redact_firm_finance_action_result(s, "close_merger", raw) == raw
        with pytest.raises(ValueError,match="valid ownership frontiers"):
            firm_finance_receipt(s,1,1)
    finally:
        s.close()
    assert hashlib.sha256(source.read_bytes()).hexdigest() == before


@pytest.mark.parametrize("hosted", [False,True])
def test_publication_facts_only_enter_observer_events_after_commit(world, hosted):
    from fastapi.testclient import TestClient
    from server.app import create_app
    from server.controller import build_tick_payload
    w = world
    e,s = w.economy,w.store
    owner,_,_ = _actors(w)
    s.set_meta(active_tick=1)
    result = ActionExecutor(e).execute_action(1, owner, {"type":"publish_disclosure","firm_id":1})
    assert result["ok"] and result["facts"]["cash_cents"] > 0
    event_id = s.scalar("SELECT id FROM events WHERE kind='firm_disclosure_published'")
    proposal = s.scalar("SELECT id FROM action_proposals WHERE action_type='publish_disclosure'")
    assert _listing(w,1)["disclosure"] is None
    with TestClient(create_app(w, hosted_safe=hosted)) as client:
        output = client.get(f"/api/agents/{owner}/outputs?kind=action").json()
        action = next(v for v in output["items"] if v["id"]==proposal)
        assert action["result"]["ok"] and "facts" not in action["result"]
        assert event_id not in {v["id"] for v in client.get("/api/events?limit=500").json()}
        assert client.get(f"/api/v2/causal/{event_id}").status_code == 404
        assert event_id not in {v["id"] for v in build_tick_payload(w,1,{})["events"]}
        s.set_meta(tick=1,active_tick=None)
        public = next(v for v in client.get("/api/events?limit=500").json() if v["id"]==event_id)
        assert public["payload"]["facts"] == result["facts"] and "ledger_entry_frontier" not in public["payload"]
        live = next(v for v in build_tick_payload(w,1,{})["events"] if v["id"]==event_id)
        assert live["payload"] == public["payload"]
        assert client.get(f"/api/v2/causal/{event_id}").json()["source_event"]["payload"] == public["payload"]
        neighborhood = client.get(f"/api/v2/causal/action_proposal/{proposal}").json()["data"]
        results = [edge["provenance"]["action_result"] for edge in neighborhood["edges"]
                   if edge["provenance"].get("action_type") == "publish_disclosure" and "action_result" in edge["provenance"]]
        assert results and all("facts" not in receipt for receipt in results)
        assert _listing(w,2)["disclosure"]["facts"] == result["facts"]


def test_world_state_effective_version_and_currency_reads_share_hydrated_boundary(world):
    from engine.world_state import WorldState

    w = world
    owner, _, _ = _actors(w)
    assert _publish(w, 1, owner)["ok"]
    # A caller passing the recorded effective semantics must not receive legacy
    # live balances even if an optional cache config omits the version.
    cached = WorldState(w.store, {})
    cached.hydrate(2, semantics_version=26)
    all_listings = cached.listed_firms(2)
    assert all_listings == public_listings(w.store, 2)
    disabled = WorldState(w.store, {"world_state": {"enabled":False}})
    disabled.hydrate(2, semantics_version=26)
    assert not disabled.valid and disabled.listed_firms(2) == all_listings
    legacy = WorldState(w.store, {"engine_semantics_version": 26})
    legacy.hydrate(2, semantics_version=25)
    assert "cash" in legacy.listed_firms(2)[0] and "disclosure" not in legacy.listed_firms(2)[0]
    # In a deliberately altered fixture, prove currency gets the same frozen
    # information set, not another query into the live backing table.
    w.store.update("firms", 1, bankrupt_tick=1, status="bankrupt")
    assert cached.listed_firms(2, "USD") == all_listings
    assert not public_listings(w.store, 2)


def test_merger_payout_receipt_rejects_a_different_owner_at_close(world):
    import json
    w = world
    e, s = w.economy, w.store
    owner, _, _ = _actors(w)
    acquirer_owner = e.business_control.operator_at(2)
    proposed = e.startups.propose_merger(1, acquirer_owner, {"acquirer_firm_id":2,"target_firm_id":1,"price_cents":10001})
    merger = proposed["merger_id"]
    assert e.startups.approve_merger(1, owner, merger)["ok"]
    s.update("mergers", merger, status="approved")
    assert e.startups.close_merger(2, acquirer_owner, merger)["ok"]
    s.set_meta(tick=2)
    assert firm_finance_receipt(s, 1, 2)["terminal_reconciled"]
    event = s.query_one("SELECT id,payload_json FROM events WHERE kind='merger_closed'")
    payload = json.loads(event["payload_json"])
    payout = payload["settlement_payouts"][0]
    outsider = s.scalar("SELECT id FROM agents WHERE id NOT IN (SELECT holder_id FROM shares WHERE firm_id=1 AND holder_type='agent') AND kind='citizen' ORDER BY id LIMIT 1")
    wrong_account = e.ledger.agent_checking_id(outsider)
    leg = s.scalar("SELECT id FROM ledger_entries WHERE txn_id=? AND account_id=? AND delta_cents=?", (payload["transaction_id"], payout["account_id"],payout["amount_cents"]))
    s.update("ledger_entries", leg, account_id=wrong_account)
    payout.update(holder_id=outsider, account_id=wrong_account)
    s.update("events", event["id"], payload_json=json.dumps(payload))
    with pytest.raises(ValueError, match="do not match ownership at closing frontier"):
        firm_finance_receipt(s, 1, 2)


def test_founder_keeps_household_action_when_only_disclosure_due(monkeypatch):
    from agents import policies

    household = {"type":"buy_goods", "firm_id":9, "qty":1}
    disclosure = {"type":"publish_disclosure", "firm_id":1, "lookback_ticks":30}
    monkeypatch.setattr(policies, "citizen_decision", lambda *a, **k: {
        "actions":[household], "reasoning":"buying food", "belief_updates":[]})
    context = {"my_firm":{"firm_id":1,"inventory":20,"price":288,"unit_cost":180,"cash":0,
                          "employees":0,"is_private":False}, "firm_disclosure_action":disclosure}
    result = policies.founder_decision(context)
    assert result["actions"] == [household, disclosure]


def test_merger_direct_close_rolls_back_cash_order_and_status_on_failure(world, monkeypatch):
    w = world
    e, s = w.economy, w.store
    acquirer_owner = e.business_control.operator_at(2)
    target_owner = e.business_control.operator_at(1)
    proposed = e.startups.propose_merger(1, acquirer_owner, {"acquirer_firm_id":2,"target_firm_id":1,"price_cents":10001})
    merger = proposed["merger_id"]
    assert e.startups.approve_merger(1,target_owner,merger)["ok"]
    s.update("mergers",merger,status="approved")
    order = e.exchange.place_order(1,target_owner,1,"sell",1,100)
    account = e.firms.get(2)["account_id"]
    cash = e.ledger.balance(account)
    real_execute = s.execute
    def fail_cancel(sql, *args, **kwargs):
        if sql.startswith("UPDATE orders SET status='cancelled'"):
            raise RuntimeError("synthetic cancellation fault")
        return real_execute(sql,*args,**kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(s,"execute",fail_cancel)
        with pytest.raises(RuntimeError,match="cancellation fault"):
            e.startups.close_merger(2,acquirer_owner,merger)
    assert e.ledger.balance(account) == cash
    assert e.firms.get(1)["status"] == "listed"
    assert s.scalar("SELECT status FROM orders WHERE id=?", (order,)) == "open"
    assert s.scalar("SELECT status FROM mergers WHERE id=?", (merger,)) == "approved"
    assert not s.scalar("SELECT COUNT(*) FROM transactions WHERE kind='merger_close'")
    assert e.startups.close_merger(2,acquirer_owner,merger)["ok"]
    assert e.ledger.reconcile()[0]


@pytest.mark.parametrize("close_kind", ["merger","bankruptcy"])
def test_retired_private_issuer_releases_open_ipo_commitments(world, close_kind):
    w = world
    e, s = w.economy, w.store
    issuer2, issuer3, acquirer = [e.business_control.operator_at(fid) for fid in (2,3,1)]
    bidder = s.scalar("SELECT id FROM agents WHERE kind='citizen' AND age>=18 AND id NOT IN (?,?,?) ORDER BY id LIMIT 1",(issuer2,issuer3,acquirer))
    cash = e.ledger.balance(e.ledger.agent_checking_id(bidder))
    first = e.firms.open_ipo(30,issuer2,2,100,100)["offering_id"]
    second = e.firms.open_ipo(30,issuer3,3,100,100)["offering_id"]
    placed = e.firms.place_ipo_bid(31,bidder,first,1,cash-1)
    assert placed["ok"]
    assert not e.firms.place_ipo_bid(31,bidder,second,1,100)["ok"]
    if close_kind == "merger":
        merger = e.startups.propose_merger(31,acquirer,{"acquirer_firm_id":1,"target_firm_id":2,"price_cents":1000})["merger_id"]
        assert e.startups.approve_merger(31,issuer2,merger)["ok"]
        s.update("mergers",merger,status="approved")
        assert e.startups.close_merger(32,acquirer,merger)["ok"]
    else:
        e.firms.bankrupt_firm(32,2)
    assert s.scalar("SELECT status FROM ipo_offerings WHERE id=?", (first,)) == "cancelled"
    assert s.scalar("SELECT status FROM ipo_bids WHERE id=?", (placed["bid_id"],)) == "cancelled"
    assert e.firms.place_ipo_bid(32,bidder,second,1,100)["ok"]
    assert not e.firms.place_ipo_bid(32,bidder,first,1,100)["ok"]
    assert e.ledger.reconcile()[0]


def test_loan_reconciliation_is_per_loan_not_only_aggregate(world):
    w = world
    owner, buyer, account = _actors(w)
    e, s = w.economy, w.store
    bank = s.scalar("SELECT bank_id FROM accounts WHERE id=?", (account,))
    e.ledger.transfer(1,e.ledger.agent_checking_id(buyer),account,100000,kind="goods_purchase")
    loan1 = e.bank.disburse_loan(2,bank,"firm",1,LoanTerms(10000,0,30),collateral={"cash":1000})
    loan2 = e.bank.disburse_loan(2,bank,"firm",1,LoanTerms(20000,0,30),collateral={"cash":2000})
    assert loan1 and loan2
    s.set_meta(tick=2)
    assert firm_finance_receipt(s,1,2)["active_principal_cents"] == 30000
    s.update("loans",loan1,outstanding_cents=15000)
    s.update("loans",loan2,outstanding_cents=15000)
    with pytest.raises(ValueError,match="by loan ID"):
        firm_finance_receipt(s,1,2)


@pytest.mark.parametrize("cross_bank", [False, True])
def test_estate_sale_receipt_uses_actual_bid_and_cash_legs(estate_case, cross_bank):
    from research.firm_finance import _movement_updates
    from tests.test_semantics20_unlisted_sales import sale_case, bid, accept

    c = sale_case(estate_case)
    if cross_bank:
        from tests.conftest import make_bank
        second = make_bank(c.e, name="Second estate settlement bank")
        assert c.executor.execute_action(2,c.buyer,{"type":"move_deposits","to_bank_id":second,"amount":200})["ok"]
        c.buyer_wallet = c.e.ledger.agent_checking_id(c.buyer)
    placed = bid(c)
    assert placed["ok"]
    assert accept(c, placed["bid_id"])["ok"]
    movement = dict(c.store.query_one("SELECT * FROM share_movements WHERE movement_type='estate_unlisted_sale'"))
    if cross_bank:
        assert c.store.scalar("SELECT COUNT(*) FROM ledger_entries WHERE txn_id=?", (movement["transaction_id"],)) > 2
    firm = c.e.firms.get(c.firm)
    assert _movement_updates(c.store,movement,firm) == [(("agent",c.owner),-10),(("agent",c.buyer),10)]
    with pytest.raises(ValueError,match="reference or consideration"):
        _movement_updates(c.store,{**movement,"amount_cents":movement["amount_cents"]+1},firm)


def test_negative_prior_day_ownership_cannot_be_hidden_by_later_transfer(world):
    w = world
    e,s = w.economy,w.store
    owner, buyer, _ = _actors(w)
    outsider = s.scalar("SELECT id FROM agents WHERE kind='citizen' AND id NOT IN (SELECT holder_id FROM shares WHERE firm_id=1 AND holder_type='agent') ORDER BY id LIMIT 1")
    # Disposable contradictory fixture: a missing issuance makes the earlier
    # sale appear funded in mutable holdings, then a later succession covers it.
    e.exchange._adjust_shares(1,"agent",outsider,1)
    e.exchange.place_order(1,outsider,1,"sell",1,100)
    e.exchange.place_order(1,buyer,1,"buy",1,100)
    assert e.exchange.match_firm(1,1)
    e.business_control.distribute_shares(2,owner,[(outsider,1)],firm_id=1)
    e.exchange._adjust_shares(1,"agent",outsider,-1)
    s.set_meta(tick=2)
    with pytest.raises(ValueError,match="negative ownership at tick 1"):
        firm_finance_receipt(s,1,2)


def test_ordered_same_day_inheritance_accepts_valid_chain(world):
    w = world
    e, s = w.economy, w.store
    owner, beneficiary, _ = _actors(w)
    intermediary = s.scalar(
        "SELECT id FROM agents WHERE kind='citizen' AND id NOT IN (?,?) "
        "AND id NOT IN (SELECT holder_id FROM shares WHERE firm_id=1 AND holder_type='agent') ORDER BY id LIMIT 1",
        (owner, beneficiary),
    )
    assert intermediary is not None
    e.business_control.distribute_shares(1, owner, [(intermediary, 1)], firm_id=1)
    e.business_control.distribute_shares(1, intermediary, [(beneficiary, 1)], firm_id=1)
    s.set_meta(tick=1)
    assert firm_finance_receipt(s, 1, 1)["terminal_reconciled"]


def test_ordered_same_day_inheritance_rejects_missing_opening_position(world):
    w = world
    e, s = w.economy, w.store
    owner, beneficiary, _ = _actors(w)
    intermediary = s.scalar(
        "SELECT id FROM agents WHERE kind='citizen' AND id NOT IN (?,?) "
        "AND id NOT IN (SELECT holder_id FROM shares WHERE firm_id=1 AND holder_type='agent') ORDER BY id LIMIT 1",
        (owner, beneficiary),
    )
    qty = s.scalar("SELECT qty FROM shares WHERE firm_id=1 AND holder_type='agent' AND holder_id=?", (owner,))
    # Contradictory disposable fixture: recorded outbound movement precedes
    # inheritance from the founder; only the mutable holdings supply the first.
    e.exchange._adjust_shares(1, "agent", intermediary, qty)
    e.business_control.distribute_shares(1, intermediary, [(beneficiary, 1)], firm_id=1)
    e.business_control.distribute_shares(1, owner, [(intermediary, 1)], firm_id=1)
    e.exchange._adjust_shares(1, "agent", intermediary, -qty)
    s.set_meta(tick=1)
    with pytest.raises(ValueError, match="ordered share journal reconstructed negative ownership"):
        firm_finance_receipt(s, 1, 1)


def test_same_day_trade_and_inheritance_do_not_assume_cross_journal_id_order(world):
    w = world
    e, s = w.economy, w.store
    owner, beneficiary, _ = _actors(w)
    intermediary = s.scalar(
        "SELECT id FROM agents WHERE kind='citizen' AND id NOT IN (?,?) "
        "AND id NOT IN (SELECT holder_id FROM shares WHERE firm_id=1 AND holder_type='agent') ORDER BY id LIMIT 1",
        (owner, beneficiary),
    )
    e.exchange.place_order(1, owner, 1, "sell", 1, 100)
    e.exchange.place_order(1, intermediary, 1, "buy", 1, 100)
    assert e.exchange.match_firm(1, 1)
    e.business_control.distribute_shares(1, intermediary, [(beneficiary, 1)], firm_id=1)
    s.set_meta(tick=1)
    assert firm_finance_receipt(s, 1, 1)["terminal_reconciled"]


def test_circular_same_day_trade_and_inheritance_without_opening_shares_fails(world):
    w = world
    e, s = w.economy, w.store
    a, b = [r["id"] for r in s.query(
        "SELECT id FROM agents WHERE kind='citizen' AND id NOT IN "
        "(SELECT holder_id FROM shares WHERE firm_id=1 AND holder_type='agent') ORDER BY id LIMIT 2")]
    # Contradictory disposable fixture creates a round-trip without a recorded
    # opening position. Neither source journal's first transfer can occur.
    e.exchange._adjust_shares(1, "agent", a, 1)
    e.exchange.place_order(1, a, 1, "sell", 1, 100)
    e.exchange.place_order(1, b, 1, "buy", 1, 100)
    assert e.exchange.match_firm(1, 1)
    e.business_control.distribute_shares(1, b, [(a,1)], firm_id=1)
    e.exchange._adjust_shares(1, "agent", a, -1)
    s.set_meta(tick=1)
    with pytest.raises(ValueError, match="ordered share journal reconstructed negative ownership"):
        firm_finance_receipt(s, 1, 1)


def test_ordered_journal_search_can_backtrack_from_a_dead_end():
    from collections import Counter
    from research.firm_finance import _feasible_ordered_journals
    a,b,c=("agent",1),("agent",2),("agent",3)
    def move(source, target):
        return [(source,-1),(target,1)]
    journals = {"share_movements":[move(a,b),move(b,a),move(c,b)],
                "trades":[move(a,c),move(b,a)]}
    # Choosing the trade first strands both journals. The inheritance stream
    # can return A's opening share before the trade, enabling a valid order.
    assert _feasible_ordered_journals(Counter({a:1}),journals)
    assert not _feasible_ordered_journals(Counter(),journals)


@pytest.fixture
def guarded_world(tmp_path):
    config = load_config("runs/firm-finance-rehearsal.yaml")
    config.setdefault("ledger", {})["enforce_non_negative_balances"] = True
    w = _open(tmp_path / "guarded-world.db", config)
    yield w
    w.close()


@pytest.mark.parametrize("drain_reserves", [False,True])
def test_cross_bank_primary_and_secondary_transfers_reconcile(guarded_world, drain_reserves):
    w = guarded_world
    e,s = w.economy,w.store
    owner, _, _ = _actors(w)
    from tests.conftest import make_bank, make_agent
    seller_bank = s.scalar("SELECT bank_id FROM accounts WHERE id=?", (e.ledger.agent_checking_id(owner),))
    buyer_bank = make_bank(e, name="Declared second USD bank")
    region = s.scalar("SELECT region_id FROM agents WHERE id=?", (owner,))
    buyer, _ = make_agent(e, buyer_bank, name="Cross-bank investor",cash=100000,region_id=region)
    e.households.register_person(0,buyer,"genesis")
    assert buyer_bank != seller_bank
    if drain_reserves:
        reserve = e.bank.get(buyer_bank)["reserve_account_id"]
        balance = e.ledger.balance(reserve)
        if balance:
            e.ledger.transfer(1,reserve,e.ledger.system_account(SYS_EXTERNAL),balance,kind="declared_reserve_stress")
    e.exchange.place_order(1,owner,1,"sell",2,200)
    e.exchange.place_order(1,buyer,1,"buy",2,200)
    assert e.exchange.match_firm(1,1)
    s.set_meta(tick=1)
    tx = s.scalar("SELECT id FROM transactions WHERE kind='equity_trade'")
    assert s.scalar("SELECT COUNT(*) FROM ledger_entries WHERE txn_id=?", (tx,)) > 2
    if drain_reserves:
        assert s.scalar("SELECT COUNT(*) FROM ledger_entries l JOIN accounts a ON a.id=l.account_id WHERE l.txn_id=? AND a.kind='clearing_payable'",(tx,)) == 1
    assert firm_finance_receipt(s,1,1)["terminal_reconciled"]
    # Actual IPO primary settlement from another bank in the same currency.
    issuer = e.business_control.operator_at(2)
    issuer_bank = s.scalar("SELECT a.bank_id FROM firms f JOIN accounts a ON a.id=f.account_id WHERE f.id=2")
    assert buyer_bank != issuer_bank
    investor = buyer
    offering = e.firms.open_ipo(30,issuer,2,100,100)["offering_id"]
    assert e.firms.place_ipo_bid(31,investor,offering,100,120)["ok"]
    assert e.firms.close_ipo(32,issuer,offering)["ok"]
    s.set_meta(tick=32)
    tx = s.scalar("SELECT id FROM transactions WHERE kind='ipo_subscription'")
    assert s.scalar("SELECT COUNT(*) FROM ledger_entries WHERE txn_id=?", (tx,)) > 2
    assert firm_finance_receipt(s,2,32)["cash_flow"]["equity_funding_cents"] == 12000
    assert e.ledger.reconcile()[0]


def test_estate_inheritance_identity_and_escheat_match_journal(world):
    from research.firm_finance import _movement_updates
    w = world
    e,s = w.economy,w.store
    owner, beneficiary, _ = _actors(w)
    third = s.scalar("SELECT id FROM agents WHERE kind='citizen' AND id NOT IN (?,?) ORDER BY id LIMIT 1",(owner,beneficiary))
    e.business_control.distribute_shares(1,owner,[(beneficiary,1),(None,1)],firm_id=1)
    firm = e.firms.get(1)
    rows = [dict(r) for r in s.query("SELECT * FROM share_movements WHERE movement_type='estate_inheritance' AND firm_id=1 ORDER BY id")]
    assert len(rows)==2
    for row in rows:
        assert _movement_updates(s,row,firm)[1] == ((row["to_holder_type"],row["to_holder_id"]),row["qty"])
    escheat = next(row for row in rows if row["to_holder_type"]=="system")
    assert escheat["to_holder_id"]==0
    inherited = next(row for row in rows if row["to_holder_type"]=="agent")
    with pytest.raises(ValueError,match="reference or beneficiary"):
        _movement_updates(s,{**inherited,"to_holder_id":third},firm)
    s.set_meta(tick=1)
    assert firm_finance_receipt(s,1,1)["terminal_reconciled"]


def test_merger_transaction_can_only_pay_one_closing(world):
    import json
    w = world
    e,s = w.economy,w.store
    owner, _, _ = _actors(w)
    acquirer = e.business_control.operator_at(2)
    targets = [e.firms.found_firm(1,owner,f"Target {n}","services") for n in (1,2)]
    for target in targets:
        merger=e.startups.propose_merger(1,acquirer,{"acquirer_firm_id":2,"target_firm_id":target,"price_cents":1000})["merger_id"]
        assert e.startups.approve_merger(1,owner,merger)["ok"]
        s.update("mergers",merger,status="approved")
        assert e.startups.close_merger(2,acquirer,merger)["ok"]
    s.set_meta(tick=2)
    assert all(firm_finance_receipt(s,target,2)["terminal_reconciled"] for target in targets)
    first,second=s.query("SELECT id,payload_json FROM events WHERE kind='merger_closed' ORDER BY id")
    first_payload,second_payload=[json.loads(r["payload_json"]) for r in (first,second)]
    second_payload["transaction_id"]=first_payload["transaction_id"]
    s.update("events",second["id"],payload_json=json.dumps(second_payload))
    with pytest.raises(ValueError,match="claimed by multiple closings"):
        firm_finance_receipt(s,targets[1],2)


def test_civic_attendance_excludes_optional_publication():
    from agents.policies import founder_decision
    required={"type":"attend_civic_appointment","appointment_id":1}
    context={"my_firm":{"firm_id":1,"inventory":20,"price":288,"unit_cost":180,"cash":0,"employees":0},
             "firm_disclosure_action":{"type":"publish_disclosure","firm_id":1},
             "civic_required_action":required}
    assert founder_decision(context)["actions"]==[required]
    del context["firm_disclosure_action"]
    context["firm_finance_rules"] = True
    context["my_firm"]["price"] = 100
    assert founder_decision(context)["actions"] == [required]


def test_positive_public_anchor_and_cached_cutoff_after_later_private_cash(world):
    from agents.prompts import ContextBuilder
    from agents.memory import Memory
    from agents.decision_candidates import compile_candidates
    from llm.decision_config import decision_policy
    from tests.test_jev_candidates import observation
    from tests.test_jev_domains import domain_config

    w = world
    e,s = w.economy,w.store
    owner, other, _ = _actors(w)
    issuer = e.firms.found_firm(1,owner,"Dated valuation fixture","services",opening_capital_cents=100000)
    e.firms.list_firm(1,issuer,None,500)
    assert _publish(w,1,owner,issuer)["ok"]
    account=e.firms.get(issuer)["account_id"]
    e.ledger.transfer(2,e.ledger.agent_checking_id(other),account,100000,kind="goods_purchase")
    assert _publish(w,2,owner,issuer)["ok"]
    builder=ContextBuilder(e,Memory(s,w.config),w.config)
    direct=next(row for row in builder._listed_firms(2,"USD") if row["firm_id"]==issuer)
    assert direct["last_price"] is None and direct["disclosed_cash_per_share_cents"]==100
    assert valuation_anchor(direct)==100
    assert direct["disclosure"]["facts"]["cash_cents"]==100000
    e.world_state.hydrate(2,semantics_version=26)
    cached=next(row for row in builder._listed_firms(2,"USD") if row["firm_id"]==issuer)
    assert cached==direct
    e.world_state.invalidate()
    e.world_state.enabled = False
    e.world_state.hydrate(2,semantics_version=26)
    assert not e.world_state.valid
    assert next(row for row in builder._listed_firms(2,"USD") if row["firm_id"]==issuer) == direct
    context=observation()
    context.update(tick=2,portfolio_day=True,listed_firms=[{**cached,"currency_code":"CAD"}])
    menu=compile_candidates(context,2,decision_policy(domain_config("investment")))
    assert any(a["type"]=="place_order" for c in menu.candidates for a in c["actions"])


def test_legacy_merger_transaction_observer_shape_remains_unchanged():
    from server.projections.decisions import observer_event_payload
    legacy={"merger_id":4,"price_cents":100,"transaction_id":11}
    assert observer_event_payload("merger_closed",legacy)==legacy
    modern={**legacy,"closing_shares":10,"settlement_payouts":[],"ownership_frontiers":{}}
    assert observer_event_payload("merger_closed",modern)=={"merger_id":4,"price_cents":100}


@pytest.mark.parametrize("trade_tick", [2, 3])
def test_receipt_rejects_trade_after_merger_closing_frontier(world, trade_tick):
    e, s = world.economy, world.store
    owner = e.business_control.operator_at(1)
    acquirer = e.business_control.operator_at(2)
    proposed = e.startups.propose_merger(1, acquirer, {
        "acquirer_firm_id":2, "target_firm_id":1, "price_cents":10001})
    merger = proposed["merger_id"]
    assert e.startups.approve_merger(1, owner, merger)["ok"]
    s.update("mergers", merger, status="approved")
    assert e.startups.close_merger(2, acquirer, merger)["ok"]
    s.set_meta(tick=2)
    assert firm_finance_receipt(s,1,2)["status"] == "acquired"
    # Contradictory disposable journal: settle real cash and shares after close.
    e.exchange.place_order(trade_tick, acquirer, 1, "buy", 1, 100)
    e.exchange.place_order(trade_tick, owner, 1, "sell", 1, 100)
    assert not e.exchange.match_firm(trade_tick,1)
    s.update("firms",1,status="listed")  # Deliberately invalid resumed book.
    assert sum(fill.qty for fill in e.exchange.match_firm(trade_tick,1)) == 1
    s.update("firms",1,status="acquired")
    s.set_meta(tick=trade_tick)
    with pytest.raises(ValueError, match="trade after merger"):
        firm_finance_receipt(s,1,trade_tick)


def test_credit_receipt_requires_underwriting_before_same_day_payment(world):
    e, s = world.economy, world.store
    _, buyer, account = _actors(world)
    bank = s.scalar("SELECT bank_id FROM accounts WHERE id=?", (account,))
    e.ledger.transfer(1,e.ledger.agent_checking_id(buyer),account,30000,kind="goods_purchase")
    loan = e.bank.disburse_loan(2,bank,"firm",1,LoanTerms(10000,0,30),collateral={"cash":1000})
    assert loan
    e.bank._process_one_payment(2,s.query_one("SELECT * FROM loans WHERE id=?", (loan,)))
    s.set_meta(tick=2)
    firm_finance_receipt(s,1,2)
    origin = s.query_one("SELECT * FROM events WHERE kind='bank_underwriting'")
    payment = s.query_one("SELECT * FROM events WHERE kind='bank_loan_payment'")
    assert origin["id"] < payment["id"]
    # Preserve actual amounts and cash legs, reverse only the event chronology.
    s.update("events",origin["id"],kind=payment["kind"],payload_json=payment["payload_json"])
    s.update("events",payment["id"],kind=origin["kind"],payload_json=origin["payload_json"])
    with pytest.raises(ValueError,match="credit event has wrong bank, time or closed loan"):
        firm_finance_receipt(s,1,2)


@pytest.mark.parametrize("hosted", [False, True])
def test_pending_disclosure_does_not_consume_observer_event_slots(world, hosted):
    from fastapi.testclient import TestClient
    from server.app import create_app
    from server.controller import build_tick_payload
    w = world
    s = w.store
    owner, _, _ = _actors(w)
    s.set_meta(active_tick=1)
    visible = [s.log_event(1,"fixture_public_event",{},importance=2.0) for _ in range(12)]
    result = ActionExecutor(w.economy).execute_action(1,owner,{"type":"publish_disclosure","firm_id":1})
    assert result["ok"]
    published = s.scalar("SELECT id FROM events WHERE kind='firm_disclosure_published'")
    assert published > visible[-1]
    with TestClient(create_app(w,hosted_safe=hosted)) as client:
        assert [v["id"] for v in client.get("/api/events?limit=1").json()] == [visible[-1]]
        assert [v["id"] for v in build_tick_payload(w,1,{})["events"]] == visible[::-1]


@pytest.mark.parametrize("hosted", [False, True])
@pytest.mark.parametrize("rollback", [False, True])
def test_disclosure_waits_for_outer_day_batch_commit(world, hosted, rollback):
    from fastapi.testclient import TestClient
    from server.app import create_app
    from server.controller import build_tick_payload
    w = world
    s = w.store
    owner, _, _ = _actors(w)
    with TestClient(create_app(w,hosted_safe=hosted)) as client:
        committed_event_id = s.scalar("SELECT MAX(id) FROM events")
        batch = s.begin_write_batch("day")
        try:
            s.set_meta(active_tick=1)
            assert ActionExecutor(w.economy).execute_action(1,owner,{"type":"publish_disclosure","firm_id":1})["ok"]
            event_id = s.scalar("SELECT id FROM events WHERE kind='firm_disclosure_published'")
            proposal_id = s.scalar("SELECT id FROM action_proposals WHERE action_type='publish_disclosure'")
            s.set_meta(tick=1,active_tick=None)
            s.commit()  # Cannot commit until the outer savepoint releases.
            assert s.tick == 1 and s.conn.in_transaction
            assert s.committed_tick == 0
            with pytest.raises(ValueError,match="committed tick"):
                firm_finance_receipt(s,1,1)
            assert event_id not in {v["id"] for v in client.get("/api/events?limit=500").json()}
            assert event_id not in {v["id"] for v in build_tick_payload(w,1,{})["events"]}
            assert client.get(f"/api/v2/causal/{event_id}").status_code == 404
            earlier = client.get(f"/api/v2/causal/{committed_event_id}").json()
            assert event_id not in {v["id"] for v in earlier["outcomes"]}
            assert client.get(f"/api/v2/causal/event/{event_id}").status_code == 404
            assert client.get(f"/api/v2/causal/action_proposal/{proposal_id}").status_code == 404
            assert not client.get("/api/v2/events?filters=firm_disclosure_published").json()["data"]["items"]
        finally:
            s.end_write_batch(batch,rollback=rollback)
        assert s.tick == s.committed_tick == (0 if rollback else 1)
        page = client.get("/api/v2/events?filters=firm_disclosure_published").json()["data"]["items"]
        assert [v["id"] for v in page] == ([] if rollback else [event_id])
        expected_status = 404 if rollback else 200
        assert client.get(f"/api/v2/causal/{event_id}").status_code == expected_status
        assert client.get(f"/api/v2/causal/event/{event_id}").status_code == expected_status


@pytest.mark.parametrize("drain_reserves", [False, True])
def test_merger_settles_cross_bank_holder_in_same_transaction(guarded_world, drain_reserves):
    import json
    from tests.conftest import make_bank, make_agent
    e, s = guarded_world.economy, guarded_world.store
    owner = e.business_control.operator_at(1)
    acquirer = e.business_control.operator_at(2)
    source = e.firms.get(2)["account_id"]
    source_bank = s.scalar("SELECT bank_id FROM accounts WHERE id=?", (source,))
    source_reserve = e.bank.get(source_bank)["reserve_account_id"]
    bank = make_bank(e,name="Foreign shareholder bank")
    buyer, wallet = make_agent(e,bank,name="Foreign shareholder",cash=100000,
        region_id=s.scalar("SELECT region_id FROM agents WHERE id=?", (owner,)))
    e.households.register_person(0,buyer,"genesis")
    e.exchange.place_order(1,owner,1,"sell",2,200)
    e.exchange.place_order(1,buyer,1,"buy",2,200)
    assert e.exchange.match_firm(1,1)
    if drain_reserves:
        balance = e.ledger.balance(source_reserve)
        e.ledger.transfer(1,source_reserve,e.ledger.system_account(SYS_EXTERNAL),balance-5,kind="declared_reserve_stress")
    available = e.ledger.balance(source_reserve)
    target_reserve = e.bank.get(bank)["reserve_account_id"]
    before = e.ledger.balance(target_reserve)
    merger = e.startups.propose_merger(1,acquirer,{
        "acquirer_firm_id":2,"target_firm_id":1,"price_cents":10000})["merger_id"]
    assert e.startups.approve_merger(1,owner,merger)["ok"]
    s.update("mergers",merger,status="approved")
    result = e.startups.close_merger(2,acquirer,merger)
    assert result["ok"]
    event = json.loads(s.scalar("SELECT payload_json FROM events WHERE kind='merger_closed'"))
    payout = next(p["amount_cents"] for p in event["settlement_payouts"] if p["account_id"] == wallet)
    assert payout > 5
    assert e.ledger.balance(target_reserve)-before == payout
    reserve_debit = min(available,payout)
    assert available-e.ledger.balance(source_reserve) == reserve_debit
    if drain_reserves:
        assert s.scalar("SELECT SUM(l.delta_cents) FROM ledger_entries l JOIN accounts a ON a.id=l.account_id WHERE l.txn_id=? AND a.kind='clearing_payable'",(result["transaction_id"],)) == -(payout-reserve_debit)
    s.set_meta(tick=2)
    assert firm_finance_receipt(s,1,2)["status"] == "acquired"
    assert e.ledger.reconcile()[0]


def test_valid_reserve_balance_cannot_be_replaced_by_clearing_debt(guarded_world):
    from tests.conftest import make_bank, make_agent
    e,s = guarded_world.economy,guarded_world.store
    owner,_,_ = _actors(guarded_world)
    bank = make_bank(e,name="Reserve evidence buyer")
    buyer,_ = make_agent(e,bank,name="Reserve evidence",cash=100000,region_id=1)
    e.households.register_person(0,buyer,"genesis")
    e.exchange.place_order(1,owner,1,"sell",2,200)
    e.exchange.place_order(1,buyer,1,"buy",2,200)
    assert e.exchange.match_firm(1,1)
    s.set_meta(tick=1)
    assert firm_finance_receipt(s,1,1)["terminal_reconciled"]
    reserve = e.bank.get(bank)["reserve_account_id"]
    clearing = e.ledger._ensure_bank_clearing_payable(bank,"USD")
    txn = s.scalar("SELECT id FROM transactions WHERE kind='equity_trade'")
    leg = s.query_one("SELECT id,delta_cents FROM ledger_entries WHERE txn_id=? AND account_id=?", (txn,reserve))
    assert leg["delta_cents"] == -400
    s.update("ledger_entries",leg["id"],account_id=clearing)
    with pytest.raises(ValueError,match="settlement contract"):
        firm_finance_receipt(s,1,1)


@pytest.mark.parametrize("kind", ["vc", "startup", "ipo"])
def test_merger_receipt_rejects_primary_issuance_after_close(world, kind):
    e,s = world.economy,world.store
    owner = e.business_control.operator_at(2)
    acquirer = e.business_control.operator_at(1)
    investor = s.scalar("SELECT id FROM agents WHERE role='vc_partner'")
    merger = e.startups.propose_merger(1,acquirer,{"acquirer_firm_id":1,"target_firm_id":2,"price_cents":10000})["merger_id"]
    assert e.startups.approve_merger(1,owner,merger)["ok"]
    s.update("mergers",merger,status="approved")
    assert e.startups.close_merger(2,acquirer,merger)["ok"]
    s.set_meta(tick=2)
    assert firm_finance_receipt(s,2,2)["status"] == "acquired"
    # Contradictory disposable artifact with actual post-close financing.
    s.update("firms",2,status="private")
    if kind == "vc":
        pitch = e.vc.pitch(2,owner,2,10000,"Declared invalid reactivation")
        assert e.vc.fund(2,pitch,investor,10000,2000)["ok"]
    elif kind == "startup":
        sheet = e.startups.propose_term_sheet(2,investor,{"firm_id":2,"instrument_type":"common_equity",
            "amount_cents":10000,"equity_bps":2000,"pre_money_cents":40000})["term_sheet_id"]
        assert e.startups.accept_term_sheet(2,owner,sheet)["ok"]
        lawyer = s.scalar("SELECT id FROM agents WHERE role='lawyer'")
        assert e.startups.run_due_diligence(2,lawyer,sheet)["ok"]
        assert e.startups.close_funding_round(2,investor,sheet)["ok"]
    else:
        offer = e.firms.open_ipo(30,owner,2,100,100)["offering_id"]
        assert e.firms.place_ipo_bid(31,investor,offer,100,120)["ok"]
        assert e.firms.close_ipo(32,owner,offer)["ok"]
        s.set_meta(tick=32)
    s.update("firms",2,status="acquired")
    with pytest.raises(ValueError,match="primary issuance after merger"):
        firm_finance_receipt(s,2,s.tick)


def test_merger_rejects_split_duplicate_holder_rows(world):
    import json
    e,s = world.economy,world.store
    owner = e.business_control.operator_at(1)
    acquirer = e.business_control.operator_at(2)
    merger = e.startups.propose_merger(1,acquirer,{"acquirer_firm_id":2,"target_firm_id":1,"price_cents":10000})["merger_id"]
    assert e.startups.approve_merger(1,owner,merger)["ok"]
    s.update("mergers",merger,status="approved")
    assert e.startups.close_merger(2,acquirer,merger)["ok"]
    s.set_meta(tick=2)
    firm_finance_receipt(s,1,2)
    row = s.query_one("SELECT id,payload_json FROM events WHERE kind='merger_closed'")
    payload = json.loads(row["payload_json"])
    original = payload["settlement_payouts"][0]
    assert original["quantity"] > 1
    total = original["amount_cents"]
    per_share = total // original["quantity"]
    split = dict(original,quantity=1,amount_cents=per_share)
    original["quantity"] -= 1
    original["amount_cents"] -= per_share
    payload["settlement_payouts"].insert(0,split)
    s.update("events",row["id"],payload_json=json.dumps(payload))
    leg = dict(s.query_one("SELECT * FROM ledger_entries WHERE txn_id=? AND account_id=? AND delta_cents=?",
        (payload["transaction_id"],original["account_id"],total)))
    leg_id = leg.pop("id")
    s.update("ledger_entries",leg_id,delta_cents=original["amount_cents"])
    s.insert("ledger_entries",**{**leg,"delta_cents":per_share})
    with pytest.raises(ValueError,match="duplicate merger payout holder"):
        firm_finance_receipt(s,1,2)


def test_estate_authorized_fill_requires_sale_evidence(estate_case, monkeypatch):
    import json
    from tests.test_semantics20_estate_securities import indebted_security_estate
    e,_,person,_,heir,_,_,firm,buyer,_ = indebted_security_estate(estate_case)
    s=e.store
    # Actual supported versioned exchange provenance on the legacy
    # succession fixture; its recorded issuance and estate authorization
    # journals are unchanged by the new finance semantics.
    e.exchange.engine_semantics_version = 26
    config = json.loads(s.get_meta()["config_json"])
    config["engine_semantics_version"] = 26
    s.set_meta(config_json=json.dumps(config))
    s.update("firms",firm,listed_tick=0)
    e.lifecycle.settle_death(1,person)
    estate = s.scalar("SELECT id FROM estate_cases WHERE deceased_agent_id=?", (person,))
    actions = ActionExecutor(e)
    assert actions.execute_action(2,heir,{"type":"place_order","estate_id":estate,"firm_id":firm,"side":"sell","qty":10,"limit_price":20})["ok"]
    assert actions.execute_action(2,buyer,{"type":"place_order","firm_id":firm,"side":"buy","qty":10,"limit_price":20})["ok"]
    assert e.exchange.match_firm(2,firm)
    s.set_meta(tick=2)
    assert firm_finance_receipt(s,firm,2)["terminal_reconciled"]
    assert s.scalar("SELECT id FROM estate_security_sales")
    # Permanent estate journals cannot be deleted through the supported
    # writer. Simulate a missing receipt at read time, keeping the authentic
    # authorization, trade, cash and remaining ownership rows.
    query_one = s.query_one
    def missing_sale(sql, *args):
        if "FROM estate_security_sales s JOIN estate_security_orders" in sql:
            return None
        return query_one(sql, *args)
    monkeypatch.setattr(s,"query_one",missing_sale)
    with pytest.raises(ValueError,match="estate settlement authority"):
        firm_finance_receipt(s,firm,2)


def test_live_entity_detail_uses_committed_snapshot_during_day_batch(world):
    from fastapi.testclient import TestClient
    from server.app import create_app
    s=world.store
    prior=s.scalar("SELECT inventory FROM firms WHERE id=1")
    with TestClient(create_app(world)) as client:
        batch=s.begin_write_batch("live_entity_day")
        try:
            s.update("firms",1,inventory=prior+1)
            for marker in (0,1):
                s.set_meta(tick=marker)
                response=client.get("/api/v2/entities/firm/1")
                assert response.status_code == 200
                assert response.json()["data"]["inventory"] == prior
        finally:
            s.end_write_batch(batch)
        assert client.get("/api/v2/entities/firm/1").json()["data"]["inventory"] == prior+1


@pytest.mark.parametrize("price", [3, 1000])
def test_merger_rounding_uses_reconstructible_holder_order(world, price):
    import json
    e, s = world.economy, world.store
    owner = e.business_control.operator_at(1)
    acquirer = e.business_control.operator_at(2)
    # Existing float holders were created after the founder, but canonical
    # holder identity rather than mutable share-row order owns rounding.
    original = s.query("SELECT holder_type,holder_id,qty FROM shares WHERE firm_id=1 AND qty>0 ORDER BY id")
    order = sorted((p["holder_type"], p["holder_id"]) for p in original)
    assert len(order) > 1
    merger = e.startups.propose_merger(1, acquirer, {"acquirer_firm_id":2,"target_firm_id":1,"price_cents":price})["merger_id"]
    assert e.startups.approve_merger(1, owner, merger)["ok"]
    s.update("mergers", merger, status="approved")
    assert e.startups.close_merger(2, acquirer, merger)["ok"]
    s.set_meta(tick=2)
    event = s.query_one("SELECT id,payload_json FROM events WHERE kind='merger_closed'")
    payload = json.loads(event["payload_json"])
    payouts = payload["settlement_payouts"]
    assert [(p["holder_type"],p["holder_id"]) for p in payouts] == order
    quantities = {(p["holder_type"],p["holder_id"]):p["qty"] for p in original}
    total = sum(quantities.values())
    amounts = [price * quantities[key] // total for key in order[:-1]]
    amounts.append(price - sum(amounts))
    assert [p["amount_cents"] for p in payouts] == amounts
    assert firm_finance_receipt(s,1,2)["terminal_reconciled"]
    # Even a reordering with identical integer payouts must not certify a
    # different ordering contract for this disposable research fixture.
    payload["settlement_payouts"] = list(reversed(payouts))
    s.update("events",event["id"],payload_json=json.dumps(payload))
    with pytest.raises(ValueError,match="merger payout order"):
        firm_finance_receipt(s,1,2)


def test_phase_committed_entity_is_not_a_completed_day_snapshot(world):
    import asyncio
    from fastapi.testclient import TestClient
    from server.app import create_app
    s = world.store
    with TestClient(create_app(world)) as client:
        result = asyncio.run(world.step(pause_after_phase=world.phases[0]))
        assert result["paused"] == "phase_boundary"
        assert s.tick == 0 and s.active_tick == 1 and not s.conn.in_transaction
        for tick in ("live", "0"):
            assert client.get(f"/api/v2/entities/firm/1?tick={tick}").status_code == 409
        # A resumed batch also cannot manufacture a completed-day snapshot
        # from a database whose committed frontier is itself a partial day.
        batch = s.begin_write_batch("resumed_partial_day")
        try:
            assert client.get("/api/v2/entities/firm/1").status_code == 409
        finally:
            s.end_write_batch(batch)
        resumed = client.post("/api/run/step")
        assert resumed.status_code == 200, resumed.text
        assert s.tick == 1 and s.active_tick is None
        response = client.get("/api/v2/entities/firm/1")
        assert response.status_code == 200
        assert response.json()["data"]["inventory"] == s.scalar("SELECT inventory FROM firms WHERE id=1")


def test_construction_work_turn_excludes_optional_disclosure():
    from agents.policies import founder_decision
    work = {"type":"perform_construction_work","project_id":1}
    context = {"my_firm":{"firm_id":1,"inventory":20,"price":288,"unit_cost":180,"cash":0,"employees":0},
               "construction_work":{"eligible_actions":[work]},
               "firm_disclosure_action":{"type":"publish_disclosure","firm_id":1}}
    assert founder_decision(context)["actions"] == [work]


def test_retired_issuer_term_sheet_does_not_block_valid_round(world):
    e,s = world.economy,world.store
    investor = s.scalar("SELECT id FROM agents WHERE role='vc_partner'")
    lawyer = s.scalar("SELECT id FROM agents WHERE role='lawyer'")
    sheets = []
    for fid in (2,3):
        issuer = e.business_control.operator_at(fid)
        proposal = e.startups.propose_term_sheet(1,investor,{"firm_id":fid,"instrument_type":"common_equity",
            "amount_cents":10000,"equity_bps":2000,"pre_money_cents":40000})
        sheet = proposal["term_sheet_id"]
        assert e.startups.accept_term_sheet(1,issuer,sheet)["ok"]
        assert e.startups.run_due_diligence(1,lawyer,sheet)["ok"]
        sheets.append(sheet)
    acquirer=e.business_control.operator_at(1)
    merger=e.startups.propose_merger(1,acquirer,{"acquirer_firm_id":1,"target_firm_id":2,"price_cents":10000})["merger_id"]
    assert e.startups.approve_merger(1,e.business_control.operator_at(2),merger)["ok"]
    s.update("mergers",merger,status="approved")
    assert e.startups.close_merger(2,acquirer,merger)["ok"]
    cash = e.ledger.balance(e.firms.get(2)["account_id"])
    assert not e.startups.close_funding_round(3,investor,sheets[0])["ok"]
    menu = world.runtime.ctx._startup_work(s.query_one("SELECT * FROM agents WHERE id=?", (investor,)),3,
        fund_cash=e.ledger.balance(e.ledger.agent_checking_id(investor)), fund_currency="USD")
    assert {"type":"close_funding_round","term_sheet_id":sheets[1]} in menu["eligible_actions"]
    assert e.startups.close_funding_round(3,investor,sheets[1])["ok"]
    assert e.ledger.balance(e.firms.get(2)["account_id"]) == cash


def test_retired_merger_target_does_not_block_new_proposal_or_approved_deal(world):
    e,s=world.economy,world.store
    owner=e.business_control.operator_at(1)
    stale=e.startups.propose_merger(1,owner,{"acquirer_firm_id":1,"target_firm_id":2,"price_cents":10000})["merger_id"]
    assert e.startups.approve_merger(1,e.business_control.operator_at(2),stale)["ok"]
    s.update("mergers",stale,status="approved")
    e.firms.bankrupt_firm(2,2)
    assert not e.startups.close_merger(3,owner,stale)["ok"]
    builder=world.runtime.ctx
    builder.config.setdefault("entrepreneurship",{}).update(enabled=True,activation_tick=0)
    firm=s.query_one("SELECT * FROM firms WHERE id=1")
    s.update("firms",3,sector=firm["sector"])
    assert _publish(world,2,e.business_control.operator_at(3),3)["ok"]
    s.set_meta(tick=2)
    action = builder._autonomous_merger_action(firm,3,{"minimum_merger_age_ticks":0,"maximum_merger_cash_share_bps":10000})
    assert action and action["target_firm_id"] == 3
    valid=e.startups.propose_merger(3,owner,action)["merger_id"]
    assert e.startups.approve_merger(3,e.business_control.operator_at(3),valid)["ok"]
    s.update("mergers",valid,status="approved")
    menu=builder._startup_work(s.query_one("SELECT * FROM agents WHERE id=?", (owner,)),3,firm=firm)
    assert {"type":"close_merger","merger_id":valid} in menu["eligible_actions"]
    assert e.startups.close_merger(3,owner,valid)["ok"]


def test_bankruptcy_extinguishment_requires_dated_event(world):
    e,s=world.economy,world.store
    e.firms.bankrupt_firm(3,1)
    s.set_meta(tick=3)
    assert firm_finance_receipt(s,1,2)["shares_outstanding"] > 0
    assert firm_finance_receipt(s,1,3)["shares_outstanding"] == 0
    s.update("firms",1,bankrupt_tick=2)
    with pytest.raises(ValueError,match="bankruptcy date lacks matching dated event"):
        firm_finance_receipt(s,1,2)


def test_merger_target_cannot_have_extra_closing_event_for_unclosed_agreement(world):
    import json
    from engine.ledger import Leg
    e,s=world.economy,world.store
    target=1
    owner=e.business_control.operator_at(target)
    acquirer=e.business_control.operator_at(2)
    first=e.startups.propose_merger(1,acquirer,{"acquirer_firm_id":2,"target_firm_id":target,"price_cents":10000})["merger_id"]
    extra=e.startups.propose_merger(1,e.business_control.operator_at(3),
        {"acquirer_firm_id":3,"target_firm_id":target,"price_cents":10000})["merger_id"]
    assert e.startups.approve_merger(1,owner,first)["ok"]
    s.update("mergers",first,status="approved")
    assert e.startups.close_merger(2,acquirer,first)["ok"]
    s.set_meta(tick=2)
    assert firm_finance_receipt(s,target,2)["terminal_reconciled"]
    payload=json.loads(s.scalar("SELECT payload_json FROM events WHERE kind='merger_closed'"))
    original_source=e.firms.get(2)["account_id"]
    other_source=e.firms.get(3)["account_id"]
    legs=[Leg(other_source if r["account_id"] == original_source else r["account_id"], r["delta_cents"])
          for r in s.query("SELECT account_id,delta_cents FROM ledger_entries WHERE txn_id=?", (payload["transaction_id"],))]
    separate_transaction=e.ledger.post(2,"merger_close",legs)
    payload.update(merger_id=extra,acquirer_firm_id=3,transaction_id=separate_transaction)
    s.log_event(2,"merger_closed",payload)
    assert e.ledger.reconcile()[0]
    with pytest.raises(ValueError,match="exactly one dated closing receipt"):
        firm_finance_receipt(s,target,2)


@pytest.mark.parametrize("version",[25,26])
def test_disclosure_type_matches_versioned_stored_contract(tmp_path,version):
    import json
    config=load_config("runs/firm-finance-rehearsal.yaml")
    config["engine_semantics_version"]=version
    w=_open(tmp_path/"world.db",config)
    try:
        e,s=w.economy,w.store
        owner,_,_=_actors(w)
        s.set_meta(active_tick=1)
        action={"type":"publish_disclosure","firm_id":1,"disclosure_type":"x"*61}
        if version==26:
            assert not ActionExecutor(e).execute_action(0,owner,action,phase="EXECUTION")["ok"]
            assert not ActionExecutor(e).execute_action(2,owner,action,phase="EXECUTION")["ok"]
        assert ActionExecutor(e).execute_action(1,owner,action,phase="EXECUTION")["ok"]
        row=s.query_one("SELECT id,payload_json FROM events WHERE kind='firm_disclosure_published'")
        payload=json.loads(row["payload_json"])
        assert s.scalar("SELECT disclosure_type FROM firm_disclosures")=="x"*60
        assert payload["disclosure_type"]=="x"*(60 if version==26 else 61)
        if version==26:
            s.set_meta(tick=1,active_tick=None)
            assert firm_finance_receipt(s,1,1)["terminal_reconciled"]
            payload["disclosure_type"]="contradictory"
            s.update("events",row["id"],payload_json=json.dumps(payload))
            with pytest.raises(ValueError,match="matching publication"):
                firm_finance_receipt(s,1,1)
    finally:
        w.close()


@pytest.mark.parametrize("hosted",[False,True])
def test_participant_publication_completion_reports_status_not_facts(world,hosted):
    import json
    from fastapi.testclient import TestClient
    from agents.participant import ParticipantService
    from server.app import create_app
    e,s=world.economy,world.store
    owner,_,_=_actors(world)
    config={**world.config,"participant_mode":{"enabled":True}}
    config.pop("acceptance",None)
    service=ParticipantService(s,world.runtime.ctx,config)
    world.runtime.participant=service
    service.acquire(owner,0,running=False)
    descriptor=next(v for v in service.action_catalog(owner) if v["type"]=="publish_disclosure")
    service.queue_action(0,descriptor["action"],running=False)
    row=s.query_one("SELECT id,action_json FROM participant_actions WHERE status='queued'")
    with TestClient(create_app(world,hosted_safe=hosted)) as client:
        batch=s.begin_write_batch("participant_publication")
        try:
            s.set_meta(active_tick=1)
            action=json.loads(row["action_json"])
            result=ActionExecutor(e).execute_action(1,owner,action)
            assert result["ok"] and result["facts"]
            service.complete(row["id"],[result],1)
            assert json.loads(s.scalar("SELECT result_json FROM participant_actions WHERE id=?",(row["id"],)))==[result]
            event=s.scalar("SELECT id FROM events WHERE kind='participant_action_executed'")
            publication=s.scalar("SELECT id FROM events WHERE kind='firm_disclosure_published'")
            s.set_meta(tick=1,active_tick=None)
            def visible():
                return {v["id"]:v for v in client.get("/api/events?limit=500").json()}
            receipts=visible()
            assert publication not in receipts
            expected=[{"ok":True,"disclosure_id":result["disclosure_id"]}]
            assert receipts[event]["payload"]["results"]==expected
            assert "facts" not in client.get(f"/api/v2/causal/{event}").json()["source_event"]["payload"]["results"][0]
            assert client.get("/api/participant").json()["last_result"]["result"]==expected
            assert client.get(f"/api/participant/history?agent_id={owner}").json()["items"][0]["result"]==expected
        finally:
            s.end_write_batch(batch)
        assert visible()[publication]["payload"]["facts"]==result["facts"]
        assert "facts" not in visible()[event]["payload"]["results"][0]


def test_same_day_trade_receipt_must_precede_bankruptcy_event(world):
    import json
    e,s=world.economy,world.store
    owner,buyer,_=_actors(world)
    e.exchange.place_order(2,owner,1,"sell",1,100)
    e.exchange.place_order(2,buyer,1,"buy",1,100)
    assert e.exchange.match_firm(2,1)
    e.firms.bankrupt_firm(2,1)
    s.set_meta(tick=2)
    assert firm_finance_receipt(s,1,2)["shares_outstanding"]==0
    trade=s.query_one("SELECT id,payload_json FROM events WHERE kind='trade'")
    # Actual same-day cash and ownership remain unchanged; only the recorded
    # event now claims the trade occurred after extinguishment.
    s.log_event(2,"trade",json.loads(trade["payload_json"]),phase="MARKET")
    s.execute("DELETE FROM events WHERE id=?", (trade["id"],))
    with pytest.raises(ValueError,match="trade after bankruptcy"):
        firm_finance_receipt(s,1,2)


def test_secondary_trade_rejects_noncanonical_offsetting_legs(world):
    import json
    e,s=world.economy,world.store
    owner,buyer,_=_actors(world)
    e.exchange.place_order(1,owner,1,"sell",1,100)
    e.exchange.place_order(1,buyer,1,"buy",1,100)
    assert e.exchange.match_firm(1,1)
    s.set_meta(tick=1)
    assert firm_finance_receipt(s,1,1)["terminal_reconciled"]
    tx=json.loads(s.scalar("SELECT payload_json FROM events WHERE kind='trade'"))["transaction_id"]
    wallet=e.ledger.agent_checking_id(buyer)
    leg=dict(s.query_one("SELECT * FROM ledger_entries WHERE txn_id=? AND account_id=?", (tx,wallet)))
    assert leg["delta_cents"]==-100
    lid=leg.pop("id")
    s.update("ledger_entries",lid,delta_cents=-110)
    s.insert("ledger_entries",**{**leg,"delta_cents":10})
    with pytest.raises(ValueError,match="settlement contract"):
        firm_finance_receipt(s,1,1)


def test_direct_publication_rolls_back_disclosure_when_event_write_fails(world,monkeypatch):
    e,s=world.economy,world.store
    owner,_,_=_actors(world)
    original=s.log_event
    def fail_publish(tick,kind,*args,**kwargs):
        if kind=="firm_disclosure_published":
            raise RuntimeError("declared publication journal failure")
        return original(tick,kind,*args,**kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(s,"log_event",fail_publish)
        with pytest.raises(RuntimeError,match="publication journal failure"):
            _publish(world,1,owner)
    assert s.scalar("SELECT COUNT(*) FROM firm_disclosures")==0
    assert s.scalar("SELECT COUNT(*) FROM events WHERE kind='firm_disclosure_published'")==0
    assert _publish(world,1,owner)["ok"]
    s.set_meta(tick=1)
    assert s.scalar("SELECT COUNT(*) FROM firm_disclosures")==1
    assert s.scalar("SELECT COUNT(*) FROM events WHERE kind='firm_disclosure_published'")==1
    assert firm_finance_receipt(s,1,1)["terminal_reconciled"]


@pytest.mark.parametrize("version",[25,26])
@pytest.mark.parametrize("hosted",[False,True])
def test_vc_causal_settlement_refs_follow_originating_version(tmp_path,version,hosted):
    import json
    from fastapi.testclient import TestClient
    from server.app import create_app
    config=load_config("runs/firm-finance-rehearsal.yaml")
    config["engine_semantics_version"]=version
    w=_open(tmp_path/"world.db",config)
    try:
        e,s=w.economy,w.store
        owner,_,_=_actors(w)
        vc=s.scalar("SELECT id FROM agents WHERE role='vc_partner'")
        firm=e.firms.found_firm(1,owner,"VC evidence issuer","services",opening_capital_cents=5000)
        pitch=e.vc.pitch(1,owner,firm,10000,"declared financing")
        result=ActionExecutor(e).execute_action(2,vc,{"type":"fund_pitch","pitch_id":pitch,"amount":10000,"equity_bps":2000})
        assert result["ok"],result
        s.set_meta(tick=2)
        proposal=s.scalar("SELECT id FROM action_proposals WHERE action_type='fund_pitch'")
        txn=s.scalar("SELECT id FROM transactions WHERE kind='vc_investment'")
        event=s.query_one("SELECT id,payload_json FROM events WHERE kind='vc_funded'")
        raw=json.loads(event["payload_json"])
        assert ("transaction_id" in raw)==(version==26)
        with TestClient(create_app(w,hosted_safe=hosted)) as client:
            response=client.get(f"/api/v2/causal/action_proposal/{proposal}")
            assert response.status_code==200
            graph=response.json()["data"]
            has_txn=any(n["kind"]=="ledger_transaction" and int(n["id"])==txn for n in graph["nodes"])
            assert has_txn==(version==25)
            receipt_edge=any(edge["evidence"].get("transaction_id")==txn for edge in graph["edges"])
            assert receipt_edge==(version==25)
            assert client.get(f"/api/v2/causal/ledger_transaction/{txn}").status_code==(404 if version==26 else 200)
    finally:
        w.close()


def test_stale_retired_pitch_cannot_block_viable_vc_pitch(world):
    import json
    e,s=world.economy,world.store
    investor=s.scalar("SELECT id FROM agents WHERE role='vc_partner'")
    builder=world.runtime.ctx
    builder.config.setdefault("entrepreneurship",{}).update(enabled=True,activation_tick=0)
    pitches=[]
    for fid in (2,3):
        owner=e.business_control.operator_at(fid)
        product=json.loads(e.firms.get(fid)["product_json"])
        product["business_idea"]={"title":"declared native startup"}
        s.update("firms",fid,product_json=json.dumps(product))
        pitch=e.vc.pitch(1,owner,fid,10000,"Declared native startup")
        assert pitch
        pitches.append(pitch)
    e.firms.bankrupt_firm(2,2)
    assert s.scalar("SELECT status FROM pitches WHERE id=?", (pitches[0],))=="pending"
    context=builder._vc_partner_context(s.query_one("SELECT * FROM agents WHERE id=?", (investor,)),3)
    assert [p["pitch_id"] for p in context["pending_pitches"]]==[pitches[1]]
    action=context["startup_work"]["eligible_actions"][0]
    assert action["type"]=="propose_term_sheet" and action["firm_id"]==3
    assert e.startups.propose_term_sheet(3,investor,action)["ok"]


def test_same_day_vc_issuance_must_precede_bankruptcy_event(world):
    import json
    e,s=world.economy,world.store
    owner=e.business_control.operator_at(2)
    investor=s.scalar("SELECT id FROM agents WHERE role='vc_partner'")
    pitch=e.vc.pitch(1,owner,2,10000,"Declared financing")
    assert e.vc.fund(2,pitch,investor,10000,2000)["ok"]
    e.firms.bankrupt_firm(2,2)
    s.set_meta(tick=2)
    assert firm_finance_receipt(s,2,2)["shares_outstanding"]==0
    event=s.query_one("SELECT id,payload_json FROM events WHERE kind='vc_funded'")
    s.log_event(2,"vc_funded",json.loads(event["payload_json"]),phase="EXECUTION")
    s.execute("DELETE FROM events WHERE id=?", (event["id"],))
    with pytest.raises(ValueError,match="VC issuance after bankruptcy"):
        firm_finance_receipt(s,2,2)


@pytest.mark.parametrize("listed_tick",[None,2])
def test_secondary_trade_requires_listing_on_or_before_trade_day(world,listed_tick):
    e,s=world.economy,world.store
    owner,buyer,_=_actors(world)
    e.exchange.place_order(1,owner,1,"sell",1,100)
    e.exchange.place_order(1,buyer,1,"buy",1,100)
    assert e.exchange.match_firm(1,1)
    s.set_meta(tick=2)
    s.update("firms",1,listed_tick=1)
    assert firm_finance_receipt(s,1,1)["status"]=="listed"
    s.update("firms",1,listed_tick=listed_tick)
    with pytest.raises(ValueError,match="trade before issuer listing"):
        firm_finance_receipt(s,1,1)


@pytest.mark.parametrize("kind",["founder","startup","ipo"])
def test_other_same_day_primary_issuance_must_precede_bankruptcy(world,kind):
    import json
    e,s=world.economy,world.store
    owner=e.business_control.operator_at(2)
    investor=s.scalar("SELECT id FROM agents WHERE role='vc_partner'")
    firm, day = 2, 2
    if kind=="founder":
        firm=e.firms.found_firm(day,owner,"Declared same-day venture","services")
        event_kind="company_founded"
    elif kind=="startup":
        sheet=e.startups.propose_term_sheet(1,investor,{"firm_id":firm,"instrument_type":"common_equity",
            "amount_cents":10000,"equity_bps":2000,"pre_money_cents":40000})["term_sheet_id"]
        assert e.startups.accept_term_sheet(1,owner,sheet)["ok"]
        lawyer=s.scalar("SELECT id FROM agents WHERE role='lawyer'")
        assert e.startups.run_due_diligence(1,lawyer,sheet)["ok"]
        assert e.startups.close_funding_round(day,investor,sheet)["ok"]
        event_kind="funding_round_closed"
    else:
        offer=e.firms.open_ipo(30,owner,firm,100,100)["offering_id"]
        assert e.firms.place_ipo_bid(31,investor,offer,100,120)["ok"]
        day=32
        assert e.firms.close_ipo(day,owner,offer)["ok"]
        event_kind="ipo"
    e.firms.bankrupt_firm(day,firm)
    s.set_meta(tick=day)
    assert firm_finance_receipt(s,firm,day)["shares_outstanding"]==0
    event=s.query_one("SELECT id,payload_json FROM events WHERE kind=? AND tick=? AND json_extract(payload_json,'$.firm_id')=?",
        (event_kind,day,firm))
    s.log_event(day,event_kind,json.loads(event["payload_json"]))
    s.execute("DELETE FROM events WHERE id=?", (event["id"],))
    with pytest.raises(ValueError,match="primary issuance after bankruptcy"):
        firm_finance_receipt(s,firm,day)


def test_receipt_rejects_untracked_outer_write_savepoint(world):
    s=world.store
    owner,_,_=_actors(world)
    with pytest.raises(RuntimeError,match="declared rollback"):
        with s.savepoint("untracked_day"):
            assert _publish(world,1,owner)["ok"]
            s.set_meta(tick=1,active_tick=None)
            with pytest.raises(ValueError,match="tracked committed boundary"):
                firm_finance_receipt(s,1,1)
            raise RuntimeError("declared rollback")
    assert s.tick==0 and not s.scalar("SELECT COUNT(*) FROM firm_disclosures")
    with s.savepoint("untracked_commit"):
        assert _publish(world,1,owner)["ok"]
        s.set_meta(tick=1,active_tick=None)
        with pytest.raises(ValueError,match="tracked committed boundary"):
            firm_finance_receipt(s,1,1)
    assert firm_finance_receipt(s,1,1)["terminal_reconciled"]


def test_prepared_merger_terms_use_only_prior_public_target_cash(world):
    e,s=world.economy,world.store
    acquirer=e.firms.get(1)
    target_owner=e.business_control.operator_at(2)
    s.update("firms",2,sector=acquirer["sector"])
    e.firms.list_firm(0,2,None,1000)
    builder=world.runtime.ctx
    settings={"minimum_merger_age_ticks":0,"maximum_merger_cash_share_bps":10000,"merger_premium_bps":1000}
    assert builder._autonomous_merger_action(acquirer,1,settings) is None
    assert _publish(world,1,target_owner,2)["ok"]
    s.set_meta(tick=1)
    first=builder._autonomous_merger_action(acquirer,2,settings)
    assert first and first["target_firm_id"]==2
    target_account=e.firms.get(2)["account_id"]
    published=e.ledger.balance(target_account)
    assert first["price_cents"]==published*11000//10000
    e.ledger.transfer(2,target_account,e.ledger.system_account(SYS_EXTERNAL),10000,kind="private_cash_change")
    assert builder._autonomous_merger_action(acquirer,2,settings)==first
    assert _publish(world,2,target_owner,2)["ok"]
    assert builder._autonomous_merger_action(acquirer,2,settings)==first
    s.set_meta(tick=2)
    later=builder._autonomous_merger_action(acquirer,3,settings)
    assert later["price_cents"]==(published-10000)*11000//10000


def test_trade_event_must_precede_same_day_merger_closing(world):
    import json
    e,s=world.economy,world.store
    owner,buyer,_=_actors(world)
    acquirer=e.business_control.operator_at(2)
    e.exchange.place_order(2,owner,1,"sell",1,100)
    e.exchange.place_order(2,buyer,1,"buy",1,100)
    assert e.exchange.match_firm(2,1)
    merger=e.startups.propose_merger(1,acquirer,{"acquirer_firm_id":2,"target_firm_id":1,"price_cents":10000})["merger_id"]
    assert e.startups.approve_merger(1,owner,merger)["ok"]
    s.update("mergers",merger,status="approved")
    assert e.startups.close_merger(2,acquirer,merger)["ok"]
    s.set_meta(tick=2)
    assert firm_finance_receipt(s,1,2)["status"]=="acquired"
    trade=s.query_one("SELECT id,payload_json FROM events WHERE kind='trade'")
    s.log_event(2,"trade",json.loads(trade["payload_json"]),phase="MARKET")
    s.execute("DELETE FROM events WHERE id=?", (trade["id"],))
    with pytest.raises(ValueError,match="trade event after merger closing"):
        firm_finance_receipt(s,1,2)


def test_later_borrower_cannot_claim_historical_chargeoff_transaction(world):
    import json
    e,s=world.economy,world.store
    _,buyer,_=_actors(world)
    for firm_id in (1,2):
        account=e.firms.get(firm_id)["account_id"]
        e.ledger.transfer(1,e.ledger.agent_checking_id(buyer),account,30000,kind="goods_purchase")
        bank=s.scalar("SELECT bank_id FROM accounts WHERE id=?", (account,))
        assert e.bank.disburse_loan(2,bank,"firm",firm_id,LoanTerms(10000,0,30),collateral={"cash":1000})
        e.ledger.transfer(3,account,e.ledger.system_account(SYS_EXTERNAL),e.ledger.balance(account)-500,kind="production_input")
    e.firms.bankrupt_firm(4,1)
    s.set_meta(tick=4)
    assert firm_finance_receipt(s,1,4)["terminal_reconciled"]
    e.firms.bankrupt_firm(6,2)
    s.set_meta(tick=6)
    assert firm_finance_receipt(s,1,4)["active_principal_cents"]==0
    first,second=s.query("SELECT id,payload_json FROM events WHERE kind='loan_default' ORDER BY id")
    a,b=[json.loads(row["payload_json"]) for row in (first,second)]
    assert a["ledger_charged_off_cents"]>0 and b["ledger_charged_off_cents"]>0
    b["chargeoff_transaction_id"]=a["chargeoff_transaction_id"]
    s.update("events",second["id"],payload_json=json.dumps(b))
    with pytest.raises(ValueError,match="not uniquely claimed across borrowers"):
        firm_finance_receipt(s,1,4)


def test_estate_unlisted_sale_event_must_precede_same_day_bankruptcy(estate_case):
    import json
    from tests.test_semantics20_unlisted_sales import sale_case,bid,accept
    c=sale_case(estate_case)
    e,s=c.e,c.store
    placed=bid(c)
    marker=s.log_event(3,"declared_fixture_marker")
    assert placed["ok"] and accept(c,placed["bid_id"])["ok"]
    e.firms.bankrupt_firm(3,c.firm)
    config=json.loads(s.get_meta()["config_json"]);config["engine_semantics_version"]=26
    s.set_meta(tick=3,config_json=json.dumps(config))
    assert firm_finance_receipt(s,c.firm,3)["shares_outstanding"]==0
    sale=s.query_one("SELECT id,payload_json FROM events WHERE kind='estate_unlisted_sold'")
    payload=json.loads(sale["payload_json"]);payload["amount_cents"]+=1
    s.update("events",sale["id"],payload_json=json.dumps(payload))
    with pytest.raises(ValueError,match="estate sale event differs"):
        firm_finance_receipt(s,c.firm,3)
    s.update("events",sale["id"],payload_json=sale["payload_json"])
    bankruptcy=s.query_one("SELECT id,payload_json,subject_type,subject_id FROM events WHERE kind='bankruptcy' AND json_extract(payload_json,'$.firm_id')=?",(c.firm,))
    s.update("events",marker,kind="bankruptcy",payload_json=bankruptcy["payload_json"],subject_type=bankruptcy["subject_type"],subject_id=bankruptcy["subject_id"])
    s.execute("DELETE FROM events WHERE id=?", (bankruptcy["id"],))
    with pytest.raises(ValueError,match="estate sale after bankruptcy"):
        firm_finance_receipt(s,c.firm,3)


def test_backfill_page_and_envelope_share_selected_boundary(world,monkeypatch):
    import server.v2_api as api
    from fastapi.testclient import TestClient
    from server.app import create_app
    s=world.store
    s.set_meta(tick=1)
    for tick in (1,2):
        s.execute("INSERT INTO projection_commits(tick,phase,domains_json) VALUES(?,?,?)",
            (tick,"FINALIZE",'["events"]'))
    original=api.build_backfill
    def advance(store,*args,**kwargs):
        # Model the writer release after the route chose day 1.
        store.set_meta(tick=2)
        return original(store,*args,**kwargs)
    monkeypatch.setattr(api,"build_backfill",advance)
    with TestClient(create_app(world)) as client:
        response=client.get("/api/v2/backfill?after=0")
        assert response.status_code==200
        result=response.json()
        assert result["tick"]==1
        assert [r["tick"] for r in result["data"]["commits"]]==[1]
        cursor=result["event_cursor"]
        assert cursor==result["data"]["commits"][-1]["event_cursor"]
        next_page=client.get(f"/api/v2/backfill?after={cursor}").json()
        assert next_page["tick"]==2 and [r["tick"] for r in next_page["data"]["commits"]]==[2]


@pytest.mark.parametrize("rollback",[False,True])
def test_tracked_day_batch_receipt_uses_committed_loan_rows(world,rollback):
    e,s=world.economy,world.store
    _,buyer,account=_actors(world)
    e.ledger.transfer(1,e.ledger.agent_checking_id(buyer),account,30000,kind="goods_purchase")
    bank=s.scalar("SELECT bank_id FROM accounts WHERE id=?", (account,))
    loan=e.bank.disburse_loan(2,bank,"firm",1,LoanTerms(10000,0,30),collateral={"cash":1000})
    assert loan
    s.set_meta(tick=2)
    prior=firm_finance_receipt(s,1,2)
    assert prior["terminal_reconciled"] and prior["active_principal_cents"]==10000
    batch=s.begin_write_batch("payment_day")
    try:
        s.set_meta(active_tick=32)
        e.bank.process_due_loans(32)
        assert s.scalar("SELECT status FROM loans WHERE id=?", (loan,))=="paid"
        s.set_meta(tick=32,active_tick=None)
        assert s.tick==32 and s.committed_tick==2
        assert firm_finance_receipt(s,1,2)==prior
        with pytest.raises(ValueError,match="committed tick"):
            firm_finance_receipt(s,1,32)
    finally:
        s.end_write_batch(batch,rollback=rollback)
    if rollback:
        assert firm_finance_receipt(s,1,2)==prior
    else:
        assert firm_finance_receipt(s,1,32)["active_principal_cents"]==0
        assert firm_finance_receipt(s,1,2)["active_principal_cents"]==10000


@pytest.mark.parametrize("kind",["founder","vc","startup","ipo"])
def test_common_event_order_rejects_sale_before_same_day_primary_issuance(world,kind):
    import json
    e,s=world.economy,world.store
    owner=e.business_control.operator_at(2)
    investor=s.scalar("SELECT id FROM agents WHERE role='vc_partner'")
    buyer=e.business_control.operator_at(1)
    firm,day=2,2
    seller=investor
    if kind=="founder":
        seller=owner
        firm=e.firms.found_firm(day,owner,"Same-day trade issuer","services")
        event_kind="company_founded"
    elif kind=="vc":
        pitch=e.vc.pitch(1,owner,firm,10000,"Declared financing")
        assert e.vc.fund(day,pitch,investor,10000,2000)["ok"]
        event_kind="vc_funded"
    elif kind=="startup":
        sheet=e.startups.propose_term_sheet(1,investor,{"firm_id":firm,"instrument_type":"common_equity",
            "amount_cents":10000,"equity_bps":2000,"pre_money_cents":40000})["term_sheet_id"]
        assert e.startups.accept_term_sheet(1,owner,sheet)["ok"]
        lawyer=s.scalar("SELECT id FROM agents WHERE role='lawyer'")
        assert e.startups.run_due_diligence(1,lawyer,sheet)["ok"]
        assert e.startups.close_funding_round(day,investor,sheet)["ok"]
        event_kind="funding_round_closed"
    else:
        offer=e.firms.open_ipo(30,owner,firm,100,100)["offering_id"]
        assert e.firms.place_ipo_bid(31,investor,offer,100,120)["ok"]
        day=32
        assert e.firms.close_ipo(day,owner,offer)["ok"]
        event_kind="ipo"
    if kind!="ipo":
        e.firms.list_firm(day,firm,None,1000)
    assert e.exchange.shares_held(firm,"agent",seller)>0
    e.exchange.place_order(day,seller,firm,"sell",1,100)
    e.exchange.place_order(day,buyer,firm,"buy",1,100)
    assert e.exchange.match_firm(day,firm)
    s.set_meta(tick=day)
    assert firm_finance_receipt(s,firm,day)["terminal_reconciled"]
    event=s.query_one("SELECT id,payload_json FROM events WHERE kind=? AND tick=? AND json_extract(payload_json,'$.firm_id')=?",
        (event_kind,day,firm))
    s.log_event(day,event_kind,json.loads(event["payload_json"]))
    s.execute("DELETE FROM events WHERE id=?", (event["id"],))
    with pytest.raises(ValueError,match="ordered share journal reconstructed negative ownership"):
        firm_finance_receipt(s,firm,day)


def test_eur_term_sheet_action_without_explicit_currency_uses_issuer_wallet(world):
    from tests.test_credit_semantics7 import _make_bank,_make_agent
    e,s=world.economy,world.store
    bank,_,_=_make_bank(e,"EUR")
    owner,wallet=_make_agent(e,bank,"EUR","EUR founder")
    investor,investor_wallet=_make_agent(e,bank,"EUR","EUR investor")
    for actor,account in ((owner,wallet),(investor,investor_wallet)):
        e.households.register_person(0,actor,"genesis")
        e.ledger.transfer(1,e.ledger.system_account(SYS_EXTERNAL,currency_code="EUR"),account,100000)
    s.update("agents",investor,role="vc_partner")
    firm=e.firms.found_firm(1,owner,"EUR startup","services")
    result=ActionExecutor(e).execute_action(1,investor,{"type":"propose_term_sheet","firm_id":firm,
        "instrument_type":"common_equity","amount_cents":10000,"equity_bps":2000,"pre_money_cents":40000})
    assert result["ok"],result
    assert s.scalar("SELECT currency_code FROM term_sheets WHERE id=?", (result["term_sheet_id"],))=="EUR"


def test_receipt_requires_explicit_underwriting_contract_not_legacy_cash_loan(tmp_path):
    config=load_config("runs/firm-finance-rehearsal.yaml")
    config.pop("bank_funding")
    w=_open(tmp_path/"legacy-credit.db",config)
    try:
        e,s=w.economy,w.store
        _,_,account=_actors(w)
        bank=s.scalar("SELECT bank_id FROM accounts WHERE id=?", (account,))
        assert e.bank.funding_policy is None
        assert e.bank.disburse_loan(1,bank,"firm",1,LoanTerms(100,0,30))
        assert not s.scalar("SELECT COUNT(*) FROM events WHERE kind='bank_underwriting'")
        s.set_meta(tick=1)
        with pytest.raises(ValueError,match="recorded bank funding contract"):
            firm_finance_receipt(s,1,1)
    finally:
        w.close()


@pytest.mark.parametrize("instrument",["preferred_equity","convertible","vc"])
def test_primary_issuance_quantity_must_match_recorded_equity_terms(world,instrument):
    import json
    e,s=world.economy,world.store
    owner=e.business_control.operator_at(2)
    investor=s.scalar("SELECT id FROM agents WHERE role='vc_partner'")
    initial=e.firms.get(2)["shares_outstanding"]
    if instrument=="vc":
        pitch=e.vc.pitch(1,owner,2,10000,"Declared VC funding")
        result=e.vc.fund(2,pitch,investor,10000,2000)
        event_kind="vc_funded"
        bps=2000
    else:
        terms={"firm_id":2,"instrument_type":instrument,"amount_cents":10000}
        if instrument=="convertible":
            terms["valuation_cap_cents"]=30000
            bps=2500
        else:
            terms.update(equity_bps=2000,pre_money_cents=40000)
            bps=2000
        sheet=e.startups.propose_term_sheet(1,investor,terms)["term_sheet_id"]
        assert e.startups.accept_term_sheet(1,owner,sheet)["ok"]
        lawyer=s.scalar("SELECT id FROM agents WHERE role='lawyer'")
        assert e.startups.run_due_diligence(1,lawyer,sheet)["ok"]
        result=e.startups.close_funding_round(2,investor,sheet)
        event_kind="funding_round_closed"
    assert result["ok"]
    s.set_meta(tick=2)
    issued=max(1,round(initial*bps/(10000-bps)))
    assert result["shares_issued"]==issued
    assert firm_finance_receipt(s,2,2)["shares_outstanding"]==initial+issued
    # All mutable quantities and event quantities agree, but contradict terms.
    e.exchange._adjust_shares(2,"agent",investor,7)
    s.update("firms",2,shares_outstanding=initial+issued+7)
    if instrument=="vc":
        s.update("pitches",pitch,shares_issued=issued+7)
    else:
        s.update("funding_rounds",result["funding_round_id"],shares_issued=issued+7)
    event=s.query_one("SELECT id,payload_json FROM events WHERE kind=?", (event_kind,))
    payload=json.loads(event["payload_json"]);payload["shares_issued"]=issued+7
    s.update("events",event["id"],payload_json=json.dumps(payload))
    with pytest.raises(ValueError,match="issued shares differ from recorded funding equity terms"):
        firm_finance_receipt(s,2,2)


@pytest.mark.parametrize("rollback",[False,True])
def test_in_memory_writer_batch_has_explicit_receipt_boundary(rollback):
    from pathlib import Path
    w=_open(Path(":memory:"),load_config("runs/firm-finance-rehearsal.yaml"))
    try:
        e,s=w.economy,w.store
        _,buyer,account=_actors(w)
        e.ledger.transfer(1,e.ledger.agent_checking_id(buyer),account,30000,kind="goods_purchase")
        bank=s.scalar("SELECT bank_id FROM accounts WHERE id=?", (account,))
        assert e.bank.disburse_loan(2,bank,"firm",1,LoanTerms(10000,0,30),collateral={"cash":1000})
        s.set_meta(tick=2)
        assert firm_finance_receipt(s,1,2)["active_principal_cents"]==10000
        batch=s.begin_write_batch("memory_day")
        try:
            s.set_meta(active_tick=32)
            e.bank.process_due_loans(32)
            s.set_meta(tick=32,active_tick=None)
            with pytest.raises(ValueError,match="unavailable during in-memory write batch"):
                firm_finance_receipt(s,1,2)
        finally:
            s.end_write_batch(batch,rollback=rollback)
        expected=10000 if rollback else 0
        assert firm_finance_receipt(s,1,s.tick)["active_principal_cents"]==expected
    finally:
        w.close()


@pytest.mark.parametrize("hosted",[False,True])
def test_participant_merger_status_and_history_hide_private_settlement_refs(world,hosted):
    import json
    from fastapi.testclient import TestClient
    from agents.participant import ParticipantService
    from server.app import create_app
    e,s=world.economy,world.store
    owner=e.business_control.operator_at(1)
    acquirer=e.business_control.operator_at(2)
    merger=e.startups.propose_merger(0,acquirer,{"acquirer_firm_id":2,"target_firm_id":1,"price_cents":10000})["merger_id"]
    assert e.startups.approve_merger(0,owner,merger)["ok"]
    s.update("mergers",merger,status="approved")
    world.runtime.ctx.config.setdefault("entrepreneurship",{}).update(enabled=True,activation_tick=0)
    config={**world.config,"participant_mode":{"enabled":True}}
    config.pop("acceptance",None)
    service=ParticipantService(s,world.runtime.ctx,config)
    world.runtime.participant=service
    service.acquire(acquirer,0,running=False)
    descriptor=next(v for v in service.action_catalog(acquirer) if v["type"]=="close_merger")
    service.queue_action(0,descriptor["action"],running=False)
    row=s.query_one("SELECT id,action_json FROM participant_actions WHERE status='queued'")
    with TestClient(create_app(world,hosted_safe=hosted)) as client:
        batch=s.begin_write_batch("participant_merger")
        try:
            s.set_meta(active_tick=1)
            result=ActionExecutor(e).execute_action(1,acquirer,json.loads(row["action_json"]))
            assert result["ok"] and result["transaction_id"]
            service.complete(row["id"],[result],1)
            assert json.loads(s.scalar("SELECT result_json FROM participant_actions WHERE id=?",(row["id"],)))==[result]
            expected=[{"ok":True,"merger_id":merger,"status":"closed"}]
            assert client.get("/api/participant").json()["last_result"]["result"]==expected
            assert client.get(f"/api/participant/history?agent_id={acquirer}").json()["items"][0]["result"]==expected
        finally:
            s.end_write_batch(batch)
