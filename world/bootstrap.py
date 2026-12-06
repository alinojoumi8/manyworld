"""Run lifecycle bootstrap: opening, resuming, replaying, and forking worlds.

Extracted from CLI ``run.py`` so ``hosted/``, ``server/``, and ``research/``
never import CLI code, enforcing strict package layering across the backend.
"""
from __future__ import annotations

import json
import logging
import math
import re
import shutil
import sys
from pathlib import Path
from typing import Sequence

from engine.legacy_replay import resolve_legacy_semantics_version, resolve_persisted_semantics_version
from engine.packs import DomainPack
from engine.schema import assert_source_table_schema
from engine.semantics import (
    UnsupportedEngineSemantics,
    semantics_version,
    validate_engine_semantics_version,
)
from engine.store import Store
from llm.completion_guard import CompletionGuard
from llm.gateway import Gateway
from llm.readiness import validate_llm_config
from observability import get_logger, log_event as operational_log
from run_config import load_config
from .loop import World, new_run_id

DATA_DIR = Path("data/runs")
RUN_ID_PATTERN = re.compile(r"^[A-Za-z0-9_\-]{1,64}$")
logger = get_logger("world.bootstrap")

REPLAY_INPUT_TABLES = (
    "dataset_manifests",
    "calibration_targets",
    "scenario_packs",
)
REPLAY_EXTERNAL_SOURCE_TABLES = (
    "external_agent_connections",
    "external_agent_turns",
    "external_action_submissions",
)

LIVE_ENTREPRENEURSHIP_DEFAULTS = {
    "enabled": True,
    "new_arrivals_only": False,
    "review_interval_ticks": 6,
    "minimum_ticks_after_arrival": 1,
    "minimum_age": 21,
    "minimum_risk_tolerance": 0.65,
    "minimum_opening_capital_cents": 100_000,
    "personal_reserve_cents": 100_000,
    "opening_capital_share_bps": 3_500,
    "maximum_active_competitors": 3,
    "maximum_formations_per_tick": 2,
    "sales_lookback_ticks": 30,
    "stockout_inventory_threshold": 2,
    "eligible_sectors": [
        "services", "technology", "manufacturing", "logistics",
        "healthcare", "energy", "agriculture",
    ],
    "autonomous_preseed": True,
    "preseed_pitch_delay_ticks": 1,
    "preseed_raise_cents": 250_000,
    "autonomous_mergers": True,
    "minimum_merger_age_ticks": 30,
    "maximum_merger_cash_share_bps": 4_000,
    "merger_premium_bps": 1_000,
}
LIVE_NUMERIC_GROUNDING_DEFAULTS = {
    "model_max_reserved_step": 0.05,
}
LLM_OUTPUT_BUDGET_KEYS = (
    "memory_max_tokens",
    "reporter_max_tokens",
    "newsroom_max_tokens",
    "conversation_max_tokens",
)


def _contained_run_database(value: str, data_dir: Path = DATA_DIR, *,
                            accept_explicit_path: bool = False) -> Path:
    """Resolve a run id (or contained run database path) under ``data_dir``."""
    data_root = Path(data_dir).resolve()
    raw = str(value or "")
    candidate = Path(raw)
    if accept_explicit_path and candidate.exists():
        resolved = candidate.resolve()
    else:
        if not RUN_ID_PATTERN.fullmatch(raw):
            raise ValueError(
                f"invalid run id {raw!r}: expected [A-Za-z0-9_-]{{1,64}}")
        resolved = (data_root / f"{raw}.db").resolve()
    if resolved.parent != data_root:
        raise ValueError(
            f"run target {raw!r} escapes the run data root {data_root}")
    return resolved


def activate_entrepreneurship_for_run(store: Store) -> dict:
    """Persist bounded startup entry at the next untouched decision boundary."""
    meta = store.get_meta()
    if str(meta["status"] or "") != "paused":
        raise RuntimeError("entrepreneurship activation requires a paused run")
    if meta["parent_run_id"] is not None or meta["fork_tick"] is not None:
        raise RuntimeError(
            "entrepreneurship activation requires an original run, not a replay or fork"
        )

    config = json.loads(meta["config_json"])
    existing = config.get("entrepreneurship")
    if isinstance(existing, dict) and bool(existing.get("enabled", False)):
        return dict(existing)

    completed_tick = int(meta["tick"])
    active_tick = (
        int(meta["active_tick"])
        if meta["active_tick"] is not None
        else completed_tick + 1
    )
    untouched_morning = (
        active_tick > completed_tick
        and str(meta["next_phase"] or "") == "MORNING"
    )
    activation_tick = (
        active_tick
        if untouched_morning
        else max(completed_tick, active_tick) + 1
    )
    settings = {
        **LIVE_ENTREPRENEURSHIP_DEFAULTS,
        "activation_tick": activation_tick,
    }
    config["entrepreneurship"] = settings
    store.set_meta(config_json=json.dumps(config, sort_keys=True))
    store.commit()
    return settings


def activate_numeric_grounding_for_run(store: Store) -> dict:
    """Persist numeric grounding at the next untouched decision boundary."""
    meta = store.get_meta()
    if str(meta["status"] or "") != "paused":
        raise RuntimeError("numeric grounding activation requires a paused run")
    if meta["parent_run_id"] is not None or meta["fork_tick"] is not None:
        raise RuntimeError(
            "numeric grounding activation requires an original run, not a replay or fork"
        )
    config = json.loads(meta["config_json"])
    beliefs = dict(config.get("beliefs") or {})
    try:
        maximum_step = float(beliefs.get(
            "model_max_reserved_step",
            LIVE_NUMERIC_GROUNDING_DEFAULTS["model_max_reserved_step"],
        ))
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(
            "beliefs.model_max_reserved_step must be finite and nonnegative"
        ) from exc
    if not math.isfinite(maximum_step) or maximum_step < 0:
        raise ValueError(
            "beliefs.model_max_reserved_step must be finite and nonnegative"
        )

    existing_boundary = beliefs.get("model_grounding_from_tick")
    if existing_boundary is not None:
        try:
            boundary = max(0, int(existing_boundary))
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(
                "beliefs.model_grounding_from_tick must be a nonnegative integer"
            ) from exc
        settings = {
            "model_grounding_from_tick": boundary,
            "model_max_reserved_step": maximum_step,
        }
        beliefs.update(settings)
        config["beliefs"] = beliefs
        store.set_meta(config_json=json.dumps(config, sort_keys=True))
        store.commit()
        return settings

    completed_tick = int(meta["tick"])
    active_tick = (
        int(meta["active_tick"])
        if meta["active_tick"] is not None
        else completed_tick + 1
    )
    untouched_morning = (
        active_tick > completed_tick
        and str(meta["next_phase"] or "") == "MORNING"
    )
    activation_tick = (
        active_tick
        if untouched_morning
        else max(completed_tick, active_tick) + 1
    )
    settings = {
        "model_grounding_from_tick": activation_tick,
        "model_max_reserved_step": maximum_step,
    }
    beliefs.update(settings)
    config["beliefs"] = beliefs
    store.set_meta(config_json=json.dumps(config, sort_keys=True))
    store.commit()
    return settings


async def provider_preflight(
    config: dict,
    *,
    live: bool = False,
    data_dir: Path = DATA_DIR,
) -> dict:
    report = validate_llm_config(config, raise_on_error=False)
    if not report["ready"] or not live:
        return {**report, "live_checked": False}
    evidence_path = None
    run_id = "preflight"
    if config.get("llm", {}).get("decision_policy"):
        from llm.decision_budget import typed_targets
        if typed_targets(config):
            run_id = f"preflight-{new_run_id()}"
            evidence_path = Path(data_dir) / "preflight" / f"{run_id}.db"
    store = Store(str(evidence_path) if evidence_path else ":memory:")
    gateway = None
    try:
        store.init_run_meta(run_id, int(config.get("seed", 42)), config)
        gateway = Gateway(store, config)
        result = await gateway.preflight(live=True)
        if evidence_path:
            result.update(preflight_run_id=run_id,
                          preflight_evidence_path=str(evidence_path.resolve()))
        return result
    finally:
        if gateway is not None:
            gateway.close()
        store.close()


def require_live_inference_approval(config: dict, *, approved: bool) -> None:
    """Fail closed before a command can dispatch any configured live provider."""
    from reports.acceptance import uses_paid_providers

    if uses_paid_providers(config) and not approved:
        raise SystemExit(
            "live provider run requires explicit --approve-live-inference authorization"
        )


def validate_open_oracle_campaign_source(
    store: Store, requested_config: dict, profile_path: str | Path,
) -> None:
    """Fail before dispatch if a resumed source is not the requested fixed arm."""
    from reports.oracle_campaign import validate_oracle_campaign_profile

    meta = store.get_meta()
    stored_config = json.loads(meta["config_json"])
    stored_config["engine_semantics_version"] = resolve_legacy_semantics_version(
        stored_config, default=1)
    validate_oracle_campaign_profile(stored_config, profile_path=profile_path)
    if stored_config != requested_config:
        raise ValueError(
            "stored campaign configuration differs from the requested profile")
    if (meta["parent_run_id"] is not None or meta["fork_tick"] is not None
            or str(meta["run_id"]).startswith("replay-")
            or int(meta["participant_influenced"] or 0) != 0
            or int(meta["external_agent_influenced"] or 0) != 0):
        raise ValueError(
            "Oracle campaign source must be an original observer-only run")


def _recorded_replay_inputs(source: Store) -> dict[str, list[dict]]:
    """Capture external/input rows so replay never rereads mutable manifests."""
    return {
        table: [dict(row) for row in source.query(f'SELECT * FROM "{table}" ORDER BY id')]
        for table in REPLAY_INPUT_TABLES
    }


def _restore_replay_inputs(store: Store, inputs: dict[str, list[dict]]) -> None:
    """Replace freshly loaded reference data with the source run's pinned rows."""
    store.execute("DELETE FROM calibration_targets")
    store.execute("DELETE FROM dataset_manifests")
    store.execute("DELETE FROM scenario_packs")
    for table in REPLAY_INPUT_TABLES:
        for row in inputs[table]:
            store.insert(table, **row)
    store.commit()


def _hydrate_resumed_world(world: World, meta, config: dict) -> None:
    """Restore persisted Observatory lifecycle state without reviving a task."""
    persisted = str(meta["status"] or "paused")
    world.status = "paused" if persisted == "running" else persisted
    if world.status != persisted:
        world.store.set_meta(status=world.status)
        world.store.commit()
    if world.status == "finished":
        report = Path(str(config.get("report_dir", "reports/out"))) / (
            f"run_{meta['run_id']}_t{int(meta['tick'])}.html")
        if report.exists():
            world.last_report_path = str(report)


def activate_llm_output_budgets_for_run(world: World, profile: dict) -> dict:
    """Persist a forward-only output-budget upgrade for a completed run tick."""
    stored_llm = world.config.setdefault("llm", {})
    profile_llm = profile.get("llm", {}) or {}
    stored_contract = stored_llm.get("route_contract")
    profile_contract = profile_llm.get("route_contract")
    if stored_contract != profile_contract:
        raise RuntimeError(
            "output-budget profile route contract does not match the stored run")

    budgets = {}
    for key in LLM_OUTPUT_BUDGET_KEYS:
        if key not in profile_llm or int(profile_llm[key]) <= 0:
            raise ValueError(
                f"output-budget profile requires a positive llm.{key}")
        budgets[key] = int(profile_llm[key])

    existing_activation = stored_llm.get("output_budget_activation_tick")
    existing_budgets = {key: stored_llm.get(key) for key in LLM_OUTPUT_BUDGET_KEYS}
    if existing_activation is not None:
        if existing_budgets != budgets:
            raise RuntimeError(
                "stored output-budget activation already uses different values")
        return {"activation_tick": int(existing_activation), **budgets}
    if all(existing_budgets[key] == budgets[key] for key in LLM_OUTPUT_BUDGET_KEYS):
        return {"activation_tick": 1, **budgets}
    if any(value is not None for value in existing_budgets.values()):
        raise RuntimeError(
            "stored run has unversioned output budgets; refusing a partial upgrade")

    meta = world.store.get_meta()
    if meta["active_tick"] is not None:
        raise RuntimeError(
            "output budgets can only be activated at a completed tick boundary")
    activation_tick = int(meta["tick"]) + 1
    stored_llm.update(budgets)
    stored_llm["output_budget_activation_tick"] = activation_tick
    world.store.set_meta(config_json=json.dumps(world.config, sort_keys=True))
    world.store.log_event(
        int(meta["tick"]),
        "llm_output_budget_activation",
        {"activation_tick": activation_tick, **budgets},
        phase="OPERATOR",
        importance=2.0,
    )
    world.store.commit()
    return {"activation_tick": activation_tick, **budgets}


def activate_supply_recovery_for_run(
        world: World, *, target_headcount: int) -> dict:
    """Persist a replay-safe, forward-only supply/labor recovery boundary."""
    if int(world.config.get("engine_semantics_version", 1)) < 7:
        raise ValueError("supply recovery requires engine semantics 7")
    target = max(1, int(target_headcount))
    firms = world.config.setdefault("firms", {})
    behavior = world.config.setdefault("behavior", {})
    workforce_tick = firms.get("workforce_recovery_activation_tick")
    shopping_tick = behavior.get(
        "inventory_aware_shopping_activation_tick")
    existing_target = firms.get("workforce_recovery_target_headcount")
    meta = world.store.get_meta()
    active_tick = meta["active_tick"]
    next_untouched_tick = (
        int(active_tick) + 1
        if active_tick is not None
        else int(meta["tick"]) + 1
    )

    if workforce_tick is not None or shopping_tick is not None:
        if (
            workforce_tick is None
            or shopping_tick is None
            or int(workforce_tick) != int(shopping_tick)
            or existing_target is None
        ):
            raise RuntimeError("stored supply recovery activation is incomplete")
        if int(existing_target) != target:
            raise RuntimeError(
                "supply recovery is already active with target headcount "
                f"{int(existing_target)}")
        activation_tick = int(workforce_tick)
    else:
        activation_tick = next_untouched_tick
        firms["workforce_recovery_activation_tick"] = activation_tick
        firms["workforce_recovery_target_headcount"] = target
        behavior[
            "inventory_aware_shopping_activation_tick"
        ] = activation_tick

    operational_tick_value = firms.get(
        "workforce_recovery_operational_activation_tick")
    advanced_fields = {
        "recapitalization_tick": firms.get(
            "workforce_recovery_recapitalization_tick"),
        "batch_size": firms.get("workforce_recovery_batch_size"),
        "excluded_sectors": firms.get(
            "workforce_recovery_excluded_sectors"),
        "capital_per_worker": firms.get(
            "workforce_recovery_capital_per_worker_cents"),
        "job_application_tick": behavior.get(
            "job_application_aware_activation_tick"),
    }
    if operational_tick_value is None:
        if any(value is not None for value in advanced_fields.values()):
            raise RuntimeError(
                "stored operational supply recovery activation is incomplete")
        operational_tick = max(activation_tick, next_untouched_tick)
        firms[
            "workforce_recovery_operational_activation_tick"
        ] = operational_tick
        firms[
            "workforce_recovery_recapitalization_tick"
        ] = operational_tick
        firms["workforce_recovery_batch_size"] = 4
        firms["workforce_recovery_excluded_sectors"] = [
            "health", "insurance"]
        firms[
            "workforce_recovery_capital_per_worker_cents"
        ] = max(0, int(firms.get(
            "opening_capital_per_worker_cents", 500_000)))
        behavior[
            "job_application_aware_activation_tick"
        ] = operational_tick
    else:
        operational_tick = int(operational_tick_value)
        if (
            advanced_fields["recapitalization_tick"] is None
            or int(advanced_fields["recapitalization_tick"]) != operational_tick
            or advanced_fields["batch_size"] is None
            or advanced_fields["excluded_sectors"] is None
            or advanced_fields["capital_per_worker"] is None
            or advanced_fields["job_application_tick"] is None
            or int(advanced_fields["job_application_tick"]) != operational_tick
        ):
            raise RuntimeError(
                "stored operational supply recovery activation is incomplete")

    minimum_wage_value = firms.get(
        "workforce_recovery_min_wage_cents")
    wage_floor_tick_value = firms.get(
        "workforce_recovery_wage_floor_activation_tick")
    if minimum_wage_value is None and wage_floor_tick_value is None:
        firms["workforce_recovery_min_wage_cents"] = 250_000
        firms[
            "workforce_recovery_wage_floor_activation_tick"
        ] = max(operational_tick, next_untouched_tick)
    elif minimum_wage_value is None or wage_floor_tick_value is None:
        raise RuntimeError(
            "stored workforce recovery wage floor is incomplete")
    elif int(wage_floor_tick_value) < operational_tick:
        raise RuntimeError(
            "workforce recovery wage floor predates operational activation")

    persisted_config = json.loads(meta["config_json"])
    if persisted_config != world.config:
        world.store.set_meta(
            config_json=json.dumps(world.config, sort_keys=True))
        world.store.commit()

    expired_incompatible_offers = (
        world.economy.labor.expire_incompatible_offers(
            int(meta["tick"]), phase="FINALIZE"))
    if expired_incompatible_offers:
        world.store.commit()
        world.checkpoint(
            int(meta["tick"]),
            reason="supply_recovery_currency_cleanup",
        )

    world.runtime.ctx.inventory_aware_shopping_activation_tick = (
        activation_tick)
    return {
        "activation_tick": activation_tick,
        "target_headcount": target,
        "operational_activation_tick": operational_tick,
    }


def _tighten_resume_operational_limits(
        stored_config: dict, selected_config: dict) -> dict[str, object]:
    """Apply safer runtime limits from the selected resume profile."""
    changes: dict[str, object] = {}

    stored_llm = stored_config.get("llm")
    selected_llm = selected_config.get("llm")
    if isinstance(stored_llm, dict) and isinstance(selected_llm, dict):
        for key in ("max_in_flight", "concurrency"):
            current = int(stored_llm.get(key, 0) or 0)
            selected = int(selected_llm.get(key, 0) or 0)
            if selected > 0 and (current <= 0 or selected < current):
                stored_llm[key] = selected
                changes[f"llm.{key}"] = selected

        current_deadline = float(stored_llm.get("logical_deadline_s", 0) or 0)
        selected_deadline = float(
            selected_llm.get("logical_deadline_s", 0) or 0)
        if selected_deadline > current_deadline:
            stored_llm["logical_deadline_s"] = selected_deadline
            changes["llm.logical_deadline_s"] = selected_deadline

        current_retries = int(stored_llm.get("provider_retries", 0) or 0)
        selected_retries = int(selected_llm.get("provider_retries", 0) or 0)
        if selected_retries > current_retries:
            stored_llm["provider_retries"] = selected_retries
            changes["llm.provider_retries"] = selected_retries

        stored_providers = stored_llm.get("providers")
        selected_providers = selected_llm.get("providers")
        if isinstance(stored_providers, dict) and isinstance(selected_providers, dict):
            for provider in sorted(set(stored_providers) & set(selected_providers)):
                stored_provider = stored_providers.get(provider)
                selected_provider = selected_providers.get(provider)
                if not isinstance(stored_provider, dict) or not isinstance(
                        selected_provider, dict):
                    continue
                current = int(stored_provider.get("concurrency", 0) or 0)
                selected = int(selected_provider.get("concurrency", 0) or 0)
                if selected > 0 and (current <= 0 or selected < current):
                    stored_provider["concurrency"] = selected
                    changes[f"llm.providers.{provider}.concurrency"] = selected

                current_timeout = float(
                    stored_provider.get("timeout_s", 0) or 0)
                selected_timeout = float(
                    selected_provider.get("timeout_s", 0) or 0)
                if selected_timeout > current_timeout:
                    stored_provider["timeout_s"] = selected_timeout
                    changes[
                        f"llm.providers.{provider}.timeout_s"
                    ] = selected_timeout

        stored_cohorts = stored_llm.get("citizen_model_cohorts")
        selected_cohorts = selected_llm.get("citizen_model_cohorts")
        if isinstance(stored_cohorts, list) and isinstance(selected_cohorts, list):
            selected_by_name = {
                str(cohort.get("name")): cohort
                for cohort in selected_cohorts
                if isinstance(cohort, dict) and cohort.get("name")
            }
            for stored_cohort in stored_cohorts:
                if not isinstance(stored_cohort, dict):
                    continue
                cohort_name = str(stored_cohort.get("name") or "")
                selected_cohort = selected_by_name.get(cohort_name)
                if not isinstance(selected_cohort, dict):
                    continue
                for route_name in ("primary", "fallback"):
                    stored_route = stored_cohort.get(route_name)
                    selected_route = selected_cohort.get(route_name)
                    if not isinstance(stored_route, dict) or not isinstance(
                            selected_route, dict):
                        continue
                    if (
                        stored_route.get("provider") != selected_route.get("provider")
                        or stored_route.get("model") != selected_route.get("model")
                    ):
                        continue
                    current_timeout = float(
                        stored_route.get("timeout_s", 0) or 0)
                    selected_timeout = float(
                        selected_route.get("timeout_s", 0) or 0)
                    if selected_timeout > current_timeout:
                        stored_route["timeout_s"] = selected_timeout
                        changes[
                            "llm.citizen_model_cohorts."
                            f"{cohort_name}.{route_name}.timeout_s"
                        ] = selected_timeout

    stored_guard = stored_config.setdefault("resource_guard", {})
    selected_guard = selected_config.get("resource_guard")
    if isinstance(stored_guard, dict) and isinstance(selected_guard, dict):
        if bool(selected_guard.get("enabled")) and not bool(stored_guard.get("enabled")):
            stored_guard["enabled"] = True
            changes["resource_guard.enabled"] = True

        for key in (
                "sample_interval_s",
                "max_cpu_percent",
                "max_memory_percent",
                "max_swap_percent",
                "consecutive_breaches",
        ):
            current = float(stored_guard.get(key, 0) or 0)
            selected = float(selected_guard.get(key, 0) or 0)
            if selected > 0 and (current <= 0 or selected < current):
                value: int | float = (
                    int(selected) if key == "consecutive_breaches" else selected)
                stored_guard[key] = value
                changes[f"resource_guard.{key}"] = value

        current_available = float(
            stored_guard.get("min_available_memory_gb", 0) or 0)
        selected_available = float(
            selected_guard.get("min_available_memory_gb", 0) or 0)
        if selected_available > current_available:
            stored_guard["min_available_memory_gb"] = selected_available
            changes["resource_guard.min_available_memory_gb"] = selected_available

    return changes


def _adopt_resume_local_citizenship(
        stored_config: dict, selected_config: dict) -> dict[str, object]:
    """Enable an explicitly selected local Passport UI for an older run."""
    selected_gateway = selected_config.get("external_gateway")
    if not isinstance(selected_gateway, dict):
        return {}
    selected_join = selected_gateway.get("public_join")
    if not isinstance(selected_join, dict) or not bool(
            selected_join.get("enabled", False)):
        return {}

    stored_gateway = stored_config.get("external_gateway")
    if stored_gateway is None:
        stored_gateway = {}
        stored_config["external_gateway"] = stored_gateway
    if not isinstance(stored_gateway, dict):
        return {}
    if stored_gateway.get("enabled") is False or "public_join" in stored_gateway:
        return {}

    stored_gateway["public_join"] = dict(selected_join)
    return {"external_gateway.public_join.enabled": True}


def open_run(config: dict, resume: str | None, replay: str | None, *,
             data_dir: Path = DATA_DIR,
             replay_source_dir: Path | None = None,
             new_run_id_override: str | None = None,
             activate_entrepreneurship: bool = False,
             activate_numeric_grounding: bool = False,
             allow_compatibility_fallback: bool = False,
             extra_packs: Sequence[DomainPack] = (),
             completion_guard: CompletionGuard | None = None) -> tuple[Store, World, str]:
    if replay and completion_guard is not None:
        raise ValueError("recorded replay cannot attach a live completion guard")
    from engine.storage_policy import StoragePolicy
    policy = StoragePolicy.from_mapping(config.get("storage_policy"))
    if policy is not None and not replay:
        policy.check_run(data_dir / f"{resume or 'admission'}.db")
    if replay and replay_source_dir is not None:
        source_root = Path(replay_source_dir).resolve()
        output_root = Path(data_dir).resolve()
        roots_overlap = (
            source_root == output_root
            or source_root.is_relative_to(output_root)
            or output_root.is_relative_to(source_root)
        )
        if roots_overlap:
            raise ValueError(
                "replay source and output roots must not overlap")
    else:
        source_root = Path(data_dir).resolve()
    data_dir.mkdir(parents=True, exist_ok=True)
    if resume:
        run_id = resume
        try:
            db = _contained_run_database(run_id, data_dir)
        except ValueError as exc:
            raise ValueError(f"invalid --resume target: {exc}") from None
        if not db.exists():
            sys.exit(f"run database not found: {db}")
        store = Store(str(db))
        try:
            if activate_entrepreneurship:
                activate_entrepreneurship_for_run(store)
            if activate_numeric_grounding:
                activate_numeric_grounding_for_run(store)
            meta = store.get_meta()
            stored_cfg = json.loads(meta["config_json"])
            stored_cfg["engine_semantics_version"] = resolve_persisted_semantics_version(
                stored_cfg, default=1)
        except Exception:
            store.close()
            raise
        stored_cfg.update({k: v for k, v in config.items() if k in ("speed_delay_s",)})
        if "storage_policy" in config:
            stored_cfg["storage_policy"] = config["storage_policy"]
        if "world_state" in config:
            stored_cfg["world_state"] = config["world_state"]
        tightened = _tighten_resume_operational_limits(stored_cfg, config)
        if tightened:
            operational_log(
                logger, logging.INFO, "run.resume.operational_limits_tightened",
                run_id=run_id, limits=tightened)
        local_control_plane = _adopt_resume_local_citizenship(
            stored_cfg, config)
        if local_control_plane:
            operational_log(
                logger, logging.INFO,
                "run.resume.local_citizenship_enabled",
                run_id=run_id, changes=local_control_plane)
        try:
            world = World(
                store, stored_cfg, completion_guard=completion_guard,
                extra_packs=extra_packs,
            )
            _hydrate_resumed_world(world, meta, stored_cfg)
            world.restore_prng_state()
        except BaseException:
            store.close()
            raise
        return store, world, run_id
    if replay:
        source_db = (source_root / f"{replay}.db").resolve()
        if source_db.parent != source_root:
            raise ValueError("replay source run id escapes its source root")
        if not source_db.exists():
            sys.exit(f"run database not found: {source_db}")
        source_store = Store(str(source_db), create=False, read_only=True)
        try:
            assert_source_table_schema(
                source_store.conn, REPLAY_INPUT_TABLES + REPLAY_EXTERNAL_SOURCE_TABLES,
                required_tables=REPLAY_INPUT_TABLES)
            source_meta = source_store.get_meta()
            replay_cfg = json.loads(source_meta["config_json"])
            replay_cfg["engine_semantics_version"] = resolve_persisted_semantics_version(
                replay_cfg, default=1)
            source_tick = int(source_meta["tick"])
            source_seed = int(source_meta["seed"])
            replay_inputs = _recorded_replay_inputs(source_store)
        finally:
            source_store.close()
        replay_cfg.update({k: v for k, v in config.items() if k in ("speed_delay_s",)})
        if "storage_policy" in config:
            replay_cfg["storage_policy"] = config["storage_policy"]
        if "world_state" in config:
            replay_cfg["world_state"] = config["world_state"]
        opt_in_fuzzy = bool(
            allow_compatibility_fallback
            or config.get("allow_compatibility_fallback", False)
            or (isinstance(config.get("llm"), dict)
                and config["llm"].get("allow_compatibility_fallback", False))
        )
        replay_cfg.pop("allow_compatibility_fallback", None)
        replay_llm_cfg = replay_cfg.get("llm")
        if not isinstance(replay_llm_cfg, dict):
            replay_llm_cfg = {}
            replay_cfg["llm"] = replay_llm_cfg
        replay_llm_cfg["allow_compatibility_fallback"] = opt_in_fuzzy
        replay_cfg.update({
            "seed": source_seed,
            "replay_source_path": str(source_db.resolve()),
            "replay_source_run_id": replay,
            "replay_source_tick": source_tick,
        })
        if replay_source_dir is not None:
            replay_cfg.update({
                "checkpoint_dir": str((data_dir / "checkpoints").resolve()),
                "report_dir": str((data_dir / "reports").resolve()),
            })
        run_id = f"replay-{replay}-{new_run_id()}"
        store = Store(str(data_dir / f"{run_id}.db"))
        store.init_run_meta(run_id, source_seed, replay_cfg, parent_run_id=replay, fork_tick=0)
        _restore_replay_inputs(store, replay_inputs)
        missing_manifest = object()
        recorded_manifest = replay_cfg.pop("dataset_manifest", missing_manifest)
        try:
            world = World(store, replay_cfg, replay=True, extra_packs=extra_packs)
            world.initialize()
        finally:
            if recorded_manifest is not missing_manifest:
                replay_cfg["dataset_manifest"] = recorded_manifest
        return store, world, run_id
    config = dict(config)
    config["engine_semantics_version"] = semantics_version(config, default=2)
    run_id = new_run_id_override or new_run_id()
    database = data_dir / f"{run_id}.db"
    if database.exists():
        raise FileExistsError(
            f"fresh run database already exists: {database}; use --resume")
    store = Store(str(database))
    try:
        store.init_run_meta(run_id, int(config.get("seed", 42)), config)
        world = World(
            store, config, completion_guard=completion_guard,
            extra_packs=extra_packs,
        )
        world.initialize()
        return store, world, run_id
    except BaseException:
        store.close()
        raise


def fork_run(spec: str, data_dir: Path = DATA_DIR, *, upgrade_semantics: int | None = None) -> str:
    """Fork a new run from a checkpoint (TECH-SPEC §13 what-if branching)."""
    from engine.checkpoint_formats import checkpoint_path, is_incremental

    src = Path(spec)
    if not src.exists() and "@" in spec:
        run_id, _, tick_s = spec.partition("@")
        try:
            tick = int(tick_s)
        except ValueError:
            sys.exit(f"invalid fork tick: {tick_s!r}")
        if tick < 0:
            sys.exit(f"invalid fork tick: {tick_s!r}")
        try:
            parent_db = _contained_run_database(run_id, data_dir)
        except ValueError as exc:
            sys.exit(str(exc))
        if not parent_db.exists():
            sys.exit(f"run database not found: {parent_db}")
        parent = Store(str(parent_db), read_only=True)
        try:
            parent_meta = parent.get_meta()
            if str(parent_meta["run_id"]) != run_id:
                sys.exit(
                    f"run database {parent_db} does not identify as {run_id}")
            parent_config = json.loads(parent_meta["config_json"])
            checkpoint_root = Path(
                parent_config.get("checkpoint_dir", "data/checkpoints")
            ).resolve()
            row = parent.query_one(
                "SELECT path, tick FROM checkpoints WHERE tick<=? ORDER BY tick DESC, id DESC LIMIT 1",
                (tick,))
        finally:
            parent.close()
        if not row:
            sys.exit(f"no checkpoint at or before tick {tick_s} for run {run_id}")
        try:
            checkpoint_tick = int(row["tick"])
        except (TypeError, ValueError):
            sys.exit(f"run {run_id} stores an invalid checkpoint tick")
        if checkpoint_tick < 0:
            sys.exit(f"run {run_id} stores an invalid checkpoint tick")
        # Derive the checkpoint path from the run's configured checkpoint root
        # instead of trusting the stored checkpoints.path column. A tampered
        # row must not redirect the copy at an arbitrary file.
        src = checkpoint_path(checkpoint_root, run_id, checkpoint_tick, parent_config)
        if src.parent != checkpoint_root or src.resolve() != src:
            sys.exit(f"checkpoint path escapes its checkpoint root: {src}")
        if str(row["path"]) != str(src):
            sys.exit(
                f"checkpoint record for run {run_id} disagrees with its derived path")
    if src.exists():
        if not src.is_file() or (src.suffix != ".db" and not is_incremental(src)):
            sys.exit(f"fork source must be a run checkpoint database: {src}")
        if (src.is_symlink() or src.resolve() != src.absolute()
                or src.stat().st_nlink != 1):
            sys.exit(f"fork source must be an unaliased regular file: {src}")
        src = src.resolve()
    if not src.exists():
        sys.exit(f"checkpoint not found: {src}")

    new_id = new_run_id()
    data_dir.mkdir(parents=True, exist_ok=True)
    dest = data_dir / f"{new_id}.db"
    if is_incremental(src):
        from engine.incremental_checkpoint import restore_incremental

        restore_incremental(src, dest)
    else:
        shutil.copyfile(src, dest)
    try:
        store = Store(str(dest))
    except Exception:
        dest.unlink(missing_ok=True)
        raise
    meta = store.get_meta()
    config = json.loads(meta["config_json"])
    try:
        old_semantics = resolve_persisted_semantics_version(config, default=1)
        new_semantics = (validate_engine_semantics_version(upgrade_semantics)
                         if upgrade_semantics is not None else old_semantics)
    except UnsupportedEngineSemantics as exc:
        store.close()
        dest.unlink(missing_ok=True)
        sys.exit(str(exc))
    config["engine_semantics_version"] = old_semantics
    if upgrade_semantics is not None:
        if new_semantics >= 16 and old_semantics < 16:
            store.close()
            dest.unlink(missing_ok=True)
            sys.exit("Semantics 16 requires fresh genesis; historical origins and pending arrival keys cannot be inferred during a fork upgrade")
        if new_semantics <= old_semantics:
            store.close()
            dest.unlink(missing_ok=True)
            sys.exit(f"semantic upgrade must exceed stored version {old_semantics}")
        config["engine_semantics_version"] = new_semantics
    store.set_meta(run_id=new_id, parent_run_id=meta["run_id"], fork_tick=int(meta["tick"]),
                   status="paused", config_json=json.dumps(config, sort_keys=True))
    store.log_event(int(meta["tick"]), "fork", {
        "parent_run_id": meta["run_id"], "fork_tick": int(meta["tick"]),
        "new_run_id": new_id}, phase="NIGHT_CLOSE", importance=2.0)
    if upgrade_semantics is not None:
        store.log_event(int(meta["tick"]), "semantic_upgrade", {
            "parent_run_id": meta["run_id"], "old_version": old_semantics,
            "new_version": new_semantics}, phase="NIGHT_CLOSE", importance=4.0)
    store.commit()
    store.close()
    operational_log(logger, logging.INFO, "run.fork.created",
                    parent_run_id=meta["run_id"], fork_tick=int(meta["tick"]),
                    run_id=new_id)
    print(f"[agent-economy] forked {meta['run_id']} @ t{meta['tick']} -> {new_id}")
    return new_id


async def headless(world: World, ticks: int) -> None:
    await world.run(max_ticks=ticks)


def _close_run(world, store: Store) -> None:
    """Close a real World while retaining compatibility with lightweight callers."""
    close_world = getattr(world, "close", None)
    if callable(close_world):
        close_world()
    else:
        store.close()


def _recorded_acceptance_side_effects(
        source, target_tick: int) -> tuple[dict, dict, list[dict]]:
    """Load acceptance-run effects that sit outside the deterministic world loop."""
    checkpoints: dict[int, dict] = {}
    table_exists = source.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' "
        "AND name='acceptance_checkpoints'"
    ).fetchone()
    if table_exists is not None:
        for row in source.execute(
            "SELECT scheduled_tick,question,status,prediction_id,detail "
            "FROM acceptance_checkpoints WHERE scheduled_tick<=? "
            "AND prediction_id IS NOT NULL ORDER BY scheduled_tick,question",
            (target_tick,),
        ).fetchall():
            prediction_id = int(row["prediction_id"])
            if prediction_id in checkpoints:
                raise RuntimeError(
                    "recorded acceptance checkpoints reuse prediction_id "
                    f"{prediction_id}")
            checkpoints[prediction_id] = dict(row)

    completion_events: dict[int, list[dict]] = {}
    for row in source.execute(
        "SELECT id,tick,phase,subject_type,subject_id,importance,payload_json "
        "FROM events WHERE kind='acceptance_checkpoint_completed' AND tick<=? "
        "ORDER BY id", (target_tick,),
    ).fetchall():
        try:
            payload = json.loads(row["payload_json"] or "{}")
            prediction_id = int(payload["prediction_id"])
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            raise RuntimeError(
                "recorded acceptance completion has an invalid prediction reference"
            ) from exc
        completion_events.setdefault(prediction_id, []).append({
            **dict(row), "payload": payload,
        })

    missed_events = []
    for row in source.execute(
        "SELECT id,tick,phase,subject_type,subject_id,importance,payload_json "
        "FROM events WHERE kind='acceptance_checkpoint_missed' AND tick<=? "
        "ORDER BY id", (target_tick,),
    ).fetchall():
        try:
            payload = json.loads(row["payload_json"] or "{}")
            int(payload["scheduled_tick"])
            str(payload["question"])
            str(payload["detail"])
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            raise RuntimeError(
                "recorded missed acceptance checkpoint has an invalid payload"
            ) from exc
        missed_events.append({**dict(row), "payload": payload})
    return checkpoints, completion_events, missed_events


async def replay_headless(
    world: World,
    target_tick: int,
    *,
    recorded_side_effects_fn=None,
) -> None:
    """Replay world ticks plus externally orchestrated Oracle side effects."""
    source = world.gateway.replay_conn
    if source is None:
        await headless(world, target_tick)
        return
    side_effects_loader = (
        _recorded_acceptance_side_effects
        if recorded_side_effects_fn is None
        else recorded_side_effects_fn
    )
    checkpoints, completion_events, missed_events = side_effects_loader(
        source, target_tick)
    predictions = source.execute(
        "SELECT id, asked_tick, question FROM predictions WHERE asked_tick<=? "
        "ORDER BY asked_tick, id", (target_tick,)).fetchall()
    predictions_by_tick: dict[int, list] = {}
    for prediction in predictions:
        predictions_by_tick.setdefault(
            int(prediction["asked_tick"]), []).append(prediction)
    missed_by_tick: dict[int, list[dict]] = {}
    for event in missed_events:
        missed_by_tick.setdefault(int(event["tick"]), []).append(event)

    consumed_checkpoint_ids: set[int] = set()
    consumed_completion_ids: set[int] = set()
    for action_tick in sorted(set(predictions_by_tick) | set(missed_by_tick)):
        if world.store.tick < action_tick:
            await world.run(max_ticks=action_tick - world.store.tick)
        if world.store.tick != action_tick:
            raise RuntimeError(
                f"replay paused at tick {world.store.tick} before external tick "
                f"{action_tick}")

        for prediction in predictions_by_tick.get(action_tick, []):
            source_prediction_id = int(prediction["id"])
            checkpoint = checkpoints.get(source_prediction_id)
            governed_contract = None
            acceptance = world.config.get("acceptance", {})
            if (checkpoint is not None
                    and acceptance.get("oracle_latency_source") == "scheduled_e2e_v1"):
                matching_items = [
                    item for item in acceptance.get("oracle_questions", [])
                    if int(item.get("at_tick", -1)) == int(checkpoint["scheduled_tick"])
                    and str(item.get("question", "")) == str(checkpoint["question"])
                ]
                if len(matching_items) != 1:
                    raise RuntimeError(
                        "recorded governed Oracle checkpoint has no unique schedule item")
                from reports.acceptance import _scheduled_contract

                governed_contract = _scheduled_contract(
                    acceptance, matching_items[0])
            typed_requests = source.execute(
                "SELECT payload_json FROM events WHERE tick=? AND kind='oracle_typed_request' "
                "AND json_extract(payload_json,'$.prediction_id')=?",
                (action_tick, source_prediction_id)).fetchall()
            if typed_requests:
                if len(typed_requests) != 1:
                    raise RuntimeError("recorded typed Oracle request is ambiguous")
                typed_request = json.loads(typed_requests[0]["payload_json"])
                if typed_request.get("question") != prediction["question"]:
                    raise RuntimeError("recorded typed Oracle question does not match its prediction")
                if "governed_contract" in typed_request:
                    recorded_contract = typed_request["governed_contract"]
                    if governed_contract is not None and governed_contract != recorded_contract:
                        raise RuntimeError("recorded typed Oracle contract disagrees with its schedule")
                    governed_contract = recorded_contract
            result = await world.oracle.ask(
                str(prediction["question"]),
                governed_contract=governed_contract)
            try:
                replay_prediction_id = int(result["prediction_id"])
            except (KeyError, TypeError, ValueError) as exc:
                raise RuntimeError(
                    "replayed Oracle call produced no valid prediction reference"
                ) from exc

            if checkpoint is not None:
                from reports.acceptance import _record_checkpoint

                _record_checkpoint(
                    world.store, int(checkpoint["scheduled_tick"]),
                    str(checkpoint["question"]), str(checkpoint["status"]),
                    prediction_id=replay_prediction_id, detail=checkpoint["detail"])
                consumed_checkpoint_ids.add(source_prediction_id)

            for event in completion_events.get(source_prediction_id, []):
                payload = dict(event["payload"])
                payload["prediction_id"] = replay_prediction_id
                world.store.log_event(
                    int(event["tick"]), "acceptance_checkpoint_completed", payload,
                    phase=event["phase"], subject_type=event["subject_type"],
                    subject_id=event["subject_id"],
                    importance=float(event["importance"]))
                consumed_completion_ids.add(int(event["id"]))
                world.store.commit()

        for event in missed_by_tick.get(action_tick, []):
            from reports.acceptance import _record_checkpoint

            payload = dict(event["payload"])
            _record_checkpoint(
                world.store, int(payload["scheduled_tick"]),
                str(payload["question"]), "missed", detail=str(payload["detail"]))
            world.store.log_event(
                int(event["tick"]), "acceptance_checkpoint_missed", payload,
                phase=event["phase"], subject_type=event["subject_type"],
                subject_id=event["subject_id"], importance=float(event["importance"]))
            world.store.commit()

    missing_checkpoints = sorted(set(checkpoints) - consumed_checkpoint_ids)
    missing_events = sorted(
        int(event["id"])
        for events in completion_events.values() for event in events
        if int(event["id"]) not in consumed_completion_ids)
    if missing_checkpoints or missing_events:
        raise RuntimeError(
            "recorded acceptance side effects reference missing Oracle predictions: "
            f"checkpoints={missing_checkpoints}, events={missing_events}")
    if world.store.tick < target_tick:
        await world.run(max_ticks=target_tick - world.store.tick)
    if world.store.tick != target_tick:
        raise RuntimeError(
            f"replay stopped at tick {world.store.tick} before target tick "
            f"{target_tick}")


__all__ = [
    "DATA_DIR",
    "LIVE_ENTREPRENEURSHIP_DEFAULTS",
    "LIVE_NUMERIC_GROUNDING_DEFAULTS",
    "LLM_OUTPUT_BUDGET_KEYS",
    "REPLAY_EXTERNAL_SOURCE_TABLES",
    "REPLAY_INPUT_TABLES",
    "RUN_ID_PATTERN",
    "_adopt_resume_local_citizenship",
    "_close_run",
    "_contained_run_database",
    "_hydrate_resumed_world",
    "_recorded_acceptance_side_effects",
    "_recorded_replay_inputs",
    "_restore_replay_inputs",
    "_tighten_resume_operational_limits",
    "activate_entrepreneurship_for_run",
    "activate_llm_output_budgets_for_run",
    "activate_numeric_grounding_for_run",
    "activate_supply_recovery_for_run",
    "fork_run",
    "headless",
    "load_config",
    "open_run",
    "provider_preflight",
    "replay_headless",
    "require_live_inference_approval",
    "validate_open_oracle_campaign_source",
]
