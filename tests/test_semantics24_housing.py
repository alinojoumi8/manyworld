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
    permit = _action(world, 2, owner, "apply_construction_permit", f"permit-{project:04d}", project_id=project)
    assert permit["ok"], permit
    approved = _action(world, 3, 25, "decide_construction_permit", f"approval-{project:04d}",
        case_id=permit["permit_case_id"], decision="approve", reason_code="requirements_verified")
    assert approved["ok"], approved
    funded = _action(world, 4, owner, "contribute_construction_funding", f"funding-{project:04d}",
        project_id=project, amount_cents=funding)
    assert funded["ok"], funded
    world.economy.daily_time.prepare_day(5)


def _work(world, project, *, actor=18, supplier=1, tick=5, key="material-work", procurement=3196):
    action = dict(project_id=project, work_units=2, wage_cents=500, procurement_cents=procurement)
    if supplier is not None:
        action["supplier_firm_id"] = supplier
    return _action(world, tick, actor, "perform_construction_work", key, **action)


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
    e.city.establish_effective_presence(5)
    prior_morning = s.scalar("SELECT place_id FROM effective_presence WHERE agent_id=17 AND tick=5 AND slot='morning'")
    paid = _rent(world, project)
    assert paid["ok"], paid
    assert _rent(world, project)["idempotent"]
    assert not _rent(world, project, actor=19, key="rival-rent")["ok"]
    assert e.housing.rent_options(5,19) == []
    assert e.ledger.balance(e.ledger.agent_checking_id(17)) == before[17] - 300
    assert e.ledger.balance(e.ledger.agent_checking_id(18)) == before[18] + 300
    assert e.ledger.balance(e.ledger.agent_checking_id(19)) == before[19]
    e.city.finalize(5)
    e.city.finalize_housing(5)
    assert s.scalar("SELECT place_id FROM effective_presence WHERE agent_id=17 AND tick=5 AND slot='morning'") == prior_morning
    assert prior_morning != place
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
    world.economy.city.establish_effective_presence(5)
    assert _rent(world, project)["ok"]
    world.economy.city.finalize(5)
    world.economy.city.finalize_housing(5)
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


def test_occupied_owner_home_uses_paid_rental_only_in_evening(world):
    loaner = _propose(world)["project_id"]
    assert _terms(world, loaner)["ok"]
    _fund(world, loaner)
    rental = _work(world, loaner)["place_id"]
    own_project = _propose(world, owner=17, name="owned")["project_id"]
    assert _terms(world, own_project, owner=17, rent=None)["ok"]
    _fund(world, own_project, owner=17)
    own = _work(world, own_project, actor=17)["place_id"]
    e, s = world.economy, world.store
    e.city.run_nightly(6)
    assert _rent(world,loaner,tick=6)["ok"]
    e.city.finalize(6)
    e.city.finalize_housing(6)
    assert s.scalar("SELECT place_id FROM effective_presence WHERE agent_id=17 AND tick=6 AND slot='morning'") == own
    assert s.scalar("SELECT place_id FROM effective_presence WHERE agent_id=17 AND tick=6 AND slot='evening'") == rental
    e.housing.check_invariants(tick=6,completed_through=6)


def test_small_material_work_option_uses_feasible_stock_and_local_worker(world):
    project = _propose(world, funding=20_000)["project_id"]
    assert _terms(world,project,units=12)["ok"]
    _fund(world,project,funding=20_000)
    e = world.economy
    row = e.construction._project(project)
    option = e.construction._work_action(18,5,row)
    assert option["work_units"] == 1 and option["procurement_cents"] == 12*799
    result = world.runtime.executor.execute_action(5,18,option)
    assert result["ok"] and result["status"] == "building"
    assert e.construction._work_action(18,5,e.construction._project(project)) is None
    with e.store.savepoint("remote_worker_test"):
        e.store.update("agents", 17, region_id=None)
        assert e.construction._work_action(17,5,row) is None
    e.production_network.check_invariants()


def test_founder_rent_choice_is_optional_not_a_management_replacement(world):
    project = _propose(world)["project_id"]
    assert _terms(world,project)["ok"]
    _fund(world,project)
    assert _work(world,project)["ok"]
    founder = world.economy.business_control.operator_at(3)
    row = world.store.query_one("SELECT * FROM agents WHERE id=?", (founder,))
    assert row["kind"] == "citizen" and founder != 18
    context=world.runtime.ctx.build(row,5,firm_id=3,read_only=True)
    assert context["housing_rental"]["eligible_actions"][0]["project_id"] == project
    system,user=world.runtime.ctx.render_prompt(context)
    assert "Housing rental is optional" in system
    assert "OPTIONAL HOUSING RENTAL" in user
    assert "Manage your firm" in user
    assert "Decide whether to advance the supplied construction project" not in user


def test_private_housing_terminal_events_and_denied_graph_root(world):
    from causal import CausalLinkService
    from server.projections.causal import build_causal_projection
    from server.projections.envelope import ordinary_principal_for_store
    from server.projections.events import build_events

    s = world.store
    project = _propose(world)["project_id"]
    assert not _rent(world,project,tick=1)["ok"]
    proposal_id = s.scalar("SELECT MAX(id) FROM action_proposals WHERE action_type='rent_construction_home'")
    event_id = s.log_event(2,"external_action_executed",
        {"submission_id":"private-submission","actor_id":17,"action_type":"rent_construction_home"},
        phase="EXECUTION",subject_type="agent",subject_id=17)
    public_neighbor = s.log_event(3,"public_neighbor",{"actor_id":17},
        phase="EXECUTION",subject_type="agent",subject_id=17)
    CausalLinkService(s).create("action_proposal",proposal_id,"event",public_neighbor,"triggered","engine")
    projection = build_causal_projection(s,ordinary_principal_for_store(s),"action_proposal",proposal_id,as_of_tick=3)
    assert projection["root"] is None and projection["nodes"] == projection["edges"] == projection["semantic_rows"] == []
    event = build_events(s,as_of_tick=3,kinds=("external_action_executed",))["items"][0]
    assert event["id"] == event_id and event["subject_id"] is None
    assert event["payload"] == {"action":{"type":"rent_construction_home"},"visibility":"private_housing"}
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from server.v2_api import install_v2_routes
    s.set_meta(tick=3)
    app=FastAPI()
    install_v2_routes(app,world,SimpleNamespace(hosted_safe=False))
    with TestClient(app) as client:
        private=client.get(f"/api/v2/causal/{event_id}").json()
        assert private["source_event"]["subject_id"] is None
        assert "payload_json" not in private["source_event"]
        assert private["outcomes"] == private["actions"] == []
        public_id=s.scalar("SELECT proposed_event_id FROM construction_projects WHERE id=?", (project,))
        outcomes=client.get(f"/api/v2/causal/{public_id}").json()["outcomes"]
        hidden=next(row for row in outcomes if row["id"] == event_id)
        assert hidden["subject_id"] is None and "payload_json" not in hidden


def test_same_household_cannot_book_two_homes_and_unaffordable_rent_refuses(world):
    e, s = world.economy, world.store
    first = _propose(world)["project_id"]
    assert _terms(world,first)["ok"]
    _fund(world,first)
    assert _work(world,first)["ok"]
    second = _propose(world,owner=19,name="second")["project_id"]
    assert _terms(world,second,owner=19,rent=1_000_000_000)["ok"]
    _fund(world,second,owner=19)
    assert _work(world,second,actor=19)["ok"]
    assert not _rent(world,second,actor=17,amount=1_000_000_000,key="unaffordable")["ok"]
    assert s.scalar("SELECT COUNT(*) FROM housing_rent_days") == 0
    assert _rent(world,first,actor=17)["ok"]
    # A subsequent quote for another home is rejected before touching money,
    # even if the competing rental would itself be unaffordable.
    rejected = _rent(world,second,actor=17,amount=1_000_000_000,key="double-booking")
    assert not rejected["ok"] and "already has a paid booking" in rejected["reason"]
    assert s.scalar("SELECT COUNT(*) FROM housing_rent_days") == 1
    assert e.ledger.reconcile()[0]


def test_full_audit_detects_missing_historical_evening_presence(world):
    e,s = world.economy,world.store
    project = _propose(world)["project_id"]
    assert _terms(world,project)["ok"]
    _fund(world,project)
    assert _work(world,project)["ok"]
    e.city.establish_effective_presence(5)
    assert _rent(world,project)["ok"]
    # Paid but interrupted before FINALIZE: startup can audit the committed
    # frontier without inventing the unfinished evening.
    s.set_meta(tick=4)
    e.housing.check_invariants()
    e.city.finalize(5)
    e.city.finalize_housing(5)
    s.set_meta(tick=5)
    e.housing.check_invariants()
    assert s.scalar("SELECT COUNT(*) FROM housing_rent_settlements") == 1
    with pytest.raises(ProductionError,match="does not match recorded household presence"):
        with s.savepoint("missing_paid_presence"):
            s.execute("DELETE FROM effective_presence WHERE tick=5 AND agent_id=17 AND slot='evening'")
            e.housing.check_invariants()
    e.housing.check_invariants()


def test_delivery_exception_rolls_back_stock_cash_time_and_work(world,monkeypatch):
    e,s = world.economy,world.store
    project = _propose(world)["project_id"]
    assert _terms(world,project)["ok"]
    _fund(world,project)
    escrow = e.construction._project(project)["escrow_account_id"]
    stock = e.firms.get(1)["inventory"]
    balances = (e.ledger.balance(escrow),e.ledger.balance(e.ledger.agent_checking_id(18)),
                e.ledger.balance(e.firms.get(1)["account_id"]))
    work_count = s.scalar("SELECT COUNT(*) FROM construction_contributions WHERE contribution_type='work'")
    time_count = s.scalar("SELECT COUNT(*) FROM time_allocations WHERE tick=5")
    def fail(*args,**kwargs):
        raise RuntimeError("injected delivery receipt failure")
    with monkeypatch.context() as context:
        context.setattr(e.housing,"record_delivery",fail)
        assert not _work(world,project)["ok"]
    assert balances == (e.ledger.balance(escrow),e.ledger.balance(e.ledger.agent_checking_id(18)),
                        e.ledger.balance(e.firms.get(1)["account_id"]))
    assert e.firms.get(1)["inventory"] == stock
    assert s.scalar("SELECT COUNT(*) FROM construction_contributions WHERE contribution_type='work'") == work_count
    assert s.scalar("SELECT COUNT(*) FROM time_allocations WHERE tick=5") == time_count
    assert _work(world,project)["ok"]
    assert s.scalar("SELECT COUNT(*) FROM construction_material_deliveries") == 1
    assert e.firms.get(1)["inventory"] == stock-4
    e.housing.check_invariants()
    e.production_network.check_invariants()


def test_material_terms_reject_budget_that_can_never_buy_full_required_quantity(world):
    project = _propose(world,funding=500)["project_id"]
    rejected = _terms(world,project)
    assert not rejected["ok"] and "full project funding" in rejected["reason"]
    assert world.economy.housing.terms(project) is None


def test_participant_stale_rental_quote_never_redirects_to_next_home(world):
    from agents.participant import ParticipantError,ParticipantService
    e,s = world.economy,world.store
    first = _propose(world)["project_id"]
    assert _terms(world,first)["ok"]
    _fund(world,first)
    assert _work(world,first)["ok"]
    second = _propose(world,owner=19,name="second")["project_id"]
    assert _terms(world,second,owner=19)["ok"]
    _fund(world,second,owner=19)
    assert _work(world,second,actor=19)["ok"]
    s.set_meta(tick=5)
    participant = ParticipantService(s,world.runtime.ctx,world.config)
    catalog = [item for item in participant.action_catalog(17) if item["type"]=="rent_construction_home"]
    assert len(catalog)==2
    original = catalog[0]["action"]
    assert participant.normalize_action(17,original)["project_id"] == first
    assert _rent(world,first,actor=16,tick=6)["ok"]
    with pytest.raises(ParticipantError):
        participant.normalize_action(17,original)
    current = next(item["action"] for item in participant.action_catalog(17) if item["type"]=="rent_construction_home")
    assert current["project_id"] == second
    with pytest.raises(ParticipantError,match="stale"):
        participant.normalize_action(17,{**current,"project_id":first})
    with pytest.raises(ParticipantError,match="stale"):
        participant.normalize_action(17,{k:v for k,v in current.items() if k!="project_id"})


def test_shared_work_skips_stockout_hall_for_feasible_local_workplace(world):
    e,s = world.economy,world.store
    clerk,owner = 25,e.business_control.operator_at(3)
    assert owner != 17
    hall = _action(world,1,clerk,"propose_construction","hall-proposal",
        owner_type="agency",owner_id=1,region_id=1,site_key="hall",target_place_type="public_facility",
        name="Hall",required_funding_cents=50_000,required_work_units=2)
    assert hall["ok"],hall
    hall_id=hall["project_id"]
    assert _terms(world,hall_id,owner=clerk,units=24,rent=None)["ok"]
    _fund(world,hall_id,owner=clerk,funding=50_000)
    workplace=_action(world,1,owner,"propose_construction","workplace-proposal",
        owner_type="firm",owner_id=3,region_id=1,site_key="workplace",target_place_type="workplace",
        name="Workplace",required_funding_cents=5000,required_work_units=2)
    assert workplace["ok"],workplace
    project=workplace["project_id"]
    assert _terms(world,project,owner=owner,rent=None)["ok"]
    _fund(world,project,owner=owner)
    assert e.construction._work_action(17,5,e.construction._project(hall_id)) is None
    e.construction.config["agent_initiation"]=True
    context=e.construction.decision_context(17,5)
    assert context["eligible_actions"][0]["project_id"] == project
    # An unfundable/material-starved owned home must not hide the feasible shared workplace.
    home = _propose(world, owner=17, name="stock-starved-owned", funding=50000)["project_id"]
    assert _terms(world, home, owner=17, units=24, rent=None, key="stock-starved-terms")["ok"]
    _fund(world, home, owner=17, funding=50000)
    assert e.construction._work_action(17,5,e.construction._project(home)) is None
    assert e.construction.decision_context(17,5)["eligible_actions"][0]["project_id"] == project


def test_semantics24_city_can_initialize_with_construction_disabled(tmp_path):
    config=load_config("runs/housing-construction-rehearsal.yaml")
    config["construction"]["enabled"]=False
    w=_open(tmp_path/"disabled-housing.db",config)
    try:
        assert w.economy.city.enabled and not w.economy.housing.enabled
        assert w.store.scalar("SELECT COUNT(*) FROM housing_rent_days") == 0
        assert "housing_supply" not in build_construction_projects(w.store,as_of_tick=0)
    finally:
        w.close()


def test_housing_receipt_retries_do_not_repeat_accepted_action_effects(world, monkeypatch):
    executor = world.runtime.executor
    effects = []
    hooks = []
    cognition = world.economy.cognition
    original = cognition.record_accepted_action

    def record(tick, actor, action_type, **kwargs):
        effects.append(action_type)
        return original(tick, actor, action_type, **kwargs)

    monkeypatch.setattr(cognition, "record_accepted_action", record)
    monkeypatch.setattr(executor, "post_action_hook", lambda tick, actor, action, phase, result: hooks.append(action["type"]))
    project = _propose(world)["project_id"]
    assert _terms(world, project)["ok"]
    assert _terms(world, project)["idempotent"]
    _fund(world, project)
    assert _work(world, project)["ok"]
    assert _rent(world, project)["ok"]
    assert _rent(world, project)["idempotent"]
    for action_type in ("specify_construction_materials", "rent_construction_home"):
        assert effects.count(action_type) == hooks.count(action_type) == 1
    assert world.store.scalar("SELECT COUNT(*) FROM housing_rent_days") == 1


def test_material_option_skips_supplier_without_valid_settlement_account(world, monkeypatch):
    e = world.economy
    project = _propose(world, funding=100_000)["project_id"]
    original = e.production_network._account
    monkeypatch.setattr(e.production_network, "_account", lambda firm: None if firm["id"] == 2 else original(firm))
    option = e.housing.material_option(1, 18, e.construction._project(project))
    assert option["product_key"] != "capital_equipment_good"
    assert world.runtime.executor.execute_action(1, 18, option)["ok"]


def test_paid_evening_presence_precedes_conversation_planning(world, monkeypatch):
    import asyncio

    e, s = world.economy, world.store
    project = _propose(world)["project_id"]
    assert _terms(world, project)["ok"]
    _fund(world, project)
    home = _work(world, project)["place_id"]
    e.city.establish_effective_presence(5)
    old = s.scalar("SELECT place_id FROM effective_presence WHERE tick=5 AND slot='evening' AND agent_id=17")
    neighbor = s.scalar("SELECT ep.agent_id FROM effective_presence ep JOIN agents a ON a.id=ep.agent_id "
        "WHERE ep.tick=5 AND ep.slot='evening' AND ep.place_id=? AND ep.agent_id<>17 AND a.age>=18 "
        "AND ep.agent_id NOT IN (SELECT agent_id FROM household_memberships WHERE household_id="
        "(SELECT household_id FROM household_memberships WHERE agent_id=17 AND left_tick IS NULL) AND left_tick IS NULL) "
        "ORDER BY ep.agent_id LIMIT 1", (old,))
    assert neighbor is not None and old != home
    s.execute("DELETE FROM social_ties")
    s.insert("social_ties", agent_a=17, agent_b=neighbor, weight=1.0)
    assert world.conversations._sample_pairs(5, 1) == [tuple(sorted((17, neighbor)))]
    before = [dict(row) for row in s.query("SELECT * FROM effective_presence WHERE tick=5 AND slot<>'evening' ORDER BY agent_id,slot")]
    assert _rent(world, project)["ok"]
    calls = []

    def plan(tick):
        pairs = world.conversations._sample_pairs(tick, 1)
        calls.append(pairs)
        assert s.scalar("SELECT place_id FROM effective_presence WHERE tick=5 AND slot='evening' AND agent_id=17") == home
        assert pairs == []
        return pairs

    monkeypatch.setattr(world.conversations, "plan_pairs", plan)
    s.set_meta(tick=4, active_tick=5, next_phase="EVENING", phase_state_json="{}")
    s.commit()
    asyncio.run(world.step(pause_after_phase="EVENING"))
    assert calls == [[]]
    assert s.scalar("SELECT COUNT(*) FROM housing_rent_settlements") == 0
    assert before == [dict(row) for row in s.query("SELECT * FROM effective_presence WHERE tick=5 AND slot<>'evening' ORDER BY agent_id,slot")]
    e.city.finalize_housing(5)
    e.housing.check_invariants(tick=5, completed_through=5)


def test_finalize_refresh_clears_departed_household_member_evening_presence(world):
    e, s = world.economy, world.store
    household = e.households.membership(17)["household_id"]
    previous = e.households.membership(19)
    s.update("household_memberships", previous["id"], left_tick=4, end_reason="test_membership_change")
    s.insert("household_memberships", household_id=household, agent_id=19, role="adult", joined_tick=4)
    project = _propose(world)["project_id"]
    assert _terms(world, project)["ok"]
    _fund(world, project)
    home = _work(world, project)["place_id"]
    e.city.establish_effective_presence(5)
    assert _rent(world, project)["ok"]
    e.city.refresh_paid_evening_presence(5)
    query = "SELECT place_id FROM effective_presence WHERE tick=5 AND slot='evening' AND agent_id=?"
    assert s.scalar(query, (17,)) == s.scalar(query, (19,)) == home
    assert e.households.split_household(5, 19) != household
    e.city.finalize_housing(5)
    assert s.scalar(query, (17,)) == home
    assert s.scalar(query, (19,)) != home
    e.housing.check_invariants(tick=5, completed_through=5)


def test_participant_owner_can_set_optional_rent_without_retargeting_material_terms(world):
    from agents.participant import ParticipantError, ParticipantService

    s = world.store
    world.economy.construction.config["agent_initiation"] = True
    project = _propose(world)["project_id"]
    s.set_meta(tick=1)
    participant = ParticipantService(s, world.runtime.ctx, world.config)
    descriptor = next(item for item in participant.action_catalog(18) if item["type"] == "specify_construction_materials")
    rent_field = next(field for field in descriptor["fields"] if field["name"] == "daily_rent_cents")
    assert rent_field["kind"] == "number" and not rent_field["required"]
    action = descriptor["action"]
    assert "daily_rent_cents" not in participant.normalize_action(18, action)
    for invalid in (0, -1, 1.5, True, 1_000_000_001):
        with pytest.raises(ParticipantError):
            participant.normalize_action(18, {**action, "daily_rent_cents": invalid})
    with pytest.raises(ParticipantError, match="stale"):
        participant.normalize_action(18, {**action, "project_id": project+1})
    normalized = participant.normalize_action(18, {**action, "daily_rent_cents": "300"})
    assert normalized["daily_rent_cents"] == 300
    assert world.runtime.executor.execute_action(2, 18, normalized)["ok"]
    assert world.economy.housing.terms(project)["daily_rent_cents"] == 300
    for day in (1,2):
        item = build_construction_projects(s, as_of_tick=day)["projects"]["items"][0]
        assert item["updated_tick"] == day
        assert ("material_contract" in item) == (day == 2)


def test_legacy_causal_source_uses_safe_typed_decision_summary(world):
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from server.v2_api import install_v2_routes

    s = world.store
    event = s.log_event(1,"typed_decision",{
        "status":"selected", "selected_candidate":"ordinary", "candidates":[
            {"id":"ordinary","actions":[{"type":"do_nothing"}]},
            {"id":"private","actions":[{"type":"rent_construction_home","project_id":93,"quoted_rent_cents":311}]}]},
        phase="DECISIONS",subject_type="agent",subject_id=17)
    s.set_meta(tick=1)
    app=FastAPI()
    install_v2_routes(app,world,SimpleNamespace(hosted_safe=False))
    with TestClient(app) as client:
        source=client.get(f"/api/v2/causal/{event}").json()["source_event"]
        assert "payload_json" not in source
        assert source["payload"]["candidate_count"] == 2
        assert source["payload"]["action_types"] == ["do_nothing"]
        assert "candidates" not in source["payload"] and "quoted_rent_cents" not in repr(source)


def test_housing_settlement_failure_uses_reconciliation_halt(world, monkeypatch):
    import asyncio
    from engine.ledger import ReconciliationError

    asyncio.run(world.step(pause_after_phase="MEMORY"))

    def fail(tick):
        raise ProductionError("invalid housing settlement")

    monkeypatch.setattr(world.economy.city, "finalize_housing", fail)
    with pytest.raises(ReconciliationError, match="FINALIZE: invalid housing settlement"):
        asyncio.run(world.step())
    assert world.status == "halted"


def test_full_audit_rejects_omitted_historical_members_after_migration(world):
    e, s = world.economy, world.store
    project = _propose(world)["project_id"]
    assert _terms(world, project)["ok"]
    _fund(world, project)
    assert _work(world, project)["ok"]
    e.city.establish_effective_presence(5)
    assert _rent(world, project)["ok"]
    e.city.finalize_housing(5)
    s.set_meta(tick=5)
    e.housing.check_invariants()
    # A synthetic later migration records origin and destination; historical
    # eligibility must resolve at day 5 rather than use the current region.
    s.insert("migrations", agent_id=17, origin_region_id=1, destination_region_id=2,
             requested_tick=5, completed_tick=6, status="completed", reason="test migration")
    s.update("agents",17,region_id=None)
    s.set_meta(tick=6)
    e.housing.check_invariants()
    with pytest.raises(ProductionError, match="omits an eligible local household member"):
        with s.savepoint("corrupt_test_receipt"):
            s.execute("DROP TRIGGER housing_rent_settlements_immutable")
            s.execute("UPDATE housing_rent_settlements SET members_json='[]'")
            e.housing.check_invariants()
    e.housing.check_invariants()


def test_selected_private_typed_decision_anonymizes_public_telemetry(world):
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from server.projections.decisions import build_decision_workspace
    from server.projections.events import build_events
    from server.v2_api import install_v2_routes

    s = world.store
    event = s.log_event(1,"typed_decision",{"status":"selected", "selected_candidate":"rent",
        "candidates":[{"id":"rent","actions":[{"type":"rent_construction_home","project_id":93,"quoted_rent_cents":311}]}]},
        phase="EXECUTION",subject_type="agent",subject_id=17)
    s.set_meta(tick=1)
    app=FastAPI()
    install_v2_routes(app,world,SimpleNamespace(hosted_safe=False))
    with TestClient(app) as client:
        response=client.get(f"/api/v2/causal/{event}").json()
        assert response["source_event"]["subject_id"] is None
        assert response["actions"] == response["outcomes"] == []
    item=build_events(s,as_of_tick=1,kinds=("typed_decision",))["items"][0]
    assert item["subject_id"] is None and item["payload"]["action_types"] == []
    assert build_decision_workspace(s,as_of_tick=1)["items"][0]["agent_id"] is None


def test_remote_firm_controller_can_specify_terms_but_cannot_perform_work(world):
    e,s = world.economy,world.store
    owner = e.business_control.operator_at(3)
    project = _action(world,1,owner,"propose_construction","remote-workplace",
        owner_type="firm",owner_id=3,region_id=1,site_key="remote-workplace",target_place_type="workplace",
        name="Remote workplace",required_funding_cents=5000,required_work_units=2)["project_id"]
    other = s.insert("regions", region_key="remote-test",name="Remote",currency_code="USD",population_target=0,
        specialization_json="[]",x=0.8,y=0.8,legal_ruleset="test")
    s.update("agents",owner,region_id=other)
    e.construction.config["agent_initiation"]=True
    context=e.construction.decision_context(owner,2)
    action=context["eligible_actions"][0]
    assert action["type"]=="specify_construction_materials" and action["project_id"]==project
    assert world.runtime.executor.execute_action(2,owner,action)["ok"]
    assert e.construction.decision_context(owner,3)["eligible_actions"][0]["type"]=="apply_construction_permit"
    assert e.construction._work_action(owner,5,e.construction._project(project)) is None


def test_peripheral_renter_presence_is_hidden_from_public_legacy_map(world):
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from server.v2_api import install_v2_routes

    e,s = world.economy,world.store
    s.update("agents", 18, population_tier="core", pinned_core=1)
    s.update("agents", 17, population_tier="periphery", pinned_core=0)
    project = _propose(world)["project_id"]
    assert _terms(world,project)["ok"]
    _fund(world,project)
    home = _work(world,project)["place_id"]
    e.city.establish_effective_presence(5)
    assert _rent(world,project)["ok"]
    e.city.finalize_housing(5)
    s.set_meta(tick=5)
    assert any(row["agent_id"]==17 and row["place_id"]==home for row in e.city.map_presence(5,public=False))
    assert not any(row["agent_id"]==17 and row["place_id"]==home for row in e.city.map_presence(5,public=True))
    app=FastAPI()
    install_v2_routes(app,world,SimpleNamespace(hosted_safe=False))
    with TestClient(app) as client:
        response=client.get("/api/v2/map").json()
        assert any(row["id"]==home for row in response["places"])
        assert not any(row["agent_id"]==17 and row["place_id"]==home for row in response["presence"])
    assert build_construction_projects(s,as_of_tick=5)["housing_supply"][0]["occupied_homes"]==1
