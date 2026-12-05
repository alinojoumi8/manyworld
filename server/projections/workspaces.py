"""Deterministic, ordinary-observer projections for route-native World OS workspaces."""
from __future__ import annotations

from typing import Any

from communications.policy import (
    CommunicationPolicy,
    MessageField,
    Principal,
)
from engine.civic_authority import agency_leaders_before_death
from engine.packs.constitutional_rules import (
    GovernableParameterRegistry,
    build_rule_revision_markers,
    effective_unseal_lag_as_of,
    list_rule_revisions,
)
from engine.store import load_json
from .construction import construction_projects_as_of, hidden_home_place_ids
from .legal_relief import monetary_relief_as_of


def _dicts(rows) -> list[dict[str, Any]]:
    return [dict(row) for row in rows]


def _json_fields(row: dict[str, Any], *fields: str) -> dict[str, Any]:
    for field in fields:
        if field in row:
            row[field.removesuffix("_json")] = load_json(row.pop(field), {} if field != "source_event_ids_json" else [])
    return row


def _config(store) -> dict[str, Any]:
    return load_json(store.get_meta()["config_json"], {}) or {}


def _firm_status(row: dict[str, Any], as_of_tick: int) -> str:
    bankrupt = row.get("bankrupt_tick")
    listed = row.get("listed_tick")
    if bankrupt is not None and int(bankrupt) <= as_of_tick:
        return "bankrupt"
    if listed is not None and int(listed) <= as_of_tick:
        return "listed"
    return "private"


def _balances_as_of(store, account_ids, as_of_tick: int) -> dict[int, int]:
    relevant = sorted({int(account_id) for account_id in account_ids
                       if account_id is not None})
    if not relevant:
        return {}
    balances: dict[int, int] = {}
    for start in range(0, len(relevant), 500):
        chunk = relevant[start:start + 500]
        placeholders = ",".join("?" for _ in chunk)
        balances.update({
            int(row["account_id"]): int(row["balance"])
            for row in store.query(
                "SELECT account_id,COALESCE(SUM(delta_cents),0) AS balance "
                f"FROM ledger_entries WHERE tick<=? AND account_id IN ({placeholders}) "
                "GROUP BY account_id",
                (int(as_of_tick), *chunk),
            )
        })
    return balances


def _mask_future_ticks(row: dict[str, Any], as_of_tick: int, *fields: str) -> None:
    for field in fields:
        value = row.get(field)
        if value is not None and int(value) > int(as_of_tick):
            row[field] = None


def _settlement_as_of(settlement: Any, as_of_tick: int) -> Any:
    """Hide settlement facts that were only written after ``as_of_tick``.

    ``settlement_json`` is rewritten in place when an offer is made and again
    when it is accepted, so a historical view must not reveal a later offer or
    its acceptance and enforcement.
    """
    if not isinstance(settlement, dict) or not settlement:
        return settlement
    offered = settlement.get("offered_tick")
    if offered is not None and int(offered) > int(as_of_tick):
        return {}
    accepted = settlement.get("accepted_tick")
    if accepted is not None and int(accepted) > int(as_of_tick):
        visible = {
            key: value for key, value in settlement.items()
            if key not in {"accepted_tick", "accepted_by", "enforcement"}
        }
        visible["status"] = "offered"
        return visible
    return settlement


def _firms_as_of(store, as_of_tick: int) -> list[dict[str, Any]]:
    rows = _dicts(store.query(
        "SELECT f.id,f.name,f.sector,f.account_id,f.founded_tick,f.listed_tick,"
        "f.bankrupt_tick,f.region_id,r.name AS region_name,r.currency_code "
        "FROM firms f LEFT JOIN regions r ON r.id=f.region_id "
        "WHERE f.founded_tick<=? ORDER BY f.id", (int(as_of_tick),)))
    employment = {
        int(row["firm_id"]): int(row["n"])
        for row in store.query(
            "SELECT firm_id,COUNT(*) AS n FROM employments WHERE start_tick<=? "
            "AND (end_tick IS NULL OR end_tick>?) GROUP BY firm_id",
            (int(as_of_tick), int(as_of_tick)))
    }
    balances = _balances_as_of(
        store, (row.get("account_id") for row in rows), as_of_tick)
    result = []
    for row in rows:
        status = _firm_status(row, as_of_tick)
        _mask_future_ticks(row, as_of_tick, "listed_tick", "bankrupt_tick")
        account_id = row.pop("account_id", None)
        row["status"] = status
        row["active"] = status != "bankrupt"
        row["employees"] = employment.get(int(row["id"]), 0)
        row["balance_cents"] = balances.get(int(account_id), 0) if account_id is not None else None
        result.append(row)
    return result


def build_world_map_geography(store, *, as_of_tick: int) -> dict:
    """Resolve regional counts and residence from the same historical boundary."""
    tick = int(as_of_tick)
    agents = _dicts(store.query(
        "SELECT id,region_id FROM agents WHERE arrived_tick<=? "
        "AND (died_tick IS NULL OR died_tick>?) ORDER BY id", (tick, tick)))
    from .population import population_at
    cohort = population_at(store, tick)
    agent_regions = _agent_regions_at(store, agents, tick, population=cohort)
    population: dict[int, int] = {}
    for region_id in agent_regions.values():
        if region_id is not None:
            population[region_id] = population.get(region_id, 0) + 1
    firms = {int(row["region_id"]): int(row["n"]) for row in store.query(
        "SELECT f.region_id,COUNT(*) AS n FROM firms f WHERE f.region_id IS NOT NULL "
        "AND f.founded_tick<=? AND (f.bankrupt_tick IS NULL OR f.bankrupt_tick>?) "
        "AND NOT EXISTS (SELECT 1 FROM mergers m WHERE m.target_firm_id=f.id "
        "AND m.closed_tick IS NOT NULL AND m.closed_tick<=?) GROUP BY f.region_id",
        (tick, tick, tick))}
    regions = []
    for row in store.query("SELECT * FROM regions ORDER BY id"):
        if dict(row).get("created_tick", 0) > tick:
            continue
        region = dict(row)
        region.update(specialization=load_json(region.get("specialization_json"), []),
                      population=population.get(int(row["id"]), 0),
                      firms=firms.get(int(row["id"]), 0))
        regions.append(region)
    return {"regions": regions, "agent_regions": agent_regions,
            **({"population": cohort} if cohort is not None else {})}


def build_world_map_organizations(store, *, as_of_tick: int) -> list[dict[str, Any]]:
    """Project active firms with one bounded historical map location query."""
    tick = int(as_of_tick)
    rows = _dicts(store.query(
        "SELECT f.id,f.name,f.sector,f.founded_tick,f.listed_tick,f.bankrupt_tick,"
        "f.region_id,r.x AS region_x,r.y AS region_y,p.id AS place_id,"
        "p.name AS place_name,p.x AS place_x,p.y AS place_y "
        "FROM firms f LEFT JOIN regions r ON r.id=f.region_id "
        "LEFT JOIN places p ON p.id=(SELECT p2.id FROM places p2 "
        "WHERE p2.owner_type='firm' AND p2.owner_id=f.id "
        "AND p2.kind IN ('firm_workplace','workplace') "
        "AND p2.created_tick<=? AND (p2.closed_tick IS NULL OR p2.closed_tick>?) "
        "ORDER BY p2.created_tick DESC,p2.id DESC LIMIT 1) "
        "WHERE f.founded_tick<=? ORDER BY f.id",
        (tick, tick, tick),
    ))
    organizations = []
    for row in rows:
        status = _firm_status(row, tick)
        if status == "bankrupt":
            continue
        organizations.append({
            "id": int(row["id"]),
            "name": row["name"],
            "sector": row["sector"],
            "status": status,
            "region_id": row["region_id"],
            "place_id": row["place_id"],
            "place_name": row["place_name"],
            "x": row["place_x"] if row["place_x"] is not None else row["region_x"],
            "y": row["place_y"] if row["place_y"] is not None else row["region_y"],
        })
    return organizations


def _banks_as_of(store, as_of_tick: int) -> list[dict[str, Any]]:
    # Banks are genesis institutions; the schema has no creation tick to filter.
    rows = _dicts(store.query(
        "SELECT b.id,b.name,b.reserve_account_id,b.equity_account_id,"
        "b.reserve_requirement_bps,b.failed_tick,b.region_id,r.name AS region_name,"
        "b.currency_code FROM banks b LEFT JOIN regions r ON r.id=b.region_id "
        "ORDER BY b.id"))
    balances = _balances_as_of(
        store,
        (account_id for row in rows
         for account_id in (row.get("reserve_account_id"), row.get("equity_account_id"))),
        as_of_tick,
    )
    for row in rows:
        failed = row.pop("failed_tick", None)
        row["status"] = "failed" if failed is not None and int(failed) <= as_of_tick else "open"
        row["active"] = row["status"] == "open"
        reserve_id = row.pop("reserve_account_id")
        equity_id = row.pop("equity_account_id")
        row["reserve_cents"] = (
            balances.get(int(reserve_id), 0) if reserve_id is not None else None)
        row["equity_cents"] = (
            balances.get(int(equity_id), 0) if equity_id is not None else None)
    return rows


def _agent_regions_at(
    store, agents: list[dict[str, Any]], as_of_tick: int,
    *, population: dict | None = None,
) -> dict[int, int | None]:
    tick = int(as_of_tick)
    from .population import population_at, resident_regions_at
    cohort = population if population is not None else population_at(store, tick)
    if cohort is not None:
        return resident_regions_at(store, agents, tick, cohort)
    result = {
        int(agent["id"]): (
            int(agent["region_id"]) if agent.get("region_id") is not None else None
        )
        for agent in agents
    }
    # Rejected migrations also carry a ``completed_tick`` (the tick the request
    # was refused), so only ``completed`` rows may move a citizen.
    completed = store.query(
        "SELECT agent_id,destination_region_id FROM ("
        "SELECT agent_id,destination_region_id,ROW_NUMBER() OVER ("
        "PARTITION BY agent_id ORDER BY completed_tick DESC,id DESC) AS position "
        "FROM migrations WHERE status='completed' "
        "AND completed_tick IS NOT NULL AND completed_tick<=?) "
        "WHERE position=1",
        (tick,),
    )
    completed_agents = set()
    for row in completed:
        agent_id = int(row["agent_id"])
        if agent_id in result:
            result[agent_id] = int(row["destination_region_id"])
            completed_agents.add(agent_id)
    future = store.query(
        "SELECT agent_id,origin_region_id FROM ("
        "SELECT agent_id,origin_region_id,ROW_NUMBER() OVER ("
        "PARTITION BY agent_id ORDER BY completed_tick,id) AS position "
        "FROM migrations WHERE status='completed' AND completed_tick>?) WHERE position=1",
        (tick,),
    )
    for row in future:
        agent_id = int(row["agent_id"])
        if agent_id in result and agent_id not in completed_agents:
            result[agent_id] = int(row["origin_region_id"])
    return result


def build_world_flows(store, *, as_of_tick: int) -> list[dict[str, Any]]:
    """Project bounded migration and trade paths at one historical tick."""
    tick = int(as_of_tick)
    migrations = _dicts(store.query(
        "SELECT id,agent_id,origin_region_id,destination_region_id,tick,completed_tick,status "
        "FROM (SELECT id,agent_id,origin_region_id,destination_region_id,"
        "requested_tick AS tick,completed_tick,status FROM migrations "
        "WHERE requested_tick<=? ORDER BY requested_tick DESC,id DESC LIMIT 100) "
        "ORDER BY tick,id",
        (tick,)))
    for migration in migrations:
        if (migration["completed_tick"] is not None
                and int(migration["completed_tick"]) > tick):
            migration.update({"completed_tick": None, "status": "pending"})
    shipments = _dicts(store.query(
        "SELECT id,tick,exporter_firm_id,importer_firm_id,origin_region_id,"
        "destination_region_id,quantity,invoice_cents,invoice_currency,arrival_tick,status "
        "FROM (SELECT id,created_tick AS tick,exporter_firm_id,importer_firm_id,"
        "origin_region_id,destination_region_id,quantity,invoice_cents,invoice_currency,"
        "arrival_tick,status FROM trade_shipments WHERE created_tick<=? "
        "ORDER BY created_tick DESC,id DESC LIMIT 100) ORDER BY tick,id", (tick,)))
    for shipment in shipments:
        if (shipment["arrival_tick"] is None
                or int(shipment["arrival_tick"]) > tick):
            shipment.update({"arrival_tick": None, "status": "in_transit"})
    return [
        {"kind": "migration", **row} for row in migrations
    ] + [
        {"kind": "trade", **row} for row in shipments
    ]


def build_world_workspace(store, *, as_of_tick: int) -> dict:
    tick = int(as_of_tick)
    from .population import population_at, population_counts, resident_presence_at
    cohort = population_at(store, tick)
    regions = [_json_fields(row, "specialization_json") for row in _dicts(store.query(
        "SELECT id,region_key,name,currency_code,population_target,specialization_json,x,y,"
        "legal_ruleset FROM regions ORDER BY id"))]
    frontier = None
    created = {row["id"]: dict(row).get("created_tick", 0) for row in store.query("SELECT * FROM regions")}
    regions = [row for row in regions if created[row["id"]] <= tick]
    region_by_id = {int(row["id"]): row for row in regions}
    agents = _dicts(store.query(
        "SELECT id,name,role,occupation,population_tier,region_id,arrived_tick,died_tick "
        "FROM agents WHERE arrived_tick<=? AND (died_tick IS NULL OR died_tick>?) ORDER BY id",
        (tick, tick)))
    agent_regions = _agent_regions_at(store, agents, tick, population=cohort)
    if cohort is not None:
        agents = [agent for agent in agents if cohort[agent['id']]['state'] == 'resident']
    for agent in agents:
        _mask_future_ticks(agent, tick, "died_tick")
        agent["region_id"] = agent_regions[int(agent["id"])]
        region = region_by_id.get(agent["region_id"])
        agent["region_name"] = region["name"] if region else None
    places = [_json_fields(row, "metadata_json") for row in _dicts(store.query(
        "SELECT id,place_key,region_id,name,kind,owner_type,owner_id,x,y,capacity,"
        "created_tick,closed_tick,metadata_json FROM places WHERE created_tick<=? "
        "AND (closed_tick IS NULL OR closed_tick>?) ORDER BY id", (tick, tick)))]
    for place in places:
        _mask_future_ticks(place, tick, "closed_tick")
    presence = _dicts(store.query(
        "SELECT ep.id,ep.tick,ep.slot,ep.agent_id,a.name,a.role,a.occupation,"
        "ep.place_id,p.name AS place_name,p.kind AS place_kind,p.x,p.y,ep.source_type "
        "FROM effective_presence ep "
        "JOIN agents a ON a.id=ep.agent_id "
        "JOIN places p ON p.id=ep.place_id "
        "WHERE ep.tick=? AND p.kind<>'licensing_office' "
        "AND (a.population_tier='core' OR COALESCE(a.pinned_core,0)=1) "
        "ORDER BY ep.slot,ep.agent_id", (tick,)))
    for row in store.query(
            "SELECT ep.slot,ep.place_id,p.name AS place_name,p.kind AS place_kind,"
            "p.x,p.y,COUNT(*) AS occupancy "
            "FROM effective_presence ep JOIN places p ON p.id=ep.place_id "
            "WHERE ep.tick=? AND p.kind='licensing_office' "
            "GROUP BY ep.slot,ep.place_id,p.name,p.kind,p.x,p.y "
            "ORDER BY ep.slot,ep.place_id",
            (tick,)):
        presence.append({
            "id": None,
            "tick": tick,
            "slot": str(row["slot"]),
            "agent_id": None,
            "name": None,
            "role": None,
            "occupation": None,
            "place_id": int(row["place_id"]),
            "place_name": str(row["place_name"]),
            "place_kind": str(row["place_kind"]),
            "x": float(row["x"]),
            "y": float(row["y"]),
            "source_type": "privacy_aggregate",
            "occupancy": int(row["occupancy"]),
        })
    if cohort is not None:
        core_ids = {row['id'] for row in store.query(
            "SELECT id FROM agents WHERE population_tier='core' OR COALESCE(pinned_core,0)=1")}
        presence = [row for row in resident_presence_at(store, tick, cohort)
                    if row['agent_id'] is None or row['agent_id'] in core_ids]
    organizations = [row for row in _firms_as_of(store, tick) if row["active"]]
    construction_projects = construction_projects_as_of(
        store, as_of_tick=tick)
    hidden_homes = hidden_home_place_ids(store, tick, construction_projects)
    if hidden_homes:
        places = [place for place in places if place["id"] not in hidden_homes]
        presence = [row for row in presence if row["place_id"] not in hidden_homes]
    flows = build_world_flows(store, as_of_tick=tick)
    migration_count = sum(flow["kind"] == "migration" for flow in flows)
    trade_count = sum(flow["kind"] == "trade" for flow in flows)
    currencies = sorted({str(row["currency_code"]) for row in regions if row.get("currency_code")})
    return {
        "enabled": bool(regions), "regions": regions, "agents": agents,
        "organizations": organizations, "places": places, "presence": presence,
        "flows": flows, "construction_projects": construction_projects,
        **({"frontier": frontier} if frontier else {}),
        "summary": {
            "population": len(agents), "active_organizations": len(organizations),
            **population_counts(cohort),
            "currencies": currencies, "migration_count": migration_count,
            "trade_count": trade_count,
            "construction_projects": len(construction_projects),
        },
    }


def build_organizations_workspace(store, *, as_of_tick: int) -> dict:
    tick = int(as_of_tick)
    config = _config(store)
    firms = _firms_as_of(store, tick)
    banks = _banks_as_of(store, tick)
    # Agencies are created at genesis; their directors can later die.
    agencies = _dicts(store.query(
        "SELECT a.id,a.name,a.mandate,a.capacity,a.leader_agent_id FROM agencies a ORDER BY a.id"))
    if int(config.get("engine_semantics_version", 2)) >= 20:
        prior_leaders = agency_leaders_before_death(store, tick)
        for row in agencies:
            if row["id"] in prior_leaders:
                row["leader_agent_id"] = prior_leaders[row["id"]]
    for row in agencies:
        row.update({"type": "agency", "status": "active", "active": True})
    contracts = [_json_fields(row, "metadata_json") for row in _dicts(store.query(
        "SELECT id,contract_type,title,jurisdiction,ruleset_key,offered_tick,executed_tick,"
        "effective_tick,expiry_tick,terminated_tick,metadata_json FROM contracts "
        "WHERE offered_tick<=? ORDER BY offered_tick,id", (tick,)))]
    for row in contracts:
        row["status"] = _contract_status(row, tick)
        _mask_future_ticks(
            row, tick, "executed_tick", "effective_tick", "expiry_tick",
            "terminated_tick")
    disclosures = [_json_fields(row, "facts_json", "source_event_ids_json") for row in _dicts(store.query(
        "SELECT id,tick,firm_id,disclosure_type,period_start_tick,period_end_tick,facts_json,"
        "source_event_ids_json FROM firm_disclosures WHERE tick<=? ORDER BY tick,id", (tick,)))]
    organizations = [
        {"type": "firm", **row} for row in firms
    ] + [
        {"type": "bank", **row} for row in banks
    ] + agencies
    organizations.sort(key=lambda row: (str(row["type"]), int(row["id"])))
    return {
        "organizations": organizations,
        "firms": firms,
        "banks": banks,
        "institutions": {
            "legal_enabled": bool(config.get("legal", {}).get("enabled", False)),
            "politics_enabled": bool(config.get("politics", {}).get("enabled", False)),
            "agencies": agencies,
        },
        "contracts": contracts,
        "disclosures": disclosures,
    }


def _market_orders(store, table: str, trades_table: str, as_of_tick: int) -> list[dict[str, Any]]:
    columns_by_table = {
        "orders": (
            "id", "tick", "agent_id", "firm_id", "side", "order_type",
            "qty", "limit_price_cents", "seq",
        ),
        "fx_orders": (
            "id", "tick", "actor_id", "pair", "base_currency",
            "quote_currency", "side", "qty", "limit_rate_ppm", "seq",
        ),
    }
    if table not in columns_by_table:
        raise ValueError("unsupported market order table")
    columns = ",".join(columns_by_table[table])
    rows = _dicts(store.query(
        f"SELECT {columns} FROM (SELECT {columns} FROM {table} WHERE tick<=? "
        "ORDER BY tick DESC,id DESC LIMIT 100) ORDER BY tick,id",
        (int(as_of_tick),)))
    order_ids = [int(row["id"]) for row in rows]
    filled_by_order: dict[int, int] = {}
    if order_ids:
        placeholders = ",".join("?" for _ in order_ids)
        if table == "orders":
            fills = store.query(
                "SELECT order_id,COALESCE(SUM(amount),0) AS filled FROM ("
                f"SELECT buy_order_id AS order_id,qty AS amount FROM {trades_table} "
                f"WHERE tick<=? AND buy_order_id IN ({placeholders}) UNION ALL "
                f"SELECT sell_order_id AS order_id,qty AS amount FROM {trades_table} "
                f"WHERE tick<=? AND sell_order_id IN ({placeholders}) "
                "AND sell_order_id<>buy_order_id) GROUP BY order_id",
                (int(as_of_tick), *order_ids, int(as_of_tick), *order_ids),
            )
        else:
            fills = store.query(
                "SELECT order_id,COALESCE(SUM(base_qty),0) AS filled "
                f"FROM {trades_table} WHERE tick<=? AND order_id IN ({placeholders}) "
                "GROUP BY order_id",
                (int(as_of_tick), *order_ids),
            )
        filled_by_order = {
            int(row["order_id"]): int(row["filled"]) for row in fills
        }
    for row in rows:
        filled = filled_by_order.get(int(row["id"]), 0)
        remaining = max(0, int(row["qty"]) - filled)
        row["qty_remaining"] = remaining
        row["status"] = "filled" if remaining == 0 else "partial" if filled else "open"
    return rows


def build_markets_workspace(store, *, as_of_tick: int) -> dict:
    tick = int(as_of_tick)
    orders = _market_orders(store, "orders", "trades", tick)
    trades = _dicts(store.query(
        "SELECT t.id,t.tick,t.firm_id,f.name AS firm_name,t.buy_order_id,t.sell_order_id,"
        "t.qty,t.price_cents FROM (SELECT * FROM trades WHERE tick<=? "
        "ORDER BY tick DESC,id DESC LIMIT 100) t LEFT JOIN firms f ON f.id=t.firm_id "
        "ORDER BY t.tick,t.id", (tick,)))
    fx_orders = _market_orders(store, "fx_orders", "fx_trades", tick)
    fx_trades = _dicts(store.query(
        "SELECT id,tick,order_id,actor_id,pair,side,base_qty,quote_qty,rate_ppm "
        "FROM (SELECT * FROM fx_trades WHERE tick<=? "
        "ORDER BY tick DESC,id DESC LIMIT 100) ORDER BY tick,id", (tick,)))
    circuit_breakers = _dicts(store.query(
        "SELECT id,tick,phase,kind,subject_type,subject_id,importance FROM ("
        "SELECT id,tick,phase,kind,subject_type,subject_id,importance FROM events "
        "WHERE tick<=? AND kind IN ('circuit_breaker') "
        "ORDER BY tick DESC,id DESC LIMIT 100) ORDER BY tick,id", (tick,)))
    metrics = _dicts(store.query(
        "SELECT tick,name,value FROM metrics WHERE tick<=? ORDER BY tick DESC,id DESC LIMIT 200",
        (tick,)))
    metrics.reverse()
    currencies = _dicts(store.query(
        "SELECT code,name,minor_unit,numeraire_rate_ppm FROM currencies ORDER BY code"))
    return {
        "orders": orders, "trades": trades, "fx_orders": fx_orders,
        "fx_trades": fx_trades, "circuit_breakers": circuit_breakers,
        "metrics": metrics, "currencies": currencies,
    }


def _contract_status(row: dict[str, Any], tick: int) -> str:
    if row.get("terminated_tick") is not None and int(row["terminated_tick"]) <= tick:
        return "terminated"
    if row.get("expiry_tick") is not None and int(row["expiry_tick"]) <= tick:
        return "expired"
    if row.get("executed_tick") is not None and int(row["executed_tick"]) <= tick:
        return "executed"
    return "offered"


def build_politics_law_workspace(store, *, as_of_tick: int) -> dict:
    tick = int(as_of_tick)
    config = _config(store)
    bills = [_json_fields(row, "policy_changes_json", "metadata_json") for row in _dicts(store.query(
        "SELECT id,bill_key,title,origin_chamber,committee_id,introduced_tick,"
        "executive_action_tick,effective_tick,policy_changes_json,metadata_json "
        "FROM bills WHERE introduced_tick<=? ORDER BY introduced_tick,id", (tick,)))]
    latest_actions = {
        int(row["bill_id"]): str(row["action_type"])
        for row in store.query(
            "SELECT bill_id,action_type FROM ("
            "SELECT bill_id,action_type,ROW_NUMBER() OVER ("
            "PARTITION BY bill_id ORDER BY tick DESC,id DESC) AS position "
            "FROM bill_actions WHERE tick<=?) WHERE position=1",
            (tick,),
        )
    }
    latest_versions = {
        int(row["bill_id"]): int(row["version"])
        for row in store.query(
            "SELECT bill_id,COALESCE(MAX(version),1) AS version "
            "FROM bill_versions WHERE tick<=? GROUP BY bill_id",
            (tick,),
        )
    }
    for row in bills:
        bill_id = int(row["id"])
        row["status"] = latest_actions.get(bill_id, "introduced")
        row["current_version"] = latest_versions.get(bill_id, 1)
        _mask_future_ticks(row, tick, "executive_action_tick", "effective_tick")
        meta = row.get("metadata")
        if isinstance(meta, dict) and "lobbying_message_ids" in meta:
            row["metadata"] = filter_public_bill_metadata(
                store, meta, config=config, as_of_tick=tick
            )
    versions = [_json_fields(row, "text_json") for row in _dicts(store.query(
        "SELECT id,bill_id,version,tick,summary,text_json FROM bill_versions "
        "WHERE tick<=? ORDER BY tick,id", (tick,)))]
    votes = _dicts(store.query(
        "SELECT id,bill_id,version,legislator_id,stage,vote,tick FROM legislative_votes "
        "WHERE tick<=? ORDER BY tick,id", (tick,)))
    rules = [_json_fields(row, "value_json") for row in _dicts(store.query(
        "SELECT id,bill_id,rule_key,value_json,enacted_tick,effective_tick,status "
        "FROM policy_rules WHERE enacted_tick<=? ORDER BY enacted_tick,id", (tick,)))]
    for row in rules:
        effective_tick = row.get("effective_tick")
        if effective_tick is None or int(effective_tick) > tick:
            row["status"] = "pending"
        _mask_future_ticks(row, tick, "effective_tick")
    lobbying = _dicts(store.query(
        "SELECT id,tick,sponsor_type,sponsor_id,bill_id,activity_type,position,amount_cents,"
        "disclosure_tick,disclosed FROM lobbying_activities WHERE tick<=? ORDER BY tick,id",
        (tick,)))
    for row in lobbying:
        disclosure_tick = row.get("disclosure_tick")
        if disclosure_tick is None or int(disclosure_tick) > tick:
            row.update({
                "disclosed": 0,
                "sponsor_type": None,
                "sponsor_id": None,
                "position": None,
                "amount_cents": None,
            })
        _mask_future_ticks(row, tick, "disclosure_tick")
    contracts = [_json_fields(row, "metadata_json") for row in _dicts(store.query(
        "SELECT id,contract_type,title,jurisdiction,ruleset_key,offered_tick,executed_tick,"
        "expiry_tick,terminated_tick,metadata_json FROM contracts WHERE offered_tick<=? "
        "ORDER BY offered_tick,id", (tick,)))]
    for row in contracts:
        row["status"] = _contract_status(row, tick)
        _mask_future_ticks(
            row, tick, "executed_tick", "expiry_tick", "terminated_tick")
    obligations = [_json_fields(row, "terms_json") for row in _dicts(store.query(
        "SELECT o.id,o.contract_id,o.obligation_type,o.due_tick,o.grace_ticks,o.amount_cents,"
        "o.currency_code,o.performed_tick,o.breached_tick,o.terms_json "
        "FROM obligations o JOIN contracts c ON c.id=o.contract_id "
        "WHERE c.offered_tick<=? ORDER BY o.due_tick,o.id", (tick,)))]
    for row in obligations:
        if row["breached_tick"] is not None and int(row["breached_tick"]) <= tick:
            row["status"] = "breached"
        elif row["performed_tick"] is not None and int(row["performed_tick"]) <= tick:
            row["status"] = "performed"
        else:
            row["status"] = "pending"
        _mask_future_ticks(row, tick, "performed_tick", "breached_tick")
    matters = [_json_fields(row, "requested_remedy_json", "settlement_json", "metadata_json") for row in _dicts(store.query(
        "SELECT id,matter_type,venue,contract_id,claim_type,filed_tick,response_due_tick,"
        "resolved_tick,requested_remedy_json,settlement_json,metadata_json FROM legal_matters "
        "WHERE filed_tick<=? ORDER BY filed_tick,id", (tick,)))]
    for row in matters:
        row["status"] = "resolved" if row["resolved_tick"] is not None and int(row["resolved_tick"]) <= tick else "filed"
        _mask_future_ticks(row, tick, "resolved_tick")
        row["settlement"] = _settlement_as_of(row.get("settlement"), tick)
        relief = monetary_relief_as_of(store, row["id"], tick)
        if relief is not None:
            row["monetary_relief"] = relief
    if int(config.get("engine_semantics_version", 2)) >= 20:
        adjudicated = {r["obligation_id"] for r in store.query("SELECT l.obligation_id FROM legal_award_obligations l "
            "JOIN legal_awards a ON a.id=l.award_id WHERE a.tick<=?", (tick,))}
        for row in obligations:
            if row["id"] in adjudicated:
                row["status"] = "adjudicated"
    mergers = [_json_fields(row, "metadata_json") for row in _dicts(store.query(
        "SELECT id,proposed_tick,acquirer_firm_id,target_firm_id,consideration_type,price_cents,"
        "currency_code,target_approved_tick,regulator_notified_tick,closed_tick,terminated_tick,"
        "metadata_json FROM mergers WHERE proposed_tick<=? ORDER BY proposed_tick,id", (tick,)))]
    for row in mergers:
        if row["terminated_tick"] is not None and int(row["terminated_tick"]) <= tick:
            row["status"] = "terminated"
        elif row["closed_tick"] is not None and int(row["closed_tick"]) <= tick:
            row["status"] = "closed"
        elif row["regulator_notified_tick"] is not None and int(row["regulator_notified_tick"]) <= tick:
            row["status"] = "under_review"
        elif row["target_approved_tick"] is not None and int(row["target_approved_tick"]) <= tick:
            row["status"] = "approved"
        else:
            row["status"] = "proposed"
        _mask_future_ticks(
            row, tick, "target_approved_tick", "regulator_notified_tick",
            "closed_tick", "terminated_tick")
    reviews = [_json_fields(row, "remedy_json") for row in _dicts(store.query(
        "SELECT id,merger_id,tick,pre_hhi,post_hhi,delta_hhi,threshold_hhi,threshold_delta,"
        "outcome,remedy_json FROM merger_reviews WHERE tick<=? ORDER BY tick,id", (tick,)))]
    politics_cfg = config.get("politics") if isinstance(config.get("politics"), dict) else None
    political_model_cfg = (
        config.get("political_model") if isinstance(config.get("political_model"), dict) else {}
    )
    politics_enabled = (
        bool(politics_cfg.get("enabled", False))
        if politics_cfg is not None
        else bool(political_model_cfg.get("enabled", False))
    )
    institutional_actions_enabled = bool(
        (politics_cfg or {}).get("institutional_actions_enabled", False)
    )
    rule_revisions = build_public_rule_revisions(store, config=config, as_of_tick=tick)
    rule_revision_markers = build_rule_revision_markers(rule_revisions)
    constitutional_registry = GovernableParameterRegistry().describe()
    constitutional_sandbox_enabled = bool(
        political_model_cfg.get("constitutional_sandbox", False)
        or (politics_cfg or {}).get("constitutional_sandbox", False)
        or bool(rule_revisions)
    )
    return {
        "politics": {
            "enabled": politics_enabled,
            "institutional_actions_enabled": institutional_actions_enabled,
        },
        "legal": {"enabled": bool(config.get("legal", {}).get("enabled", False))},
        "bills": bills, "bill_versions": versions, "votes": votes, "rules": rules,
        "lobbying": lobbying, "contracts": contracts, "obligations": obligations,
        "matters": matters, "mergers": mergers, "merger_reviews": reviews,
        "constitutional_sandbox_enabled": constitutional_sandbox_enabled,
        "rule_revisions": rule_revisions,
        "rule_revision_markers": rule_revision_markers,
        "governable_parameters": constitutional_registry["parameters"],
    }


def _filter_visible_message_ids(
    store,
    raw_ids: list[Any],
    *,
    config: dict[str, Any],
    as_of_tick: int,
    principal: Principal | None = None,
) -> tuple[list[int], int]:
    clean_ids = [
        int(mid)
        for mid in raw_ids
        if not isinstance(mid, bool) and isinstance(mid, int) and int(mid) > 0
    ]
    if not clean_ids:
        return [], 0
    has_comm = (
        store.query_one(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='comm_messages'"
        )
        is not None
    )
    if not has_comm:
        return [], len(clean_ids)
    viewer = principal or Principal(
        "ordinary-dashboard",
        unseal_lag_ticks=effective_unseal_lag_as_of(store, config, int(as_of_tick)),
    )
    policy = CommunicationPolicy(store)
    visible: list[int] = []
    sealed_count = 0
    for mid in clean_ids:
        decision = policy.can_read_field(viewer, mid, MessageField.EXISTENCE, int(as_of_tick))
        if decision.allowed:
            visible.append(mid)
        else:
            sealed_count += 1
    return visible, sealed_count


def filter_public_bill_metadata(
    store,
    metadata: dict[str, Any],
    *,
    config: dict[str, Any] | None = None,
    as_of_tick: int,
    principal: Principal | None = None,
) -> dict[str, Any]:
    """Filter sealed lobbying_message_ids out of bill metadata before exposing to public readers."""
    if not isinstance(metadata, dict) or "lobbying_message_ids" not in metadata:
        return metadata
    stored = _config(store)
    cfg = stored if stored else (config or {})
    raw_ids = metadata.get("lobbying_message_ids")
    if not isinstance(raw_ids, list):
        filtered = {k: v for k, v in metadata.items() if k != "lobbying_message_ids"}
        return filtered
    visible, sealed_count = _filter_visible_message_ids(
        store, raw_ids, config=cfg, as_of_tick=int(as_of_tick), principal=principal
    )
    out = dict(metadata)
    out["lobbying_message_ids"] = visible
    if sealed_count > 0:
        out["sealed_lobbying_count"] = sealed_count
    else:
        out.pop("sealed_lobbying_count", None)
    return out


def build_public_rule_revisions(
    store,
    *,
    config: dict[str, Any] | None = None,
    as_of_tick: int,
    principal: Principal | None = None,
) -> list[dict[str, Any]]:
    """Return historical rule_revisions with sealed lobbying message IDs filtered for the viewer."""
    tick = int(as_of_tick)
    stored = _config(store)
    cfg = stored if stored else (config or {})
    revisions = list_rule_revisions(store, as_of_tick=tick)
    if not revisions:
        return []
    out: list[dict[str, Any]] = []
    for rev in revisions:
        raw_ids = list(rev.get("lobbying_message_ids") or [])
        visible_ids, sealed_count = _filter_visible_message_ids(
            store, raw_ids, config=cfg, as_of_tick=tick, principal=principal
        )
        out.append({
            **rev,
            "lobbying_message_ids": visible_ids,
            "sealed_lobbying_count": sealed_count,
        })
    return out


def build_experiments_workspace(store, *, as_of_tick: int) -> dict:
    from .decisions import build_decision_workspace
    tick = int(as_of_tick)
    current = tick == int(store.tick)
    checkpoints = _dicts(store.query(
        "SELECT id,tick,created_at FROM checkpoints WHERE tick<=? ORDER BY tick,id", (tick,)))
    shock_boundary = (
        "fired_tick IS NULL OR fired_tick<=?"
        if current else "fired_tick IS NOT NULL AND fired_tick<=?"
    )
    shocks = [_json_fields(row, "trigger_json", "params_json") for row in _dicts(store.query(
        "SELECT id,kind,trigger_type,trigger_json,duration_ticks,params_json,label,fired,"
        f"fired_tick,active_until_tick FROM shocks WHERE {shock_boundary} "
        "ORDER BY COALESCE(fired_tick,0),id", (tick,)))]
    for row in shocks:
        _mask_future_ticks(row, tick, "active_until_tick")
    predictions = [_json_fields(row, "drivers_json", "resolution_rule_json", "evidence_json") for row in _dicts(store.query(
        "SELECT id,asked_tick,question,p,confidence,drivers_json,resolution_rule_json,deadline_tick,"
        "resolved_tick,outcome,brier,evidence_json,status FROM predictions WHERE asked_tick<=? "
        "ORDER BY asked_tick,id", (tick,)))]
    for row in predictions:
        if row["resolved_tick"] is not None and int(row["resolved_tick"]) > tick:
            row.update({"resolved_tick": None, "outcome": None, "brier": None, "status": "open"})
    acceptance = _dicts(store.query(
        "SELECT id,scheduled_tick,question,status,prediction_id,detail FROM acceptance_checkpoints "
        "WHERE scheduled_tick<=? ORDER BY scheduled_tick,id", (tick,)))
    if not current:
        for row in acceptance:
            row.update({"status": "pending", "prediction_id": None, "detail": None})
    datasets = []
    scenarios = []
    experiments = []
    results = []
    if current:
        datasets = [_json_fields(row, "metadata_json") for row in _dicts(store.query(
            "SELECT id,dataset_key,release_date,vintage_date,checksum_sha256,transform_version,"
            "usage_terms,status,metadata_json FROM dataset_manifests ORDER BY id"))]
        scenarios = [_json_fields(row, "metadata_json") for row in _dicts(store.query(
            "SELECT id,scenario_key,version,title,manifest_checksum,limitations,metadata_json "
            "FROM scenario_packs ORDER BY id"))]
        experiments = [_json_fields(row, "paired_seeds_json", "treatment_variables_json") for row in _dicts(store.query(
            "SELECT id,experiment_key,scenario_key,created_at,checkpoint_hash,paired_seeds_json,"
            "treatment_variables_json,status FROM counterfactual_experiments ORDER BY id"))]
        results = [_json_fields(row, "metrics_json", "causal_trace_json") for row in _dicts(store.query(
            "SELECT id,experiment_id,arm,seed,run_id,replay_hash,metrics_json,causal_trace_json "
            "FROM counterfactual_results ORDER BY experiment_id,arm,seed,id"))]
    meta = store.get_meta()
    return {
        "run": {
            "run_id": str(meta["run_id"]), "parent_run_id": meta["parent_run_id"],
            "fork_tick": meta["fork_tick"], "status": str(meta["status"]),
        },
        "checkpoints": checkpoints, "shocks": shocks, "predictions": predictions,
        "acceptance": acceptance, "datasets": datasets, "scenarios": scenarios,
        "experiments": experiments, "results": results,
        "decisions": build_decision_workspace(store, as_of_tick=tick),
        "current_only_artifacts_omitted": not current,
    }
