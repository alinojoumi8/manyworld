"""Funded, finite-time education for prospective W6 worlds.

One session per school per day is the v1 contract. Enrollment reserves a seat
and prepays tuition, but only delivered teaching and learner time earn fees,
skill XP and ultimately a credential. Existing employment and wage journals
remain the authority for teacher work; schools do not manufacture goods.
"""
from __future__ import annotations

import re

from .cognition import SKILL_KEYS
from .semantics import EDUCATION_SEMANTICS_VERSION


class EducationError(ValueError):
    pass


def _integer(value, name, minimum, maximum):
    if type(value) is not int or not minimum <= value <= maximum:
        raise EducationError(f"{name} must be an integer in {minimum}..{maximum}")
    return value


def _key(value, name):
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,96}", value):
        raise EducationError(f"invalid {name}")
    return value


def education_job_eligible(store, agent_id, job_id):
    terms = store.query_one("SELECT * FROM job_education_requirements WHERE job_id=?", (job_id,))
    if not terms:
        return True
    level = store.scalar("SELECT level FROM agent_skills WHERE agent_id=? AND skill_key=?",
                         (agent_id, terms["skill_key"]), default=0)
    return level >= terms["min_level"] and (terms["curriculum_id"] is None or store.query_one(
        "SELECT 1 FROM education_credentials WHERE student_id=? AND curriculum_id=?",
        (agent_id, terms["curriculum_id"])) is not None)


class Education:
    def __init__(self, economy, config=None):
        self.e = economy
        self.store = economy.store
        self.ledger = economy.ledger
        self.enabled = economy.engine_semantics_version >= EDUCATION_SEMANTICS_VERSION
        if not self.enabled:
            self.schools = []
            return
        if config is not None and not isinstance(config, dict):
            raise EducationError("education must be a mapping")
        config = config or {}
        if set(config) - {"schools"}:
            raise EducationError("unknown education setting")
        self.schools = config.get("schools", [])
        if not isinstance(self.schools, list) or len(self.schools) > 1000:
            raise EducationError("schools must be a bounded list")
        if self.schools and not self.e.cognition.enabled:
            raise EducationError("institutional education requires enabled cognition")

    def initialize(self):
        """Admit declared institutions during genesis, not through fabricated firms."""
        if self.enabled:
            for spec in self.schools:
                self.register_school(0, spec)

    def register_school(self, tick, spec):
        if not self.enabled:
            raise EducationError("school registration requires Semantics 22")
        if not self.e.cognition.enabled:
            raise EducationError("institutional education requires enabled cognition")
        required = {"school_key", "firm_id", "curriculum_key", "skill_key", "session_minutes",
                    "required_minutes", "xp_numerator", "xp_denominator", "min_teacher_level",
                    "learners_per_teacher", "seats", "fee_per_session_cents", "first_tick", "last_tick"}
        if not isinstance(spec, dict) or not required <= set(spec) or set(spec) - required - {"place_id", "version"}:
            raise EducationError("school declaration has missing or unknown terms")
        school_key = _key(spec["school_key"], "school_key")
        curriculum_key = _key(spec["curriculum_key"], "curriculum_key")
        skill = spec["skill_key"]
        if skill not in SKILL_KEYS:
            raise EducationError("unknown curriculum skill")
        version = _integer(spec.get("version", 1), "version", 1, 2_147_483_647)
        firm_id = _integer(spec["firm_id"], "firm_id", 1, 2_147_483_647)
        minutes = _integer(spec["session_minutes"], "session_minutes", 1, self.e.daily_time.p["available_minutes"])
        required_minutes = _integer(spec["required_minutes"], "required_minutes", minutes, 1_440_000)
        if required_minutes % minutes:
            raise EducationError("required_minutes must be a whole number of sessions")
        curriculum = dict(curriculum_key=curriculum_key, version=version, skill_key=skill,
                          session_minutes=minutes, required_minutes=required_minutes,
                          xp_numerator=_integer(spec["xp_numerator"], "xp_numerator", 1, 1000),
                          xp_denominator=_integer(spec["xp_denominator"], "xp_denominator", 1, 1000),
                          min_teacher_level=_integer(spec["min_teacher_level"], "min_teacher_level", 0, 5),
                          learners_per_teacher=_integer(spec["learners_per_teacher"], "learners_per_teacher", 1, 1000))
        seats = _integer(spec["seats"], "seats", 1, 1000)
        fee = _integer(spec["fee_per_session_cents"], "fee_per_session_cents", 0, 1_000_000_000)
        first = _integer(spec["first_tick"], "first_tick", tick + 1, 2_147_483_647)
        last = _integer(spec["last_tick"], "last_tick", first, 2_147_483_647)
        if last - first + 1 < required_minutes // minutes:
            raise EducationError("program calendar cannot deliver the required sessions")
        firm = self.store.query_one("SELECT * FROM firms WHERE id=?", (firm_id,))
        if firm is None or firm["status"] not in ("private", "listed") or firm["account_id"] is None:
            raise EducationError("school requires an active funded operator firm")
        operator_account = self.store.query_one("SELECT * FROM accounts WHERE id=?", (firm["account_id"],))
        if (not operator_account or operator_account["owner_type"] != "firm" or operator_account["owner_id"] != firm_id
                or operator_account["currency_code"] != firm["currency_code"]):
            raise EducationError("school operator account must use its own settlement currency")
        with self.store.savepoint("education_school"):
            if self.e.production_network.site(firm_id) is not None:
                raise EducationError("school labor cannot also produce goods")
            place_id = spec.get("place_id")
            if place_id is None:
                place_id = self.e.city.register_firm_workplace(firm_id, tick)
            place = self.store.query_one("SELECT * FROM places WHERE id=?", (place_id,))
            if (not place or not place["active"] or place["owner_type"] != "firm" or place["owner_id"] != firm_id
                    or place["region_id"] != firm["region_id"] or (place["capacity"] is not None and seats > place["capacity"])):
                raise EducationError("school requires an active operator workplace with sufficient capacity")
            c = self.store.query_one("SELECT * FROM education_curricula WHERE curriculum_key=? AND version=?",
                                     (curriculum_key, version))
            if c and any(c[key] != value for key, value in curriculum.items()):
                raise EducationError("curriculum version already has different terms")
            curriculum_id = int(c["id"]) if c else self.store.insert("education_curricula", **curriculum)
            school = self.store.query_one("SELECT * FROM education_schools WHERE school_key=?", (school_key,))
            program = dict(curriculum_id=curriculum_id, seats=seats, fee_per_session_cents=fee,
                           currency_code=firm["currency_code"], first_tick=first, last_tick=last)
            if school:
                prior = self.store.query_one("SELECT * FROM education_programs WHERE school_id=?", (school["id"],))
                if (school["firm_id"] != firm_id or school["place_id"] != place_id or not prior
                        or any(prior[key] != value for key, value in program.items())):
                    raise EducationError("school key already has different terms")
                return int(prior["id"])
            if self.store.query_one("SELECT 1 FROM education_schools WHERE firm_id=? OR place_id=?", (firm_id, place_id)):
                raise EducationError("operator and workplace already belong to a school")
            school_id = self.store.insert("education_schools", school_key=school_key, firm_id=firm_id,
                                          place_id=place_id, created_tick=tick)
            program_id = self.store.insert("education_programs", school_id=school_id, **program)
            self.store.log_event(tick, "education_school_opened", {"school_id": school_id, "program_id": program_id,
                                 "firm_id": firm_id, "place_id": place_id, "seats": seats}, phase="NIGHT_CLOSE")
            return int(program_id)

    def _program(self, program_id):
        return self.store.query_one("SELECT p.*,s.firm_id,s.place_id,s.closed_tick,c.skill_key,c.session_minutes, "
            "c.required_minutes,c.xp_numerator,c.xp_denominator,c.min_teacher_level,c.learners_per_teacher, "
            "f.account_id AS operator_account_id,f.region_id,f.status AS firm_status,l.active AS place_active,l.region_id AS place_region_id,f.currency_code AS firm_currency "
            "FROM education_programs p JOIN education_schools s ON s.id=p.school_id "
            "JOIN education_curricula c ON c.id=p.curriculum_id JOIN firms f ON f.id=s.firm_id "
            "JOIN places l ON l.id=s.place_id WHERE p.id=?", (program_id,))

    @staticmethod
    def _open(program, tick):
        return (program["closed_tick"] is None and program["firm_status"] in ("private", "listed")
                and program["place_active"] and program["region_id"] == program["place_region_id"]
                and program["firm_currency"] == program["currency_code"] and tick <= program["last_tick"])

    def is_school_firm(self, firm_id):
        return self.enabled and self.store.query_one("SELECT 1 FROM education_schools WHERE firm_id=?", (firm_id,)) is not None

    def _person(self, agent_id):
        return self.store.query_one("SELECT * FROM agents WHERE id=?", (agent_id,))

    def _authorized(self, actor, student):
        return bool(actor and actor["alive"] and actor["age"] >= 18 and student and student["alive"]
                    and ((student["age"] >= 18 and actor["id"] == student["id"])
                         or (student["age"] < 18 and self.e.households.guardian_id(student["id"]) == actor["id"])))

    def _application_result(self, application, *, duplicate=False):
        if application["status"] == "refused":
            return {"ok": False, "application_id": application["id"], "reason": application["reason"],
                    "idempotent_retry": duplicate}
        row = self.store.query_one("SELECT id,started_tick FROM education_enrollments WHERE application_id=?", (application["id"],))
        return {"ok": True, "application_id": application["id"], "enrollment_id": row["id"],
                "effective_tick": row["started_tick"], "idempotent_retry": duplicate}

    def apply(self, tick, actor_id, student_id, program_id, request_key):
        if not self.enabled:
            return {"ok": False, "reason": "education requires Semantics 22"}
        if not self.e.cognition.enabled:
            return {"ok": False, "reason": "institutional education requires enabled cognition"}
        actor, student, program = self._person(actor_id), self._person(student_id), self._program(program_id)
        if not actor or not student or not program:
            return {"ok": False, "reason": "unknown education participant or program"}
        if (not isinstance(request_key, str) or not request_key.strip()
                or len(request_key) > 96 or "\x00" in request_key):
            return {"ok": False, "reason": "invalid request_key"}
        prior = self.store.query_one("SELECT * FROM education_applications WHERE actor_id=? AND request_key=?", (actor_id, request_key))
        if prior:
            if prior["student_id"] != student_id or prior["program_id"] != program_id:
                return {"ok": False, "reason": "request_key already used for different education terms"}
            return self._application_result(prior, duplicate=True)
        start = max(tick + 1, program["first_tick"])
        sessions = program["required_minutes"] // program["session_minutes"]
        amount = sessions * program["fee_per_session_cents"]
        payer = self.store.query_one("SELECT * FROM accounts WHERE id=?", (actor["checking_account_id"],))
        reason = None
        if not self._authorized(actor, student):
            reason = "student_or_guardian_authority_required"
        elif student["age"] < 6 or student["region_id"] != program["region_id"]:
            reason = "student_not_eligible_at_school"
        elif not self._open(program, tick) or program["last_tick"] - start + 1 < sessions:
            reason = "program_unavailable"
        elif self.store.query_one("SELECT 1 FROM education_enrollments WHERE student_id=? AND status='active'", (student_id,)):
            reason = "student_already_enrolled"
        elif self.store.query_one("SELECT 1 FROM education_credentials WHERE student_id=? AND curriculum_id=?", (student_id, program["curriculum_id"])):
            reason = "credential_already_awarded"
        elif self.store.scalar("SELECT COUNT(*) FROM education_enrollments WHERE program_id=? AND status='active'", (program_id,)) >= program["seats"]:
            reason = "seats_unavailable"
        elif (not payer or payer["owner_type"] != "agent" or payer["owner_id"] != actor_id or payer["kind"] != "checking"
                or payer["currency_code"] != program["currency_code"] or self.ledger.balance(payer["id"]) < amount):
            reason = "payer_funding_unavailable"
        with self.store.savepoint("education_application"):
            app_id = self.store.insert("education_applications", actor_id=actor_id, student_id=student_id,
                                       program_id=program_id, request_key=request_key, tick=tick,
                                       status="refused" if reason else "accepted", reason=reason)
            if reason is None:
                escrow = self.ledger.create_account("education_enrollment", app_id, "escrow",
                                                   label=f"education:{app_id}", currency_code=program["currency_code"])
                funding = (self.ledger.transfer(tick, payer["id"], escrow, amount, kind="education_prepaid_tuition")
                           if amount else None)
                self.store.insert("education_enrollments", application_id=app_id, student_id=student_id,
                                  program_id=program_id, payer_account_id=payer["id"], escrow_account_id=escrow,
                                  prepaid_cents=amount, funding_transaction_id=funding, started_tick=start)
            self.store.log_event(tick, "education_application", {"application_id": app_id, "student_id": student_id,
                                 "program_id": program_id, "status": "refused" if reason else "accepted", "reason": reason},
                                 phase="EXECUTION")
            return self._application_result(self.store.query_one("SELECT * FROM education_applications WHERE id=?", (app_id,)))

    def _end(self, tick, row, reason, *, completed=False):
        if row["status"] != "active":
            return
        outstanding = row["prepaid_cents"] - row["paid_cents"] - row["refunded_cents"]
        if self.ledger.balance(row["escrow_account_id"]) != outstanding:
            raise EducationError("education escrow does not reconcile")
        if completed and outstanding:
            raise EducationError("completed tuition must be fully earned")
        refund = (self.ledger.transfer(tick, row["escrow_account_id"], row["payer_account_id"], outstanding,
                                       kind="education_tuition_refund") if outstanding else None)
        self.store.update("education_enrollments", row["id"], status="completed" if completed else "cancelled",
                          ended_tick=tick, end_reason=reason, refunded_cents=outstanding, refund_transaction_id=refund)
        self.store.log_event(tick, "education_enrollment_ended", {"enrollment_id": row["id"], "student_id": row["student_id"],
                             "reason": reason, "refunded_cents": outstanding}, phase="NIGHT_CLOSE")

    def withdraw(self, tick, actor_id, enrollment_id):
        if not self.enabled:
            return {"ok": False, "reason": "education requires Semantics 22"}
        row = self.store.query_one("SELECT * FROM education_enrollments WHERE id=?", (enrollment_id,))
        if not row or not self._authorized(self._person(actor_id), self._person(row["student_id"])):
            return {"ok": False, "reason": "student_or_guardian_authority_required"}
        if row["status"] != "active":
            return {"ok": True, "enrollment_id": enrollment_id, "idempotent_retry": True}
        with self.store.savepoint("education_withdraw"):
            self._end(tick, row, "withdrawn")
        return {"ok": True, "enrollment_id": enrollment_id}

    def close_school(self, tick, actor_id, school_id):
        if not self.enabled:
            return {"ok": False, "reason": "education requires Semantics 22"}
        school = self.store.query_one("SELECT * FROM education_schools WHERE id=?", (school_id,))
        if not school or not self.e.business_control.controls(actor_id, school["firm_id"]):
            return {"ok": False, "reason": "actor does not control the school operator"}
        if school["closed_tick"] is not None:
            return {"ok": True, "school_id": school_id, "idempotent_retry": True}
        with self.store.savepoint("education_close"):
            self._close_school(tick, school_id, "operator_closed")
            self.reconcile(tick)
        return {"ok": True, "school_id": school_id}

    def _close_school(self, tick, school_id, reason):
        self.store.update("education_schools", school_id, closed_tick=tick)
        self.store.log_event(tick, "education_school_closed", {"school_id":school_id,"reason":reason},
                             phase="NIGHT_CLOSE")

    def before_death(self, tick, person_id, *, settle_payer):
        """End a dead student's enrollment before estate assets are settled.

        Without an estate receipt hook, also end that payer's other obligations.
        """
        if not self.enabled:
            return
        with self.store.savepoint("education_payer_death"):
            for row in self.store.query(
                    "SELECT e.* FROM education_enrollments e JOIN accounts a ON a.id=e.payer_account_id "
                    "WHERE e.status='active' AND (e.student_id=? OR (? AND a.owner_type='agent' AND a.owner_id=?)) ORDER BY e.id",
                    (person_id, int(settle_payer), person_id)):
                self._end(tick, row, "student_died" if row["student_id"] == person_id else "payer_died_without_estate")

    def reconcile(self, tick, *, end_of_day=False):
        if not self.enabled:
            return
        with self.store.savepoint("education_reconcile"):
            for p in self.store.query("SELECT id,school_id FROM education_programs ORDER BY id"):
                program = self._program(p["id"])
                if program["closed_tick"] is None and tick <= program["last_tick"] and not self._open(program, tick):
                    self._close_school(tick, p["school_id"], "operator_or_place_unavailable")
            for row in self.store.query("SELECT * FROM education_enrollments WHERE status='active' ORDER BY id"):
                program = self._program(row["program_id"])
                student = self._person(row["student_id"])
                reason = ("student_died" if not student or not student["alive"] else
                          "student_departed" if student["region_id"] != program["region_id"] else
                          "program_ended" if tick > program["last_tick"] or (end_of_day and tick == program["last_tick"]) else
                          "school_closed" if not self._open(program, tick) else None)
                if reason:
                    self._end(tick, row, reason)

    def _teachers(self, tick, program):
        return self.store.query("SELECT a.id AS allocation_id,a.agent_id FROM time_allocations a "
            "JOIN employments e ON e.id=a.reference_id AND e.agent_id=a.agent_id JOIN agents p ON p.id=a.agent_id "
            "LEFT JOIN agent_skills k ON k.agent_id=a.agent_id AND k.skill_key=? "
            "WHERE a.tick=? AND a.kind='employment' AND e.firm_id=? AND e.status='active' "
            "AND (lower(e.title)='teacher' OR lower(p.occupation)='teacher') "
            "AND a.delivered_minutes>=? AND COALESCE(k.level,0)>=? AND p.alive=1 AND p.region_id=? ORDER BY a.id",
            (program["skill_key"], tick, program["firm_id"], program["session_minutes"],
             program["min_teacher_level"], program["region_id"]))

    def _learner_available(self, tick, student, program):
        if student["health"] == "critical" or student["age"] < 6:
            return "unavailable"
        if student["age"] >= 18:
            plan = self.e.daily_time.plan_at(student["id"], tick)
            study = self.store.scalar("SELECT study_minutes FROM education_time_plans WHERE time_plan_id=?",
                                      (plan["id"],), default=0) if plan else 0
            if study < program["session_minutes"]:
                return "no_time"
        if self.e.daily_time.remaining(tick, student["id"]) < program["session_minutes"]:
            return "no_time"
        return None

    def settle_day(self, tick):
        """Settle one paid-for, capacity-backed session per open program/day."""
        if not self.enabled:
            return
        with self.store.savepoint("education_day"):
            self.reconcile(tick)
            for p in self.store.query("SELECT id FROM education_programs WHERE first_tick<=? AND last_tick>=? ORDER BY id", (tick, tick)):
                program = self._program(p["id"])
                if not self._open(program, tick) or self.store.query_one("SELECT 1 FROM education_sessions WHERE program_id=? AND tick=?", (p["id"], tick)):
                    continue
                teachers = self._teachers(tick, program)
                ratio, minutes = program["learners_per_teacher"], program["session_minutes"]
                capacity = min(program["seats"], len(teachers) * ratio)
                session_id = self.store.insert("education_sessions", program_id=p["id"], tick=tick, capacity=capacity)
                slots = []
                for teacher in teachers:
                    teacher_id = self.store.insert("education_teachers", session_id=session_id, allocation_id=teacher["allocation_id"],
                                                  delivered_minutes=minutes, learner_capacity=ratio)
                    slots.extend([teacher_id] * min(ratio, max(0, capacity - len(slots))))
                teacher_agents = {teacher["agent_id"] for teacher in teachers}
                delivered = 0
                for row in self.store.query("SELECT * FROM education_enrollments WHERE program_id=? AND status='active' "
                                            "AND started_tick<=? ORDER BY id", (p["id"], tick)):
                    student = self._person(row["student_id"])
                    reason = ("unavailable" if row["student_id"] in teacher_agents else
                              self._learner_available(tick, student, program))
                    if reason is None and delivered >= capacity:
                        reason = "no_staff"
                    if reason:
                        self.store.insert("education_attendance", session_id=session_id, enrollment_id=row["id"], status=reason)
                        self._attendance_event(tick, session_id, row["id"], reason)
                        continue
                    self._deliver(tick, program, session_id, row, slots[delivered])
                    delivered += 1

    def _attendance_event(self, tick, session_id, enrollment_id, status):
        self.store.log_event(tick, "education_attendance", {"session_id": session_id,
                             "enrollment_id": enrollment_id, "status": status}, phase="NIGHT_CLOSE")

    def _deliver(self, tick, program, session_id, row, teacher_id):
        minutes, fee = program["session_minutes"], program["fee_per_session_cents"]
        if self.ledger.balance(row["escrow_account_id"]) < fee:
            raise EducationError("prepaid tuition cannot fund the delivered session")
        allocation = self.e.daily_time._allocate(tick, row["student_id"], f"education:{session_id}", "study", minutes,
                                                 "education_session", session_id)
        transfer = (self.ledger.transfer(tick, row["escrow_account_id"], program["operator_account_id"], fee,
                                        kind="education_earned_tuition") if fee else None)
        xp, remainder = divmod(row["xp_remainder"] + minutes * program["xp_numerator"], program["xp_denominator"])
        history_id = None
        if xp:
            with self.store.event_phase_override("NIGHT_CLOSE"):
                award = self.e.cognition.award_xp(tick, row["student_id"], program["skill_key"], xp, f"education:{session_id}", announce=False)
            if not award["ok"]:
                raise EducationError("delivered education could not record skill XP")
            history_id = award["history_id"]
        self.store.insert("education_attendance", session_id=session_id, enrollment_id=row["id"], status="delivered",
                          delivered_minutes=minutes, learner_allocation_id=allocation, teacher_id=teacher_id,
                          fee_cents=fee, fee_transaction_id=transfer, xp_delta=xp, xp_history_id=history_id)
        self._attendance_event(tick, session_id, row["id"], "delivered")
        total = row["delivered_minutes"] + minutes
        self.store.update("education_enrollments", row["id"], delivered_minutes=total, xp_remainder=remainder,
                          paid_cents=row["paid_cents"] + fee)
        if total == program["required_minutes"]:
            self.store.insert("education_credentials", student_id=row["student_id"], curriculum_id=program["curriculum_id"],
                              enrollment_id=row["id"], awarded_tick=tick)
            self._end(tick, self.store.query_one("SELECT * FROM education_enrollments WHERE id=?", (row["id"],)),
                      "completed", completed=True)
            self.store.log_event(tick, "education_credential_awarded", {"student_id": row["student_id"],
                                 "curriculum_id": program["curriculum_id"], "enrollment_id": row["id"]}, phase="NIGHT_CLOSE")

    def school_at(self, place_id, tick):
        """Historical aggregate only: never expose student, household or payer IDs."""
        if not self.enabled:
            return None
        row = self.store.query_one(
            "SELECT s.id AS school_id,s.school_key,s.firm_id,s.created_tick,s.closed_tick,p.*,c.curriculum_key,"
            "c.version,c.skill_key,c.session_minutes,c.required_minutes FROM education_schools s "
            "JOIN education_programs p ON p.school_id=s.id JOIN education_curricula c ON c.id=p.curriculum_id "
            "WHERE s.place_id=? AND s.created_tick<=?", (place_id, tick))
        if not row:
            return None
        program_id = row["id"]
        apps = self.store.query_one(
            "SELECT COUNT(*) applications,COALESCE(SUM(status='accepted'),0) accepted "
            "FROM education_applications WHERE program_id=? AND tick<=?", (program_id, tick))
        enrollments = self.store.query_one(
            "SELECT COALESCE(SUM(e.prepaid_cents),0) prepaid,"
            "COALESCE(SUM(CASE WHEN e.ended_tick<=? THEN e.refunded_cents ELSE 0 END),0) refunded,"
            "COALESCE(SUM(e.ended_tick IS NULL OR e.ended_tick>?),0) active "
            "FROM education_enrollments e JOIN education_applications a ON a.id=e.application_id "
            "WHERE e.program_id=? AND a.tick<=?", (tick, tick, program_id, tick))
        delivery = self.store.query_one(
            "SELECT COUNT(*) attempts,COALESCE(SUM(a.status='delivered'),0) delivered,"
            "COALESCE(SUM(a.delivered_minutes),0) minutes,COALESCE(SUM(a.fee_cents),0) earned,"
            "COALESCE(SUM(a.xp_delta),0) xp FROM education_attendance a JOIN education_sessions s ON s.id=a.session_id "
            "WHERE s.program_id=? AND s.tick<=?", (program_id, tick))
        teaching = self.store.query_one(
            "SELECT COALESCE(SUM(t.delivered_minutes),0) minutes FROM education_teachers t "
            "JOIN education_sessions s ON s.id=t.session_id WHERE s.program_id=? AND s.tick=?", (program_id, tick))
        capacity = self.store.scalar("SELECT capacity FROM education_sessions WHERE program_id=? AND tick=?",
                                     (program_id, tick))
        completed = self.store.scalar(
            "SELECT COUNT(*) FROM education_credentials c JOIN education_enrollments e ON e.id=c.enrollment_id "
            "WHERE e.program_id=? AND c.awarded_tick<=?", (program_id, tick))
        status = ("closed" if row["closed_tick"] is not None and row["closed_tick"]<=tick else
                  "ended" if tick>=row["last_tick"] else "scheduled" if tick<row["first_tick"] else "open")
        return {key: row[key] for key in ("school_id","school_key","firm_id","curriculum_key","version",
                    "skill_key","session_minutes","required_minutes","seats","currency_code","fee_per_session_cents",
                    "first_tick","last_tick")} | {
            "program_id": program_id, "as_of_tick": tick, "status": status,
            "application_count": apps["applications"], "accepted_count": apps["accepted"],
            "refused_count": apps["applications"]-apps["accepted"], "active_enrollments": enrollments["active"],
            "prepaid_cents": enrollments["prepaid"], "refunded_cents": enrollments["refunded"],
            "earned_cents": delivery["earned"], "escrow_cents": enrollments["prepaid"]-enrollments["refunded"]-delivery["earned"],
            "attendance_count": delivery["delivered"], "missed_count": delivery["attempts"]-delivery["delivered"],
            "learner_minutes": delivery["minutes"], "xp_awarded": delivery["xp"], "credentials_awarded": completed,
            "teaching_minutes_today": teaching["minutes"], "supported_seats_today": capacity,
            "visibility": "aggregate_only"}

    def decision_context(self, actor_id, tick):
        """Own and current wards' education, plus local institutional terms."""
        actor = self._person(actor_id)
        if not self.enabled or not actor or not actor["alive"] or actor["age"] < 18:
            return None
        students = [actor_id] + [row["id"] for row in self.store.query(
            "SELECT a.id FROM agents a JOIN guardianships g ON g.child_agent_id=a.id "
            "WHERE g.guardian_agent_id=? AND g.ended_tick IS NULL AND a.alive=1 "
            "AND a.age BETWEEN 6 AND 17 ORDER BY a.id LIMIT 32", (actor_id,))]
        marks = ",".join("?" for _ in students)
        fields = "id,student_id,program_id,status,started_tick,delivered_minutes,paid_cents,refunded_cents,end_reason"
        enrollments = [dict(row) for row in self.store.query(
            f"SELECT {fields} FROM education_enrollments WHERE student_id IN ({marks}) "
            "AND status='active' ORDER BY id DESC", students)]
        enrollments += [dict(row) for row in self.store.query(
            f"SELECT {fields} FROM education_enrollments WHERE student_id IN ({marks}) "
            "AND status<>'active' ORDER BY id DESC LIMIT 64", students)]
        credentials = [dict(row) for row in self.store.query(
            f"SELECT student_id,curriculum_id,awarded_tick FROM education_credentials "
            f"WHERE student_id IN ({marks}) ORDER BY id DESC LIMIT 64", students)]
        active = {row["student_id"] for row in enrollments if row["status"] == "active"}
        actions = [{"type": "withdraw_education", "enrollment_id": row["id"]}
                   for row in enrollments if row["status"] == "active"]
        programs = []
        study_options = set()
        for p in self.store.query("SELECT id FROM education_programs ORDER BY id"):
            program = self._program(p["id"])
            if program["region_id"] != actor["region_id"] or not self._open(program, tick):
                continue
            count = self.store.scalar("SELECT COUNT(*) FROM education_enrollments WHERE program_id=? AND status='active'", (p["id"],))
            amount = program["fee_per_session_cents"] * (program["required_minutes"] // program["session_minutes"])
            minutes = program["session_minutes"]
            programs.append({key: program[key] for key in ("id", "school_id", "curriculum_id", "skill_key",
                "session_minutes", "required_minutes", "seats", "first_tick", "last_tick", "currency_code")} |
                {"available_seats": program["seats"]-count, "prepaid_cents": amount})
            study_options.add(minutes)
            if self.e.business_control.controls(actor_id, program["firm_id"]):
                actions.append({"type": "close_education_school", "school_id": program["school_id"]})
            payer = self.store.query_one("SELECT * FROM accounts WHERE id=?", (actor["checking_account_id"],))
            start = max(tick+1, program["first_tick"])
            if (count >= program["seats"] or not payer or payer["currency_code"] != program["currency_code"]
                    or payer["balance_cents"] < amount
                    or program["last_tick"]-start+1 < program["required_minutes"]//minutes):
                continue
            for student_id in students:
                student = self._person(student_id)
                if student_id in active or student["region_id"] != program["region_id"] or self.store.query_one(
                        "SELECT 1 FROM education_credentials WHERE student_id=? AND curriculum_id=?",
                        (student_id,program["curriculum_id"])):
                    continue
                actions.append({"type": "enroll_education", "student_id": student_id, "program_id": p["id"],
                                "request_key": f"education:{tick}:{student_id}:{p['id']}"})
        # Reserve class time without concealing a reduction in the ordinary work plan.
        daily = self.e.daily_time.decision_context(actor_id, tick)
        for minutes in sorted(study_options):
            for plan in (daily or {}).get("eligible_actions", [])[:2]:
                budget = self.e.daily_time.p["available_minutes"]
                care = min(plan["care_minutes"], max(0, budget-minutes))
                journey = self.e.daily_time.p["journey_minutes"] if plan["work_minutes"] else 0
                work = min(plan["work_minutes"], max(0, budget-care-minutes-journey))
                action = {"type": "set_education_time_plan", "request_key": f"education-time:{tick}:{work}:{care}:{minutes}",
                          "work_minutes": work, "care_minutes": care, "study_minutes": minutes}
                if action not in actions:
                    actions.append(action)
        return {"programs": programs, "enrollments": enrollments, "credentials": credentials,
                "eligible_actions": actions, "policy": "prepaid_whole_sessions_v1"} if programs or enrollments or credentials else None

    def job_eligible(self, agent_id, job_id):
        return not self.enabled or education_job_eligible(self.store, agent_id, job_id)

    def post_qualified_job(self, tick, action):
        if not self.enabled:
            raise EducationError("qualified jobs require Semantics 22")
        skill = action["skill_key"]
        if skill not in SKILL_KEYS:
            raise EducationError("unknown required skill")
        level = _integer(action["min_level"], "min_level", 0, 5)
        curriculum_id = action.get("curriculum_id")
        if curriculum_id is not None and not self.store.query_one("SELECT 1 FROM education_curricula WHERE id=?", (curriculum_id,)):
            raise EducationError("unknown required curriculum")
        with self.store.savepoint("education_qualified_job"):
            job_id = self.e.labor.post_job(tick, action["firm_id"], action["title"], action["wage"])
            self.store.insert("job_education_requirements", job_id=job_id, skill_key=skill,
                              min_level=level, curriculum_id=curriculum_id)
            return job_id

    def _verify_transfer(self, transaction_id, kind, source, target, cents):
        if not cents:
            if transaction_id is not None:
                raise EducationError("zero tuition must not have a money transfer")
            return
        tx = self.store.query_one("SELECT * FROM transactions WHERE id=?", (transaction_id,))
        legs = {int(row["account_id"]): int(row["total"]) for row in self.store.query(
            "SELECT account_id,SUM(delta_cents) AS total FROM ledger_entries WHERE txn_id=? GROUP BY account_id", (transaction_id,))}
        src = self.store.query_one("SELECT * FROM accounts WHERE id=?", (source,))
        dst = self.store.query_one("SELECT * FROM accounts WHERE id=?", (target,))
        if (not tx or tx["kind"] != kind or not src or not dst or src["currency_code"] != dst["currency_code"]
                or not self.ledger.transfer_matches_legs(legs, src, dst, cents)):
            raise EducationError("education ledger transfer does not match the recorded terms")

    def check_invariants(self, *, tick=None):
        """Audit active/day-changed obligations or the complete retained history.

        Session, attendance and enrollment terminal receipts are immutable. The
        live boundary checks today's linked time and all active escrow; calling
        without a tick independently checks every prior receipt.
        """
        if not self.enabled:
            return
        if self.store.query_one("SELECT 1 FROM education_applications a LEFT JOIN education_enrollments e ON e.application_id=a.id "
                                "WHERE (a.status='accepted')<>(e.id IS NOT NULL) OR "
                                "(e.id IS NOT NULL AND (a.student_id<>e.student_id OR a.program_id<>e.program_id))"):
            raise EducationError("education application and enrollment do not reconcile")
        if self.store.query_one("SELECT 1 FROM education_enrollments e JOIN education_programs p ON p.id=e.program_id "
                                "WHERE e.status='active' GROUP BY e.program_id HAVING COUNT(*)>MAX(p.seats)"):
            raise EducationError("education enrollment exceeds seat capacity")
        if self.store.query_one("SELECT 1 FROM education_attendance a JOIN education_sessions s ON s.id=a.session_id "
                                "JOIN education_enrollments e ON e.id=a.enrollment_id WHERE e.program_id<>s.program_id "
                                "OR s.tick<e.started_tick OR (e.ended_tick IS NOT NULL AND s.tick>e.ended_tick)"):
            raise EducationError("education attendance references wrong program or enrollment dates")
        enrollment_scope = "" if tick is None else " WHERE e.status='active' OR a.tick=? OR e.ended_tick=?"
        enrollment_params = () if tick is None else (tick,tick)
        for row in self.store.query("SELECT e.*,a.tick AS application_tick,a.actor_id,a.status AS application_status "
                                    "FROM education_enrollments e JOIN education_applications a ON a.id=e.application_id"
                                    + enrollment_scope + " ORDER BY e.id", enrollment_params):
            program = self._program(row["program_id"])
            summary = self.store.query_one("SELECT COALESCE(SUM(delivered_minutes),0) AS minutes,COALESCE(SUM(fee_cents),0) AS fees, "
                                           "COALESCE(SUM(xp_delta),0) AS xp FROM education_attendance WHERE enrollment_id=?", (row["id"],))
            expected_xp, remainder = divmod(row["delivered_minutes"] * program["xp_numerator"], program["xp_denominator"])
            escrow = self.store.query_one("SELECT * FROM accounts WHERE id=?", (row["escrow_account_id"],))
            payer = self.store.query_one("SELECT * FROM accounts WHERE id=?", (row["payer_account_id"],))
            credential = self.store.query_one("SELECT * FROM education_credentials WHERE enrollment_id=?", (row["id"],))
            if (row["application_status"] != "accepted" or row["prepaid_cents"] != program["required_minutes"] // program["session_minutes"] * program["fee_per_session_cents"]
                    or row["delivered_minutes"] != summary["minutes"] or row["paid_cents"] != summary["fees"]
                    or expected_xp != summary["xp"] or remainder != row["xp_remainder"]
                    or row["delivered_minutes"] > program["required_minutes"]
                    or not escrow or escrow["kind"] != "escrow" or escrow["owner_type"] != "education_enrollment"
                    or escrow["owner_id"] != row["application_id"] or escrow["currency_code"] != program["currency_code"]
                    or not payer or payer["owner_type"] != "agent" or payer["owner_id"] != row["actor_id"]
                    or escrow["balance_cents"] != row["prepaid_cents"] - row["paid_cents"] - row["refunded_cents"]
                    or (row["status"] != "active" and (escrow["balance_cents"] != 0 or row["ended_tick"] < row["application_tick"]))
                    or (row["status"] == "completed") != (credential is not None)
                    or (credential and (row["delivered_minutes"] != program["required_minutes"]
                                        or credential["student_id"] != row["student_id"] or credential["curriculum_id"] != program["curriculum_id"]))):
                raise EducationError("education enrollment, funding, credential or skill totals do not reconcile")
            self._verify_transfer(row["funding_transaction_id"], "education_prepaid_tuition", row["payer_account_id"], row["escrow_account_id"], row["prepaid_cents"])
            self._verify_transfer(row["refund_transaction_id"], "education_tuition_refund", row["escrow_account_id"], row["payer_account_id"], row["refunded_cents"])
        session_scope = "" if tick is None else " WHERE tick=?"
        session_params = () if tick is None else (tick,)
        for session in self.store.query("SELECT * FROM education_sessions" + session_scope + " ORDER BY id", session_params):
            program = self._program(session["program_id"])
            teachers = self.store.query("SELECT t.*,a.tick,a.kind,a.delivered_minutes AS work_minutes,e.firm_id "
                                        "FROM education_teachers t JOIN time_allocations a ON a.id=t.allocation_id "
                                        "JOIN employments e ON e.id=a.reference_id WHERE t.session_id=? ORDER BY t.id", (session["id"],))
            delivered = self.store.scalar("SELECT COUNT(*) FROM education_attendance WHERE session_id=? AND status='delivered'", (session["id"],))
            if (session["capacity"] != min(program["seats"], sum(t["learner_capacity"] for t in teachers))
                    or delivered > session["capacity"]):
                raise EducationError("education session capacity does not reconcile")
            for teacher in teachers:
                count = self.store.scalar("SELECT COUNT(*) FROM education_attendance WHERE teacher_id=?", (teacher["id"],))
                if (teacher["tick"] != session["tick"] or teacher["firm_id"] != program["firm_id"] or teacher["kind"] != "employment"
                        or teacher["delivered_minutes"] != program["session_minutes"] or teacher["work_minutes"] < teacher["delivered_minutes"]
                        or teacher["learner_capacity"] != program["learners_per_teacher"] or count > teacher["learner_capacity"]):
                    raise EducationError("teacher time or learner capacity does not reconcile")
        for row in self.store.query("SELECT a.*,s.tick,s.program_id AS session_program,e.student_id,e.escrow_account_id,e.program_id "
                                    "FROM education_attendance a JOIN education_sessions s ON s.id=a.session_id "
                                    "JOIN education_enrollments e ON e.id=a.enrollment_id WHERE a.status='delivered'"
                                    + ("" if tick is None else " AND s.tick=?") + " ORDER BY a.id", session_params):
            program = self._program(row["program_id"])
            time = self.store.query_one("SELECT * FROM time_allocations WHERE id=?", (row["learner_allocation_id"],))
            teacher = self.store.query_one("SELECT * FROM education_teachers WHERE id=?", (row["teacher_id"],))
            xp = self.store.query_one("SELECT * FROM agent_skill_history WHERE id=?", (row["xp_history_id"],)) if row["xp_history_id"] else None
            if (row["program_id"] != row["session_program"] or row["delivered_minutes"] != program["session_minutes"]
                    or row["fee_cents"] != program["fee_per_session_cents"] or not time or time["agent_id"] != row["student_id"]
                    or time["tick"] != row["tick"] or time["kind"] != "study" or time["reference_type"] != "education_session"
                    or time["reference_id"] != row["session_id"] or time["delivered_minutes"] != row["delivered_minutes"]
                    or not teacher or teacher["session_id"] != row["session_id"]
                    or (row["xp_delta"] and (not xp or xp["agent_id"] != row["student_id"] or xp["tick"] != row["tick"]
                                             or xp["skill_key"] != program["skill_key"] or xp["xp_delta"] != row["xp_delta"]))):
                raise EducationError("education attendance or skill history does not reconcile")
            self._verify_transfer(row["fee_transaction_id"], "education_earned_tuition", row["escrow_account_id"], program["operator_account_id"], row["fee_cents"])
