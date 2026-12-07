"""Deterministic composition wiring for the ``Economy`` facade.

Separating subsystem construction and cross-subsystem hook binding from
``engine.core.Economy`` keeps the facade concise while preserving exact
construction order and PRNG/replay semantics across all versions.

Estate succession modules are consolidated behind the opt-in
``engine.packs.estates.EstatesPack`` and wired through ``Economy.packs``.
"""
from __future__ import annotations

import random
from typing import Any

from .ballots import RecordedBallots
from .business_control import BusinessControl
from .city import City
from .civic_authority import CivicAuthority
from .cognition import CognitionEconomy
from .construction import ConstructionEconomy
from .credit import Bank
from .bank_funding import FundingPolicy
from .daily_time import DailyTime
from .education import Education
from .production_network import ProductionNetwork
from .housing import HousingConstruction
from .earned_wages import EarnedWages
from .exchange import Exchange
from .families import HouseholdDecisions
from .firms import Firms
from .government import Government
from .households import Households
from .information import InformationEconomy
from .labor import Labor
from .ledger import Ledger
from .legal import LegalInstitution
from .legal_awards import LegalAwards
from .legal_authority import LegalDecisionAuthority
from .legal_representation import LegalRepresentation
from .lifecycle import Lifecycle
from .packs.constitutional_rules import ConstitutionalSandbox
from .politics import PoliticalEconomy
from .regions import RegionalEconomy
from .semantics import is_kernel_v2
from .startups import StartupLifecycle
from .store import Store
from .urban_development import UrbanDevelopment
from .vc import VentureCapital
from .wage_awards import WageAwards


def wire_core_institutions(
    economy: Any,
    store: Store,
    config: dict,
    engine_prng: random.Random,
    lifecycle_prng: random.Random,
) -> None:
    """Instantiate core ledger, market, institutional, and household modules."""
    semantics = economy.engine_semantics_version
    local_currency_action_surfaces = bool(
        config.get("llm", {}).get("local_currency_action_surfaces", False)
    )
    city_enabled = semantics >= 12 and bool(config.get("city", {}).get("enabled", False))
    seed = int(config.get("seed", 42))
    ledger_cfg = config.get("ledger") if isinstance(config.get("ledger"), dict) else {}
    enforce_non_negative = bool(
        ledger_cfg.get("enforce_non_negative_balances", is_kernel_v2(config))
    )
    allow_negative_equity = bool(ledger_cfg.get("allow_negative_equity", True))

    economy.business_control = BusinessControl(economy)
    economy.ledger = Ledger(
        store,
        enforce_non_negative_balances=enforce_non_negative,
        allow_negative_equity=allow_negative_equity,
    )
    cb = config.get("exchange", {}).get("circuit_breaker_drop")
    economy.exchange = Exchange(
        store,
        economy.ledger,
        circuit_breaker_drop=float(cb) if cb else None,
        engine_semantics_version=semantics,
    )
    economy.bank = Bank(
        store,
        economy.ledger,
        local_currency_action_surfaces=local_currency_action_surfaces,
        engine_semantics_version=semantics,
        funding_policy=FundingPolicy.from_config(config, semantics),
    )
    economy.firms = Firms(
        store,
        economy.ledger,
        engine_semantics_version=semantics,
        city_enabled=city_enabled,
    )
    economy.labor = Labor(store, engine_semantics_version=semantics)
    economy.households = Households(economy, config.get("households"))
    economy.families = HouseholdDecisions(economy, config.get("family_decisions"))
    economy.lifecycle = Lifecycle(
        store,
        economy.ledger,
        economy.bank,
        economy.firms,
        lifecycle_prng,
        config.get("lifecycle", {}),
        health_cfg=config.get("health", {}),
        engine_semantics_version=semantics,
        households=economy.households,
        seed=seed,
    )
    economy.gov = Government(
        store,
        economy.ledger,
        config.get("government"),
        engine_semantics_version=semantics,
    )
    economy.vc = VentureCapital(store, economy.ledger, engine_semantics_version=semantics)
    economy.legal = LegalInstitution(store, economy.ledger, config.get("legal"))
    economy.regions = RegionalEconomy(
        store,
        economy.ledger,
        economy.legal,
        engine_prng,
        config.get("living_world"),
        local_currency_action_surfaces=local_currency_action_surfaces,
        engine_semantics_version=semantics,
    )
    economy.regions.world_state = economy.world_state
    economy.startups = StartupLifecycle(
        store, economy.ledger, economy.legal, config.get("startup"),
        engine_semantics_version=semantics,
    )
    economy.information = InformationEconomy(
        store,
        config.get("information_economy"),
        engine_semantics_version=semantics,
    )
    economy.constitutional_sandbox = ConstitutionalSandbox()
    economy.politics = PoliticalEconomy(
        store,
        economy.ledger,
        economy.legal,
        config.get("political_model"),
        engine_semantics_version=semantics,
        constitutional_sandbox=economy.constitutional_sandbox,
    )
    economy.cognition = CognitionEconomy(
        store,
        economy.ledger,
        config.get("cognition"),
        engine_semantics_version=semantics,
        seed=seed,
    )


def wire_civic_and_estate_services(economy: Any, config: dict) -> None:
    """Instantiate city, daily-time, civic, legal, urban, and ballot modules.

    The 10 estate succession modules are instantiated and configured by
    ``EstatesPack`` via ``economy.packs.wire_all(economy)``.
    """
    economy.city = City(economy, config.get("city"))
    economy.construction = ConstructionEconomy(economy, config.get("construction"))
    economy.daily_time = DailyTime(economy, config.get("daily_time"))
    economy.education = Education(economy, config.get("education"))
    economy.production_network = ProductionNetwork(economy, config.get("production_network"))
    economy.housing = HousingConstruction(economy)
    economy.earned_wages = EarnedWages(economy, economy.daily_time.p["normal_workday_minutes"])
    economy.civic_authority = CivicAuthority(economy)
    economy.legal_awards = LegalAwards(economy)
    economy.wage_awards = WageAwards(economy)
    economy.legal_representation = LegalRepresentation(economy)
    economy.legal_authority = LegalDecisionAuthority(economy)
    economy.urban = UrbanDevelopment(economy)
    economy.ballots = RecordedBallots(economy)


def bind_cross_subsystem_hooks(economy: Any) -> None:
    """Attach deterministic cross-subsystem collaborators and ledger hooks."""
    economy.firms.bank = economy.bank
    economy.firms.daily_time = economy.daily_time
    economy.firms.production_network = economy.production_network
    economy.firms.earned_wages = economy.earned_wages
    economy.firms.urban = economy.urban

    economy.lifecycle.education = economy.education
    economy.lifecycle.earned_wages = economy.earned_wages
    economy.lifecycle.business_control = economy.business_control
    economy.lifecycle.urban = economy.urban

    economy.legal.awards = economy.legal_awards
    economy.legal.representation = economy.legal_representation
    economy.legal.authority = economy.legal_authority

    for institution in (
        economy.firms,
        economy.labor,
        economy.legal,
        economy.cognition,
        economy.gov,
        economy.regions,
    ):
        institution.business_control = economy.business_control

    economy.cognition.daily_time = economy.daily_time

    economy.population = None
    for institution in (
        economy.labor,
        economy.gov,
        economy.bank,
        economy.politics,
        economy.cognition,
        economy.information,
        economy.regions,
    ):
        institution.population = economy.population

    economy.gov.ballots = economy.ballots
    economy.politics.ballots = economy.ballots
    economy.politics.economy = economy
    economy.constitutional_sandbox.sync_active_revisions(economy.store, economy)
