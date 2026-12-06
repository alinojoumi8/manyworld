"""Known-answer W6 school, tuition, time and hiring contracts."""
from __future__ import annotations

import json
import random

import pytest

from engine.actions import ActionExecutor
from engine.core import Economy

from .conftest import make_agent, make_bank


@pytest.fixture
def school_world(store, request):
    overrides = dict(getattr(request, "param", {}))
    semantics = overrides.pop("semantics", 22)
    teacher_wage = overrides.pop("teacher_wage_cents", 30_000)
    config = {"engine_semantics_version": semantics, "seed": 1,
              "lifecycle": {"birth_annual_prob": 0, "population_mode": "drift"}}
    if "bank_funding" in overrides:
        config["bank_funding"] = overrides.pop("bank_funding")
    store.execute("UPDATE run_meta SET config_json=?", (json.dumps(config),))
    e = Economy(store, config, random.Random(1), random.Random(2))
    e.ensure_system_accounts()
    region = store.insert("regions", region_key="education-region", name="Education region", currency_code="USD",
                          population_target=10, specialization_json="{}", x=0.5, y=0.5,
                          legal_ruleset="northstar-us-inspired-1.0")
    bank = make_bank(e)
    owner, _ = make_agent(e, bank, "School operator", cash=1_000_000, region_id=region)
    teacher, _ = make_agent(e, bank, "Teacher", cash=10_000, region_id=region)
    students = [make_agent(e, bank, f"Learner {i}", cash=1_000, age=30, region_id=region) for i in range(3)]
    e.households.initialize()
    firm = e.firms.found_firm(0, owner, "School", "services", opening_capital_cents=100_000, shares=10)
    store.update("firms", firm, region_id=region)
    place = store.insert("places", place_key="education-school", name="School", kind="firm_workplace",
                         owner_type="firm", owner_id=firm, region_id=region, x=0.4, y=0.4, capacity=2)
    program = e.education.register_school(0, {"school_key": "school-one", "firm_id": firm, "place_id": place,
        "curriculum_key": "labor-v1", "skill_key": "labor", "session_minutes": 60, "required_minutes": 120,
        "xp_numerator": 1, "xp_denominator": 6, "min_teacher_level": 1, "learners_per_teacher": 2,
        "seats": 2, "fee_per_session_cents": 100, "first_tick": 1, "last_tick": 10,
        **overrides})
    e.cognition.award_xp(0, teacher, "labor", 10, "declared-teacher-qualification")
    job = e.labor.post_job(0, firm, "teacher", teacher_wage)
    assert e.labor.hire(0, e.labor.apply_job(0, teacher, job))
    return e, owner, teacher, students, firm, int(program)


def _plan(executor, actor, key, *, work=0, study=60, care=0, tick=0):
    return executor.execute_action(tick, actor, {"type": "set_education_time_plan", "request_key": key,
        "work_minutes": work, "care_minutes": care, "study_minutes": study})


def _apply(executor, actor, program, key, *, student=None, tick=0):
    return executor.execute_action(tick, actor, {"type": "enroll_education", "request_key": key,
        "student_id": student if student is not None else actor, "program_id": program})


def _day(e, tick):
    e.daily_time.prepare_day(tick)
    e.education.settle_day(tick)
    e.firms.process_payroll(tick)
    e.firms.produce(tick)
    e.daily_time.check_invariants()
    e.earned_wages.check_invariants()
    e.education.check_invariants()
    assert e.ledger.reconcile()[0]


def test_two_seats_funded_classes_and_credential_aware_hiring(school_world):
    e, owner, teacher, students, school, program = school_world
    store, execute = e.store, ActionExecutor(e)
    first, second, third = [person[0] for person in students]
    accounts = [person[1] for person in students]
    xp_before = store.scalar("SELECT COALESCE(SUM(xp_delta),0) FROM agent_skill_history WHERE agent_id=?", (first,))
    for agent in (first, second, third):
        assert _plan(execute, agent, f"study-{agent}")["ok"]
    a = _apply(execute, first, program, "first")
    b = _apply(execute, second, program, "second")
    assert a["ok"] and b["ok"], (a, b)
    assert not _apply(execute, third, program, "third")["ok"]
    assert _apply(execute, first, program, "first")["idempotent_retry"]
    assert [e.ledger.balance(acc) for acc in accounts] == [800, 800, 1000]
    assert store.scalar("SELECT COUNT(*) FROM education_applications") == 3
    assert store.scalar("SELECT COUNT(*) FROM education_credentials") == 0
    assert store.scalar("SELECT COALESCE(SUM(xp_delta),0) FROM agent_skill_history WHERE agent_id=?", (first,)) == xp_before

    curriculum = store.scalar("SELECT curriculum_id FROM education_programs WHERE id=?", (program,))
    job = execute.execute_action(0, owner, {"type": "post_qualified_job", "firm_id": school, "title": "Qualified tutor",
        "wage": 50_000, "skill_key": "labor", "min_level": 1, "curriculum_id": curriculum})
    assert job["ok"], job
    assert not execute.execute_action(0, first, {"type": "apply_job", "job_id": job["job_id"]})["ok"]
    school_account = store.scalar("SELECT account_id FROM firms WHERE id=?", (school,))
    balance = e.ledger.balance(school_account)
    _day(e, 1)
    assert store.scalar("SELECT COUNT(*) FROM education_attendance WHERE status='delivered'") == 2
    assert e.ledger.balance(school_account) == balance + 200
    assert store.scalar("SELECT COUNT(*) FROM education_credentials") == 0
    _day(e, 2)
    assert e.ledger.balance(school_account) == balance + 400
    assert store.scalar("SELECT COUNT(*) FROM education_credentials") == 2
    assert store.scalar("SELECT COUNT(*) FROM education_attendance WHERE status='delivered'") == 4
    assert store.scalar("SELECT COALESCE(SUM(produced_units),0) FROM firm_labor_days WHERE firm_id=?", (school,)) == 0
    assert store.scalar("SELECT COUNT(*) FROM wage_accruals WHERE claim_id IN (SELECT id FROM wage_claims WHERE employee_id=?)", (teacher,)) == 2
    assert store.scalar("SELECT COALESCE(SUM(xp_delta),0) FROM agent_skill_history WHERE agent_id=?", (first,)) == xp_before + 20
    assert store.scalar("SELECT employer_id FROM agents WHERE id=?", (first,)) is None

    applicants = [e.labor.apply_job(2, agent, job["job_id"]) for agent in (first, second)]
    assert all(applicants) and e.labor.apply_job(2, third, job["job_id"]) is None
    assert e.labor.hire(2, applicants[0])
    assert e.labor.hire(2, applicants[1]) is None
    assert store.scalar("SELECT employer_id FROM agents WHERE id=?", (first,)) == school
    assert store.scalar("SELECT employer_id FROM agents WHERE id=?", (second,)) is None


def test_missed_class_and_refund_are_once_only(school_world):
    e, _, teacher, students, _, program = school_world
    first, acc = students[0]
    execute = ActionExecutor(e)
    assert _plan(execute, first, "learner")["ok"]
    assert _plan(execute, teacher, "unavailable-teacher", study=0)["ok"]
    result = _apply(execute, first, program, "apply")
    assert result["ok"], result
    _day(e, 1)
    receipt = e.store.query_one("SELECT * FROM education_attendance WHERE enrollment_id=?", (result["enrollment_id"],))
    assert (receipt["status"], receipt["fee_cents"], receipt["xp_delta"]) == ("no_staff", 0, 0)
    assert e.ledger.balance(acc) == 800
    action = {"type": "withdraw_education", "enrollment_id": result["enrollment_id"]}
    assert execute.execute_action(1, first, action)["ok"]
    assert execute.execute_action(1, first, action)["idempotent_retry"]
    assert e.ledger.balance(acc) == 1000
    e.education.check_invariants()


def test_time_conflict_unfunded_and_mismatched_retry(school_world):
    e, _, teacher, students, _, program = school_world
    first, first_cash = students[0]
    second, second_cash = students[1]
    executor = ActionExecutor(e)
    budget = e.daily_time.p["available_minutes"]
    assert not _plan(executor, first, "too-long", work=budget, study=1)["ok"]
    assert e.store.scalar("SELECT COUNT(*) FROM education_time_plans") == 0
    assert _plan(executor, first, "balanced", work=budget-60, study=60)["ok"]
    journey = e.daily_time.p["journey_minutes"]
    assert not _plan(executor, teacher, "missing-journey", work=budget-60, study=60)["ok"]
    assert _plan(executor, teacher, "includes-journey", work=budget-60-journey, study=60)["ok"]
    assert not _plan(executor, first, "balanced", work=budget-61, study=61)["ok"]
    for invalid in ("\x00", "\x00suffix", "prefix\x00"):
        assert _apply(executor, first, program, invalid)["reason"] == "invalid request_key"
    assert e.store.scalar("SELECT COUNT(*) FROM education_applications") == 0
    sink = e.ledger.system_account("sys:education_service")
    e.ledger.transfer(0, second_cash, sink, e.ledger.balance(second_cash))
    assert _apply(executor, second, program, "unfunded")["reason"] == "payer_funding_unavailable"
    accepted = _apply(executor, first, program, "admission")
    escrow = e.store.scalar("SELECT escrow_account_id FROM education_enrollments WHERE id=?", (accepted["enrollment_id"],))
    assert not executor.execute_action(0, first, {"type": "transfer", "to_account": escrow, "amount": 1})["ok"]
    assert not _apply(executor, first, program, "admission", student=second)["ok"]
    assert e.ledger.balance(first_cash) == 800
    e.education.check_invariants()


def test_learner_absence_atomic_settlement_and_retry(school_world, monkeypatch):
    e, _, _, students, _, program = school_world
    first, acc = students[0]
    second, _ = students[1]
    executor = ActionExecutor(e)
    assert _plan(executor, first, "study")["ok"]
    assert _apply(executor, first, program, "first")["ok"]
    assert _apply(executor, second, program, "second")["ok"]
    e.daily_time.prepare_day(1)
    def fail(*args, **kwargs):
        raise RuntimeError("injected XP failure")
    with monkeypatch.context() as patch:
        patch.setattr(e.cognition, "award_xp", fail)
        with pytest.raises(RuntimeError, match="injected XP"):
            e.education.settle_day(1)
    assert e.store.scalar("SELECT COUNT(*) FROM education_sessions") == 0
    assert e.store.scalar("SELECT COUNT(*) FROM time_allocations WHERE reference_type='education_session'") == 0
    assert e.ledger.balance(acc) == 800
    assert e.store.scalar("SELECT SUM(paid_cents) FROM education_enrollments") == 0
    e.education.settle_day(1)
    e.education.settle_day(1)
    assert [row["status"] for row in e.store.query("SELECT status FROM education_attendance ORDER BY id")] == ["delivered", "no_time"]
    e.education.check_invariants()


@pytest.mark.parametrize("school_world", [{}, {"semantics":23}], indirect=True)
def test_child_authority_adulthood_and_payer_death(school_world):
    e, owner, _, students, _, program = school_world
    guardian, account = students[0]
    outsider, _ = students[1]
    child = e.households.birth(1, guardian)
    e.store.update("agents", child, age=17)
    executor = ActionExecutor(e)
    assert _apply(executor, outsider, program, "not-my-child", student=child, tick=1)["reason"] == "student_or_guardian_authority_required"
    admitted = _apply(executor, guardian, program, "guardian", student=child, tick=1)
    assert admitted["ok"]
    assert e.ledger.balance(account) == 800
    _day(e, 2)
    e.store.update("agents", child, age=18)
    e.households.reconcile_custody(3)
    assert not executor.execute_action(2, guardian, {"type": "withdraw_education", "enrollment_id": admitted["enrollment_id"]})["ok"]
    assert _plan(executor, child, "adult-plan", tick=2)["ok"]
    _day(e, 3)
    assert e.store.scalar("SELECT student_id FROM education_credentials WHERE enrollment_id=?", (admitted["enrollment_id"],)) == child
    assert e.store.scalar("SELECT delivered_minutes FROM education_enrollments WHERE id=?", (admitted["enrollment_id"],)) == 120
    # Another ward's canceled enrollment retains the original payer after death.
    next_child = e.households.birth(3, guardian)
    e.store.update("agents", next_child, age=10)
    second = _apply(executor, guardian, program, "second-child", student=next_child, tick=3)
    assert second["ok"], second
    e.lifecycle.settle_death(4, guardian)
    assert executor.execute_action(4, owner, {"type": "close_education_school", "school_id": 1})["ok"]
    refunded = e.store.query_one("SELECT * FROM education_enrollments WHERE id=?", (second["enrollment_id"],))
    assert refunded["refunded_cents"] == 200 and refunded["payer_account_id"] == account
    e.education.check_invariants()
    assert e.ledger.reconcile()[0]
    from server.projections.education import public_adult_education
    assert public_adult_education(e.store, child, 3) == []
    from server.projections.decisions import observer_event_payload
    assert observer_event_payload("education_credential_awarded", {"student_id": child}) == {"visibility": "aggregate_only"}


def test_recorded_world_rehearsal_resume_and_exact_replay(tmp_path):
    import asyncio
    import copy
    import hashlib
    from agents.participant import ParticipantService
    from research.export_bundle import export_bundle, validate_bundle
    from research.hashing import canonical_hashes
    from run_config import load_config
    from world.replay_verify import verify_replay
    from .test_semantics17_household_decisions import _world

    config = load_config("runs/education-rehearsal.yaml")
    config.update(checkpoint_dir=str(tmp_path / "checkpoints"), checkpoint_every=0)
    config["lifecycle"].update(illness_onset_annual_young=0, illness_onset_annual_old=0)
    path = tmp_path / "source.db"
    learners = (11, 14, 16)

    def open_fixture(path, settings, *, replay=False):
        world = _world(path, settings, replay=replay)
        if world.store.tick == 0:
            for actor in learners:
                world.store.update("agents", actor, population_tier="core", pinned_core=1,
                    cadence_json='{"act":1,"portfolio":9999,"career":9999,"news":9999}')
        for purpose, original in list(world.gateway.scripted.policies.items()):
            if not replay and purpose not in {"decision", "founder"}:
                continue
            def scenario(context, original=original):
                assert not replay, "Replay must not call the scripted provider"
                actor = context.get("agent", {}).get("id")
                if actor not in learners:
                    return original(context)
                tick = context["tick"]
                action = {"type": "do_nothing"}
                if tick == 1:
                    action = {"type": "set_education_time_plan", "request_key": f"plan:{actor}",
                              "work_minutes": 0, "care_minutes": 0, "study_minutes": 60}
                elif tick == 2:
                    action = {"type": "enroll_education", "request_key": f"enroll:{actor}",
                              "student_id": actor, "program_id": 1}
                return {"reasoning": "Declared education rehearsal", "actions": [action]}
            world.gateway.scripted.register(purpose, scenario)
        return world

    source = open_fixture(path, config)
    try:
        actor = source.store.query_one("SELECT * FROM agents WHERE id=?", (learners[0],))
        ctx = source.runtime.ctx.build(actor, 1, read_only=True)
        system, prompt = source.runtime.ctx.render_prompt(ctx)
        assert "Semantics 22 education" in system and "PRIVATE EDUCATION" in prompt
        catalog = ParticipantService(source.store, source.runtime.ctx, config).action_catalog(learners[0])
        assert {"set_education_time_plan", "enroll_education"} <= {item["type"] for item in catalog}
        asyncio.run(source.step())
        asyncio.run(source.step())
        assert source.store.scalar("SELECT COUNT(*) FROM education_applications") == 3
        assert source.store.scalar("SELECT COUNT(*) FROM education_enrollments") == 2
        asyncio.run(source.step(pause_after_phase="NIGHT_CLOSE"))
        assert source.store.scalar("SELECT COUNT(*) FROM education_attendance WHERE status='delivered'") == 2
    finally:
        source.close()
    source = open_fixture(path, config)
    try:
        asyncio.run(source.step())
        assert source.store.tick == 3
        asyncio.run(source.step())
        assert source.store.tick == 4
        assert source.store.scalar("SELECT COUNT(*) FROM education_credentials") == 2
        assert source.economy.ledger.reconcile()[0]
        source.economy.education.check_invariants()
        source_hashes = canonical_hashes(source.store)
        bundle = export_bundle(source.store, tmp_path / "exports")
        manifest = validate_bundle(bundle, database=source.store)
        assert manifest["tables"]["education_credentials"]["row_count"] == 2
        place_id = source.store.scalar("SELECT place_id FROM education_schools")
        early = source.economy.education.school_at(place_id, 1)
        late = source.economy.education.school_at(place_id, 4)
        assert early["application_count"] == early["earned_cents"] == early["credentials_awarded"] == 0
        assert late["refused_count"] == 1 and late["credentials_awarded"] == 2
        assert late["escrow_cents"] == 0 and late["earned_cents"] == 400
        assert not {"student_id","payer_account_id","actor_id"} & late.keys()
        assert source.economy.city.place_detail(place_id, 1)["education"] == early
        from server.projections.education import public_adult_education
        student = source.store.scalar("SELECT student_id FROM education_credentials ORDER BY id LIMIT 1")
        assert public_adult_education(source.store, student, 1) == []
        active = public_adult_education(source.store, student, 3)[0]
        assert active["status"] == "active" and active["delivered_minutes"] == 60 and active["awarded_tick"] is None
        completed = public_adult_education(source.store, student, 4)[0]
        assert completed["status"] == "completed" and completed["awarded_tick"] == 4
        assert completed["place_id"] == place_id
        from fastapi.testclient import TestClient
        from server.app import create_app
        client = TestClient(create_app(source))
        outputs = client.get(f"/api/agents/{student}/outputs?kind=action").json()["items"]
        admission = next(row for row in outputs if row["action_type"] == "enroll_education")
        assert admission["payload"] == {"type":"enroll_education","visibility":"private_education"}
        assert admission["result"] == {"ok":True,"visibility":"private_education"}
        event_id = source.store.scalar("SELECT id FROM events WHERE kind='education_application' ORDER BY id LIMIT 1")
        response = client.get(f"/api/v2/causal/{event_id}")
        assert response.status_code == 200
        public = response.json()["source_event"]
        assert public["payload"] == {"visibility":"aggregate_only"}
        assert "payload_json" not in public
        recent = client.get("/api/events?limit=500").json()
        private_rows = [r for r in recent if r["kind"] in {"education_application","education_attendance","education_credential_awarded"}]
        assert private_rows and all(r["payload"]=={"visibility":"aggregate_only"} for r in private_rows)
        client.close()
    finally:
        source.close()
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    replay_settings = copy.deepcopy(config)
    replay_settings["replay_source_path"] = str(path)
    replay = open_fixture(tmp_path / "replay.db", replay_settings, replay=True)
    try:
        for _ in range(4):
            asyncio.run(replay.step())
        proof = verify_replay(path, replay.store.path)
        assert proof["exact"], proof["differences"]
        # Run identity and replay-source config are intentionally distinct.
        replay_hashes = canonical_hashes(replay.store)
        assert {name: receipt for name, receipt in replay_hashes["tables"].items() if name != "run_meta"} == {
            name: receipt for name, receipt in source_hashes["tables"].items() if name != "run_meta"}
    finally:
        replay.close()
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before


@pytest.mark.parametrize("school_world", [{}, {"xp_numerator":1,"xp_denominator":120},
                         {"semantics":23,"xp_numerator":1,"xp_denominator":120}], indirect=True,
                         ids=["whole-xp","fractional-carry","semantics23-fractional"])
def test_declared_genesis_minor_reaches_majority_on_recorded_birthday(school_world):
    e, _, _, students, _, program = school_world
    parent, _ = students[0]
    store = e.store
    guardian = store.query_one("SELECT * FROM agents WHERE id=?", (parent,))
    bank = store.scalar("SELECT bank_id FROM accounts WHERE id=?", (guardian["checking_account_id"],))
    minor, _ = make_agent(e, bank, "Declared minor", cash=0, age=17, region_id=guardian["region_id"])
    e.households.register_person(0, minor, "genesis")
    original = e.households.membership(minor)
    store.update("household_memberships", original["id"], left_tick=0, end_reason="declared_genesis_household")
    store.insert("household_memberships", household_id=e.households.membership(parent)["household_id"],
                 agent_id=minor, role="dependent", joined_tick=0)
    e.households._dissolve_empty(0, original["household_id"])
    store.insert("guardianships", child_agent_id=minor, guardian_agent_id=parent, started_tick=0,
                 reason="declared_genesis_custody")
    birthday = store.scalar("SELECT birth_tick FROM person_lifecycle WHERE agent_id=?", (minor,)) + 18*365
    assert 2 < birthday < 9
    from server.projections.living_agents import build_agent_journey
    e.cognition.award_xp(birthday-3,minor,"labor",25,"declared_minor_practice")
    before = build_agent_journey(store,agent_id=minor,as_of_tick=birthday-3)
    assert not any(skill["skill_key"]=="labor" for skill in before["skills"])
    executor = ActionExecutor(e)
    admitted = _apply(executor, parent, program, "minor", student=minor, tick=birthday-2)
    assert admitted["ok"]
    _day(e, birthday-1)
    assert store.scalar("SELECT delivered_minutes FROM education_enrollments WHERE id=?", (admitted["enrollment_id"],)) == 60
    e.households.advance_age(birthday, store.query_one("SELECT * FROM agents WHERE id=?", (minor,)))
    assert store.scalar("SELECT age FROM agents WHERE id=?", (minor,)) == 18
    assert e.households.guardian_id(minor) is None
    _day(e, birthday)
    assert store.scalar("SELECT COUNT(*) FROM education_attendance WHERE status='no_time'") == 1
    assert _plan(executor, minor, "adult", tick=birthday)["ok"]
    _day(e, birthday+1)
    assert store.scalar("SELECT delivered_minutes FROM education_enrollments WHERE id=?", (admitted["enrollment_id"],)) == 120
    assert store.scalar("SELECT student_id FROM education_credentials WHERE enrollment_id=?", (admitted["enrollment_id"],)) == minor
    # Subsequent adult practice must not back-compute childhood attendance XP.
    e.cognition.award_xp(birthday+1, minor, "labor", 100, "adult_practice")
    journey = build_agent_journey(store, agent_id=minor, as_of_tick=birthday+1)
    assert not any(skill["skill_key"] == "labor" for skill in journey["skills"])
    assert journey["education"] == []
    assert store.scalar("SELECT COUNT(*) FROM events WHERE kind='skill_level_changed' AND subject_id=?", (minor,)) == 0
    from server.projections.events import build_events
    public = build_events(store, as_of_tick=birthday+1, kinds=("education_application","education_attendance","education_credential_awarded"))
    assert public["items"] and all(item["subject_id"] is None and item["payload"] == {"visibility":"aggregate_only"} for item in public["items"])


def test_departure_and_calendar_close_refund_without_reinstatement(school_world):
    e, _, _, students, _, program = school_world
    first, first_account = students[0]
    second, second_account = students[1]
    executor = ActionExecutor(e)
    for actor in (first, second):
        assert _apply(executor, actor, program, f"apply-{actor}")["ok"]
    region = e.store.insert("regions", region_key="other", name="Other", currency_code="USD",
                           population_target=10, specialization_json="{}", x=0.7, y=0.7, legal_ruleset="test")
    e.store.update("agents", first, region_id=region)
    e.education.reconcile(1)
    assert e.ledger.balance(first_account) == 1000
    e.store.update("agents", first, region_id=1)
    e.education.reconcile(2)
    assert e.store.scalar("SELECT status FROM education_enrollments WHERE student_id=?", (first,)) == "cancelled"
    assert e.ledger.balance(second_account) == 800
    e.education.reconcile(10, end_of_day=True)
    assert e.store.scalar("SELECT end_reason FROM education_enrollments WHERE student_id=?", (second,)) == "program_ended"
    assert e.ledger.balance(second_account) == 1000
    e.education.reconcile(11, end_of_day=True)
    e.education.check_invariants()


def test_cognition_prerequisite_and_credentials_cannot_be_bought_twice(school_world, monkeypatch):
    from engine.education import Education, EducationError
    e, _, _, students, _, program = school_world
    first, account = students[0]
    executor = ActionExecutor(e)
    with monkeypatch.context() as patch:
        patch.setattr(e.cognition, "enabled", False)
        with pytest.raises(EducationError, match="cognition"):
            Education(e, {"schools": [{}]})
        assert "cognition" in _apply(executor, first, program, "disabled")["reason"]
        assert e.ledger.balance(account) == 1000
    assert _plan(executor, first, "study")["ok"]
    assert _apply(executor, first, program, "first")["ok"]
    _day(e, 1)
    _day(e, 2)
    initial = e.ledger.balance(account)
    assert _apply(executor, first, program, "already-qualified", tick=2)["reason"] == "credential_already_awarded"
    assert e.ledger.balance(account) == initial


def test_standalone_labor_and_visibility_limit_use_requirements(school_world, monkeypatch):
    from agents.memory import Memory
    from agents.prompts import ContextBuilder
    from engine.labor import Labor
    from types import SimpleNamespace
    e, owner, _, students, school, program = school_world
    first, _ = students[0]
    curriculum = e.store.scalar("SELECT curriculum_id FROM education_programs WHERE id=?", (program,))
    action = {"type": "post_qualified_job", "firm_id": school, "title": "Credential job",
              "wage": 500_000, "skill_key": "labor", "min_level": 1, "curriculum_id": curriculum}
    executor = ActionExecutor(e)
    ids = [executor.execute_action(0, owner, action)["job_id"] for _ in range(20)]
    ordinary = e.labor.post_job(0, school, "Ordinary job", 10_000)
    labor = Labor(e.store, engine_semantics_version=22)
    assert labor.apply_job(0, first, ids[0]) is None
    assert labor.apply_job(0, first, ordinary) is not None
    builder = ContextBuilder(e, Memory(e.store), {"engine_semantics_version":22})
    assert ordinary in {row["job_id"] for row in builder._open_jobs(applicant_agent_id=first)}
    # Even a hydrated shared WorldState cannot pre-truncate applicant-specific options.
    fake = SimpleNamespace(valid=True, open_jobs_for=lambda *a, **k: pytest.fail("shared capped jobs used"))
    monkeypatch.setattr(e, "world_state", fake, raising=False)
    assert ordinary in {row["job_id"] for row in builder._open_jobs(applicant_agent_id=first)}


def test_escrow_batch_guard_and_legacy_death_waterfall(school_world, monkeypatch):
    from engine.ledger import LedgerError, Leg
    e, _, _, students, _, program = school_world
    payer, account = students[0]
    child = e.households.birth(1, payer)
    e.store.update("agents", child, age=10)
    admitted = _apply(ActionExecutor(e), payer, program, "payer", student=child, tick=1)
    assert admitted["ok"]
    escrow = e.store.scalar("SELECT escrow_account_id FROM education_enrollments WHERE id=?", (admitted["enrollment_id"],))
    # Exercise the batch fast path without the estate receipt hook.
    monkeypatch.setattr(e.ledger, "cash_receipt_hook", None)
    monkeypatch.setattr(e.lifecycle.estate_cases, "enabled", False)
    first = e.store.scalar("SELECT COUNT(*) FROM transactions")
    with pytest.raises(LedgerError, match="escrow"):
        e.ledger.post_batch(2, [("transfer", [Leg(account, -1), Leg(escrow, 1)], "")])
    with pytest.raises(LedgerError, match="escrow"):
        e.ledger.post_pair_transfers_batch(2, "transfer", [(account, escrow, 1)])
    assert e.store.scalar("SELECT COUNT(*) FROM transactions") == first
    assert e.ledger.balance(escrow) == 200
    e.lifecycle.settle_death(2, payer)
    assert e.ledger.balance(account) == 0
    assert e.ledger.balance(escrow) == 0
    row = e.store.query_one("SELECT * FROM education_enrollments WHERE id=?", (admitted["enrollment_id"],))
    assert row["end_reason"] == "payer_died_without_estate" and row["refunded_cents"] == 200
    assert e.ledger.reconcile()[0]
    e.education.check_invariants()


def test_qualified_job_obeys_runtime_recovery_checks(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from agents.runtime import RecoveryHiringState
    from .test_workforce_recovery_bugs import _world
    world = _world(tmp_path, "qualified-recovery.db", engine_semantics_version=22)
    try:
        firm = world.store.query_one("SELECT * FROM firms ORDER BY id LIMIT 1")
        actor = firm["founder_agent_id"]
        monkeypatch.setattr(world.runtime, "_recovery_hiring_state", lambda *args:
            RecoveryHiringState(1000, SimpleNamespace(allowed_new_hires=1, reason="ok"), 1, 1, None))
        action = {"type":"post_qualified_job", "firm_id":firm["id"], "title":"Qualified worker",
                  "wage":0, "skill_key":"labor", "min_level":1}
        rejected = world.runtime.executor.execute_action(1, actor, action)
        assert not rejected["ok"] and "floor" in rejected["reason"]
        rejected = world.runtime.executor.execute_action(1, actor, dict(action,wage=1000))
        assert not rejected["ok"] and "duplicate" in rejected["reason"]
        assert world.store.scalar("SELECT COUNT(*) FROM job_education_requirements") == 0
    finally:
        world.close()


def test_education_reconciliation_error_halts_and_rolls_back_phase(tmp_path, monkeypatch):
    import asyncio
    from engine.education import EducationError
    from engine.ledger import ReconciliationError
    from run_config import load_config
    from .test_semantics17_household_decisions import _world
    config = load_config("runs/education-rehearsal.yaml")
    config.update(checkpoint_dir=str(tmp_path/"checkpoints"),checkpoint_every=0)
    world = _world(tmp_path/"halt.db", config)
    try:
        def fail(tick):
            world.store.log_event(tick, "education_phase_rollback_probe", {}, phase="EXECUTE")
            assert world.store.scalar("SELECT COUNT(*) FROM events WHERE kind='education_phase_rollback_probe'") == 1
            raise EducationError("declared corrupt education escrow")
        monkeypatch.setattr(world.economy.education, "settle_day", fail)
        with pytest.raises(ReconciliationError,match="education escrow"):
            asyncio.run(world.step())
        assert world.store.tick == 0 and world.store.get_meta()["status"] == "halted"
        assert world.store.scalar("SELECT COUNT(*) FROM education_sessions") == 0
        assert world.store.scalar("SELECT COUNT(*) FROM events WHERE kind='education_phase_rollback_probe'") == 0
        assert world.store.scalar("SELECT COUNT(*) FROM events WHERE kind='reconciliation_failure'") == 1
    finally:
        world.close()


@pytest.mark.parametrize("school_world", [{}, {"semantics":23}], indirect=True)
def test_deceased_student_refund_settles_before_estate_and_empty_closure_is_logged(school_world):
    e, owner, _, students, _, program = school_world
    student, _ = students[0]
    execute = ActionExecutor(e)
    result = _apply(execute, student, program, "student")
    assert result["ok"]
    e.lifecycle.settle_death(1,student)
    row = e.store.query_one("SELECT * FROM education_enrollments WHERE id=?", (result["enrollment_id"],))
    assert row["status"] == "cancelled" and row["end_reason"] == "student_died"
    assert row["refunded_cents"] == 200 and e.ledger.balance(row["escrow_account_id"]) == 0
    assert execute.execute_action(1,owner,{"type":"close_education_school","school_id":1})["ok"]
    assert execute.execute_action(1,owner,{"type":"close_education_school","school_id":1})["idempotent_retry"]
    assert e.store.scalar("SELECT COUNT(*) FROM events WHERE kind='education_school_closed'")==1
    e.education.check_invariants()


def test_exact_time_plan_retry_does_not_run_post_hook_again(school_world):
    e, _, _, students, _, _ = school_world
    calls = []
    executor = ActionExecutor(e,post_action_hook=lambda *args: calls.append(args))
    actor = students[0][0]
    assert _plan(executor,actor,"same")["ok"]
    assert _plan(executor,actor,"same")["idempotent_retry"]
    assert len(calls)==1


def test_active_ward_is_not_displaced_by_terminal_history(school_world):
    e, _, _, students, _, program = school_world
    payer = students[0][0]
    active_child = e.households.birth(1,payer)
    other_child = e.households.birth(2,payer)
    for child in (active_child,other_child):
        e.store.update("agents",child,age=10)
    action = ActionExecutor(e)
    active = _apply(action,payer,program,"active",student=active_child,tick=2)
    assert active["ok"]
    for index in range(65):
        result = _apply(action,payer,program,f"cancel-{index}",student=other_child,tick=2)
        assert result["ok"]
        assert action.execute_action(2,payer,{"type":"withdraw_education","enrollment_id":result["enrollment_id"]})["ok"]
    context = e.education.decision_context(payer,2)
    assert context["enrollments"][0]["id"]==active["enrollment_id"]
    assert {"type":"withdraw_education","enrollment_id":active["enrollment_id"]} in context["eligible_actions"]
    assert not any(a["type"]=="enroll_education" and a["student_id"]==active_child for a in context["eligible_actions"])
    assert len(context["enrollments"])==65


@pytest.mark.parametrize("school_world",[{"session_minutes":480,"required_minutes":480}],indirect=True)
def test_generated_plan_reserves_work_journey(school_world):
    e, _, teacher, _, _, _ = school_world
    choices = [action for action in e.education.decision_context(teacher,1)["eligible_actions"]
               if action["type"]=="set_education_time_plan"]
    assert choices
    assert all(a["study_minutes"]+a["care_minutes"]+a["work_minutes"]+
               (e.daily_time.p["journey_minutes"] if a["work_minutes"] else 0)
               <= e.daily_time.p["available_minutes"] for a in choices)


def test_daily_reconciliation_and_full_history_audit_are_distinct(school_world,monkeypatch):
    e, _, _, _, _, _ = school_world
    for tick in (1,2,3):
        e.daily_time.prepare_day(tick)
        e.education.settle_day(tick)
    original = e.education._program
    calls = []
    def counted(program):
        calls.append(program)
        return original(program)
    monkeypatch.setattr(e.education,"_program",counted)
    e.education.check_invariants(tick=3)
    assert len(calls)==1
    calls.clear()
    e.education.check_invariants()
    assert len(calls)==3

@pytest.mark.parametrize("school_world", [{"semantics":23}], indirect=True)
def test_school_and_credential_contract_is_cumulative_in_semantics23(school_world):
    e,owner,_,students,firm,program=school_world
    actor=students[0][0]
    execute=ActionExecutor(e)
    assert e.education.enabled and e.production_network.enabled
    from engine.production_network import ProductionError
    e.production_network.specs = [{"firm_id":firm,"resource_units":100}]
    with pytest.raises(ProductionError,match="school labor cannot also produce goods"):
        e.production_network.initialize()
    assert e.store.scalar("SELECT COUNT(*) FROM production_sites")==0
    e.production_network.specs = []
    assert _plan(execute,actor,"study")["ok"]
    admitted=_apply(execute,actor,program,"school")
    assert admitted["ok"]
    _day(e,1)
    _day(e,2)
    assert e.store.scalar("SELECT COUNT(*) FROM education_credentials WHERE student_id=?",(actor,))==1
    assert e.store.scalar("SELECT SUM(produced_units) FROM firm_labor_days WHERE firm_id=?",(firm,))==0
    curriculum=e.store.scalar("SELECT curriculum_id FROM education_programs WHERE id=?",(program,))
    job=execute.execute_action(2,owner,{"type":"post_qualified_job","firm_id":firm,"title":"Qualified tutor",
            "wage":100,"skill_key":"labor","min_level":1,"curriculum_id":curriculum})
    assert job["ok"] and e.labor._education_eligible(actor,job["job_id"])
    assert not e.labor._education_eligible(students[1][0],job["job_id"])


@pytest.mark.parametrize("school_world", [{"semantics":25, "fee_per_session_cents":400, "teacher_wage_cents":15_000,
    "bank_funding":{"regime":"reserves_only", "min_capital_buffer_bps":0,
                    "min_cash_collateral_bps":0, "firm_cash_flow_window_ticks":30,
                    "min_firm_debt_service_coverage_bps":10000}}], indirect=True)
def test_earned_tuition_and_settled_teacher_wages_support_firm_underwriting(school_world):
    from engine.credit import LoanTerms

    e, _, teacher, students, school, program = school_world
    execute = ActionExecutor(e)
    for student, _ in students[:2]:
        assert _plan(execute, student, f"study-{student}")["ok"]
        assert _apply(execute, student, program, f"app-{student}")["ok"]
    _day(e, 1)
    claim_id = e.store.scalar("SELECT id FROM wage_claims WHERE employee_id=?", (teacher,))
    gross_paid = e.earned_wages.settle(1, claim_id)
    assert gross_paid > 0
    cash_flow = 800 - gross_paid
    assert cash_flow > 0
    account = e.store.scalar("SELECT account_id FROM firms WHERE id=?", (school,))
    bank = e.store.scalar("SELECT bank_id FROM accounts WHERE id=?", (account,))
    loan = e.bank.disburse_loan(2, bank, "firm", school, LoanTerms(cash_flow, 0, 30))
    assert loan is not None
    evidence = json.loads(e.store.scalar("SELECT payload_json FROM events WHERE kind='bank_underwriting' ORDER BY id DESC LIMIT 1"))
    assert evidence["operating_cash_flow_cents"] == cash_flow
    assert evidence["scheduled_debt_service_cents"] == cash_flow
    assert e.ledger.reconcile()[0]
