"""Asynchronous messaging, information, and media Domain Pack descriptor."""
from __future__ import annotations

from typing import Any, Sequence

from .protocol import BaseDomainPack, PackProjectionSpec


class CommunicationsPack(BaseDomainPack):
    """Sealed messages, delivery visibility, claims, and newsroom pack."""

    name = "communications"
    version = "1.0.0"
    depends_on = ()
    enabled_by_default = True

    def projections(self) -> Sequence[PackProjectionSpec]:
        return (
            PackProjectionSpec(
                name="communications_summary",
                builder=self._build_summary,
                description="Total recorded communication messages and published news.",
            ),
        )

    @staticmethod
    def _build_summary(economy: Any, tick: int | None) -> dict[str, Any]:
        store = economy.store
        messages = 0
        if store.query_one(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='comm_messages'"
        ):
            messages = int(store.scalar("SELECT COUNT(*) FROM comm_messages", default=0))
        articles = int(store.scalar("SELECT COUNT(*) FROM news_articles", default=0))
        return {
            "tick": store.tick if tick is None else int(tick),
            "messages": messages,
            "news_articles": articles,
        }
