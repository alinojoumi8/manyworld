"""Known-answer Semantics 24 supplier deliveries and paid household days."""
from __future__ import annotations

import pytest

from engine.production_network import ProductionError
from research.production_network_experiment import _open
from research.hashing import HashContractError, canonical_hashes, load_hash_contract
from run_config import load_config
from server.projections.construction import build_construction_projects


@pytest.fixture
def world(tmp_path):
    w = _open(tmp_path / "housing.db", load_config("runs/housing-construction-rehearsal.yaml"))
    try:
        yield w
    finally:
        w.close()


def _action(world, tick, actor, kind, key, **kwargs):
    return world.runtime.executor.execute_action(tick, actor,
        {"type": kind, "dedupe_key": key, **kwargs})


def _propose(world, owner=18, name="home", funding=5000):
    return _action(world, 1, owner, "propose_construction", f"{name}-propose",
        owner_type="agent", owner_id=owner, region_id=1, site_key=name,
        target_place_type="private_home", name=name, required_funding_cents=funding,
        required_work_units=2)


def _terms(world, project, owner=18, **kwargs):
    return _action(world, 1, owner, "specify_construction_materials",
        kwargs.pop("key", "material-terms"), project_id=project,
        product_key=kwargs.pop("product", "materials_good"), units_per_work=kwargs.pop("units",2),
        daily_rent_cents=kwargs.pop("rent",300), **kwargs)


def _fund(world, project, owner=18, funding=5000):
    permit = _action(world, 2, owner, "apply_construction_permit", "permit-0001", project_id=project)
    assert permit["ok"], permit
    approved = _action(world, 3, 25, "decide_construction_permit", "approval-0001",
        case_id=permit["permit_case_id"], decision="approve", reason_code="requirements_verified")
    assert approved["ok"], approved
    funded = _action(world, 4, owner, "contribute_construction_funding", "funding-0001",
        project_id=project, amount_cents=funding)
    assert funded["ok"], funded
    world.economy.daily_time.prepare_day(5)


def _work(world, project, *, supplier=1, tick=5, key="material-work", procurement=3196):
    action = dict(project_id=project, work_units=2, wage_cents=500, procurement_cents=procurement)
    if supplier is not None:
        action["supplier_firm_id"] = supplier
    return _action(world, tick, 18, "perform_construction_work", key, **action)


def _rent(world, project, actor=17, tick=5, key="rent-house-0001", amount=300):
    return _action(world, tick, actor, "rent_construction_home", key,
                   project_id=project, quoted_rent_cents=amount)


def test_material_stock_wages_funding_and_paid_occupancy(world):
    e, s = world.economy, world.store
    proposed = _propose(world)
    assert proposed["ok"], proposed
    project = proposed["project_id"]
    assert not _propose(world, owner=17)["ok"]
    assert not _terms(world, project, owner=17)["ok"]
    assert not _terms(world, project, product="nonexistent", key="bad-material")["ok"]
    assert not _action(world, 1, 18, "apply_construction_permit", "no-terms-permit", project_id=project)["ok"]
    specified = _terms(world, project)
    assert specified["ok"], specified
    assert _terms(world, project)["idempotent"]
    assert not _rent(world, project, key="early-rent")["ok"]
    _fund(world, project)
    stock = e.firms.get(1)["inventory"]
    escrow = s.scalar("SELECT escrow_account_id FROM construction_projects WHERE id=?", (project,))
    assert "requires a supplier" in _work(world, project, supplier=None, key="missing-supplier")["reason"]
    assert "required material" in _work(world, project, supplier=2, key="wrong-supplier")["reason"]
    assert "material quote" in _work(world, project, procurement=3195, key="wrong-quote")["reason"]
    assert e.firms.get(1)["inventory"] == stock
    assert e.ledger.balance(escrow) == 5000
    complete = _work(world, project)
    assert complete["ok"], complete
    assert complete["status"] == "completed"
    place = complete["place_id"]
    assert e.firms.get(1)["inventory"] == stock - 4
    assert e.production_network.site_at(1, 4)["finished_stock_units"] == stock
    assert e.production_network.site_at(1, 5)["finished_stock_units"] == stock - 4
    assert e.ledger.balance(escrow) == 0
    assert complete["refund_cents"] == 1304
    assert _work(world, project)["idempotent"]
    assert e.city._home_place(1,18,5) != place
    assert e.housing.rent_options(5,18) == []
    assert e.housing.rent_options(5,17)[0]["project_id"] == project
    before = {actor:e.ledger.balance(e.ledger.agent_checking_id(actor)) for actor in [17,18,19]}
    assert not _rent(world, project, actor=18, key="owner-rent")["ok"]
    assert not _rent(world, project, amount=299, key="wrong-rent")["ok"]
    paid = _rent(world, project)
    assert paid["ok"], paid
    assert _rent(world, project)["idempotent"]
    assert not _rent(world, project, actor=19, key="rival-rent")["ok"]
    assert e.housing.rent_options(5,19) == []
    assert e.ledger.balance(e.ledger.agent_checking_id(17)) == before[17] - 300
    assert e.ledger.balance(e.ledger.agent_checking_id(18)) == before[18] + 300
    assert e.ledger.balance(e.ledger.agent_checking_id(19)) == before[19]
    e.city.establish_effective_presence(5)
    assert s.scalar("SELECT place_id FROM effective_presence WHERE agent_id=17 AND tick=5 AND slot='evening'") == place
    assert e.city._home_place(1,17,6) != place
    assert s.scalar("SELECT MAX(end_tick) FROM occupancy_leases WHERE agent_id=17 AND place_id=?", (place,)) == 5
    e.city._sync_routine_leases(6)
    e.city.establish_effective_presence(6)
    before_completion = build_construction_projects(s, as_of_tick=4)["housing_supply"]
    booked = build_construction_projects(s, as_of_tick=5)["housing_supply"]
    after = build_construction_projects(s, as_of_tick=6)["housing_supply"]
    assert before_completion == []
    assert booked == [{"region_id":1,"currency_code":"USD","completed_rental_homes":1,
        "paid_household_days":1,"settled_rent_cents":300,"unbooked_homes":0,"occupied_homes":1}]
    assert after[0]["occupied_homes"] == 0
    assert after[0]["unbooked_homes"] == 1
    e.housing.check_invariants()
    e.production_network.check_invariants()
    assert e.ledger.reconcile()[0]
    assert canonical_hashes(s)["contract_id"] == "hash-contract-v14"
    with pytest.raises(HashContractError,match="requires hash-contract-v14"):
        canonical_hashes(s,load_hash_contract("research/hash-contract-v13.json"))


def test_material_delivery_tampering_rejected(world):
    e = world.economy
    project = _propose(world)["project_id"]
    assert _terms(world, project)["ok"]
    _fund(world, project)
    assert _work(world, project)["ok"]
    with pytest.raises(ProductionError,match="construction project funding"):
        with e.store.savepoint("broken_escrow"):
            e.store.execute("UPDATE construction_projects SET refunded_funding_cents=0 WHERE id=?", (project,))
            e.housing.check_invariants()
    e.housing.check_invariants()


def test_stockout_does_not_spend_escrow_or_create_place_and_cancel_refunds(world):
    e, s = world.economy, world.store
    project = _propose(world, funding=50000)["project_id"]
    assert _terms(world, project, units=20)["ok"]
    _fund(world, project, funding=50000)
    stock = e.firms.get(1)["inventory"]
    assert stock < 40
    before = s.scalar("SELECT COUNT(*) FROM transactions")
    refused = _work(world, project, procurement=799*40)
    assert not refused["ok"] and "stock insufficient" in refused["reason"]
    assert s.scalar("SELECT COUNT(*) FROM transactions") == before
    assert e.firms.get(1)["inventory"] == stock
    assert s.scalar("SELECT place_id FROM construction_projects WHERE id=?", (project,)) is None
    cancelled = _action(world, 5, 18, "cancel_construction", "cancel-001", project_id=project, reason_code="owner_cancelled")
    assert cancelled["ok"] and cancelled["refund_cents"] == 50000
    e.housing.check_invariants()
    e.production_network.check_invariants()
    assert e.ledger.reconcile()[0]


def test_owner_occupied_material_home_is_not_a_rental_offer(world):
    project = _propose(world)["project_id"]
    assert _terms(world, project, rent=None)["ok"]
    _fund(world, project)
    completed = _work(world, project)
    assert completed["ok"]
    assert world.economy.city._home_place(1,18,5) == completed["place_id"]
    assert not _rent(world, project)["ok"]
    assert world.economy.housing.rent_options(5,17) == []
    assert build_construction_projects(world.store,as_of_tick=5)["housing_supply"] == []


def test_public_api_historical_projection_and_material_contract(world):
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from server.v2_api import install_v2_routes

    project = _propose(world)["project_id"]
    assert _terms(world, project)["ok"]
    _fund(world, project)
    assert _work(world, project)["ok"]
    assert _rent(world, project)["ok"]
    world.economy.city.establish_effective_presence(5)
    world.store.set_meta(tick=5)
    app = FastAPI()
    install_v2_routes(app, world, SimpleNamespace(hosted_safe=False))
    with TestClient(app) as client:
        for tick in (4,5):
            r = client.get("/api/v2/world-map",params={"tick":tick,"layers":"construction_projects"})
            assert r.status_code == 200
            data = r.json()["data"]
            assert data["construction_projects"][0]["material_contract"]["consumed_units"] == (4 if tick == 5 else 0)
            assert data["housing_supply"] == ([] if tick == 4 else [{"region_id":1,"currency_code":"USD",
                "completed_rental_homes":1,"paid_household_days":1,"settled_rent_cents":300,
                "unbooked_homes":0,"occupied_homes":1}])
        detail = client.get(f"/api/v2/construction-projects/{project}",params={"tick":5}).json()["data"]["project"]
        assert detail["material_contract"] == {"product_key":"materials_good","currency_code":"USD",
            "required_units":4,"consumed_units":4,"supplier_paid_cents":3196,"daily_rent_cents":300}
        assert "housing" not in detail and "payer_agent_id" not in repr(detail)
        world.store.update("agents",18,population_tier="periphery",pinned_core=0)
        hidden = client.get(f"/api/v2/construction-projects/{project}",params={"tick":5})
        assert hidden.status_code == 404
        regional = client.get("/api/v2/construction-projects",params={"tick":5}).json()["data"]
        assert regional["housing_supply"][0]["paid_household_days"] == 1
        assert regional["projects"]["items"][0]["privacy"] == "aggregated_private"
        assert "material_contract" not in regional["projects"]["items"][0]



def test_refused_rent_public_receipt_does_not_link_private_household(world):
    from server.projections.events import build_events
    from server.projections.education import private_action_receipt
    project = _propose(world)["project_id"]
    rejected = _rent(world, project, tick=1, key="private-refusal")
    assert not rejected["ok"]
    events = build_events(world.store, as_of_tick=1, kinds=("action_rejected",))["items"]
    event = events[-1]
    assert event["subject_id"] is None
    assert event["payload"] == {"action":{"type":"rent_construction_home"},"visibility":"private_housing"}
    assert private_action_receipt("rent_construction_home",
        {"ok":True,"rent_id":1,"project_id":project,"transaction_id":42})[1] == {"ok":True,"visibility":"private_housing"}
