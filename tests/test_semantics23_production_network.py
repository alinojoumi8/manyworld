"""Known-answer physical production and supplier/capital accounting."""
import json
import random

import pytest

from engine.actions import ActionExecutor
from engine.core import Economy
from engine.production_network import ProductionError
from tests.conftest import make_agent, make_bank


@pytest.fixture
def network(store):
    config = {"engine_semantics_version": 23, "seed": 1, "lifecycle": {"birth_annual_prob": 0},
              "production_network": {"sites": [
                  {"firm_id": 1, "resource_units": 24},
                  {"firm_id": 2, "resource_units": 2},
                  {"firm_id": 3, "recipe": {"ore": 2},
                   "capital": {"product_key": "machine", "daily_units": 3, "lifetime_units": 5}},
              ]}}
    store.execute("UPDATE run_meta SET config_json=?", (json.dumps(config),))
    e = Economy(store, config, random.Random(1), random.Random(2))
    e.ensure_system_accounts()
    region = store.insert("regions", region_key="network", name="Network", currency_code="USD",
                          population_target=10, specialization_json="{}", x=0.5, y=0.5,
                          legal_ruleset="northstar-us-inspired-1.0")
    bank = make_bank(e)
    owners = [make_agent(e, bank, name, cash=100_000, region_id=region)[0]
              for name in ("Miner", "Machine operator", "Widget maker", "Buyer")]
    for owner, product, output, price in zip(owners, ("ore", "machine", "widget"), (6, 2, 6), (20, 101, 100)):
        e.firms.found_firm(0, owner, product, "manufacturing", opening_capital_cents=10_000,
                          product={"product":product,"output_per_worker":output,
                                   "unit_price_cents":price,"base_input_cost_cents":5})
    e.households.initialize()
    e.production_network.initialize()
    return e, owners


def _buy(e, actor, seller, quantity, price, key, tick):
    return ActionExecutor(e).execute_action(tick, actor, {"type":"purchase_production_input",
        "buyer_firm_id":3,"supplier_firm_id":seller,"quantity":quantity,
        "unit_price_cents":price,"request_key":key})


def _install(e, actor, key, tick):
    return ActionExecutor(e).execute_action(tick, actor, {
        "type":"install_production_capital","firm_id":3,"request_key":key})


def _day(e, tick):
    e.daily_time.prepare_day(tick)
    e.firms.produce(tick)
    e.daily_time.check_invariants()
    e.production_network.check_invariants()
    assert e.ledger.reconcile()[0]


def test_real_supplier_receipts_recipe_capacity_and_wear(network):
    e, owners = network
    s = e.store
    buyer = owners[2]
    _day(e, 1)
    assert [s.scalar("SELECT inventory FROM firms WHERE id=?", (i,)) for i in (1,2,3)] == [6,2,0]
    assert s.scalar("SELECT COUNT(*) FROM transactions WHERE kind='production_input'") == 0
    assert not _buy(e, owners[0], 1, 2, 20, "unauthorized", 1)["ok"]
    assert not _buy(e,buyer,1,7,20,"stockout",1)["ok"]
    assert not _buy(e,buyer,1,2,21,"wrong-quote",1)["ok"]
    assert not _install(e,buyer,"no-machine",1)["ok"]
    before = [e.ledger.balance(s.scalar("SELECT account_id FROM firms WHERE id=?", (i,))) for i in (1,2,3)]
    ore = _buy(e,buyer,1,6,20,"ore-1",1)
    machine = _buy(e,buyer,2,1,101,"machine-1",1)
    assert ore["ok"] and machine["ok"], (ore,machine)
    assert _buy(e,buyer,1,6,20,"ore-1",1)["idempotent_retry"]
    assert not _buy(e,buyer,1,5,20,"ore-1",1)["ok"]
    cap = _install(e,buyer,"install-1",1)
    assert cap["ok"]
    assert _install(e,buyer,"install-1",1)["idempotent_retry"]
    assert not _install(e,buyer,"second-install",1)["ok"]
    assert [e.ledger.balance(s.scalar("SELECT account_id FROM firms WHERE id=?", (i,))) for i in (1,2,3)] == [
        before[0]+120,before[1]+101,before[2]-221]
    _day(e,2)
    batch = s.query_one("SELECT * FROM production_batches WHERE firm_id=3 AND tick=2")
    assert (batch["material_capacity"],batch["capital_capacity"],batch["produced_units"],
            batch["material_cost_cents"],batch["capital_use_cost_cents"]) == (3,3,3,120,60)
    sale = e.firms.buy_goods(2,owners[3],3,2)
    assert sale["ok"] and sale["total_cents"]==200
    assert ActionExecutor(e).execute_action(2,owners[0],{"type":"set_price","firm_id":1,"price":30})["ok"]
    assert _buy(e,buyer,1,4,30,"ore-2",2)["ok"]
    _day(e,3)
    batch = s.query_one("SELECT * FROM production_batches WHERE firm_id=3 AND tick=3")
    assert (batch["capital_capacity"],batch["produced_units"],batch["material_cost_cents"],
            batch["capital_use_cost_cents"]) == (2,2,120,41)
    assert s.scalar("SELECT SUM(cost_cents) FROM production_capital_uses") == 101
    assert ActionExecutor(e).execute_action(3,owners[0],{"type":"set_price","firm_id":1,"price":25})["ok"]
    assert _buy(e,buyer,1,2,25,"ore-3",3)["ok"]
    _day(e,4)
    batch = s.query_one("SELECT * FROM production_batches WHERE firm_id=3 AND tick=4")
    assert batch["capital_capacity"]==0 and batch["produced_units"]==0
    assert s.scalar("SELECT inventory FROM firms WHERE id=3")==3
    assert s.scalar("SELECT COUNT(*) FROM production_retail_sales")==1
    assert s.scalar("SELECT COUNT(*) FROM supplier_orders WHERE status='refused'")==2
    assert e.production_network.site_at(3,1)["finished_stock_units"]==0
    assert e.production_network.site_at(3,2)["finished_stock_units"]==1
    assert e.production_network.site_at(3,2)["material_stock"]=={"ore":4}
    assert _buy(e,buyer,2,1,101,"replacement",4)["ok"]
    assert _install(e,buyer,"replacement-install",4)["ok"]
    _day(e,5)
    batch=s.query_one("SELECT * FROM production_batches WHERE firm_id=3 AND tick=5")
    assert (batch["produced_units"],batch["material_cost_cents"])==(1,50)
    assert e.production_network.site_at(3,5)["capital"]["remaining_lifetime_units"]==4
    assert e.production_network.site_at(1,5)["resource_remaining_units"]==0
    e.production_network.check_invariants()
    # Reconciliation must fail on a stock not supported by recorded receipts.
    with pytest.raises(ProductionError, match="finished inventory"):
        with s.savepoint("corrupt_test"):
            s.execute("UPDATE firms SET inventory=inventory+1 WHERE id=3")
            e.production_network.check_invariants()
    e.production_network.check_invariants()


def test_atomic_supplier_failure_and_invalid_inputs(network, monkeypatch):
    e, owners = network
    s = e.store
    _day(e,1)
    actor=owners[2]
    snapshot=lambda: (s.scalar("SELECT inventory FROM firms WHERE id=1"),
                      s.scalar("SELECT COUNT(*) FROM supplier_orders"),
                      s.scalar("SELECT COUNT(*) FROM transactions"))
    before=snapshot()
    for quantity in (0,-1,True,100001):
        assert not _buy(e,actor,1,quantity,20,"bad",1)["ok"]
    assert not _buy(e,actor,1,1,20,"\x00bad",1)["ok"]
    assert snapshot()==before
    original=s.insert
    def fail(table, **fields):
        if table=="supplier_orders":
            raise RuntimeError("injected receipt write failure")
        return original(table,**fields)
    monkeypatch.setattr(s,"insert",fail)
    assert not _buy(e,actor,1,2,20,"rollback",1)["ok"]
    assert snapshot()==before
    e.production_network.check_invariants()


def test_legacy_explicit_opt_out(store):
    e=Economy(store,{"engine_semantics_version":22},random.Random(1),random.Random(2))
    assert not e.production_network.enabled
    assert not e.production_network.purchase(1,1,{})["ok"]
    assert store.scalar("SELECT COUNT(*) FROM production_sites")==0


def test_cash_refusal_and_untyped_trade_block(network):
    e,owners=network
    s=e.store
    _day(e,1)
    buyer_account=s.scalar("SELECT account_id FROM firms WHERE id=3")
    balance=e.ledger.balance(buyer_account)
    target=e.ledger.agent_checking_id(owners[2])
    e.ledger.transfer(1,buyer_account,target,balance,kind="declared_fixture_cash_withdrawal")
    before=s.scalar("SELECT inventory FROM firms WHERE id=1")
    receipt=_buy(e,owners[2],1,1,20,"no_cash",1)
    assert not receipt["ok"] and receipt["reason"]=="buyer cash insufficient"
    assert _buy(e,owners[2],1,1,20,"no_cash",1)["idempotent_retry"]
    assert s.scalar("SELECT inventory FROM firms WHERE id=1")==before
    assert s.scalar("SELECT COUNT(*) FROM transactions WHERE kind='supplier_purchase'")==0
    result=e.regions.create_shipment(1,owners[0],{"exporter_firm_id":1,"importer_firm_id":3})
    assert not result["ok"] and "typed local supplier contract" in result["reason"]
    e.production_network.check_invariants()

def test_historical_context_and_real_participant_catalog(tmp_path):
    from agents.participant import ParticipantService
    from research.production_network_experiment import _open
    from run_config import load_config
    config=load_config("runs/production-network-rehearsal.yaml")
    config["checkpoint_dir"]=str(tmp_path/"checkpoints")
    world=_open(tmp_path/"world.db",config)
    try:
        s=world.store
        operator=world.economy.business_control.operator_at(3)
        actor=s.query_one("SELECT * FROM agents WHERE id=?",(operator,))
        ctx=world.runtime.ctx.build(actor,1,read_only=True)
        assert [site["firm_id"] for site in ctx["production_network"]["sites"]]==[3]
        system,prompt=world.runtime.ctx.render_prompt(ctx)
        assert "Semantics 23 physical production" in system and "PRODUCTION NETWORK" in prompt
        catalog=ParticipantService(s,world.runtime.ctx,config).action_catalog(operator)
        assert "purchase_production_input" in {item["type"] for item in catalog}
        outsider=s.scalar("SELECT id FROM agents WHERE id NOT IN (SELECT founder_agent_id FROM firms) AND kind='citizen' AND age>=18 LIMIT 1")
        assert world.economy.production_network.decision_context(outsider,0) is None
        place=s.scalar("SELECT id FROM places WHERE owner_type='firm' AND owner_id=3 AND kind='firm_workplace'")
        assert world.economy.city.place_detail(place,0)["production_network"]["firm_id"]==3
    finally:
        world.close()
