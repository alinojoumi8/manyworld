"""Firms: founding, production, goods market, payroll, and bankruptcy waterfall.

A firm converts labour + commodity inputs into inventory each tick, posts a price,
sells to budget-constrained households, pays wages, and can go bankrupt with a
creditor waterfall. A global commodity index feeds every firm's input cost — this
is the variable the oil shock moves (PRD R9 / TECH-SPEC §9).
"""
from __future__ import annotations

import json
from contextlib import nullcontext
from collections.abc import Mapping
from typing import Optional

from .ledger import Ledger, Leg, SYS_COMMODITY, SYS_GOV
from .store import Store, load_json
from .semantics import FIRM_FINANCE_SEMANTICS_VERSION
from .firm_finance import cancel_open_ipo_books

DEFAULT_PRODUCT = {
    "product": "goods",
    "unit_price_cents": 500,
    "base_input_cost_cents": 180,
    "output_per_worker": 6,
}

BUSINESS_IDEA_FIELDS = ("mission", "customer_problem", "offering")
BUSINESS_IDEA_MAX_LENGTHS = {
    "mission": 240,
    "customer_problem": 240,
    "offering": 160,
}


def normalize_business_idea(value: object) -> dict[str, str]:
    """Validate and canonicalize the economic narrative attached to a firm."""
    if not isinstance(value, Mapping):
        raise ValueError("business_idea must be an object")
    supplied = set(value)
    expected = set(BUSINESS_IDEA_FIELDS)
    missing = sorted(expected - supplied)
    extras = sorted(supplied - expected)
    if missing:
        raise ValueError(f"business_idea is missing fields: {missing}")
    if extras:
        raise ValueError(f"business_idea has unexpected fields: {extras}")
    idea: dict[str, str] = {}
    for field in BUSINESS_IDEA_FIELDS:
        raw = value[field]
        if not isinstance(raw, str):
            raise ValueError(f"business_idea.{field} must be text")
        text = " ".join(raw.split())
        if not text:
            raise ValueError(f"business_idea.{field} is required")
        maximum = BUSINESS_IDEA_MAX_LENGTHS[field]
        if len(text) > maximum:
            raise ValueError(
                f"business_idea.{field} must be at most {maximum} characters")
        idea[field] = text
    return idea


class Firms:
    def __init__(
        self,
        store: Store,
        ledger: Ledger,
        *,
        engine_semantics_version: int = 1,
        city_enabled: bool = False,
    ):
        self.store = store
        self.ledger = ledger
        self.engine_semantics_version = int(engine_semantics_version)
        self.inventory_audit = None  # optional scientific observer, bound by runtime
        self.city_enabled = bool(
            city_enabled and self.engine_semantics_version >= 12)

    # ── queries ──────────────────────────────────────────────────────────────
    def get(self, firm_id: int):
        return self.store.query_one("SELECT * FROM firms WHERE id=?", (firm_id,))

    def product(self, firm) -> dict:
        p = load_json(firm["product_json"], {}) or {}
        return {**DEFAULT_PRODUCT, **p}

    def commodity_index(self) -> float:
        v = self.store.metric_latest("commodity_index", 1.0)
        return v if v else 1.0

    def active_employees(self, firm_id: int) -> list:
        return self.store.query(
            "SELECT e.* FROM employments e JOIN agents a ON a.id=e.agent_id "
            "WHERE e.firm_id=? AND e.status='active' AND a.alive=1 AND a.health<>'critical'",
            (firm_id,))

    def productive_employees(self, firm_id: int, tick: int) -> list:
        """Return employees physically present at work under Semantics 12."""
        if not self.city_enabled:
            return self.active_employees(firm_id)
        return self.store.query(
            "SELECT e.* FROM employments e "
            "JOIN agents a ON a.id=e.agent_id "
            "JOIN effective_presence ep ON ep.agent_id=e.agent_id "
            "AND ep.tick=? AND ep.slot='business' "
            "JOIN places p ON p.id=ep.place_id "
            "AND p.kind='firm_workplace' AND p.owner_type='firm' "
            "AND p.owner_id=e.firm_id AND p.active=1 "
            "WHERE e.firm_id=? AND e.status='active' AND a.alive=1 "
            "AND a.health<>'critical' ORDER BY e.id",
            (int(tick), int(firm_id)),
        )

    def founder_present(self, founder_agent_id: int, firm_id: int, tick: int) -> bool:
        if not self.city_enabled:
            return True
        return self.store.query_one(
            "SELECT 1 FROM effective_presence ep JOIN places p ON p.id=ep.place_id "
            "WHERE ep.agent_id=? AND ep.tick=? AND ep.slot='business' "
            "AND p.kind='firm_workplace' AND p.owner_type='firm' "
            "AND p.owner_id=? AND p.active=1 LIMIT 1",
            (int(founder_agent_id), int(tick), int(firm_id)),
        ) is not None

    # ── founding (via law firm, PRD R3) ──────────────────────────────────────
    def found_firm(self, tick: int, founder_agent_id: int, name: str, sector: str,
                   product: Optional[dict] = None, opening_capital_cents: int = 0,
                   shares: int = 1000,
                   business_idea: Optional[dict] = None) -> int:
        founder = self.store.query_one(
            "SELECT region_id, checking_account_id FROM agents WHERE id=?", (founder_agent_id,))
        region_id = int(founder["region_id"]) if founder and founder["region_id"] is not None else None
        currency = "USD"
        bank_id = None
        if founder and founder["checking_account_id"] is not None:
            source = self.store.query_one(
                "SELECT currency_code,bank_id FROM accounts WHERE id=?", (founder["checking_account_id"],))
            if source:
                currency = str(source["currency_code"] or "USD")
                bank_id = int(source["bank_id"]) if source["bank_id"] is not None else None
        acct_id = self.ledger.create_account(
            "firm", None, "checking", bank_id=bank_id, label=f"firm:{name}", currency_code=currency)
        stored_product = dict(product or DEFAULT_PRODUCT)
        firm_id = self.store.insert(
            "firms", name=name, sector=sector, founder_agent_id=founder_agent_id,
            status="private", product_json=json.dumps(stored_product),
            account_id=acct_id, founded_tick=tick, shares_outstanding=shares, inventory=0,
            region_id=region_id, currency_code=currency)
        self.store.execute("UPDATE accounts SET owner_id=? WHERE id=?", (firm_id, acct_id))
        # Founder capitalises the firm from personal funds.
        opening_transaction = None
        if opening_capital_cents > 0:
            founder_acct = self.ledger.agent_checking_id(founder_agent_id)
            if founder_acct and self.ledger.balance(founder_acct) >= opening_capital_cents:
                opening_transaction = self.ledger.transfer(tick, founder_acct, acct_id, opening_capital_cents,
                                     kind="equity_investment", memo=f"found {name}")
        self.store.insert("shares", firm_id=firm_id, holder_type="agent",
                          holder_id=founder_agent_id, qty=shares)
        if self.engine_semantics_version >= 20:
            self.store.insert("share_movements", tick=tick, firm_id=firm_id,
                from_holder_type=None, from_holder_id=None, to_holder_type="agent",
                to_holder_id=founder_agent_id, qty=shares, movement_type="founder_issuance",
                reference_type="firm", reference_id=firm_id,
                amount_cents=opening_capital_cents if opening_transaction is not None and self.engine_semantics_version >= FIRM_FINANCE_SEMANTICS_VERSION else 0,
                **({"transaction_id": opening_transaction} if self.engine_semantics_version >= FIRM_FINANCE_SEMANTICS_VERSION else {}))
        event_payload = {
            "firm_id": firm_id, "name": name, "sector": sector,
            "founder_agent_id": founder_agent_id}
        if business_idea is not None:
            event_payload["business_idea"] = normalize_business_idea(business_idea)
            event_payload["opening_capital_cents"] = int(opening_capital_cents)
        self.store.log_event(tick, "company_founded", event_payload, phase="EXECUTION",
            subject_type="firm", subject_id=firm_id, importance=2.5)
        return firm_id

    def set_price(self, tick: int, firm_id: int, price_cents: int) -> None:
        firm = self.get(firm_id)
        prod = self.product(firm)
        old = prod["unit_price_cents"]
        prod["unit_price_cents"] = max(1, int(price_cents))
        self.store.update("firms", firm_id, product_json=json.dumps(prod))
        self._invalidate_firm_cache(firm_id)
        self.store.log_event(tick, "price_set", {
            "firm_id": firm_id, "product": prod["product"],
            "old_cents": old, "new_cents": prod["unit_price_cents"]}, phase="EXECUTION")

    # ── production (NIGHT_CLOSE) ──────────────────────────────────────────────
    def produce(self, tick: int) -> None:
        if self.engine_semantics_version >= 18 or self.city_enabled:
            for firm in self.store.query("SELECT * FROM firms WHERE status IN ('private','listed')"):
                self._produce_one(tick, firm)
            return
        firms = self.store.query_tuples(
            "SELECT f.id, f.founder_agent_id, f.product_json, f.account_id, "
            "f.inventory, f.currency_code, COALESCE(a.balance_cents, 0) "
            "FROM firms f LEFT JOIN accounts a ON a.id=f.account_id "
            "WHERE f.status IN ('private','listed') ORDER BY f.id"
        )
        if not firms:
            return
        worker_counts = {
            int(fid): int(cnt)
            for fid, cnt in self.store.query_tuples(
                "SELECT e.firm_id, COUNT(*) FROM employments e "
                "JOIN agents a ON a.id=e.agent_id "
                "WHERE e.status='active' AND a.alive=1 AND a.health<>'critical' "
                "GROUP BY e.firm_id"
            )
        }
        founder_ids = sorted({int(row[1]) for row in firms if row[1] is not None and worker_counts.get(int(row[0]), 0) == 0})
        founder_ok: set[int] = set()
        if founder_ids:
            marks = ",".join("?" for _ in founder_ids)
            founder_ok = {
                int(aid)
                for (aid,) in self.store.query_tuples(
                    f"SELECT id FROM agents WHERE id IN ({marks}) AND alive=1 AND health<>'critical'",
                    founder_ids,
                )
            }
        comm_idx = self.commodity_index()
        comm_acct_by_cur: dict[str, int] = {}
        ledger_batch: list[tuple[str, list[Leg], str]] = []
        inv_updates: list[tuple[int, int]] = []
        event_payloads: list[tuple[int, int, int]] = []
        for fid_r, founder_r, prod_json, acct_r, inv_r, cur_r, cash_r in firms:
            firm_id = int(fid_r)
            raw_prod = load_json(prod_json, {}) or {}
            prod = {**DEFAULT_PRODUCT, **raw_prod}
            workers = worker_counts.get(firm_id, 0)
            if workers == 0 and founder_r is not None and int(founder_r) in founder_ok:
                workers = 1
            if workers == 0:
                continue
            unit_cost = max(1, int(prod["base_input_cost_cents"] * comm_idx))
            desired = workers * int(prod["output_per_worker"])
            acct = int(acct_r)
            cash = int(cash_r)
            affordable = cash // unit_cost if unit_cost > 0 else desired
            produced = max(0, min(desired, affordable))
            if produced <= 0:
                continue
            currency = str(cur_r or "USD")
            comm_acct = comm_acct_by_cur.get(currency)
            if comm_acct is None:
                comm_acct = self.ledger.system_account(SYS_COMMODITY, currency_code=currency)
                comm_acct_by_cur[currency] = comm_acct
            ledger_batch.append((
                "production_input",
                [
                    Leg(acct, -produced * unit_cost, "input cost"),
                    Leg(comm_acct, produced * unit_cost, "commodity purchase"),
                ],
                f"firm {firm_id} produce {produced}",
            ))
            inv_updates.append((int(inv_r) + produced, firm_id))
            event_payloads.append((firm_id, produced, unit_cost))
        if not ledger_batch:
            return
        self.ledger.post_batch(tick, ledger_batch)
        self.store.executemany(
            "UPDATE firms SET inventory=? WHERE id=?",
            inv_updates,
        )
        self._invalidate_firm_cache()
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).isoformat()
        override = getattr(self.store, "_event_phase_override", None)
        phase = override if override is not None else "NIGHT_CLOSE"
        self.store.log_events_many([
            (
                tick, phase, "production", None, None, 1.0,
                json.dumps({"firm_id": fid, "units": produced, "unit_cost_cents": unit_cost}),
                now,
            )
            for fid, produced, unit_cost in event_payloads
        ])

    def _produce_one(self, tick: int, firm) -> None:
        if self.engine_semantics_version >= 18:
            return self.daily_time.produce(tick, firm)
        firm_id = int(firm["id"])
        prod = self.product(firm)
        workers = len(self.productive_employees(firm_id, tick))
        if workers == 0 and firm["founder_agent_id"]:
            fa = self.store.query_one("SELECT alive, health FROM agents WHERE id=?",
                                      (firm["founder_agent_id"],))
            if (fa and fa["alive"] and fa["health"] != "critical"
                    and self.founder_present(
                        int(firm["founder_agent_id"]), firm_id, tick)):
                workers = 1  # owner-operator
        if workers == 0:
            return
        unit_cost = max(1, int(prod["base_input_cost_cents"] * self.commodity_index()))
        desired = workers * int(prod["output_per_worker"])
        acct = int(firm["account_id"])
        cash = self.ledger.balance(acct)
        affordable = cash // unit_cost if unit_cost > 0 else desired
        produced = max(0, min(desired, affordable))
        if produced <= 0:
            return
        currency = str(firm["currency_code"] or "USD")
        commodity_acct = self.ledger.system_account(SYS_COMMODITY, currency_code=currency)
        self.ledger.post(tick, "production_input", [
            Leg(acct, -produced * unit_cost, "input cost"),
            Leg(commodity_acct, produced * unit_cost, "commodity purchase"),
        ], memo=f"firm {firm_id} produce {produced}")
        self.store.update("firms", firm_id, inventory=int(firm["inventory"]) + produced)
        self._invalidate_firm_cache(firm_id)
        self.store.log_event(tick, "production", {
            "firm_id": firm_id, "units": produced, "unit_cost_cents": unit_cost}, phase="NIGHT_CLOSE")

    def firm_batch_cache(self):
        """Cache firm rows and parsed products across one EXECUTION batch."""
        from contextlib import contextmanager

        @contextmanager
        def _ctx():
            cache: dict[int, tuple[dict, dict]] = {}
            for row in self.store.query("SELECT * FROM firms"):
                fdict = dict(row)
                cache[int(fdict["id"])] = (
                    fdict,
                    {**DEFAULT_PRODUCT, **(load_json(fdict["product_json"], {}) or {})},
                )
            prev = getattr(self, "_firm_batch_cache", None)
            prev_gen = getattr(self, "_firm_batch_cache_gen", None)
            self._firm_batch_cache = cache
            self._firm_batch_cache_gen = (
                int(getattr(self.store, "_rollback_generation", 0)),
                int(getattr(self.store, "_firms_write_gen", 0)),
            )
            try:
                yield
            finally:
                self._firm_batch_cache = prev
                self._firm_batch_cache_gen = prev_gen

        return _ctx()

    def _invalidate_firm_cache(self, firm_id: Optional[int] = None) -> None:
        cache = getattr(self, "_firm_batch_cache", None)
        if cache is None:
            return
        if firm_id is None:
            cache.clear()
        else:
            cache.pop(int(firm_id), None)

    # ── goods purchase (settles instantly) ───────────────────────────────────
    def buy_goods(self, tick: int, buyer_agent_id: int, firm_id: int, qty: int) -> dict:
        cache = getattr(self, "_firm_batch_cache", None)
        if cache is not None:
            cur_gen = (
                int(getattr(self.store, "_rollback_generation", 0)),
                int(getattr(self.store, "_firms_write_gen", 0)),
            )
            if getattr(self, "_firm_batch_cache_gen", None) != cur_gen:
                cache.clear()
                self._firm_batch_cache_gen = cur_gen
        cached_entry = cache.get(int(firm_id)) if cache is not None else None
        if cached_entry is not None:
            firm, prod = cached_entry
        else:
            firm_row = self.get(firm_id)
            if not firm_row:
                return {"ok": False, "reason": "firm unavailable"}
            firm = dict(firm_row)
            prod = self.product(firm)
            if cache is not None:
                cache[int(firm_id)] = (firm, prod)
        network = getattr(self, "production_network", None)
        registered = network is not None and network.site(firm_id) is not None
        if (not firm or firm["status"] == "bankrupt"
                or (registered and firm["status"] not in ("private","listed"))):
            return {"ok": False, "reason": "firm unavailable"}
        price = int(prod["unit_price_cents"])
        stock = int(firm["inventory"])
        qty = min(qty, stock)
        if qty <= 0:
            return {"ok": False, "reason": "out of stock"}
        buyer_acct = self.ledger.agent_checking_id(buyer_agent_id)
        if buyer_acct is None:
            return {"ok": False, "reason": "no account"}
        acct_row = self.store.query_one(
            "SELECT balance_cents, currency_code FROM accounts WHERE id=?",
            (buyer_acct,),
        )
        if acct_row is None:
            return {"ok": False, "reason": "no account"}
        buyer_currency = acct_row["currency_code"]
        if str(buyer_currency or "USD") != str(firm["currency_code"] or "USD"):
            return {"ok": False, "reason": "cross-border purchases require a trade shipment and FX"}
        affordable = int(acct_row["balance_cents"]) // price if price > 0 else qty
        qty = min(qty, affordable)
        if qty <= 0:
            return {"ok": False, "reason": "insufficient funds"}
        total = qty * price
        with self.store.savepoint("network_retail") if registered else nullcontext():
            txn_id = self.ledger.transfer(tick, buyer_acct, int(firm["account_id"]), total,
                                          kind="goods_purchase", memo=f"buy {qty} {prod['product']}")
            new_stock = stock - qty
            self.store.update("firms", firm_id, inventory=new_stock)
            if cache is not None and int(firm_id) in cache:
                cache[int(firm_id)][0]["inventory"] = new_stock
                self._firm_batch_cache_gen = (
                    int(getattr(self.store, "_rollback_generation", 0)),
                    int(getattr(self.store, "_firms_write_gen", 0)),
                )
            self.store.log_event(tick, "goods_sale", {
                "firm_id": firm_id, "buyer_id": buyer_agent_id, "qty": qty,
                "unit_price_cents": price, "total_cents": total}, phase="MARKET")
            if registered:
                network.retail_receipt(tick, firm, buyer_agent_id, buyer_acct, qty, price, txn_id)
        return {"ok": True, "qty": qty, "total_cents": total, "unit_price_cents": price}

    # ── payroll (NIGHT_CLOSE on paydays) ─────────────────────────────────────
    def process_payroll(self, tick: int) -> None:
        if self.engine_semantics_version >= 18:
            return self.earned_wages.process_due(tick)
        due = self.store.query_tuples(
            "SELECT id, firm_id, agent_id, wage_cents, pay_interval_ticks "
            "FROM employments WHERE status='active' AND next_pay_tick <= ? "
            "ORDER BY id",
            (tick,),
        )
        if not due:
            return
        firm_ids = sorted({int(row[1]) for row in due})
        agent_ids = sorted({int(row[2]) for row in due})
        firms_by_id: dict[int, tuple[str, int, str, int]] = {}
        for start in range(0, len(firm_ids), 500):
            chunk = firm_ids[start:start + 500]
            marks = ",".join("?" for _ in chunk)
            for fid, status, acct_id, currency, bal in self.store.query_tuples(
                "SELECT f.id, f.status, f.account_id, f.currency_code, COALESCE(a.balance_cents, 0) "
                f"FROM firms f LEFT JOIN accounts a ON a.id=f.account_id WHERE f.id IN ({marks})",
                chunk,
            ):
                firms_by_id[int(fid)] = (str(status), int(acct_id), str(currency or "USD"), int(bal))
        agents_by_id: dict[int, tuple[int, str, Optional[int]]] = {}
        for start in range(0, len(agent_ids), 500):
            chunk = agent_ids[start:start + 500]
            marks = ",".join("?" for _ in chunk)
            for aid, alive, health, chk_id in self.store.query_tuples(
                f"SELECT id, alive, health, checking_account_id FROM agents WHERE id IN ({marks})",
                chunk,
            ):
                agents_by_id[int(aid)] = (int(alive), str(health), int(chk_id) if chk_id is not None else None)

        firm_cash: dict[int, int] = {fid: info[3] for fid, info in firms_by_id.items()}
        tax_bps = int(self.store.metric_latest("tax_rate_bps", 0.0))
        gov_by_currency: dict[str, int] = {}
        distressed: set[int] = set()
        ledger_batch: list[tuple[str, list[Leg], str]] = []
        end_emp_updates: list[tuple[int, int]] = []
        next_pay_updates: list[tuple[int, int]] = []
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).isoformat()
        override = getattr(self.store, "_event_phase_override", None)
        phase = override if override is not None else "NIGHT_CLOSE"
        event_rows: list[tuple] = []

        for emp_id_r, firm_id_r, agent_id_r, wage_r, interval_r in due:
            emp_id = int(emp_id_r)
            firm_id = int(firm_id_r)
            agent_id = int(agent_id_r)
            firm_info = firms_by_id.get(firm_id)
            if firm_info is None or firm_info[0] == "bankrupt":
                continue
            ag = agents_by_id.get(agent_id)
            interval = int(interval_r)
            if ag is None or not ag[0]:
                end_emp_updates.append((tick, emp_id))
                continue
            if ag[1] == "sick":
                # Sick agents skip labour that period → lost wages (PRD R11).
                next_pay_updates.append((tick + interval, emp_id))
                event_rows.append((
                    tick, phase, "wage_skipped_illness", None, None, 1.0,
                    json.dumps({"agent_id": agent_id, "firm_id": firm_id}), now,
                ))
                continue
            wage = int(wage_r)
            firm_acct = firm_info[1]
            emp_acct = ag[2]
            if emp_acct is None:
                continue
            if firm_cash.get(firm_id, 0) >= wage:
                firm_cash[firm_id] -= wage
                tax = (wage * tax_bps) // 10000 if tax_bps > 0 else 0
                legs = [Leg(firm_acct, -wage, "gross wages"),
                        Leg(emp_acct, wage - tax, "net wages")]
                if tax > 0:
                    currency = firm_info[2]
                    gov = gov_by_currency.get(currency)
                    if gov is None:
                        gov = self.ledger.system_account(SYS_GOV, currency_code=currency)
                        gov_by_currency[currency] = gov
                    legs.append(Leg(gov, tax, "income tax"))
                ledger_batch.append(("wage", legs, f"wages firm {firm_id}"))
                next_pay_updates.append((tick + interval, emp_id))
                event_rows.append((
                    tick, phase, "wage_paid", None, None, 1.0,
                    json.dumps({
                        "firm_id": firm_id, "agent_id": agent_id,
                        "wage_cents": wage, "tax_cents": tax, "net_cents": wage - tax,
                    }),
                    now,
                ))
            else:
                distressed.add(firm_id)
                next_pay_updates.append((tick + interval, emp_id))
                event_rows.append((
                    tick, phase, "wage_missed", None, None, 1.5,
                    json.dumps({
                        "firm_id": firm_id, "agent_id": agent_id,
                        "employment_id": emp_id, "wage_cents": wage,
                    }),
                    now,
                ))

        if ledger_batch:
            self.ledger.post_batch(tick, ledger_batch)
        if end_emp_updates:
            self.store.executemany(
                "UPDATE employments SET status='ended', end_tick=? WHERE id=?",
                end_emp_updates,
            )
        if next_pay_updates:
            self.store.executemany(
                "UPDATE employments SET next_pay_tick=? WHERE id=?",
                next_pay_updates,
            )
        if event_rows:
            self.store.log_events_many(event_rows)
        for firm_id in distressed:
            self._maybe_bankrupt(tick, firm_id)

    def _maybe_bankrupt(self, tick: int, firm_id: int) -> None:
        firm = self.get(firm_id)
        if not firm or firm["status"] == "bankrupt":
            return
        cash = self.ledger.balance(int(firm["account_id"]))
        debt = int(self.store.scalar(
            "SELECT COALESCE(SUM(outstanding_cents),0) FROM loans "
            "WHERE borrower_type='firm' AND borrower_id=? AND status='active'", (firm_id,), default=0))
        # Bankrupt if it cannot meet a full payroll cycle and is deeply cash-negative vs debt.
        payroll = int(self.store.scalar(
            "SELECT COALESCE(SUM(wage_cents),0) FROM employments WHERE firm_id=? AND status='active'",
            (firm_id,), default=0))
        if cash < payroll and (cash < payroll // 2) and (debt > 0 or payroll > 0):
            self.bankrupt_firm(tick, firm_id, reason="insolvency")

    def bankrupt_firm(self, tick: int, firm_id: int, reason: str = "insolvency") -> None:
        if self.engine_semantics_version >= 18:
            with self.store.savepoint("firm_resolution_with_wages"):
                return self._bankrupt_firm(tick, firm_id, reason)
        return self._bankrupt_firm(tick, firm_id, reason)

    def _bankrupt_firm(self, tick: int, firm_id: int, reason: str) -> None:
        """Creditor waterfall: remaining cash pays down bank loans; employees are
        terminated; shares are wiped; the firm delists (PRD R3)."""
        firm = self.get(firm_id)
        if not firm or firm["status"] == "bankrupt":
            return
        if getattr(self, "urban", None):
            self.urban.close_firm(tick, firm_id)
        firm_acct = int(firm["account_id"])
        loans = self.store.query(
            "SELECT * FROM loans WHERE borrower_type='firm' AND borrower_id=? AND status='active' "
            "ORDER BY id", (firm_id,))
        for loan in loans:
            bank = getattr(self, "bank", None)
            if bank is not None and bank.funding_policy is not None:
                bank._default_loan(tick, loan, bankruptcy=True)
                continue
            cash = self.ledger.balance(firm_acct)
            if cash <= 0:
                break
            pay = min(cash, int(loan["outstanding_cents"]))
            bank = self.store.query_one("SELECT reserve_account_id FROM banks WHERE id=?", (loan["bank_id"],))
            if pay > 0 and bank:
                self.ledger.transfer(tick, firm_acct, int(bank["reserve_account_id"]), pay,
                                     kind="bankruptcy_recovery", memo=f"waterfall firm {firm_id}")
                self.store.update("loans", int(loan["id"]),
                                  outstanding_cents=int(loan["outstanding_cents"]) - pay,
                                  status="default")
        # Terminate employment.
        self.store.execute(
            "UPDATE employments SET status='ended', end_tick=? WHERE firm_id=? AND status='active'",
            (tick, firm_id))
        if getattr(self, "bank", None) is not None and self.bank.funding_policy is not None:
            # Staff bank affiliation uses the same numeric employer_id namespace.
            # A firm's bankruptcy must not dismiss a different institution's officer.
            self.store.execute("UPDATE agents SET employer_id=NULL WHERE employer_id=? "
                               "AND COALESCE(role,'')<>'credit_officer'", (firm_id,))
        else:
            self.store.execute("UPDATE agents SET employer_id=NULL WHERE employer_id=?", (firm_id,))
        # Wipe equity / delist.
        self.store.execute("DELETE FROM shares WHERE firm_id=?", (firm_id,))
        self.store.execute(
            "UPDATE orders SET status='cancelled' WHERE firm_id=? AND status IN ('open','partial')",
            (firm_id,))
        if self.engine_semantics_version >= FIRM_FINANCE_SEMANTICS_VERSION:
            cancel_open_ipo_books(self.store, firm_id, tick)
        self.store.update("firms", firm_id, status="bankrupt", bankrupt_tick=tick,
                          shares_outstanding=0)
        self._invalidate_firm_cache(firm_id)
        if self.engine_semantics_version >= 18:
            # After senior bank recovery, remaining cash can satisfy wages.
            if self.engine_semantics_version >= 20:
                self.earned_wages.e.wage_awards.process_due(tick, firm_id=firm_id)
            for claim in self.store.query("SELECT id FROM wage_claims WHERE firm_id=? AND closed_tick IS NULL ORDER BY id", (firm_id,)):
                self.earned_wages.settle(tick, claim["id"])
            if self.engine_semantics_version >= 20:
                self.earned_wages.e.legal_awards.collect_firm_cash_awards(tick, firm_id)
            self.earned_wages.write_off_firm(tick, firm_id)
            for claim in self.store.query("SELECT id FROM wage_claims WHERE firm_id=? AND closed_tick IS NULL ORDER BY id", (firm_id,)):
                self.earned_wages._close_paid_exit(tick, claim["id"])
        self.store.log_event(tick, "bankruptcy", {
            "firm_id": firm_id, "name": firm["name"], "reason": reason},
            phase="NIGHT_CLOSE", subject_type="firm", subject_id=firm_id, importance=4.0)

    # ── IPO / listing (R4) ───────────────────────────────────────────────────
    def list_firm(self, tick: int, firm_id: int, ipo_price_cents: Optional[int],
                  float_shares: int, *, legacy_reference_price: bool = False) -> None:
        """Bootstrap a listing without inventing a modern market price.

        `legacy_reference_price` exists solely for exact replay of semantics 1-5
        genesis runs.  Semantics 6+ listings either begin without a price or use
        :meth:`close_ipo`, whose clearing price comes from agent-authored bids.
        """
        firm = self.get(firm_id)
        if not firm or firm["status"] != "private":
            return
        self.store.update("firms", firm_id, status="listed", listed_tick=tick)
        self._invalidate_firm_cache(firm_id)
        if legacy_reference_price:
            if ipo_price_cents is None or int(ipo_price_cents) <= 0:
                raise ValueError("legacy listing requires a positive reference price")
            self.store.record_metric(tick, f"stock:{firm_id}", int(ipo_price_cents))
            self.store.log_event(tick, "ipo", {
                "firm_id": firm_id, "name": firm["name"],
                "ipo_price_cents": int(ipo_price_cents),
                "float_shares": float_shares}, phase="MARKET", subject_type="firm",
                subject_id=firm_id, importance=3.0)
            return
        self.store.log_event(tick, "bootstrap_listing", {
            "firm_id": firm_id, "name": firm["name"], "float_shares": float_shares,
            "reference_price_cents": None,
        }, phase="MARKET", subject_type="firm", subject_id=firm_id, importance=2.0)

    def ipo_qualification(self, tick: int, firm_id: int) -> dict:
        """Return deterministic qualification facts, not a discretionary price."""
        firm = self.get(firm_id)
        if not firm:
            return {"qualified": False, "reasons": ["firm missing"]}
        age = max(0, int(tick) - int(firm["founded_tick"] or 0))
        employees = int(self.store.scalar(
            "SELECT COUNT(*) FROM employments WHERE firm_id=? AND status='active'",
            (firm_id,), default=0))
        sales = int(self.store.scalar(
            "SELECT COUNT(*) FROM events WHERE kind='goods_sale' "
            "AND json_extract(payload_json,'$.firm_id')=?", (firm_id,), default=0))
        cash = self.ledger.balance(int(firm["account_id"])) if firm["account_id"] else 0
        reasons: list[str] = []
        if firm["status"] != "private":
            reasons.append("firm must be private")
        if age < 30:
            reasons.append("firm needs 30 ticks of operating history")
        if not (employees >= 2 or sales >= 3 or cash >= 100_000):
            reasons.append("firm needs scale: 2 employees, 3 sales, or 100000 cents cash")
        if int(firm["shares_outstanding"] or 0) <= 0:
            reasons.append("firm has no outstanding equity")
        active = self.store.query_one(
            "SELECT id FROM ipo_offerings WHERE firm_id=? AND status='building'", (firm_id,))
        if active:
            reasons.append("firm already has an active offering")
        return {
            "qualified": not reasons, "reasons": reasons, "firm_age_ticks": age,
            "employees": employees, "sales": sales, "cash_cents": cash,
            "shares_outstanding": int(firm["shares_outstanding"] or 0),
        }

    def open_ipo(self, tick: int, actor_id: int, firm_id: int, shares_offered: int,
                 reserve_price_cents: int, minimum_subscription_bps: int = 5000) -> dict:
        qualification = self.ipo_qualification(tick, firm_id)
        if not qualification["qualified"]:
            return {"ok": False, "reason": "; ".join(qualification["reasons"])}
        firm = self.get(firm_id)
        offered = int(shares_offered)
        reserve = int(reserve_price_cents)
        outstanding = int(firm["shares_outstanding"])
        if offered <= 0 or offered > outstanding:
            return {"ok": False, "reason": "shares_offered must be between 1 and current shares outstanding"}
        if reserve <= 0:
            return {"ok": False, "reason": "reserve price must be positive and agent-authored"}
        minimum = int(minimum_subscription_bps)
        if minimum < 1 or minimum > 10_000:
            return {"ok": False, "reason": "minimum subscription must be 1..10000 bps"}
        offering_id = self.store.insert(
            "ipo_offerings", firm_id=firm_id, issuer_agent_id=actor_id,
            opened_tick=tick, shares_offered=offered, reserve_price_cents=reserve,
            minimum_subscription_bps=minimum, status="building")
        self.store.log_event(tick, "ipo_book_opened", {
            "offering_id": offering_id, "firm_id": firm_id, "issuer_agent_id": actor_id,
            "shares_offered": offered, "reserve_price_cents": reserve,
            "minimum_subscription_bps": minimum,
        }, phase="EXECUTION", subject_type="ipo_offering", subject_id=offering_id,
            importance=2.5)
        return {"ok": True, "offering_id": offering_id}

    def place_ipo_bid(self, tick: int, bidder_agent_id: int, offering_id: int,
                      qty: int, max_price_cents: int) -> dict:
        offering = self.store.query_one(
            "SELECT io.*,f.account_id AS firm_account_id,f.currency_code FROM ipo_offerings io "
            "JOIN firms f ON f.id=io.firm_id WHERE io.id=?", (offering_id,))
        if not offering or offering["status"] != "building":
            return {"ok": False, "reason": "IPO offering is not open"}
        if int(offering["issuer_agent_id"]) == int(bidder_agent_id):
            return {"ok": False, "reason": "issuer cannot bid in its own offering"}
        quantity = int(qty)
        limit = int(max_price_cents)
        if quantity <= 0 or limit < int(offering["reserve_price_cents"]):
            return {"ok": False, "reason": "positive quantity and a bid at or above reserve are required"}
        bidder_account = self.ledger.agent_checking_id(bidder_agent_id)
        if bidder_account is None:
            return {"ok": False, "reason": "bidder has no checking account"}
        account = self.store.query_one(
            "SELECT balance_cents,currency_code FROM accounts WHERE id=?", (bidder_account,))
        if (not account or str(account["currency_code"] or "USD")
                != str(offering["currency_code"] or "USD")):
            return {"ok": False, "reason": "IPO bid requires the issuer currency"}
        commitment = quantity * limit
        currency = str(offering["currency_code"] or "USD")
        existing_commitment = int(self.store.scalar(
            "SELECT COALESCE(SUM(ib.qty * ib.max_price_cents), 0) "
            "FROM ipo_bids ib JOIN ipo_offerings io ON io.id=ib.offering_id "
            "JOIN firms f ON f.id=io.firm_id "
            "WHERE ib.bidder_agent_id=? AND ib.status='open' "
            "AND io.status='building' AND COALESCE(f.currency_code,'USD')=?",
            (bidder_agent_id, currency), default=0))
        if int(account["balance_cents"]) < existing_commitment + commitment:
            return {"ok": False, "reason": "insufficient funds for bid commitment"}
        bid_id = self.store.insert(
            "ipo_bids", offering_id=offering_id, tick=tick,
            bidder_agent_id=bidder_agent_id, qty=quantity,
            max_price_cents=limit, status="open")
        self.store.log_event(tick, "ipo_bid_placed", {
            "bid_id": bid_id, "offering_id": offering_id,
            "bidder_agent_id": bidder_agent_id, "qty": quantity,
            "max_price_cents": limit,
        }, phase="EXECUTION", subject_type="ipo_offering", subject_id=offering_id,
            importance=1.2)
        return {"ok": True, "bid_id": bid_id}

    def cancel_ipo_bids(self, agent_id: int) -> None:
        """Release unfilled personal bid commitments; retain allocated shares."""
        self.store.execute("UPDATE ipo_bids SET status='cancelled' "
                           "WHERE bidder_agent_id=? AND status='open'", (agent_id,))

    def close_ipo(self, tick: int, actor_id: int, offering_id: int) -> dict:
        offering = self.store.query_one(
            "SELECT io.*,f.name AS firm_name,f.account_id AS firm_account_id,"
            "f.shares_outstanding,f.status AS firm_status FROM ipo_offerings io "
            "JOIN firms f ON f.id=io.firm_id WHERE io.id=?", (offering_id,))
        if not offering or offering["status"] != "building" or offering["firm_status"] != "private":
            return {"ok": False, "reason": "IPO offering is not closable"}
        bids = self.store.query(
            "SELECT * FROM ipo_bids WHERE offering_id=? AND status='open' "
            "ORDER BY max_price_cents DESC,tick,id", (offering_id,))
        if not bids:
            return {"ok": False, "reason": "book has no valid bids; no market price exists"}
        offered = int(offering["shares_offered"])
        reserve = int(offering["reserve_price_cents"])

        # Revalidate the book against current balances before discovering a
        # price.  Funds are conservatively reserved at each bid's limit in
        # price/time order, so cash spent after bid placement cannot leave an
        # unfunded high bid setting the marginal clearing price.
        available_by_agent: dict[int, int] = {}
        funded_qty_by_bid: dict[int, int] = {}
        for bid in bids:
            bidder_id = int(bid["bidder_agent_id"])
            if bidder_id not in available_by_agent:
                account_id = self.ledger.agent_checking_id(bidder_id)
                available_by_agent[bidder_id] = (
                    self.ledger.balance(account_id) if account_id is not None else 0)
            limit = int(bid["max_price_cents"])
            funded_qty = min(
                int(bid["qty"]), available_by_agent[bidder_id] // limit)
            funded_qty_by_bid[int(bid["id"])] = funded_qty
            available_by_agent[bidder_id] -= funded_qty * limit

        declared = 0
        marginal = reserve
        for bid in bids:
            funded_qty = funded_qty_by_bid[int(bid["id"])]
            if funded_qty <= 0:
                continue
            declared += funded_qty
            marginal = int(bid["max_price_cents"])
            if declared >= offered:
                break
        clearing = max(reserve, marginal if declared >= offered else reserve)

        # Pre-compute allocations from current balances.  No cash or shares move
        # until the minimum subscription is known to pass.
        remaining = offered
        allocations: list[tuple[object, int, int]] = []
        for bid in bids:
            if remaining <= 0:
                break
            if int(bid["max_price_cents"]) < clearing:
                continue
            allocated = min(funded_qty_by_bid[int(bid["id"])], remaining)
            if allocated <= 0:
                continue
            remaining -= allocated
            allocations.append((bid, allocated, allocated * clearing))
        sold = sum(item[1] for item in allocations)
        minimum_shares = (
            offered * int(offering["minimum_subscription_bps"]) + 9_999) // 10_000
        if sold < minimum_shares:
            return {"ok": False, "reason": "book does not meet minimum subscription"}

        firm_id = int(offering["firm_id"])
        firm_account = int(offering["firm_account_id"])
        proceeds = 0
        allocated_ids: set[int] = set()
        for bid, allocated, amount in allocations:
            bidder_id = int(bid["bidder_agent_id"])
            bidder_account = self.ledger.agent_checking_id(bidder_id)
            txn_id = self.ledger.transfer(
                tick, int(bidder_account), firm_account, amount, kind="ipo_subscription",
                memo=f"IPO offering {offering_id}, bid {int(bid['id'])}")
            self.store.execute(
                "INSERT INTO shares(firm_id,holder_type,holder_id,qty) VALUES(?, 'agent', ?, ?) "
                "ON CONFLICT(firm_id,holder_type,holder_id) DO UPDATE SET qty=qty+excluded.qty",
                (firm_id, bidder_id, allocated))
            self.store.insert(
                "share_movements", tick=tick, firm_id=firm_id,
                from_holder_type=None, from_holder_id=None,
                to_holder_type="agent", to_holder_id=bidder_id, qty=allocated,
                movement_type="ipo_primary_issuance", reference_type="ipo_bid",
                reference_id=int(bid["id"]), price_cents=clearing,
                amount_cents=amount, transaction_id=txn_id)
            self.store.update("ipo_bids", int(bid["id"]), status="allocated",
                              qty_allocated=allocated)
            allocated_ids.add(int(bid["id"]))
            proceeds += amount
        for bid in bids:
            if int(bid["id"]) not in allocated_ids:
                self.store.update("ipo_bids", int(bid["id"]), status="rejected")
        self.store.update(
            "firms", firm_id, status="listed", listed_tick=tick,
            shares_outstanding=int(offering["shares_outstanding"]) + sold)
        self._invalidate_firm_cache(firm_id)
        self.store.update(
            "ipo_offerings", offering_id, status="listed", closed_tick=tick,
            clearing_price_cents=clearing, shares_sold=sold, proceeds_cents=proceeds)
        # This is a discovered primary-market price: both the issuer reserve and
        # the marginal investor bid are persisted agent actions.
        self.store.record_metric(tick, f"stock:{firm_id}", clearing)
        self.store.log_event(tick, "ipo", {
            "offering_id": offering_id, "firm_id": firm_id,
            "issuer_agent_id": actor_id, "clearing_price_cents": clearing,
            "shares_offered": offered, "shares_sold": sold,
            "proceeds_cents": proceeds,
        }, phase="MARKET", subject_type="firm", subject_id=firm_id, importance=3.5)
        return {"ok": True, "firm_id": firm_id, "offering_id": offering_id,
                "clearing_price_cents": clearing, "shares_sold": sold,
                "proceeds_cents": proceeds}
