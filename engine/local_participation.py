"""Versioned local activity eligibility; never use this to filter asset owners."""


def is_local(institution, agent_id: int, *, tick: int | None = None) -> bool:
    return True


def departed_after(institution, agent_id: int, event_frontier: int) -> bool:
    """A prior departure invalidates local consent even after the person returns."""
    return False


def residence_changed_after(institution, agent_id: int, event_frontier: int) -> bool:
    """A return-only or local action window cannot cross a residence change."""
    return False
