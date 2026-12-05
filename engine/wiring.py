"""Deterministic composition wiring for the ``Economy`` facade.

Separating subsystem construction and cross-subsystem hook binding from
``engine.core.Economy`` keeps the facade concise while preserving exact
construction order and PRNG/replay semantics across all versions.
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
from .daily_time import DailyTime
from .earned_wages import EarnedWages
from .estate_administration import EstateAdministration
from .estate_cases import EstateCases
from .estate_disputes import EstateDisputes
from .estate_legal_work import EstateLegalWork
from .estate_property import EstateProperty
from .estate_property_sales import EstatePropertySales
from .estate_securities import EstateSecurities
from .estate_unlisted_sales import EstateUnlistedSales
from .estates import CashEstates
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
from .politics import PoliticalEconomy
from .project_rights import ProjectRights
from .regions import RegionalEconomy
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

    economy.business_control = BusinessControl(economy)
    economy.ledger = Ledger(store)
    cb = config.get("exchange", {}).get("circuit_breaker_drop")
    economy.exchange = Exchange(
        store,
        economy.ledger,
        circuit_breaker_drop=float(cb) if cb else None,
    )
    economy.bank = Bank(
        store,
        economy.ledger,
        local_currency_action_surfaces=local_currency_action_surfaces,
        engine_semantics_version=semantics,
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
    economy.vc = VentureCapital(store, economy.ledger)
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
        store, economy.ledger, economy.legal, config.get("startup")
    )
    economy.information = InformationEconomy(
        store,
        config.get("information_economy"),
        engine_semantics_version=semantics,
    )
    economy.politics = PoliticalEconomy(
        store,
        economy.ledger,
        economy.legal,
        config.get("political_model"),
        engine_semantics_version=semantics,
    )
    economy.cognition = CognitionEconomy(
        store,
        economy.ledger,
        config.get("cognition"),
        engine_semantics_version=semantics,
        seed=seed,
    )


def wire_civic_and_estate_services(economy: Any, config: dict) -> None:
    """Instantiate city, daily-time, estate, civic, urban, and ballot modules."""
    economy.city = City(economy, config.get("city"))
    economy.construction = ConstructionEconomy(economy, config.get("construction"))
    economy.daily_time = DailyTime(economy, config.get("daily_time"))
    economy.earned_wages = EarnedWages(economy, economy.daily_time.p["normal_workday_minutes"])
    economy.cash_estates = CashEstates(economy)
    economy.project_rights = ProjectRights(economy)
    economy.estate_cases = EstateCases(economy)
    economy.civic_authority = CivicAuthority(economy)
    economy.legal_awards = LegalAwards(economy)
    economy.wage_awards = WageAwards(economy)
    economy.estate_disputes = EstateDisputes(economy)
    economy.estate_securities = EstateSecurities(economy)
    economy.estate_property = EstateProperty(economy)
    economy.estate_property_sales = EstatePropertySales(economy)
    economy.estate_unlisted_sales = EstateUnlistedSales(economy)
    economy.estate_administration = EstateAdministration(economy)
    economy.legal_representation = LegalRepresentation(economy)
    economy.estate_legal_work = EstateLegalWork(economy)
    economy.legal_authority = LegalDecisionAuthority(economy)
    economy.urban = UrbanDevelopment(economy)
    economy.ballots = RecordedBallots(economy)


def bind_cross_subsystem_hooks(economy: Any) -> None:
    """Attach deterministic cross-subsystem collaborators and ledger hooks."""
    economy.firms.daily_time = economy.daily_time
    economy.firms.earned_wages = economy.earned_wages
    economy.firms.urban = economy.urban

    economy.lifecycle.earned_wages = economy.earned_wages
    economy.lifecycle.cash_estates = economy.cash_estates
    economy.lifecycle.project_rights = economy.project_rights
    economy.lifecycle.estate_cases = economy.estate_cases
    economy.lifecycle.business_control = economy.business_control
    economy.lifecycle.urban = economy.urban

    economy.legal.awards = economy.legal_awards
    economy.legal.representation = economy.legal_representation
    economy.legal.authority = economy.legal_authority
    economy.exchange.estate_securities = economy.estate_securities

    if economy.estate_cases.enabled:
        economy.ledger.cash_receipt_hook = economy.estate_cases.cash_received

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
