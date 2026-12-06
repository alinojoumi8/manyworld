"""Provider-free paired housing-supply experiment, interrupted and replayed."""
from __future__ import annotations

import argparse
import asyncio
import copy
import hashlib
import json
from pathlib import Path

from research.export_bundle import export_bundle, validate_bundle
from research.hashing import canonical_hashes
from research.production_network_experiment import _open, _advance
from run_config import load_config
from server.projections.construction import build_construction_projects
from world.replay_verify import verify_replay

PROFILE = Path(__file__).resolve().parents[1] / "runs/housing-construction-rehearsal.yaml"
OWNERS = (18, 19)
RENTERS = (16, 17)
DAYS = 9
RENT = 300
FUNDING = 5000


def _declare(world):
    s = world.store
    people = [dict(r) for r in s.query(
        "SELECT a.id,a.region_id,a.age,ac.balance_cents,m.household_id FROM agents a "
        "JOIN accounts ac ON ac.id=a.checking_account_id "
        "JOIN household_memberships m ON m.agent_id=a.id AND m.left_tick IS NULL "
        "WHERE a.id IN (16,17,18,19) ORDER BY a.id")]
    if len(people) != 4 or any(p["region_id"] != 1 or p["age"] < 18 for p in people):
        raise RuntimeError("declared local adult households unavailable")
    if len({p["household_id"] for p in people}) != 4:
        raise RuntimeError("declared households are not distinct")
    for actor in (*OWNERS, *RENTERS):
        s.update("agents", actor, population_tier="core", pinned_core=1,
                 cadence_json='{"act":1,"portfolio":9999,"career":9999,"news":9999}')
    firm = world.economy.firms.get(1)
    return {"people": people, "supplier_stock": firm["inventory"],
            "supplier_quote": world.economy.firms.product(firm)["unit_price_cents"],
            "currency": firm["currency_code"]}


def _script(world, home_count, baseline):
    def action(kind, actor, tick, **kwargs):
        return {"type": kind, "dedupe_key": f"housing-{actor}-{tick}-{kind}", **kwargs}

    def scenario(ctx):
        s = world.store
        actor, tick = (ctx.get("agent") or {}).get("id"), ctx["tick"]
        if actor is None:
            actor = ctx.get("agent_id")
        actions = []
        if actor in OWNERS[:home_count]:
            project = s.query_one("SELECT * FROM construction_projects WHERE owner_type='agent' AND owner_id=?", (actor,))
            if tick == 1:
                actions.append(action("propose_construction",actor,tick, owner_type="agent",
                    owner_id=actor,region_id=1,site_key=f"home-{actor}",target_place_type="private_home",
                    name=f"Experimental home {actor}",required_funding_cents=FUNDING,required_work_units=2))
            elif project is not None:
                pid = project["id"]
                if tick == 2:
                    actions.append(action("specify_construction_materials",actor,tick,project_id=pid,
                        product_key="materials_good",units_per_work=2,daily_rent_cents=RENT))
                elif tick == 3:
                    actions.append(action("apply_construction_permit",actor,tick,project_id=pid))
                elif tick == 6:
                    actions.append(action("contribute_construction_funding",actor,tick,project_id=pid,amount_cents=FUNDING))
                elif tick == 7:
                    actions.append(action("perform_construction_work",actor,tick,project_id=pid,
                        work_units=2,wage_cents=500,procurement_cents=baseline["supplier_quote"]*4,supplier_firm_id=1))
        if actor == 25 and tick in (4,5):
            permit = s.query_one("SELECT id FROM construction_permit_cases WHERE status='submitted' ORDER BY id LIMIT 1")
            if permit:
                actions.append(action("decide_construction_permit",actor,tick,case_id=permit["id"],
                    decision="approve",reason_code="requirements_verified"))
        if actor in RENTERS and tick in (8,9):
            index = min(RENTERS.index(actor), home_count-1)
            project = s.query_one("SELECT id FROM construction_projects WHERE owner_type='agent' AND owner_id=?",
                                  (OWNERS[index],))
            if project:
                actions.append(action("rent_construction_home",actor,tick,
                                      project_id=project["id"],quoted_rent_cents=RENT))
        return {"reasoning":"Declared fixed housing supply experiment", "actions":actions or [{"type":"do_nothing"}]}

    for purpose in ("decision","citizen","founder","permit_clerk"):
        world.gateway.scripted.register(purpose,scenario)


def _report(world, baseline, count):
    s = world.store
    e = world.economy
    e.housing.check_invariants()
    e.production_network.check_invariants()
    if not e.ledger.reconcile()[0] or s.tick != DAYS:
        raise RuntimeError("housing experiment did not reach a reconciled completed day")
    daily = [build_construction_projects(s,as_of_tick=day)["housing_supply"] for day in range(1,DAYS+1)]
    if any(sum(r["occupied_homes"] for r in daily[day-1]) != count for day in (8,9)):
        raise RuntimeError("paid household-days did not settle actual evening occupancy")
    actual_payers = {r["payer_agent_id"] for r in s.query("SELECT DISTINCT payer_agent_id FROM housing_rent_days")}
    if not actual_payers <= set(RENTERS):
        raise RuntimeError("undeclared household paid for a rental day")
    paid = s.scalar("SELECT COUNT(*) FROM housing_rent_days")
    units = s.scalar("SELECT COALESCE(SUM(quantity),0) FROM construction_material_deliveries")
    revenues = s.scalar("SELECT COALESCE(SUM(amount_cents),0) FROM housing_rent_days")
    completed = s.scalar("SELECT COUNT(*) FROM construction_projects WHERE status='completed'")
    refusals = s.scalar("SELECT COUNT(*) FROM construction_action_receipts WHERE action_type='rent_construction_home' AND ok=0")
    if (completed,units,paid,revenues,refusals) != (count,4*count,2*count,2*count*RENT,4-2*count):
        raise RuntimeError(f"housing response absent: homes={completed} material={units} paid={paid} rent={revenues} refusal={refusals}")
    return {"baseline":baseline,"completed_rental_homes":completed,"consumed_material_units":units,
            "funded_construction_cents":s.scalar("SELECT COALESCE(SUM(contributed_funding_cents),0) FROM construction_projects"),
            "settled_rent_cents":revenues,"paid_household_days":paid,"unmet_requested_household_days":4-paid,
            "occupied_household_days":sum(r["occupied_homes"] for day in daily for r in day),
            "declared_renter_outlays_cents": {str(actor): s.scalar(
                "SELECT COALESCE(SUM(amount_cents),0) FROM housing_rent_days WHERE payer_agent_id=?", (actor,))
                for actor in RENTERS},
            "refused_rent_requests":refusals,"regional_supply_by_day":daily,
            "paid_provider_cost_usd":float(s.scalar("SELECT COALESCE(SUM(cost_usd),0) FROM llm_calls") or 0)}


def run(output):
    output = Path(output)
    output.mkdir(parents=True,exist_ok=False)
    base_config = load_config(PROFILE)
    arms = {}
    for label,count in (("control",1),("treatment",2)):
        root = output/label
        root.mkdir()
        config = copy.deepcopy(base_config)
        config["checkpoint_dir"] = str(root/"checkpoints")
        config["budget"]["cap_usd"] = 10.0
        path = root/"world.db"
        world = _open(path,config)
        try:
            baseline = _declare(world)
            _script(world,count,baseline)
            for _ in range(6):
                _advance(world)
            asyncio.run(world.step(pause_after_phase="NIGHT_CLOSE"))
            if world.store.get_meta()["active_tick"] != 7:
                raise RuntimeError("construction interruption did not persist")
        finally:
            world.close()
        world = _open(path,config)
        try:
            _script(world,count,baseline)
            _advance(world)
            asyncio.run(world.step(pause_after_phase="EXECUTION"))
            if (world.store.get_meta()["active_tick"] != 8 or world.store.tick != 7
                    or world.store.scalar("SELECT COUNT(*) FROM housing_rent_days WHERE tick=8") != count):
                raise RuntimeError("paid execution interruption did not persist")
        finally:
            world.close()
        world = _open(path,config)
        try:
            _script(world,count,baseline)
            while world.store.tick < DAYS:
                _advance(world)
            report = _report(world,baseline,count)
            if report["paid_provider_cost_usd"] != 0:
                raise RuntimeError("housing experiment must be provider-free")
            report["interrupted_and_resumed"] = True
            report["paid_execution_interruption_resumed"] = True
            report["authoritative_sha256"] = canonical_hashes(world.store)["authoritative_sha256"]
            bundle = export_bundle(world.store,root/"exports")
            report["export_contract"] = validate_bundle(bundle,database=world.store)["contract_id"]
            arms[label] = report
        finally:
            world.close()
        before = hashlib.sha256(path.read_bytes()).hexdigest()
        replay_config = copy.deepcopy(config)
        replay_config["replay_source_path"] = str(path)
        replay = _open(root/"replay.db",replay_config,replay=True)
        try:
            if _declare(replay) != baseline:
                raise RuntimeError("replay declaration differs")
            def unexpected_provider(_ctx):
                raise RuntimeError("recorded replay must not call a provider")
            for purpose in list(replay.gateway.scripted.policies):
                replay.gateway.scripted.register(purpose,unexpected_provider)
            while replay.store.tick < DAYS:
                _advance(replay)
            proof = verify_replay(path,replay.store.path)
            if not proof["exact"]:
                raise RuntimeError(f"recorded housing replay differs: {proof['differences']}")
            report["replay_exact"] = True
        finally:
            replay.close()
        if hashlib.sha256(path.read_bytes()).hexdigest() != before:
            raise RuntimeError("replay modified the recorded source")
        report["source_sha256"] = before
    if arms["control"]["baseline"] != arms["treatment"]["baseline"]:
        raise RuntimeError("paired initial states differ")
    result = {"claim":"paired provider-free controlled mechanics only","seed":base_config["seed"],"ticks":DAYS,
              "varying_term":"one versus two funded permitted homes","arms":arms,
              "limitations":["One synthetic region and fixed rent, not a rent-price elasticity or welfare estimate.",
              "No population forecast, real price estimate, or inferred commute/time benefit."]}
    (output/"comparison.json").write_text(json.dumps(result,indent=2,sort_keys=True)+"\n")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output",required=True,type=Path)
    result=run(parser.parse_args().output)
    print(json.dumps({label:{k:arm[k] for k in ("completed_rental_homes","consumed_material_units",
                    "paid_household_days","unmet_requested_household_days","settled_rent_cents","replay_exact")}
                      for label,arm in result["arms"].items()},indent=2))
