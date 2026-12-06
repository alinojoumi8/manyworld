"""Known-answer cash-funded lending, rejection, payment and default tests."""
from __future__ import annotations

import json

import pytest

from engine.bank_funding import FundingPolicy
from engine.credit import LoanTerms
from engine.ledger import SYS_EXTERNAL
from research.production_network_experiment import _open
from run_config import load_config


@pytest.fixture
def open_world(tmp_path):
    worlds = []

    def make(regime="capital_supplemented", **changes):
        cfg = load_config("runs/bank-funding-rehearsal.yaml")
        cfg["bank_funding"].update(regime=regime, **changes)
        cfg["banks"]["initial_reserve_ratio"] = 0.10
        w = _open(tmp_path / f"world-{len(worlds)}.db", cfg)
        worlds.append(w)
        return w

    yield make
    for w in worlds:
        w.close()


def _receipt(w):
    return json.loads(w.store.scalar("SELECT payload_json FROM events WHERE kind='bank_underwriting' ORDER BY id DESC LIMIT 1"))


def _firm(w, firm=1):
    row = w.store.query_one("SELECT f.account_id,a.bank_id,f.founder_agent_id FROM firms f JOIN accounts a ON a.id=f.account_id WHERE f.id=?", (firm,))
    return row["account_id"], row["bank_id"], row["founder_agent_id"]


def _operating_sale(w, amount=30_000, tick=1):
    account, bank, founder = _firm(w)
    buyer = w.economy.ledger.agent_checking_id(founder)
    return w.economy.ledger.transfer(tick, buyer, account, amount, kind="goods_purchase")


def _loan(w, amount=10_000, tick=2, term=30, collateral=1000):
    _, bank_id, _ = _firm(w)
    return w.economy.bank.disburse_loan(tick, bank_id, "firm", 1, LoanTerms(amount, 0, term), collateral={"cash":collateral})


def test_funding_regimes_differ_only_in_funding_and_reconcile(open_world):
    for regime in ("reserves_only", "capital_supplemented"):
        w = open_world(regime)
        _operating_sale(w)
        account, bank, _ = _firm(w)
        b = w.economy.bank
        before = b.funding_snapshot(bank)
        cash = w.economy.ledger.balance(account)
        assert before["capital_cash_cents"] > 0
        loan = _loan(w)
        receipt = _receipt(w)
        if regime == "reserves_only":
            assert loan is None and receipt["reason"] == "insufficient_reserves"
            assert b.funding_snapshot(bank) == before
            assert w.economy.ledger.balance(account) == cash
        else:
            assert loan is not None and receipt["reason"] == "approved"
            funded = receipt["required_capital_funding_cents"]
            assert funded > 0
            after = b.funding_snapshot(bank)
            assert after["deposit_cents"] == before["deposit_cents"] + 10_000
            assert after["active_principal_cents"] == 10_000
            assert after["reserves_cents"] == before["reserves_cents"] + funded - 10_000
            assert after["capital_cash_cents"] == before["capital_cash_cents"] - funded
            assert after["reserves_cents"] == receipt["projected_reserve_floor_cents"]
            assert w.economy.ledger.balance(account) == cash + 10_000
            assert receipt["after"] == after
            b.process_due_loans(32)
            assert w.store.scalar("SELECT status FROM loans WHERE id=?", (loan,)) == "paid"
            assert b.outstanding_loans(bank) == 0
            assert b.reserves(bank) == after["reserves_cents"] + 10_000
        assert w.economy.ledger.reconcile()[0]


def test_financing_is_not_earned_revenue_and_same_day_excluded(open_world):
    w = open_world()
    account, _, founder = _firm(w)
    buyer = w.economy.ledger.agent_checking_id(founder)
    w.economy.ledger.transfer(1, buyer, account, 30_000, kind="equity_investment")
    _operating_sale(w, tick=2)
    assert _loan(w) is None
    assert _receipt(w)["reason"] == "insufficient_operating_cash_flow"
    assert _receipt(w)["operating_cash_flow_cents"] == 0
    assert _loan(w, tick=3) is not None


def test_pledge_not_escrow_default_and_bankruptcy(open_world):
    for bankruptcy in (False, True):
        w = open_world()
        _operating_sale(w)
        account, bank, _ = _firm(w)
        b, l = w.economy.bank, w.economy.ledger
        loan = _loan(w)
        assert loan is not None
        capital = b.funding_snapshot(bank)["capital_cash_cents"]
        sink = l.system_account(SYS_EXTERNAL)
        l.transfer(3, account, sink, l.balance(account) - 500, kind="production_input")
        if bankruptcy:
            w.economy.firms.bankrupt_firm(4, 1)
        else:
            for day in (32, 62, 92):
                b.process_due_loans(day)
        row = w.store.query_one("SELECT status,outstanding_cents FROM loans WHERE id=?", (loan,))
        assert tuple(row) == ("default", 0)
        payload = json.loads(w.store.scalar("SELECT payload_json FROM events WHERE kind='loan_default' ORDER BY id DESC LIMIT 1"))
        assert payload["recovered_cents"] == 500
        assert payload["charged_off_cents"] == 9500
        assert b.funding_snapshot(bank)["capital_cash_cents"] == capital - 9500
        assert l.balance(account) == 0
        assert l.reconcile()[0]


def test_insufficient_collateral_capital_and_wrong_bank_reject_without_cash_mutation(open_world):
    w = open_world()
    _operating_sale(w)
    _, bank, _ = _firm(w)
    b, l = w.economy.bank, w.economy.ledger
    before = b.funding_snapshot(bank)
    assert _loan(w, collateral=999) is None
    assert _receipt(w)["reason"] == "insufficient_cash_collateral"
    assert b.disburse_loan(2, 2, "firm", 1, LoanTerms(10000, 0, 30), collateral={"cash":1000}) is None
    assert _receipt(w)["reason"] == "borrower_must_have_active_same_bank_deposit"
    assert b.funding_snapshot(bank) == before
    row = b.get(bank)
    l.transfer(2, row["equity_account_id"], l.system_account(SYS_EXTERNAL), before["capital_cash_cents"] - 1000)
    before = b.funding_snapshot(bank)
    assert _loan(w) is None
    assert _receipt(w)["reason"] == "insufficient_capital_buffer"
    assert b.funding_snapshot(bank) == before
    assert l.reconcile()[0]


def test_policy_is_strict_and_opt_in():
    cfg = load_config("runs/bank-funding-rehearsal.yaml")
    assert FundingPolicy.from_config({}, 24) is None
    assert FundingPolicy.from_config({}, 25) is None
    with pytest.raises(ValueError, match="requires Semantics 25"):
        FundingPolicy.from_config(cfg, 24)
    cfg["bank_funding"]["min_capital_buffer_bps"] = True
    with pytest.raises(ValueError):
        FundingPolicy.from_config(cfg, 25)


def test_application_keeps_pledge_and_requires_requested_bank_officer(open_world):
    w = open_world()
    _operating_sale(w)
    _, bank, founder = _firm(w)
    executor = w.runtime.executor
    def action(actor, tick, kind, **kwargs):
        return executor.execute_action(tick, actor, {"type":kind, **kwargs})
    app = action(founder, 2, "apply_loan", bank_id=bank, amount=10_000,
                 as_firm=True, firm_id=1, cash_collateral_cents=1000, purpose="working capital")
    assert app["ok"], app
    app_id = app["application_id"]
    assert not action(3, 2, "deny_loan", application_id=app_id)["ok"]
    assert not action(3, 2, "approve_loan", application_id=app_id, term_ticks=30)["ok"]
    assert w.store.scalar("SELECT status FROM loan_applications WHERE id=?", (app_id,)) == "pending"
    result = action(2, 3, "approve_loan", application_id=app_id, rate_bps=300, term_ticks=30)
    assert result["ok"], result
    assert _receipt(w)["application_id"] == app_id
    assert _receipt(w)["requested_cash_collateral_cents"] == 1000
    assert w.economy.ledger.reconcile()[0]


def test_liquidity_support_spends_only_spare_capital_cash(open_world):
    for regime in ("reserves_only", "capital_supplemented"):
        w = open_world(regime)
        b = w.economy.bank
        _, bank, _ = _firm(w)
        ledger = w.economy.ledger
        reserve = b.get(bank)["reserve_account_id"]
        ledger.transfer(1, reserve, ledger.system_account(SYS_EXTERNAL), ledger.balance(reserve))
        before = b.funding_snapshot(bank)
        used = b.capital_liquidity_support(1, bank, before["capital_cash_cents"] + 1)
        if regime == "reserves_only":
            assert used == 0 and b.funding_snapshot(bank) == before
        else:
            assert used == before["capital_cash_cents"]
            after = b.funding_snapshot(bank)
            assert after["capital_cash_cents"] == 0
            assert after["reserves_cents"] == before["reserves_cents"] + used
            assert after["deposit_cents"] == before["deposit_cents"]
        assert w.economy.ledger.reconcile()[0]


def test_stress_respects_loan_book_buffer_and_records_unabsorbed_loss(open_world):
    w = open_world()
    _operating_sale(w)
    account, bank, _ = _firm(w)
    b, l = w.economy.bank, w.economy.ledger
    loan = _loan(w)
    assert loan is not None
    reserve = b.get(bank)["reserve_account_id"]
    l.transfer(3, reserve, l.system_account(SYS_EXTERNAL), l.balance(reserve))
    before = b.funding_snapshot(bank)
    floor = 1000
    funded = b.capital_liquidity_support(3, bank, before["capital_cash_cents"])
    assert funded == before["capital_cash_cents"] - floor
    assert b.funding_snapshot(bank)["capital_cash_cents"] == floor
    l.transfer(4, account, l.system_account(SYS_EXTERNAL), l.balance(account), kind="production_input")
    for day in (32, 62, 92):
        b.process_due_loans(day)
    payload = json.loads(w.store.scalar("SELECT payload_json FROM events WHERE kind='loan_default' ORDER BY id DESC LIMIT 1"))
    assert payload["outstanding_before_cents"] == 10_000
    assert payload["ledger_charged_off_cents"] == floor
    assert payload["unabsorbed_loss_cents"] == 10_000 - floor
    assert payload["recovered_cents"] + payload["charged_off_cents"] == 10_000
    assert b.funding_snapshot(bank)["capital_cash_cents"] == 0
    assert l.reconcile()[0]


def test_private_underwriting_evidence_stays_in_recorded_artifact(open_world):
    from server.projections.events import build_events
    from server.projections.decisions import observer_event_payload

    w = open_world()
    _operating_sale(w)
    assert _loan(w) is not None
    raw = _receipt(w)
    assert raw["borrower_cash_cents"] > 0 and raw["borrower_account_id"]
    items = build_events(w.store, as_of_tick=2, kinds=("bank_underwriting",))["items"]
    assert len(items) == 1
    assert items[0]["payload"] == {"bank_id":raw["bank_id"], "regime":"capital_supplemented",
                                   "reason":"approved", "visibility":"private_bank_funding"}
    assert _receipt(w) == raw
    assert observer_event_payload("action_rejected", {"action":{"type":"apply_loan", "cash_collateral_cents":1000}}) == {
        "visibility":"private_bank_funding"}
