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
                 as_firm=True, firm_id=1, cash_collateral_cents=5000, purpose="working capital")
    assert app["ok"], app
    app_id = app["application_id"]
    assert not action(3, 2, "deny_loan", application_id=app_id)["ok"]
    assert not action(3, 2, "approve_loan", application_id=app_id, term_ticks=30)["ok"]
    assert w.store.scalar("SELECT status FROM loan_applications WHERE id=?", (app_id,)) == "pending"
    result = action(2, 3, "approve_loan", application_id=app_id, rate_bps=300, term_ticks=30)
    assert result["ok"], result
    assert _receipt(w)["application_id"] == app_id
    assert _receipt(w)["requested_cash_collateral_cents"] == 5000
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
    w.economy.bank.process_due_loans(32)
    payment = json.loads(w.store.scalar("SELECT payload_json FROM events WHERE kind='bank_loan_payment'"))
    assert payment["borrower_account_id"] == raw["borrower_account_id"] and payment["after"]
    items = build_events(w.store, as_of_tick=32, kinds=("bank_loan_payment",))["items"]
    assert items[0]["payload"] == {"bank_id":raw["bank_id"], "visibility":"private_bank_funding"}
    assert observer_event_payload("action_rejected", {"action":{"type":"apply_loan", "cash_collateral_cents":1000}}) == {
        "visibility":"private_bank_funding"}


def test_firm_exit_does_not_remove_credit_officer_bank_affiliation(open_world):
    w = open_world(min_firm_debt_service_coverage_bps=0)
    b = w.economy.bank
    assert w.store.scalar("SELECT employer_id FROM agents WHERE id=2") == 1
    w.economy.firms.bankrupt_firm(1, 1)
    assert w.store.scalar("SELECT employer_id FROM agents WHERE id=2") == 1
    _, bank, founder = _firm(w, 2)
    assert bank == 1
    executor = w.runtime.executor
    app = executor.execute_action(2, founder, {"type":"apply_loan", "bank_id":bank, "amount":10_000,
        "as_firm":True, "firm_id":2, "cash_collateral_cents":1000})
    assert app["ok"], app
    approved = executor.execute_action(3, 2, {"type":"approve_loan", "application_id":app["application_id"],
                                               "rate_bps":300, "term_ticks":30})
    assert approved["ok"], approved
    assert b.outstanding_loans(bank) == 10_000


def test_repayment_releases_capital_and_retires_stale_distress_request(open_world):
    from .test_lolr_decisions import _model_call

    w = open_world()
    _operating_sale(w)
    _, bank, _ = _firm(w)
    b, l = w.economy.bank, w.economy.ledger
    assert _loan(w) is not None
    row = b.get(bank)
    external = l.system_account(SYS_EXTERNAL)
    l.transfer(3, row["equity_account_id"], external, l.balance(row["equity_account_id"]) - 1000)
    l.transfer(3, row["reserve_account_id"], external, 12_000)
    request = b.request_liquidity_support(3, bank, b.funding_shortfall(bank), phase="NIGHT_CLOSE", source="test")
    assert b.capital_liquidity_support(3, bank, b.funding_shortfall(bank)) == 0
    b.process_due_loans(32)
    assert b.funding_shortfall(bank) == 1000
    w._bank_liquidity_sweep(32)
    assert b.funding_shortfall(bank) == 0
    assert b.pending_liquidity_request(request) is None
    assert w.store.scalar("SELECT status FROM liquidity_support_requests WHERE request_event_id=?", (request,)) == "satisfied"
    call = _model_call(w, 33, 1)
    result = b.decide_liquidity_support(33, 1, request, "deny", call,
                                       w.economy.central_bank_reserve_acct("USD"), phase="EXECUTION")
    assert not result["ok"] and b.get(bank)["status"] == "open"
    assert l.reconcile()[0]


def test_stale_partial_distress_approval_is_bounded_by_live_shortfall(open_world):
    from .test_lolr_decisions import _model_call

    w = open_world("reserves_only")
    _, bank, _ = _firm(w)
    b, l = w.economy.bank, w.economy.ledger
    reserve = b.get(bank)["reserve_account_id"]
    external = l.system_account(SYS_EXTERNAL)
    l.transfer(1, reserve, external, 5000)
    shortfall = b.funding_shortfall(bank)
    request = b.request_liquidity_support(1, bank, shortfall, phase="NIGHT_CLOSE", source="test")
    l.transfer(2, external, reserve, shortfall - 100)
    call = _model_call(w, 2, 1)
    result = b.decide_liquidity_support(2, 1, request, "approve", call,
                                       w.economy.central_bank_reserve_acct("USD"), phase="EXECUTION")
    assert result["ok"] and result["amount_cents"] == 100
    assert b.funding_shortfall(bank) == 0
    assert l.reconcile()[0]


def test_estate_accounting_preserves_claim_recovery_contract_and_blocks_deficit_lending(open_world):
    w = open_world()
    b, l, s = w.economy.bank, w.economy.ledger, w.store
    agent = 17
    other = 18
    account = l.agent_checking_id(agent)
    bank = s.scalar("SELECT bank_id FROM accounts WHERE id=?", (account,))
    loan = b.disburse_loan(1, bank, "agent", agent, LoanTerms(10_000, 0, 30), collateral={"cash":1000})
    assert loan is not None
    external = l.system_account(SYS_EXTERNAL)
    equity = b.get(bank)["equity_account_id"]
    l.transfer(2, equity, external, l.balance(equity)-1000)
    for wallet in s.query("SELECT id,balance_cents FROM accounts WHERE owner_type='agent' AND owner_id=? AND kind IN ('checking','savings','fx') AND balance_cents>0", (agent,)):
        l.transfer(2, wallet["id"], external, wallet["balance_cents"])
    w.economy.lifecycle.settle_death(3, agent)
    assert tuple(s.query_one("SELECT status,outstanding_cents FROM loans WHERE id=?", (loan,))) == ("default", 0)
    assert l.balance(equity) == -9000
    assert b.disburse_loan(4, bank, "agent", other, LoanTerms(1000, 0, 30), collateral={"cash":100}) is None
    assert _receipt(w)["reason"] == "insufficient_capital_buffer"
    w.economy.estate_cases.check_invariants()
    assert l.reconcile()[0]


def test_participant_loan_catalog_supports_personal_and_company_pledges(open_world):
    from agents.participant import ParticipantError, ParticipantService

    w = open_world()
    _, bank, founder = _firm(w)
    service = ParticipantService(w.store, w.runtime.ctx, w.config)
    catalog = [item for item in service.action_catalog(founder) if item["type"] == "apply_loan"]
    assert {d["variant"] for d in catalog} == {"default", "firm"}
    for desc in catalog:
        fields = {f["name"]:f for f in desc["fields"]}
        assert [o["value"] for o in fields["bank_id"]["options"]] == [bank]
        pledge = fields["cash_collateral_cents"]
        assert pledge["default"] == fields["amount"]["default"] // 10
        action = {"type":"apply_loan", "variant":desc["variant"], "bank_id":bank,
                  "amount":"10000", "cash_collateral_cents":"1000"}
        normalized = service.normalize_action(founder, action)
        assert normalized["cash_collateral_cents"] == 1000 and normalized["amount"] == 10_000
        assert bool(normalized.get("as_firm")) == (desc["variant"] == "firm")
        for invalid in (True, 1.5, -1, 10001):
            with pytest.raises(ParticipantError):
                service.normalize_action(founder, {**action,"cash_collateral_cents":invalid})
        for invalid in (True, float(bank)):
            with pytest.raises(ParticipantError, match="bank_id must be an integer"):
                service.normalize_action(founder, {**action,"bank_id":invalid})
        assert w.runtime.executor.execute_action(1, founder, normalized)["ok"]


def test_legacy_collateral_default_preserves_exact_transaction_memo(tmp_path):
    cfg = load_config("runs/housing-construction-rehearsal.yaml")
    w = _open(tmp_path / "legacy.db", cfg)
    try:
        account, bank, _ = _firm(w)
        b, l = w.economy.bank, w.economy.ledger
        loan = b.disburse_loan(1, bank, "firm", 1, LoanTerms(10_000, 0, 30), collateral={"cash":1000})
        assert loan is not None
        l.transfer(2, account, l.system_account(SYS_EXTERNAL), l.balance(account)-500)
        for day in (31,61,91):
            b.process_due_loans(day)
        memo = f"seize collateral loan {loan}"
        assert w.store.scalar("SELECT memo FROM transactions WHERE kind='collateral_seizure'") == memo
        assert {r["memo"] for r in w.store.query("SELECT e.memo FROM ledger_entries e JOIN transactions t ON t.id=e.txn_id WHERE t.kind='collateral_seizure'")} == {memo}
        assert l.reconcile()[0]
    finally:
        w.close()


def test_insurance_operating_cash_flow_counts_actual_premiums_and_claims(open_world):
    w = open_world()
    e, s = w.economy, w.store
    insurer_account, bank, _ = _firm(w)
    s.update("firms", 1, sector="insurance")
    s.update("firms", 2, sector="health")
    patient = 17
    result = w.runtime.executor.execute_action(1, patient, {"type":"buy_insurance", "premium":30_000})
    assert result["ok"], result
    e.lifecycle.p["medical_cost_cents"] = 5000
    e.lifecycle._charge_medical(2, patient)
    claim = -s.scalar("SELECT SUM(e.delta_cents) FROM ledger_entries e JOIN transactions t ON t.id=e.txn_id "
                      "WHERE t.kind='insurance_claim' AND e.account_id=?", (insurer_account,))
    assert 0 < claim < 30_000
    assert _loan(w, tick=3) is not None
    assert _receipt(w)["operating_cash_flow_cents"] == 30_000 - claim
    assert e.ledger.reconcile()[0]


def test_bank_snapshots_redacted_from_event_and_causal_routes(open_world):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from types import SimpleNamespace
    from server.v2_api import install_v2_routes
    from server.projections.events import build_events

    w = open_world()
    _operating_sale(w)
    account, bank, _ = _firm(w)
    b, l, s = w.economy.bank, w.economy.ledger, w.store
    assert _loan(w) is not None
    external = l.system_account(SYS_EXTERNAL)
    l.transfer(3, b.get(bank)["reserve_account_id"], external, 1000)
    assert b.capital_liquidity_support(3, bank, 1000) == 1000
    l.transfer(4, account, external, l.balance(account)-500)
    for day in (32,62,92):
        b.process_due_loans(day)
    legacy = {"loan_id":987, "bank_id":bank, "borrower_id":42, "charged_off_cents":25}
    legacy_id = s.log_event(92,"loan_default",legacy,phase="NIGHT_CLOSE")
    s.set_meta(tick=92)
    kinds = ("bank_capital_liquidity_support", "loan_default")
    rows = s.query("SELECT id,kind,payload_json FROM events WHERE kind IN (?,?) AND id<>? ORDER BY id", (*kinds,legacy_id))
    assert len(rows) == 2
    projected = {r["id"]: r for r in build_events(s, as_of_tick=92, kinds=kinds)["items"]}
    app = FastAPI()
    install_v2_routes(app,w,SimpleNamespace(hosted_safe=False))
    with TestClient(app) as client:
        for row in rows:
            raw = json.loads(row["payload_json"])
            assert "after" in raw or "bank_after" in raw
            response = client.get(f"/api/v2/causal/{row['id']}")
            assert response.status_code == 200
            source = response.json()["source_event"]
            assert "payload_json" not in source
            assert source["payload"] == projected[row["id"]]["payload"]
            assert not ({"before", "after", "bank_after", "capital_cash_cents"} & source["payload"].keys())
            if row["kind"] == "bank_capital_liquidity_support":
                assert source["payload"] == {"bank_id":bank, "visibility":"private_bank_funding"}
            assert json.loads(s.scalar("SELECT payload_json FROM events WHERE id=?", (row["id"],))) == raw
        assert client.get(f"/api/v2/causal/{legacy_id}").json()["source_event"]["payload"] == legacy


def test_opt_in_native_options_and_scripted_founder_use_own_bank_and_pledge(open_world):
    from agents.policies import founder_decision
    from tests.test_jev_domains import domain_config

    w = open_world()
    account, bank, founder = _firm(w)
    ledger = w.economy.ledger
    ledger.transfer(1, account, ledger.system_account(SYS_EXTERNAL), ledger.balance(account)-250_000)
    actor = w.store.query_one("SELECT * FROM agents WHERE id=?", (founder,))
    builder = w.runtime.ctx
    # Only context preparation, not a paid provider or a changed run recording.
    builder.config["llm"]["decision_policy"] = domain_config("personal_finance")["llm"]["decision_policy"]
    context = builder.build(actor, 2, read_only=True)
    assert context["bank_funding_policy"]["firm_bank_id"] == bank
    options = [row["action"] for row in context["prepared_decision_options"]
               if row["action"]["type"] == "apply_loan" and row["action"].get("as_firm")]
    assert len(options) == 1 and options[0]["bank_id"] == bank
    assert options[0]["cash_collateral_cents"] == (options[0]["amount"]+9)//10
    scripted = [action for action in founder_decision(context)["actions"] if action["type"] == "apply_loan"]
    assert len(scripted) == 1 and scripted[0]["bank_id"] == bank
    assert scripted[0]["cash_collateral_cents"] == (scripted[0]["amount"]+9)//10
    context["my_firm"].update(cash=1000, payroll=30_000, is_private=True,
                              has_pending_loan=False, has_recent_loan_application=False, has_pending_pitch=False)
    fallback = founder_decision(context)["actions"]
    assert not any(action["type"] == "apply_loan" for action in fallback)
    assert any(action["type"] == "pitch_vc" for action in fallback)


def test_deposit_transfer_support_is_not_mistaken_for_nightly_floor_request(open_world):
    from .conftest import make_agent
    from .test_lolr_decisions import _model_call

    w = open_world()
    b, l, s = w.economy.bank, w.economy.ledger, w.store
    actor, _ = make_agent(w.economy, 2, "Transfer customer", cash=1000)
    reserve = b.get(2)["reserve_account_id"]
    l.transfer(1, l.system_account(SYS_EXTERNAL), reserve, 200)
    assert b.funding_shortfall(2) == -100
    action = {"type":"move_deposits", "to_bank_id":1, "amount":500}
    rejected = w.runtime.executor.execute_action(1, actor, action)
    assert rejected["reason"] == "liquidity_support_pending", rejected
    request = rejected["request_event_id"]
    pending = b.pending_liquidity_request(request)
    assert pending["required_outflow_cents"] == 500
    assert pending["shortfall_cents"] == 300
    w._bank_liquidity_sweep(1)
    assert b.pending_liquidity_request(request) is not None
    call = _model_call(w, 2, 1)
    approved = b.decide_liquidity_support(2, 1, request, "approve", call,
                                         w.economy.central_bank_reserve_acct("USD"), phase="EXECUTION")
    assert approved["ok"] and approved["amount_cents"] == 300
    assert b.can_settle_outflow(2, 500)
    assert w.runtime.executor.execute_action(2, actor, action)["ok"]
    assert s.scalar("SELECT COUNT(*) FROM transactions WHERE kind='deposit_move'") == 1
    assert l.reconcile()[0]


def test_opt_in_interbank_donor_retains_its_actual_configured_floor(open_world):
    from .conftest import make_agent

    w = open_world("reserves_only")
    b, l, s = w.economy.bank, w.economy.ledger, w.store
    make_agent(w.economy, 2, "Bank 2 customer", cash=1000)
    s.update("banks", 2, reserve_requirement_bps=2000)
    reserve = b.get(2)["reserve_account_id"]
    l.transfer(1, l.system_account(SYS_EXTERNAL), reserve, 200)
    assert b.funding_shortfall(2) == 0
    assert b.attempt_liquidity_support(1, 1, 500, w.economy.central_bank_reserve_acct("USD"),
                                       require_authorized_decision=True) is None
    assert l.balance(reserve) == 200
    assert s.scalar("SELECT COUNT(*) FROM transactions WHERE kind='interbank_loan'") == 0
    assert l.reconcile()[0]


@pytest.mark.parametrize("retry_amount", [500, 300])
def test_settled_transfer_retry_retires_only_its_own_pending_request(open_world, retry_amount):
    from .conftest import make_agent
    from .test_lolr_decisions import _model_call

    w = open_world()
    b, l, s = w.economy.bank, w.economy.ledger, w.store
    actor, account = make_agent(w.economy, 2, "Original customer", cash=1000)
    other, _ = make_agent(w.economy, 2, "Other customer", cash=1000)
    reserve = b.get(2)["reserve_account_id"]
    external = l.system_account(SYS_EXTERNAL)
    l.transfer(1, external, reserve, 200)
    action = {"type":"move_deposits", "to_bank_id":1, "amount":500}
    queued = w.runtime.executor.execute_action(1, actor, action)
    assert queued["reason"] == "liquidity_support_pending"
    request = queued["request_event_id"]
    from server.projections.decisions import observer_event_payload
    raw = json.loads(s.scalar("SELECT payload_json FROM events WHERE id=?", (request,)))
    assert raw["deposit_transfer_identity"][0] == actor
    assert observer_event_payload("liquidity_support_requested", raw) == {
        "bank_id":2, "source":"deposit_transfer", "visibility":"private_bank_funding"}
    l.transfer(2, external, reserve, 300)
    # The same-sized transfer of a different customer must not cancel the
    # original customer's specific support request.
    assert w.runtime.executor.execute_action(2, other, action)["ok"]
    assert b.pending_liquidity_request(request) is not None
    if retry_amount < 500:
        l.transfer(3, account, external, 1000 - retry_amount)
        assert b.live_liquidity_shortfall(b.pending_liquidity_request(request)) == retry_amount
    l.transfer(3, external, reserve, retry_amount)
    completed = w.runtime.executor.execute_action(3, actor, action)
    assert completed["ok"] and completed["amount_cents"] == retry_amount
    assert b.reserves(2) == 0
    assert b.pending_liquidity_request(request) is None
    assert s.scalar("SELECT status FROM liquidity_support_requests WHERE request_event_id=?", (request,)) == "satisfied"
    call = _model_call(w, 4, 1)
    decision = b.decide_liquidity_support(4, 1, request, "approve", call,
                                          w.economy.central_bank_reserve_acct("USD"), phase="EXECUTION")
    assert not decision["ok"]
    assert s.scalar("SELECT COUNT(*) FROM transactions WHERE kind='lolr'") == 0
    assert l.reconcile()[0]


def test_native_and_participant_personal_loan_use_primary_account_bank(open_world):
    from agents.participant import ParticipantService
    from tests.test_jev_domains import domain_config

    w = open_world()
    actor_id = 17
    ledger, store = w.economy.ledger, w.store
    primary = ledger.agent_checking_id(actor_id)
    bank = store.scalar("SELECT bank_id FROM accounts WHERE id=?", (primary,))
    assert bank == 1
    external = ledger.system_account(SYS_EXTERNAL)
    builder = w.runtime.ctx
    actor = store.query_one("SELECT * FROM agents WHERE id=?", (actor_id,))
    initial = builder.build(actor, 1, read_only=True)
    amount = max(30_000, int(initial["state"].get("wage", 0)))
    balance = (amount + 9)//10 + 100
    assert ledger.balance(primary) > balance
    ledger.transfer(1, primary, external, ledger.balance(primary)-balance)
    other = ledger.create_account("agent", actor_id, "checking", bank_id=2, opening_cents=balance+100)
    assert ledger.balance(other) > ledger.balance(primary)
    builder.config["llm"]["decision_policy"] = domain_config("personal_finance")["llm"]["decision_policy"]
    context = builder.build(actor, 2, read_only=True)
    assert context["state"]["bank_id"] == 2
    options = [row["action"] for row in context["prepared_decision_options"]
               if row["action"]["type"] == "apply_loan" and not row["action"].get("as_firm")]
    assert len(options) == 1 and options[0]["bank_id"] == bank
    service = ParticipantService(store, builder, w.config)
    descriptor = next(item for item in service.action_catalog(actor_id)
                      if item["type"] == "apply_loan" and item["variant"] == "default")
    field = next(f for f in descriptor["fields"] if f["name"] == "bank_id")
    assert [o["value"] for o in field["options"]] == [bank]


def test_native_loan_choices_respect_existing_pledged_cash(open_world):
    from agents.policies import founder_decision
    from tests.test_jev_domains import domain_config

    w = open_world()
    _operating_sale(w)
    account, bank, founder = _firm(w)
    assert _loan(w) is not None
    assert w.economy.bank.prior_pledged_cents("firm", 1) == 1000
    actor = w.store.query_one("SELECT * FROM agents WHERE id=?", (founder,))
    builder = w.runtime.ctx
    initial = builder.build(actor, 2, read_only=True)
    amount = max(30_000, initial["my_firm"]["payroll"] * 2)
    new_pledge = (amount + 9)//10
    ledger = w.economy.ledger
    cash = new_pledge + 500
    ledger.transfer(3, account, ledger.system_account(SYS_EXTERNAL), ledger.balance(account)-cash)
    builder.config["llm"]["decision_policy"] = domain_config("personal_finance")["llm"]["decision_policy"]
    context = builder.build(actor, 4, read_only=True)
    assert context["bank_funding_policy"]["firm_prior_pledged_cents"] == 1000
    assert not any(row["action"]["type"] == "apply_loan" and row["action"].get("as_firm")
                   for row in context["prepared_decision_options"])
    # The rehearsal's listed firm has no VC lane; exercise the same cash
    # evidence in the policy's private-firm fallback branch.
    context["my_firm"].update(is_private=True, has_pending_pitch=False)
    actions = founder_decision(context)["actions"]
    assert not any(a["type"] == "apply_loan" for a in actions)
    assert any(a["type"] == "pitch_vc" for a in actions)


def test_opt_in_nightly_liquidity_snapshot_is_private_but_legacy_is_unchanged(open_world):
    from server.projections.decisions import observer_event_payload
    from server.projections.events import build_events

    w = open_world("reserves_only")
    b, l, s = w.economy.bank, w.economy.ledger, w.store
    reserve = b.get(1)["reserve_account_id"]
    l.transfer(1, reserve, l.system_account(SYS_EXTERNAL), 500)
    w._bank_liquidity_sweep(1)
    row = s.query_one("SELECT id,payload_json FROM events WHERE kind='liquidity_support_requested'")
    raw = json.loads(row["payload_json"])
    assert raw["source"] == "night_close" and raw["bank_funding_regime"] == "reserves_only"
    assert "reserves_cents" in raw and "deposits_cents" in raw and "loan_assets_cents" in raw
    output = build_events(s, as_of_tick=1, kinds=("liquidity_support_requested",))["items"]
    assert output[0]["payload"] == {"bank_id":1,"source":"night_close","visibility":"private_bank_funding"}
    legacy = {k:v for k,v in raw.items() if k != "bank_funding_regime"}
    assert observer_event_payload("liquidity_support_requested", legacy) == legacy


def test_prepared_credit_approval_capacity_preserves_both_projected_floors(open_world):
    from .conftest import make_agent
    from engine.bank_funding import funding_requirements
    from tests.test_jev_domains import domain_config

    w = open_world()
    b, l, s = w.economy.bank, w.economy.ledger, w.store
    borrower, _ = make_agent(w.economy, 2, "Borrower", cash=10_000)
    equity = b.get(2)["equity_account_id"]
    l.transfer(1, equity, l.system_account(SYS_EXTERNAL), l.balance(equity)-100_000)
    state = b.funding_snapshot(2)
    capacity = b.lendable_capacity_cents(2)
    assert 0 < capacity < 90_000
    _, funding, capital_floor = funding_requirements(state, 1000, 1000, capacity)
    assert state["capital_cash_cents"]-funding >= capital_floor
    _, next_funding, next_floor = funding_requirements(state, 1000, 1000, capacity+1)
    assert state["capital_cash_cents"]-next_funding < next_floor
    application = w.runtime.executor.execute_action(1, borrower, {"type":"apply_loan", "bank_id":2,
        "amount":90_000, "cash_collateral_cents":9000})
    assert application["ok"], application
    builder = w.runtime.ctx
    builder.config["llm"]["decision_policy"] = domain_config("personal_finance")["llm"]["decision_policy"]
    officer = s.query_one("SELECT * FROM agents WHERE id=3")
    context = builder.build(officer, 2, read_only=True)
    options = [row["action"] for row in context["prepared_decision_options"]
               if row["action"].get("application_id") == application["application_id"]]
    assert [option["type"] for option in options] == ["deny_loan"]
    assert b.disburse_loan(2, 2, "agent", borrower, LoanTerms(capacity, 0, 30),
                          collateral={"cash":(capacity+9)//10}) is not None
    assert l.reconcile()[0]


def test_unavailable_credit_does_not_invent_unauthorized_startup_pitch(open_world):
    from agents.policies import founder_decision

    w = open_world()
    _, _, founder = _firm(w)
    w.config["entrepreneurship"] = {"enabled":True, "activation_tick":0}
    actor = w.store.query_one("SELECT * FROM agents WHERE id=?", (founder,))
    context = w.runtime.ctx.build(actor, 2, read_only=True)
    assert context["bank_funding_policy"]["startup_authorization_required"] is True
    context["startup_work"] = {"eligible_actions":[]}
    context["my_firm"].update(cash=1000, payroll=30_000, is_private=True,
                              has_pending_loan=False, has_recent_loan_application=False, has_pending_pitch=False)
    generic = {"type":"pitch_vc", "firm_id":1, "ask":90_000,
               "summary":"growth capital for the firm"}
    assert w.runtime.executor.pitch_prerequisite_error(2, founder, generic) is not None
    choices = founder_decision(context)["actions"]
    assert not any(a["type"] in {"apply_loan", "pitch_vc"} for a in choices)
