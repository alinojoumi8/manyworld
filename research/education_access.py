"""One bounded, provider-free W6 capacity comparison; not a population estimate.

Usage: python -m research.education_access --output NEW_DIRECTORY
Both arms use one seed, the same three named applicants and fixed four-day
horizon. The only configuration difference is seats (1 versus 2). The policy
does not receive the arm label or alter its application on refusal.
"""
from __future__ import annotations

import argparse
import asyncio
import copy
import hashlib
import json
from pathlib import Path

from engine.actions import ActionExecutor
from engine.store import Store
from research.export_bundle import export_bundle, validate_bundle
from research.hashing import canonical_hashes
from run_config import load_config
from world.loop import World
from world.replay_verify import verify_replay

PROFILE = Path(__file__).resolve().parents[1] / "runs/education-rehearsal.yaml"
APPLICANTS = (11, 18, 21)
DAYS = 4


def _baseline(store):
    result = []
    for actor in APPLICANTS:
        row = store.query_one(
            "SELECT a.id,a.age,a.occupation,a.employer_id,a.region_id,ac.currency_code,ac.balance_cents "
            "FROM agents a JOIN accounts ac ON ac.id=a.checking_account_id WHERE a.id=?", (actor,))
        if not row or row["age"] < 18:
            raise RuntimeError("fixed applicant is missing or is not an adult")
        result.append(dict(row) | {"labor_xp": store.scalar(
            "SELECT COALESCE(SUM(xp_delta),0) FROM agent_skill_history WHERE agent_id=? AND skill_key='labor'", (actor,))})
    return result


def _seed_fixture(world):
    # A single real vacancy, posted by its recorded operator, is held common
    # across both arms. Credentials affect applications, not hiring guarantees.
    owner = world.economy.business_control.operator_at(2)
    result = ActionExecutor(world.economy).execute_action(0, owner, {
        "type": "post_qualified_job", "firm_id": 2, "title": "Labor credential vacancy",
        "wage": 200_000, "skill_key": "labor", "min_level": 1, "curriculum_id": 1})
    if not result["ok"]:
        raise RuntimeError(f"could not create declared vacancy: {result}")
    job_id = result["job_id"]
    for actor in APPLICANTS:
        world.store.update("agents", actor, population_tier="core", pinned_core=1,
                           cadence_json='{"act":1,"portfolio":9999,"career":9999,"news":9999}')
    return job_id


def _script(world, job_id):
    work = world.economy.daily_time.p["normal_workday_minutes"]
    for purpose, original in list(world.gateway.scripted.policies.items()):
        if purpose not in {"decision", "founder"}:
            continue
        def scenario(context, original=original):
            actor = context.get("agent", {}).get("id")
            if actor not in APPLICANTS:
                return original(context)
            tick = context["tick"]
            action = {"type": "do_nothing"}
            if tick == 1:
                action = {"type": "set_education_time_plan", "request_key": f"plan:{actor}",
                          "work_minutes": max(0, work-60), "care_minutes": 0, "study_minutes": 60}
            elif tick == 2:
                action = {"type": "enroll_education", "request_key": f"enroll:{actor}",
                          "student_id": actor, "program_id": 1}
            elif tick == 3 and not any(
                    row["student_id"] == actor and row["status"] == "active"
                    for row in (context.get("education") or {}).get("enrollments", [])):
                action = {"type": "set_time_plan", "request_key": f"resume-work:{actor}",
                          "work_minutes": work, "care_minutes": 0}
            elif tick == 4:
                action = {"type": "apply_job", "job_id": job_id}
            return {"reasoning": "Predeclared applicant capacity comparison", "actions": [action]}
        world.gateway.scripted.register(purpose, scenario)


def _report(world, baseline, job_id):
    store = world.store
    school = world.economy.education.school_at(store.scalar("SELECT place_id FROM education_schools"), DAYS)
    applicants = []
    for base in baseline:
        actor = base["id"]
        admission = store.query_one("SELECT id,status,reason FROM education_applications WHERE student_id=?", (actor,))
        if not admission:
            raise RuntimeError("an applicant has no recorded admission outcome")
        enrollment = store.query_one("SELECT * FROM education_enrollments WHERE application_id=?", (admission["id"],))
        attempts = store.query(
            "SELECT id,result_json FROM action_proposals WHERE tick=? AND actor_id=? "
            "AND action_type='apply_job' AND json_extract(payload_json,'$.job_id')=?", (DAYS, actor, job_id))
        if len(attempts) != 1:
            raise RuntimeError("an applicant has no unique recorded qualified-job attempt")
        attempt_result = json.loads(attempts[0]["result_json"] or "{}")
        if not isinstance(attempt_result.get("ok"), bool):
            raise RuntimeError("an applicant has no recorded qualified-job result")
        applicants.append({
            "baseline": base, "application": dict(admission),
            "attendance_minutes": enrollment["delivered_minutes"] if enrollment else 0,
            "prepaid_cents": enrollment["prepaid_cents"] if enrollment else 0,
            "earned_tuition_cents": enrollment["paid_cents"] if enrollment else 0,
            "refund_cents": enrollment["refunded_cents"] if enrollment else 0,
            "labor_xp": store.scalar("SELECT COALESCE(SUM(xp_delta),0) FROM agent_skill_history WHERE agent_id=? AND skill_key='labor'", (actor,)),
            "credentials": store.scalar("SELECT COUNT(*) FROM education_credentials WHERE student_id=?", (actor,)),
            "work_minutes": [store.scalar("SELECT COALESCE(SUM(delivered_minutes),0) FROM time_allocations "
                "WHERE agent_id=? AND tick=? AND kind IN ('employment','management','institution')", (actor, t)) for t in range(1, DAYS+1)],
            "earned_wages_by_currency": [dict(r) for r in store.query(
                "SELECT c.currency_code,SUM(w.earned_cents) accrued_cents FROM wage_accruals w "
                "JOIN wage_claims c ON c.id=w.claim_id WHERE c.employee_id=? GROUP BY c.currency_code ORDER BY c.currency_code", (actor,))],
            "paid_wages_by_currency": [dict(r) for r in store.query(
                "SELECT c.currency_code,SUM(w.gross_cents) gross_cents,SUM(w.gross_cents-w.tax_cents) net_cents "
                "FROM wage_settlements w JOIN wage_claims c ON c.id=w.claim_id "
                "WHERE c.employee_id=? AND w.kind='payment' GROUP BY c.currency_code ORDER BY c.currency_code", (actor,))],
            "qualified_job_eligible": world.economy.education.job_eligible(actor, job_id),
            "qualified_job_attempt": {"proposal_id": attempts[0]["id"], "result": attempt_result},
            "qualified_job_application": store.scalar("SELECT state FROM applications WHERE agent_id=? AND job_id=?", (actor, job_id)),
            "job_applications": store.scalar("SELECT COUNT(*) FROM applications WHERE agent_id=?", (actor,)),
            "employer_id": store.scalar("SELECT employer_id FROM agents WHERE id=?", (actor,)),
        })
    goods = [dict(row) for row in store.query(
        "SELECT f.currency_code,COUNT(*) sales,SUM(json_extract(e.payload_json,'$.qty')) units,"
        "SUM(json_extract(e.payload_json,'$.total_cents')) realized_cents FROM events e JOIN firms f "
        "ON f.id=json_extract(e.payload_json,'$.firm_id') WHERE e.kind='goods_sale' "
        "GROUP BY f.currency_code ORDER BY f.currency_code")]
    equity = [dict(row) for row in store.query(
        "SELECT f.currency_code,COUNT(*) trades,SUM(t.qty) shares,SUM(t.qty*t.price_cents) realized_cents "
        "FROM trades t JOIN firms f ON f.id=t.firm_id GROUP BY f.currency_code ORDER BY f.currency_code")]
    return {"school": school, "applicants": applicants,
            "credential_vacancy": dict(store.query_one("SELECT id,firm_id,status,wage_cents FROM jobs WHERE id=?", (job_id,))),
            "open_vacancies": store.scalar("SELECT COUNT(*) FROM jobs WHERE status='open'"),
            "goods_executions": goods, "equity_executions": equity,
            "equity_price_observed": bool(equity),
            "school_goods_units_produced": store.scalar("SELECT COALESCE(SUM(produced_units),0) FROM firm_labor_days WHERE firm_id=?", (school["firm_id"],)),
            "paid_provider_cost_usd": store.scalar("SELECT COALESCE(SUM(cost_usd),0) FROM llm_calls")}


def run(output):
    output = Path(output).resolve()
    output.mkdir(parents=True, exist_ok=False)
    base_config = load_config(str(PROFILE))
    arms = {}
    for label, seats in (("control", 1), ("treatment", 2)):
        root = output / label
        root.mkdir()
        config = copy.deepcopy(base_config)
        config["education"]["schools"][0]["seats"] = seats
        config["checkpoint_dir"] = str(root / "checkpoints")
        config["lifecycle"].update(illness_onset_annual_young=0, illness_onset_annual_old=0)
        store = Store(str(root / "world.db"))
        store.init_run_meta(label, config["seed"], config)
        world = World(store, config)
        try:
            world.initialize()
            baseline = _baseline(store)
            job_id = _seed_fixture(world)
            _script(world, job_id)
            for _ in range(DAYS):
                asyncio.run(world.step())
            if store.tick != DAYS or not world.economy.ledger.reconcile()[0]:
                raise RuntimeError("arm did not reach a reconciled boundary")
            world.economy.education.check_invariants()
            report = _report(world, baseline, job_id)
            if report["paid_provider_cost_usd"] != 0:
                raise RuntimeError("experiment is strictly provider-free")
            report["authoritative_sha256"] = canonical_hashes(store)["authoritative_sha256"]
            bundle = export_bundle(store, root / "exports")
            manifest = validate_bundle(bundle, database=store)
            report["export"] = str(bundle.relative_to(output))
            report["export_contract"] = manifest["contract_id"]
            arms[label] = report
        finally:
            world.close()
        # The CLI replay repeats the declaration/seed fixture, not an imagined
        # alternate ancestry. Recorded source decisions are the only wake input.
        source_path = root / "world.db"
        before = hashlib.sha256(source_path.read_bytes()).hexdigest()
        replay_config = copy.deepcopy(config)
        replay_config["replay_source_path"] = str(source_path)
        replay_store = Store(str(root / "replay.db"))
        replay_store.init_run_meta(label + "-replay", config["seed"], replay_config)
        replay = World(replay_store, replay_config, replay=True)
        try:
            replay.initialize()
            if _baseline(replay_store) != baseline or _seed_fixture(replay) != job_id:
                raise RuntimeError("declared replay fixture differs from source")
            def unexpected_provider(_context):
                raise RuntimeError("recorded replay must not call a provider")
            for purpose in list(replay.gateway.scripted.policies):
                replay.gateway.scripted.register(purpose, unexpected_provider)
            for _ in range(DAYS):
                asyncio.run(replay.step())
            proof = verify_replay(source_path, replay_store.path)
            if not proof["exact"]:
                raise RuntimeError(f"recorded education experiment replay differs: {proof['differences']}")
            report["replay_exact"] = True
        finally:
            replay.close()
        if hashlib.sha256(source_path.read_bytes()).hexdigest() != before:
            raise RuntimeError("recorded replay modified the source world")
    if [a["baseline"] for a in arms["control"]["applicants"]] != [a["baseline"] for a in arms["treatment"]["applicants"]]:
        raise RuntimeError("paired applicant baselines differ")
    result = {"claim": "controlled mechanics comparison only", "seed": base_config["seed"], "ticks": DAYS,
              "varying_term": "education.schools[0].seats: 1 versus 2", "arms": arms,
              "limitations": ["One synthetic seed and three applicants; no causal population claim.",
                              "Both arms request study; refused applicants restore their ordinary work plan. Actual work minutes and eligibility are measured; job offers or hiring are not guaranteed.",
                              "An empty equity execution list is a non-trading outcome, not an estimated price.",
                              "Earned wage claims are separate from actually paid wages."]}
    with (output / "comparison.json").open("x") as stream:
        json.dump(result, stream, indent=2, sort_keys=True)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    result = run(args.output)
    print(json.dumps({label: {key: arm["school"][key] for key in ("accepted_count","refused_count","credentials_awarded","earned_cents")}
                      for label, arm in result["arms"].items()}, indent=2))
