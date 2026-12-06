"""Banks and credit: deposits, loan schedules, default, and bank failure.

Lending is reserves-funded (a bank lends from its reserve account; the loan asset
is tracked in the `loans` table, off the cash ledger). Every cash movement still
balances, so money is conserved. Bank runs bite because a cross-bank withdrawal
settles reserves (see Ledger.transfer): once a fractional-reserve bank's reserves
run dry it becomes illiquid, triggers interbank borrowing → central-bank LOLR →
and, failing that, a depositor haircut (TECH-SPEC §9).
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass
from typing import Optional

from .bank_funding import FIRM_OPERATING_KINDS, FundingPolicy, ceiling_ratio, funding_requirements, lendable_capacity_cents
from .ledger import Ledger, Leg, SYS_LOSS
from .local_participation import is_local
from .semantics import BANK_FUNDING_SEMANTICS_VERSION
from .store import Store, load_json


@dataclass
class LoanTerms:
    amount_cents: int
    rate_bps: int
    term_ticks: int
    payment_interval_ticks: int = 30


class Bank:
    def __init__(self, store: Store, ledger: Ledger, *,
                 local_currency_action_surfaces: bool = False,
                 engine_semantics_version: int = 2, funding_policy: FundingPolicy | None = None):
        self.store = store
        self.ledger = ledger
        self.local_currency_action_surfaces = bool(local_currency_action_surfaces)
        self.engine_semantics_version = int(engine_semantics_version)
        if funding_policy is not None and self.engine_semantics_version < BANK_FUNDING_SEMANTICS_VERSION:
            raise ValueError("bank_funding requires Semantics 25")
        self.funding_policy = funding_policy

    # ── queries ──────────────────────────────────────────────────────────────
    def get(self, bank_id: int):
        return self.store.query_one("SELECT * FROM banks WHERE id=?", (bank_id,))

    def reserves(self, bank_id: int) -> int:
        b = self.get(bank_id)
        return self.ledger.balance(int(b["reserve_account_id"]))

    def deposits(self, bank_id: int) -> int:
        return int(self.store.scalar(
            "SELECT COALESCE(SUM(balance_cents),0) FROM accounts "
            "WHERE bank_id=? AND kind IN ('checking','savings')", (bank_id,), default=0))

    def outstanding_loans(self, bank_id: int) -> int:
        return int(self.store.scalar(
            "SELECT COALESCE(SUM(outstanding_cents),0) FROM loans "
            "WHERE bank_id=? AND status='active'", (bank_id,), default=0))

    def reserve_ratio(self, bank_id: int) -> float:
        dep = self.deposits(bank_id)
        return (self.reserves(bank_id) / dep) if dep else 1.0

    # ── loan origination ─────────────────────────────────────────────────────
    def expire_personal_applications(self, tick: int, agent_id: int) -> None:
        """End an unfilled personal request without changing any existing loan."""
        self.store.execute("UPDATE loan_applications SET status='expired',decided_tick=? "
            "WHERE borrower_type='agent' AND borrower_id=? AND status='pending'", (tick, agent_id))

    @staticmethod
    def amortized_payment(principal: int, rate_bps: int, n_payments: int) -> int:
        """Level payment for a fully-amortising loan, integer cents (ceil)."""
        if n_payments <= 0:
            return principal
        r = (rate_bps / 10000.0) * (30 / 365.0)  # per-interval rate (interval≈30 ticks)
        if r <= 0:
            return math.ceil(principal / n_payments)
        factor = (r * (1 + r) ** n_payments) / ((1 + r) ** n_payments - 1)
        return max(1, math.ceil(principal * factor))

    def disburse_loan(self, tick: int, bank_id: int, borrower_type: str, borrower_id: int,
                      terms: LoanTerms, purpose: str = "", collateral: Optional[dict] = None,
                      *, application_id: int | None = None) -> Optional[int]:
        if self.funding_policy is not None:
            with self.store.savepoint("underwritten_loan"):
                return self._underwritten_loan(tick, bank_id, borrower_type, borrower_id,
                                                terms, purpose, collateral or {}, application_id)
        b = self.get(bank_id)
        if not b or b["status"] != "open":
            return None
        reserve_acct = int(b["reserve_account_id"])
        if self.ledger.balance(reserve_acct) < terms.amount_cents:
            self.store.log_event(tick, "loan_denied_liquidity", {
                "bank_id": bank_id, "borrower_id": borrower_id, "amount": terms.amount_cents},
                phase="EXECUTION")
            return None
        borrower_acct = self._borrower_account(borrower_type, borrower_id)
        if borrower_acct is None:
            return None
        if (self.local_currency_action_surfaces
                and not self._account_uses_bank_currency(b, borrower_acct)):
            self.store.log_event(tick, "loan_denied_currency", {
                "bank_id": bank_id, "borrower_type": borrower_type,
                "borrower_id": borrower_id,
            }, phase="EXECUTION", subject_type=borrower_type, subject_id=borrower_id,
                importance=1.5)
            return None

        return self._originate(tick, bank_id, borrower_type, borrower_id, terms,
                               purpose, collateral, borrower_acct, reserve_acct)[0]

    def _originate(self, tick, bank_id, borrower_type, borrower_id, terms,
                   purpose, collateral, borrower_acct, reserve_acct):
        transaction = self.ledger.post(tick, "loan_disburse", [
            Leg(borrower_acct, terms.amount_cents, "loan proceeds"),
            Leg(reserve_acct, -terms.amount_cents, "loan funded from reserves"),
        ], memo=f"loan to {borrower_type}:{borrower_id}")

        n_payments = max(1, terms.term_ticks // terms.payment_interval_ticks)
        pmt = self.amortized_payment(terms.amount_cents, terms.rate_bps, n_payments)
        loan_id = self.store.insert(
            "loans", bank_id=bank_id, borrower_type=borrower_type, borrower_id=borrower_id,
            principal_cents=terms.amount_cents, outstanding_cents=terms.amount_cents,
            rate_bps=terms.rate_bps, term_ticks=terms.term_ticks, origin_tick=tick,
            payment_cents=pmt, payment_interval_ticks=terms.payment_interval_ticks,
            next_due_tick=tick + terms.payment_interval_ticks, missed_payments=0,
            collateral_json=json.dumps(collateral or {}), purpose=purpose, status="active")
        self.store.log_event(tick, "loan_originated", {
            "loan_id": loan_id, "bank_id": bank_id, "borrower_type": borrower_type,
            "borrower_id": borrower_id, "amount_cents": terms.amount_cents,
            "rate_bps": terms.rate_bps, "term_ticks": terms.term_ticks, "purpose": purpose},
            phase="EXECUTION", subject_type=borrower_type, subject_id=borrower_id, importance=2.0)
        return loan_id, transaction

    def funding_snapshot(self, bank_id: int) -> dict:
        """Cash stocks, deposit claims and active principal (not GAAP equity)."""
        bank = self.get(bank_id)
        return {"reserves_cents": self.reserves(bank_id),
                "deposit_cents": self.deposits(bank_id),
                "active_principal_cents": self.outstanding_loans(bank_id),
                "capital_cash_cents": self.ledger.balance(bank["equity_account_id"]),
                "clearing_payable_cents": self.clearing_overdraft_cents(bank_id)}

    def lendable_capacity_cents(self, bank_id: int) -> int:
        """Read-only stock capacity for prepared credit approval choices."""
        bank = self.get(bank_id)
        policy = self.funding_policy
        if policy is None or not bank or bank["status"] != "open":
            return 0
        return lendable_capacity_cents(self.funding_snapshot(bank_id), bank["reserve_requirement_bps"], policy)

    def funding_shortfall(self, bank_id: int) -> int:
        """Current signed reserve-floor shortfall for opt-in funding rules."""
        bank = self.get(bank_id)
        return (ceiling_ratio(self.deposits(bank_id), bank["reserve_requirement_bps"])
                + self.clearing_overdraft_cents(bank_id) - self.reserves(bank_id))

    def live_liquidity_shortfall(self, request: dict) -> int:
        bank_id = request["bank_id"]
        if request["source"] == "deposit_transfer":
            # The outflow, not the overnight reserve floor, is the obligation.
            required = request.get("required_outflow_cents", request["reserves_cents"] + request["shortfall_cents"])
            identity = self._deposit_transfer_identity(request["request_event_id"])
            if identity is not None:
                actor, account, destination = identity
                balance = self.store.scalar(
                    "SELECT a.balance_cents FROM accounts a JOIN agents g ON g.id=a.owner_id "
                    "JOIN banks d ON d.id=? AND d.status='open' AND d.currency_code=a.currency_code "
                    "WHERE a.id=? AND a.owner_type='agent' AND g.id=? AND g.alive=1 "
                    "AND a.kind='checking' AND a.bank_id=?", (destination, account, actor, bank_id))
                # The requested transfer is no longer valid if its source or
                # destination disappeared; cash spent meanwhile limits its need.
                required = min(required, max(0, int(balance or 0)))
            if required <= 0:
                return 0
            return required - (self.reserves(bank_id) - self.clearing_overdraft_cents(bank_id))
        return self.funding_shortfall(bank_id)

    def resolve_satisfied_liquidity_request(self, tick: int, bank_id: int, *, phase: str) -> bool:
        """Retire a distress request only when its specific live need is met."""
        if self.funding_policy is None:
            return False
        with self.store.savepoint("satisfied_liquidity_request"):
            requests = self.pending_liquidity_requests(bank_id=bank_id, limit=1)
            if not requests or self.live_liquidity_shortfall(requests[0]) > 0:
                return False
            self._retire_liquidity_request(tick, bank_id, requests[0]["request_event_id"], phase=phase)
            return True

    def _retire_liquidity_request(self, tick: int, bank_id: int, event_id: int, *, phase: str) -> None:
        self.store.execute("UPDATE liquidity_support_requests SET status='satisfied',decided_tick=? "
                           "WHERE request_event_id=? AND status='pending'", (tick, event_id))
        self.store.log_event(tick, "liquidity_support_satisfied", {"bank_id":bank_id,
            "request_event_id":event_id, "current_shortfall_cents":0}, phase=phase,
            subject_type="bank", subject_id=bank_id)

    def _deposit_transfer_identity(self, event_id: int) -> list[int] | None:
        payload = load_json(self.store.scalar("SELECT payload_json FROM events WHERE id=?", (event_id,)), {})
        return payload.get("deposit_transfer_identity")

    def complete_deposit_transfer_request(self, tick: int, bank_id: int,
                                          transfer_identity: tuple[int, int, int], *, phase: str) -> None:
        """A successful settlement discharges its specific outflow request.

        A successful same-customer/source/destination retry supersedes the old
        amount; another customer's transfer cannot discharge it.
        Called within the same savepoint as the actual ledger transfer.
        """
        if self.funding_policy is None:
            return
        requests = self.pending_liquidity_requests(bank_id=bank_id, limit=1)
        if not requests or requests[0]["source"] != "deposit_transfer":
            return
        request = requests[0]
        event_id = request["request_event_id"]
        if self._deposit_transfer_identity(event_id) == list(transfer_identity):
            self._retire_liquidity_request(tick, bank_id, event_id, phase=phase)

    def capital_liquidity_support(self, tick: int, bank_id: int, shortfall: int) -> int:
        """Use only spare capital cash for the nightly reserve-floor shortfall."""
        policy = self.funding_policy
        bank = self.get(bank_id)
        if (policy is None or policy.regime != "capital_supplemented"
                or shortfall <= 0 or not bank or bank["status"] != "open"):
            return 0
        with self.store.savepoint("capital_liquidity_support"):
            before = self.funding_snapshot(bank_id)
            floor = ceiling_ratio(before["active_principal_cents"], policy.min_capital_buffer_bps)
            actual_shortfall = (ceiling_ratio(before["deposit_cents"], bank["reserve_requirement_bps"])
                                + before["clearing_payable_cents"] - before["reserves_cents"])
            amount = min(shortfall, max(0, actual_shortfall), max(0, before["capital_cash_cents"]-floor))
            if amount:
                transaction = self.ledger.transfer(tick, bank["equity_account_id"], bank["reserve_account_id"],
                                                   amount, kind="bank_capital_liquidity_support")
                settled = self.settle_clearing_overdraft(tick, bank_id)
                self.store.log_event(tick, "bank_capital_liquidity_support", {
                    "bank_id":bank_id, "requested_shortfall_cents":shortfall, "amount_cents":amount,
                    "capital_floor_cents":floor, "transaction_id":transaction,
                    "settled_clearing_cents":settled, "before":before, "after":self.funding_snapshot(bank_id)}, phase="NIGHT_CLOSE",
                    subject_type="bank", subject_id=bank_id)
            return amount

    def _underwritten_loan(self, tick, bank_id, borrower_type, borrower_id, terms, purpose, collateral, application_id):
        policy = self.funding_policy
        assert policy is not None
        bank = self.get(bank_id)
        evidence = {"regime": policy.regime, "bank_id": bank_id,
                    "borrower_type": borrower_type, "borrower_id": borrower_id,
                    "application_id": application_id, "amount_cents": terms.amount_cents, "rate_bps": terms.rate_bps,
                    "term_ticks": terms.term_ticks, "payment_interval_ticks": terms.payment_interval_ticks}

        def record(reason, **extra):
            self.store.log_event(tick, "bank_underwriting", {**evidence, "reason": reason, **extra},
                                 phase="EXECUTION", subject_type="bank", subject_id=bank_id)

        if not bank or bank["status"] != "open":
            record("bank_unavailable")
            return None
        if (any(type(value) is not int for value in (terms.amount_cents, terms.rate_bps,
                                                     terms.term_ticks, terms.payment_interval_ticks))
                or not 0 < terms.amount_cents <= 1_000_000_000_000
                or not 0 <= terms.rate_bps <= 30_000
                or terms.payment_interval_ticks != 30
                or not 30 <= terms.term_ticks <= 3600
                or terms.term_ticks % 30):
            record("invalid_terms")
            return None
        borrower_acct = self._borrower_account(borrower_type, borrower_id)
        account = self.store.query_one("SELECT * FROM accounts WHERE id=?", (borrower_acct,))
        active = (self.store.scalar("SELECT alive FROM agents WHERE id=?", (borrower_id,))
                  if borrower_type == "agent" else self.store.scalar(
                      "SELECT status IN ('private','listed') FROM firms WHERE id=?", (borrower_id,)))
        if (not active or not account or account["bank_id"] != bank_id
                or account["kind"] not in ("checking", "savings")
                or not self._account_uses_bank_currency(bank, borrower_acct)):
            record("borrower_must_have_active_same_bank_deposit")
            return None
        state = self.funding_snapshot(bank_id)
        evidence.update(state, borrower_account_id=borrower_acct,
                        borrower_cash_cents=account["balance_cents"])
        existing = self.store.query("SELECT * FROM loans WHERE borrower_type=? AND borrower_id=? AND status='active' ORDER BY id",
                                    (borrower_type, borrower_id))
        pledged = self._pledged_cash_cents(existing)
        pledge = collateral.get("cash", 0)
        required_pledge = ceiling_ratio(terms.amount_cents, policy.min_cash_collateral_bps)
        evidence.update(prior_pledged_cents=pledged, requested_cash_collateral_cents=pledge,
                        required_cash_collateral_cents=required_pledge)
        if (type(pledge) is not int or pledge < required_pledge or pledge > terms.amount_cents
                or pledge > max(0, account["balance_cents"] - pledged)):
            record("insufficient_cash_collateral")
            return None
        if any(row["missed_payments"] for row in existing):
            record("existing_arrears")
            return None
        payment = self.amortized_payment(terms.amount_cents, terms.rate_bps, terms.term_ticks // 30)
        service = payment + sum(row["payment_cents"] for row in existing)
        if borrower_type == "firm":
            marks = ",".join("?" for _ in FIRM_OPERATING_KINDS)
            net = int(self.store.scalar(
                "SELECT COALESCE(SUM(e.delta_cents),0) FROM ledger_entries e JOIN transactions t ON t.id=e.txn_id "
                f"WHERE e.account_id=? AND e.tick>=? AND e.tick<? AND t.kind IN ({marks})",
                (borrower_acct, max(1, tick-policy.firm_cash_flow_window_ticks), tick, *FIRM_OPERATING_KINDS)))
            evidence.update(operating_cash_flow_cents=net, operating_window_ticks=policy.firm_cash_flow_window_ticks,
                            scheduled_debt_service_cents=service,
                            min_coverage_bps=policy.min_firm_debt_service_coverage_bps)
            if (policy.min_firm_debt_service_coverage_bps and net * 30 * 10_000 <
                    service * policy.firm_cash_flow_window_ticks * policy.min_firm_debt_service_coverage_bps):
                record("insufficient_operating_cash_flow")
                return None
        floor, funding, capital_floor = funding_requirements(
            state, bank["reserve_requirement_bps"], policy.min_capital_buffer_bps, terms.amount_cents)
        evidence.update(projected_reserve_floor_cents=floor, required_capital_funding_cents=funding,
                        projected_capital_floor_cents=capital_floor)
        if funding > 0 and policy.regime == "reserves_only":
            record("insufficient_reserves")
            return None
        if state["capital_cash_cents"] - funding < capital_floor:
            record("insufficient_capital_buffer")
            return None
        funding_txn = None
        if funding:
            funding_txn = self.ledger.transfer(tick, bank["equity_account_id"], bank["reserve_account_id"],
                                               funding, kind="bank_capital_funding")
        loan_id, transaction = self._originate(tick, bank_id, borrower_type, borrower_id, terms,
                                                purpose, {"cash": pledge}, borrower_acct, bank["reserve_account_id"])
        after = self.funding_snapshot(bank_id)
        expected = {**state, "reserves_cents":state["reserves_cents"] + funding - terms.amount_cents,
                    "deposit_cents":state["deposit_cents"] + terms.amount_cents,
                    "active_principal_cents":state["active_principal_cents"] + terms.amount_cents,
                    "capital_cash_cents":state["capital_cash_cents"] - funding}
        if after != expected:
            raise RuntimeError("bank funding failed cash and principal reconciliation")
        record("approved", loan_id=loan_id, disbursement_transaction_id=transaction,
               funding_transaction_id=funding_txn, after=after)
        return loan_id

    @staticmethod
    def _pledged_cash_cents(loans) -> int:
        return sum(min(max(0, int((load_json(row["collateral_json"], {}) or {}).get("cash", 0))),
                       max(0, row["outstanding_cents"])) for row in loans)

    def prior_pledged_cents(self, borrower_type: str, borrower_id: int) -> int:
        return self._pledged_cash_cents(self.store.query(
            "SELECT collateral_json,outstanding_cents FROM loans WHERE borrower_type=? AND borrower_id=? "
            "AND status='active' ORDER BY id", (borrower_type, borrower_id)))

    def _borrower_account(self, borrower_type: str, borrower_id: int) -> Optional[int]:
        if borrower_type == "agent":
            return self.ledger.agent_checking_id(borrower_id)
        if borrower_type == "firm":
            v = self.store.scalar("SELECT account_id FROM firms WHERE id=?", (borrower_id,))
            return int(v) if v is not None else None
        return None

    def _account_uses_bank_currency(self, bank, account_id: int) -> bool:
        currency = self.store.scalar(
            "SELECT currency_code FROM accounts WHERE id=?", (account_id,), default=None)
        return (currency is not None
                and str(currency or "USD") == str(bank["currency_code"] or "USD"))

    # ── scheduled payments + default (NIGHT_CLOSE) ───────────────────────────
    def process_due_loans(self, tick: int) -> None:
        due = self.store.query(
            "SELECT * FROM loans WHERE status='active' AND next_due_tick <= ?", (tick,))
        for loan in due:
            if self.funding_policy is not None:
                with self.store.savepoint("underwritten_loan_payment"):
                    self._process_one_payment(tick, loan)
            else:
                self._process_one_payment(tick, loan)

    def _process_one_payment(self, tick: int, loan) -> None:
        loan_id = int(loan["id"])
        bank = self.get(int(loan["bank_id"]))
        reserve_acct = int(bank["reserve_account_id"])
        equity_acct = int(bank["equity_account_id"])
        borrower_acct = self._borrower_account(loan["borrower_type"], int(loan["borrower_id"]))
        currency_mismatch = (
            (self.local_currency_action_surfaces or self.funding_policy is not None)
            and
            borrower_acct is not None
            and not self._account_uses_bank_currency(bank, borrower_acct))
        if currency_mismatch:
            borrower_acct = None
        outstanding = int(loan["outstanding_cents"])
        pmt = min(int(loan["payment_cents"]), outstanding + self._interest_due(loan))
        interest = self._interest_due(loan)
        principal_part = max(0, pmt - interest)
        principal_part = min(principal_part, outstanding)
        total_due = principal_part + interest

        bal = self.ledger.balance(borrower_acct) if borrower_acct else 0
        if borrower_acct is None or bal < total_due:
            missed = int(loan["missed_payments"]) + 1
            self.store.update("loans", loan_id, missed_payments=missed,
                              next_due_tick=tick + int(loan["payment_interval_ticks"]))
            payload = {
                "loan_id": loan_id, "borrower_id": int(loan["borrower_id"]),
                "missed_payments": missed}
            if currency_mismatch:
                payload["reason"] = "borrower primary currency no longer matches bank"
            self.store.log_event(tick, "loan_arrears", payload, phase="NIGHT_CLOSE",
                subject_type=loan["borrower_type"], subject_id=int(loan["borrower_id"]),
                importance=1.5)
            if missed >= 3:
                self._default_loan(tick, loan)
            return

        legs = [Leg(borrower_acct, -total_due, "loan payment")]
        if principal_part:
            legs.append(Leg(reserve_acct, principal_part, "principal repaid"))
        if interest:
            legs.append(Leg(equity_acct, interest, "interest income"))
        transaction = self.ledger.post(tick, "loan_payment", legs, memo=f"loan {loan_id} payment")

        new_out = outstanding - principal_part
        status = "paid" if new_out <= 0 else "active"
        self.store.update("loans", loan_id, outstanding_cents=new_out, missed_payments=0,
                          next_due_tick=tick + int(loan["payment_interval_ticks"]), status=status)
        if self.funding_policy is not None:
            self.store.log_event(tick, "bank_loan_payment", {
                "loan_id": loan_id, "bank_id": int(loan["bank_id"]), "transaction_id": transaction,
                "borrower_account_id": borrower_acct, "principal_cents": principal_part,
                "interest_cents": interest, "remaining_principal_cents": new_out,
                "after": self.funding_snapshot(int(loan["bank_id"]))}, phase="NIGHT_CLOSE",
                subject_type="bank", subject_id=int(loan["bank_id"]))
        if status == "paid":
            self.store.log_event(tick, "loan_paid", {"loan_id": loan_id},
                                 phase="NIGHT_CLOSE", subject_type=loan["borrower_type"],
                                 subject_id=int(loan["borrower_id"]))

    def _interest_due(self, loan) -> int:
        r = (int(loan["rate_bps"]) / 10000.0) * (int(loan["payment_interval_ticks"]) / 365.0)
        return int(round(int(loan["outstanding_cents"]) * r))

    def _default_loan(self, tick: int, loan, *, bankruptcy: bool = False) -> None:
        loan_id = int(loan["id"])
        bank = self.get(int(loan["bank_id"]))
        reserve_acct = int(bank["reserve_account_id"])
        outstanding = int(loan["outstanding_cents"])
        recovered = 0
        recovery_txn = None
        loss_txn = None
        collateral = load_json(loan["collateral_json"], {}) or {}
        borrower_acct = self._borrower_account(loan["borrower_type"], int(loan["borrower_id"]))
        if ((self.local_currency_action_surfaces or self.funding_policy is not None) and borrower_acct is not None
                and not self._account_uses_bank_currency(bank, borrower_acct)):
            borrower_acct = None

        # Cash-collateral seizure (up to outstanding).
        if (bankruptcy or collateral.get("cash")) and borrower_acct is not None:
            limit = outstanding if bankruptcy else int(collateral["cash"])
            seize = min(limit, outstanding, self.ledger.balance(borrower_acct))
            if seize > 0:
                recovery_txn = self.ledger.transfer(tick, borrower_acct, reserve_acct, seize,
                                     kind="bankruptcy_recovery" if bankruptcy else "collateral_seizure",
                                     memo=f"recover loan {loan_id}" if bankruptcy else f"seize collateral loan {loan_id}")
                recovered += seize

        charged_off = outstanding - recovered
        ledger_charged_off = charged_off
        if self.engine_semantics_version >= 7 and charged_off > 0:
            equity_acct = int(bank["equity_account_id"])
            currency_code = str(bank["currency_code"] or "USD").upper()
            loss_acct = self.ledger.system_account(
                SYS_LOSS, currency_code=currency_code)
            equity_debit = charged_off
            if self.funding_policy is not None or (self.ledger.enforce_non_negative_balances and not self.ledger.allow_negative_equity):
                equity_debit = min(charged_off, max(0, self.ledger.balance(equity_acct)))
            ledger_charged_off = equity_debit
            if equity_debit > 0:
                loss_txn = self.ledger.post(tick, "loan_loss_chargeoff", [
                    Leg(equity_acct, -equity_debit, "unrecovered loan principal"),
                    Leg(loss_acct, equity_debit, "loan principal written off"),
                ], memo=f"charge off loan {loan_id}")
        self.store.update("loans", loan_id, outstanding_cents=0, status="default")
        payload = {
            "loan_id": loan_id, "bank_id": int(loan["bank_id"]),
            "borrower_type": loan["borrower_type"], "borrower_id": int(loan["borrower_id"]),
            "charged_off_cents": charged_off, "recovered_cents": recovered}
        if self.engine_semantics_version >= 7:
            payload["net_charged_off_cents"] = charged_off
            if ledger_charged_off != charged_off:
                payload["ledger_charged_off_cents"] = ledger_charged_off
        if self.funding_policy is not None:
            payload.update(recovery_transaction_id=recovery_txn, chargeoff_transaction_id=loss_txn,
                           outstanding_before_cents=outstanding, ledger_charged_off_cents=ledger_charged_off,
                           unabsorbed_loss_cents=charged_off-ledger_charged_off,
                           bank_after=self.funding_snapshot(int(loan["bank_id"])), bankruptcy=bankruptcy)
        self.store.log_event(tick, "loan_default", payload,
            phase="NIGHT_CLOSE", subject_type=loan["borrower_type"],
            subject_id=int(loan["borrower_id"]), importance=3.0)

    # ── liquidity + failure (TECH-SPEC §9) ───────────────────────────────────
    def clearing_overdraft_cents(self, bank_id: int) -> int:
        row = self.store.query_one(
            "SELECT balance_cents FROM accounts WHERE owner_type='bank' AND owner_id=? "
            "AND kind='clearing_payable' ORDER BY id LIMIT 1",
            (int(bank_id),),
        )
        if row is None:
            return 0
        return max(0, -int(row["balance_cents"]))

    def settle_clearing_overdraft(self, tick: int, bank_id: int) -> int:
        bank = self.get(bank_id)
        if not bank:
            return 0
        row = self.store.query_one(
            "SELECT id, balance_cents FROM accounts WHERE owner_type='bank' AND owner_id=? "
            "AND kind='clearing_payable' AND balance_cents < 0 ORDER BY id LIMIT 1",
            (int(bank_id),),
        )
        if row is None:
            return 0
        overdraft = -int(row["balance_cents"])
        reserve_acct = int(bank["reserve_account_id"])
        pay = min(overdraft, max(0, self.ledger.balance(reserve_acct)))
        if pay <= 0:
            return 0
        self.ledger.post(
            tick,
            "clearing_settlement",
            [
                Leg(reserve_acct, -pay, "settle interbank clearing overdraft"),
                Leg(int(row["id"]), pay, "interbank clearing settled"),
            ],
            memo=f"settle clearing overdraft bank {bank_id}",
        )
        return pay

    def can_settle_outflow(self, bank_id: int, amount_cents: int) -> bool:
        return (self.reserves(bank_id) - self.clearing_overdraft_cents(bank_id)) >= amount_cents

    def attempt_liquidity_support(
            self, tick: int, bank_id: int, shortfall_cents: int,
            central_bank_reserve_acct: int, lolr_decider=None, *,
            require_authorized_decision: bool = False,
            phase: str = "NIGHT_CLOSE", source: str = "night_close",
            required_outflow_cents: int | None = None,
            deposit_transfer_identity: tuple[int, int, int] | None = None) -> Optional[bool]:
        """Try interbank support, then resolve or queue a central-bank request.

        Legacy callers still receive a boolean and retain the historical
        solvency rule. Semantics-6 callers set ``require_authorized_decision``;
        ``None`` then means the bank is awaiting a central-banker action.
        """
        shortfall_cents = max(0, int(shortfall_cents))
        if shortfall_cents <= 0:
            return True
        b = self.get(bank_id)
        if not b or b["status"] != "open":
            return False
        reserve_acct = int(b["reserve_account_id"])
        currency_code = str(b["currency_code"] or "USD").upper()

        # Validate the complete official roster before interbank transfers or
        # a new request can write. Unknown residence is not a policy vacancy.
        staffed = self._has_living_central_banker() if require_authorized_decision else None
        if require_authorized_decision:
            existing = self.pending_liquidity_requests(bank_id=bank_id, limit=1)
            if existing:
                if not staffed:
                    self._deny_unstaffed_liquidity_request(
                        tick, existing[0], phase=phase)
                    return False
                return None

        # 1) Interbank: borrow surplus reserves from another open bank in the
        # same settlement currency.  A numerically healthy reserve account in a
        # different currency is not liquidity for this payment system.
        others = self.store.query(
            "SELECT ob.* FROM banks ob "
            "JOIN accounts reserve ON reserve.id=ob.reserve_account_id "
            "WHERE ob.id<>? AND ob.status='open' AND reserve.currency_code=? "
            "ORDER BY ob.id", (bank_id, currency_code))
        for ob in others:
            donor = int(ob["id"])
            surplus = (-self.funding_shortfall(donor) if self.funding_policy is not None else
                       self.reserves(donor) - self.deposits(donor) // 10)
            lend = min(shortfall_cents, max(0, surplus))
            if lend > 0:
                self.ledger.transfer(tick, int(ob["reserve_account_id"]), reserve_acct, lend,
                                     kind="interbank_loan", memo=f"interbank to bank {bank_id}")
                self.settle_clearing_overdraft(tick, bank_id)
                self.store.log_event(tick, "interbank_loan", {
                    "from_bank": int(ob["id"]), "to_bank": bank_id, "amount_cents": lend},
                    phase=phase, importance=2.0)
                shortfall_cents -= lend
            if shortfall_cents <= 0:
                return True

        # 2) Central bank lender of last resort.
        net_reserves = self.reserves(bank_id) - self.clearing_overdraft_cents(bank_id)
        solvent = (net_reserves + self.outstanding_loans(bank_id)) >= self.deposits(bank_id)
        if require_authorized_decision:
            request_event_id = self.request_liquidity_support(
                tick, bank_id, shortfall_cents, phase=phase, source=source,
                required_outflow_cents=required_outflow_cents,
                deposit_transfer_identity=deposit_transfer_identity)
            if not staffed:
                request = self.pending_liquidity_request(request_event_id)
                if request is not None:
                    self._deny_unstaffed_liquidity_request(tick, request, phase=phase)
                return False
            return None

        approve = lolr_decider(bank_id, shortfall_cents) if lolr_decider else solvent
        if approve:
            central_bank_reserve_acct = self._matching_central_bank_reserve_account(
                currency_code, central_bank_reserve_acct)
            if central_bank_reserve_acct is None:
                return False
            self.ledger.transfer(tick, central_bank_reserve_acct, reserve_acct, shortfall_cents,
                                 kind="lolr", memo=f"central bank LOLR to bank {bank_id}")
            self.settle_clearing_overdraft(tick, bank_id)
            self.store.log_event(tick, "lolr_granted", {
                "bank_id": bank_id, "amount_cents": shortfall_cents}, phase=phase,
                subject_type="bank", subject_id=bank_id, importance=3.0)
            return True

        self.store.log_event(tick, "lolr_denied", {"bank_id": bank_id}, phase=phase,
                             subject_type="bank", subject_id=bank_id, importance=3.0)
        return False

    def request_liquidity_support(
            self, tick: int, bank_id: int, shortfall_cents: int, *,
            phase: str, source: str, required_outflow_cents: int | None = None,
            deposit_transfer_identity: tuple[int, int, int] | None = None) -> int:
        """Persist one immutable, bounded distress request per open bank."""
        existing = self.store.scalar(
            "SELECT request_event_id FROM liquidity_support_requests "
            "WHERE bank_id=? AND status='pending' ORDER BY id LIMIT 1",
            (int(bank_id),), default=None)
        if existing is not None:
            return int(existing)
        bank = self.get(bank_id)
        if not bank or bank["status"] != "open":
            raise ValueError("liquidity support requires an open bank")
        amount = max(1, int(shortfall_cents))
        net_reserves = self.reserves(bank_id) - self.clearing_overdraft_cents(bank_id)
        deposits = self.deposits(bank_id)
        loan_assets = self.outstanding_loans(bank_id)
        with self.store.savepoint(f"liquidity_request_{tick}_{bank_id}"):
            request_event_id = self.store.log_event(
                tick, "liquidity_support_requested", {
                    "bank_id": int(bank_id),
                    "shortfall_cents": amount,
                    "reserves_cents": net_reserves,
                    "deposits_cents": deposits,
                    "loan_assets_cents": loan_assets,
                    "solvent": (net_reserves + loan_assets) >= deposits,
                    "source": str(source)[:40],
                    **({"bank_funding_regime":self.funding_policy.regime} if self.funding_policy is not None else {}),
                    **({"required_outflow_cents":required_outflow_cents} if self.funding_policy is not None
                       and source == "deposit_transfer" and required_outflow_cents is not None else {}),
                    **({"deposit_transfer_identity":deposit_transfer_identity}
                       if self.funding_policy is not None and source == "deposit_transfer"
                       and required_outflow_cents is not None and deposit_transfer_identity is not None else {}),
                }, phase=phase, subject_type="bank", subject_id=int(bank_id),
                importance=4.0)
            self.store.insert(
                "liquidity_support_requests", request_event_id=request_event_id,
                bank_id=int(bank_id), requested_tick=int(tick), status="pending",
                decided_tick=None)
        return request_event_id

    def pending_liquidity_request(self, request_event_id: int) -> Optional[dict]:
        rows = self._liquidity_requests_sql(
            " AND r.request_event_id=?", (int(request_event_id),), limit=1)
        return rows[0] if rows else None

    def pending_liquidity_requests(
            self, *, bank_id: Optional[int] = None, limit: int = 8) -> list[dict]:
        """Return unresolved requests using the indexed workflow state table."""
        clause = ""
        params: tuple = ()
        if bank_id is not None:
            clause = " AND r.bank_id=?"
            params = (int(bank_id),)
        return self._liquidity_requests_sql(clause, params, limit=limit)

    def _liquidity_requests_sql(
            self, clause: str, params: tuple, *, limit: int) -> list[dict]:
        cap = max(1, min(20, int(limit)))
        rows = self.store.query(
            "SELECT r.request_event_id,r.bank_id,r.requested_tick,e.payload_json "
            "FROM liquidity_support_requests r "
            "JOIN events e ON e.id=r.request_event_id "
            "JOIN banks b ON b.id=r.bank_id "
            "WHERE r.status='pending' AND b.status='open'" + clause +
            " ORDER BY r.request_event_id LIMIT ?", (*params, cap))
        pending = []
        for row in rows:
            payload = load_json(row["payload_json"], {}) or {}
            request_event_id = int(row["request_event_id"])
            request_bank_id = int(row["bank_id"])
            pending.append({
                "request_event_id": request_event_id,
                "requested_tick": int(row["requested_tick"]),
                "bank_id": request_bank_id,
                "shortfall_cents": int(payload.get("shortfall_cents", 0)),
                "reserves_cents": int(payload.get("reserves_cents", 0)),
                "deposits_cents": int(payload.get("deposits_cents", 0)),
                "loan_assets_cents": int(payload.get("loan_assets_cents", 0)),
                "solvent": bool(payload.get("solvent", False)),
                "source": str(payload.get("source", "")),
                **({"required_outflow_cents":int(payload["required_outflow_cents"])}
                   if "required_outflow_cents" in payload else {}),
            })
        return pending

    def _has_living_central_banker(self) -> bool:
        return self.store.query_one(
            "SELECT 1 FROM agents WHERE role='central_banker' AND alive=1 "
            "ORDER BY id LIMIT 1") is not None

    def _matching_central_bank_reserve_account(
            self, currency_code: str,
            candidate_account_id: Optional[int] = None) -> Optional[int]:
        currency = str(currency_code or "USD").upper()
        if candidate_account_id is not None:
            candidate = self.store.query_one(
                "SELECT id FROM accounts WHERE id=? AND owner_type='central_bank' "
                "AND kind='reserve' AND currency_code=?",
                (int(candidate_account_id), currency))
            if candidate is not None:
                return int(candidate["id"])
        value = self.store.scalar(
            "SELECT id FROM accounts WHERE owner_type='central_bank' "
            "AND kind='reserve' AND currency_code=? ORDER BY id LIMIT 1",
            (currency,), default=None)
        return int(value) if value is not None else None

    def _deny_unstaffed_liquidity_request(
            self, tick: int, request: dict, *, phase: str) -> None:
        request_event_id = int(request["request_event_id"])
        bank_id = int(request["bank_id"])
        amount = int(request["shortfall_cents"])
        self.store.execute(
            "UPDATE liquidity_support_requests SET status='denied',decided_tick=? "
            "WHERE request_event_id=? AND status='pending'",
            (int(tick), request_event_id))
        self.store.log_event(
            tick, "lolr_denied", {
                "request_event_id": request_event_id,
                "decision_actor_id": None,
                "model_call_id": None,
                "bank_id": bank_id,
                "amount_cents": amount,
                "reason": "no_living_central_banker",
            }, phase=phase, subject_type="bank", subject_id=bank_id,
            importance=4.0)

    def decide_liquidity_support(
            self, tick: int, actor_id: int, request_event_id: int,
            decision: str, model_call_id: Optional[int],
            central_bank_reserve_acct: Optional[int], *, phase: str) -> dict:
        """Apply an actor-correct, locally attributed central-bank decision."""
        actor = self.store.query_one(
            "SELECT id,role,alive FROM agents WHERE id=?", (int(actor_id),))
        if not actor or not actor["alive"] or actor["role"] != "central_banker":
            return {"ok": False, "reason": "only the living central banker may decide support"}
        if not is_local(self, int(actor_id)):
            return {"ok": False, "reason": "central-bank support requires a local official"}
        if model_call_id is None:
            return {"ok": False, "reason": "central-bank decision requires local model provenance"}
        call = self.store.query_one(
            "SELECT id,tick,agent_id,role,purpose FROM llm_calls WHERE id=?",
            (int(model_call_id),))
        if not call:
            return {"ok": False, "reason": "model provenance is dangling"}
        if (int(call["agent_id"] or 0) != int(actor_id)
                or call["role"] != "central_banker"
                or call["purpose"] != "central_banker"
                or int(call["tick"]) != int(tick)):
            return {"ok": False, "reason": "model provenance belongs to a different actor or turn"}

        request = self.pending_liquidity_request(int(request_event_id))
        if request is None:
            return {"ok": False, "reason": "liquidity request is missing or already resolved"}
        bank_id = int(request["bank_id"])
        amount = int(request["shortfall_cents"])
        if self.funding_policy is not None:
            if self.resolve_satisfied_liquidity_request(tick, bank_id, phase=phase):
                return {"ok": False, "reason": "liquidity request already satisfied"}
            # A partial self-funded recovery cannot justify the old larger loan.
            amount = min(amount, max(0, self.live_liquidity_shortfall(request)))
        if amount <= 0:
            return {"ok": False, "reason": "liquidity request has an invalid amount"}
        normalized = str(decision).strip().lower()
        provenance = {
            "request_event_id": int(request_event_id),
            "decision_actor_id": int(actor_id),
            "model_call_id": int(model_call_id),
            "bank_id": bank_id,
            "amount_cents": amount,
        }
        if normalized == "approve":
            bank = self.get(bank_id)
            if not bank or bank["status"] != "open":
                return {"ok": False, "reason": "bank is no longer open"}
            currency_code = str(bank["currency_code"] or "USD").upper()
            central_bank_reserve_acct = self._matching_central_bank_reserve_account(
                currency_code, central_bank_reserve_acct)
            if central_bank_reserve_acct is None:
                return {
                    "ok": False,
                    "reason": f"central-bank {currency_code} reserve account is unavailable",
                }
            self.ledger.transfer(
                tick, int(central_bank_reserve_acct), int(bank["reserve_account_id"]), amount,
                kind="lolr", memo="authorized central-bank LOLR")
            self.settle_clearing_overdraft(tick, bank_id)
            event_id = self.store.log_event(
                tick, "lolr_granted", provenance, phase=phase,
                subject_type="bank", subject_id=bank_id, importance=4.0)
            self.store.execute(
                "UPDATE liquidity_support_requests SET status='approved',decided_tick=? "
                "WHERE request_event_id=? AND status='pending'",
                (int(tick), int(request_event_id)))
            return {
                "ok": True, "decision": "approve", "bank_id": bank_id,
                "amount_cents": amount, "event_id": event_id,
            }
        if normalized == "deny":
            event_id = self.store.log_event(
                tick, "lolr_denied", provenance, phase=phase,
                subject_type="bank", subject_id=bank_id, importance=4.0)
            self.store.execute(
                "UPDATE liquidity_support_requests SET status='denied',decided_tick=? "
                "WHERE request_event_id=? AND status='pending'",
                (int(tick), int(request_event_id)))
            self.fail_bank(tick, bank_id, phase=phase)
            return {
                "ok": True, "decision": "deny", "bank_id": bank_id,
                "amount_cents": 0, "event_id": event_id,
            }
        return {"ok": False, "reason": "decision must be approve or deny"}

    def fail_bank(self, tick: int, bank_id: int, *, phase: str = "NIGHT_CLOSE") -> None:
        """Depositor haircut: reserves are distributed pro-rata; the shortfall is
        written off to the loss sink (destroyed wealth). This is what makes runs bite."""
        b = self.get(bank_id)
        reserve_acct = int(b["reserve_account_id"])
        deposits = self.store.query(
            "SELECT id, balance_cents, currency_code FROM accounts WHERE bank_id=? "
            "AND kind IN ('checking','savings') AND balance_cents > 0", (bank_id,))
        total_dep = sum(int(d["balance_cents"]) for d in deposits)
        available = max(0, self.ledger.balance(reserve_acct))
        recovery = min(1.0, (available / total_dep) if total_dep else 1.0)

        for d in deposits:
            bal = int(d["balance_cents"])
            haircut = bal - int(bal * recovery)
            if haircut > 0:
                # The destroyed wealth must leave through the loss sink that
                # settles in the deposit's own currency, or the transaction is
                # unbalanced by currency and the failure cannot be recorded.
                loss_acct = self.ledger.system_account(
                    SYS_LOSS, currency_code=str(d["currency_code"] or "USD"))
                self.ledger.post(tick, "depositor_haircut", [
                    Leg(int(d["id"]), -haircut, "bank failure haircut"),
                    Leg(loss_acct, haircut, "destroyed in bank failure"),
                ], memo=f"haircut bank {bank_id}")
        self.store.update("banks", bank_id, status="failed", failed_tick=tick)
        self.store.execute(
            "UPDATE liquidity_support_requests SET status='denied',decided_tick=? "
            "WHERE bank_id=? AND status='pending'", (int(tick), int(bank_id)))
        self.store.log_event(tick, "bank_failure", {
            "bank_id": bank_id, "recovery_rate": round(recovery, 4),
            "haircut_rate": round(1 - recovery, 4), "deposits_cents": total_dep},
            phase=phase, subject_type="bank", subject_id=bank_id, importance=5.0)
