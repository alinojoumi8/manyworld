"""Hypothesis property tests for credit amortization, interest, repayment, and default."""
from __future__ import annotations

import math

from hypothesis import given, settings, strategies as st

from engine.credit import Bank, LoanTerms
from engine.ledger import Ledger, SYS_EXTERNAL, SYS_LOSS
from engine.store import Store


def _setup_bank_and_borrower(
    *,
    bank_reserves: int,
    bank_equity: int,
    borrower_cash: int,
    semantics_version: int = 20,
    enforce_non_negative: bool = True,
):
    store = Store(":memory:")
    ledger = Ledger(
        store,
        enforce_non_negative_balances=enforce_non_negative,
        allow_negative_equity=True,
    )
    ledger.ensure_system_account(SYS_EXTERNAL)
    ledger.ensure_system_account(SYS_LOSS)
    reserve_acct = ledger.create_account(
        "bank", 1, "reserve", opening_cents=bank_reserves, tick=0
    )
    equity_acct = ledger.create_account(
        "bank", 1, "equity", opening_cents=bank_equity, tick=0
    )
    bank_id = store.insert(
        "banks",
        name="Test Bank",
        reserve_account_id=reserve_acct,
        equity_account_id=equity_acct,
        reserve_requirement_bps=1000,
        status="open",
        currency_code="USD",
    )
    checking_acct = ledger.create_account(
        "agent", 1, "checking", bank_id=bank_id, opening_cents=borrower_cash, tick=0
    )
    agent_id = store.insert(
        "agents",
        name="Borrower",
        kind="citizen",
        role="",
        occupation="worker",
        age=35,
        alive=1,
        retired=0,
        health="healthy",
        checking_account_id=checking_acct,
    )
    bank = Bank(store, ledger, engine_semantics_version=semantics_version)
    return store, ledger, bank, bank_id, agent_id, reserve_acct, equity_acct, checking_acct


@settings(max_examples=80, deadline=None)
@given(
    principal=st.integers(min_value=100, max_value=10_000_000),
    rate_bps=st.integers(min_value=0, max_value=3000),
    n_payments=st.integers(min_value=1, max_value=120),
)
def test_amortized_payment_math_properties(principal, rate_bps, n_payments):
    pmt = Bank.amortized_payment(principal, rate_bps, n_payments)
    assert pmt >= 1
    assert pmt >= math.ceil(principal / n_payments)
    assert pmt * n_payments >= principal

    # Monotonic non-decreasing in principal and interest rate.
    higher_principal = Bank.amortized_payment(principal + 10_000, rate_bps, n_payments)
    assert higher_principal >= pmt
    higher_rate = Bank.amortized_payment(principal, rate_bps + 250, n_payments)
    assert higher_rate >= pmt


@settings(max_examples=30, deadline=None)
@given(
    principal=st.integers(min_value=1_000, max_value=500_000),
    rate_bps=st.integers(min_value=0, max_value=1800),
    n_intervals=st.integers(min_value=1, max_value=12),
)
def test_loan_disbursement_and_repayment_conserve_ledger_and_amortize(
    principal, rate_bps, n_intervals
):
    interval = 30
    term_ticks = n_intervals * interval
    # Fund borrower generously so every scheduled payment succeeds.
    store, ledger, bank, bank_id, agent_id, reserve_acct, _eq, checking_acct = (
        _setup_bank_and_borrower(
            bank_reserves=principal + 50_000,
            bank_equity=500_000,
            borrower_cash=principal * 3,
        )
    )
    try:
        reserves_before = ledger.balance(reserve_acct)
        borrower_before = ledger.balance(checking_acct)
        loan_id = bank.disburse_loan(
            1,
            bank_id,
            "agent",
            agent_id,
            LoanTerms(
                amount_cents=principal,
                rate_bps=rate_bps,
                term_ticks=term_ticks,
                payment_interval_ticks=interval,
            ),
            purpose="property_test",
        )
        assert loan_id is not None
        assert ledger.balance(reserve_acct) == reserves_before - principal
        assert ledger.balance(checking_acct) == borrower_before + principal
        ok, diag = ledger.reconcile()
        assert ok, diag

        prev_outstanding = principal
        tick = 1
        # A fully amortizing loan must pay down strictly to 0 within n_intervals + 2 cycles.
        for _ in range(n_intervals + 2):
            tick += interval
            bank.process_due_loans(tick)
            ok, diag = ledger.reconcile()
            assert ok, diag
            row = store.query_one("SELECT outstanding_cents, status FROM loans WHERE id=?", (loan_id,))
            cur_outstanding = int(row["outstanding_cents"])
            assert 0 <= cur_outstanding <= prev_outstanding
            if row["status"] == "paid":
                assert cur_outstanding == 0
                break
            assert cur_outstanding < prev_outstanding
            prev_outstanding = cur_outstanding

        final = store.query_one("SELECT outstanding_cents, status FROM loans WHERE id=?", (loan_id,))
        assert final["status"] == "paid"
        assert int(final["outstanding_cents"]) == 0
        # Bank recovered 100% of principal back into reserves.
        assert ledger.balance(reserve_acct) == reserves_before
    finally:
        store.close()


@settings(max_examples=25, deadline=None)
@given(
    principal=st.integers(min_value=10_000, max_value=200_000),
    collateral_cash=st.integers(min_value=0, max_value=50_000),
    residual_cash=st.integers(min_value=0, max_value=2_000),
)
def test_insufficient_funds_triggers_three_strike_default_and_collateral_seizure(
    principal, collateral_cash, residual_cash
):
    store, ledger, bank, bank_id, agent_id, reserve_acct, _eq, checking_acct = (
        _setup_bank_and_borrower(
            bank_reserves=principal + 100_000,
            bank_equity=principal + 100_000,
            borrower_cash=0,
        )
    )
    try:
        loan_id = bank.disburse_loan(
            1,
            bank_id,
            "agent",
            agent_id,
            LoanTerms(amount_cents=principal, rate_bps=800, term_ticks=120, payment_interval_ticks=30),
            purpose="default_test",
            collateral={"cash": collateral_cash} if collateral_cash > 0 else None,
        )
        assert loan_id is not None
        # Drain borrower checking down to residual_cash (strictly below payment).
        drain = ledger.balance(checking_acct) - residual_cash
        if drain > 0:
            ledger.transfer(2, checking_acct, ledger.system_account(SYS_EXTERNAL), drain, kind="spend")
        reserves_before_default = ledger.balance(reserve_acct)

        # Strikes 1 and 2 leave loan active in arrears.
        for strike, due_tick in enumerate((31, 61), start=1):
            bank.process_due_loans(due_tick)
            row = store.query_one("SELECT status, missed_payments, outstanding_cents FROM loans WHERE id=?", (loan_id,))
            assert row["status"] == "active"
            assert int(row["missed_payments"]) == strike
            assert int(row["outstanding_cents"]) == principal
            ok, diag = ledger.reconcile()
            assert ok, diag

        # Strike 3 triggers default, bounded collateral seizure, and exact charge-off.
        bank.process_due_loans(91)
        row = store.query_one("SELECT status, outstanding_cents FROM loans WHERE id=?", (loan_id,))
        assert row["status"] == "default"
        assert int(row["outstanding_cents"]) == 0
        expected_seized = min(collateral_cash, principal, residual_cash)
        assert ledger.balance(reserve_acct) == reserves_before_default + expected_seized
        assert ledger.balance(checking_acct) == residual_cash - expected_seized
        assert ledger.balance(checking_acct) >= 0

        ok, diag = ledger.reconcile()
        assert ok, diag
    finally:
        store.close()


def test_disburse_loan_rejects_when_bank_reserves_insufficient():
    store, ledger, bank, bank_id, agent_id, reserve_acct, _eq, _chk = (
        _setup_bank_and_borrower(
            bank_reserves=5_000,
            bank_equity=50_000,
            borrower_cash=1_000,
        )
    )
    try:
        loan_id = bank.disburse_loan(
            1,
            bank_id,
            "agent",
            agent_id,
            LoanTerms(amount_cents=10_000, rate_bps=500, term_ticks=60),
        )
        assert loan_id is None
        assert ledger.balance(reserve_acct) == 5_000
        ok, diag = ledger.reconcile()
        assert ok, diag
    finally:
        store.close()
