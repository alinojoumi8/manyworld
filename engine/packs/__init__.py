"""Composable Domain Packs for the Manyworld Kernel v2 architecture."""
from __future__ import annotations

from .banking import BankingPack
from .civic_city import CivicCityPack
from .cognition import CognitionPack
from .communications import CommunicationsPack
from .constitutional_rules import (
    CONSTITUTIONAL_REGISTRY_SCHEMA,
    ConstitutionalInvariantError,
    ConstitutionalSandbox,
    GovernableParameter,
    GovernableParameterRegistry,
    build_rule_revision_markers,
    default_governable_parameters,
    effective_unseal_lag_as_of,
    list_rule_revisions,
)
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
    "CONSTITUTIONAL_REGISTRY_SCHEMA",
    "CivicCityPack",
    "CognitionPack",
    "CommunicationsPack",
    "ConstitutionalInvariantError",
    "ConstitutionalSandbox",
    "DomainPack",
    "ESTATE_MODULE_ATTRS",
    "EstatesPack",
    "GovernableParameter",
    "GovernableParameterRegistry",
    "LaborFirmsPack",
    "PackActionSpec",
    "PackMetadata",
    "PackMigration",
    "PackPhaseHooks",
    "PackProjectionSpec",
    "PackRegistrationError",
    "PackRegistry",
    "build_rule_revision_markers",
    "default_domain_packs",
    "default_governable_parameters",
    "effective_unseal_lag_as_of",
    "list_rule_revisions",
]
