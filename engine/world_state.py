"""In-memory per-tick WorldState read model for fast, deterministic perception.

Hydrates hot simulation tables in one bulk SQL pass at phase boundaries (such as
MORNING) so ContextBuilder, Memory, and Newsroom serve O(1) in-memory lookups
instead of issuing thousands of repetitive SQLite queries per tick.

Contract:
- Strictly read-only projection over committed/in-transaction Store state.
- Explicitly invalidated after every mutating phase so no stale state can leak.
- Can be disabled via ``config["world_state"]["enabled"] = False`` to verify
  exact canonical replay parity against the direct SQLite read path.
"""
from __future__ import annotations

from collections import defaultdict
from typing import Any, Iterable, Optional

from .store import Store, load_json
from .firm_finance import public_listings
from .semantics import FIRM_FINANCE_SEMANTICS_VERSION


class WorldState:
    """In-memory read cache hydrated from Store once per phase boundary."""

    def __init__(self, store: Store, config: Optional[dict] = None):
        self.store = store
        self.config = config or {}
        ws_cfg = self.config.get("world_state") or {}
        self.enabled: bool = bool(ws_cfg.get("enabled", True))
        self.tick: Optional[int] = None
        self.valid: bool = False
        self.version: int = 0

        # Shared world read models
        self.latest_metrics: dict[str, float] = {}
        self.banks_ordered: list[dict[str, Any]] = []
        self.banks_by_id: dict[int, dict[str, Any]] = {}
        self.bank_deposits_by_id: dict[int, int] = {}
        self.firms_ordered: list[dict[str, Any]] = []
        self.firms_by_id: dict[int, dict[str, Any]] = {}
        self.firm_products_by_id: dict[int, dict[str, Any]] = {}
        self.active_firms_by_controller: dict[int, list[dict[str, Any]]] = {}
        self.active_firms_by_founder: dict[int, list[dict[str, Any]]] = {}
        self.all_founder_ids: set[int] = set()
        self.firm_shares_total: dict[int, int] = {}
        self.last_trade_price_by_firm: dict[int, int] = {}
        self.recent_sales_7_by_firm: dict[int, int] = {}
        self.open_jobs: list[dict[str, Any]] = []
        self.ipo_offerings: list[dict[str, Any]] = []
        self.recent_news: list[dict[str, Any]] = []
        self.recent_news_exposures_by_agent: dict[int, list[dict[str, Any]]] = {}
        self.news_exposures_hydrated: bool = False

        # Account & per-agent indexed state
        self.accounts_by_id: dict[int, dict[str, Any]] = {}
        self.agent_accounts: dict[int, list[dict[str, Any]]] = {}
        self.agent_cash_total: dict[int, int] = {}
        self.agent_debt: dict[int, int] = {}
        self.active_employment_by_agent: dict[int, dict[str, Any]] = {}
        self.agent_shares: dict[int, dict[str, int]] = {}
        self.agent_beliefs: dict[int, dict[str, float]] = {}
        self.insured_agent_ids: set[int] = set()
        self.pending_job_offers_by_agent: dict[int, list[dict[str, Any]]] = {}
        self.pending_applications_by_agent: dict[int, set[int]] = {}
        self.rumor_heard_by_agent: dict[int, list[dict[str, Any]]] = {}
        # Compact tuple layout: (id, tick, kind, text, importance, entities_frozenset)
        self.recent_memories_by_agent: dict[int, list[tuple[int, int, str, str, float, frozenset[str]]]] = {}
        self.memories_hydrated_for: set[int] = set()
        self.cohort_agent_ids: Optional[set[int]] = None
        self.unfiled_wage_missed_by_agent: dict[int, dict[str, Any]] = {}
        self.wage_missed_hydrated: bool = False
        # Regional read model (Semantics 7+ living-world decision_context)
        self.regions_by_id: dict[int, tuple[str, str]] = {}
        self.currencies_ordered: list[tuple[str, str, int]] = []
        self.currency_rates_ppm: dict[str, int] = {}
        self.open_fx_orders_by_actor: dict[int, list[dict[str, Any]]] = {}
        self.agent_region_info: dict[int, dict[str, Any]] = {}
        self.regions_hydrated: bool = False

        # Derived shared context view caches (cleared on every hydrate/invalidate)
        self._goods_offers_cache: dict[tuple[int, Optional[str]], list[dict[str, Any]]] = {}
        self._open_jobs_base_cache: dict[Optional[str], list[dict[str, Any]]] = {}
        self._listed_firms_cache: dict[tuple[int, Optional[str]], list[dict[str, Any]]] = {}
        self._public_listings_snapshot: list[dict[str, Any]] | None = None
        self._public_firm_finance = int(self.config.get("engine_semantics_version") or 2) >= FIRM_FINANCE_SEMANTICS_VERSION
        self._bank_views_cache: dict[tuple[str, Optional[int], Optional[str]], list[dict[str, Any]]] = {}
        self._metrics_snapshot_cache: dict[int, dict[str, Any]] = {}
        self._insurance_offer_cache: dict[Optional[str], Optional[dict[str, Any]]] = {}
        self._ipo_offerings_cache: dict[Optional[str], list[dict[str, Any]]] = {}
        self.numeric_claims_cache: dict[int, Optional[frozenset[str]]] = {}
        self.rendered_json_cache: dict[tuple[int, Optional[int]], str] = {}
        self.default_json_cache: dict[int, str] = {}
        self._cached_section_refs: list[Any] = []
        # Persistent incremental non-demoted memory index across ticks.
        self._mem_ent_cache: dict[str, frozenset[str]] = {
            "[]": frozenset(),
            '["self"]': frozenset({"self"}),
        }
        self._mem_store_by_agent: dict[int, list[tuple[int, int, str, str, float, frozenset[str]]]] = {}
        self._mem_max_id: int = 0
        self._mem_demoted_count: int = -1
        self._mem_total_count: int = -1
        self._mem_sum_id: int = -1
        self._mem_demoted_sum_id: int = -1
        self._mem_imp_sum: float = -1.0
        self._mem_content_sig: int = -1
        self._mem_rollback_gen: int = -1
        self._mem_write_gen: int = -1
        self._mem_fts_dirty: int = -1

    def invalidate(self) -> None:
        """Mark the snapshot stale and drop derived caches."""
        self.valid = False
        self.tick = None
        self.memories_hydrated_for.clear()
        self.cohort_agent_ids = None
        self.recent_memories_by_agent.clear()
        self.unfiled_wage_missed_by_agent.clear()
        self.wage_missed_hydrated = False
        self.regions_hydrated = False
        self.regions_by_id.clear()
        self.currencies_ordered.clear()
        self.currency_rates_ppm.clear()
        self.open_fx_orders_by_actor.clear()
        self.agent_region_info.clear()
        self.news_exposures_hydrated = False
        self.recent_news_exposures_by_agent.clear()
        self._goods_offers_cache.clear()
        self._open_jobs_base_cache.clear()
        self._listed_firms_cache.clear()
        self._public_listings_snapshot = None
        self._bank_views_cache.clear()
        self._metrics_snapshot_cache.clear()
        self._insurance_offer_cache.clear()
        self._ipo_offerings_cache.clear()
        self.numeric_claims_cache.clear()
        self.rendered_json_cache.clear()
        self.default_json_cache.clear()
        self._cached_section_refs.clear()

    def is_ready(self, tick: int) -> bool:
        return self.enabled and self.valid and self.tick == int(tick)

    def pin_shared_section(self, obj: Any) -> Any:
        """Keep a shared read-only section alive so its id() is safe for claim caching."""
        self._cached_section_refs.append(obj)
        self.numeric_claims_cache[id(obj)] = None
        return obj

    def hydrate(
        self,
        tick: int,
        *,
        cohort_ids: Optional[Iterable[int]] = None,
        business_control_table: str = "firms",
        business_control_column: str = "founder_agent_id",
        semantics_version: int | None = None,
        include_memories: bool = True,
    ) -> None:
        """Bulk-load the tick's shared and per-agent state in one SQL pass."""
        if semantics_version is None:
            configured = int(self.config.get("engine_semantics_version") or 2)
            semantics_version = configured if configured >= FIRM_FINANCE_SEMANTICS_VERSION else 2
        if not self.enabled:
            self.invalidate()
            self._public_firm_finance = semantics_version >= FIRM_FINANCE_SEMANTICS_VERSION
            return
        tick = int(tick)
        self.invalidate()
        self.tick = tick
        self.version += 1

        s = self.store
        cohort_list = sorted({int(cid) for cid in cohort_ids}) if cohort_ids is not None else None
        narrow_cohort = cohort_list is not None and 0 < len(cohort_list) <= 400
        self.cohort_agent_ids = set(cohort_list) if narrow_cohort else None
        with s.transaction_lock():
            self._public_firm_finance = semantics_version >= FIRM_FINANCE_SEMANTICS_VERSION
            if self._public_firm_finance:
                self._public_listings_snapshot = public_listings(s, tick)
            # 1. Latest metric per name (SQLite bare-column MAX() avoids sorting all rows)
            self.latest_metrics = {
                str(name): float(value)
                for name, value, _ in s.query_tuples(
                    "SELECT name, value, MAX(tick * 1000000000 + id) FROM metrics GROUP BY name"
                )
            }

            # 2. Accounts (narrow to cohort + non-agent accounts when cohort is small)
            accounts_by_id: dict[int, dict[str, Any]] = {}
            agent_accounts: dict[int, list[dict[str, Any]]] = defaultdict(list)
            agent_cash_total: dict[int, int] = defaultdict(int)
            bank_deposits: dict[int, int] = defaultdict(int)
            if narrow_cohort:
                self.bank_deposits_by_id = {
                    int(bid): int(dep or 0)
                    for bid, dep in s.query_tuples(
                        "SELECT bank_id, COALESCE(SUM(balance_cents),0) "
                        "FROM accounts WHERE bank_id IS NOT NULL "
                        "AND kind IN ('checking','savings') GROUP BY bank_id"
                    )
                }
                marks = ",".join("?" for _ in cohort_list)
                acct_rows = s.query_tuples(
                    "SELECT id, owner_type, owner_id, bank_id, kind, balance_cents, currency_code "
                    "FROM accounts WHERE owner_type<>'agent' "
                    f"OR owner_id IN ({marks}) ORDER BY id",
                    cohort_list,
                )
                for aid, otype, oid, bid, kind, bal, currency in acct_rows:
                    aid_int = int(aid)
                    bal_int = int(bal)
                    acc = {
                        "id": aid_int,
                        "owner_type": otype,
                        "owner_id": oid,
                        "bank_id": bid,
                        "kind": kind,
                        "balance_cents": bal_int,
                        "currency_code": currency,
                    }
                    accounts_by_id[aid_int] = acc
                    if otype == "agent" and oid is not None:
                        oid_int = int(oid)
                        agent_accounts[oid_int].append(acc)
                        agent_cash_total[oid_int] += bal_int
            else:
                for aid, otype, oid, bid, kind, bal, currency in s.query_tuples(
                    "SELECT id, owner_type, owner_id, bank_id, kind, balance_cents, currency_code "
                    "FROM accounts ORDER BY id"
                ):
                    aid_int = int(aid)
                    bal_int = int(bal)
                    acc = {
                        "id": aid_int,
                        "owner_type": otype,
                        "owner_id": oid,
                        "bank_id": bid,
                        "kind": kind,
                        "balance_cents": bal_int,
                        "currency_code": currency,
                    }
                    accounts_by_id[aid_int] = acc
                    if otype == "agent" and oid is not None:
                        oid_int = int(oid)
                        agent_accounts[oid_int].append(acc)
                        agent_cash_total[oid_int] += bal_int
                    if bid is not None and kind in ("checking", "savings"):
                        bank_deposits[int(bid)] += bal_int
                self.bank_deposits_by_id = dict(bank_deposits)
            self.accounts_by_id = accounts_by_id
            self.agent_accounts = dict(agent_accounts)
            self.agent_cash_total = dict(agent_cash_total)

            # 3. Banks
            banks_ordered = [dict(r) for r in s.query("SELECT * FROM banks ORDER BY id")]
            self.banks_ordered = banks_ordered
            self.banks_by_id = {int(b["id"]): b for b in banks_ordered}

            # 4. Firms & business control mapping
            firms_ordered = [dict(r) for r in s.query("SELECT * FROM firms ORDER BY id")]
            self.firms_ordered = firms_ordered
            self.firms_by_id = {int(f["id"]): f for f in firms_ordered}
            self.firm_products_by_id = {
                int(f["id"]): (load_json(f["product_json"], {}) or {})
                for f in firms_ordered
            }
            active_by_founder: dict[int, list[dict[str, Any]]] = defaultdict(list)
            all_founders: set[int] = set()
            for f in firms_ordered:
                founder_id = f.get("founder_agent_id")
                if founder_id is not None:
                    fid_int = int(founder_id)
                    all_founders.add(fid_int)
                    if f["status"] != "bankrupt":
                        active_by_founder[fid_int].append(f)
            self.active_firms_by_founder = dict(active_by_founder)
            self.all_founder_ids = all_founders

            if business_control_table == "firms" and business_control_column == "founder_agent_id":
                self.active_firms_by_controller = self.active_firms_by_founder
            else:
                active_by_ctrl: dict[int, list[dict[str, Any]]] = defaultdict(list)
                for r in s.query(
                    f"SELECT * FROM {business_control_table} WHERE status<>'bankrupt' ORDER BY id"
                ):
                    row_dict = dict(r)
                    ctrl_id = row_dict.get(business_control_column)
                    if ctrl_id is not None:
                        active_by_ctrl[int(ctrl_id)].append(row_dict)
                self.active_firms_by_controller = dict(active_by_ctrl)

            # 5. Shares (narrow per-agent rows to waking cohort when small)
            if narrow_cohort:
                self.firm_shares_total = {
                    int(fid): int(total or 0)
                    for fid, total in s.query_tuples(
                        "SELECT firm_id, COALESCE(SUM(qty), 0) FROM shares GROUP BY firm_id"
                    )
                }
                marks = ",".join("?" for _ in cohort_list)
                agent_shares: dict[int, dict[str, int]] = defaultdict(dict)
                for holder_id, firm_id, qty in s.query_tuples(
                    "SELECT holder_id, firm_id, qty FROM shares "
                    f"WHERE holder_type='agent' AND holder_id IN ({marks})",
                    cohort_list,
                ):
                    agent_shares[int(holder_id)][str(int(firm_id))] = int(qty)
                self.agent_shares = dict(agent_shares)
            else:
                firm_shares: dict[int, int] = defaultdict(int)
                agent_shares = defaultdict(dict)
                for holder_type, holder_id, firm_id, qty in s.query_tuples(
                    "SELECT holder_type, holder_id, firm_id, qty FROM shares"
                ):
                    fid = int(firm_id)
                    qty_int = int(qty)
                    firm_shares[fid] += qty_int
                    if holder_type == "agent" and holder_id is not None:
                        agent_shares[int(holder_id)][str(fid)] = qty_int
                self.firm_shares_total = dict(firm_shares)
                self.agent_shares = dict(agent_shares)

            # 6. Last trade price per firm
            self.last_trade_price_by_firm = {
                int(fid): int(price)
                for fid, price in s.query_tuples(
                    "SELECT firm_id, price_cents FROM ("
                    "  SELECT firm_id, price_cents, "
                    "         ROW_NUMBER() OVER (PARTITION BY firm_id ORDER BY id DESC) AS rn "
                    "  FROM trades"
                    ") WHERE rn=1"
                )
            }

            # 7. Recent 7-day goods sales revenue per firm (listed firms only need this)
            has_listed = any(f["status"] == "listed" for f in firms_ordered)
            if has_listed:
                sales_7: dict[int, int] = {}
                for fid, rev in s.query_tuples(
                    "SELECT CAST(json_extract(payload_json,'$.firm_id') AS INTEGER) AS fid, "
                    "COALESCE(SUM(json_extract(payload_json,'$.total_cents')),0) AS rev "
                    "FROM events WHERE kind='goods_sale' AND tick>? GROUP BY fid",
                    (tick - 7,),
                ):
                    if fid is not None:
                        sales_7[int(fid)] = int(rev or 0)
                self.recent_sales_7_by_firm = sales_7
            else:
                self.recent_sales_7_by_firm = {}

            # 8. Open jobs (with pending/negotiating application counts)
            self.open_jobs = [
                dict(r)
                for r in s.query(
                    "SELECT j.*, f.currency_code AS firm_currency, "
                    "COALESCE(f.founder_agent_id, 0) AS firm_founder_id, "
                    "COALESCE(ap_cnt.cnt, 0) AS application_count "
                    "FROM jobs j JOIN firms f ON f.id=j.firm_id "
                    "LEFT JOIN ("
                    "  SELECT job_id, COUNT(*) AS cnt FROM applications "
                    "  WHERE state IN ('pending','negotiating') GROUP BY job_id"
                    ") ap_cnt ON ap_cnt.job_id=j.id "
                    "WHERE j.status='open' ORDER BY j.wage_cents DESC, j.id"
                )
            ]

            # 9. Active agent loans (narrow to waking cohort when small)
            if narrow_cohort:
                marks = ",".join("?" for _ in cohort_list)
                loan_rows = s.query_tuples(
                    "SELECT borrower_id, COALESCE(SUM(outstanding_cents),0) AS debt "
                    f"FROM loans WHERE borrower_type='agent' AND status='active' "
                    f"AND borrower_id IN ({marks}) GROUP BY borrower_id",
                    cohort_list,
                )
            else:
                loan_rows = s.query_tuples(
                    "SELECT borrower_id, COALESCE(SUM(outstanding_cents),0) AS debt "
                    "FROM loans WHERE borrower_type='agent' AND status='active' "
                    "GROUP BY borrower_id"
                )
            self.agent_debt = {int(bid): int(debt or 0) for bid, debt in loan_rows}

            # 10. Active employments (preserve first active row per agent)
            active_emp: dict[int, dict[str, Any]] = {}
            if narrow_cohort:
                marks = ",".join("?" for _ in cohort_list)
                emp_rows = s.query(
                    f"SELECT * FROM employments WHERE status='active' "
                    f"AND agent_id IN ({marks}) ORDER BY id",
                    cohort_list,
                )
            else:
                emp_rows = s.query("SELECT * FROM employments WHERE status='active' ORDER BY id")
            for r in emp_rows:
                aid = int(r["agent_id"])
                if aid not in active_emp:
                    active_emp[aid] = dict(r)
            self.active_employment_by_agent = active_emp

            # 11. Beliefs (narrow to waking cohort when small)
            beliefs: dict[int, dict[str, float]] = defaultdict(dict)
            if narrow_cohort:
                marks = ",".join("?" for _ in cohort_list)
                belief_rows = s.query_tuples(
                    f"SELECT agent_id, key, value FROM beliefs WHERE agent_id IN ({marks})",
                    cohort_list,
                )
            else:
                belief_rows = s.query_tuples("SELECT agent_id, key, value FROM beliefs")
            for aid, key, val in belief_rows:
                beliefs[int(aid)][str(key)] = float(val)
            self.agent_beliefs = dict(beliefs)

            # 12. Active health insurance policies
            if narrow_cohort:
                marks = ",".join("?" for _ in cohort_list)
                ins_rows = s.query_tuples(
                    "SELECT DISTINCT agent_id FROM insurance_policies "
                    f"WHERE status='active' AND agent_id IN ({marks})",
                    cohort_list,
                )
            else:
                ins_rows = s.query_tuples(
                    "SELECT DISTINCT agent_id FROM insurance_policies WHERE status='active'"
                )
            self.insured_agent_ids = {int(aid) for (aid,) in ins_rows}

            # 13. Pending applications & job offers (Semantics >= 6)
            if semantics_version >= 6:
                pending_offers: dict[int, list[dict[str, Any]]] = defaultdict(list)
                for r in s.query(
                    "SELECT jo.id AS offer_id, jo.application_id, jo.wage_cents, "
                    "jo.proposer_agent_id, ap.agent_id, ap.job_id, j.firm_id, j.title, "
                    "j.wage_cents AS posted_wage, f.name AS firm_name, f.currency_code "
                    "FROM job_offers jo "
                    "JOIN applications ap ON ap.id=jo.application_id "
                    "JOIN jobs j ON j.id=ap.job_id "
                    "JOIN firms f ON f.id=j.firm_id "
                    "WHERE jo.status='pending' AND ap.state='negotiating' "
                    "AND jo.proposer_agent_id<>ap.agent_id ORDER BY jo.id"
                ):
                    pending_offers[int(r["agent_id"])].append({
                        "offer_id": int(r["offer_id"]),
                        "application_id": int(r["application_id"]),
                        "job_id": int(r["job_id"]),
                        "firm_id": int(r["firm_id"]),
                        "firm_name": r["firm_name"],
                        "title": r["title"],
                        "posted_wage": int(r["posted_wage"]),
                        "offered_wage": int(r["wage_cents"]),
                        "proposer_agent_id": int(r["proposer_agent_id"]),
                        "currency_code": str(r["currency_code"] or "USD"),
                    })
                self.pending_job_offers_by_agent = dict(pending_offers)

                self.ipo_offerings = [
                    {
                        "offering_id": int(r["offering_id"]),
                        "firm_id": int(r["firm_id"]),
                        "firm_name": r["name"],
                        "shares_offered": int(r["shares_offered"]),
                        "reserve_price": int(r["reserve_price_cents"]),
                        "minimum_subscription_bps": int(r["minimum_subscription_bps"]),
                        "book_demand": int(r["demand"]),
                        "currency_code": str(r["currency_code"] or "USD"),
                    }
                    for r in s.query(
                        "SELECT io.id AS offering_id, io.firm_id, io.shares_offered, "
                        "io.reserve_price_cents, io.minimum_subscription_bps, f.name, f.currency_code, "
                        "COALESCE(SUM(CASE WHEN b.status='open' THEN b.qty ELSE 0 END),0) AS demand "
                        "FROM ipo_offerings io JOIN firms f ON f.id=io.firm_id "
                        "LEFT JOIN ipo_bids b ON b.offering_id=io.id "
                        "WHERE io.status='building' GROUP BY io.id ORDER BY io.id"
                    )
                ]
            else:
                self.pending_job_offers_by_agent = {}
                self.ipo_offerings = []

            pending_apps: dict[int, set[int]] = defaultdict(set)
            if narrow_cohort:
                marks = ",".join("?" for _ in cohort_list)
                app_rows = s.query_tuples(
                    "SELECT agent_id, job_id FROM applications "
                    f"WHERE state IN ('pending','negotiating') AND agent_id IN ({marks})",
                    cohort_list,
                )
            else:
                app_rows = s.query_tuples(
                    "SELECT agent_id, job_id FROM applications WHERE state IN ('pending','negotiating')"
                )
            for aid, jid in app_rows:
                pending_apps[int(aid)].add(int(jid))
            self.pending_applications_by_agent = dict(pending_apps)

            # 14. Recent rumor observations (pre-filtered for _heard)
            rumors_by_agent: dict[int, list[dict[str, Any]]] = defaultdict(list)
            for aid, text, entities_json in s.query_tuples(
                "SELECT agent_id, text, entities_json FROM memories "
                "WHERE tick>=? AND kind='observation' AND entities_json LIKE '%rumor_bank:%'",
                (tick - 1,),
            ):
                ents = load_json(entities_json, []) or []
                rumor_bank = None
                for e in ents:
                    if isinstance(e, str) and e.startswith("rumor_bank:"):
                        rumor_bank = int(e.split(":")[1])
                if rumor_bank is not None:
                    rumors_by_agent[int(aid)].append({"text": text, "rumor_bank": rumor_bank})
            self.rumor_heard_by_agent = dict(rumors_by_agent)

            # 15. Recent news & exposures
            if semantics_version < 4:
                self.recent_news = [
                    {
                        "outlet_id": int(oid),
                        "headline": str(headline or ""),
                        "outlet_name": str(oname),
                        "tone": float(tone),
                    }
                    for oid, headline, oname, tone in s.query_tuples(
                        "SELECT outlet_id, headline, outlet_name, tone "
                        "FROM news_articles WHERE tick>=? ORDER BY tick DESC LIMIT 12",
                        (tick - 1,),
                    )
                ]
                self.news_exposures_hydrated = False
            else:
                self.recent_news = []
                exposures: dict[int, list[dict[str, Any]]] = defaultdict(list)
                for aid, oid, headline, oname, tone in s.query_tuples(
                    "SELECT e.agent_id, n.outlet_id, n.headline, n.outlet_name, n.tone "
                    "FROM information_exposures e "
                    "JOIN information_items i ON i.id=e.item_id "
                    "JOIN news_articles n ON n.id=i.news_article_id "
                    "WHERE e.tick>=? ORDER BY e.tick DESC, e.id DESC",
                    (tick - 1,),
                ):
                    aid_int = int(aid)
                    bucket = exposures[aid_int]
                    if len(bucket) < 12:
                        bucket.append({
                            "outlet_id": int(oid),
                            "headline": str(headline or ""),
                            "outlet_name": str(oname),
                            "tone": float(tone),
                        })
                self.recent_news_exposures_by_agent = dict(exposures)
                self.news_exposures_hydrated = True

            # 16. Regional read model (Semantics 7+ decision_context)
            living_cfg = self.config.get("living_world") or {}
            if semantics_version >= 7 and bool(living_cfg.get("enabled", False)):
                self.regions_by_id = {
                    int(rid): (str(rname), str(ccode or "USD"))
                    for rid, rname, ccode in s.query_tuples(
                        "SELECT id, name, currency_code FROM regions"
                    )
                }
                currencies_ordered: list[tuple[str, str, int]] = []
                currency_rates: dict[str, int] = {}
                for code, name, rate_ppm in s.query_tuples(
                    "SELECT code, name, numeraire_rate_ppm FROM currencies ORDER BY code"
                ):
                    code_s = str(code)
                    rate_i = int(rate_ppm)
                    currencies_ordered.append((code_s, str(name), rate_i))
                    currency_rates[code_s] = rate_i
                self.currencies_ordered = currencies_ordered
                self.currency_rates_ppm = currency_rates

                fx_by_actor: dict[int, list[dict[str, Any]]] = defaultdict(list)
                for oid, actor_id, pair, side, qty_rem, limit_rate in s.query_tuples(
                    "SELECT id, actor_id, pair, side, qty_remaining, limit_rate_ppm "
                    "FROM fx_orders WHERE status='open' ORDER BY tick, seq, id"
                ):
                    aid_int = int(actor_id)
                    bucket = fx_by_actor[aid_int]
                    if len(bucket) < 5:
                        pair_s = str(pair)
                        bucket.append({
                            "order_id": int(oid),
                            "pair": pair_s,
                            "side": str(side),
                            "qty_remaining": int(qty_rem),
                            "limit_rate_ppm": (
                                int(limit_rate) if limit_rate is not None else None
                            ),
                            "cancel_action": {
                                "type": "cancel_fx_orders",
                                "pair": pair_s,
                            },
                        })
                self.open_fx_orders_by_actor = dict(fx_by_actor)

                reg_agents: dict[int, dict[str, Any]] = {}
                if narrow_cohort:
                    marks = ",".join("?" for _ in cohort_list)
                    agent_reg_rows = s.query_tuples(
                        "SELECT id, kind, alive, retired, health, region_id, checking_account_id "
                        f"FROM agents WHERE id IN ({marks})",
                        cohort_list,
                    )
                else:
                    agent_reg_rows = s.query_tuples(
                        "SELECT id, kind, alive, retired, health, region_id, checking_account_id "
                        "FROM agents WHERE alive=1"
                    )
                for aid, kind, alive, retired, health, region_id, chk_id in agent_reg_rows:
                    if not alive or region_id is None:
                        continue
                    reg = self.regions_by_id.get(int(region_id))
                    if reg is None:
                        continue
                    primary_acct_id = (
                        int(chk_id)
                        if chk_id is not None and int(chk_id) in accounts_by_id
                        else None
                    )
                    reg_agents[int(aid)] = {
                        "id": int(aid),
                        "kind": str(kind),
                        "alive": int(alive),
                        "retired": int(retired),
                        "health": health,
                        "region_id": int(region_id),
                        "region_name": reg[0],
                        "currency_code": reg[1],
                        "primary_account_id": primary_acct_id,
                    }
                self.agent_region_info = reg_agents
                self.regions_hydrated = True

            # 17. Incrementally sync non-demoted memories in memory (avoids rescanning all ticks)
            if include_memories and cohort_list is not None:
                self._sync_memory_store(s)
                cids = set(cohort_list)
                self.recent_memories_by_agent = {
                    cid: self._mem_store_by_agent.get(cid, [])
                    for cid in cids
                }
                self.memories_hydrated_for = cids

            # 17. Preload first unfiled wage_missed event per agent (Semantics 7..19)
            if 7 <= semantics_version < 20:
                wage_missed: dict[int, dict[str, Any]] = {}
                for r in s.query(
                    "SELECT e.id, e.payload_json, "
                    "CAST(json_extract(e.payload_json,'$.agent_id') AS INTEGER) AS aid "
                    "FROM events e "
                    "WHERE e.kind='wage_missed' "
                    "AND e.id NOT IN ("
                    "SELECT CAST(json_extract(m.metadata_json,'$.source_event_id') AS INTEGER) "
                    "FROM legal_matters m "
                    "WHERE json_extract(m.metadata_json,'$.source_event_id') IS NOT NULL"
                    ") ORDER BY e.id"
                ):
                    aid = r["aid"]
                    if aid is not None:
                        aid_int = int(aid)
                        if aid_int not in wage_missed:
                            wage_missed[aid_int] = {
                                "id": int(r["id"]),
                                "payload_json": r["payload_json"],
                            }
                self.unfiled_wage_missed_by_agent = wage_missed
                self.wage_missed_hydrated = True

        self.valid = True

    def on_summaries_demoted(self, agent_id: int, start_tick: int, end_tick: int, demoted_rows: int) -> None:
        """Update the persistent in-memory store when weekly_rollup demotes daily summaries."""
        if self._mem_total_count < 0 or self._mem_demoted_count < 0 or demoted_rows <= 0:
            return
        aid = int(agent_id)
        bucket = self._mem_store_by_agent.get(aid)
        if bucket is None or len(bucket) >= 200:
            # If the agent's window was truncated at 200 items (or absent),
            # removing demoted rows could expose older items beyond 200.
            self._mem_demoted_count = -1
            return
        kept = []
        removed_count = 0
        removed_id_sum = 0
        for item in bucket:
            if item[2] == "summary" and start_tick <= item[1] <= end_tick:
                removed_count += 1
                removed_id_sum += int(item[0])
            else:
                kept.append(item)
        if removed_count != int(demoted_rows):
            # SQL demoted a different number of rows than our in-memory window;
            # force a clean full resync on next hydrate.
            self._mem_demoted_count = -1
            return
        self._mem_store_by_agent[aid] = kept
        self._mem_demoted_count += int(demoted_rows)
        self._mem_demoted_sum_id += removed_id_sum

    def _parse_entities_cached(self, raw_ents: Any) -> frozenset[str]:
        if not raw_ents or raw_ents == "[]":
            return frozenset()
        ents = self._mem_ent_cache.get(raw_ents)
        if ents is not None:
            return ents
        parsed = frozenset(load_json(raw_ents, ()) or ())
        if len(self._mem_ent_cache) < 4096:
            self._mem_ent_cache[raw_ents] = parsed
        return parsed

    def _sync_memory_store(self, s: Store) -> None:
        """Keep per-agent top-200 non-demoted memories synced incrementally by id."""
        stats = s.query_tuples(
            "SELECT COALESCE(MAX(id), 0), COUNT(*), COALESCE(SUM(demoted), 0), "
            "COALESCE(SUM(id), 0), "
            "COALESCE(SUM(CASE WHEN demoted=1 THEN id ELSE 0 END), 0), "
            "COALESCE(SUM(importance), 0.0), "
            "COALESCE(SUM(LENGTH(text) + LENGTH(COALESCE(entities_json,'')) + LENGTH(kind) + tick), 0) "
            "FROM memories"
        )[0]
        max_id, total_count, demoted_count, sum_id, demoted_sum_id, imp_sum, content_sig = (
            int(stats[0]), int(stats[1]), int(stats[2]), int(stats[3]),
            int(stats[4]), float(stats[5]), int(stats[6]),
        )
        rb_gen = int(getattr(s, "_rollback_generation", 0))
        write_gen = int(getattr(s, "_memories_write_gen", 0))
        fts_dirty_row: list[tuple] = []
        if getattr(self, "_has_fts_state", True):
            try:
                fts_dirty_row = s.query_tuples(
                    "SELECT dirty FROM memories_fts_state WHERE id=1"
                )
            except Exception:
                self._has_fts_state = False
        fts_dirty = int(fts_dirty_row[0][0]) if fts_dirty_row else 0
        need_full = (
            self._mem_demoted_count != demoted_count
            or self._mem_demoted_sum_id != demoted_sum_id
            or total_count < self._mem_total_count
            or max_id < self._mem_max_id
            or self._mem_total_count < 0
            or rb_gen != self._mem_rollback_gen
            or write_gen != self._mem_write_gen
            or (fts_dirty == 1 and self._mem_fts_dirty == 0)
            or (
                max_id == self._mem_max_id
                and (
                    total_count != self._mem_total_count
                    or sum_id != self._mem_sum_id
                    or abs(imp_sum - self._mem_imp_sum) > 1e-9
                    or content_sig != self._mem_content_sig
                )
            )
        )
        if need_full:
            by_agent: dict[int, list[tuple[int, int, str, str, float, frozenset[str]]]] = defaultdict(list)
            for mid, aid, m_tick, m_kind, m_text, m_imp, raw_ents in s.query_tuples(
                "SELECT id, agent_id, tick, kind, text, importance, entities_json "
                "FROM memories WHERE demoted=0 ORDER BY tick DESC, id ASC"
            ):
                aid_int = int(aid)
                bucket = by_agent[aid_int]
                if len(bucket) < 200:
                    bucket.append((
                        int(mid), int(m_tick), str(m_kind), str(m_text),
                        float(m_imp), self._parse_entities_cached(raw_ents),
                    ))
            self._mem_store_by_agent = dict(by_agent)
            self._mem_max_id = max_id
            self._mem_total_count = total_count
            self._mem_demoted_count = demoted_count
            self._mem_sum_id = sum_id
            self._mem_demoted_sum_id = demoted_sum_id
            self._mem_imp_sum = imp_sum
            self._mem_content_sig = content_sig
            self._mem_rollback_gen = rb_gen
            self._mem_write_gen = write_gen
            self._mem_fts_dirty = fts_dirty
            return

        if max_id == self._mem_max_id:
            return

        added_rows = s.query_tuples(
            "SELECT id, agent_id, tick, kind, text, importance, entities_json, demoted "
            "FROM memories WHERE id > ? ORDER BY tick DESC, id ASC",
            (self._mem_max_id,),
        )
        added_sum_id = 0
        added_imp_sum = 0.0
        added_content_sig = 0
        for mid, _aid, m_tick, m_kind, m_text, m_imp, raw_ents, _m_dem in added_rows:
            added_sum_id += int(mid)
            added_imp_sum += float(m_imp)
            added_content_sig += (
                len(str(m_text)) + len(str(raw_ents or "")) + len(str(m_kind)) + int(m_tick)
            )
        if (
            self._mem_total_count + len(added_rows) != total_count
            or self._mem_sum_id + added_sum_id != sum_id
            or abs((self._mem_imp_sum + added_imp_sum) - imp_sum) > 1e-6
            or self._mem_content_sig + added_content_sig != content_sig
        ):
            # Older rows were modified/deleted alongside inserts; resync cleanly.
            self._mem_total_count = -1
            self._sync_memory_store(s)
            return
        touched: dict[int, list[tuple[int, int, str, str, float, frozenset[str]]]] = defaultdict(list)
        for mid, aid, m_tick, m_kind, m_text, m_imp, raw_ents, m_demoted in added_rows:
            if m_demoted:
                continue
            touched[int(aid)].append((
                int(mid), int(m_tick), str(m_kind), str(m_text),
                float(m_imp), self._parse_entities_cached(raw_ents),
            ))
        for aid_int, new_items in touched.items():
            existing = self._mem_store_by_agent.get(aid_int)
            if not existing:
                self._mem_store_by_agent[aid_int] = new_items[:200]
            elif new_items[-1][1] > existing[0][1]:
                # Common monotonic tick append: prepend without resorting.
                combined = new_items + existing
                self._mem_store_by_agent[aid_int] = combined[:200]
            else:
                combined = new_items + existing
                combined.sort(key=lambda t: (-t[1], t[0]))
                self._mem_store_by_agent[aid_int] = combined[:200]
        self._mem_max_id = max_id
        self._mem_total_count = total_count
        self._mem_demoted_count = demoted_count
        self._mem_sum_id = sum_id
        self._mem_demoted_sum_id = demoted_sum_id
        self._mem_imp_sum = imp_sum
        self._mem_content_sig = content_sig
        self._mem_rollback_gen = rb_gen
        self._mem_write_gen = write_gen
        self._mem_fts_dirty = fts_dirty

    # ── O(1) read helpers ────────────────────────────────────────────────────

    def metric_latest(self, name: str, default: Any = 0.0) -> Any:
        if name in self.latest_metrics:
            return self.latest_metrics[name]
        return default

    def policy_rate_bps(self) -> int:
        return int(self.metric_latest("policy_rate", 500.0))

    def account_balance(self, account_id: int) -> Optional[int]:
        acc = self.accounts_by_id.get(int(account_id))
        return int(acc["balance_cents"]) if acc is not None else None

    def bank_reserve_ratio(self, bank_id: int) -> float:
        b = self.banks_by_id.get(int(bank_id))
        if b is None:
            return 0.0
        deposits = self.bank_deposits_by_id.get(int(bank_id), 0)
        if deposits <= 0:
            return 1.0
        reserves = self.account_balance(int(b["reserve_account_id"])) or 0
        return reserves / deposits

    def agent_checking_account(
        self,
        agent_row: Any,
        *,
        local_currency_action_surfaces: bool,
    ) -> Optional[dict[str, Any]]:
        agent_id = int(agent_row["id"])
        if local_currency_action_surfaces:
            chk_id = agent_row["checking_account_id"]
            if chk_id is not None:
                acc = self.accounts_by_id.get(int(chk_id))
                if (
                    acc is not None
                    and acc["owner_type"] == "agent"
                    and int(acc["owner_id"]) == agent_id
                ):
                    return acc
            for acc in self.agent_accounts.get(agent_id, ()):
                if acc["kind"] == "checking":
                    return acc
            return None
        best = None
        for acc in self.agent_accounts.get(agent_id, ()):
            if acc["kind"] != "checking":
                continue
            if best is None or acc["balance_cents"] > best["balance_cents"]:
                best = acc
        return best

    def agent_savings_balance(self, agent_row: Any) -> int:
        sav_id = agent_row["savings_account_id"]
        if sav_id is None:
            return 0
        acc = self.accounts_by_id.get(int(sav_id))
        if (
            acc is not None
            and acc["owner_type"] == "agent"
            and int(acc["owner_id"]) == int(agent_row["id"])
            and acc["kind"] == "savings"
        ):
            return int(acc["balance_cents"])
        return 0

    def agent_net_worth(self, agent_id: int) -> int:
        aid = int(agent_id)
        if self.cohort_agent_ids is not None and aid not in self.cohort_agent_ids:
            cash = int(self.store.scalar(
                "SELECT COALESCE(SUM(balance_cents),0) FROM accounts "
                "WHERE owner_type='agent' AND owner_id=?", (aid,), default=0))
            debt = int(self.store.scalar(
                "SELECT COALESCE(SUM(outstanding_cents),0) FROM loans "
                "WHERE borrower_type='agent' AND borrower_id=? AND status='active'",
                (aid,), default=0))
            return cash - debt
        return self.agent_cash_total.get(aid, 0) - self.agent_debt.get(aid, 0)

    def agent_beliefs_copy(self, agent_id: int) -> dict[str, float]:
        return dict(self.agent_beliefs.get(int(agent_id), {}))

    def controller_firm(self, agent_id: int, firm_id: Optional[int] = None) -> Optional[dict[str, Any]]:
        firms = self.active_firms_by_controller.get(int(agent_id))
        if not firms:
            return None
        if firm_id is None:
            return firms[0]
        target = int(firm_id)
        for f in firms:
            if int(f["id"]) == target:
                return f
        return None

    def goods_offers(self, semantics_version: int, currency_code: Optional[str] = None) -> list[dict[str, Any]]:
        key = (int(semantics_version), currency_code)
        cached = self._goods_offers_cache.get(key)
        if cached is not None:
            return cached
        min_inv = 1 if semantics_version >= 2 else 0
        firms = [
            f for f in self.firms_ordered
            if f["status"] in ("private", "listed")
            and int(f["inventory"]) >= min_inv
            and (currency_code is None or f["currency_code"] == currency_code)
        ]
        firms.sort(key=lambda f: (-int(f["inventory"]), int(f["id"])))
        out = []
        for f in firms:
            fid = int(f["id"])
            prod = self.firm_products_by_id.get(fid, {})
            offer: dict[str, Any] = {
                "firm_id": fid,
                "product": prod.get("product", "goods"),
                "price": int(prod.get("unit_price_cents", 500)),
                "inventory": int(f["inventory"]),
            }
            if currency_code is not None:
                offer["currency_code"] = str(f["currency_code"] or "USD")
            out.append(offer)
        self._goods_offers_cache[key] = self.pin_shared_section(out)
        return out

    def open_jobs_for(
        self,
        currency_code: Optional[str] = None,
        *,
        applicant_agent_id: Optional[int] = None,
    ) -> list[dict[str, Any]]:
        app_id = int(applicant_agent_id) if applicant_agent_id is not None else None
        is_founder = app_id is not None and app_id in self.all_founder_ids
        if not is_founder:
            cached = self._open_jobs_base_cache.get(currency_code)
            if cached is not None:
                return cached
        out = []
        for j in self.open_jobs:
            if currency_code is not None and j["firm_currency"] != currency_code:
                continue
            if is_founder and int(j["firm_founder_id"]) == app_id:
                continue
            item: dict[str, Any] = {
                "job_id": int(j["id"]),
                "firm_id": int(j["firm_id"]),
                "title": j["title"],
                "wage": int(j["wage_cents"]),
                "application_count": int(j["application_count"]),
            }
            if currency_code is not None:
                item["currency_code"] = str(j["firm_currency"] or "USD")
            out.append(item)
            if len(out) >= 20:
                break
        if not is_founder:
            self._open_jobs_base_cache[currency_code] = self.pin_shared_section(out)
        return out

    def listed_firms(self, tick: int, currency_code: Optional[str] = None) -> list[dict[str, Any]]:
        key = (int(tick), currency_code)
        cached = self._listed_firms_cache.get(key)
        if cached is not None:
            return cached
        if self._public_firm_finance:
            snapshots = (self._public_listings_snapshot if self.tick == int(tick) and self._public_listings_snapshot is not None
                         else public_listings(self.store, tick))
            out = [row for row in snapshots if currency_code is None or row["currency_code"] == currency_code]
            self._listed_firms_cache[key] = self.pin_shared_section(out)
            return out
        out = []
        for f in self.firms_ordered:
            if f["status"] != "listed":
                continue
            if currency_code is not None and f["currency_code"] != currency_code:
                continue
            fid = int(f["id"])
            prod = self.firm_products_by_id.get(fid, {})
            shares = self.firm_shares_total.get(fid, 0)
            cash = self.account_balance(int(f["account_id"])) or 0
            last_price = self.last_trade_price_by_firm.get(fid)
            if last_price is None:
                metric_price = self.latest_metrics.get(f"stock:{fid}")
                if metric_price is not None:
                    last_price = int(metric_price)
            item: dict[str, Any] = {
                "firm_id": fid,
                "name": f["name"],
                "last_price": last_price,
                "book_value_per_share": round(cash / shares) if shares else None,
                "cash": cash,
                "inventory": int(f["inventory"]),
                "goods_price": int(prod.get("unit_price_cents", 500)),
                "recent_revenue_7": self.recent_sales_7_by_firm.get(fid, 0),
            }
            if currency_code is not None:
                item["currency_code"] = str(f["currency_code"] or "USD")
            out.append(item)
        self._listed_firms_cache[key] = self.pin_shared_section(out)
        return out

    def bank_views(
        self,
        visibility: str,
        *,
        semantics_version: int,
        own_bank_id: Optional[int] = None,
        currency_code: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        key = (visibility, own_bank_id, currency_code)
        cached = self._bank_views_cache.get(key)
        if cached is not None:
            return cached
        out = []
        for b in self.banks_ordered:
            if currency_code is not None and b["currency_code"] != currency_code:
                continue
            bid = int(b["id"])
            view: dict[str, Any] = {"id": bid, "name": b["name"], "status": b["status"]}
            if currency_code is not None:
                view["currency_code"] = str(b["currency_code"] or "USD")
            if semantics_version >= 7:
                reserve_ratio = self.bank_reserve_ratio(bid)
                requirement = int(b["reserve_requirement_bps"] or 0) / 10_000.0
                buffer = reserve_ratio - requirement
                if b["status"] != "open":
                    confidence_signal = "failed"
                elif buffer < 0:
                    confidence_signal = "critical"
                elif buffer < 0.05:
                    confidence_signal = "strained"
                elif buffer < 0.20:
                    confidence_signal = "stable"
                else:
                    confidence_signal = "strong"
                view["confidence_signal"] = confidence_signal
            if visibility == "full_balance_sheet" or bid == own_bank_id:
                view["reserve_ratio"] = round(self.bank_reserve_ratio(bid), 4)
            out.append(view)
        self._bank_views_cache[key] = self.pin_shared_section(out)
        return out

    def insurance_offer(
        self,
        health_cfg: dict[str, Any],
        currency_code: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        if currency_code in self._insurance_offer_cache:
            return self._insurance_offer_cache[currency_code]
        insurer = None
        for f in self.firms_ordered:
            if (
                f["sector"] == "insurance"
                and f["status"] != "bankrupt"
                and (currency_code is None or f["currency_code"] == currency_code)
            ):
                insurer = f
                break
        if insurer is None:
            self._insurance_offer_cache[currency_code] = None
            return None
        offer = {
            "insurer_firm_id": int(insurer["id"]),
            "insurer": insurer["name"],
            "premium": int(health_cfg["premium_cents"]),
            "coverage_bps": int(health_cfg["coverage_bps"]),
            "interval_ticks": int(health_cfg["premium_interval_ticks"]),
        }
        self._insurance_offer_cache[currency_code] = self.pin_shared_section(offer)
        return offer

    def ipo_offerings_for(self, currency_code: Optional[str] = None) -> list[dict[str, Any]]:
        cached = self._ipo_offerings_cache.get(currency_code)
        if cached is not None:
            return cached
        if currency_code is None:
            out = list(self.ipo_offerings)
        else:
            out = [o for o in self.ipo_offerings if o["currency_code"] == currency_code]
        self._ipo_offerings_cache[currency_code] = self.pin_shared_section(out)
        return out

    def inflation_signal(self, semantics_version: int, target_inflation: float) -> float:
        if semantics_version < 3:
            return float(self.metric_latest("cpi_yoy", target_inflation))
        yoy = self.metric_latest("cpi_yoy", None)
        if yoy is not None:
            return max(-0.5, min(0.5, float(yoy)))
        change_30d = self.metric_latest("inflation_30d", None)
        if change_30d is not None:
            return max(-0.5, min(0.5, 12.0 * float(change_30d)))
        return float(target_inflation)

    def metrics_snapshot(self, semantics_version: int, target_inflation: float) -> dict[str, Any]:
        cached = self._metrics_snapshot_cache.get(int(semantics_version))
        if cached is not None:
            return cached
        names = (
            "cpi", "cpi_yoy", "inflation_30d", "unemployment", "index",
            "index_change_10", "gdp_proxy", "gdp_proxy_30d", "labor_income",
            "money_supply", "gini", "sentiment", "policy_rate",
        )
        if semantics_version < 3:
            out = {n: float(self.metric_latest(n, 0.0)) for n in names}
        else:
            out = {}
            for name in names:
                value = self.metric_latest(name, None)
                if value is not None:
                    out[name] = float(value)
            out["inflation_signal"] = self.inflation_signal(semantics_version, target_inflation)
        self._metrics_snapshot_cache[int(semantics_version)] = self.pin_shared_section(out)
        return out
