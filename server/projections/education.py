"""Historical education inspection: public adult study, aggregate child access."""
from .envelope import semantics_version
from engine.education_privacy import ADULT_DAYS

PRIVATE_ACTION_TYPES = frozenset({"enroll_education", "withdraw_education", "set_education_time_plan"})
PRIVATE_EVENT_TYPES = frozenset({"education_application", "education_attendance", "education_enrollment_ended", "education_credential_awarded"})


def is_private_education_event(kind, payload):
    action = payload.get("action") if isinstance(payload, dict) else None
    return kind in PRIVATE_EVENT_TYPES or (
        kind in {"action_rejected", "participant_action_queued", "participant_action_replaced"}
        and isinstance(action, dict) and action.get("type") in PRIVATE_ACTION_TYPES)


def private_action_receipt(action_type, result):
    """Public observer diagnostics retain outcome, not ward or enrollment linkage."""
    return {"type": action_type, "visibility": "private_education"}, {
        "ok": result.get("ok") if isinstance(result, dict) else None,
        "visibility": "private_education",
    }


def public_adult_education(store, agent_id, tick):
    """Only self-funded adult-origin enrollments, without payer or household terms."""
    if semantics_version(store) != 22:
        return []
    rows = store.query(
        "SELECT e.id,e.started_tick,e.ended_tick,e.status,s.place_id,s.school_key,p.id program_id,"
        "c.curriculum_key,c.version,c.skill_key,c.required_minutes,"
        "COALESCE((SELECT SUM(a.delivered_minutes) FROM education_attendance a JOIN education_sessions d "
        "ON d.id=a.session_id WHERE a.enrollment_id=e.id AND d.tick<=?),0) delivered_minutes,"
        "COALESCE((SELECT SUM(a.xp_delta) FROM education_attendance a JOIN education_sessions d "
        "ON d.id=a.session_id WHERE a.enrollment_id=e.id AND d.tick<=?),0) xp,"
        "(SELECT awarded_tick FROM education_credentials WHERE enrollment_id=e.id AND awarded_tick<=?) awarded_tick "
        "FROM education_enrollments e JOIN education_applications a ON a.id=e.application_id "
        "JOIN person_lifecycle l ON l.agent_id=e.student_id JOIN accounts payer ON payer.id=e.payer_account_id "
        "JOIN education_programs p ON p.id=e.program_id JOIN education_schools s ON s.id=p.school_id "
        "JOIN education_curricula c ON c.id=p.curriculum_id WHERE e.student_id=? AND a.tick<=? "
        "AND a.actor_id=e.student_id AND payer.owner_type='agent' AND payer.owner_id=e.student_id "
        f"AND a.tick-l.birth_tick>={ADULT_DAYS} ORDER BY e.id DESC LIMIT 64",
        (tick, tick, tick, agent_id, tick))
    items = []
    for row in rows:
        item = dict(row)
        # Future terminal state is not evidence at an earlier selected day.
        if item["ended_tick"] is not None and item["ended_tick"] > tick:
            item.update(ended_tick=None, status="active")
        items.append(item)
    return items
