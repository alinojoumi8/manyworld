"""Opt-in physical production: local supplier purchases, recipes and paid capital.

The old system-input regime remains the default for every unregistered firm.
All material and machine stocks are derived from immutable receipts; only the
existing finished-goods inventory is mutable. Money always uses the ledger.
"""
from __future__ import annotations

from collections import defaultdict, deque
from heapq import heappop, heappush
import unicodedata

from .semantics import PRODUCTION_SEMANTICS_VERSION


class ProductionError(ValueError):
    """Invalid terms or a physical/cash reconciliation failure."""


def _integer(value, name, low, high=1_000_000_000):
    if type(value) is not int or not low <= value <= high:
        raise ProductionError(f"{name} must be an integer between {low} and {high}")
    return value


def _key(value, name):
    if not isinstance(value, str) or not value.strip() or len(value) > 96 or "\x00" in value:
        raise ProductionError(f"invalid {name}")
    return value


def _request_key(value):
    if isinstance(value,str):
        value = unicodedata.normalize("NFC",value)
    return _key(value,"request_key")


def _product_key(value, name):
    value = _key(value,name)
    if value != unicodedata.normalize("NFC",value):
        raise ProductionError(f"{name} must use Unicode NFC spelling")
    return value


class ProductionNetwork:
    def __init__(self, economy, config):
        self.e = economy
        self.store = economy.store
        self.ledger = economy.ledger
        self.enabled = economy.engine_semantics_version >= PRODUCTION_SEMANTICS_VERSION
        self.config = config if config is not None else {}
        if not isinstance(self.config, dict) or set(self.config) - {"sites"}:
            raise ProductionError("production_network must declare sites")
        self.specs = self.config.get("sites", [])
        if not isinstance(self.specs, list):
            raise ProductionError("production_network.sites must be a list")
        if self.specs and not self.enabled:
            raise ProductionError("production_network requires Semantics 23")

    def site(self, firm_id):
        if not self.enabled:
            return None
        return self.store.query_one("SELECT * FROM production_sites WHERE firm_id=?", (firm_id,))

    def initialize(self):
        if not self.enabled:
            return
        with self.store.savepoint("production_network_genesis"):
            self._initialize_declared()

    def _initialize_declared(self):
        # Registration is a declaration at genesis, not a mutable CEO action.
        seen = set()
        for spec in self.specs:
            if not isinstance(spec, dict) or set(spec) - {"firm_id", "resource_units", "recipe", "capital"}:
                raise ProductionError("invalid production site declaration")
            firm_id = _integer(spec.get("firm_id"), "firm_id", 1)
            if firm_id in seen:
                raise ProductionError("duplicate production firm")
            seen.add(firm_id)
            firm = self.e.firms.get(firm_id)
            if not firm or firm["status"] not in ("private", "listed") or firm["region_id"] is None:
                raise ProductionError("production site requires active local firm")
            if self.e.education.is_school_firm(firm_id):
                raise ProductionError("school labor cannot also produce goods")
            product = self.e.firms.product(firm)
            output = _product_key(product["product"], "output product")
            _integer(product["output_per_worker"], "output_per_worker", 1, 1_000_000)
            _integer(product["unit_price_cents"], "unit_price_cents", 1)
            if not self._account(firm):
                raise ProductionError("production firm requires its own settlement account")
            raw = spec.get("resource_units")
            recipe = spec.get("recipe")
            if (raw is None) == (recipe is None):
                raise ProductionError("declare either a finite raw reserve or a material recipe")
            inputs = {}
            if raw is not None:
                raw = _integer(raw, "resource_units", 0)
            else:
                if not isinstance(recipe, dict) or not recipe:
                    raise ProductionError("recipe must contain one or more material inputs")
                for key, units in recipe.items():
                    key = _product_key(key, "input product")
                    if key == output:
                        raise ProductionError("recipe may not consume its own output")
                    inputs[key] = _integer(units, "units_per_output", 1, 100_000)
            capital = spec.get("capital")
            machine_key = daily = lifetime = None
            if capital is not None:
                if not isinstance(capital, dict) or set(capital) != {"product_key", "daily_units", "lifetime_units"}:
                    raise ProductionError("capital requires product_key, daily_units and lifetime_units")
                machine_key = _product_key(capital["product_key"], "capital product")
                if machine_key == output or machine_key in inputs:
                    raise ProductionError("capital product must be distinct from recipe inputs and output")
                daily = _integer(capital["daily_units"], "machine_daily_units", 1, 1_000_000)
                lifetime = _integer(capital["lifetime_units"], "machine_lifetime_units", daily)
            self.store.insert("production_sites", firm_id=firm_id, product_key=output,
                              opening_inventory=_integer(firm["inventory"], "opening inventory", 0),
                              resource_units=raw, capital_product_key=machine_key,
                              machine_daily_units=daily, machine_lifetime_units=lifetime)
            for key, units in sorted(inputs.items()):
                self.store.insert("production_recipe_inputs", firm_id=firm_id,
                                  product_key=key, units_per_output=units)
        # All input and capital types must refer to another local registered
        # producer, though a supplier can later fail or run out of stock.
        for site in self.store.query("SELECT * FROM production_sites ORDER BY firm_id"):
            keys = set(self.recipe(site["firm_id"]))
            if site["capital_product_key"]:
                keys.add(site["capital_product_key"])
            for key in keys:
                if not self.store.query_one(
                    "SELECT 1 FROM production_sites s JOIN firms supplier ON supplier.id=s.firm_id "
                    "JOIN firms buyer ON buyer.id=? WHERE s.product_key=? AND s.firm_id<>buyer.id "
                    "AND supplier.region_id=buyer.region_id AND supplier.currency_code=buyer.currency_code",
                    (site["firm_id"], key)):
                    raise ProductionError(f"no declared local supplier for {key}")
        self.check_invariants()

    def validate_existing(self):
        if not self.enabled:
            return
        recorded = {int(r["firm_id"]): r for r in self.store.query("SELECT * FROM production_sites")}
        if len(self.specs) != len(recorded):
            raise ProductionError("recorded production site count differs from declared profile")
        for spec in self.specs:
            if not isinstance(spec, dict) or type(spec.get("firm_id")) is not int:
                raise ProductionError("invalid declared production site")
            row = recorded.pop(spec["firm_id"], None)
            capital = spec.get("capital") or {}
            if (row is None or not isinstance(capital, dict)
                    or row["resource_units"] != spec.get("resource_units")
                    or self.recipe(spec["firm_id"]) != (spec.get("recipe") or {})
                    or any(row[a] != capital.get(b) for a,b in (
                        ("capital_product_key","product_key"),("machine_daily_units","daily_units"),
                        ("machine_lifetime_units","lifetime_units")))):
                raise ProductionError("recorded production site terms differ from declared profile")
        self.check_invariants()

    def _account(self, firm):
        row = self.store.query_one("SELECT * FROM accounts WHERE id=?", (firm["account_id"],))
        return row if (row and row["owner_type"] == "firm" and row["owner_id"] == firm["id"]
                       and row["currency_code"] == firm["currency_code"]) else None

    def _controls(self, actor_id, firm_id):
        actor = self.store.query_one("SELECT alive,age FROM agents WHERE id=?", (actor_id,))
        return bool(actor and actor["alive"] and actor["age"] >= 18
                    and self.e.business_control.controls(actor_id, firm_id))

    def recipe(self, firm_id):
        return {row["product_key"]: row["units_per_output"] for row in self.store.query(
            "SELECT product_key,units_per_output FROM production_recipe_inputs WHERE firm_id=? ORDER BY product_key",
            (firm_id,))}

    def _lots(self, firm_id, key, tick, *, before_production=False):
        # Purchases/installations are EXECUTION actions: a day's start cannot
        # consume a purchase made later that day. Same-day installation can.
        cutoff = tick - 1 if before_production else tick
        return [dict(row) for row in self.store.query(
            "SELECT o.*,o.quantity-COALESCE((SELECT SUM(u.quantity) FROM production_input_uses u "
            "JOIN production_batches b ON b.id=u.batch_id WHERE u.order_id=o.id AND b.tick<=?),0)"
            "-(SELECT COUNT(*) FROM production_capital c WHERE c.order_id=o.id AND c.installed_tick<=?) AS remaining "
            "FROM supplier_orders o WHERE o.buyer_firm_id=? AND o.product_key=? AND o.status='fulfilled' "
            "AND o.tick<=? ORDER BY o.id",
            (tick - 1 if before_production else tick, cutoff, firm_id, key, cutoff)) if row["remaining"] > 0]

    def _machines(self, site, tick):
        return [dict(row) for row in self.store.query(
            "SELECT c.*,o.unit_price_cents,COALESCE((SELECT SUM(u.quantity) FROM production_capital_uses u "
            "JOIN production_batches b ON b.id=u.batch_id WHERE u.capital_id=c.id AND b.tick<?),0) AS worn "
            "FROM production_capital c JOIN supplier_orders o ON o.id=c.order_id WHERE c.firm_id=? "
            "AND c.installed_tick<? ORDER BY c.id", (tick, site["firm_id"], tick))
            if row["worn"] < site["machine_lifetime_units"]]

    @staticmethod
    def _order_result(row, duplicate=False):
        result = {"ok": row["status"] == "fulfilled", "order_id": row["id"]}
        if row["status"] == "fulfilled":
            result.update(quantity=row["quantity"], total_cents=row["quantity"] * row["unit_price_cents"],
                          transaction_id=row["transaction_id"])
        else:
            result["reason"] = row["reason"]
        if duplicate:
            result["idempotent_retry"] = True
        return result

    def purchase(self, tick, actor_id, action):
        if not self.enabled:
            return {"ok": False, "reason": "production network requires Semantics 23"}
        try:
            buyer_id = _integer(action.get("buyer_firm_id"), "buyer_firm_id", 1)
            supplier_id = _integer(action.get("supplier_firm_id"), "supplier_firm_id", 1)
            quantity = _integer(action.get("quantity"), "quantity", 1, 100_000)
            price = _integer(action.get("unit_price_cents"), "unit_price_cents", 1)
            key = _request_key(action.get("request_key"))
        except ProductionError as exc:
            return {"ok": False, "reason": str(exc)}
        with self.store.savepoint("supplier_purchase"):
            return self._purchase_validated(tick, actor_id, buyer_id, supplier_id, quantity, price, key)

    def _purchase_validated(self, tick, actor_id, buyer_id, supplier_id, quantity, price, key):
        buyer_site, seller_site = self.site(buyer_id), self.site(supplier_id)
        if not buyer_site or not seller_site or buyer_id == supplier_id or not self._controls(actor_id, buyer_id):
            return {"ok": False, "reason": "authorized buyer and distinct registered supplier required"}
        existing = self.store.query_one("SELECT * FROM supplier_orders WHERE actor_id=? AND request_key=?",
                                        (actor_id, key))
        if existing:
            if (existing["buyer_firm_id"], existing["supplier_firm_id"], existing["quantity"],
                    existing["unit_price_cents"]) != (buyer_id, supplier_id, quantity, price):
                return {"ok": False, "reason": "request_key already used for different supplier terms"}
            return self._order_result(existing, duplicate=True)
        buyer, seller = self.e.firms.get(buyer_id), self.e.firms.get(supplier_id)
        buyer_account, seller_account = self._account(buyer), self._account(seller)
        if not buyer_account or not seller_account:
            return {"ok": False, "reason": "both firm settlement accounts required"}
        product = seller_site["product_key"]
        if product not in self.recipe(buyer_id) and product != buyer_site["capital_product_key"]:
            return {"ok": False, "reason": "supplier product is not a declared recipe or capital input"}
        if buyer["region_id"] != seller["region_id"] or buyer["currency_code"] != seller["currency_code"]:
            return {"ok": False, "reason": "supplier trade requires same region and currency"}
        reason = None
        terms = self.e.firms.product(seller)
        if buyer["status"] not in ("private", "listed") or seller["status"] not in ("private", "listed"):
            reason = "inactive firm"
        elif terms["product"] != product or terms["unit_price_cents"] != price:
            reason = "supplier quote changed"
        elif seller["inventory"] < quantity:
            reason = "supplier stock insufficient"
        elif buyer_account["balance_cents"] < price * quantity:
            reason = "buyer cash insufficient"
        txn_id = None
        if reason is None:
            txn_id = self.ledger.transfer(tick, buyer_account["id"], seller_account["id"],
                                           price * quantity, kind="supplier_purchase")
            self.store.update("firms", supplier_id, inventory=seller["inventory"] - quantity)
            self.e.firms._invalidate_firm_cache(supplier_id)
        order = self.store.insert("supplier_orders", tick=tick, actor_id=actor_id, request_key=key,
                                  buyer_firm_id=buyer_id, supplier_firm_id=supplier_id, product_key=product,
                                  quantity=quantity, unit_price_cents=price, currency_code=buyer["currency_code"],
                                  buyer_account_id=buyer_account["id"], supplier_account_id=seller_account["id"],
                                  status="refused" if reason else "fulfilled", reason=reason, transaction_id=txn_id)
        self.store.log_event(tick, "supplier_order", {"order_id": order, "buyer_firm_id": buyer_id,
                             "supplier_firm_id": supplier_id, "product_key": product, "quantity": quantity,
                             "unit_price_cents": price, "status": "refused" if reason else "fulfilled"},
                             phase="EXECUTION", subject_type="firm", subject_id=buyer_id)
        return self._order_result(self.store.query_one("SELECT * FROM supplier_orders WHERE id=?", (order,)))

    def install(self, tick, actor_id, action):
        try:
            firm_id = _integer(action.get("firm_id"), "firm_id", 1)
            key = _request_key(action.get("request_key"))
        except ProductionError as exc:
            return {"ok": False, "reason": str(exc)}
        with self.store.savepoint("install_production_capital"):
            return self._install_validated(tick, actor_id, firm_id, key)

    def _install_validated(self, tick, actor_id, firm_id, key):
        site = self.site(firm_id)
        if not site or not site["capital_product_key"] or not self._controls(actor_id, firm_id):
            return {"ok": False, "reason": "authorized firm with declared capital required"}
        existing = self.store.query_one("SELECT * FROM production_capital WHERE actor_id=? AND request_key=?",
                                        (actor_id, key))
        if existing:
            if existing["firm_id"] != firm_id:
                return {"ok": False, "reason": "request_key already used for another firm"}
            return {"ok": True, "capital_id": existing["id"], "idempotent_retry": True}
        if self.e.firms.get(firm_id)["status"] not in ("private", "listed"):
            return {"ok": False, "reason": "inactive firm"}
        lots = self._lots(firm_id, site["capital_product_key"], tick)
        if not lots:
            return {"ok": False, "reason": "purchased capital input unavailable"}
        machine = self.store.insert("production_capital", firm_id=firm_id, actor_id=actor_id,
                                    request_key=key, installed_tick=tick, order_id=lots[0]["id"])
        self.store.log_event(tick, "production_capital_installed", {"firm_id": firm_id, "capital_id": machine,
                             "order_id": lots[0]["id"]}, phase="EXECUTION", subject_type="firm", subject_id=firm_id)
        return {"ok": True, "capital_id": machine}

    def settle(self, tick, firm, site, productive, management, desired, carry):
        firm_id = site["firm_id"]
        if self.e.firms.product(firm)["product"] != site["product_key"]:
            raise ProductionError("registered production product changed")
        recipe = self.recipe(firm_id)
        lots = {key: self._lots(firm_id, key, tick, before_production=True) for key in recipe}
        material = min(sum(lot["remaining"] for lot in lots[key]) // units
                       for key, units in recipe.items()) if recipe else None
        resource = None if site["resource_units"] is None else site["resource_units"] - int(
            self.store.scalar("SELECT COALESCE(SUM(produced_units),0) FROM production_batches WHERE firm_id=?",
                              (firm_id,)))
        machines = self._machines(site, tick) if site["capital_product_key"] else []
        capital = sum(min(site["machine_daily_units"], site["machine_lifetime_units"] - row["worn"])
                      for row in machines) if site["capital_product_key"] else None
        limits = [desired] + [value for value in (material, resource, capital) if value is not None]
        if min(limits) < 0:
            raise ProductionError("negative production stock")
        produced = min(limits)
        uses, material_cost = [], 0
        for key, per_unit in recipe.items():
            demand = produced * per_unit
            for lot in lots[key]:
                take = min(demand, lot["remaining"])
                if take:
                    uses.append((lot["id"], take))
                    material_cost += take * lot["unit_price_cents"]
                    demand -= take
            if demand:
                raise ProductionError("material allocation failed")
        capital_uses, capital_cost = [], 0
        remaining = produced
        for machine in machines:
            life = site["machine_lifetime_units"]
            take = min(remaining, site["machine_daily_units"], life - machine["worn"])
            if take:
                cost = ((machine["worn"] + take) * machine["unit_price_cents"] // life
                        - machine["worn"] * machine["unit_price_cents"] // life)
                capital_uses.append((machine["id"], take, cost))
                capital_cost += cost
                remaining -= take
        if capital is not None and remaining:
            raise ProductionError("capital allocation failed")
        # Called inside daily-time's atomic production savepoint.
        batch = self.store.insert("production_batches", tick=tick, firm_id=firm_id, desired_units=desired,
                                  material_capacity=material, resource_capacity=resource, capital_capacity=capital,
                                  produced_units=produced, material_cost_cents=material_cost,
                                  capital_use_cost_cents=capital_cost)
        for order, quantity in uses:
            self.store.insert("production_input_uses", batch_id=batch, order_id=order, quantity=quantity)
        for machine, quantity, cost in capital_uses:
            self.store.insert("production_capital_uses", batch_id=batch, capital_id=machine, quantity=quantity,
                              cost_cents=cost)
        self.store.insert("firm_labor_days", tick=tick, firm_id=firm_id, productive_minutes=productive,
                          management_minutes=management, desired_units=desired, produced_units=produced,
                          carry_numerator=carry)
        if produced:
            self.store.update("firms", firm_id, inventory=firm["inventory"] + produced)
            self.e.firms._invalidate_firm_cache(firm_id)
            self.store.log_event(tick, "production", {"firm_id": firm_id, "units": produced,
                                 "unit_cost_cents": (material_cost + capital_cost) // produced,
                                 "productive_minutes": productive, "production_batch_id": batch,
                                 "material_cost_cents": material_cost, "capital_use_cost_cents": capital_cost},
                                 phase="NIGHT_CLOSE")
        # Every attempt, including zero output, carries exact limiting quantities.
        self.store.log_event(tick, "production_network_batch", {"batch_id": batch, "firm_id": firm_id,
                             "desired_units": desired, "produced_units": produced}, phase="NIGHT_CLOSE",
                             subject_type="firm", subject_id=firm_id)

    def retail_receipt(self, tick, firm, buyer_id, buyer_account_id, quantity, price, transaction_id):
        self.store.insert("production_retail_sales", tick=tick, firm_id=firm["id"], buyer_agent_id=buyer_id,
                          buyer_account_id=buyer_account_id, seller_account_id=firm["account_id"],
                          quantity=quantity, unit_price_cents=price, transaction_id=transaction_id)

    def _audit_transfer(self, txn_id, kind, source, target, cents, *, tick, source_owner, target_owner, currency=None):
        txn = self.store.query_one("SELECT kind,tick FROM transactions WHERE id=?", (txn_id,))
        src, dst = (self.store.query_one("SELECT * FROM accounts WHERE id=?", (a,)) for a in (source, target))
        legs = {r["account_id"]: r["total"] for r in self.store.query(
            "SELECT account_id,SUM(delta_cents) AS total FROM ledger_entries WHERE txn_id=? GROUP BY account_id", (txn_id,))}
        if (not txn or txn["kind"] != kind or txn["tick"] != tick or not src or not dst
                or (src["owner_type"],src["owner_id"]) != source_owner
                or (dst["owner_type"],dst["owner_id"]) != target_owner
                or src["currency_code"] != dst["currency_code"]
                or (currency is not None and src["currency_code"] != currency)
                or not self.ledger.transfer_matches_legs(legs, src, dst, cents)):
            raise ProductionError("production payment does not reconcile")

    def _audit_installation_fifo(self, tick):
        """Derive oldest available paid capital lots at each installation."""
        scope, params = ("",()) if tick is None else (" WHERE installed_tick=?",(tick,))
        installations = self.store.query("SELECT * FROM production_capital"+scope+" ORDER BY installed_tick,id",params)
        if not installations:
            return
        order_sql = (
            "SELECT o.id,o.tick,o.buyer_firm_id,o.quantity"
            + (" AS remaining" if tick is None else
               "-(SELECT COUNT(*) FROM production_capital c WHERE c.order_id=o.id AND c.installed_tick<?) AS remaining")
            + " FROM supplier_orders o JOIN production_sites s ON s.firm_id=o.buyer_firm_id "
              "AND s.capital_product_key=o.product_key WHERE o.status='fulfilled'"
            + ("" if tick is None else " AND o.tick<=? AND EXISTS (SELECT 1 FROM production_capital c "
                                       "WHERE c.firm_id=o.buyer_firm_id AND c.installed_tick=?)")
            + " ORDER BY o.tick,o.id")
        orders = iter(self.store.query(order_sql, () if tick is None else (tick,tick,tick)))
        order = next(orders,None)
        lots = defaultdict(list)
        for machine in installations:
            while order is not None and order["tick"]<=machine["installed_tick"]:
                if order["remaining"]>0:
                    heappush(lots[order["buyer_firm_id"]],(order["id"],order["remaining"]))
                order = next(orders,None)
            available = lots[machine["firm_id"]]
            if not available or available[0][0]!=machine["order_id"]:
                raise ProductionError("FIFO capital installation does not reconcile")
            order_id, remaining = heappop(available)
            if remaining>1:
                heappush(available,(order_id,remaining-1))

    def check_invariants(self, *, tick=None):
        if not self.enabled:
            return
        for site in self.store.query("SELECT * FROM production_sites ORDER BY firm_id"):
            firm_id = site["firm_id"]
            firm = self.e.firms.get(firm_id)
            recipe = self.recipe(firm_id)
            if (not firm or self.e.firms.product(firm)["product"] != site["product_key"]
                    or self.e.education.is_school_firm(firm_id)
                    or (site["resource_units"] is None) != bool(recipe)):
                raise ProductionError("production site terms changed")
            for key in (site["product_key"], *recipe):
                _product_key(key,"registered product")
            if site["capital_product_key"] is not None:
                _product_key(site["capital_product_key"],"capital product")
            made = self.store.scalar("SELECT COALESCE(SUM(produced_units),0) FROM production_batches WHERE firm_id=?", (firm_id,))
            sold = self.store.scalar("SELECT COALESCE(SUM(quantity),0) FROM supplier_orders WHERE supplier_firm_id=? "
                                     "AND status='fulfilled'", (firm_id,))
            retail = self.store.scalar("SELECT COALESCE(SUM(quantity),0) FROM production_retail_sales WHERE firm_id=?", (firm_id,))
            construction_sales = 0
            if self.e.engine_semantics_version >= 24:
                construction_sales = self.store.scalar(
                    "SELECT COALESCE(SUM(quantity),0) FROM construction_material_deliveries WHERE supplier_firm_id=?",
                    (firm_id,))
            if site["opening_inventory"] + made - sold - retail - construction_sales != firm["inventory"] or firm["inventory"] < 0:
                raise ProductionError("finished inventory does not reconcile")
            if site["resource_units"] is not None and made > site["resource_units"]:
                raise ProductionError("finite resource reserve exhausted")
            if tick is None:
                stock = site["opening_inventory"]
                additional_sales = (" UNION ALL SELECT tick,-quantity FROM construction_material_deliveries "
                                    "WHERE supplier_firm_id=?" if self.e.engine_semantics_version >= 24 else "")
                stock_parameters = (firm_id, firm_id, firm_id) + ((firm_id,) if additional_sales else ())
                for day in self.store.query(
                    "SELECT tick,SUM(delta) AS delta FROM ("
                    "SELECT tick,produced_units AS delta FROM production_batches WHERE firm_id=? UNION ALL "
                    "SELECT tick,-quantity FROM supplier_orders WHERE supplier_firm_id=? AND status='fulfilled' UNION ALL "
                    "SELECT tick,-quantity FROM production_retail_sales WHERE firm_id=?" + additional_sales +
                    ") GROUP BY tick ORDER BY tick", stock_parameters):
                    stock += day["delta"]
                    if stock < 0:
                        raise ProductionError("historical finished stock is negative")
        if self.store.query_one("SELECT 1 FROM firm_labor_days l JOIN production_sites s ON s.firm_id=l.firm_id "
                                "LEFT JOIN production_batches b ON b.firm_id=l.firm_id AND b.tick=l.tick WHERE b.id IS NULL"):
            raise ProductionError("network production day lacks batch receipt")
        order_scope, order_params = ("", ()) if tick is None else (
            " WHERE tick=? OR id IN (SELECT u.order_id FROM production_input_uses u "
            "JOIN production_batches b ON b.id=u.batch_id WHERE b.tick=? UNION "
            "SELECT c.order_id FROM production_capital c WHERE c.installed_tick=?)",(tick,tick,tick))
        for order in self.store.query("SELECT * FROM supplier_orders"+order_scope+" ORDER BY id",order_params):
            buyer_site, seller_site = self.site(order["buyer_firm_id"]), self.site(order["supplier_firm_id"])
            if (order["product_key"] != seller_site["product_key"] or
                    (order["product_key"] not in self.recipe(order["buyer_firm_id"])
                     and order["product_key"] != buyer_site["capital_product_key"])):
                raise ProductionError("supplier product receipt mismatch")
            use = self.store.scalar("SELECT COALESCE(SUM(quantity),0) FROM production_input_uses WHERE order_id=?", (order["id"],))
            installs = self.store.scalar("SELECT COUNT(*) FROM production_capital WHERE order_id=?", (order["id"],))
            if use + installs > (order["quantity"] if order["status"] == "fulfilled" else 0):
                raise ProductionError("purchased material units do not reconcile")
            if order["status"] == "fulfilled" and (tick is None or order["tick"] == tick):
                self._audit_transfer(order["transaction_id"], "supplier_purchase", order["buyer_account_id"],
                                     order["supplier_account_id"], order["quantity"] * order["unit_price_cents"],
                                     tick=order["tick"], source_owner=("firm",order["buyer_firm_id"]),
                                     target_owner=("firm",order["supplier_firm_id"]),currency=order["currency_code"])
        scope, params = ("", ()) if tick is None else (" WHERE tick=?", (tick,))
        for sale in self.store.query("SELECT * FROM production_retail_sales"+scope+" ORDER BY id",params):
            self._audit_transfer(sale["transaction_id"], "goods_purchase", sale["buyer_account_id"],
                                 sale["seller_account_id"], sale["quantity"] * sale["unit_price_cents"],
                                 tick=sale["tick"], source_owner=("agent",sale["buyer_agent_id"]),target_owner=("firm",sale["firm_id"]))
        self._audit_installation_fifo(tick)
        machine_scope, machine_params = ("", ()) if tick is None else (
            " WHERE c.installed_tick=? OR c.id IN (SELECT u.capital_id FROM production_capital_uses u "
            "JOIN production_batches b ON b.id=u.batch_id WHERE b.tick=?)",(tick,tick))
        for machine in self.store.query("SELECT c.*,o.buyer_firm_id,o.product_key,o.tick AS purchased_tick,o.status,"
                                        "o.unit_price_cents FROM production_capital c JOIN supplier_orders o ON o.id=c.order_id"
                                        +machine_scope+" ORDER BY c.id",machine_params):
            site = self.site(machine["firm_id"])
            if (machine["buyer_firm_id"] != machine["firm_id"] or machine["product_key"] != site["capital_product_key"]
                    or machine["status"] != "fulfilled" or machine["purchased_tick"] > machine["installed_tick"]):
                raise ProductionError("capital installation lacks purchased input")
            worn = 0 if tick is None else int(self.store.scalar(
                "SELECT COALESCE(SUM(u.quantity),0) FROM production_capital_uses u "
                "JOIN production_batches b ON b.id=u.batch_id WHERE u.capital_id=? AND b.tick<?",
                (machine["id"],tick)))
            use_scope, use_params = ("", (machine["id"],)) if tick is None else (
                " AND b.tick=?",(machine["id"],tick))
            for use in self.store.query("SELECT u.*,b.tick,b.firm_id FROM production_capital_uses u "
                                        "JOIN production_batches b ON b.id=u.batch_id WHERE u.capital_id=?"
                                        +use_scope+" ORDER BY b.tick",use_params):
                life = site["machine_lifetime_units"]
                next_worn = worn + use["quantity"]
                expected_cost = next_worn * machine["unit_price_cents"] // life - worn * machine["unit_price_cents"] // life
                if (use["firm_id"] != machine["firm_id"] or use["tick"] <= machine["installed_tick"] or
                        use["quantity"] > site["machine_daily_units"] or next_worn > life or use["cost_cents"] != expected_cost):
                    raise ProductionError("capital capacity or allocated cost does not reconcile")
                worn = next_worn
        # Walk purchases once for the full audit. A purchase made on the batch
        # day is not available until the following day; FIFO uses receipt IDs.
        material_stock = defaultdict(int)
        material_lots = defaultdict(deque)
        reserve_used = defaultdict(int)
        orders = iter(self.store.query(
            "SELECT id,tick,buyer_firm_id,product_key,quantity FROM supplier_orders "
            "WHERE status='fulfilled' ORDER BY tick,id")) if tick is None else iter(())
        order = next(orders, None)
        for batch in self.store.query("SELECT * FROM production_batches"+scope+" ORDER BY tick,id",params):
            while order is not None and order["tick"] < batch["tick"]:
                key = (order["buyer_firm_id"],order["product_key"])
                material_stock[key] += order["quantity"]
                material_lots[key].append([order["id"],order["quantity"]])
                order = next(orders, None)
            firm_id = batch["firm_id"]
            site = self.site(firm_id)
            labor = self.store.query_one("SELECT * FROM firm_labor_days WHERE firm_id=? AND tick=?",
                                         (firm_id, batch["tick"]))
            recipe = self.recipe(firm_id)
            if tick is None:
                material = min(material_stock[firm_id,key] // units
                               for key,units in recipe.items()) if recipe else None
            else:
                for key in recipe:
                    lots = self._lots(firm_id,key,batch["tick"],before_production=True)
                    material_lots[firm_id,key] = deque([lot["id"],lot["remaining"]] for lot in lots)
                    material_stock[firm_id,key] = sum(lot["remaining"] for lot in lots)
                material = min(material_stock[firm_id,key] // units
                               for key,units in recipe.items()) if recipe else None
            resource = None
            if site["resource_units"] is not None:
                used = reserve_used[firm_id] if tick is None else int(self.store.scalar(
                    "SELECT COALESCE(SUM(produced_units),0) FROM production_batches WHERE firm_id=? AND tick<?",
                    (firm_id,batch["tick"])))
                resource = site["resource_units"] - used
                reserve_used[firm_id] += batch["produced_units"]
            capital = (sum(min(site["machine_daily_units"], site["machine_lifetime_units"] - row["worn"])
                           for row in self._machines(site, batch["tick"])) if site["capital_product_key"] else None)
            if (material, resource, capital) != (batch["material_capacity"], batch["resource_capacity"], batch["capital_capacity"]):
                raise ProductionError("recorded production limits do not reconcile")
            limits = [batch[k] for k in ("desired_units", "material_capacity", "resource_capacity", "capital_capacity")
                      if batch[k] is not None]
            product = self.e.firms.product(self.e.firms.get(firm_id))
            expected_labor = self.e.daily_time.labor_supported_output(
                batch["tick"],firm_id,product["output_per_worker"])
            if (not labor or tuple(labor[k] for k in ("productive_minutes","management_minutes","desired_units","carry_numerator")) != expected_labor
                    or labor["desired_units"] != batch["desired_units"]
                    or labor["produced_units"] != batch["produced_units"] or batch["produced_units"] != min(limits)):
                raise ProductionError("production batch and delivered labor do not reconcile")
            expected_uses = {}
            for key,units in recipe.items():
                due = units * batch["produced_units"]
                lots = material_lots[firm_id,key]
                while due > 0 and lots:
                    lot = lots[0]
                    take = min(due,lot[1])
                    expected_uses[lot[0]] = take
                    lot[1] -= take
                    due -= take
                    material_stock[firm_id,key] -= take
                    if not lot[1]:
                        lots.popleft()
                if due:
                    raise ProductionError("FIFO material stock insufficient")
            counts, actual_uses, cost = {}, {}, 0
            for use in self.store.query("SELECT u.order_id,u.quantity,o.product_key,o.buyer_firm_id,o.tick,o.status,o.unit_price_cents "
                                        "FROM production_input_uses u JOIN supplier_orders o ON o.id=u.order_id WHERE u.batch_id=?", (batch["id"],)):
                if use["buyer_firm_id"] != batch["firm_id"] or use["tick"] >= batch["tick"] or use["status"] != "fulfilled":
                    raise ProductionError("material use lacks timely purchased stock")
                actual_uses[use["order_id"]] = use["quantity"]
                counts[use["product_key"]] = counts.get(use["product_key"], 0) + use["quantity"]
                cost += use["quantity"] * use["unit_price_cents"]
            if actual_uses != expected_uses:
                raise ProductionError("FIFO material usage does not reconcile")
            expected = {key: per * batch["produced_units"] for key, per in self.recipe(batch["firm_id"]).items()
                        if batch["produced_units"]}
            total_capital = self.store.query_one("SELECT COALESCE(SUM(quantity),0) AS units,COALESCE(SUM(cost_cents),0) AS cost "
                                                "FROM production_capital_uses WHERE batch_id=?", (batch["id"],))
            if (counts != expected or cost != batch["material_cost_cents"] or
                    total_capital["units"] != (batch["produced_units"] if site["capital_product_key"] else 0) or
                    total_capital["cost"] != batch["capital_use_cost_cents"]):
                raise ProductionError("recipe or capital use receipts do not reconcile")

    def site_at(self, firm_id, tick):
        """Read only recorded quantities at the selected completed day."""
        site = self.site(firm_id)
        if not site:
            return None
        def total(sql, params):
            return int(self.store.scalar(sql, params) or 0)
        made = total("SELECT COALESCE(SUM(produced_units),0) FROM production_batches WHERE firm_id=? AND tick<=?", (firm_id,tick))
        sold = total("SELECT COALESCE(SUM(quantity),0) FROM supplier_orders WHERE supplier_firm_id=? AND status='fulfilled' AND tick<=?", (firm_id,tick))
        retail = total("SELECT COALESCE(SUM(quantity),0) FROM production_retail_sales WHERE firm_id=? AND tick<=?", (firm_id,tick))
        construction_sales = 0
        if self.e.engine_semantics_version >= 24:
            construction_sales = total("SELECT COALESCE(SUM(quantity),0) FROM construction_material_deliveries "
                                       "WHERE supplier_firm_id=? AND tick<=?", (firm_id,tick))
        keys = self.recipe(firm_id)
        stocks = {key: sum(lot["remaining"] for lot in self._lots(firm_id,key,tick)) for key in keys}
        capital = None
        if site["capital_product_key"]:
            machines = self._machines(site,tick+1)
            key = site["capital_product_key"]
            capital = {"product_key":key,"uninstalled_units":sum(lot["remaining"] for lot in self._lots(firm_id,key,tick)),
                       "installed_units":total("SELECT COUNT(*) FROM production_capital WHERE firm_id=? AND installed_tick<=?",(firm_id,tick)),
                       "usable_machines":len(machines),
                       "remaining_lifetime_units":sum(site["machine_lifetime_units"]-m["worn"] for m in machines)}
        batch = self.store.query_one("SELECT * FROM production_batches WHERE firm_id=? AND tick=?", (firm_id,tick))
        suppliers = [dict(r) for r in self.store.query(
            "SELECT supplier_firm_id,product_key,currency_code,SUM(quantity) AS delivered_units,"
            "SUM(quantity*unit_price_cents) AS paid_cents FROM supplier_orders WHERE buyer_firm_id=? "
            "AND tick<=? AND status='fulfilled' GROUP BY supplier_firm_id,product_key,currency_code "
            "ORDER BY product_key,supplier_firm_id,currency_code", (firm_id,tick))]
        return {"firm_id":firm_id,"as_of_tick":tick,"product_key":site["product_key"],
                "currency_code":self.e.firms.get(firm_id)["currency_code"],
                "recipe":keys,"material_stock":stocks,"finished_stock_units":site["opening_inventory"]+made-sold-retail-construction_sales,
                "resource_remaining_units":None if site["resource_units"] is None else site["resource_units"]-made,
                "capital":capital,"batch":dict(batch) if batch else None,"suppliers":suppliers,
                "produced_to_date":made,"supplier_sales_to_date":sold,"retail_sales_to_date":retail,
                **({"construction_sales_to_date":construction_sales} if self.e.engine_semantics_version >= 24 else {})}

    def decision_context(self, actor_id, tick):
        if not self.enabled:
            return None
        sites, actions, offers = [], [], []
        for site in self.store.query("SELECT * FROM production_sites ORDER BY firm_id"):
            firm_id = site["firm_id"]
            if not self._controls(actor_id,firm_id):
                continue
            firm = self.e.firms.get(firm_id)
            if firm["status"] not in ("private","listed"):
                continue
            snapshot = self.site_at(firm_id,tick)
            account = self._account(firm)
            if not account:
                continue
            cash = account["balance_cents"]
            snapshot["firm_cash_cents"] = cash
            snapshot["currency_code"] = firm["currency_code"]
            sites.append(snapshot)
            desired = int(self.e.firms.product(firm)["output_per_worker"]) * max(1,len(self.e.firms.active_employees(firm_id)))
            needs = {key:max(0,desired*units-snapshot["material_stock"][key]) for key,units in snapshot["recipe"].items()}
            cap = snapshot["capital"]
            if cap:
                if cap["uninstalled_units"]:
                    actions.append({"type":"install_production_capital","firm_id":firm_id,
                                    "request_key":f"capital:{tick}:{firm_id}"})
                elif not cap["usable_machines"]:
                    needs[cap["product_key"]] = 1
            for key,need in sorted(needs.items()):
                if not need:
                    continue
                for row in self.store.query(
                    "SELECT f.* FROM firms f JOIN production_sites s ON s.firm_id=f.id "
                    "WHERE s.product_key=? AND f.id<>? AND f.region_id=? AND f.currency_code=? "
                    "AND f.status IN ('private','listed') ORDER BY f.id", (key,firm_id,firm["region_id"],firm["currency_code"])):
                    price = int(self.e.firms.product(row)["unit_price_cents"])
                    offers.append({"buyer_firm_id":firm_id,"supplier_firm_id":row["id"],
                                   "product_key":key,"stock_units":row["inventory"],"quote_cents":price})
                    quantity = min(need,int(row["inventory"]),cash//price,100_000) if 0<price<=1_000_000_000 else 0
                    if quantity>0:
                        actions.append({"type":"purchase_production_input","buyer_firm_id":firm_id,
                                        "supplier_firm_id":row["id"],"quantity":quantity,"unit_price_cents":price,
                                        "request_key":f"supply:{tick}:{firm_id}:{row['id']}:{quantity}:{price}"})
        return {"sites":sites,"supplier_quotes":offers,"eligible_actions":actions} if sites else None
