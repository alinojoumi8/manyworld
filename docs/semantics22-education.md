# Semantics 22 — funded education and labor-market eligibility (W6)

This is an opt-in, closed-world mechanics contract. Select
`engine_semantics_version: 22` and declare `education.schools` in a **new**
provider-free profile, e.g. `runs/education-rehearsal.yaml`. The profile is
uncalibrated. Historical Semantics 1–20 runs retain their existing behavior;
21 remains reserved for the unsupported open-population draft. Schema 31 adds
eleven permanent education journals; hash/export v12 is required for Semantics 22.

## School and admission

A school requires enabled cognition, a real active firm with its own settlement account and a
recorded local workplace. It has one frozen curriculum and one whole class per
day. Seat limits, calendar, learner-to-teacher ratio, minimum teacher skill,
required minutes and rational XP/minute are declared parameters. A school firm
uses staff work for services rather than new generic goods production; existing
inventory is not magically removed. The rehearsal explicitly repurposes the
seed's first firm as a school. Teachers must hold actual employment titled
teacher or have the existing teacher occupation, have sufficient skill and deliver
at least one full class of work. One employment allocation backs one session;
ordinary wages are accrued once, with unpaid claims reported separately.

An adult can enroll themselves. A current authorized guardian can enroll a
resident child aged six or more, spending only that guardian's own checking
account. Full program fees in the program currency are transferred into
dedicated escrow. There is no hidden subsidy or invented outside school.
Applications are decided in the recorded action execution order; the first
authorized funded applications obtain available seats. Refusals retain reasons.
A student may have one active enrollment and cannot re-earn the same credential.

## Actions and schedule

| Action | Parameters |
| --- | --- |
| `set_education_time_plan` | `request_key, work_minutes, care_minutes, study_minutes, work_firm_id?, care_child_ids?` |
| `enroll_education` | `request_key, student_id, program_id` |
| `withdraw_education` | `enrollment_id` |
| `close_education_school` | `school_id` (operator control required) |
| `post_qualified_job` | `firm_id, title, wage, skill_key, min_level, curriculum_id?` |

Participant and model context expose local terms and authorized own/ward actions.
The rehearsal profile alone does not force enrollment: use participant/scripted
actions or the deterministic comparison below. Enrollment on day T starts no
earlier than T+1. Adults must explicitly reserve study minutes in the daily-time
plan; minors use their available minutes after care and existing obligations.
Night close resolves life stage and migration, prepares time and ordinary work,
then settles classes before payroll/production. Work, care, study and allocated
journeys share one finite daily ledger. W6 does **not** infer school commuting
costs from visual routes and does not implement a separate school travel model.

No XP or tuition earnings occur on application. Whole delivered attendance
atomically consumes a learner time allocation, a finite teacher slot, earned
tuition and rational skill XP with carry. A staff shortage, lack of learner time
or unavailable student records a missed attempt without charging fees. A
credential is awarded once only after the required delivered minutes.
Withdrawal, migration out of the region, death, school closure or calendar
expiry refunds unearned tuition to the original payer (using existing estate
receipt routing when needed). If the estates pack is disabled, a payer's
death cancels their outstanding enrollment and refunds fees before the ordinary
inheritance waterfall. Adulthood retains identity and progress but ends
guardian authority over new commitments. Return does not silently reenroll.
Education does not award jobs or a wage premium: employers still decide and
competing qualified applicants may be unsuccessful. The earlier career-review
`study_skill` benchmark remains distinct from institutional education.

## Inspect and reproduce

Run a bounded paired capacity experiment from the activated virtualenv:

```bash
python -m research.education_access --output reports/out/education-access-NEW
```

The command refuses existing output directories. Both arms use seed 1, the same
three named applicants, four days, identical scripted rules, one genuine
credential-qualified vacancy and zero paid provider cost. Rejected applicants
restore their ordinary work plan; all applicants attempt the same job. Only
funded seat capacity varies (one vs two).
The comparison retains refusals, baseline cash/age/employment, work minutes,
attendance, fees/refunds, skill XP, credentials, vacancies, wage accruals and
payments, realized goods sales and equity trades. Empty trades are not prices.
Each arm has a source database, independently read-back v12 Parquet bundle and
exact replay database using the same declared seed fixture and recorded decisions. This is
a controlled mechanics test, not an empirical or causal population estimate.
No long-horizon, hosted, live-provider or paid acceptance is implied.

Select the school workplace on the City atlas (or its linked place inspector) to
see historical aggregate applications, seats, delivered teaching/learner
minutes, tuition receipts, refunds/escrow and credentials at that completed
tick. See adult-origin enrollment evidence on People → Journey; the school link
retains the run/tick. Child-origin enrollment is private to the participant's
own/current ward context; the public school view exposes no student or payer
identities. Minor skill histories are not public. Adult cumulative skill histories with
child-origin attendance are withheld so subsequent adult practice cannot reveal that private contribution. Exports retain simulated IDs for authorized research reconciliation.

Focused tests:
`python -m pytest -q tests/test_education_contract.py tests/test_semantics22_education.py`.
Live reconciliation checks active enrollments and current-day immutable receipts.
The full journal audit is retained as `Education.check_invariants()` without a tick
and run by the paired experiment. The exact replay fixture interrupts after NIGHT_CLOSE and resumes the same
recorded run; a fresh replay matches all canonical content tables (run_meta
identity/config is distinct) while leaving the source file unchanged.
