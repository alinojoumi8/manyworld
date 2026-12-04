"""Composable Domain Packs for the Manyworld Kernel v2 architecture."""
from __future__ import annotations

from .banking import BankingPack
from .civic_city import CivicCityPack
from .cognition import CognitionPack
from .communications import CommunicationsPack
from .estates import ESTATE_MODULE_ATTRS, EstatesPack
from .labor_firms import LaborFirmsPack
from .protocol import (
    BaseDomainPack,
    DomainPack,
    PackActionSpec,
    PackMetadata,
    PackMigration,
    PackPhaseHooks,
    PackProjectionSpec,
)
from .registry import PackRegistrationError, PackRegistry


def default_domain_packs() -> tuple[DomainPack, ...]:
    """Return fresh instances of the built-in Domain Packs in canonical order."""
    return (
        BankingPack(),
        LaborFirmsPack(),
        CognitionPack(),
        CivicCityPack(),
        CommunicationsPack(),
        EstatesPack(),
    )


__all__ = [
    "BankingPack",
    "BaseDomainPack",
    "CivicCityPack",
    "CognitionPack",
    "CommunicationsPack",
    "DomainPack",
    "ESTATE_MODULE_ATTRS",
    "EstatesPack",
    "LaborFirmsPack",
    "PackActionSpec",
    "PackMetadata",
    "PackMigration",
    "PackPhaseHooks",
    "PackProjectionSpec",
    "PackRegistrationError",
    "PackRegistry",
    "default_domain_packs",
]
