"""Civic governance, permitting, city places, and urban construction pack."""
from __future__ import annotations

from typing import Any, Sequence

from .protocol import BaseDomainPack, PackProjectionSpec


class CivicCityPack(BaseDomainPack):
    """Civic permits, appointments, construction, urban parcels, and ballots pack."""

    name = "civic_city"
    version = "1.0.0"
    depends_on = ("banking", "labor_firms")
    enabled_by_default = True

    def projections(self) -> Sequence[PackProjectionSpec]:
        return (
            PackProjectionSpec(
                name="civic_city_summary",
                builder=self._build_summary,
                description="City enablement and active construction projects summary.",
            ),
        )

    @staticmethod
    def _build_summary(economy: Any, tick: int | None) -> dict[str, Any]:
        store = economy.store
        projects = 0
        if store.query_one(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='construction_projects'"
        ):
            projects = int(
                store.scalar("SELECT COUNT(*) FROM construction_projects", default=0)
            )
        return {
            "tick": store.tick if tick is None else int(tick),
            "city_enabled": bool(getattr(economy.city, "enabled", False)),
            "construction_projects": projects,
        }
