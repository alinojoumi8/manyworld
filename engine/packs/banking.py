"""Banking and credit Domain Pack descriptor."""
from __future__ import annotations

from typing import Any, Sequence

from .protocol import BaseDomainPack, PackProjectionSpec


class BankingPack(BaseDomainPack):
    """Core banking, deposit, reserve, loan, and central-bank pack."""

    name = "banking"
    version = "1.0.0"
    depends_on = ()
    enabled_by_default = True

    def projections(self) -> Sequence[PackProjectionSpec]:
        return (
            PackProjectionSpec(
                name="banking_summary",
                builder=self._build_banking_summary,
                description="Aggregate bank count, reserves, deposits, and active loans.",
            ),
        )

    @staticmethod
    def _build_banking_summary(economy: Any, tick: int | None) -> dict[str, Any]:
        store = economy.store
        banks = store.query("SELECT id, name, status, currency_code FROM banks ORDER BY id")
        return {
            "tick": store.tick if tick is None else int(tick),
            "bank_count": len(banks),
            "open_banks": sum(1 for b in banks if b["status"] == "open"),
            "total_deposits_cents": economy.ledger.total_deposits_cents(),
            "policy_rate_bps": economy.policy_rate_bps(),
        }
