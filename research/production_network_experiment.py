"""Provider-free paired W7 input-price and physical-capacity comparison.

Usage: python -m research.production_network_experiment --output NEW_DIRECTORY
One fixed seed and predeclared policies, not a population or price forecast.
"""
from __future__ import annotations

import argparse
import asyncio
import copy
import hashlib
import json
from pathlib import Path

from engine.store import Store
from research.export_bundle import export_bundle, validate_bundle
from research.hashing import canonical_hashes
from run_config import load_config
from world.loop import World
from world.replay_verify import verify_replay

PROFILE = Path(__file__).resolve().parents[1] / "runs/production-network-rehearsal.yaml"
DAYS = 5


def _open(path, config, *, replay=False):
    store = Store(str(path))
    world = None
    try:
        if store.scalar("SELECT COUNT(*) FROM run_meta") == 0:
            store.init_run_meta(path.stem, config["seed"], config)
        world = World(store, config, replay=replay)
        world.initialize()
        return world
    except BaseException:
        if world is None:
            store.close()
        else:
            world.close()
        raise


def _advance(world):
    before = world.store.tick
    asyncio.run(world.step())
    if world.store.tick != before + 1:
        raise RuntimeError(f"production experiment did not advance from day {before}")


def _declare(world):
    store = world.store
    owners = [world.economy.business_control.operator_at(i) for i in (1,2,3)]
    if len(set(owners)) != 3 or any(x is None for x in owners):
        raise RuntimeError("declared distinct operators unavailable")
    consumer = store.scalar("SELECT id FROM agents WHERE kind='citizen' AND age>=18 AND alive=1 "
                            "AND id NOT IN (?,?,?) ORDER BY id LIMIT 1", tuple(owners))
    if consumer is None:
        raise RuntimeError("declared consumer unavailable")
    baseline = [dict(row) for row in store.query(
        "SELECT s.firm_id,s.product_key,s.opening_inventory,f.product_json,a.balance_cents,f.currency_code "
        "FROM production_sites s JOIN firms f ON f.id=s.firm_id JOIN accounts a ON a.id=f.account_id ORDER BY s.firm_id")]
    if len(baseline) != 3 or len({x["currency_code"] for x in baseline}) != 1:
        raise RuntimeError("unexpected declared production baseline")
    # Keep these actual existing people awake on all five days; repeat the
    # deterministic declaration in replay; no stock or money is overwritten.
    for actor in (*owners,consumer):
        store.update("agents", actor, population_tier="core", pinned_core=1,
                     cadence_json='{"act":1,"portfolio":9999,"career":9999,"news":9999}')
    return {"owners":owners,"consumer":consumer,"firms":baseline}


def _script(world, baseline, multiplier):
    ore_owner, machine_owner, maker = baseline["owners"]
    consumer = baseline["consumer"]
    base_ore = json.loads(baseline["firms"][0]["product_json"])["unit_price_cents"]
    machine_price = json.loads(baseline["firms"][1]["product_json"])["unit_price_cents"]
    ore_price = base_ore * multiplier
    input_budget = base_ore * 24  # identical spending limit in both arms
    control_quote = base_ore * 2 + 400
    output_quote = control_quote + (ore_price-base_ore)  # half pass-through of 2-unit input cost
    consumer_budget = control_quote * 4

    def purchase(supplier, quantity, price, key):
        return {"type":"purchase_production_input","buyer_firm_id":3,"supplier_firm_id":supplier,
                "quantity":quantity,"unit_price_cents":price,"request_key":key}

    for purpose in ("decision","founder"):
        original = world.gateway.scripted.policies.get(purpose)
        if original is None:
            continue
        def scenario(ctx, original=original):
            actor, tick = (ctx.get("agent") or {}).get("id"), ctx["tick"]
            actions = []
            if actor == ore_owner and tick == 1:
                actions = [{"type":"set_price","firm_id":1,"price":ore_price}]
            elif actor == maker:
                if tick == 1:
                    # One real funded machine; one impossible stock request
                    # records a refusal instead of creating inputs.
                    actions = [purchase(2,1,machine_price,"machine-1"),
                               purchase(2,100_000,machine_price,"machine-stockout")]
                elif tick == 2:
                    actions = [{"type":"install_production_capital","firm_id":3,"request_key":"machine-install"},
                               purchase(1,input_budget//ore_price,ore_price,"material-2"),
                               {"type":"set_price","firm_id":3,"price":output_quote}]
                elif 3 <= tick < DAYS:
                    actions = [purchase(1,input_budget//ore_price,ore_price,f"material-{tick}")]
            elif actor == consumer and tick >= 3:
                quote = next((p for p in ctx.get("prices",[]) if p["firm_id"]==3),None)
                if quote:
                    qty = min(10,consumer_budget//quote["price"])
                    if qty:
                        actions = [{"type":"buy_goods","firm_id":3,"qty":qty}]
            # Fixed ordinary choices isolate the mechanism; non-citizen
            # institutional routes are not replaced.
            if not actions:
                actions = [{"type":"do_nothing"}]
            return {"reasoning":"Declared W7 input price experiment","actions":actions}
        world.gateway.scripted.register(purpose,scenario)
    return {"input_budget_cents":input_budget,"consumer_budget_cents":consumer_budget,
            "input_quote_cents":ore_price,"output_quote_cents":output_quote,"machine_quote_cents":machine_price}


def _report(world, baseline, terms):
    s = world.store
    net = world.economy.production_network
    net.check_invariants()
    if not world.economy.ledger.reconcile()[0] or s.tick != DAYS:
        raise RuntimeError("production experiment did not reach a reconciled day")
    purchases = [dict(r) for r in s.query("SELECT id,tick,buyer_firm_id,supplier_firm_id,product_key,quantity,"
                                        "unit_price_cents,currency_code,status,reason,transaction_id FROM supplier_orders ORDER BY id")]
    batches = [dict(r) for r in s.query("SELECT b.*,l.productive_minutes,l.management_minutes FROM production_batches b "
                                      "JOIN firm_labor_days l ON l.firm_id=b.firm_id AND l.tick=b.tick ORDER BY b.tick,b.firm_id")]
    maker_batches = [r for r in batches if r["firm_id"]==3]
    qty = sum(r["produced_units"] for r in maker_batches)
    cost = sum(r["material_cost_cents"]+r["capital_use_cost_cents"] for r in maker_batches)
    retail = [dict(r) for r in s.query("SELECT tick,buyer_agent_id,quantity,unit_price_cents,transaction_id "
                                     "FROM production_retail_sales WHERE firm_id=3 ORDER BY id")]
    output_quote = world.economy.firms.product(world.economy.firms.get(3))["unit_price_cents"]
    input_quote = world.economy.firms.product(world.economy.firms.get(1))["unit_price_cents"]
    if (output_quote != terms["output_quote_cents"] or input_quote != terms["input_quote_cents"]
            or any(r["unit_price_cents"] != output_quote for r in retail)
            or any(p["unit_price_cents"] != input_quote for p in purchases
                   if p["status"] == "fulfilled" and p["product_key"] == "materials_good")):
        raise RuntimeError("actual settlements or posted quotes differ from intervention terms")
    # Excludes historical opening-stock COGS, wages, other operating costs
    # and tax; this is batch contribution at the declared quote, not profit.
    contribution = qty * output_quote - cost
    material_cash = sum(p["quantity"]*p["unit_price_cents"] for p in purchases
                        if p["status"]=="fulfilled" and p["product_key"]=="materials_good")
    machine_cash = sum(p["quantity"]*p["unit_price_cents"] for p in purchases
                       if p["status"]=="fulfilled" and p["product_key"]=="capital_equipment_good")
    earned_wages = int(s.scalar("SELECT COALESCE(SUM(accrued_cents),0) FROM wage_claims WHERE firm_id=3"))
    paid_wages = int(s.scalar("SELECT COALESCE(SUM(paid_cents),0) FROM wage_claims WHERE firm_id=3"))
    if not any(p["status"]=="refused" and p["reason"]=="supplier stock insufficient" for p in purchases):
        raise RuntimeError("declared supplier stockout did not occur")
    if not any(p["status"]=="fulfilled" and p["product_key"]=="materials_good" for p in purchases):
        raise RuntimeError("no actual material receipt")
    if not qty or not retail or s.scalar("SELECT COUNT(*) FROM production_capital")<1:
        raise RuntimeError("production, consumer sales or installed capital absent")
    return {"baseline":baseline,"terms":terms,"currency_code":baseline["firms"][0]["currency_code"],
            "batches":batches,"purchases":purchases,"retail_receipts":retail,
            "sites":[net.site_at(i,DAYS) for i in (1,2,3)],
            "produced_units":qty,"retail_units":sum(r["quantity"] for r in retail),
            "retail_revenue_cents":sum(r["quantity"]*r["unit_price_cents"] for r in retail),
            "actual_batch_input_and_capital_cost_cents":cost,
            "material_cash_paid_cents":material_cash,"capital_cash_paid_cents":machine_cash,
            "wages_accrued_cents":earned_wages,"wages_paid_cents":paid_wages,
            "batch_contribution_at_posted_quote_cents":contribution,
            "batch_contribution_per_unit_cents": {"numerator":contribution,"denominator":qty},
            "unmet_labor_supported_output_units":sum(r["desired_units"]-r["produced_units"] for r in maker_batches),
            "refused_supplier_orders":sum(p["status"]=="refused" for p in purchases),
            "paid_provider_cost_usd":float(s.scalar("SELECT COALESCE(SUM(cost_usd),0) FROM llm_calls") or 0)}


def run(output):
    output = Path(output)
    output.mkdir(parents=True,exist_ok=False)
    base_config = load_config(PROFILE)
    arms = {}
    for label,multiplier in (("control",1),("treatment",2)):
        root=output/label
        root.mkdir()
        config=copy.deepcopy(base_config)
        config["checkpoint_dir"]=str(root/"checkpoints")
        config["budget"]["cap_usd"]=10.0  # all routes remain provider-free
        path=root/"world.db"
        world=_open(path,config)
        try:
            baseline=_declare(world)
            terms=_script(world,baseline,multiplier)
            for _ in range(2):
                _advance(world)
            asyncio.run(world.step(pause_after_phase="NIGHT_CLOSE"))
            if world.store.get_meta()["active_tick"]!=3:
                raise RuntimeError("requested interruption did not persist the phase frontier")
        finally:
            world.close()
        world=_open(path,config)
        try:
            _script(world,baseline,multiplier)
            while world.store.tick < DAYS:
                _advance(world)
            report=_report(world,baseline,terms)
            if report["paid_provider_cost_usd"]!=0:
                raise RuntimeError("experiment must remain provider-free")
            report["interrupted_and_resumed"]=True
            report["authoritative_sha256"]=canonical_hashes(world.store)["authoritative_sha256"]
            bundle=export_bundle(world.store,root/"exports")
            report["export_contract"]=validate_bundle(bundle,database=world.store)["contract_id"]
            arms[label]=report
        finally:
            world.close()
        before=hashlib.sha256(path.read_bytes()).hexdigest()
        replay_config=copy.deepcopy(config)
        replay_config["replay_source_path"]=str(path)
        replay=_open(root/"replay.db",replay_config,replay=True)
        try:
            if _declare(replay)!=baseline:
                raise RuntimeError("declared replay baseline differs")
            def unexpected_provider(_ctx):
                raise RuntimeError("recorded replay must not call a provider")
            for purpose in list(replay.gateway.scripted.policies):
                replay.gateway.scripted.register(purpose,unexpected_provider)
            while replay.store.tick < DAYS:
                _advance(replay)
            proof=verify_replay(path,replay.store.path)
            if not proof["exact"]:
                raise RuntimeError(f"recorded production replay differs: {proof['differences']}")
            report["replay_exact"]=True
        finally:
            replay.close()
        if hashlib.sha256(path.read_bytes()).hexdigest()!=before:
            raise RuntimeError("replay modified the recorded source")
        report["source_sha256"]=before
    c,t=arms["control"],arms["treatment"]
    if c["baseline"]!=t["baseline"]:
        raise RuntimeError("paired initial states differ")
    # Known-answer direction for this exact synthetic fixture and policy;
    # a silent missing or ineffective price intervention is a failed run.
    cm,tm=c["batch_contribution_per_unit_cents"],t["batch_contribution_per_unit_cents"]
    if not (t["terms"]["input_quote_cents"]==2*c["terms"]["input_quote_cents"]
            and t["terms"]["output_quote_cents"]>c["terms"]["output_quote_cents"]
            and c["produced_units"]>t["produced_units"]>0
            and c["retail_units"]>t["retail_units"]>0
            and t["unmet_labor_supported_output_units"]>c["unmet_labor_supported_output_units"]
            and cm["numerator"]*tm["denominator"]>tm["numerator"]*cm["denominator"]):
        raise RuntimeError("declared price, output, demand and contribution response did not occur")
    result={"claim":"paired provider-free controlled mechanics only","seed":base_config["seed"],"ticks":DAYS,
            "varying_term":"day-one materials supplier quote, doubled in treatment",
            "arms":arms,"limitations":["Fixed input and consumer budgets and half cost pass-through are declared policy, not optimized decisions.",
               "Batch contribution uses actual produced input/equipment costs at the posted quote; excludes wages, opening inventory, tax and other expenses. It is not realized profit.",
               "One simulated seed; not an empirical estimate. Same-region same-currency spot orders; no transport model."]}
    (output/"comparison.json").write_text(json.dumps(result,sort_keys=True,indent=2)+"\n")
    return result


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output",required=True,type=Path)
    result=run(parser.parse_args().output)
    print(json.dumps({label:{k:arm[k] for k in ("produced_units","retail_units","unmet_labor_supported_output_units",
                    "batch_contribution_per_unit_cents","refused_supplier_orders")} for label,arm in result["arms"].items()},indent=2))
