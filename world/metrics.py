"""Macro metrics snapshot (PRD R8): GDP proxy, CPI, unemployment, money supply,
index, Gini, sentiment. Computed engine-side every tick from the store — never by
an LLM — so emergent phenomena have an objective metric signature (PRD Goal 2).
"""
from __future__ import annotations

from engine.core import Economy
from engine.store import load_json


class Metrics:
    def __init__(self, economy: Economy, *, semantics_version: int = 2):
        self.e = economy
        self.store = economy.store
        self.semantics_version = semantics_version

    def snapshot(self, tick: int) -> dict:
        return self._snapshot(tick)

    def _snapshot(self, tick: int, *, population: dict | None = None) -> dict:
        out = {}
        # Single scan of recent goods_sale events feeds gdp_proxy, gdp_proxy_30d, and hhi.
        if self.semantics_version >= 3:
            sales_today = 0.0
            sales_30d = 0.0
            hhi_by_firm: dict[int, float] = {}
            min_30d_gdp = max(1, tick - 29)
            min_30d_hhi = max(0, tick - 29)
            for ev_tick, fid, total_c in self.store.query_tuples(
                "SELECT tick, CAST(json_extract(payload_json,'$.firm_id') AS INTEGER), "
                "COALESCE(json_extract(payload_json,'$.total_cents'), 0) "
                "FROM events WHERE kind='goods_sale' AND tick BETWEEN ? AND ?",
                (min_30d_hhi, tick),
            ):
                val = float(total_c or 0)
                t_i = int(ev_tick)
                if t_i == tick:
                    sales_today += val
                if t_i >= min_30d_gdp:
                    sales_30d += val
                if self.semantics_version >= 4:
                    key = int(fid) if fid is not None else -1
                    hhi_by_firm[key] = hhi_by_firm.get(key, 0.0) + val
            out["gdp_proxy"] = sales_today / 100.0
            out["labor_income"] = self._labor_income(tick)
            out["gdp_proxy_30d"] = sales_30d / 100.0
            if self.semantics_version >= 4:
                ordered_revs = [hhi_by_firm[fid] for fid in sorted(hhi_by_firm)]
                hhi_total = sum(max(0.0, rev) for rev in ordered_revs)
                cached_hhi = (
                    sum((rev / hhi_total * 100.0) ** 2 for rev in ordered_revs)
                    if hhi_total > 0.0 else 0.0
                )
            else:
                cached_hhi = None
        else:
            out["gdp_proxy"] = self._gdp_proxy(tick)
            cached_hhi = None
        out["cpi"] = self._cpi()
        if self.semantics_version >= 3:
            if tick >= 30:
                out["inflation_30d"] = self._inflation_30d(tick, out["cpi"])
            if tick >= 365:
                out["cpi_yoy"] = self._cpi_yoy(tick, out["cpi"])
        else:
            out["cpi_yoy"] = self._cpi_yoy(tick, out["cpi"])
        if population is None:
            out["unemployment"] = self._unemployment()
        out["money_supply"] = self.e.ledger.total_deposits_cents() / 100.0
        out["gini"] = self._gini()
        if self.semantics_version >= 20 and population is None:
            from engine.position_history import cash_distribution_at
            for currency, distribution in cash_distribution_at(self.store, tick).items():
                out[f"cash_gini:{currency}"] = distribution["gini"]
                out[f"cash_population:{currency}"] = distribution["population_count"]
        if population is None:
            out["sentiment"] = self._sentiment()
        idx = self.e.exchange.compute_index(tick)
        if idx is not None:
            out["index"] = idx
            out["index_change_10"] = self._index_change(tick, idx, 10)
        out["policy_rate"] = self.e.policy_rate_bps()
        bank_deps = {
            int(bid): int(dep or 0)
            for bid, dep in self.store.query_tuples(
                "SELECT bank_id, COALESCE(SUM(balance_cents),0) "
                "FROM accounts WHERE bank_id IS NOT NULL "
                "AND kind IN ('checking','savings') GROUP BY bank_id"
            )
        }
        for bid, res_bal in self.store.query_tuples(
            "SELECT b.id, COALESCE(a.balance_cents, 0) "
            "FROM banks b LEFT JOIN accounts a ON a.id=b.reserve_account_id"
        ):
            bid_i = int(bid)
            dep = bank_deps.get(bid_i, 0)
            out[f"bank_deposits:{bid_i}"] = dep / 100.0
            out[f"bank_reserve_ratio:{bid_i}"] = (int(res_bal) / dep) if dep else 1.0
        # Fiscal + health economy (P1 R12/R17).
        if self.e.gov.enabled:
            out["gov_balance"] = self.e.gov.treasury_balance() / 100.0
            out["tax_rate_bps"] = self.e.gov.tax_rate_bps()
            out["unemployment_benefit_cents"] = self.e.gov.benefit_cents()
        if self.semantics_version >= 4:
            lo_30 = max(0, tick - 29)
            (
                insured_c,
                innov_c,
                lit_c,
                active_firms_c,
                lobby_c,
                distort_c,
                entries_c,
                exits_c,
                fx_vol_c,
            ) = self.store.query_tuples(
                "SELECT "
                "(SELECT COUNT(*) FROM insurance_policies WHERE status='active'), "
                "(SELECT COUNT(*) FROM ip_assets WHERE registered_tick BETWEEN ? AND ?), "
                "(SELECT COUNT(*) FROM legal_matters WHERE status NOT IN ('settled','decided','dismissed')), "
                "(SELECT COUNT(*) FROM firms WHERE status<>'bankrupt'), "
                "(SELECT COALESCE(SUM(amount_cents),0) FROM lobbying_activities WHERE tick BETWEEN ? AND ?), "
                "(SELECT COALESCE(AVG(distortion),0) FROM information_items WHERE tick BETWEEN ? AND ?), "
                "(SELECT COUNT(*) FROM firms WHERE founded_tick=?), "
                "(SELECT COUNT(*) FROM events WHERE tick=? AND kind IN ('bankruptcy','merger_closed')), "
                "(SELECT COALESCE(SUM(base_qty),0) FROM fx_trades WHERE tick=?)",
                (lo_30, tick, lo_30, tick, lo_30, tick, tick, tick, tick),
            )[0]
            out["insured_count"] = float(insured_c or 0)
            out["epidemic_multiplier"] = self.store.metric_latest("epidemic_multiplier", 1.0)
            out["hhi"] = cached_hhi if cached_hhi is not None else self._market_hhi(tick)
            out["innovation_rate_30d"] = float(innov_c or 0)
            out["litigation_burden"] = float(lit_c or 0) / max(1.0, float(active_firms_c or 0))
            out["lobbying_spend_30d"] = float(lobby_c or 0) / 100.0
            out["narrative_distortion"] = float(distort_c or 0)
            out["firm_entries"] = float(entries_c or 0)
            out["firm_exits"] = float(exits_c or 0)
        else:
            out["insured_count"] = float(self.store.scalar(
                "SELECT COUNT(*) FROM insurance_policies WHERE status='active'", default=0))
            out["epidemic_multiplier"] = self.store.metric_latest("epidemic_multiplier", 1.0)
            fx_vol_c = None
        entrepreneurship = self.e.config.get("entrepreneurship")
        activation_tick = (
            max(0, int(entrepreneurship.get("activation_tick", 0)))
            if isinstance(entrepreneurship, dict) else 0
        )
        if (isinstance(entrepreneurship, dict)
                and ("activation_tick" not in entrepreneurship
                     or tick >= activation_tick)):
            out.update(self._entrepreneurship_metrics(tick))
        if self.semantics_version >= 5:
            out["fx_volume"] = float(
                fx_vol_c if fx_vol_c is not None else self.store.scalar(
                    "SELECT COALESCE(SUM(base_qty),0) FROM fx_trades WHERE tick=?", (tick,), default=0)
            )
        if population is not None:
            out.update(population)
            # Empty denominators are unavailable, not zero unemployment/mood.
            # A current-boundary retry must also remove any earlier value.
            for name in ('unemployment', 'resident_unemployment', 'sentiment', 'resident_sentiment'):
                if name not in out:
                    self.store.execute('DELETE FROM metrics WHERE tick=? AND name=?', (tick, name))
        if population is not None:
            for name, value in out.items():
                # Keep row identities stable on FINALIZE retry. Historical
                # semantics retain their original delete/insert behavior below.
                rows = self.store.query('SELECT id,value FROM metrics WHERE tick=? AND name=?', (tick, name))
                if len(rows) > 1:
                    raise ValueError(f'duplicate current metric snapshot: {name}')
                if rows:
                    if rows[0]['value'] != float(value):
                        self.store.execute('UPDATE metrics SET value=? WHERE id=?', (float(value), rows[0]['id']))
                    continue
                self.store.record_metric(tick, name, float(value))
        elif out:
            if self.semantics_version >= 2:
                names = list(out.keys())
                marks = ",".join("?" for _ in names)
                self.store.execute(
                    f"DELETE FROM metrics WHERE tick=? AND name IN ({marks})",
                    (tick, *names),
                )
            self.store.executemany(
                "INSERT INTO metrics (tick, name, value) VALUES (?,?,?)",
                [(tick, name, float(value)) for name, value in out.items()],
            )
        return out

    def _entrepreneurship_metrics(self, tick: int) -> dict[str, float]:
        idea_clause = "json_type(f.product_json,'$.business_idea')='object'"
        founded = float(self.store.scalar(
            f"SELECT COUNT(*) FROM firms f WHERE {idea_clause}", default=0) or 0)
        active = float(self.store.scalar(
            f"SELECT COUNT(*) FROM firms f WHERE {idea_clause} "
            "AND f.status IN ('private','listed')", default=0) or 0)
        employment = float(self.store.scalar(
            "SELECT COUNT(*) FROM employments e JOIN firms f ON f.id=e.firm_id "
            f"WHERE e.status='active' AND {idea_clause}", default=0) or 0)
        revenue = float(self.store.scalar(
            "SELECT COALESCE(SUM(json_extract(e.payload_json,'$.total_cents')),0) "
            "FROM events e JOIN firms f "
            "ON f.id=CAST(json_extract(e.payload_json,'$.firm_id') AS INTEGER) "
            f"WHERE e.kind='goods_sale' AND e.tick BETWEEN ? AND ? AND {idea_clause}",
            (max(0, tick - 29), tick), default=0) or 0)
        debt = float(self.store.scalar(
            "SELECT COALESCE(SUM(l.outstanding_cents),0) FROM loans l "
            "JOIN firms f ON f.id=l.borrower_id WHERE l.borrower_type='firm' "
            f"AND l.status='active' AND {idea_clause}", default=0) or 0)
        cash = float(self.store.scalar(
            "SELECT COALESCE(SUM(CASE WHEN a.balance_cents>0 THEN a.balance_cents ELSE 0 END),0) "
            "FROM firms f JOIN accounts a ON a.id=f.account_id "
            f"WHERE {idea_clause}", default=0) or 0)
        bankruptcies = float(self.store.scalar(
            f"SELECT COUNT(*) FROM firms f WHERE {idea_clause} AND f.status='bankrupt'",
            default=0) or 0)
        return {
            "entrepreneurial_firms_founded": founded,
            "entrepreneurial_firms_active": active,
            "entrepreneurial_survival_rate": active / founded if founded else 0.0,
            "entrepreneurial_employment": employment,
            "entrepreneurial_revenue_30d": revenue / 100.0,
            "entrepreneurial_leverage_ratio": debt / (cash + debt) if cash + debt > 0 else 0.0,
            "entrepreneurial_bankruptcies": bankruptcies,
        }

    def _market_hhi(self, tick: int) -> float:
        rows = self.store.query(
            "SELECT CAST(json_extract(payload_json,'$.firm_id') AS INTEGER) AS firm_id,"
            "COALESCE(SUM(json_extract(payload_json,'$.total_cents')),0) AS revenue "
            "FROM events WHERE kind='goods_sale' AND tick BETWEEN ? AND ? GROUP BY firm_id",
            (max(0, tick - 29), tick))
        total = sum(max(0, float(row["revenue"] or 0)) for row in rows)
        if total <= 0:
            return 0.0
        return sum((float(row["revenue"] or 0) / total * 100.0) ** 2 for row in rows)

    def _gdp_proxy(self, tick: int) -> float:
        """Final-goods sales for one tick; legacy v1/v2 also included wages."""
        v = self.store.scalar(
            "SELECT COALESCE(SUM(json_extract(payload_json,'$.total_cents')),0) FROM events "
            "WHERE tick=? AND kind='goods_sale'", (tick,), default=0)
        if self.semantics_version >= 3:
            return float(v) / 100.0
        w = self.store.scalar(
            "SELECT COALESCE(SUM(json_extract(payload_json,'$.wage_cents')),0) FROM events "
            "WHERE tick=? AND kind='wage_paid'", (tick,), default=0)
        return (float(v) + float(w)) / 100.0

    def _labor_income(self, tick: int) -> float:
        """Gross cash labor receipts; recognizing or discharging a claim is not income."""
        wages = self.store.scalar(
            "SELECT COALESCE(SUM(json_extract(payload_json,'$.wage_cents')),0) FROM events "
            "WHERE tick=? AND kind='wage_paid'", (tick,), default=0)
        if self.semantics_version >= 20:
            # Earlier payroll credits already appear in wage_paid. Include only
            # new gross collections on compensation awards, once at payment.
            wages += self.store.scalar(
                "SELECT COALESCE(SUM(p.amount_cents),0) FROM legal_award_payments p "
                "JOIN legal_wage_awards w ON w.award_id=p.award_id WHERE p.tick=?",
                (tick,), default=0)
        return float(wages) / 100.0

    def _gdp_proxy_30d(self, tick: int) -> float:
        value = self.store.scalar(
            "SELECT COALESCE(SUM(json_extract(payload_json,'$.total_cents')),0) FROM events "
            "WHERE kind='goods_sale' AND tick BETWEEN ? AND ?",
            (max(1, tick - 29), tick), default=0)
        return float(value) / 100.0

    def _cpi(self) -> float:
        """Fixed genesis-goods basket (base 100), immune to survivor bias."""
        if self.semantics_version >= 2:
            firms = self.store.query(
                "SELECT product_json FROM firms WHERE founded_tick=0 "
                "AND sector NOT IN ('health','insurance') ORDER BY id")
        else:
            firms = self.store.query(
                "SELECT product_json FROM firms "
                "WHERE status IN ('private','listed')")
        prices = []
        for f in firms:
            prod = load_json(f["product_json"], {}) or {}
            p = prod.get("unit_price_cents")
            if p:
                prices.append(int(p))
        if not prices:
            return 100.0
        avg = sum(prices) / len(prices)
        base = self.store.scalar(
            "SELECT value FROM metrics WHERE name='cpi_base' ORDER BY tick LIMIT 1")
        if base is None:
            self.store.record_metric(0, "cpi_base", avg)
            base = avg
        return 100.0 * avg / float(base)

    def _inflation_30d(self, tick: int, cpi_now: float) -> float:
        prev = self.store.metric_at_or_before("cpi", tick - 30, default=0.0)
        return cpi_now / prev - 1.0 if prev > 0 else 0.0

    def _cpi_yoy(self, tick: int, cpi_now: float) -> float:
        if self.semantics_version >= 3:
            if tick < 365:
                raise ValueError("cpi_yoy requires 365 completed ticks")
            prev = self.store.metric_at_or_before("cpi", tick - 365, default=0.0)
            return cpi_now / prev - 1.0 if prev > 0 else 0.0
        prev = self.store.metric_at_or_before("cpi", max(0, tick - 365), default=0.0)
        if prev <= 0:
            prev = self.store.metric_at_or_before("cpi", 0, default=100.0) or 100.0
            span = max(1, tick)
            return ((cpi_now / prev) ** (365.0 / span) - 1.0) if cpi_now > 0 else 0.0
        return cpi_now / prev - 1.0

    def _unemployment(self) -> float:
        labor_force = self.store.scalar(
            "SELECT COUNT(*) FROM agents WHERE alive=1 AND retired=0 AND kind='citizen' "
            "AND age BETWEEN 18 AND 64", default=0)
        if not labor_force:
            return 0.0
        if self.semantics_version >= 7:
            working = self.store.scalar(
                "SELECT COUNT(*) FROM agents a WHERE a.alive=1 AND a.retired=0 "
                "AND a.kind='citizen' AND a.age BETWEEN 18 AND 64 AND ("
                "EXISTS (SELECT 1 FROM employments e WHERE e.agent_id=a.id AND e.status='active') "
                f"OR EXISTS (SELECT 1 FROM {self.e.business_control.table} f WHERE f.{self.e.business_control.column}=a.id "
                "AND f.status<>'bankrupt'))", default=0)
        else:
            employed = self.store.scalar(
                "SELECT COUNT(DISTINCT e.agent_id) FROM employments e "
                "JOIN agents a ON a.id=e.agent_id WHERE e.status='active' "
                "AND a.alive=1 AND a.retired=0 AND a.kind='citizen'", default=0)
            founders = self.store.scalar(
                "SELECT COUNT(DISTINCT f.founder_agent_id) FROM firms f "
                "JOIN agents a ON a.id=f.founder_agent_id WHERE f.status<>'bankrupt' "
                "AND a.alive=1 AND a.retired=0 AND a.kind='citizen'", default=0)
            working = min(int(labor_force), int(employed) + int(founders))
        return max(0.0, 1.0 - working / int(labor_force))

    def _gini(self) -> float:
        citizens = [
            int(aid)
            for (aid,) in self.store.query_tuples(
                "SELECT id FROM agents WHERE alive=1 AND kind='citizen'"
            )
        ]
        n = len(citizens)
        if n == 0:
            return 0.0
        balances: dict[int, int] = {
            int(oid): int(bal or 0)
            for oid, bal in self.store.query_tuples(
                "SELECT owner_id, SUM(balance_cents) FROM accounts "
                "WHERE owner_type='agent' GROUP BY owner_id"
            )
            if oid is not None
        }
        wealth = [max(0, balances.get(cid, 0)) for cid in citizens]
        wealth.sort()
        total = sum(wealth)
        if total == 0:
            return 0.0
        weighted = 0.0
        for i, w in enumerate(wealth, start=1):
            weighted += i * w
        return (2.0 * weighted) / (n * total) - (n + 1.0) / n

    def _sentiment(self) -> float:
        v = self.store.scalar(
            "SELECT AVG(value) FROM beliefs WHERE key='sentiment'", default=0.0)
        return float(v or 0.0)

    def _index_change(self, tick: int, idx_now: float, window: int) -> float:
        prev = self.store.metric_at_or_before("index", max(0, tick - window), default=0.0)
        if prev <= 0:
            return 0.0
        return idx_now / prev - 1.0
