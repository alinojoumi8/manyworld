"""Known-answer W6 school, tuition, time and hiring contracts."""
from __future__ import annotations

import json
import random

import pytest

from engine.actions import ActionExecutor
from engine.core import Economy

from .conftest import make_agent, make_bank


@pytest.fixture
def school_world(store):
    config = {"engine_semantics_version": 22, "seed": 1,
              "lifecycle": {"birth_annual_prob": 0, "population_mode": "drift"}}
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
        "seats": 2, "fee_per_session_cents": 100, "first_tick": 1, "last_tick": 10})
    e.cognition.award_xp(0, teacher, "labor", 10, "declared-teacher-qualification")
    job = e.labor.post_job(0, firm, "teacher", 30_000)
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
    e, _, _, students, _, program = school_world
    first, first_cash = students[0]
    second, second_cash = students[1]
    executor = ActionExecutor(e)
    budget = e.daily_time.p["available_minutes"]
    assert not _plan(executor, first, "too-long", work=budget, study=1)["ok"]
    assert e.store.scalar("SELECT COUNT(*) FROM education_time_plans") == 0
    assert _plan(executor, first, "balanced", work=budget-60, study=60)["ok"]
    assert not _plan(executor, first, "balanced", work=budget-61, study=61)["ok"]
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
