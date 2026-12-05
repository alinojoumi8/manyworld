"""Opt-in Estates Domain Pack consolidating all 10 estate succession modules.

Collapses ``CashEstates``, ``ProjectRights``, ``EstateCases``, ``EstateDisputes``,
``EstateSecurities``, ``EstateProperty``, ``EstatePropertySales``,
``EstateUnlistedSales``, ``EstateAdministration``, and ``EstateLegalWork`` behind
one declarative ``DomainPack`` boundary.

Activation policy:
  - Explicit ``config["packs"]["estates"]["enabled"]`` (or ``packs.estates`` bool)
    always wins.
  - Under Kernel v2 (``config["kernel_version"] == 2``), defaults to ``False``
    (opt-in) so fast local and research runs skip estate administration overhead
    and keep the batched ledger write path active.
  - Under legacy Semantics 1-20, defaults to ``True`` to preserve exact
    historical replay behavior.
"""
from __future__ import annotations

from typing import Any, Mapping, Sequence

from ..estate_administration import EstateAdministration
from ..estate_cases import EstateCases
from ..estate_disputes import EstateDisputes
from ..estate_legal_work import EstateLegalWork
from ..estate_property import EstateProperty
from ..estate_property_sales import EstatePropertySales
from ..estate_securities import EstateSecurities
from ..estate_unlisted_sales import EstateUnlistedSales
from ..estates import CashEstates, EstateError
from ..project_rights import ProjectRights
from ..semantics import is_kernel_v2
from .protocol import BaseDomainPack, PackPhaseHooks, PackProjectionSpec


ESTATE_MODULE_ATTRS = (
    "cash_estates",
    "project_rights",
    "estate_cases",
    "estate_disputes",
    "estate_securities",
    "estate_property",
    "estate_property_sales",
    "estate_unlisted_sales",
    "estate_administration",
    "estate_legal_work",
)


class EstatesPack(BaseDomainPack):
    """Declarative pack owning the 10-module estate succession subsystem."""

    name = "estates"
    version = "1.0.0"
    depends_on = ("banking", "labor_firms")
    enabled_by_default = True

    def is_enabled(self, config: Mapping[str, Any], semantics_version: int) -> bool:
        packs_cfg = (config or {}).get("packs")
        if isinstance(packs_cfg, Mapping) and "estates" in packs_cfg:
            entry = packs_cfg["estates"]
            if isinstance(entry, bool):
                return entry
            if isinstance(entry, Mapping) and "enabled" in entry:
                return bool(entry["enabled"])
        estates_cfg = (config or {}).get("estates")
        if isinstance(estates_cfg, Mapping) and "enabled" in estates_cfg:
            return bool(estates_cfg["enabled"])
        # Opt-in under Kernel v2; active by default on legacy Semantics 1-20.
        if is_kernel_v2(config):
            return False
        return True

    def wire(self, economy: Any, config: Mapping[str, Any], *, enabled: bool) -> None:
        economy.cash_estates = CashEstates(economy)
        economy.project_rights = ProjectRights(economy)
        economy.estate_cases = EstateCases(economy)
        economy.estate_disputes = EstateDisputes(economy)
        economy.estate_securities = EstateSecurities(economy)
        economy.estate_property = EstateProperty(economy)
        economy.estate_property_sales = EstatePropertySales(economy)
        economy.estate_unlisted_sales = EstateUnlistedSales(economy)
        economy.estate_administration = EstateAdministration(economy)
        economy.estate_legal_work = EstateLegalWork(economy)

        if not enabled:
            for attr in ESTATE_MODULE_ATTRS:
                mod = getattr(economy, attr, None)
                if mod is not None and hasattr(mod, "enabled"):
                    mod.enabled = False

        economy.lifecycle.cash_estates = economy.cash_estates
        economy.lifecycle.project_rights = economy.project_rights
        economy.lifecycle.estate_cases = economy.estate_cases
        economy.exchange.estate_securities = economy.estate_securities

        if enabled and economy.estate_cases.enabled:
            economy.ledger.cash_receipt_hook = economy.estate_cases.cash_received
        else:
            economy.ledger.cash_receipt_hook = None

    def phase_hooks(self) -> PackPhaseHooks:
        # Built-in estate nightly/reconcile calls execute inside the exact
        # legacy tick sequence when enabled; no duplicate phase hooks needed.
        return PackPhaseHooks()

    def check_invariants(self, economy: Any, semantics_version: int) -> None:
        if not economy.packs.is_enabled(self.name):
            return
        if semantics_version >= 19:
            economy.cash_estates.check_invariants()
            if semantics_version >= 20:
                economy.estate_cases.check_invariants()
                economy.project_rights.check_invariants()

    def projections(self) -> Sequence[PackProjectionSpec]:
        return (
            PackProjectionSpec(
                name="estates_summary",
                builder=self._build_estates_summary,
                description="Summary counts of open and settled estate cases.",
            ),
        )

    @staticmethod
    def _build_estates_summary(economy: Any, tick: int | None) -> dict[str, Any]:
        store = economy.store
        if not store.query_one(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='estate_cases'"
        ):
            return {"enabled": economy.packs.is_enabled("estates"), "cases": 0, "open_cases": 0}
        total = int(store.scalar("SELECT COUNT(*) FROM estate_cases", default=0))
        open_cases = int(
            store.scalar(
                "SELECT COUNT(*) FROM estate_cases WHERE completed_event_id IS NULL",
                default=0,
            )
        )
        total_claims = int(
            store.scalar(
                "SELECT COALESCE(SUM(claim_count), 0) FROM estate_cases",
                default=0,
            )
        )
        return {
            "enabled": economy.packs.is_enabled("estates"),
            "tick": store.tick if tick is None else int(tick),
            "cases": total,
            "open_cases": open_cases,
            "claims": total_claims,
        }


__all__ = ["ESTATE_MODULE_ATTRS", "EstateError", "EstatesPack"]
