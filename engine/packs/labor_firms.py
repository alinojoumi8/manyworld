"""Labor, firms, exchange, and venture capital Domain Pack descriptor."""
from __future__ import annotations

from typing import Any, Sequence

from .protocol import BaseDomainPack, PackProjectionSpec


class LaborFirmsPack(BaseDomainPack):
    """Core production, employment, goods market, equity exchange, and VC pack."""

    name = "labor_firms"
    version = "1.0.0"
    depends_on = ("banking",)
    enabled_by_default = True

    def projections(self) -> Sequence[PackProjectionSpec]:
        return (
            PackProjectionSpec(
                name="labor_firms_summary",
                builder=self._build_summary,
                description="Active firms, open jobs, and active employment counts.",
            ),
        )

    @staticmethod
    def _build_summary(economy: Any, tick: int | None) -> dict[str, Any]:
        store = economy.store
        firms = int(
            store.scalar(
                "SELECT COUNT(*) FROM firms WHERE status IN ('private','listed')",
                default=0,
            )
        )
        open_jobs = int(
            store.scalar("SELECT COUNT(*) FROM jobs WHERE status='open'", default=0)
        )
        employed = int(
            store.scalar("SELECT COUNT(*) FROM employments WHERE status='active'", default=0)
        )
        return {
            "tick": store.tick if tick is None else int(tick),
            "active_firms": firms,
            "open_jobs": open_jobs,
            "active_employments": employed,
        }
