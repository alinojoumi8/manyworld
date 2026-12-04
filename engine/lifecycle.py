"""Agent lifecycle: health, death, aging, births, arrivals (PRD R11) and the
health economy built on top of it (P1 R17).

Design rule: **biology is engine-side, reactions are LLM-side.** Illness, death,
and aging use deterministic engine rules. Semantics 1–14 retain their dedicated
seeded PRNG; semantics 15 keys each demographic draw by person ID, day and
mechanism. Semantics 16 uses recorded person origins within the daily stream
contract. Cohort changes cannot consume another person's draw. The LLM never
decides who gets sick or dies; agents react through the normal loop.

Estate settlement runs as one atomic batch and conserves money exactly: debts
settle via the creditor waterfall, the remainder transfers to the heir (strongest
living social tie) or escheats to government.

Health economy (R17): when a hospital firm exists (sector 'health'), medical
spending becomes hospital revenue instead of vanishing into the sys:medical sink —
sickness feeds a real firm with payroll. Health insurance (an insurer firm, sector
'insurance') collects premiums and pays `coverage_bps` of each medical bill as a
claim; policies lapse when premiums go unpaid. An epidemic shock scales the
illness-onset hazard through the `epidemic_multiplier` metric — the PRNG draw
sequence is unchanged (one draw per agent per night), only the threshold moves,
so lifecycle schedules stay comparable across experiment arms.
"""
from __future__ import annotations

import json
import random
from typing import Optional

from .credit import Bank
from .firms import Firms
from .ledger import Ledger, Leg, SYS_MEDICAL, SYS_GOV
from .keyed_random import daily_draw, demographic_draw, person_key, stable_key
from .store import Store

OUTSIDE_LIFE_POLICY = "age_exogenous_health_no_local_services_v1"

DEFAULT_HEALTH = {
    "premium_cents": 3000,          # per premium interval
    "coverage_bps": 8000,           # insurer pays 80% of medical bills
    "premium_interval_ticks": 30,
}

DEFAULT_PARAMS = {
    "illness_onset_annual_young": 0.04,   # 20–40
    "illness_onset_annual_old": 0.15,     # 65+
    "sick_recovery_per_tick": 0.20,       # mean duration ~5 ticks
    "sick_to_critical_per_tick": 0.05,
    "critical_death_per_tick": 0.10,
    "critical_recovery_per_tick": 0.25,
    "medical_cost_cents": 5000,           # per sick tick, out-of-pocket
    "retirement_age": 65,
    "retirement_liquidity_target_cents": 100_000,
    "retired_act_every": 2,
    "retired_portfolio_every": 5,
    "retired_news_every": 1,
    "birth_annual_prob": 0.05,            # age-appropriate households
    "birth_min_age": 22,
    "birth_max_age": 42,
    "arrival_delay_min": 5,
    "arrival_delay_max": 20,
    "population_mode": "stable",          # stable | drift
    "mortality_baseline_annual_50": 0.005,
    "mortality_doubling_years": 8.0,      # Gompertz-ish doubling
}


class Lifecycle:
    def __init__(self, store: Store, ledger: Ledger, bank: Bank, firms: Firms,
                 prng: random.Random, params: Optional[dict] = None,
                 health_cfg: Optional[dict] = None,
                 engine_semantics_version: int = 2, *, households=None, seed: int = 42):
        self.store = store
        self.ledger = ledger
        self.bank = bank
        self.firms = firms
        self.prng = prng  # dedicated lifecycle PRNG
        self.p = {**DEFAULT_PARAMS, **(params or {})}
        self.h = {**DEFAULT_HEALTH, **(health_cfg or {})}
        self.engine_semantics_version = int(engine_semantics_version)
        self.households = households
        self.seed = int(seed)

    # ── nightly driver ───────────────────────────────────────────────────────
    def run_nightly(self, tick: int) -> None:
        if self.engine_semantics_version >= 21:
            # Direct engine callers need the same all-or-nothing lifecycle
            # boundary as World NIGHT_CLOSE, including new-person registration.
            with self.store.savepoint("population_lifecycle_nightly"):
                self._run_nightly(tick)
            return
        self._run_nightly(tick)

    def _run_nightly(self, tick: int) -> None:
        if self.engine_semantics_version >= 15:
            self.households.register_new_people(tick)
        if self.engine_semantics_version >= 21:
            # A cancelled local service must not resume billing while its
            # holder remains outside. Validate recorded endings before use.
            self.households.e.population.commitments.check_invariants()
        self._collect_premiums(tick)
        epidemic_multiplier = self.store.metric_latest("epidemic_multiplier", 1.0) or 1.0
        if self.engine_semantics_version < 15:
            # Tight tuple fast-path for Semantics 1-14: avoids allocating full
            # 25-column sqlite3.Row objects and repeating per-age hazard math.
            ret_age = int(self.p["retirement_age"])
            sick_to_crit = float(self.p["sick_to_critical_per_tick"])
            sick_rec = sick_to_crit + float(self.p["sick_recovery_per_tick"])
            crit_death = float(self.p["critical_death_per_tick"])
            crit_rec = crit_death + float(self.p["critical_recovery_per_tick"])
            birth_min = int(self.p["birth_min_age"])
            birth_max = int(self.p["birth_max_age"])
            birth_daily = float(self.p["birth_annual_prob"]) / 365.0
            prng_random = self.prng.random
            mort_daily = [self._mortality_annual(age) / 365.0 for age in range(130)]
            ill_daily = [
                min(0.9, self._illness_onset_annual(age) / 365.0 * epidemic_multiplier)
                for age in range(130)
            ]
            tick_mod_365 = tick % 365
            for aid, age, retired, health, dependents in self.store.query_tuples(
                "SELECT id, age, retired, health, dependents FROM agents WHERE alive=1 ORDER BY id"
            ):
                agent_id = int(aid)
                age_i = int(age)
                if tick > 0 and tick_mod_365 == (agent_id % 365):
                    new_age = age_i + 1
                    self.store.update("agents", agent_id, age=new_age)
                    self.store.log_event(
                        tick, "birthday", {"agent_id": agent_id, "age": new_age},
                        phase="NIGHT_CLOSE", subject_type="agent", subject_id=agent_id,
                        importance=0.5,
                    )
                    if new_age >= ret_age and not retired:
                        self._retire(tick, agent_id)
                # Note: matches original _run_nightly where `a` kept pre-birthday `age` for semantics < 15
                m_prob = mort_daily[age_i] if 0 <= age_i < 130 else (self._mortality_annual(age_i) / 365.0)
                if prng_random() < m_prob:
                    self.settle_death(tick, agent_id, cause="natural")
                elif health == "healthy":
                    i_prob = ill_daily[age_i] if 0 <= age_i < 130 else min(
                        0.9, self._illness_onset_annual(age_i) / 365.0 * epidemic_multiplier
                    )
                    if prng_random() < i_prob:
                        self.store.update("agents", agent_id, health="sick", sick_since_tick=tick)
                        self.store.log_event(
                            tick, "illness_onset", {"agent_id": agent_id},
                            phase="NIGHT_CLOSE", subject_type="agent",
                            subject_id=agent_id, importance=1.5,
                        )
                        self._charge_medical(tick, agent_id)
                elif health == "sick":
                    self._charge_medical(tick, agent_id)
                    roll = prng_random()
                    if roll < sick_to_crit:
                        self.store.update("agents", agent_id, health="critical")
                        self.store.log_event(
                            tick, "illness_critical", {"agent_id": agent_id},
                            phase="NIGHT_CLOSE", subject_type="agent",
                            subject_id=agent_id, importance=2.5,
                        )
                    elif roll < sick_rec:
                        self.store.update("agents", agent_id, health="healthy", sick_since_tick=None)
                        self.store.log_event(
                            tick, "recovery", {"agent_id": agent_id},
                            phase="NIGHT_CLOSE", subject_type="agent", subject_id=agent_id,
                        )
                elif health == "critical":
                    self._charge_medical(tick, agent_id, multiplier=3)
                    roll = prng_random()
                    if roll < crit_death:
                        self.settle_death(tick, agent_id, cause="illness")
                    elif roll < crit_rec:
                        self.store.update("agents", agent_id, health="healthy", sick_since_tick=None)
                        self.store.log_event(
                            tick, "recovery", {"agent_id": agent_id},
                            phase="NIGHT_CLOSE", subject_type="agent", subject_id=agent_id,
                        )
                if birth_min <= age_i <= birth_max:
                    if prng_random() < birth_daily:
                        new_dep = int(dependents) + 1
                        self.store.update("agents", agent_id, dependents=new_dep)
                        self.store.log_event(
                            tick, "birth", {"agent_id": agent_id, "dependents": new_dep},
                            phase="NIGHT_CLOSE", subject_type="agent", subject_id=agent_id,
                            importance=1.5,
                        )
            return
        agents = self.store.query(
            "SELECT * "
            "FROM agents WHERE alive=1 ORDER BY id")
        for a in agents:
            self._age_and_retire(tick, a)
            if self.engine_semantics_version >= 15:
                a = self.store.query_one("SELECT * FROM agents WHERE id=?", (a["id"],))
            self._health_transition(tick, a, epidemic_multiplier=epidemic_multiplier)
            self._maybe_birth(tick, a)
        if self.engine_semantics_version >= 15:
            self.households.scheduled_births(tick)
            self.households.reconcile_custody(tick)

    def _draw(self, tick: int, agent_id: int, mechanism: str) -> float:
        if self.engine_semantics_version >= 16:
            return daily_draw(self.seed, "demography." + mechanism, tick, person_key(self.store, agent_id))
        if self.engine_semantics_version >= 15:
            return demographic_draw(self.seed, mechanism, tick, agent_id)
        return self.prng.random()

    # ── aging / retirement ───────────────────────────────────────────────────
    def _age_and_retire(self, tick: int, a) -> None:
        agent_id = int(a["id"])
        if self.engine_semantics_version >= 15:
            new_age = self.households.advance_age(tick, a)
            if new_age >= self.p["retirement_age"] and not a["retired"]:
                self._retire(tick, agent_id)
            return
        # Birthday offset is deterministic from id so aging replays identically.
        offset = agent_id % 365
        if tick > 0 and tick % 365 == offset:
            new_age = int(a["age"]) + 1
            self.store.update("agents", agent_id, age=new_age)
            self.store.log_event(tick, "birthday", {"agent_id": agent_id, "age": new_age},
                                 phase="NIGHT_CLOSE", subject_type="agent", subject_id=agent_id,
                                 importance=0.5)
            if new_age >= self.p["retirement_age"] and not a["retired"]:
                self._retire(tick, agent_id)

    def _retire(self, tick: int, agent_id: int) -> None:
        updates = {"retired": 1}
        if self.engine_semantics_version >= 7:
            row = self.store.query_one("SELECT cadence_json FROM agents WHERE id=?", (agent_id,))
            cadence = json.loads(row["cadence_json"] or "{}") if row else {}
            cadence.update({
                "act": max(1, int(self.p["retired_act_every"])),
                "portfolio": max(1, int(self.p["retired_portfolio_every"])),
                "news": max(1, int(self.p["retired_news_every"])),
            })
            updates["cadence_json"] = json.dumps(cadence, sort_keys=True)
            applications = self.store.query(
                "SELECT id FROM applications WHERE agent_id=? "
                "AND state IN ('pending','negotiating') ORDER BY id", (agent_id,))
            application_ids = [int(application["id"]) for application in applications]
            if application_ids:
                placeholders = ",".join("?" for _ in application_ids)
                self.store.execute(
                    "UPDATE job_offers SET status='rejected',decided_tick=? "
                    f"WHERE status='pending' AND application_id IN ({placeholders})",
                    (tick, *application_ids))
                self.store.execute(
                    "UPDATE applications SET state='withdrawn' "
                    f"WHERE id IN ({placeholders})", tuple(application_ids))
                self.store.log_event(
                    tick, "retirement_job_search_withdrawn", {
                        "agent_id": agent_id,
                        "application_ids": application_ids,
                    }, phase="NIGHT_CLOSE", subject_type="agent", subject_id=agent_id,
                    importance=1.0)
        self.store.update("agents", agent_id, **updates)
        if self.engine_semantics_version >= 15:
            self.store.execute("UPDATE person_lifecycle SET life_stage='retired' WHERE agent_id=?", (agent_id,))
        self.store.execute(
            "UPDATE employments SET status='ended', end_tick=? WHERE agent_id=? AND status='active'",
            (tick, agent_id))
        self.store.execute("UPDATE agents SET employer_id=NULL WHERE id=?", (agent_id,))
        self.store.log_event(tick, "retirement", {"agent_id": agent_id}, phase="NIGHT_CLOSE",
                             subject_type="agent", subject_id=agent_id, importance=1.5)

    # ── health ───────────────────────────────────────────────────────────────
    def _illness_onset_annual(self, age: int) -> float:
        young, old = self.p["illness_onset_annual_young"], self.p["illness_onset_annual_old"]
        if age <= 40:
            return young
        if age >= 65:
            return old
        return young + (old - young) * (age - 40) / 25.0

    def _mortality_annual(self, age: int) -> float:
        if age < 50:
            return max(0.0002, 0.0002 * (age / 50.0))
        base = self.p["mortality_baseline_annual_50"]
        return base * (2 ** ((age - 50) / self.p["mortality_doubling_years"]))

    def _health_transition(self, tick: int, a, *, epidemic_multiplier: Optional[float] = None) -> None:
        agent_id = int(a["id"])
        age = int(a["age"])
        health = a["health"]
        local = self._is_local(tick, agent_id)
        evidence = {} if local else {"residence": "outside", "outside_life_policy": OUTSIDE_LIFE_POLICY}

        # Baseline mortality (all living agents).
        if self._draw(tick, agent_id, "mortality") < self._mortality_annual(age) / 365.0:
            self.settle_death(tick, agent_id, cause="natural")
            return

        if health == "healthy":
            # Epidemic shocks scale the onset hazard (threshold only — the draw
            # sequence is untouched, so schedules stay comparable across arms).
            if local:
                epidemic = (
                    epidemic_multiplier
                    if epidemic_multiplier is not None
                    else (self.store.metric_latest("epidemic_multiplier", 1.0) or 1.0)
                )
            else:
                epidemic = 1.0
            hazard = min(0.9, self._illness_onset_annual(age) / 365.0 * epidemic)
            if self._draw(tick, agent_id, "illness_onset") < hazard:
                self.store.update("agents", agent_id, health="sick", sick_since_tick=tick)
                self.store.log_event(tick, "illness_onset", {"agent_id": agent_id, **evidence},
                                     phase="NIGHT_CLOSE", subject_type="agent",
                                     subject_id=agent_id, importance=1.5)
                self._charge_medical(tick, agent_id)
        elif health == "sick":
            self._charge_medical(tick, agent_id)
            roll = self._draw(tick, agent_id, "sick_transition")
            if roll < self.p["sick_to_critical_per_tick"]:
                self.store.update("agents", agent_id, health="critical")
                self.store.log_event(tick, "illness_critical", {"agent_id": agent_id, **evidence},
                                     phase="NIGHT_CLOSE", subject_type="agent",
                                     subject_id=agent_id, importance=2.5)
            elif roll < self.p["sick_to_critical_per_tick"] + self.p["sick_recovery_per_tick"]:
                self.store.update("agents", agent_id, health="healthy", sick_since_tick=None)
                self.store.log_event(tick, "recovery", {"agent_id": agent_id, **evidence},
                                     phase="NIGHT_CLOSE", subject_type="agent", subject_id=agent_id)
        elif health == "critical":
            self._charge_medical(tick, agent_id, multiplier=3)
            roll = self._draw(tick, agent_id, "critical_transition")
            if roll < self.p["critical_death_per_tick"]:
                self.settle_death(tick, agent_id, cause="illness")
            elif roll < self.p["critical_death_per_tick"] + self.p["critical_recovery_per_tick"]:
                self.store.update("agents", agent_id, health="healthy", sick_since_tick=None)
                self.store.log_event(tick, "recovery", {"agent_id": agent_id, **evidence},
                                     phase="NIGHT_CLOSE", subject_type="agent", subject_id=agent_id)

    def _is_local(self, tick: int, agent_id: int) -> bool:
        return self.engine_semantics_version < 21 or self.households.e.population.is_local(agent_id, tick)

    def _charge_medical(self, tick: int, agent_id: int, multiplier: int = 1) -> None:
        if not self._is_local(tick, agent_id):
            return
        cost = int(self.p["medical_cost_cents"]) * multiplier
        acct = self.ledger.agent_checking_id(agent_id)
        if acct is None or cost <= 0:
            return
        currency = str(self.store.scalar(
            "SELECT currency_code FROM accounts WHERE id=?", (acct,), default="USD") or "USD")
        # Provider: an open hospital firm earns the fee (R17); else the sink.
        provider = self._hospital_account(currency) or self.ledger.system_account(
            SYS_MEDICAL, currency_code=currency)
        # Insurance covers coverage_bps of the bill, limited by insurer cash.
        covered = 0
        policy = self._active_policy(agent_id)
        if policy:
            insurer = self.store.query_one(
                "SELECT account_id FROM firms WHERE id=? AND status<>'bankrupt' AND currency_code=?",
                (policy["insurer_firm_id"], currency))
            if insurer and insurer["account_id"]:
                want = cost * int(policy["coverage_bps"]) // 10000
                covered = min(want, max(0, self.ledger.balance(int(insurer["account_id"]))))
                if covered > 0:
                    self.ledger.transfer(tick, int(insurer["account_id"]), provider, covered,
                                         kind="insurance_claim",
                                         memo=f"claim agent {agent_id}")
                    self.store.log_event(tick, "insurance_claim", {
                        "agent_id": agent_id, "policy_id": int(policy["id"]),
                        "covered_cents": covered, "bill_cents": cost}, phase="NIGHT_CLOSE",
                        subject_type="agent", subject_id=agent_id, importance=0.6)
        pay = min(cost - covered, self.ledger.balance(acct))
        if pay <= 0:
            return
        self.ledger.transfer(tick, acct, provider, pay, kind="medical_cost",
                             memo=f"medical out-of-pocket agent {agent_id}")

    # ── health economy plumbing (R17) ────────────────────────────────────────
    def _hospital_account(self, currency: str = "USD") -> Optional[int]:
        v = self.store.scalar(
            "SELECT account_id FROM firms WHERE sector='health' AND status<>'bankrupt' "
            "AND currency_code=? ORDER BY id LIMIT 1", (currency,))
        return int(v) if v is not None else None

    def _active_policy(self, agent_id: int):
        return self.store.query_one(
            "SELECT * FROM insurance_policies WHERE agent_id=? AND status='active' LIMIT 1",
            (agent_id,))

    def _collect_premiums(self, tick: int) -> None:
        due = self.store.query(
            "SELECT * FROM insurance_policies WHERE status='active' AND next_premium_tick <= ?",
            (tick,))
        for pol in due:
            pol_id = int(pol["id"])
            agent = self.store.query_one("SELECT alive FROM agents WHERE id=?", (pol["agent_id"],))
            insurer = self.store.query_one(
                "SELECT account_id, status, currency_code FROM firms WHERE id=?", (pol["insurer_firm_id"],))
            if not agent or not agent["alive"] or not insurer or insurer["status"] == "bankrupt":
                self.store.update("insurance_policies", pol_id, status="cancelled", end_tick=tick)
                continue
            acct = self.ledger.agent_checking_id(int(pol["agent_id"]))
            premium = int(pol["premium_cents"])
            acct_currency = self.store.scalar(
                "SELECT currency_code FROM accounts WHERE id=?", (acct,), default=None) if acct else None
            if (acct is not None and str(acct_currency or "USD") == str(insurer["currency_code"] or "USD")
                    and self.ledger.balance(acct) >= premium):
                self.ledger.transfer(tick, acct, int(insurer["account_id"]), premium,
                                     kind="insurance_premium", memo=f"premium policy {pol_id}")
                self.store.update("insurance_policies", pol_id,
                                  next_premium_tick=tick + int(pol["premium_interval_ticks"]))
            else:
                self.store.update("insurance_policies", pol_id, status="lapsed", end_tick=tick)
                self.store.log_event(tick, "policy_lapsed", {
                    "agent_id": int(pol["agent_id"]), "policy_id": pol_id},
                    phase="NIGHT_CLOSE", subject_type="agent",
                    subject_id=int(pol["agent_id"]), importance=1.0)

    def cancel_personal_insurance(self, tick: int, agent_id: int) -> None:
        """End future local cover; recorded premiums and claims are unchanged."""
        self.store.execute("UPDATE insurance_policies SET status='cancelled',end_tick=? "
                           "WHERE agent_id=? AND status='active'", (tick, agent_id))

    # ── births (household events) ────────────────────────────────────────────
    def _maybe_birth(self, tick: int, a) -> None:
        if self.engine_semantics_version >= 15:
            # A health transition may have killed this parent earlier tonight.
            a = self.store.query_one("SELECT * FROM agents WHERE id=? AND alive=1", (a["id"],))
            if a is None:
                return
            if not self._is_local(tick, int(a["id"])):
                return
            if any(item["tick"] == tick and item["parent_agent_id"] == int(a["id"])
                   for item in self.households.p["scheduled_births"]):
                return
        age = int(a["age"])
        if not (self.p["birth_min_age"] <= age <= self.p["birth_max_age"]):
            return
        if self._draw(tick, int(a["id"]), "birth") < self.p["birth_annual_prob"] / 365.0:
            if self.engine_semantics_version >= 15:
                self.households.birth(tick, int(a["id"]))
                return
            new_dep = int(a["dependents"]) + 1
            self.store.update("agents", int(a["id"]), dependents=new_dep)
            self.store.log_event(tick, "birth", {"agent_id": int(a["id"]), "dependents": new_dep},
                                 phase="NIGHT_CLOSE", subject_type="agent", subject_id=int(a["id"]),
                                 importance=1.5)

    # ── death + estate settlement ────────────────────────────────────────────
    def settle_death(self, tick: int, agent_id: int, cause: str = "natural") -> None:
        if self.engine_semantics_version >= 15:
            with self.store.savepoint("death_and_household"):
                self._settle_death(tick, agent_id, cause)
            return
        self._settle_death(tick, agent_id, cause)

    def _settle_death(self, tick: int, agent_id: int, cause: str) -> None:
        agent = self.store.query_one("SELECT * FROM agents WHERE id=?", (agent_id,))
        if not agent or not agent["alive"]:
            return
        local = self._is_local(tick, agent_id)

        if self.engine_semantics_version >= 18:
            self.earned_wages.collect_before_death(tick, agent_id)

        if getattr(self, "urban", None):
            self.urban.founder_death(tick, agent_id)

        # 1) Settle debts via the creditor waterfall (dead agent's cash first).
        loans = [] if self.engine_semantics_version >= 19 else self.store.query(
            "SELECT * FROM loans WHERE borrower_type='agent' AND borrower_id=? AND status='active'",
            (agent_id,))
        for loan in loans:
            bankrow = self.store.query_one(
                "SELECT reserve_account_id, currency_code FROM banks WHERE id=?",
                (loan["bank_id"],))
            # An estate can only repay a creditor from cash that settles in the
            # creditor's own currency; a migrated borrower's foreign wallet is
            # not payment, so the balance passes to the heir and the loan
            # defaults instead of halting the tick on an invalid transfer.
            acct = self._estate_repayment_account(agent_id, bankrow)
            cash = self.ledger.balance(acct) if acct else 0
            pay = min(cash, int(loan["outstanding_cents"]))
            if pay > 0 and bankrow:
                self.ledger.transfer(tick, acct, int(bankrow["reserve_account_id"]), pay,
                                     kind="estate_debt", memo=f"estate debt loan {loan['id']}")
            self.store.update("loans", int(loan["id"]),
                              outstanding_cents=max(0, int(loan["outstanding_cents"]) - pay),
                              status="paid" if pay >= int(loan["outstanding_cents"]) else "default")

        heir_id = self._find_heir(agent_id)
        cash_filter = " AND kind IN ('checking','savings','fx')" if self.engine_semantics_version >= 18 else ""
        if 18 <= self.engine_semantics_version < 20:
            self.earned_wages.inherit(tick, agent_id, heir_id)
        if self.engine_semantics_version == 19:
            self.cash_estates.settle(tick, agent_id, heir_id)
        estate_id = None
        if self.engine_semantics_version >= 20:
            estate_id = self.estate_cases.open(tick, agent_id)
            beneficiaries = self.store.query("SELECT agent_id FROM estate_beneficiaries WHERE estate_id=? ORDER BY id", (estate_id,))
            heir_id = beneficiaries[0]["agent_id"] if len(beneficiaries) == 1 else None

        # 2) Legacy cash transfer; Semantics 19 records this inside the waterfall.
        cash_accounts = [] if self.engine_semantics_version >= 19 else self.store.query(
                "SELECT id, balance_cents, bank_id, currency_code FROM accounts "
                "WHERE owner_type='agent' AND owner_id=? AND balance_cents>0" + cash_filter, (agent_id,))
        for acct in cash_accounts:
            bal = int(acct["balance_cents"])
            if heir_id:
                heir = self.store.query_one(
                    "SELECT id FROM accounts WHERE owner_type='agent' AND owner_id=? "
                    "AND currency_code=?" + cash_filter + " ORDER BY CASE kind WHEN 'checking' THEN 0 ELSE 1 END,id LIMIT 1",
                    (heir_id, acct["currency_code"]))
                heir_acct = int(heir["id"]) if heir else self.ledger.create_account(
                    "agent", heir_id, "fx", label=f"inheritance:{heir_id}:{acct['currency_code']}",
                    currency_code=str(acct["currency_code"] or "USD"))
                if heir_acct:
                    self.ledger.transfer(tick, int(acct["id"]), heir_acct, bal,
                                         kind="inheritance", memo=f"estate to heir {heir_id}")
                    continue
            gov = self.ledger.system_account(
                SYS_GOV, currency_code=str(acct["currency_code"] or "USD"))
            self.ledger.transfer(tick, int(acct["id"]), gov, bal, kind="escheat",
                                 memo="escheat to government")

        # 3) Transfer share holdings to heir (or wind down sole-proprietor firms).
        if self.engine_semantics_version < 20:
            self._transfer_shares_on_death(tick, agent_id, heir_id)

        # 4) Terminate employment; clear roles.
        self.store.execute(
            "UPDATE employments SET status='ended', end_tick=? WHERE agent_id=? AND status='active'",
            (tick, agent_id))

        # 5) Mark dead + schedule replacement arrival (stable population).
        self.store.update("agents", agent_id, alive=0, died_tick=tick, health="healthy",
                          employer_id=None)
        if self.engine_semantics_version >= 15:
            self.households.close_person(tick, agent_id)
        death_event_id = self.store.log_event(tick, "death", {
            "agent_id": agent_id, "name": agent["name"], "cause": cause,
            "occupation": agent["occupation"], "heir_id": heir_id,
            **({"residence": "outside", "outside_life_policy": OUTSIDE_LIFE_POLICY} if not local else {}),
            **({"estate_id": estate_id} if self.engine_semantics_version >= 20 else {})}, phase="NIGHT_CLOSE",
            subject_type="agent", subject_id=agent_id, importance=4.0)
        if self.engine_semantics_version >= 20:
            self.business_control.on_death(tick, agent_id, death_event_id)
            self.project_rights.refresh(tick)
        if (self.p["population_mode"] == "stable"
                and local
                and (self.engine_semantics_version < 15 or int(agent["age"]) >= 18)):
            if self.engine_semantics_version >= 15:
                low, high = int(self.p["arrival_delay_min"]), int(self.p["arrival_delay_max"])
                delay = low + int(self._draw(tick, agent_id, "replacement_delay") * (high - low + 1))
            else:
                delay = self.prng.randint(self.p["arrival_delay_min"], self.p["arrival_delay_max"])
            source = (stable_key("replacement", tick, person_key(self.store, agent_id))
                      if self.engine_semantics_version >= 16 else None)
            self.schedule_arrival(tick, tick + delay, source_key=source)

    def _estate_repayment_account(self, agent_id: int, bankrow) -> Optional[int]:
        """Return the deceased's primary wallet when it settles the bank's currency."""
        acct = self.ledger.agent_checking_id(agent_id)
        if acct is None or bankrow is None:
            return None
        account_currency = str(self.store.scalar(
            "SELECT currency_code FROM accounts WHERE id=?", (acct,), default="USD") or "USD")
        if account_currency != str(bankrow["currency_code"] or "USD"):
            return None
        return acct

    def _find_heir(self, agent_id: int) -> Optional[int]:
        rows = self.store.query(
            "SELECT CASE WHEN t.agent_a=? THEN t.agent_b ELSE t.agent_a END AS other, t.weight "
            "FROM social_ties t WHERE (t.agent_a=? OR t.agent_b=?) ORDER BY t.weight DESC"
            + (",other ASC" if self.engine_semantics_version >= 19 else ""),
            (agent_id, agent_id, agent_id))
        for r in rows:
            other = int(r["other"])
            if self.engine_semantics_version >= 19 and other == agent_id:
                continue
            alive = self.store.scalar("SELECT alive FROM agents WHERE id=?", (other,))
            if alive:
                return other
        return None

    def _transfer_shares_on_death(self, tick: int, agent_id: int, heir_id: Optional[int]) -> None:
        if self.engine_semantics_version >= 20:
            self.business_control.distribute_shares(tick, agent_id, [(heir_id, 1)])
            return
        holdings = self.store.query(
            "SELECT * FROM shares WHERE holder_type='agent' AND holder_id=?", (agent_id,))
        for h in holdings:
            firm_id = int(h["firm_id"])
            qty = int(h["qty"])
            if heir_id:
                self.store.execute("DELETE FROM shares WHERE id=?", (h["id"],))
                existing = self.store.query_one(
                    "SELECT id, qty FROM shares WHERE firm_id=? AND holder_type='agent' AND holder_id=?",
                    (firm_id, heir_id))
                if existing:
                    self.store.update("shares", int(existing["id"]), qty=int(existing["qty"]) + qty)
                else:
                    self.store.insert("shares", firm_id=firm_id, holder_type="agent",
                                      holder_id=heir_id, qty=qty)
            else:
                self.store.execute("DELETE FROM shares WHERE id=?", (h["id"],))
                # Sole-proprietor firm with no successor winds down.
                firm = self.store.query_one("SELECT * FROM firms WHERE id=?", (firm_id,))
                if firm and firm["founder_agent_id"] == agent_id and firm["status"] != "bankrupt":
                    self.firms.bankrupt_firm(tick, firm_id, reason="founder_death_no_heir")

    # ── arrivals (scheduling only; world layer spawns via persona library) ────
    def schedule_arrival(self, tick: int, due_tick: int, *, source_key: str | None = None) -> int:
        payload = {"due_tick": due_tick}
        if self.engine_semantics_version >= 16:
            group = source_key or stable_key("scheduled_arrival", tick, due_tick)
            ordinal = int(self.store.scalar(
                "SELECT COUNT(*) FROM events WHERE kind='arrival_scheduled' "
                "AND json_extract(payload_json,'$.random_group')=?", (group,), default=0))
            payload.update(random_group=group, random_key=stable_key("arrival", group, ordinal))
        return self.store.log_event(tick, "arrival_scheduled", payload,
                                    phase="NIGHT_CLOSE", importance=0.5)

    def pending_arrivals(self, tick: int) -> list[int]:
        """Scheduled arrivals now due and not yet spawned."""
        rows = self.store.query(
            "SELECT e.id AS id, e.payload_json AS payload FROM events e "
            "WHERE e.kind='arrival_scheduled' "
            "AND e.id NOT IN (SELECT CAST(json_extract(payload_json,'$.schedule_event_id') AS INTEGER) "
            "                 FROM events WHERE kind IN ('arrival','arrival_cancelled')) "
            "ORDER BY e.id")
        due = []
        import json as _json
        for r in rows:
            payload = _json.loads(r["payload"]) if r["payload"] else {}
            if int(payload.get("due_tick", 0)) <= tick:
                due.append(int(r["id"]))
        return due
