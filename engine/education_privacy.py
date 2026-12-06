"""Shared historical child-education visibility boundary.

A fractional award can cross a birthday. Private enrollment origin and actual
attendance, not the date or presence of a positive XP row, are authoritative.
"""
from __future__ import annotations


ADULT_DAYS = 18*365


def minors_at(store, tick):
    return {int(row["agent_id"]) for row in store.query(
        "SELECT agent_id FROM person_lifecycle WHERE origin_tick<=? AND birth_tick>?",
        (tick, tick-ADULT_DAYS))}


def private_attended_skills_at(store, tick, agent_id=None):
    actor = " AND e.student_id=?" if agent_id is not None else ""
    params = (tick, tick, agent_id) if agent_id is not None else (tick, tick)
    return {(int(row["student_id"]), str(row["skill_key"])) for row in store.query(
        "SELECT DISTINCT e.student_id,c.skill_key FROM education_enrollments e "
        "JOIN education_applications a ON a.id=e.application_id "
        "JOIN education_programs p ON p.id=e.program_id JOIN education_curricula c ON c.id=p.curriculum_id "
        "LEFT JOIN person_lifecycle l ON l.agent_id=e.student_id "
        "JOIN education_attendance r ON r.enrollment_id=e.id JOIN education_sessions s ON s.id=r.session_id "
        "WHERE a.tick<=? AND s.tick<=? AND r.status='delivered' "
        f"AND (l.birth_tick IS NULL OR a.tick-l.birth_tick<{ADULT_DAYS})"+actor, params)}


def public_skill_milestone(store, agent_id, skill_key, tick):
    person = store.query_one("SELECT birth_tick FROM person_lifecycle WHERE agent_id=?", (agent_id,))
    return (person is not None and tick-person["birth_tick"]>=ADULT_DAYS
            and (agent_id,skill_key) not in private_attended_skills_at(store,tick,agent_id))
