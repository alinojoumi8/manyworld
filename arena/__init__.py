"""Manyworld Arena — standardized economic benchmarks, ordinal scoring, and `.world` verification."""
from __future__ import annotations

from .bundle import (
    ARENA_BUNDLE_FORMAT,
    ArenaBundleError,
    ArenaVerificationResult,
    export_world_bundle,
    verify_world_bundle,
)
from .runner import ArenaRunResult, run_arena
from .scenarios import STANDARD_SCENARIOS, ScenarioSpec, list_scenarios, load_scenario
from .scoring import SCORECARD_SCHEMA, rank_scorecards, score_run

__all__ = [
    "ARENA_BUNDLE_FORMAT",
    "ArenaBundleError",
    "ArenaRunResult",
    "ArenaVerificationResult",
    "SCORECARD_SCHEMA",
    "STANDARD_SCENARIOS",
    "ScenarioSpec",
    "export_world_bundle",
    "list_scenarios",
    "load_scenario",
    "rank_scorecards",
    "run_arena",
    "score_run",
    "verify_world_bundle",
]
