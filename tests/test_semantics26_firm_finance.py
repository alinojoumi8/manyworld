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
    assert not executor.execute_action(1, other, action)["ok"]
    disclosure = executor.execute_action(1, owner, action)
    assert disclosure["ok"]
    assert disclosure["facts"]["operating_inflow_cents"] == 30_000
    assert _listing(w, 1) == first
    published = _listing(w, 2)
    assert published["disclosure"]["facts"]["revenue_cents"] == 30_000
    e.ledger.transfer(2, account, e.ledger.system_account(SYS_EXTERNAL), 500, kind="production_input")
    s.update("firms", 1, inventory=999)
    assert _listing(w, 3)["disclosure"] == published["disclosure"]
    assert _listing(w, 1) == first
    assert executor.execute_action(3, owner, action)["ok"]
    assert _listing(w, 3)["disclosure"] == published["disclosure"]
    assert _listing(w, 4)["disclosure"]["facts"]["operating_outflow_cents"] == -500
    assert e.ledger.reconcile()[0]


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
    assert e.startups.publish_disclosure(1, owner, 1)["ok"]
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


def test_disclosure_cash_flow_reconciles_to_publication_not_same_day_close(world):
    w = world
    owner, other, account = _actors(w)
    e, s = w.economy, w.store
    e.ledger.transfer(1, e.ledger.agent_checking_id(other), account, 30000, kind="goods_purchase")
    assert e.startups.publish_disclosure(1, owner, 1)["ok"]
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
    order = e.exchange.place_order(1, target_owner, target, "sell", 1, 100)
    before = firm_finance_receipt(s, target, 0)
    assert e.startups.close_merger(2, acquirer_owner, merger)["ok"]
    assert s.scalar("SELECT status FROM orders WHERE id=?", (order,)) == "cancelled"
    s.set_meta(tick=2)
    after = firm_finance_receipt(s, target, 2)
    assert after["status"] == "acquired" and after["public_listing"] is None
    assert after["holdings"] == before["holdings"]  # Existing non-tradable cap-table contract.
    assert any(row["kind"] == "cash_merger" and row["amount_cents"] == 10001 for row in after["corporate_actions"])
    assert firm_finance_receipt(s, target, 1)["public_listing"] is not None
    assert not e.startups.close_merger(3, acquirer_owner, merger)["ok"]
    assert not e.startups.publish_disclosure(3, target_owner, target)["ok"]
    assert e.ledger.reconcile()[0]


def test_founder_only_publication_choice_and_funding_round(world):
    from agents.participant import ParticipantService
    from agents.policies import founder_decision

    w = world
    e, s = w.economy, w.store
    listed_owner, outsider, _ = _actors(w)
    builder = w.runtime.ctx
    context = builder.build(s.query_one("SELECT * FROM agents WHERE id=?", (listed_owner,)), 1, read_only=True)
    assert context["firm_disclosure_action"]["firm_id"] == 1
    other_context = builder.build(s.query_one("SELECT * FROM agents WHERE id=?", (outsider,)), 1, read_only=True)
    assert not other_context.get("firm_disclosure_action")
    assert any(a["type"] == "publish_disclosure" for a in founder_decision(context)["actions"])
    participant = ParticipantService(s, builder, w.config)
    assert any(a["type"] == "publish_disclosure" and a["enabled"] for a in participant.action_catalog(listed_owner))
    assert not any(a["type"] == "publish_disclosure" for a in participant.action_catalog(outsider))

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


def test_new_accounting_provenance_is_not_an_observer_payload(world):
    from server.projections.decisions import observer_event_payload, is_private_firm_finance_event
    from server.projections.events import build_events

    w = world
    owner, other, _ = _actors(w)
    e, s = w.economy, w.store
    assert e.startups.publish_disclosure(1, owner, 1)["ok"]
    e.exchange.place_order(1, owner, 1, "sell", 2, 200)
    e.exchange.place_order(1, other, 1, "buy", 2, 200)
    assert e.exchange.match_firm(1, 1)
    s.set_meta(tick=1)
    for kind, fields in (("firm_disclosure_published", {"ledger_entry_frontier"}),
                         ("trade", {"trade_id", "transaction_id", "buyer_account_id", "seller_account_id"})):
        from engine.store import load_json
        raw = load_json(s.scalar("SELECT payload_json FROM events WHERE kind=? ORDER BY id DESC LIMIT 1", (kind,)), {})
        assert fields <= raw.keys() and is_private_firm_finance_event(kind, raw)
        projected = observer_event_payload(kind, raw)
        assert not fields & projected.keys()
    page = build_events(s, as_of_tick=1, after_id=0, limit=500, kinds=("firm_disclosure_published", "trade"))
    assert "ledger_entry_frontier" not in str(page) and "buyer_account_id" not in str(page)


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
