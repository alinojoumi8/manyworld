"""Standardized Manyworld Arena benchmark scenario loader."""
from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
from typing import Any

import yaml

from run_config import load_config

SCENARIOS_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCENARIOS_DIR.parents[1]
STANDARD_SCENARIOS = ("bank-run-30d", "startup-survival-90d", "pay-to-think-90d")


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = deepcopy(value)
    return merged


def compute_scenario_sha256(
    *,
    slug: str,
    version: str,
    ticks: int,
    seed: int,
    agent_profile: Mapping[str, Any],
    config: Mapping[str, Any],
) -> str:
    """Compute the deterministic canonical SHA-256 identity of an Arena scenario run."""
    canonical_payload = {
        "slug": str(slug),
        "version": str(version),
        "ticks": int(ticks),
        "seed": int(seed),
        "agent_profile": {
            "display_name": str(agent_profile.get("display_name") or ""),
            "biography": str(agent_profile.get("biography") or ""),
            "preferred_occupation": str(agent_profile.get("preferred_occupation") or ""),
        },
        "config": config,
    }
    return hashlib.sha256(
        json.dumps(canonical_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()


@dataclass(frozen=True)
class ScenarioSpec:
    """Immutable specification of one Arena benchmark track."""

    slug: str
    version: str
    title: str
    description: str
    ticks: int
    seed: int
    config: dict[str, Any]
    agent_profile: dict[str, str]
    scenario_sha256: str
    source_path: Path


def list_scenarios() -> list[ScenarioSpec]:
    """Return all built-in standardized Arena scenarios in canonical order."""
    specs: list[ScenarioSpec] = []
    for slug in STANDARD_SCENARIOS:
        path = SCENARIOS_DIR / f"{slug}.yaml"
        if path.is_file():
            specs.append(load_scenario(slug))
    return specs


def load_standard_scenario(
    slug: str,
    *,
    ticks_override: int | None = None,
    seed_override: int | None = None,
) -> ScenarioSpec:
    """Load a canonical built-in standard scenario strictly from the packaged registry."""
    normalized = str(slug).strip()
    if normalized not in STANDARD_SCENARIOS:
        known = ", ".join(STANDARD_SCENARIOS)
        raise FileNotFoundError(
            f"Unknown standard Arena scenario {slug!r}. Available scenarios: {known}"
        )
    path = (SCENARIOS_DIR / f"{normalized}.yaml").resolve()
    if not path.is_file():
        raise FileNotFoundError(f"Packaged standard scenario file missing: {path}")
    return _load_scenario_from_path(path, ticks_override=ticks_override, seed_override=seed_override)


def load_scenario(
    slug_or_path: str | Path,
    *,
    ticks_override: int | None = None,
    seed_override: int | None = None,
) -> ScenarioSpec:
    """Load a standardized scenario by slug or custom YAML path and resolve its world config."""
    text = str(slug_or_path).strip()
    if text in STANDARD_SCENARIOS:
        return load_standard_scenario(
            text, ticks_override=ticks_override, seed_override=seed_override
        )
    candidate = Path(slug_or_path)
    if candidate.is_file():
        path = candidate.resolve()
    else:
        path = (SCENARIOS_DIR / f"{text}.yaml").resolve()
        if not path.is_file():
            known = ", ".join(STANDARD_SCENARIOS)
            raise FileNotFoundError(
                f"Unknown Arena scenario {slug_or_path!r}. Available scenarios: {known}"
            )
    return _load_scenario_from_path(path, ticks_override=ticks_override, seed_override=seed_override)


def _load_scenario_from_path(
    path: Path,
    *,
    ticks_override: int | None = None,
    seed_override: int | None = None,
) -> ScenarioSpec:

    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Arena scenario file {path} must contain a YAML mapping")

    slug = str(raw.get("slug") or path.stem).strip()
    version = str(raw.get("version") or "1.0.0").strip()
    title = str(raw.get("title") or slug).strip()
    description = str(raw.get("description") or "").strip()
    ticks = int(ticks_override if ticks_override is not None else raw.get("ticks", 30))
    if ticks <= 0:
        raise ValueError(f"Scenario ticks must be positive, got {ticks}")
    seed = int(seed_override if seed_override is not None else raw.get("seed", 42))

    base_ref = str(raw.get("base_config") or "runs/world-os-external.yaml")
    base_path = Path(base_ref)
    if not base_path.is_absolute():
        base_path = (REPO_ROOT / base_path).resolve()
    base_cfg = load_config(base_path)
    raw_overrides = raw.get("config_overrides")
    overrides: dict[str, Any] = raw_overrides if isinstance(raw_overrides, dict) else {}
    config = _deep_merge(base_cfg, overrides)
    config["seed"] = seed
    config["checkpoint_every"] = 0

    raw_profile = raw.get("agent_profile")
    profile_raw: dict[str, Any] = raw_profile if isinstance(raw_profile, dict) else {}
    agent_profile = {
        "display_name": str(profile_raw.get("display_name") or "Arena Contender"),
        "biography": str(profile_raw.get("biography") or "External benchmark participant."),
        "preferred_occupation": str(profile_raw.get("preferred_occupation") or "analyst"),
    }

    scenario_sha256 = compute_scenario_sha256(
        slug=slug,
        version=version,
        ticks=ticks,
        seed=seed,
        agent_profile=agent_profile,
        config=config,
    )

    return ScenarioSpec(
        slug=slug,
        version=version,
        title=title,
        description=description,
        ticks=ticks,
        seed=seed,
        config=config,
        agent_profile=agent_profile,
        scenario_sha256=scenario_sha256,
        source_path=path,
    )
