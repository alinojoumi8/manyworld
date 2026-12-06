"""Semantics 24: real material deliveries and explicitly paid rental days.

The pre-existing residential districts remain fallback routine anchors, not
market-priced dwellings. A rental offer is one completed home for one household
per day. Payment never creates debt or an automatic renewal.
"""
from __future__ import annotations

import json

from .project_rights import interests_at


class HousingConstruction:
    def __init__(self, economy):
        self.e = economy
        self.store = economy.store
        self.ledger = economy.ledger
        self.enabled = economy.engine_semantics_version >= 24 and economy.construction.enabled

    def terms(self, project_id):
        if self.enabled:
            return self.store.query_one(
                "SELECT * FROM construction_material_terms WHERE project_id=?", (project_id,))
        return None

    def _command(self, tick, actor_id, action, handler):
        c = self.e.construction
        action_type = action["type"]
        cached = c._start(actor_id, action_type, action)
        if cached is not None:
            return cached
        if not self.enabled:
            return {"ok": False, "reason": "housing construction requires Semantics 24"}
        project = c._project(action["project_id"])
        if project is None:
            return c._finish(tick, actor_id, action_type, action,
                             {"ok": False, "reason": "unknown construction project"})
        with self.store.savepoint("housing_construction_command"):
            result = handler(tick, actor_id, action, project)
            return c._finish(tick, actor_id, action_type, action, result, project["id"])

    def specify(self, tick, actor_id, action):
        return self._command(tick, actor_id, action, self._specify)

    def _specify(self, tick, actor_id, action, project):
        def reject(reason):
            return {"ok": False, "reason": reason}

        if project["status"] != "proposed" or not self.e.construction._authorized_project(actor_id, project):
            return reject("only the authorized owner can specify terms before a permit")
        if self.terms(project["id"]):
            return reject("construction material terms are already fixed")
        rent = action.get("daily_rent_cents")
        if rent is not None and project["target_place_type"] != "private_home":
            return reject("rental terms require a private home")
        if rent is not None and self._landlord(project) != actor_id:
            return reject("rental terms require the living sole original owner")
        currency = self.store.scalar("SELECT currency_code FROM accounts WHERE id=?", (project["escrow_account_id"],))
        suppliers = self.store.query(
            "SELECT f.* FROM production_sites s JOIN firms f ON f.id=s.firm_id "
            "WHERE s.product_key=? AND f.region_id=? AND f.currency_code=? "
            "AND f.status IN ('private','listed') ORDER BY f.id",
            (action["product_key"], project["region_id"], currency))
        if not self.e.production_network.enabled or not suppliers:
            return reject("material product has no registered local supplier in the project currency")
        required = action["units_per_work"] * project["required_work_units"]
        if not any(self.e.production_network._account(firm)
                   and self.e.firms.product(firm)["product"] == action["product_key"]
                   and 0 < self.e.firms.product(firm)["unit_price_cents"] * required <= project["required_funding_cents"]
                   for firm in suppliers):
            return reject("no local material quote fits the full project funding requirement")
        self.store.insert("construction_material_terms", project_id=project["id"], tick=tick,
                          product_key=action["product_key"], units_per_work=action["units_per_work"],
                          daily_rent_cents=rent)
        return {"ok": True, "project_id": project["id"]}

    def _landlord(self, project):
        shares = interests_at(self.store, project["id"], enabled=True)
        if len(shares) != 1 or shares[0].get("estate_custody"):
            return None
        owner = shares[0]["agent_id"]
        if owner != project["owner_id"] or shares[0]["numerator"] != shares[0]["denominator"]:
            return None
        actor = self.store.query_one("SELECT alive,age FROM agents WHERE id=?", (owner,))
        return owner if actor and actor["alive"] and actor["age"] >= 18 else None

    def material_quote(self, project, action):
        """Validate the complete delivery before a wage or stock mutation."""
        terms = self.terms(project["id"])
        supplier_id = action.get("supplier_firm_id")
        if not terms:
            return None, "work requires fixed project material terms"
        if not supplier_id:
            return None, "material-backed work requires a supplier"
        site = self.e.production_network.site(supplier_id)
        seller = self.e.firms.get(supplier_id)
        if not site or not seller or site["product_key"] != terms["product_key"]:
            return None, "supplier does not produce the required material"
        account = self.e.production_network._account(seller)
        currency = self.store.scalar("SELECT currency_code FROM accounts WHERE id=?", (project["escrow_account_id"],))
        if (not account or seller["region_id"] != project["region_id"]
                or seller["currency_code"] != currency or seller["status"] not in ("private", "listed")):
            return None, "supplier must be active, local and use the project currency"
        quantity = terms["units_per_work"] * action["work_units"]
        product = self.e.firms.product(seller)
        price = product["unit_price_cents"]
        if product["product"] != terms["product_key"] or price <= 0 or quantity * price != action["procurement_cents"]:
            return None, "procurement amount must equal the current material quote"
        if seller["inventory"] < quantity:
            return None, "supplier stock insufficient"
        return {"firm_id": supplier_id, "account_id": account["id"], "inventory": seller["inventory"],
                "quantity": quantity, "unit_price_cents": price}, None

    def deliver(self, tick, project, quote):
        """Settle and consume the delivery in the existing work savepoint."""
        txn = self.ledger.transfer(tick, project["escrow_account_id"], quote["account_id"],
                                   quote["quantity"] * quote["unit_price_cents"],
                                   kind="construction_material_purchase")
        self.store.update("firms", quote["firm_id"], inventory=quote["inventory"] - quote["quantity"])
        self.e.firms._invalidate_firm_cache(quote["firm_id"])
        return txn

    def record_delivery(self, tick, contribution_id, quote, transaction_id):
        self.store.insert("construction_material_deliveries", contribution_id=contribution_id,
                          tick=tick, supplier_firm_id=quote["firm_id"], quantity=quote["quantity"],
                          unit_price_cents=quote["unit_price_cents"], supplier_account_id=quote["account_id"],
                          transaction_id=transaction_id)

    def rent(self, tick, actor_id, action):
        return self._command(tick, actor_id, action, self._rent)

    def _rent(self, tick, actor_id, action, project):
        def reject(reason):
            return {"ok": False, "reason": reason}

        terms = self.terms(project["id"])
        if not terms or terms["daily_rent_cents"] is None or project["status"] != "completed":
            return reject("only a completed rental home can be booked")
        if project["completed_tick"] > tick or not self.store.query_one(
                "SELECT 1 FROM places WHERE id=? AND active=1 AND region_id=?",
                (project["place_id"], project["region_id"])):
            return reject("home is not operational on the requested day")
        amount = terms["daily_rent_cents"]
        if amount != action["quoted_rent_cents"]:
            return reject("rent quote does not match the recorded terms")
        actor = self.store.query_one("SELECT * FROM agents WHERE id=?", (actor_id,))
        member = self.e.households.membership(actor_id)
        recipient = self._landlord(project)
        if (not actor or not actor["alive"] or actor["age"] < 18 or not member
                or actor["region_id"] != project["region_id"] or recipient is None):
            return reject("rent requires a local living adult household member and an eligible owner")
        household = member["household_id"]
        if not self.store.query_one("SELECT 1 FROM households WHERE id=? AND region_id=? AND dissolved_tick IS NULL",
                                    (household,project["region_id"])):
            return reject("rent requires a household residing in the project region")
        if self.store.query_one(
            "SELECT 1 FROM household_memberships WHERE household_id=? AND agent_id=? AND left_tick IS NULL",
            (household, recipient)):
            return reject("owner household cannot pay itself rent")
        if self.store.query_one(
            "SELECT 1 FROM housing_rent_days WHERE tick=? AND (household_id=? OR project_id=? OR payer_agent_id=?)",
            (tick, household, project["id"], actor_id)):
            return reject("household or rental home already has a paid booking today")
        payer = self.ledger.agent_checking_id(actor_id)
        payee = self.ledger.agent_checking_id(recipient)
        if payer is None or payee is None or self.ledger.balance(payer) < amount:
            return reject("rent accounts or funds are insufficient")
        for account_id, person in ((payer, actor_id), (payee, recipient)):
            if not self.store.query_one(
                    "SELECT 1 FROM accounts WHERE id=? AND owner_type='agent' AND owner_id=? AND kind='checking'",
                    (account_id,person)):
                return reject("rent accounts must belong to the recorded parties")
        currencies = {self.store.scalar("SELECT currency_code FROM accounts WHERE id=?", (a,))
                      for a in (payer, payee, project["escrow_account_id"])}
        if len(currencies) != 1:
            return reject("rent requires matching local currency")
        txn = self.ledger.transfer(tick, payer, payee, amount, kind="construction_home_rent")
        rent_id = self.store.insert("housing_rent_days", tick=tick, project_id=project["id"],
                                    household_id=household, payer_agent_id=actor_id,
                                    recipient_agent_id=recipient, payer_account_id=payer,
                                    recipient_account_id=payee, amount_cents=amount, transaction_id=txn)
        return {"ok": True, "project_id": project["id"], "rent_id": rent_id, "transaction_id": txn,
                "paid_cents": amount, "tick": tick}

    def home(self, tick, region, agent):
        if not self.enabled:
            return None
        return self.store.scalar(
            "SELECT p.place_id FROM housing_rent_days r JOIN construction_projects p ON p.id=r.project_id "
            "JOIN household_memberships m ON m.household_id=r.household_id "
            "JOIN places l ON l.id=p.place_id AND l.active=1 "
            "WHERE r.tick=? AND p.region_id=? AND m.agent_id=? AND m.left_tick IS NULL",
            (tick, region, agent))

    def material_option(self, tick, actor_id, project):
        """Prepare a feasible one-unit-per-work material-only option for an owner."""
        if (not self.enabled or not self.e.production_network.enabled
                or not self.e.construction._authorized_project(actor_id, project)):
            return None
        currency = self.store.scalar("SELECT currency_code FROM accounts WHERE id=?", (project["escrow_account_id"],))
        for site in self.store.query(
                "SELECT s.firm_id,s.product_key FROM production_sites s JOIN firms f ON f.id=s.firm_id "
                "WHERE f.region_id=? AND f.currency_code=? AND f.status IN ('private','listed') "
                "ORDER BY s.product_key,s.firm_id", (project["region_id"],currency)):
            firm = self.e.firms.get(site["firm_id"])
            product = self.e.firms.product(firm)
            if (self.e.production_network._account(firm)
                    and product["product"] == site["product_key"]
                    and 0 < product["unit_price_cents"] * project["required_work_units"] <= project["required_funding_cents"]):
                return {"type":"specify_construction_materials","project_id":project["id"],
                        "product_key":site["product_key"],"units_per_work":1,
                        "dedupe_key":f"material-terms-{project['id']}-{actor_id}-{tick}"}
        return None

    def rent_options(self, tick, actor_id):
        """Bounded current local quotes only in the actor's own decision context."""
        if not self.enabled:
            return []
        actor = self.store.query_one("SELECT alive,age,region_id FROM agents WHERE id=?", (actor_id,))
        member = self.e.households.membership(actor_id)
        checking = self.ledger.agent_checking_id(actor_id)
        if not actor or not actor["alive"] or actor["age"] < 18 or not member or checking is None:
            return []
        if not self.store.query_one("SELECT 1 FROM households WHERE id=? AND region_id=? AND dissolved_tick IS NULL",
                                    (member["household_id"],actor["region_id"])):
            return []
        if self.store.query_one("SELECT 1 FROM housing_rent_days WHERE tick=? AND (household_id=? OR payer_agent_id=?)",
                                (tick, member["household_id"], actor_id)):
            return []
        balance = self.ledger.balance(checking)
        currency = self.store.scalar("SELECT currency_code FROM accounts WHERE id=?", (checking,))
        options = []
        # Stream in stable price order; do not discard later affordable offers
        # because earlier candidates have become ineligible through title.
        for p in self.store.conn.execute(
                "SELECT p.*,t.daily_rent_cents FROM construction_material_terms t "
                "JOIN construction_projects p ON p.id=t.project_id JOIN accounts a ON a.id=p.escrow_account_id "
                "JOIN places l ON l.id=p.place_id AND l.active=1 AND l.region_id=p.region_id "
                "JOIN agents owner ON owner.id=p.owner_id AND owner.alive=1 AND owner.age>=18 "
                "WHERE p.status='completed' AND p.completed_tick<=? AND p.region_id=? AND a.currency_code=? "
                "AND t.daily_rent_cents<=? AND NOT EXISTS "
                "(SELECT 1 FROM housing_rent_days r WHERE r.project_id=p.id AND r.tick=?) "
                "AND NOT EXISTS (SELECT 1 FROM household_memberships m WHERE m.household_id=? "
                "AND m.agent_id=p.owner_id AND m.left_tick IS NULL) "
                "ORDER BY t.daily_rent_cents,p.id",
                (tick,actor["region_id"],currency,balance,tick,member["household_id"])):
            owner = self._landlord(p)
            if owner is None:
                continue
            payee = self.ledger.agent_checking_id(owner)
            if payee is None or not self.store.query_one(
                    "SELECT 1 FROM accounts WHERE id=? AND owner_type='agent' AND owner_id=? "
                    "AND kind='checking' AND currency_code=?", (payee,owner,currency)):
                continue
            options.append({"type":"rent_construction_home","project_id":p["id"],
                            "quoted_rent_cents":p["daily_rent_cents"],
                            "dedupe_key":f"home-rent-{p['id']}-{actor_id}-{tick}"})
            if len(options) == 8:
                break
        return options

    def settle_day(self, tick):
        """Freeze the local living membership and authoritative evening result."""
        from .production_network import ProductionError

        for rent in self.store.query(
                "SELECT r.*,p.place_id,p.region_id FROM housing_rent_days r "
                "JOIN construction_projects p ON p.id=r.project_id WHERE r.tick=? ORDER BY r.id",
                (tick,)):
            members = []
            for row in self.store.query(
                    "SELECT a.id AS agent_id,ep.place_id,ep.lease_id,ep.source_type "
                    "FROM household_memberships m JOIN agents a ON a.id=m.agent_id "
                    "LEFT JOIN effective_presence ep ON ep.agent_id=a.id AND ep.tick=? AND ep.slot='evening' "
                    "WHERE m.household_id=? AND m.left_tick IS NULL AND a.alive=1 AND a.region_id=? ORDER BY a.id",
                    (tick,rent["household_id"],rent["region_id"])):
                if (row["place_id"] is None or
                        (row["source_type"] == "routine_home" and row["place_id"] != rent["place_id"])):
                    raise ProductionError("paid local household lacks settled evening residence")
                members.append(dict(row))
            encoded = json.dumps(members, sort_keys=True, separators=(",", ":"))
            existing = self.store.query_one("SELECT * FROM housing_rent_settlements WHERE rent_id=?", (rent["id"],))
            if existing:
                if existing["tick"] != tick or existing["members_json"] != encoded:
                    raise ProductionError("paid day settlement conflicts with existing receipt")
            else:
                self.store.insert("housing_rent_settlements", rent_id=rent["id"], tick=tick, members_json=encoded)

    def check_invariants(self, *, tick=None, completed_through=None):
        """Reconcile funded work, supplier sales and rent against canonical records."""
        if not self.enabled:
            return
        from .production_network import ProductionError

        if self.store.query_one(
            "SELECT 1 FROM construction_projects p LEFT JOIN construction_material_terms t ON t.project_id=p.id "
            "WHERE p.permit_case_id IS NOT NULL AND t.project_id IS NULL"):
            raise ProductionError("permitted project lacks physical material terms")
        for project in self.store.query(
                "SELECT p.*,t.tick AS terms_tick,t.units_per_work,t.product_key,t.daily_rent_cents "
                "FROM construction_material_terms t JOIN construction_projects p ON p.id=t.project_id"):
            project_id = project["id"]
            if (project["terms_tick"] < project["proposed_tick"]
                    or (project["permitting_tick"] is not None and project["terms_tick"] > project["permitting_tick"])
                    or (project["daily_rent_cents"] is not None and project["target_place_type"] != "private_home")):
                raise ProductionError("construction material terms violate project lifecycle")
            totals = self.store.query_one(
                "SELECT COALESCE(SUM(work_units),0) AS work, "
                "COALESCE(SUM(CASE WHEN contribution_type='funding' THEN amount_cents ELSE 0 END),0) AS funding, "
                "COALESCE(SUM(CASE WHEN contribution_type='refund' THEN amount_cents ELSE 0 END),0) AS refunds "
                "FROM construction_contributions WHERE project_id=?", (project_id,))
            if (totals["work"] != project["contributed_work_units"]
                    or totals["funding"] != project["contributed_funding_cents"]
                    or totals["refunds"] != project["refunded_funding_cents"]
                    or self.ledger.balance(project["escrow_account_id"]) !=
                    project["contributed_funding_cents"] - project["spent_funding_cents"] - project["refunded_funding_cents"]):
                raise ProductionError("construction project funding, work or escrow does not reconcile")
            if project["status"] == "completed" and (
                    totals["work"] != project["required_work_units"]
                    or not self.store.query_one(
                        "SELECT 1 FROM places WHERE id=? AND region_id=? AND x=? AND y=? AND created_tick=?",
                        (project["place_id"],project["region_id"],project["site_x"],project["site_y"],project["completed_tick"]))):
                raise ProductionError("completed material-backed construction lacks work or place")
            for contribution in self.store.query(
                    "SELECT * FROM construction_contributions WHERE project_id=? AND contribution_type IN ('funding','refund')",
                    (project_id,)):
                if tick is not None and contribution["tick"] != tick:
                    continue
                funding = contribution["contribution_type"] == "funding"
                payer = contribution["source_account_id"]
                escrow = project["escrow_account_id"]
                agent = ("agent",contribution["actor_agent_id"])
                owner = ("construction_project",project_id)
                self.e.production_network._audit_transfer(
                    contribution["transaction_id"], "construction_funding" if funding else "construction_refund",
                    payer if funding else escrow, escrow if funding else payer, contribution["amount_cents"],
                    tick=contribution["tick"], source_owner=agent if funding else owner,
                    target_owner=owner if funding else agent)
            spent = 0
            for row in self.store.query(
                "SELECT c.*,d.quantity,d.unit_price_cents,d.tick AS delivery_tick,d.supplier_firm_id,"
                "d.supplier_account_id,d.transaction_id AS delivery_transaction,s.product_key AS delivered_product "
                "FROM construction_contributions c LEFT JOIN construction_material_deliveries d ON d.contribution_id=c.id "
                "LEFT JOIN production_sites s ON s.firm_id=d.supplier_firm_id "
                "WHERE c.project_id=? AND c.contribution_type='work' ORDER BY c.id", (project_id,)):
                metadata = json.loads(row["metadata_json"])
                amount = metadata["procurement_cents"]
                wage = metadata["wage_cents"]
                spent += amount + wage
                if (row["quantity"] != row["work_units"] * project["units_per_work"]
                        or row["delivered_product"] != project["product_key"]
                        or row["delivery_tick"] != row["tick"]
                        or row["delivery_transaction"] != row["procurement_transaction_id"]
                        or row["quantity"] * row["unit_price_cents"] != amount):
                    raise ProductionError("construction materials do not reconcile with work")
                if tick is None or row["tick"] == tick:
                    self.e.production_network._audit_transfer(
                        row["delivery_transaction"], "construction_material_purchase", project["escrow_account_id"],
                        row["supplier_account_id"], amount, tick=row["tick"],
                        source_owner=("construction_project", project_id), target_owner=("firm", row["supplier_firm_id"]))
                    if wage:
                        worker_account = self.store.scalar(
                            "SELECT a.id FROM accounts a JOIN ledger_entries le ON le.account_id=a.id "
                            "WHERE le.txn_id=? AND a.owner_type='agent' AND a.owner_id=? "
                            "AND a.kind='checking' AND le.delta_cents>0",
                            (row["wage_transaction_id"],row["actor_agent_id"]))
                        self.e.production_network._audit_transfer(
                            row["wage_transaction_id"], "construction_wage", project["escrow_account_id"],
                            worker_account, wage, tick=row["tick"], source_owner=("construction_project", project_id),
                            target_owner=("agent", row["actor_agent_id"]))
            if spent != project["spent_funding_cents"]:
                raise ProductionError("construction spend does not reconcile")
        if self.store.query_one(
                "SELECT 1 FROM construction_material_deliveries d JOIN construction_contributions c ON c.id=d.contribution_id "
                "LEFT JOIN construction_material_terms t ON t.project_id=c.project_id "
                "WHERE t.project_id IS NULL OR c.contribution_type<>'work'"):
            raise ProductionError("construction delivery lacks eligible work")
        scope = " WHERE r.tick=?" if tick is not None else ""
        for rent in self.store.query(
                "SELECT r.*,p.completed_tick,p.owner_id,t.daily_rent_cents "
                "FROM housing_rent_days r JOIN construction_material_terms t ON t.project_id=r.project_id "
                "JOIN construction_projects p ON p.id=r.project_id" + scope, () if tick is None else (tick,)):
            if (rent["completed_tick"] is None or rent["completed_tick"] > rent["tick"]
                    or rent["recipient_agent_id"] != rent["owner_id"]
                    or rent["amount_cents"] != rent["daily_rent_cents"]):
                raise ProductionError("rent payment lacks completed home or agreed amount")
            self.e.production_network._audit_transfer(
                rent["transaction_id"], "construction_home_rent", rent["payer_account_id"],
                rent["recipient_account_id"], rent["amount_cents"], tick=rent["tick"],
                source_owner=("agent", rent["payer_agent_id"]), target_owner=("agent", rent["recipient_agent_id"]))

        boundary = self.store.tick if completed_through is None else completed_through
        if self.store.query_one(
                "SELECT 1 FROM effective_presence ep JOIN construction_projects p ON p.place_id=ep.place_id "
                "JOIN construction_material_terms t ON t.project_id=p.id "
                "WHERE ep.tick<=? AND ep.source_type='routine_home' AND t.daily_rent_cents IS NOT NULL "
                "AND NOT EXISTS (SELECT 1 FROM housing_rent_days r JOIN household_memberships m ON m.household_id=r.household_id "
                "WHERE r.project_id=p.id AND r.tick=ep.tick AND m.agent_id=ep.agent_id "
                "AND m.joined_tick<=ep.tick AND (m.left_tick IS NULL OR m.left_tick>ep.tick))",
                (boundary,)):
            raise ProductionError("rental residence lacks a paid household-day")

        # Reopen and full audit use the committed frontier. A paused paid
        # EXECUTION day has no evening receipt yet and is intentionally excluded.
        scope = "" if tick is None else " AND r.tick=?"
        params = (boundary,) if tick is None else (boundary,tick)
        for rent in self.store.query(
                "SELECT r.*,p.place_id,p.region_id,settlement.tick AS settled_tick,settlement.members_json "
                "FROM housing_rent_days r JOIN construction_projects p ON p.id=r.project_id "
                "LEFT JOIN housing_rent_settlements settlement ON settlement.rent_id=r.id "
                "WHERE r.tick<=?" + scope + " ORDER BY r.tick,r.id", params):
            if rent["settled_tick"] != rent["tick"]:
                raise ProductionError("completed paid household-day lacks an evening settlement receipt")
            members = json.loads(rent["members_json"])
            if not isinstance(members,list) or any(not isinstance(member,dict) or
                    set(member) != {"agent_id","place_id","lease_id","source_type"} or
                    type(member["agent_id"]) is not int for member in members):
                raise ProductionError("malformed paid evening settlement")
            ids = [member["agent_id"] for member in members]
            if ids != sorted(set(ids)):
                raise ProductionError("paid evening settlement members are not unique and ordered")
            for member in members:
                membership = self.store.query_one(
                    "SELECT 1 FROM household_memberships WHERE household_id=? AND agent_id=? "
                    "AND joined_tick<=? AND (left_tick IS NULL OR left_tick>?)",
                    (rent["household_id"],member["agent_id"],rent["tick"],rent["tick"]))
                presence = self.store.query_one(
                    "SELECT agent_id,place_id,lease_id,source_type FROM effective_presence "
                    "WHERE tick=? AND slot='evening' AND agent_id=?", (rent["tick"],member["agent_id"]))
                if (not membership or not presence or dict(presence) != member or
                        (member["source_type"] == "routine_home" and member["place_id"] != rent["place_id"])):
                    raise ProductionError("paid evening settlement does not match recorded household presence")
            # Membership, life and completed migrations describe the settled
            # day, even after a later move or death. Never compare old receipts
            # against today's household or wallet geography.
            day = rent["tick"]
            local_members = [r["id"] for r in self.store.query(
                "SELECT a.id FROM household_memberships m JOIN agents a ON a.id=m.agent_id "
                "JOIN person_lifecycle l ON l.agent_id=a.id "
                "WHERE m.household_id=? AND m.joined_tick<=? AND (m.left_tick IS NULL OR m.left_tick>?) "
                "AND l.origin_tick<=? AND (l.death_tick IS NULL OR l.death_tick>?) "
                "AND COALESCE((SELECT destination_region_id FROM migrations g WHERE g.agent_id=a.id "
                "AND g.status='completed' AND g.completed_tick<=? ORDER BY g.completed_tick DESC,g.id DESC LIMIT 1), "
                "(SELECT origin_region_id FROM migrations g WHERE g.agent_id=a.id AND g.status='completed' "
                "AND g.completed_tick>? ORDER BY g.completed_tick,g.id LIMIT 1),a.region_id)=? ORDER BY a.id",
                (rent["household_id"],day,day,day,day,day,day,rent["region_id"]))]
            if local_members != ids:
                raise ProductionError("paid evening settlement omits an eligible local household member")
