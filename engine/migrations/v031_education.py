"""Additive W6 education and job-eligibility journals (Semantics 22)."""

NAME = "education_capacity_and_credentials"

TABLES = frozenset({
    "education_schools", "education_curricula", "education_programs",
    "education_applications", "education_enrollments", "education_time_plans",
    "education_sessions", "education_teachers", "education_attendance",
    "education_credentials", "job_education_requirements",
})

SQL = """
CREATE TABLE education_schools (
    id INTEGER PRIMARY KEY,
    school_key TEXT NOT NULL UNIQUE,
    firm_id INTEGER NOT NULL UNIQUE REFERENCES firms(id),
    place_id INTEGER NOT NULL UNIQUE REFERENCES places(id),
    created_tick INTEGER NOT NULL CHECK(created_tick>=0),
    closed_tick INTEGER CHECK(closed_tick>=created_tick)
);
CREATE TABLE education_curricula (
    id INTEGER PRIMARY KEY,
    curriculum_key TEXT NOT NULL,
    version INTEGER NOT NULL CHECK(version>0),
    skill_key TEXT NOT NULL,
    session_minutes INTEGER NOT NULL CHECK(session_minutes BETWEEN 1 AND 1440),
    required_minutes INTEGER NOT NULL CHECK(required_minutes>=session_minutes AND required_minutes%session_minutes=0),
    xp_numerator INTEGER NOT NULL CHECK(xp_numerator>0),
    xp_denominator INTEGER NOT NULL CHECK(xp_denominator>0),
    min_teacher_level INTEGER NOT NULL CHECK(min_teacher_level BETWEEN 0 AND 5),
    learners_per_teacher INTEGER NOT NULL CHECK(learners_per_teacher BETWEEN 1 AND 1000),
    UNIQUE(curriculum_key,version)
);
CREATE TABLE education_programs (
    id INTEGER PRIMARY KEY,
    school_id INTEGER NOT NULL UNIQUE REFERENCES education_schools(id),
    curriculum_id INTEGER NOT NULL REFERENCES education_curricula(id),
    seats INTEGER NOT NULL CHECK(seats BETWEEN 1 AND 1000),
    currency_code TEXT NOT NULL,
    fee_per_session_cents INTEGER NOT NULL CHECK(fee_per_session_cents>=0),
    first_tick INTEGER NOT NULL CHECK(first_tick>=1),
    last_tick INTEGER NOT NULL CHECK(last_tick>=first_tick)
);
CREATE TABLE education_applications (
    id INTEGER PRIMARY KEY,
    actor_id INTEGER NOT NULL REFERENCES agents(id),
    student_id INTEGER NOT NULL REFERENCES agents(id),
    program_id INTEGER NOT NULL REFERENCES education_programs(id),
    request_key TEXT NOT NULL CHECK(length(request_key) BETWEEN 1 AND 96),
    tick INTEGER NOT NULL CHECK(tick>=0),
    status TEXT NOT NULL CHECK(status IN ('accepted','refused')),
    reason TEXT,
    CHECK((status='refused')=(reason IS NOT NULL)),
    UNIQUE(actor_id,request_key)
);
CREATE TABLE education_enrollments (
    id INTEGER PRIMARY KEY,
    application_id INTEGER NOT NULL UNIQUE REFERENCES education_applications(id),
    student_id INTEGER NOT NULL REFERENCES agents(id),
    program_id INTEGER NOT NULL REFERENCES education_programs(id),
    payer_account_id INTEGER NOT NULL REFERENCES accounts(id),
    escrow_account_id INTEGER NOT NULL UNIQUE REFERENCES accounts(id),
    prepaid_cents INTEGER NOT NULL CHECK(prepaid_cents>=0),
    funding_transaction_id INTEGER UNIQUE REFERENCES transactions(id),
    paid_cents INTEGER NOT NULL DEFAULT 0 CHECK(paid_cents>=0),
    refunded_cents INTEGER NOT NULL DEFAULT 0 CHECK(refunded_cents>=0),
    refund_transaction_id INTEGER UNIQUE REFERENCES transactions(id),
    delivered_minutes INTEGER NOT NULL DEFAULT 0 CHECK(delivered_minutes>=0),
    xp_remainder INTEGER NOT NULL DEFAULT 0 CHECK(xp_remainder>=0),
    started_tick INTEGER NOT NULL CHECK(started_tick>=1),
    ended_tick INTEGER CHECK(ended_tick>=0),
    status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','completed','cancelled')),
    end_reason TEXT,
    CHECK(paid_cents+refunded_cents<=prepaid_cents),
    CHECK((prepaid_cents>0)=(funding_transaction_id IS NOT NULL)),
    CHECK((refunded_cents>0)=(refund_transaction_id IS NOT NULL)),
    CHECK((status='active')=(ended_tick IS NULL)),
    CHECK((status='active')=(end_reason IS NULL))
);
CREATE UNIQUE INDEX ix_education_active_student ON education_enrollments(student_id) WHERE status='active';
CREATE INDEX ix_education_program_enrollments ON education_enrollments(program_id,status,started_tick,id);
CREATE TABLE education_time_plans (
    time_plan_id INTEGER PRIMARY KEY REFERENCES time_plans(id),
    study_minutes INTEGER NOT NULL CHECK(study_minutes BETWEEN 0 AND 1440)
);
CREATE TABLE education_sessions (
    id INTEGER PRIMARY KEY,
    program_id INTEGER NOT NULL REFERENCES education_programs(id),
    tick INTEGER NOT NULL CHECK(tick>=1),
    capacity INTEGER NOT NULL CHECK(capacity>=0),
    UNIQUE(program_id,tick)
);
CREATE TABLE education_teachers (
    id INTEGER PRIMARY KEY,
    session_id INTEGER NOT NULL REFERENCES education_sessions(id),
    allocation_id INTEGER NOT NULL UNIQUE REFERENCES time_allocations(id),
    delivered_minutes INTEGER NOT NULL CHECK(delivered_minutes>0),
    learner_capacity INTEGER NOT NULL CHECK(learner_capacity>0)
);
CREATE TABLE education_attendance (
    id INTEGER PRIMARY KEY,
    session_id INTEGER NOT NULL REFERENCES education_sessions(id),
    enrollment_id INTEGER NOT NULL REFERENCES education_enrollments(id),
    status TEXT NOT NULL CHECK(status IN ('delivered','no_staff','no_time','unavailable')),
    delivered_minutes INTEGER NOT NULL DEFAULT 0 CHECK(delivered_minutes>=0),
    learner_allocation_id INTEGER UNIQUE REFERENCES time_allocations(id),
    teacher_id INTEGER REFERENCES education_teachers(id),
    fee_cents INTEGER NOT NULL DEFAULT 0 CHECK(fee_cents>=0),
    fee_transaction_id INTEGER UNIQUE REFERENCES transactions(id),
    xp_delta INTEGER NOT NULL DEFAULT 0 CHECK(xp_delta>=0),
    xp_history_id INTEGER UNIQUE REFERENCES agent_skill_history(id),
    UNIQUE(session_id,enrollment_id),
    CHECK((status='delivered')=(delivered_minutes>0)),
    CHECK((status='delivered')=(learner_allocation_id IS NOT NULL)),
    CHECK((status='delivered')=(teacher_id IS NOT NULL)),
    CHECK((fee_cents>0)=(fee_transaction_id IS NOT NULL)),
    CHECK((xp_delta>0)=(xp_history_id IS NOT NULL)),
    CHECK(status='delivered' OR (fee_cents=0 AND xp_delta=0))
);
CREATE TABLE education_credentials (
    id INTEGER PRIMARY KEY,
    student_id INTEGER NOT NULL REFERENCES agents(id),
    curriculum_id INTEGER NOT NULL REFERENCES education_curricula(id),
    enrollment_id INTEGER NOT NULL UNIQUE REFERENCES education_enrollments(id),
    awarded_tick INTEGER NOT NULL CHECK(awarded_tick>=1),
    UNIQUE(student_id,curriculum_id)
);
CREATE TABLE job_education_requirements (
    job_id INTEGER PRIMARY KEY REFERENCES jobs(id),
    skill_key TEXT NOT NULL,
    min_level INTEGER NOT NULL CHECK(min_level BETWEEN 0 AND 5),
    curriculum_id INTEGER REFERENCES education_curricula(id)
);
CREATE TRIGGER education_curriculum_immutable BEFORE UPDATE ON education_curricula
BEGIN SELECT RAISE(ABORT,'education curriculum is immutable'); END;
CREATE TRIGGER education_program_immutable BEFORE UPDATE ON education_programs
BEGIN SELECT RAISE(ABORT,'education program is immutable'); END;
CREATE TRIGGER education_application_immutable BEFORE UPDATE ON education_applications
BEGIN SELECT RAISE(ABORT,'education application is immutable'); END;
CREATE TRIGGER education_enrollment_terms_immutable
BEFORE UPDATE OF application_id,student_id,program_id,payer_account_id,escrow_account_id,prepaid_cents,funding_transaction_id,started_tick ON education_enrollments
BEGIN SELECT RAISE(ABORT,'education enrollment terms are immutable'); END;
CREATE TRIGGER education_attendance_immutable BEFORE UPDATE ON education_attendance
BEGIN SELECT RAISE(ABORT,'education attendance is immutable'); END;
CREATE TRIGGER education_credential_immutable BEFORE UPDATE ON education_credentials
BEGIN SELECT RAISE(ABORT,'education credential is immutable'); END;
CREATE TRIGGER education_job_requirement_immutable BEFORE UPDATE ON job_education_requirements
BEGIN SELECT RAISE(ABORT,'job education requirement is immutable'); END;
"""

SQL += """
CREATE TRIGGER education_school_terms_immutable
BEFORE UPDATE OF school_key,firm_id,place_id,created_tick ON education_schools
BEGIN SELECT RAISE(ABORT,'school terms are immutable'); END;
CREATE TRIGGER education_school_closure_final
BEFORE UPDATE OF closed_tick ON education_schools WHEN OLD.closed_tick IS NOT NULL
BEGIN SELECT RAISE(ABORT,'school closure is final'); END;
CREATE TRIGGER education_enrollment_terminal
BEFORE UPDATE ON education_enrollments WHEN OLD.status<>'active'
BEGIN SELECT RAISE(ABORT,'education settlement is final'); END;
"""
for _table in ("education_time_plans", "education_sessions", "education_teachers"):
    SQL += f"""
CREATE TRIGGER {_table}_immutable BEFORE UPDATE ON {_table}
BEGIN SELECT RAISE(ABORT,'education journal is immutable'); END;
"""
for _table in sorted(TABLES):
    SQL += f"""
CREATE TRIGGER {_table}_no_delete BEFORE DELETE ON {_table}
BEGIN SELECT RAISE(ABORT,'education journal is permanent'); END;
"""


def verify(conn) -> None:
    tables = {str(row[0]) for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not TABLES <= tables:
        raise RuntimeError("education schema is missing required journals")
    objects = {str(row[0]) for row in conn.execute("SELECT name FROM sqlite_master WHERE type IN ('index','trigger')")}
    required = {"ix_education_active_student", "ix_education_program_enrollments",
                "education_enrollment_terms_immutable", "education_enrollment_terminal",
                "education_school_terms_immutable", "education_school_closure_final"} | {
        "education_curriculum_immutable", "education_program_immutable", "education_application_immutable",
        "education_attendance_immutable", "education_credential_immutable", "education_job_requirement_immutable",
        "education_time_plans_immutable", "education_sessions_immutable", "education_teachers_immutable",
    } | {f"{table}_no_delete" for table in TABLES}
    if not required <= objects:
        raise RuntimeError("education schema is missing required constraints")
