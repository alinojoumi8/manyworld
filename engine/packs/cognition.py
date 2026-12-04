"""Cognition economy and skill progression Domain Pack descriptor."""
from __future__ import annotations

from typing import Any, Sequence

from .protocol import BaseDomainPack, PackProjectionSpec


class CognitionPack(BaseDomainPack):
    """Compute tiers, sponsorship, and learnable skill progression pack."""

    name = "cognition"
    version = "1.0.0"
    depends_on = ("banking",)
    enabled_by_default = True

    def projections(self) -> Sequence[PackProjectionSpec]:
        return (
            PackProjectionSpec(
                name="cognition_summary",
                builder=self._build_summary,
                description="Active paid compute subscriptions count.",
            ),
        )

    @staticmethod
    def _build_summary(economy: Any, tick: int | None) -> dict[str, Any]:
        store = economy.store
        if not store.query_one(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='compute_subscriptions'"
        ):
            return {"tick": store.tick if tick is None else int(tick), "active_subscriptions": 0}
        active = int(
            store.scalar(
                "SELECT COUNT(*) FROM compute_subscriptions WHERE status='active'",
                default=0,
            )
        )
        return {
            "tick": store.tick if tick is None else int(tick),
            "active_subscriptions": active,
        }
