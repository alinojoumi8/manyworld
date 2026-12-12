"""Known-answer physical production and supplier/capital accounting."""
import json
import random
import sqlite3

import pytest

from engine.actions import ActionExecutor
from engine.core import Economy
from engine.education import EducationError
from engine.production_network import ProductionError
from tests.conftest import make_agent, make_bank


def _build_network(store, *, cross_bank=False, output_key="ore", input_key="ore",
                   capital_key="machine", initialize=True, enforce_nonnegative=None):
    config = {"engine_semantics_version": 23, "seed": 1, "lifecycle": {"birth_annual_prob": 0},
              "production_network": {"sites": [
                  {"firm_id": 1, "resource_units": 24},
                  {"firm_id": 2, "resource_units": 2},
                  {"firm_id": 3, "recipe": {input_key: 2},
                   "capital": {"product_key": capital_key, "daily_units": 3, "lifetime_units": 5}},
              ]}}
    if enforce_nonnegative is not None:
        config["ledger"]={"enforce_non_negative_balances":enforce_nonnegative}
    store.execute("UPDATE run_meta SET config_json=?", (json.dumps(config),))
    e = Economy(store, config, random.Random(1), random.Random(2))
    e.ensure_system_accounts()
    region = store.insert("regions", region_key="network", name="Network", currency_code="USD",
                          population_target=10, specialization_json="{}", x=0.5, y=0.5,
                          legal_ruleset="northstar-us-inspired-1.0")
    bank = make_bank(e)
    second_bank = make_bank(e,name="OtherBank") if cross_bank else bank
    owners = [make_agent(e, bank if index<2 else second_bank, name, cash=100_000, region_id=region)[0]
              for index,name in enumerate(("Miner", "Machine operator", "Widget maker", "Buyer"))]
    for owner, product, output, price in zip(owners, (output_key, "machine", "widget"), (6, 2, 6), (20, 101, 100)):
        e.firms.found_firm(0, owner, product, "manufacturing", opening_capital_cents=10_000,
                          product={"product":product,"output_per_worker":output,
                                   "unit_price_cents":price,"base_input_cost_cents":5})
    e.households.initialize()
    if initialize:
        e.production_network.initialize()
    return e, owners


@pytest.fixture
def network(store,request):
    return _build_network(store,cross_bank=getattr(request,"param",False))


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
    # Purchasing/installing after the day-one zero-output settlement cannot
    # reuse the labor that already received its batch receipt.
    e.firms.produce(1)
    assert s.scalar("SELECT produced_units FROM production_batches WHERE firm_id=3 AND tick=1")==0
    assert s.scalar("SELECT COUNT(*) FROM firm_labor_days WHERE firm_id=3 AND tick=1")==1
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
    # The full-history material audit agrees with each independent daily scan.
    for day in range(1,6):
        e.production_network.check_invariants(tick=day)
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
    e.production_network.initialize()
    e.production_network.validate_existing()
    e.production_network.check_invariants()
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
    from agents.participant import ParticipantError, ParticipantService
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
        participant=ParticipantService(s,world.runtime.ctx,config)
        catalog=participant.action_catalog(operator)
        offer=next(item for item in catalog if item["type"]=="purchase_production_input")
        action=offer["action"]
        assert participant.normalize_action(operator,action)["supplier_firm_id"]==action["supplier_firm_id"]
        with pytest.raises(ParticipantError,match="stale"):
            participant.normalize_action(operator,{**action,"supplier_firm_id":999})
        supplier=action["supplier_firm_id"]
        owner=world.economy.business_control.operator_at(supplier)
        assert ActionExecutor(world.economy).execute_action(0,owner,{
            "type":"set_price","firm_id":supplier,"price":action["unit_price_cents"]+1})["ok"]
        with pytest.raises(ParticipantError,match="not available"):
            participant.normalize_action(operator,action)
        latest=participant.action_catalog(operator)
        assert offer["variant"] not in {item.get("variant") for item in latest}
        outsider=s.scalar("SELECT id FROM agents WHERE id NOT IN (SELECT founder_agent_id FROM firms) AND kind='citizen' AND age>=18 LIMIT 1")
        assert world.economy.production_network.decision_context(outsider,0) is None
        place=s.scalar("SELECT id FROM places WHERE owner_type='firm' AND owner_id=3 AND kind='firm_workplace'")
        assert world.economy.city.place_detail(place,0)["production_network"]["firm_id"]==3
    finally:
        world.close()


def test_school_registration_cannot_reuse_production_firm(network):
    e,_=network
    s=e.store
    assert e.cognition.enabled
    with pytest.raises(EducationError,match="school labor cannot also produce goods"):
        e.education.register_school(0,{"school_key":"shared","firm_id":3,
            "curriculum_key":"labor-v1","skill_key":"labor","session_minutes":60,
            "required_minutes":120,"xp_numerator":1,"xp_denominator":6,
            "min_teacher_level":1,"learners_per_teacher":2,"seats":2,
            "fee_per_session_cents":100,"first_tick":1,"last_tick":10})
    assert s.scalar("SELECT COUNT(*) FROM education_schools")==0
    e.production_network.check_invariants()


def test_retail_and_supplier_receipt_dates_are_authoritative(network):
    e,owners=network
    s=e.store
    _day(e,1)
    firm=e.firms.get(1)
    buyer=e.ledger.agent_checking_id(owners[3])
    before=firm["inventory"]
    with pytest.raises(ProductionError,match="payment does not reconcile"):
        with s.savepoint("wrong_retail_day"):
            txn=e.ledger.transfer(1,buyer,firm["account_id"],20,kind="goods_purchase")
            s.update("firms",1,inventory=before-1)
            e.production_network.retail_receipt(2,firm,owners[3],buyer,1,20,txn)
            e.production_network.check_invariants()
    assert s.scalar("SELECT inventory FROM firms WHERE id=1")==before
    assert not s.scalar("SELECT COUNT(*) FROM production_retail_sales")
    with pytest.raises(ProductionError,match="payment does not reconcile"):
        with s.savepoint("wrong_supplier_day"):
            source=e.firms.get(3)["account_id"]
            txn=e.ledger.transfer(1,source,firm["account_id"],20,kind="supplier_purchase")
            s.update("firms",1,inventory=before-1)
            s.insert("supplier_orders",tick=2,actor_id=owners[2],request_key="bad-day",
                buyer_firm_id=3,supplier_firm_id=1,product_key="ore",quantity=1,
                unit_price_cents=20,currency_code="USD",buyer_account_id=source,
                supplier_account_id=firm["account_id"],status="fulfilled",transaction_id=txn)
            e.production_network.check_invariants()
    assert not s.scalar("SELECT COUNT(*) FROM supplier_orders")
    e.production_network.check_invariants()


def test_production_and_retail_failed_receipts_roll_back(network,monkeypatch):
    e,owners=network
    s=e.store
    _day(e,1)
    assert _buy(e,owners[2],1,6,20,"ore",1)["ok"]
    assert _buy(e,owners[2],2,1,101,"machine",1)["ok"]
    assert _install(e,owners[2],"install",1)["ok"]
    e.daily_time.prepare_day(2)
    original=s.insert
    def fail_labor(table,**fields):
        if table=="firm_labor_days" and fields["firm_id"]==3:
            raise RuntimeError("injected labor receipt failure")
        return original(table,**fields)
    with monkeypatch.context() as context:
        context.setattr(s,"insert",fail_labor)
        with pytest.raises(RuntimeError,match="injected labor"):
            e.daily_time.produce(2,e.firms.get(3))
    assert not s.scalar("SELECT COUNT(*) FROM production_batches WHERE firm_id=3 AND tick=2")
    assert not s.scalar("SELECT COUNT(*) FROM production_input_uses")
    assert not s.scalar("SELECT COUNT(*) FROM production_capital_uses")
    e.daily_time.produce(2,e.firms.get(3))
    assert s.scalar("SELECT inventory FROM firms WHERE id=3")==3
    with e.firms.firm_batch_cache():
        with monkeypatch.context() as context:
            def fail_retail(*args,**kwargs):
                raise RuntimeError("injected retail receipt failure")
            context.setattr(e.production_network,"retail_receipt",fail_retail)
            with pytest.raises(RuntimeError,match="injected retail"):
                e.firms.buy_goods(2,owners[3],3,2)
        assert s.scalar("SELECT inventory FROM firms WHERE id=3")==3
        assert e.firms.buy_goods(2,owners[3],3,3)["qty"]==3
    assert s.scalar("SELECT inventory FROM firms WHERE id=3")==0
    e.production_network.check_invariants()
    assert e.ledger.reconcile()[0]


def test_full_and_daily_audits_reject_non_fifo_lot_selection(network,monkeypatch):
    e,owners=network
    _day(e,1)
    assert _buy(e,owners[2],1,2,20,"first-lot",1)["ok"]
    assert ActionExecutor(e).execute_action(1,owners[0],{
        "type":"set_price","firm_id":1,"price":30})["ok"]
    assert _buy(e,owners[2],1,4,30,"second-lot",1)["ok"]
    assert _buy(e,owners[2],2,1,101,"machine",1)["ok"]
    assert _install(e,owners[2],"install",1)["ok"]
    # Deliver a real one-unit labor target so only one of two eligible lots is needed.
    assert ActionExecutor(e).execute_action(1,owners[2],{
        "type":"set_time_plan","request_key":"short-day","work_minutes":80,
        "care_minutes":0,"work_firm_id":3})["ok"]
    e.daily_time.prepare_day(2)
    labor=e.daily_time.labor_supported_output(2,3,6)
    assert labor[2]==1
    original=e.production_network._lots
    with pytest.raises(ProductionError,match="FIFO material usage"):
        with e.store.savepoint("wrong_fifo"):
            with monkeypatch.context() as context:
                context.setattr(e.production_network,"_lots",lambda *a,**k:list(reversed(original(*a,**k))))
                e.production_network.settle(2,e.firms.get(3),e.production_network.site(3),*labor)
            with pytest.raises(ProductionError,match="FIFO material usage"):
                e.production_network.check_invariants(tick=2)
            e.production_network.check_invariants()
    assert not e.store.scalar("SELECT COUNT(*) FROM production_input_uses")
    e.production_network.check_invariants()


def test_unicode_request_key_identity_is_idempotent(network):
    e,owners=network
    _day(e,1)
    first=_buy(e,owners[2],1,2,20,"\u00e9"*49,1)
    retry=_buy(e,owners[2],1,2,20,"e\u0301"*49,1)
    assert first["ok"] and retry["idempotent_retry"] and first["order_id"]==retry["order_id"]
    assert _buy(e,owners[2],2,1,101,"machine",1)["ok"]
    first=_install(e,owners[2],"\u00e9"*49,1)
    retry=_install(e,owners[2],"e\u0301"*49,1)
    assert first["ok"] and retry["idempotent_retry"]
    assert e.store.scalar("SELECT COUNT(*) FROM production_capital")==1
    assert e.store.scalar("SELECT COUNT(*) FROM supplier_orders")==2
    e.production_network.check_invariants()


def test_full_audit_rejects_negative_historical_finished_stock(network):
    e,owners=network
    _day(e,1)
    assert _buy(e,owners[2],1,6,20,"material",1)["ok"]
    assert _buy(e,owners[2],2,1,101,"machine",1)["ok"]
    assert _install(e,owners[2],"install",1)["ok"]
    _day(e,2)
    s=e.store
    firm=e.firms.get(3)
    assert firm["inventory"]==3
    buyer=e.ledger.agent_checking_id(owners[3])
    with pytest.raises(ProductionError,match="historical finished stock is negative"):
        with s.savepoint("invalid_historical_sale"):
            txn=e.ledger.transfer(1,buyer,firm["account_id"],100,kind="goods_purchase")
            s.update("firms",3,inventory=2)
            e.production_network.retail_receipt(1,firm,owners[3],buyer,1,100,txn)
            assert e.production_network.site_at(3,1)["finished_stock_units"]==-1
            e.production_network.check_invariants()
    e.production_network.check_invariants()


@pytest.mark.parametrize("network",[True],indirect=True)
def test_cross_bank_payment_survives_bank_failure_audit(network):
    e,owners=network
    s=e.store
    _day(e,1)
    result=_buy(e,owners[2],1,2,20,"cross-bank",1)
    assert result["ok"]
    order=s.query_one("SELECT * FROM supplier_orders WHERE id=?",(result["order_id"],))
    accounts=[s.query_one("SELECT * FROM accounts WHERE id=?",(order[k],))
              for k in ("buyer_account_id","supplier_account_id")]
    assert accounts[0]["bank_id"] != accounts[1]["bank_id"]
    assert s.scalar("SELECT COUNT(*) FROM ledger_entries WHERE txn_id=?",(result["transaction_id"],))==4
    e.bank.fail_bank(2,accounts[0]["bank_id"])
    for account in accounts:
        assert s.scalar("SELECT bank_id FROM accounts WHERE id=?",(account["id"],))==account["bank_id"]
    e.production_network.check_invariants()
    assert e.ledger.reconcile()[0]


@pytest.mark.parametrize("terms",[
    {"output_key":"cafe\u0301_good","input_key":"caf\u00e9_good"},
    {"output_key":"caf\u00e9_good","input_key":"cafe\u0301_good"},
    {"capital_key":"machine\u0301"},
])
def test_genesis_rejects_non_nfc_registered_product_identifiers(store,terms):
    e,_=_build_network(store,initialize=False,**terms)
    with pytest.raises(ProductionError,match="Unicode NFC spelling"):
        e.production_network.initialize()
    assert e.store.scalar("SELECT COUNT(*) FROM production_sites")==0


def test_genesis_accepts_nfc_registered_product_identifiers(store):
    e,owners=_build_network(store,output_key="caf\u00e9_good",input_key="caf\u00e9_good")
    _day(e,1)
    assert _buy(e,owners[2],1,2,20,"nfc-product",1)["ok"]
    e.production_network.check_invariants()


def test_full_and_daily_audits_recompute_delivered_labor_not_matching_receipts(network):
    e,_=network
    s=e.store
    e.daily_time.prepare_day(1)
    firm=e.firms.get(1)
    site=e.production_network.site(1)
    assert e.daily_time.labor_supported_output(1,1,6)==(480,0,6,0)
    with pytest.raises(ProductionError,match="production batch and delivered labor"):
        with s.savepoint("understated_labor"):
            e.production_network.settle(1,firm,site,0,0,0,0)
            with pytest.raises(ProductionError,match="production batch and delivered labor"):
                e.production_network.check_invariants(tick=1)
            e.production_network.check_invariants()
    assert s.scalar("SELECT COUNT(*) FROM production_batches")==0
    e.firms.produce(1)
    assert s.scalar("SELECT produced_units FROM production_batches WHERE firm_id=1 AND tick=1")==6
    e.production_network.check_invariants()


def test_full_and_scoped_audits_reject_non_fifo_capital_installation(network,monkeypatch):
    e,owners=network
    _day(e,1)
    assert _buy(e,owners[2],2,1,101,"machine-one",1)["ok"]
    assert _buy(e,owners[2],2,1,101,"machine-two",1)["ok"]
    original=e.production_network._lots
    with pytest.raises(ProductionError,match="FIFO capital installation"):
        with e.store.savepoint("wrong_capital_fifo"):
            with monkeypatch.context() as context:
                context.setattr(e.production_network,"_lots",lambda *a,**k:list(reversed(original(*a,**k))))
                assert _install(e,owners[2],"incorrect-install",1)["ok"]
            with pytest.raises(ProductionError,match="FIFO capital installation"):
                e.production_network.check_invariants(tick=1)
            e.production_network.check_invariants()
    assert not e.store.scalar("SELECT COUNT(*) FROM production_capital")
    assert _install(e,owners[2],"correct-install",1)["ok"]
    assert _install(e,owners[2],"second-install",1)["ok"]
    e.production_network.check_invariants(tick=1)
    e.production_network.check_invariants()


def test_wrong_execution_phase_cannot_mutate_production(network):
    e,owners=network
    _day(e,1)
    purchase={"type":"purchase_production_input","buyer_firm_id":3,"supplier_firm_id":2,
              "quantity":1,"unit_price_cents":101,"request_key":"phase-purchase"}
    install={"type":"install_production_capital","firm_id":3,"request_key":"phase-install"}
    s=e.store
    before=s.scalar("SELECT COUNT(*) FROM transactions")
    executor=ActionExecutor(e)
    result=executor.execute_action(1,owners[2],purchase,phase="NIGHT_CLOSE")
    assert not result["ok"] and "EXECUTION" in result["reason"]
    assert s.scalar("SELECT COUNT(*) FROM supplier_orders")==0
    assert s.scalar("SELECT COUNT(*) FROM transactions")==before
    assert executor.execute_action(1,owners[2],purchase)["ok"]
    result=executor.execute_action(1,owners[2],install,phase="MARKET")
    assert not result["ok"] and "EXECUTION" in result["reason"]
    assert not s.scalar("SELECT COUNT(*) FROM production_capital")
    assert executor.execute_action(1,owners[2],install)["ok"]
    e.production_network.check_invariants()


def test_cached_firm_quote_change_refuses_old_supplier_quote(network):
    e,owners=network
    _day(e,1)
    with e.firms.firm_batch_cache():
        assert e.firms.product(e.firms.get(1))["unit_price_cents"]==20
        assert ActionExecutor(e).execute_action(1,owners[0],{
            "type":"set_price","firm_id":1,"price":40})["ok"]
        refused=_buy(e,owners[2],1,1,20,"stale-quote",1)
        assert not refused["ok"] and refused["reason"]=="supplier quote changed"
        assert _buy(e,owners[2],1,1,40,"current-quote",1)["ok"]
    e.production_network.check_invariants()


@pytest.mark.parametrize("enforce_nonnegative",[False,True])
def test_cross_bank_purchase_uses_existing_settlement_on_reserve_shortfall(store,enforce_nonnegative):
    from engine.ledger import SYS_LOSS
    e,owners=_build_network(store,cross_bank=True,enforce_nonnegative=enforce_nonnegative)
    s=e.store
    _day(e,1)
    buyer=s.query_one("SELECT a.* FROM firms f JOIN accounts a ON a.id=f.account_id WHERE f.id=3")
    assert buyer["balance_cents"]>=40
    reserve=s.scalar("SELECT reserve_account_id FROM banks WHERE id=?",(buyer["bank_id"],))
    e.ledger.transfer(1,reserve,e.ledger.system_account(SYS_LOSS),e.ledger.balance(reserve)-7,
                      kind="fixture_reserve_shortfall")
    result=_buy(e,owners[2],1,2,20,"clearing",1)
    assert result["ok"]
    assert e.ledger.balance(reserve)==(0 if enforce_nonnegative else -33)
    legs=s.query("SELECT a.kind,l.delta_cents FROM ledger_entries l JOIN accounts a ON a.id=l.account_id WHERE l.txn_id=?",
                 (result["transaction_id"],))
    assert any(row["kind"]=="clearing_payable" and row["delta_cents"]==-33 for row in legs)==enforce_nonnegative
    assert _buy(e,owners[2],1,2,20,"clearing",1)["idempotent_retry"]
    e.production_network.check_invariants()
    assert e.ledger.reconcile()[0]


def test_production_journals_block_replace_into_conflict_rewrites(network):
    e, owners = network
    _day(e, 1)
    bought = _buy(e, owners[2], 1, 2, 20, "immutable-order", 1)
    assert bought["ok"]
    order = e.store.query_one("SELECT * FROM supplier_orders WHERE id=?", (bought["order_id"],))
    with pytest.raises(sqlite3.IntegrityError, match="production network journal is permanent"):
        e.store.execute(
            "INSERT OR REPLACE INTO production_sites("
            "firm_id,product_key,opening_inventory,resource_units,capital_product_key,"
            "machine_daily_units,machine_lifetime_units) VALUES (1,'forged',99,99,NULL,NULL,NULL)"
        )
    with pytest.raises(sqlite3.IntegrityError, match="production network journal is permanent"):
        e.store.execute(
            "REPLACE INTO supplier_orders("
            "id,tick,actor_id,request_key,buyer_firm_id,supplier_firm_id,product_key,quantity,"
            "unit_price_cents,currency_code,buyer_account_id,supplier_account_id,status,reason,transaction_id) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                order["id"], order["tick"], order["actor_id"], order["request_key"],
                order["buyer_firm_id"], order["supplier_firm_id"], order["product_key"],
                order["quantity"] + 1, order["unit_price_cents"], order["currency_code"],
                order["buyer_account_id"], order["supplier_account_id"],
                order["status"], order["reason"], order["transaction_id"],
            ),
        )
    assert e.store.scalar("SELECT product_key FROM production_sites WHERE firm_id=1") == "ore"
    assert e.store.scalar("SELECT quantity FROM supplier_orders WHERE id=?", (order["id"],)) == 2
    e.production_network.check_invariants()
