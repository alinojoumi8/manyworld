"""The LLM gateway: routing, governor, caching, parsing, cost accounting, replay.

No LLM output ever writes state directly (TECH-SPEC §1). This layer turns a role +
context into a validated decision envelope, meters every dollar against the run
cap, and records the full request/response so a run can be replayed for free.
"""
from __future__ import annotations

import asyncio
import heapq
import hashlib
import json
import logging
import os
import re
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Optional

from engine.semantics import semantics_version
from engine.store import ReadOnlyReplaySnapshot, load_json, open_read_only_connection
from engine.storage_policy import StoragePolicy
from .adapters import Adapter, AdapterHTTPError, AdapterResult, AdapterTimeoutError, build_adapters
from .budget import (
    ADVISORY_SELECTION_PURPOSES,
    BudgetExceeded,
    BudgetReservation,
    Governor,
    PriorityProviderGate,
    REPLAY_OPERATIONAL_PURPOSES,
)
from .completion_guard import CompletionGuard
from .readiness import ProviderConfigurationError, openrouter_route_error, validate_llm_config
from .replay_attestation import ReplayCallJournal
from .decision_config import decision_policy
from .decisions import DECISIONS_CONTRACT, canonical_json, decision_hash, response_error, validate_evaluation
from .replay_store import (
    _logical_replay_call,
    _logical_replay_digest,
    compute_replay_execution_stats,
    event_payload_identity,
    local_event_id_for_replay,
    localize_replay_event_references,
    lookup_recorded_call,
)
from .router import (
    DEFAULT_PRICING,
    LLMRequest,
    LLMResponse,
    PRIVATE_REASONING_FIELDS,
    PRIVATE_REASONING_TAGS,
    RoutePlan,
    RouteTarget,
    _canonical_noop_text,
    _has_private_reasoning_marker,
    _json_fragments,
    _parse_exact_json,
    _sanitize_json_text,
    _sanitize_json_value,
    _sanitize_private_value,
    resolve_request_priority,
    resolve_route_target,
    sanitize_provider_error,
    sanitize_provider_raw,
    sanitize_provider_text,
)
from .transport import (
    GatewayInterrupted,
    ProviderUnavailable,
    ReplayReferenceError,
    _RouteAttemptFailed,
    _RoutePlanExhausted,
    _transient_provider_error,
    finalize_provider_failure,
)
from observability import get_logger, log_event as operational_log, safe_fields


logger = get_logger("llm")


class Gateway:
    def __init__(self, store, config: dict, *, completion_guard: CompletionGuard | None = None):
        self.store = store
        self.config = config
        storage_policy = StoragePolicy.from_mapping(config.get("storage_policy"))
        if storage_policy is not None:
            storage_policy.apply(store)
        llm_cfg = config.get("llm", {})
        sampling = llm_cfg.get("research_sampling")
        if sampling is not None and (not isinstance(sampling, dict)
                or set(sampling) != {"primary", "repair", "preflight"}
                or any(type(value) not in {int, float} or not 0 <= value <= 2 for value in sampling.values())
                or sampling["preflight"] != 0):
            raise ValueError("research sampling requires explicit bounded primary, repair and zero-temperature preflight values")
        self.replay = bool(config.get("replay", False))
        # Strict exact-key replay by default; fuzzy (tick, agent_id, role, purpose)
        # compatibility fallback is strictly opt-in (--allow-fuzzy-replay).
        self.allow_compatibility_fallback = bool(
            llm_cfg.get(
                "allow_compatibility_fallback",
                config.get("allow_compatibility_fallback", False),
            )
        )
        if completion_guard is not None:
            if self.replay:
                raise ValueError("recorded replay cannot attach a live completion budget")
            completion_guard.validate_config(config)
        self._completion_guard = completion_guard
        self.readiness_report = validate_llm_config(
            config, require_secrets=not self.replay, raise_on_error=True)
        self.routes: dict[str, dict] = llm_cfg.get("routes", {})
        self.default_route = llm_cfg.get("default_route", {"provider": "scripted", "model": "scripted"})
        self.tier_routes: dict[str, dict] = llm_cfg.get("tier_routes", {}) or {}
        self.premium_routes: dict[str, dict] = llm_cfg.get("premium_routes", {}) or {}
        self.citizen_model_cohorts: tuple[dict, ...] = tuple(
            dict(cohort) for cohort in (
                llm_cfg.get("citizen_model_cohorts", []) or []))
        self._citizen_model_assignments: dict[int, dict] | None = None
        self.role_tiers: dict[str, str] = llm_cfg.get("role_tiers", {}) or {}
        self.background_flash_purposes = set(llm_cfg.get(
            "background_flash_purposes",
            ["conversation", "memory", "newsroom", "report_narrative"]))
        self.provider_configs: dict[str, dict] = llm_cfg.get("providers", {}) or {}
        self.decision_policy = decision_policy(config)
        self._typed_completion_guard = None
        self._typed_reserved_usd = 0.0
        self.pricing = {**DEFAULT_PRICING, **llm_cfg.get("pricing", {})}
        self.adapters: dict[str, Adapter] = build_adapters(llm_cfg)
        self.governor = Governor(store, config.get("budget", {}))
        self.max_in_flight = max(1, int(
            llm_cfg.get("max_in_flight", llm_cfg.get("concurrency", 8))))
        self.semaphore = asyncio.Semaphore(self.max_in_flight)
        self.global_gate = PriorityProviderGate(self.max_in_flight)
        routed_providers = {
            target.provider for target in self._all_configured_targets()
        }
        self.provider_gates = {
            provider: PriorityProviderGate(int(
                self.provider_configs.get(provider, {}).get(
                    "concurrency", self.max_in_flight)))
            for provider in self.adapters if provider in routed_providers
        }
        self.logical_deadline_s = max(
            1.0, float(llm_cfg.get("logical_deadline_s", 150.0)))
        self._live_in_flight = 0
        self._peak_live_in_flight = 0
        # Observer telemetry only: these records never enter the store,
        # replay inputs, or canonical world state.
        self._agent_activity_sequence = 0
        self._agent_activity_revision = 0
        self._agent_activity_tokens: dict[int, dict[str, Any]] = {}
        self.provider_retries = max(0, int(llm_cfg.get("provider_retries", 1)))
        raw_backoff = llm_cfg.get("rate_limit_backoff_s", [15, 30, 60, 120, 300])
        self.rate_limit_backoff_s = tuple(
            max(0.01, float(value)) for value in raw_backoff) or (15.0, 30.0, 60.0, 120.0, 300.0)
        self._rate_limits: dict[str, dict] = {}
        self._interrupt_event = asyncio.Event()
        self._active_adapter_tasks: set[asyncio.Task] = set()
        meta = store.get_meta()
        self.run_id = str(meta["run_id"]) if meta else "uninitialized"
        self.replay_conn: Optional[sqlite3.Connection] = None
        self._replay_snapshot: ReadOnlyReplaySnapshot | None = None
        self._replay_positions: dict[str, int] = {}
        self._replay_used_call_ids: set[int] = set()
        self._replay_event_id_map: dict[int, int] = {}
        self._replay_exact_key_count = 0
        self._replay_compatibility_fallback_count = 0
        replay_path = getattr(store, "path", None) if self.replay else None
        journal_directory = (
            Path(replay_path).parent
            if replay_path and str(replay_path) != ":memory:" else None)
        self._replay_consumed_calls = ReplayCallJournal(journal_directory)
        self._live_dispatch_count = 0
        # Per-tick durable-lookup shortcut: when a tick starts with zero prior
        # llm_calls rows, track keys inserted this tick so fresh calls skip
        # redundant SQLite B-tree probes while resume/duplicates stay exact.
        self._tick_durable_keys: dict[int, Optional[set[str]]] = {}
        self._world_state: Any = None
        self._system_json_cache: dict[str, str] = {}
        self._key_json_cache: dict[str, str] = {}
        if self.replay:
            source = str(config.get("replay_source_path", "")).strip()
            if not source:
                raise ProviderConfigurationError(["replay_source_path is required for exact replay"])
            if os.name == "nt":
                # Windows CPython 3.11 can retain the recorded source handle
                # after close.  Query a private SQLite backup instead so the
                # source remains immediately rotatable and archivable.
                self._replay_snapshot = ReadOnlyReplaySnapshot(
                    source, require_closed=config.get("replay_source_closed") is True)
                self.replay_conn = self._replay_snapshot.conn
            else:
                self.replay_conn = open_read_only_connection(
                    source, check_same_thread=False,
                    require_closed=config.get("replay_source_closed") is True)

    def close(self) -> None:
        """Release replay resources; safe to call repeatedly during teardown."""
        replay_conn = self.replay_conn
        self.replay_conn = None
        replay_snapshot = self._replay_snapshot
        self._replay_snapshot = None
        try:
            if replay_snapshot is not None:
                replay_snapshot.close()
            elif replay_conn is not None:
                replay_conn.close()
        finally:
            self._replay_consumed_calls.close()

    @contextmanager
    def replay_admission(self, name: str):
        """Roll back one replay operation when downstream validation pauses."""
        if not self.replay:
            yield
            return
        snapshot = {
            "positions": dict(self._replay_positions),
            "used": set(self._replay_used_call_ids),
            "event_map": dict(self._replay_event_id_map),
            "exact": self._replay_exact_key_count,
            "fallback": self._replay_compatibility_fallback_count,
            "consumed": len(self._replay_consumed_calls),
            "governor": (
                self.governor._last_call_id,
                self.governor._total_spend_usd,
                self.governor._oracle_spend_usd,
                self.governor._report_spend_usd,
                self.governor._helper_spend_usd,
                self.governor._world_spend_usd,
                self.governor._level,
            ),
        }
        try:
            with self.store.savepoint(name):
                yield
        except BaseException:
            self._replay_positions.clear()
            self._replay_positions.update(snapshot["positions"])
            self._replay_used_call_ids.clear()
            self._replay_used_call_ids.update(snapshot["used"])
            self._replay_event_id_map.clear()
            self._replay_event_id_map.update(snapshot["event_map"])
            self._replay_exact_key_count = snapshot["exact"]
            self._replay_compatibility_fallback_count = snapshot["fallback"]
            self._replay_consumed_calls.truncate(snapshot["consumed"])
            (
                self.governor._last_call_id,
                self.governor._total_spend_usd,
                self.governor._oracle_spend_usd,
                self.governor._report_spend_usd,
                self.governor._helper_spend_usd,
                self.governor._world_spend_usd,
                self.governor._level,
            ) = snapshot["governor"]
            raise

    def replay_execution_stats(self) -> dict[str, Any]:
        """Attest what this replay execution consumed without retaining its payloads in RAM."""
        return compute_replay_execution_stats(self)

    @property
    def scripted(self):
        return self.adapters["scripted"]

    # ── routing ──────────────────────────────────────────────────────────────
    def route(self, role: str, purpose: str) -> tuple[str, str]:
        if self.tier_routes:
            plan = self.route_plan(LLMRequest(role=role, purpose=purpose))
            return plan.targets[0].provider, plan.targets[0].model
        r = self.routes.get(role) or self.routes.get(purpose) or self.default_route
        return r.get("provider", "scripted"), r.get("model", "scripted")

    def route_plan(self, req: LLMRequest) -> RoutePlan:
        if req.evaluation is not None:
            if self.decision_policy is None or req.evaluation_route not in {"primary", "escalation"}:
                raise ProviderConfigurationError(["typed evaluation requires its declared policy route"])
            route = self.decision_policy.get(req.evaluation_route)
            if not isinstance(route, dict):
                raise ProviderConfigurationError(["typed escalation route is not declared"])
            target = self._route_target(route, 0)
            tier = self._assigned_model_tier(req) if self.tier_routes else "legacy"
            return RoutePlan(tier, tier, "declared typed decision " + req.evaluation_route,
                             (target,), tiered=target.provider not in {"scripted", "mock"})
        cohort = self._citizen_model_cohort(req.agent_id)
        if cohort is not None:
            assigned = (
                self._assigned_model_tier(req) if self.tier_routes else "legacy")
            targets = self._live_route_targets(
                cohort, "citizen model cohorts")
            return RoutePlan(
                assigned_tier=assigned,
                effective_tier=assigned,
                reason=(
                    f"deterministic citizen model cohort {cohort['name']}; "
                    f"agent compute plan {assigned}"),
                targets=tuple(targets[:2]),
                tiered=True,
            )
        if not self.tier_routes:
            r = self.routes.get(req.role) or self.routes.get(req.purpose) or self.default_route
            return RoutePlan(
                assigned_tier="legacy", effective_tier="legacy",
                reason="legacy role/purpose route",
                targets=(self._route_target(r, 0),), tiered=False)

        assigned = self._assigned_model_tier(req)
        effective = assigned
        reason = f"agent compute plan {assigned}"
        if assigned == "premium" and req.purpose in self.background_flash_purposes:
            effective = "flash"
            reason = f"premium agent background purpose {req.purpose} uses flash"
        route_cfg: Any
        if effective == "premium":
            route_cfg = (
                self.premium_routes.get(req.role)
                or self.premium_routes.get(req.purpose)
                or self.tier_routes.get("premium"))
            if req.role in self.premium_routes or req.purpose in self.premium_routes:
                reason += f"; premium specialization for {req.role or req.purpose}"
        else:
            route_cfg = self.tier_routes.get(effective)
        if not isinstance(route_cfg, dict):
            raise ProviderConfigurationError([
                f"no tier route configured for {effective}"])
        targets = self._live_route_targets(route_cfg, "tiered live routes")
        return RoutePlan(
            assigned_tier=assigned, effective_tier=effective,
            reason=reason, targets=tuple(targets[:2]), tiered=True)

    def _live_route_targets(self, route_cfg: dict, label: str) -> list[RouteTarget]:
        targets = [self._route_target(route_cfg.get("primary", route_cfg), 0)]
        fallback_cfg = route_cfg.get("fallback")
        if isinstance(fallback_cfg, dict):
            fallback = self._route_target(fallback_cfg, 1)
            if (fallback.provider, fallback.model) != (
                    targets[0].provider, targets[0].model):
                targets.append(fallback)
        if any(target.provider in {"scripted", "mock"} for target in targets):
            raise ProviderConfigurationError([
                f"{label} cannot use scripted or mock providers"])
        return targets

    def _assigned_model_tier(self, req: LLMRequest) -> str:
        value: object = self.role_tiers.get(req.role, "flash")
        if req.agent_id is not None:
            value = self.store.scalar(
                "SELECT model_tier FROM agents WHERE id=?", (req.agent_id,),
                default=value)
        tier = str(value or "local").lower().strip()
        if tier == "strong":
            tier = "premium"
        elif tier == "citizen":
            tier = "local"
        return tier if tier in {"local", "flash", "premium"} else "local"

    def _citizen_model_assignment_map(self) -> dict[int, dict]:
        if self._citizen_model_assignments is not None:
            return self._citizen_model_assignments
        required = sum(int(cohort["count"])
                       for cohort in self.citizen_model_cohorts)
        if required <= 0:
            self._citizen_model_assignments = {}
            return self._citizen_model_assignments
        rows = self.store.query(
            "SELECT id FROM agents WHERE kind='citizen' ORDER BY id LIMIT ?",
            (required,),
        )
        if len(rows) < required:
            # Gateway construction precedes genesis. Do not freeze a partial
            # assignment if a route is inspected before all citizens exist.
            return {}
        assignments: dict[int, dict] = {}
        offset = 0
        for cohort in self.citizen_model_cohorts:
            count = int(cohort["count"])
            for row in rows[offset:offset + count]:
                assignments[int(row["id"])] = cohort
            offset += count
        self._citizen_model_assignments = assignments
        return assignments

    def _citizen_model_cohort(self, agent_id: int | None) -> dict | None:
        if agent_id is None or not self.citizen_model_cohorts:
            return None
        return self._citizen_model_assignment_map().get(int(agent_id))

    def citizen_model_assignment_status(self) -> list[dict[str, Any]]:
        assignments = self._citizen_model_assignment_map()
        status: list[dict[str, Any]] = []
        for cohort in self.citizen_model_cohorts:
            name = str(cohort["name"])
            primary = self._route_target(cohort["primary"], 0)
            agent_ids = sorted(
                agent_id for agent_id, assigned in assignments.items()
                if str(assigned["name"]) == name)
            status.append({
                "name": name,
                "configured_count": int(cohort["count"]),
                "assigned_count": len(agent_ids),
                "agent_ids": agent_ids,
                "provider": primary.provider,
                "model": primary.model,
            })
        return status

    def _route_target(self, route: Any, route_index: int) -> RouteTarget:
        return resolve_route_target(route, route_index, self.provider_configs)

    @staticmethod
    def _request_priority(req: LLMRequest) -> int:
        return resolve_request_priority(req)

    def _all_configured_targets(self) -> tuple[RouteTarget, ...]:
        route_configs: list[Any] = [self.default_route, *self.routes.values()]
        if self.decision_policy is not None:
            route_configs.extend(self.decision_policy[key] for key in ("primary", "escalation")
                                 if self.decision_policy.get(key) is not None)
        for group in (self.tier_routes, self.premium_routes):
            for route in group.values():
                if isinstance(route, dict) and (
                        "primary" in route or "fallback" in route):
                    if route.get("primary") is not None:
                        route_configs.append(route["primary"])
                    if route.get("fallback") is not None:
                        route_configs.append(route["fallback"])
                else:
                    route_configs.append(route)
        for cohort in self.citizen_model_cohorts:
            route_configs.append(cohort["primary"])
            if cohort.get("fallback") is not None:
                route_configs.append(cohort["fallback"])
        targets: list[RouteTarget] = []
        seen: set[tuple[str, str]] = set()
        for route in route_configs:
            if not isinstance(route, dict):
                continue
            target = self._route_target(route, 0)
            pair = (target.provider, target.model)
            if pair not in seen:
                seen.add(pair)
                targets.append(target)
        return tuple(targets)

    def readiness(self) -> dict:
        return self.readiness_report

    def interrupt_pending(self) -> None:
        self._interrupt_event.set()
        for task in tuple(self._active_adapter_tasks):
            task.cancel()

    def clear_interrupt(self) -> None:
        self._interrupt_event.clear()

    def rate_limit_status(self) -> Optional[dict]:
        active = []
        now = time.time()
        for state in self._rate_limits.values():
            remaining = max(0.0, float(state["retry_at_epoch"]) - now)
            if remaining > 0:
                active.append({**state, "cooldown_remaining_s": round(remaining, 3)})
        if not active:
            return None
        return max(active, key=lambda item: item["retry_at_epoch"])

    async def _wait_for_provider(self, provider: str) -> None:
        state = self._rate_limits.get(provider)
        if not state:
            return
        remaining = float(state["retry_at_epoch"]) - time.time()
        if remaining <= 0:
            return
        try:
            await asyncio.wait_for(self._interrupt_event.wait(), timeout=remaining)
        except asyncio.TimeoutError:
            return
        raise GatewayInterrupted(f"operator interrupted {provider} rate-limit cooldown")

    def _record_rate_limit(self, provider: str, model: str, req: LLMRequest,
                           exc: AdapterHTTPError) -> dict:
        previous = self._rate_limits.get(provider)
        attempt = int(previous["attempts"]) + 1 if previous else 1
        fallback = self.rate_limit_backoff_s[
            min(attempt - 1, len(self.rate_limit_backoff_s) - 1)]
        delay = float(exc.retry_after_s) if exc.retry_after_s is not None else fallback
        retry_at_epoch = max(
            float(previous["retry_at_epoch"]) if previous else 0.0,
            time.time() + max(0.01, delay))
        state = {
            "provider": provider,
            "model": model,
            "attempts": attempt,
            "cooldown_s": round(max(0.01, delay), 3),
            "retry_at_epoch": retry_at_epoch,
            "next_retry_at": datetime.fromtimestamp(
                retry_at_epoch, timezone.utc).isoformat(),
            "status_code": exc.status_code,
            "detail": sanitize_provider_error(exc.detail),
        }
        self._rate_limits[provider] = state
        operational_log(
            logger, logging.WARNING, "llm.rate_limit.waiting",
            run_id=self.run_id, provider=provider, model=model,
            role=req.role, purpose=req.purpose, agent_id=req.agent_id,
            tick=req.tick, attempts=attempt, cooldown_s=state["cooldown_s"],
            next_retry_at=state["next_retry_at"])
        return state

    def _clear_rate_limit(self, provider: str, model: str, req: LLMRequest) -> None:
        state = self._rate_limits.pop(provider, None)
        if state:
            operational_log(
                logger, logging.INFO, "llm.rate_limit.recovered",
                run_id=self.run_id, provider=provider, model=model,
                role=req.role, purpose=req.purpose, agent_id=req.agent_id,
                tick=req.tick, attempts=state["attempts"])

    def _sampling_temperature(self, stage: str, default: float) -> float:
        sampling = self.config.get("llm", {}).get("research_sampling")
        return float(sampling[stage]) if sampling is not None else default

    async def _dispatch_completion(self, provider: str, adapter: Adapter, model: str,
                                   messages: list[dict], **kwargs: Any) -> AdapterResult:
        """Guard every physical completion, including preflight and repairs."""
        if provider not in ("scripted", "mock"):
            route_error = openrouter_route_error(self.provider_configs.get(provider, {}), model)
            if route_error:
                raise ProviderConfigurationError([route_error])
        guard = self._completion_guard
        if (guard is None and self.decision_policy and not self.replay
                and (kwargs.get("context") or {}).get("_evaluation") is not None
                and provider not in {"scripted", "mock"}):
            if self._typed_completion_guard is None:
                from .decision_budget import open_run_budget
                self._typed_completion_guard = open_run_budget(self.store, self.config, self.pricing)
            guard = self._typed_completion_guard
        if guard is None:
            return await adapter.complete(model, messages, **kwargs)
        # Detect accidental in-process routing/config edits before transport.
        guard.validate_config(self.config)
        if provider in {"scripted", "mock"}:
            return await adapter.complete(model, messages, **kwargs)
        return await guard.complete(provider, adapter, model, messages, **kwargs)

    async def preflight(self, *, live: bool = False, strict_contract: bool = False) -> dict:
        """Return config readiness and optionally authenticate/list routed models."""
        report = validate_llm_config(
            self.config, require_secrets=not self.replay, raise_on_error=False)
        if not live or not report["ready"] or (self.replay and self.decision_policy is not None):
            operational_log(logger, logging.INFO if report["ready"] else logging.WARNING,
                            "llm.preflight.completed", run_id=self.run_id,
                            live_requested=live, ready=report["ready"],
                            live_checked=False, errors=report.get("errors", []))
            return {**report, "live_checked": False}

        checks = []
        for target in self._all_configured_targets():
            provider = target.provider
            model = target.model
            adapter = self.adapters[provider]
            try:
                if getattr(adapter, "name", None) in {"openrouter_decisions", "typesafe_decisions"}:
                    route = next(key for key in ("primary", "escalation")
                                 if (self.decision_policy.get(key) or {}).get("provider") == provider
                                 and (self.decision_policy.get(key) or {}).get("model") == model)
                    smoke = await self.evaluate(LLMRequest(
                        role="preflight", purpose="preflight", tick=self.store.tick,
                        max_tokens=256), {
                            "state": {"expected": "pass"}, "questions": {"check": {
                                "type": "choice", "instructions": "Select the value of expected.",
                                "criteria": {"pass": "expected is pass", "fail": "expected is fail"}}}},
                        route=route)
                    valid = smoke.parsed["answers"]["check"]["choice"] == "pass"
                    checks.append({"provider": provider, "model": model, "ok": valid,
                                   "contract_ok": valid, "live": True, "capability": "decisions",
                                   "resolved_model": smoke.parsed["model"],
                                   "smoke_in_tokens": smoke.in_tokens, "smoke_out_tokens": smoke.out_tokens,
                                   "smoke_cost_usd": smoke.cost_usd})
                    continue
                health = sanitize_provider_raw(
                    safe_fields(await adapter.healthcheck(model)))
                if health.get("model_available") is False:
                    result = {
                        **health,
                        "provider": provider, "model": model,
                        "ok": False,
                        "contract_ok": False,
                        "reason": "model_not_in_catalog",
                    }
                    checks.append(result)
                    operational_log(
                        logger, logging.ERROR, "llm.preflight.model_unavailable",
                        run_id=self.run_id, provider=provider, model=model,
                        models_returned=health.get("models_returned", 0),
                        suggested_models=health.get("suggested_models", []),
                    )
                    continue
                provider_config = (
                    self.config.get("llm", {})
                    .get("providers", {})
                    .get(provider, {})
                )
                preflight_max_tokens = max(
                    256,
                    int(provider_config.get("preflight_max_tokens", 256)),
                )
                smoke_result = await asyncio.wait_for(
                    self._dispatch_completion(
                        provider, adapter, model,
                        [{"role": "system", "content": (
                            "Return only valid JSON with keys ok and provider.")},
                         {"role": "user", "content": (
                            "Return {\"ok\":true,\"provider\":\"live\"} now.")}],
                        purpose="preflight", context={"preflight": True},
                        max_tokens=preflight_max_tokens, temperature=self._sampling_temperature("preflight", 0.0),
                        cache_key=f"{self.run_id}:preflight:{provider}"),
                    timeout=target.timeout_s,
                )
                smoke_text = _sanitize_json_text(
                    smoke_result.text, preserve_root_reasoning=True)
                smoke_json, smoke_ok = self._parse(smoke_text)
                contract_ok = bool(smoke_ok and isinstance(smoke_json, dict))
                if strict_contract:
                    contract_ok = bool(contract_ok and smoke_json.get("ok") is True
                                       and smoke_json.get("provider") == "live")
                result = {
                    **health, "provider": provider, "model": model,
                    "ok": bool(health.get("ok", False) and contract_ok),
                    "contract_ok": contract_ok,
                    "smoke_max_tokens": preflight_max_tokens,
                    "smoke_in_tokens": int(smoke_result.in_tokens),
                    "smoke_out_tokens": int(smoke_result.out_tokens),
                }
                checks.append(result)
                operational_log(logger, logging.INFO, "llm.preflight.provider_completed",
                                run_id=self.run_id, provider=provider, model=model,
                                ok=result.get("ok", False))
            except BudgetExceeded:
                raise
            except Exception as exc:
                provider_error = sanitize_provider_error(exc)
                checks.append({"provider": provider, "model": model, "ok": False,
                               "live": True, "error": provider_error})
                operational_log(logger, logging.ERROR, "llm.preflight.provider_failed",
                                run_id=self.run_id, provider=provider, model=model,
                                error_type=type(exc).__name__, error=provider_error)
        live_ready = all(c["ok"] for c in checks)
        operational_log(logger, logging.INFO if live_ready else logging.ERROR,
                        "llm.preflight.completed", run_id=self.run_id,
                        live_requested=True, ready=report["ready"],
                        live_checked=True, live_ready=live_ready,
                        providers_checked=len(checks))
        return {**report, "live_checked": True,
                "live_ready": live_ready, "checks": checks}

    async def evaluate(self, req: LLMRequest, evaluation: dict, *, route: str = "primary") -> LLMResponse:
        """Typed capability with strict replay and the ordinary accounted dispatch."""
        payload = validate_evaluation(evaluation, legacy_score_rubric=self.replay)
        typed = replace(req, evaluation=payload, evaluation_route=route,
                        context={**req.context, "_evaluation": payload})
        target = self.route_plan(typed).targets[0]
        adapter = self.adapters[target.provider]

        def validate(value):
            expected = getattr(adapter, "expected_models", ())
            error = response_error(value, payload, expected_models=expected,
                                   expected_provider=getattr(adapter, "expected_provider", None))
            if error:
                return error
            # Bind the upstream revision across restarts, not just one process.
            # Read request_json through Store so compressed BLOB payloads decode
            # transparently instead of failing SQL json_extract.
            if target.provider not in {"scripted", "mock"}:
                for row in self.store.query(
                        "SELECT request_json, response_json FROM llm_calls "
                        "WHERE provider=? AND model=? ORDER BY id",
                        (target.provider, target.model)):
                    request_doc = load_json(row["request_json"], None)
                    if not (isinstance(request_doc, dict)
                            and request_doc.get("contract") == DECISIONS_CONTRACT):
                        continue
                    recorded = json.loads(row["response_json"] or "{}")
                    previous, valid = self._parse(recorded.get("text", ""))
                    if valid and previous.get("model") != value["model"]:
                        return "resolved evaluation model changed during the run"
                    break
            return None

        typed_reservation: Optional[BudgetReservation] = None
        already_recorded = self.store.query_one("SELECT id FROM llm_calls WHERE cache_key=? LIMIT 1",
            (self._cache_key(typed, target.provider, target.model),))
        if not self.replay and already_recorded is None:
            reservation = self._estimate_cost(typed, self.pricing.get(target.model, {}))
            reservation *= max(1, self.provider_retries + 1)
            if reservation > 0.0 or req.purpose in ADVISORY_SELECTION_PURPOSES:
                typed_reservation = self.governor.reserve_cost(reservation, req.purpose)
        try:
            return await self.complete(
                typed, parsed_validator=validate, _budget_reservation=typed_reservation
            )
        finally:
            self.governor.release_reservation(typed_reservation)

    # ── main entry ───────────────────────────────────────────────────────────
    async def complete(
            self, req: LLMRequest, *, schema_hint: str = "",
            parsed_transform: Optional[Callable[[Any], Any]] = None,
            parsed_validator: Optional[Callable[[Any], Optional[str]]] = None,
            _budget_reservation: Optional[BudgetReservation] = None,
            ) -> LLMResponse:
        plan = self.route_plan(req)
        selected_target = plan.targets[0]
        provider, model = selected_target.provider, selected_target.model
        strict_contract = self.config.get("llm", {}).get("response_contract") == "required-json-v2"
        if strict_contract and req.evaluation is None:
            floor = max(self.config.get("llm", {}).get("providers", {}).get(
                target.provider, {}).get("minimum_output_tokens", 0) for target in plan.targets)
            req = replace(req, max_tokens=max(req.max_tokens, floor))
            if schema_hint:
                req = replace(req, system=req.system + "\nReturn only a complete JSON object matching "
                    "this response contract. Keep prose concise; do not use Markdown fences.\n" + schema_hint)
        adapter = self.adapters.get(provider)
        if adapter is None:
            operational_log(logger, logging.ERROR, "llm.route.unavailable",
                            run_id=self.run_id, provider=provider, model=model,
                            role=req.role, purpose=req.purpose, tick=req.tick)
            raise ProviderConfigurationError([f"routed provider '{provider}' is unavailable"])
        cache_key = self._cache_key(req, provider, model)
        # Share provider KV-cache routing buckets across citizens of the same
        # run, role, and purpose instead of sharding by agent_id.
        provider_cache_key = f"{self.run_id}:{req.role}:{req.purpose}"
        attempt_ids: list[int] = []
        logical_deadline = time.monotonic() + self.logical_deadline_s
        operational_log(logger, logging.DEBUG, "llm.request.started",
                        run_id=self.run_id, provider=provider, model=model,
                        role=req.role, purpose=req.purpose, agent_id=req.agent_id,
                        tick=req.tick, replay=self.replay,
                        assigned_tier=plan.assigned_tier,
                        effective_tier=plan.effective_tier,
                        route_reason=plan.reason)

        if self.replay:
            replayed = self._replay_lookup(
                cache_key, req, schema_hint, parsed_transform, parsed_validator,
                alternate_keys=tuple(
                    self._cache_key(req, target.provider, target.model)
                    for target in plan.targets[1:]),
                allowed_models=tuple(target.model for target in plan.targets))
            if replayed is not None:
                response, source_row = replayed
                response.call_id = self._log_replay_call(req, cache_key, source_row)
                operational_log(logger, logging.DEBUG, "llm.replay.hit",
                                run_id=self.run_id, model=model, role=req.role,
                                purpose=req.purpose, agent_id=req.agent_id, tick=req.tick)
                if (plan.tiered or req.evaluation is not None or strict_contract) and not response.ok:
                    raise ProviderUnavailable(
                        "replay", response.model, req.purpose,
                        "recorded live response failed its JSON contract", attempts=0)
                return response
            operational_log(logger, logging.ERROR, "llm.replay.missing",
                            run_id=self.run_id, model=model, role=req.role,
                            purpose=req.purpose, agent_id=req.agent_id, tick=req.tick)
            raise ProviderUnavailable(
                "replay", model, req.purpose,
                f"stored response missing for cache key {cache_key}", attempts=0)

        resumed = None
        tick_key = int(req.tick)
        tick_seen = self._tick_durable_keys.get(tick_key)
        if tick_seen is None and tick_key not in self._tick_durable_keys:
            has_prior = self.store.query_one(
                "SELECT 1 FROM llm_calls WHERE tick=? LIMIT 1", (tick_key,)
            ) is not None
            tick_seen = None if has_prior else set()
            if len(self._tick_durable_keys) >= 16:
                self._tick_durable_keys.clear()
            self._tick_durable_keys[tick_key] = tick_seen
        for durable_target in plan.targets:
            durable_key = (
                cache_key
                if durable_target.provider == provider and durable_target.model == model
                else self._cache_key(req, durable_target.provider, durable_target.model)
            )
            if tick_seen is not None and durable_key not in tick_seen:
                continue
            resumed = self._durable_lookup(
                durable_key, schema_hint, parsed_validator)
            if resumed is not None:
                break
        if resumed is not None:
            if (plan.tiered or req.evaluation is not None or strict_contract) and not resumed.ok:
                # Mirror the replay branch: a stored live completion that failed
                # its contract must pause the tiered run again, not resume as a
                # silent no-op decision.
                raise ProviderUnavailable(
                    "resume", resumed.model, req.purpose,
                    "stored live response failed its JSON contract", attempts=0)
            if parsed_transform is not None:
                resumed.parsed = parsed_transform(resumed.parsed)
            operational_log(
                logger, logging.DEBUG, "llm.resume.hit",
                run_id=self.run_id, provider=resumed.provider, model=resumed.model,
                role=req.role, purpose=req.purpose, agent_id=req.agent_id,
                tick=req.tick)
            return resumed

        # Atomic pre-flight cost reservation eliminates concurrent in-flight overshoot.
        pricing = self.pricing.get(model, {"in": 0, "out": 0, "cache": 0})
        est_cost = max(
            self._estimate_cost(
                req, self.pricing.get(
                    target.model, {"in": 0, "out": 0, "cache": 0}))
            for target in plan.targets)
        budget_reservations: list[BudgetReservation] = []
        if _budget_reservation is not None:
            budget_reservations.append(_budget_reservation)
        elif est_cost > 0 or req.purpose in ADVISORY_SELECTION_PURPOSES:
            try:
                initial_res = self.governor.reserve_cost(est_cost, req.purpose)
                if initial_res is not None:
                    budget_reservations.append(initial_res)
            except BudgetExceeded:
                operational_log(logger, logging.WARNING, "llm.budget.rejected",
                                run_id=self.run_id, model=model, purpose=req.purpose,
                                tick=req.tick, estimated_cost_usd=est_cost,
                                spend_usd=self.governor.total_spend(),
                                reserved_usd=self.governor.reserved_spend(),
                                cap_usd=self.governor.cap_usd)
                raise

        def reserve_followup(
            spent_so_far: float,
            next_req: LLMRequest,
            next_pricing: dict,
            *,
            min_next_est: float = 0.0,
        ) -> None:
            next_est = max(
                self._estimate_cost(next_req, next_pricing) / 2.0,
                max(0.0, float(min_next_est)),
            )
            if next_est <= 0.0:
                return
            currently_reserved = sum(
                res.amount_usd for res in budget_reservations if not res.settled
            )
            extra_needed = (float(spent_so_far) + next_est) - currently_reserved
            if extra_needed > 1e-12:
                extra = self.governor.reserve_cost(extra_needed, req.purpose)
                if extra is not None:
                    budget_reservations.append(extra)

        started = datetime.now(timezone.utc)
        try:
            try:
                if plan.tiered:
                    result, attempts, selected_target, attempt_ids = await self._call_route_plan(
                        plan, req, req.messages(), self._sampling_temperature("primary", req.temperature),
                        provider_cache_key, logical_deadline)
                    provider, model = selected_target.provider, selected_target.model
                    adapter = self.adapters[provider]
                    cache_key = self._cache_key(req, provider, model)
                    pricing = self.pricing.get(
                        model, {"in": 0, "out": 0, "cache": 0})
                else:
                    result, attempts = await self._call_adapter(
                        provider, adapter, model, req, req.messages(), self._sampling_temperature("primary", req.temperature),
                        provider_cache_key)
            except (GatewayInterrupted, BudgetExceeded):
                raise
            except _RoutePlanExhausted as exhausted:
                attempt_ids = exhausted.attempt_ids
                exc = exhausted.error
                latency_ms = int((datetime.now(timezone.utc) - started).total_seconds() * 1000)
                failure = finalize_provider_failure(
                    self.store, self.run_id, req,
                    provider=provider, model=model,
                    message=f"{type(exc).__name__}: {exc}",
                    latency_ms=latency_ms, attempts=max(1, len(attempt_ids)),
                    log_event_name="llm.request.failed", error_type=type(exc).__name__,
                )
                raise failure from None
            except Exception as exc:
                latency_ms = int((datetime.now(timezone.utc) - started).total_seconds() * 1000)
                failure = finalize_provider_failure(
                    self.store, self.run_id, req,
                    provider=provider, model=model,
                    message=f"{type(exc).__name__}: {exc}",
                    latency_ms=latency_ms, attempts=self.provider_retries + 1,
                    log_event_name="llm.request.failed", error_type=type(exc).__name__,
                )
                raise failure from None
            latency_ms = int((datetime.now(timezone.utc) - started).total_seconds() * 1000)
            cost_override: float | None = result.reported_cost_usd if req.evaluation is not None else None

            if req.evaluation is not None and getattr(adapter, "name", None) not in {"openrouter_decisions", "typesafe_decisions"}:
                answer, valid = self._parse(result.text)
                result.text = canonical_json({
                    "answers": answer.get("answers") if valid and isinstance(answer, dict) else None,
                    "model": str(result.raw.get("model") or model),
                    "usage": {"input_tokens": result.in_tokens, "output_tokens": result.out_tokens},
                })
                result.raw["cost_basis"] = "provider_reported" if cost_override is not None else "declared_tariff"

            raw_text = result.text or ""
            if not (
                provider == "scripted"
                and result.raw == {"scripted": True}
                and "<" not in raw_text
                and "think" not in raw_text.lower()
                and "reasoning_" not in raw_text.lower()
                and "sk-" not in raw_text
            ):
                result.text = _sanitize_json_text(
                    raw_text, preserve_root_reasoning=True)
            parsed, ok = self._parse(result.text)
            if ok and schema_hint:
                ok = self._matches_schema(parsed, schema_hint)
            validation_error = (
                self._parsed_validation_error(parsed, parsed_validator) if ok else None)
            if validation_error is not None:
                ok = False
            if not ok and plan.tiered and attempt_ids:
                self._mark_attempt_invalid(
                    attempt_ids[-1], validation_error or "invalid JSON contract")
            if not ok and provider not in ("scripted", "mock") and req.evaluation is None:
                operational_log(logger, logging.WARNING, "llm.repair.started",
                                run_id=self.run_id, provider=provider, model=model,
                                role=req.role, purpose=req.purpose, agent_id=req.agent_id,
                                tick=req.tick)
                initial_result = result
                repair = LLMRequest(
                    role=req.role, purpose=req.purpose, system=req.system,
                    user=(req.user
                          + "\n\nYour previous reply did not match the required JSON contract. "
                            "Reply ONLY with the JSON object."
                          + (f" Required shape: {schema_hint}" if schema_hint else "")
                          + (f" Contract error: {validation_error}"
                             if validation_error else "")),
                    context=req.context, agent_id=req.agent_id, tick=req.tick,
                    max_tokens=req.max_tokens, temperature=0.2)

                def persist_initial_completion(reason: str) -> None:
                    """Meter the billable first completion even if repair cannot finish."""
                    partial = AdapterResult(
                        text=(initial_result.text if plan.tiered else _canonical_noop_text()),
                        in_tokens=initial_result.in_tokens,
                        out_tokens=initial_result.out_tokens,
                        cached_in_tokens=initial_result.cached_in_tokens,
                        raw={
                            "provider_calls": 1,
                            "initial": initial_result.raw,
                            "repair_failed": reason[:120],
                        },
                    )
                    cached_p, cost_p = self._price(
                        model, partial.in_tokens, partial.out_tokens,
                        partial.cached_in_tokens, pricing)
                    partial_latency_ms = int(
                        (datetime.now(timezone.utc) - started).total_seconds() * 1000)
                    partial_call_id = self._log_call(
                        req, provider, model, cache_key, partial, cost_p, cached_p,
                        partial_latency_ms, reservations=budget_reservations)
                    self._link_attempts(partial_call_id, attempt_ids)

                try:
                    _, initial_cost = self._price(
                        model, initial_result.in_tokens, initial_result.out_tokens,
                        initial_result.cached_in_tokens, pricing)
                    reserve_followup(
                        initial_cost, repair, pricing, min_next_est=initial_cost)
                    if plan.tiered:
                        (repaired_result, repair_attempts, _repair_target,
                         repair_attempt_ids) = await self._call_route_plan(
                            plan, repair, repair.messages(), self._sampling_temperature("repair", 0.2),
                            provider_cache_key, logical_deadline,
                            targets=(selected_target,))
                        attempt_ids.extend(repair_attempt_ids)
                    else:
                        repaired_result, repair_attempts = await self._call_adapter(
                            provider, adapter, model, repair, repair.messages(), self._sampling_temperature("repair", 0.2),
                            provider_cache_key)
                    repaired_result.text = _sanitize_json_text(
                        repaired_result.text, preserve_root_reasoning=True)
                    attempts += repair_attempts
                except (GatewayInterrupted, BudgetExceeded) as exc:
                    persist_initial_completion(type(exc).__name__)
                    raise
                except asyncio.CancelledError:
                    persist_initial_completion("CancelledError")
                    raise
                except Exception as exc:
                    if isinstance(exc, _RoutePlanExhausted):
                        attempt_ids.extend(exc.attempt_ids)
                        exc = exc.error
                    persist_initial_completion(type(exc).__name__)
                    latency_ms = int((datetime.now(timezone.utc) - started).total_seconds() * 1000)
                    failure = finalize_provider_failure(
                        self.store, self.run_id, req,
                        provider=provider, model=model,
                        message=f"repair {type(exc).__name__}: {exc}",
                        latency_ms=latency_ms, attempts=attempts + self.provider_retries + 1,
                        log_event_name="llm.repair.failed", error_type=type(exc).__name__,
                    )
                    raise failure from None
                result = AdapterResult(
                    text=repaired_result.text,
                    in_tokens=initial_result.in_tokens + repaired_result.in_tokens,
                    out_tokens=initial_result.out_tokens + repaired_result.out_tokens,
                    cached_in_tokens=(initial_result.cached_in_tokens
                                      + repaired_result.cached_in_tokens),
                    raw={"provider_calls": 2, "repair": {
                        "initial": initial_result.raw, "final": repaired_result.raw}},
                )
                parsed, ok = self._parse(result.text)
                if ok and schema_hint:
                    ok = self._matches_schema(parsed, schema_hint)
                validation_error = (
                    self._parsed_validation_error(parsed, parsed_validator)
                    if ok else None)
                if validation_error is not None:
                    ok = False
                if not ok and plan.tiered and attempt_ids:
                    self._mark_attempt_invalid(
                        attempt_ids[-1], validation_error or "invalid JSON contract")
                operational_log(logger, logging.INFO, "llm.repair.completed",
                                run_id=self.run_id, provider=provider, model=model,
                                role=req.role, purpose=req.purpose, agent_id=req.agent_id,
                                tick=req.tick, valid=ok)
            if (not ok and plan.tiered and selected_target.route_index == 0
                    and len(plan.targets) > 1):
                failed_result = result
                failed_provider, failed_model = provider, model
                failed_pricing = pricing
                failed_cached, failed_cost = self._price(
                    failed_model, failed_result.in_tokens, failed_result.out_tokens,
                    failed_result.cached_in_tokens, failed_pricing)
                fallback_target = plan.targets[1]
                operational_log(
                    logger, logging.WARNING, "llm.contract.fallback_started",
                    run_id=self.run_id, provider=failed_provider, model=failed_model,
                    fallback_provider=fallback_target.provider,
                    fallback_model=fallback_target.model, role=req.role,
                    purpose=req.purpose, agent_id=req.agent_id, tick=req.tick)
                try:
                    fallback_pricing = self.pricing.get(
                        fallback_target.model, {"in": 0, "out": 0, "cache": 0})
                    reserve_followup(failed_cost, req, fallback_pricing)
                    (fallback_result, fallback_attempts, selected_target,
                     fallback_attempt_ids) = await self._call_route_plan(
                        plan, req, req.messages(), self._sampling_temperature("primary", req.temperature),
                        provider_cache_key, logical_deadline,
                        targets=(fallback_target,))
                    attempt_ids.extend(fallback_attempt_ids)
                    attempts += fallback_attempts
                except GatewayInterrupted:
                    raise
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    if isinstance(exc, _RoutePlanExhausted):
                        attempt_ids.extend(exc.attempt_ids)
                        exc = exc.error
                    latency_ms = int(
                        (datetime.now(timezone.utc) - started).total_seconds() * 1000)
                    call_id = self._log_call(
                        req, failed_provider, failed_model,
                        self._cache_key(req, failed_provider, failed_model),
                        failed_result, failed_cost, failed_cached, latency_ms,
                        reservations=budget_reservations)
                    self._link_attempts(call_id, attempt_ids)
                    if isinstance(exc, BudgetExceeded):
                        raise
                    failure = finalize_provider_failure(
                        self.store, self.run_id, req,
                        provider=fallback_target.provider, model=fallback_target.model,
                        message=f"contract fallback {type(exc).__name__}: {exc}",
                        latency_ms=latency_ms, attempts=max(1, len(attempt_ids)),
                        log_event_name="llm.contract.fallback_failed",
                        error_type=type(exc).__name__,
                    )
                    raise failure from None

                provider, model = selected_target.provider, selected_target.model
                adapter = self.adapters[provider]
                cache_key = self._cache_key(req, provider, model)
                pricing = self.pricing.get(
                    model, {"in": 0, "out": 0, "cache": 0})
                fallback_result.text = _sanitize_json_text(
                    fallback_result.text, preserve_root_reasoning=True)
                parsed, ok = self._parse(fallback_result.text)
                if ok and schema_hint:
                    ok = self._matches_schema(parsed, schema_hint)
                validation_error = (
                    self._parsed_validation_error(parsed, parsed_validator)
                    if ok else None)
                if validation_error is not None:
                    ok = False
                if not ok and attempt_ids:
                    self._mark_attempt_invalid(
                        attempt_ids[-1],
                        validation_error or "invalid JSON contract")

                if not ok and provider not in ("scripted", "mock"):
                    operational_log(
                        logger, logging.WARNING, "llm.repair.started",
                        run_id=self.run_id, provider=provider, model=model,
                        role=req.role, purpose=req.purpose, agent_id=req.agent_id,
                        tick=req.tick)
                    fallback_initial = fallback_result
                    fallback_repair = LLMRequest(
                        role=req.role, purpose=req.purpose, system=req.system,
                        user=(
                            req.user
                            + "\n\nYour previous reply did not match the required "
                              "JSON contract. Reply ONLY with the JSON object."
                            + (f" Required shape: {schema_hint}"
                               if schema_hint else "")
                            + (f" Contract error: {validation_error}"
                               if validation_error else "")),
                        context=req.context, agent_id=req.agent_id, tick=req.tick,
                        max_tokens=req.max_tokens, temperature=0.2)
                    try:
                        _, fallback_initial_cost = self._price(
                            model, fallback_initial.in_tokens,
                            fallback_initial.out_tokens,
                            fallback_initial.cached_in_tokens, pricing)
                        reserve_followup(
                            failed_cost + fallback_initial_cost,
                            fallback_repair,
                            pricing,
                            min_next_est=fallback_initial_cost,
                        )
                        (repaired_fallback, repair_attempts, _repair_target,
                         repair_attempt_ids) = await self._call_route_plan(
                            plan, fallback_repair, fallback_repair.messages(), self._sampling_temperature("repair", 0.2),
                            provider_cache_key, logical_deadline,
                            targets=(selected_target,))
                        attempt_ids.extend(repair_attempt_ids)
                        attempts += repair_attempts
                    except GatewayInterrupted:
                        raise
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        if isinstance(exc, _RoutePlanExhausted):
                            attempt_ids.extend(exc.attempt_ids)
                            exc = exc.error
                        fallback_result = AdapterResult(
                            text=fallback_initial.text,
                            in_tokens=fallback_initial.in_tokens,
                            out_tokens=fallback_initial.out_tokens,
                            cached_in_tokens=fallback_initial.cached_in_tokens,
                            raw={
                                "provider_calls": 1,
                                "initial": fallback_initial.raw,
                                "repair_failed": type(exc).__name__,
                            },
                        )
                        fallback_cached, fallback_cost = self._price(
                            model, fallback_result.in_tokens,
                            fallback_result.out_tokens,
                            fallback_result.cached_in_tokens, pricing)
                        combined = AdapterResult(
                            text=fallback_result.text,
                            in_tokens=(
                                failed_result.in_tokens + fallback_result.in_tokens),
                            out_tokens=(
                                failed_result.out_tokens + fallback_result.out_tokens),
                            cached_in_tokens=(
                                failed_result.cached_in_tokens
                                + fallback_result.cached_in_tokens),
                            raw={
                                "provider_calls": 3,
                                "contract_fallback": {
                                    "failed": {
                                        "provider": failed_provider,
                                        "model": failed_model,
                                        "raw": failed_result.raw,
                                    },
                                    "final": {
                                        "provider": provider,
                                        "model": model,
                                        "raw": fallback_result.raw,
                                    },
                                },
                            },
                        )
                        latency_ms = int(
                            (datetime.now(timezone.utc) - started).total_seconds()
                            * 1000)
                        call_id = self._log_call(
                            req, provider, model, cache_key, combined,
                            round(failed_cost + fallback_cost, 8),
                            failed_cached or fallback_cached, latency_ms,
                            reservations=budget_reservations)
                        self._link_attempts(call_id, attempt_ids)
                        if isinstance(exc, BudgetExceeded):
                            raise
                        failure = finalize_provider_failure(
                            self.store, self.run_id, req,
                            provider=provider, model=model,
                            message=f"fallback repair {type(exc).__name__}: {exc}",
                            latency_ms=latency_ms, attempts=max(1, len(attempt_ids)),
                            log_event_name=None,
                        )
                        raise failure from None
                    repaired_fallback.text = _sanitize_json_text(
                        repaired_fallback.text, preserve_root_reasoning=True)
                    fallback_result = AdapterResult(
                        text=repaired_fallback.text,
                        in_tokens=(
                            fallback_initial.in_tokens + repaired_fallback.in_tokens),
                        out_tokens=(
                            fallback_initial.out_tokens
                            + repaired_fallback.out_tokens),
                        cached_in_tokens=(
                            fallback_initial.cached_in_tokens
                            + repaired_fallback.cached_in_tokens),
                        raw={"provider_calls": 2, "repair": {
                            "initial": fallback_initial.raw,
                            "final": repaired_fallback.raw}},
                    )
                    parsed, ok = self._parse(fallback_result.text)
                    if ok and schema_hint:
                        ok = self._matches_schema(parsed, schema_hint)
                    validation_error = (
                        self._parsed_validation_error(parsed, parsed_validator)
                        if ok else None)
                    if validation_error is not None:
                        ok = False
                    if not ok and attempt_ids:
                        self._mark_attempt_invalid(
                            attempt_ids[-1],
                            validation_error or "invalid JSON contract")
                    operational_log(
                        logger, logging.INFO, "llm.repair.completed",
                        run_id=self.run_id, provider=provider, model=model,
                        role=req.role, purpose=req.purpose,
                        agent_id=req.agent_id, tick=req.tick, valid=ok)

                fallback_cached, fallback_cost = self._price(
                    model, fallback_result.in_tokens, fallback_result.out_tokens,
                    fallback_result.cached_in_tokens, pricing)
                failed_calls = int(
                    failed_result.raw.get("provider_calls", 1)
                    if isinstance(failed_result.raw, dict) else 1)
                fallback_calls = int(
                    fallback_result.raw.get("provider_calls", 1)
                    if isinstance(fallback_result.raw, dict) else 1)
                result = AdapterResult(
                    text=fallback_result.text,
                    in_tokens=failed_result.in_tokens + fallback_result.in_tokens,
                    out_tokens=failed_result.out_tokens + fallback_result.out_tokens,
                    cached_in_tokens=(
                        failed_result.cached_in_tokens
                        + fallback_result.cached_in_tokens),
                    raw={
                        "provider_calls": failed_calls + fallback_calls,
                        "contract_fallback": {
                            "failed": {
                                "provider": failed_provider,
                                "model": failed_model,
                                "raw": failed_result.raw,
                            },
                            "final": {
                                "provider": provider,
                                "model": model,
                                "raw": fallback_result.raw,
                            },
                        },
                    },
                )
                cost_override = round(failed_cost + fallback_cost, 8)
                latency_ms = int(
                    (datetime.now(timezone.utc) - started).total_seconds() * 1000)
                operational_log(
                    logger, logging.INFO, "llm.contract.fallback_completed",
                    run_id=self.run_id, provider=provider, model=model,
                    role=req.role, purpose=req.purpose, agent_id=req.agent_id,
                    tick=req.tick, valid=ok)
            if not ok:
                if (plan.tiered or req.evaluation is not None or strict_contract
                        or self.config.get("llm", {}).get("research_response_contract") == "required-json-v1"):
                    if cost_override is None:
                        cached, cost = self._price(
                            model, result.in_tokens, result.out_tokens,
                            result.cached_in_tokens, pricing)
                    else:
                        cached = result.cached_in_tokens > 0
                        cost = cost_override
                    call_id = self._log_call(
                        req, provider, model, cache_key, result, cost, cached, latency_ms,
                        reservations=budget_reservations)
                    self._link_attempts(call_id, attempt_ids)
                    failure = finalize_provider_failure(
                        self.store, self.run_id, req,
                        provider=provider, model=model,
                        message=validation_error or "live provider returned invalid JSON after repair",
                        latency_ms=latency_ms, attempts=max(1, len(attempt_ids)),
                        log_event_name=None,
                    )
                    raise failure
                parsed = {"reasoning": "unparseable output; no-op", "actions": [{"type": "do_nothing"}]}
                result.text = _canonical_noop_text()
                operational_log(logger, logging.WARNING, "llm.contract.invalid",
                                run_id=self.run_id, provider=provider, model=model,
                                role=req.role, purpose=req.purpose, agent_id=req.agent_id,
                                tick=req.tick)

            if cost_override is None:
                cached, cost = self._price(
                    model, result.in_tokens, result.out_tokens,
                    result.cached_in_tokens, pricing)
            else:
                cached = result.cached_in_tokens > 0
                cost = cost_override
            call_id = self._log_call(
                req, provider, model, cache_key, result, cost, cached, latency_ms,
                reservations=budget_reservations)
            self._link_attempts(call_id, attempt_ids)
            if parsed_transform is not None:
                parsed = parsed_transform(parsed)
            operational_log(logger, logging.DEBUG, "llm.request.completed",
                            run_id=self.run_id, provider=provider, model=model,
                            role=req.role, purpose=req.purpose, agent_id=req.agent_id,
                            tick=req.tick, attempts=attempts, latency_ms=latency_ms,
                            in_tokens=result.in_tokens, out_tokens=result.out_tokens,
                            cached_in_tokens=result.cached_in_tokens, cost_usd=cost,
                            valid=ok)

            return LLMResponse(text=result.text, parsed=parsed, provider=provider, model=model,
                               in_tokens=result.in_tokens, out_tokens=result.out_tokens,
                               cost_usd=cost, cached=cached, ok=ok, call_id=call_id)
        finally:
            for res in budget_reservations:
                self.governor.release_reservation(res)

    async def _call_route_plan(
            self, plan: RoutePlan, req: LLMRequest, messages: list[dict],
            temperature: float, provider_cache_key: str, deadline: float,
            *, targets: tuple[RouteTarget, ...] | None = None):
        attempt_ids: list[int] = []
        last_error: BaseException | None = None
        selected_targets = plan.targets if targets is None else targets
        for target_index, target in enumerate(selected_targets):
            now = time.monotonic()
            if now >= deadline:
                last_error = asyncio.TimeoutError(
                    f"logical call exceeded {self.logical_deadline_s:.0f}s deadline")
                break
            # A congested primary must not consume the fallback's entire
            # logical-call budget while waiting for a provider lane.  Reserve
            # each later target's configured timeout and bound this attempt to
            # the remaining primary window.  Single-target plans retain the
            # existing full-deadline behavior.
            later_targets = selected_targets[target_index + 1:]
            reserved_fallback_s = sum(
                max(0.0, float(later.timeout_s)) for later in later_targets)
            target_deadline = (
                max(now, deadline - reserved_fallback_s)
                if later_targets else deadline)
            state = self._rate_limits.get(target.provider)
            if req.evaluation is not None and state:
                wait_s = max(0.0, float(state["retry_at_epoch"]) - time.time())
                if wait_s < max(0.0, target_deadline - time.monotonic()):
                    await self._wait_for_provider(target.provider)
            if state and float(state["retry_at_epoch"]) > time.time():
                error = RuntimeError(
                    f"provider {target.provider} is in rate-limit cooldown")
                attempt_id = self._insert_attempt(
                    req, plan, target, outcome="rate_limited",
                    queue_wait_ms=0.0, provider_latency_ms=0.0,
                    active_at_start=self.provider_gates[target.provider].active,
                    queued_at_start=self.provider_gates[target.provider].queued,
                    global_active_at_start=self._live_in_flight,
                    global_queued_at_start=self._global_queue_depth(),
                    error=error, rate_limited=True)
                if attempt_id is not None:
                    attempt_ids.append(attempt_id)
                last_error = error
                continue
            retry_count = 0
            while True:
                try:
                    result, attempt_id = await self._call_live_target(
                        plan, target, req, messages, temperature,
                        provider_cache_key, target_deadline)
                    if attempt_id is not None:
                        attempt_ids.append(attempt_id)
                    return result, len(attempt_ids), target, attempt_ids
                except _RouteAttemptFailed as failure:
                    if failure.attempt_id is not None:
                        attempt_ids.append(failure.attempt_id)
                    last_error = failure.error
                    if isinstance(last_error, GatewayInterrupted):
                        raise last_error from None
                    retryable_failure = (
                        isinstance(last_error, asyncio.TimeoutError)
                        or (
                            isinstance(last_error, AdapterHTTPError)
                            and (not last_error.rate_limited or req.evaluation is not None)
                            and (
                                last_error.status_code == 408
                                or (req.evaluation is not None and last_error.rate_limited)
                                or 500 <= last_error.status_code < 600
                            )
                        )
                    )
                    if (
                        retryable_failure
                        and retry_count < self.provider_retries
                        and time.monotonic() < target_deadline
                    ):
                        retry_count += 1
                        operational_log(
                            logger, logging.WARNING, "llm.request.retry",
                            run_id=self.run_id, provider=target.provider,
                            model=target.model, role=req.role,
                            purpose=req.purpose, agent_id=req.agent_id,
                            tick=req.tick, attempt=retry_count,
                            next_attempt=retry_count + 1,
                            error_type=type(last_error).__name__,
                            error=sanitize_provider_error(last_error))
                        retry_delay = min(
                            0.25 * (2 ** (retry_count - 1)), 2.0,
                            max(0.0, target_deadline - time.monotonic()))
                        if req.evaluation is not None and isinstance(last_error, AdapterHTTPError) and last_error.rate_limited:
                            retry_delay = max(retry_delay, float(self._rate_limits.get(target.provider, {}).get(
                                "retry_at_epoch", time.time())) - time.time())
                            if retry_delay >= target_deadline - time.monotonic():
                                break
                        if retry_delay > 0:
                            try:
                                await asyncio.wait_for(
                                    self._interrupt_event.wait(),
                                    timeout=retry_delay,
                                )
                            except asyncio.TimeoutError:
                                pass
                            else:
                                raise GatewayInterrupted(
                                    "operator interrupted "
                                    f"{target.provider} retry")
                        continue
                    operational_log(
                        logger, logging.WARNING, "llm.route.attempt_failed",
                        run_id=self.run_id, provider=target.provider,
                        model=target.model, role=req.role,
                        purpose=req.purpose, agent_id=req.agent_id,
                        tick=req.tick, route_index=target.route_index,
                        fallback_next=(
                            target.route_index == 0
                            and len(selected_targets) > 1),
                        error_type=type(last_error).__name__,
                        error=sanitize_provider_error(last_error))
                    break
        if last_error is None:
            last_error = RuntimeError("route plan contained no live targets")
        raise _RoutePlanExhausted(last_error, attempt_ids)

    async def _call_live_target(
            self, plan: RoutePlan, target: RouteTarget, req: LLMRequest,
            messages: list[dict], temperature: float, provider_cache_key: str,
            deadline: float):
        adapter = self.adapters.get(target.provider)
        if adapter is None:
            raise _RouteAttemptFailed(
                ProviderConfigurationError([
                    f"routed provider '{target.provider}' is unavailable"]), None)
        gate = self.provider_gates[target.provider]
        priority = self._request_priority(req)
        activity_token = self._begin_agent_activity(req, "queued")
        wait_started = time.perf_counter()
        queue_wait_ms = 0.0
        provider_latency_ms = 0.0
        active_at_start = gate.active
        queued_at_start = gate.queued
        global_active_at_start = self._live_in_flight
        global_queued_at_start = self._global_queue_depth()
        gate_acquired = False
        global_acquired = False
        provider_started: float | None = None
        outcome = "provider_error"
        failure: BaseException | None = None
        rate_limited = False
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise asyncio.TimeoutError(
                    f"logical call exceeded {self.logical_deadline_s:.0f}s deadline")
            provider_wait_ms, active_at_start, queued_at_start = await asyncio.wait_for(
                gate.acquire(priority), timeout=remaining)
            gate_acquired = True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise asyncio.TimeoutError(
                    f"logical call exceeded {self.logical_deadline_s:.0f}s deadline")
            global_queued_at_start = self._global_queue_depth()
            global_wait_ms, global_active_at_start, _global_lane_queued = (
                await asyncio.wait_for(
                    self.global_gate.acquire(priority), timeout=remaining))
            global_acquired = True
            queue_wait_ms = provider_wait_ms + global_wait_ms
            if self._interrupt_event.is_set():
                raise GatewayInterrupted(
                    f"operator interrupted {target.provider} request")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise asyncio.TimeoutError(
                    f"logical call exceeded {self.logical_deadline_s:.0f}s deadline")
            timeout_s = min(target.timeout_s, remaining)
            active_task = asyncio.current_task()
            if active_task is not None:
                self._active_adapter_tasks.add(active_task)
            provider_started = time.perf_counter()
            self._set_agent_activity(activity_token, "thinking")
            self._live_in_flight += 1
            self._peak_live_in_flight = max(
                self._peak_live_in_flight, self._live_in_flight)
            try:
                self._live_dispatch_count += 1
                result = await asyncio.wait_for(
                    self._dispatch_completion(
                        target.provider, adapter, target.model, messages, purpose=req.purpose,
                        context=req.context, max_tokens=req.max_tokens,
                        temperature=temperature, cache_key=provider_cache_key),
                    timeout=timeout_s)
                outcome = "success"
            finally:
                provider_latency_ms = (
                    time.perf_counter() - provider_started) * 1000.0
                self._live_in_flight = max(0, self._live_in_flight - 1)
                if active_task is not None:
                    self._active_adapter_tasks.discard(active_task)
            self._clear_rate_limit(target.provider, target.model, req)
            attempt_id = self._insert_attempt(
                req, plan, target, outcome=outcome,
                queue_wait_ms=queue_wait_ms,
                provider_latency_ms=provider_latency_ms,
                active_at_start=active_at_start,
                queued_at_start=queued_at_start,
                global_active_at_start=global_active_at_start,
                global_queued_at_start=global_queued_at_start)
            return result, attempt_id
        except asyncio.CancelledError as exc:
            failure = (
                GatewayInterrupted(f"operator interrupted {target.provider} request")
                if self._interrupt_event.is_set() else exc)
            outcome = "cancelled"
        except asyncio.TimeoutError as exc:
            failure = exc
            outcome = "timeout"
        except AdapterHTTPError as exc:
            failure = exc
            rate_limited = bool(exc.rate_limited)
            if rate_limited:
                self._record_rate_limit(target.provider, target.model, req, exc)
                outcome = "rate_limited"
            else:
                outcome = "provider_error"
        except GatewayInterrupted as exc:
            failure = exc
            outcome = "cancelled"
        except BudgetExceeded:
            raise
        except Exception as exc:
            failure = exc
            outcome = "provider_error"
        finally:
            if provider_started is None and queue_wait_ms <= 0:
                queue_wait_ms = (time.perf_counter() - wait_started) * 1000.0
            if global_acquired:
                await self.global_gate.release()
            if gate_acquired:
                await gate.release()
            self._end_agent_activity(activity_token)
        attempt_id = self._insert_attempt(
            req, plan, target, outcome=outcome,
            queue_wait_ms=max(0.0, queue_wait_ms),
            provider_latency_ms=max(0.0, provider_latency_ms),
            active_at_start=active_at_start,
            queued_at_start=queued_at_start,
            global_active_at_start=global_active_at_start,
            global_queued_at_start=global_queued_at_start,
            error=failure, rate_limited=rate_limited)
        if isinstance(failure, asyncio.CancelledError):
            raise failure
        raise _RouteAttemptFailed(
            failure or RuntimeError("provider attempt failed"), attempt_id)

    def _insert_attempt(
            self, req: LLMRequest, plan: RoutePlan, target: RouteTarget, *,
            outcome: str, queue_wait_ms: float, provider_latency_ms: float,
            active_at_start: int, queued_at_start: int,
            global_active_at_start: int | None = None,
            global_queued_at_start: int | None = None,
            error: BaseException | None = None, rate_limited: bool = False) -> int | None:
        try:
            gate = self.provider_gates.get(target.provider)
            return self.store.insert(
                "llm_attempts",
                request_key=self._cache_key(req, target.provider, target.model),
                llm_call_id=None, tick=max(0, int(req.tick)), phase="LLM",
                agent_id=req.agent_id, role=req.role, purpose=req.purpose,
                assigned_tier=plan.assigned_tier,
                route_reason=plan.reason, route_index=target.route_index,
                provider=target.provider, model=target.model,
                queue_wait_ms=round(max(0.0, queue_wait_ms), 3),
                provider_latency_ms=round(max(0.0, provider_latency_ms), 3),
                active_at_start=max(0, int(active_at_start)),
                queued_at_start=max(0, int(queued_at_start)),
                global_active_at_start=max(0, int(
                    self._live_in_flight
                    if global_active_at_start is None else global_active_at_start)),
                global_queued_at_start=max(0, int(
                    self._global_queue_depth()
                    if global_queued_at_start is None else global_queued_at_start)),
                provider_peak_observed=max(0, int(gate.peak_active if gate else 0)),
                global_peak_observed=max(0, int(self._peak_live_in_flight)),
                outcome=outcome,
                error_type=type(error).__name__ if error is not None else None,
                error_message=(sanitize_provider_error(error)[:500]
                               if error is not None else None),
                rate_limited=1 if rate_limited else 0,
                fallback_used=1 if target.route_index > 0 else 0,
            )
        except (sqlite3.OperationalError, AttributeError):
            # Compatibility for narrow third-party test stores. Real schema-15
            # run stores always persist this operational record.
            return None

    def _link_attempts(self, call_id: int, attempt_ids: list[int]) -> None:
        if not attempt_ids:
            return
        placeholders = ",".join("?" for _ in attempt_ids)
        self.store.execute(
            f"UPDATE llm_attempts SET llm_call_id=? WHERE id IN ({placeholders})",
            (int(call_id), *[int(value) for value in attempt_ids]))

    def _mark_attempt_invalid(self, attempt_id: int | None, message: str) -> None:
        if attempt_id is None:
            return
        self.store.execute(
            "UPDATE llm_attempts SET outcome='invalid_json',error_type='ContractError',"
            "error_message=? WHERE id=?", (str(message)[:500], int(attempt_id)))

    @staticmethod
    def _percentile(values: list[float], fraction: float) -> float | None:
        if not values:
            return None
        ordered = sorted(float(value) for value in values)
        index = min(len(ordered) - 1, max(0, int((len(ordered) - 1) * fraction + 0.999999)))
        return round(ordered[index], 3)

    def _global_queue_depth(self) -> int:
        return max(0, int(self.global_gate.queued)) + sum(
            max(0, int(gate.queued)) for gate in self.provider_gates.values())

    def _begin_agent_activity(
            self, req: LLMRequest, state: str) -> int | None:
        """Start one non-canonical, public-safe agent activity observation."""
        if req.agent_id is None:
            return None
        self._agent_activity_sequence += 1
        token = self._agent_activity_sequence
        self._agent_activity_tokens[token] = {
            "agent_id": int(req.agent_id),
            "state": state,
            "tick": int(req.tick),
            "started_monotonic": time.perf_counter(),
        }
        self._agent_activity_revision += 1
        return token

    def _set_agent_activity(self, token: int | None, state: str) -> None:
        if token is None or token not in self._agent_activity_tokens:
            return
        activity = self._agent_activity_tokens[token]
        if activity["state"] == state:
            return
        activity["state"] = state
        self._agent_activity_revision += 1

    def _end_agent_activity(self, token: int | None) -> None:
        if token is None or token not in self._agent_activity_tokens:
            return
        del self._agent_activity_tokens[token]
        self._agent_activity_revision += 1

    def active_agent_status(self) -> list[dict[str, Any]]:
        """Aggregate active calls without exposing prompts, models, or errors."""
        now = time.perf_counter()
        precedence = {"queued": 0, "thinking": 1}
        grouped: dict[int, dict[str, Any]] = {}
        for activity in self._agent_activity_tokens.values():
            agent_id = int(activity["agent_id"])
            current = grouped.get(agent_id)
            if current is None:
                grouped[agent_id] = {
                    "agent_id": agent_id,
                    "state": str(activity["state"]),
                    "active_calls": 1,
                    "tick": int(activity["tick"]),
                    "oldest_started": float(activity["started_monotonic"]),
                }
                continue
            current["active_calls"] += 1
            current["tick"] = max(current["tick"], int(activity["tick"]))
            current["oldest_started"] = min(
                current["oldest_started"], float(activity["started_monotonic"]))
            if precedence.get(str(activity["state"]), -1) > precedence.get(
                    str(current["state"]), -1):
                current["state"] = str(activity["state"])
        return [{
            "agent_id": agent_id,
            "state": item["state"],
            "active_calls": item["active_calls"],
            "tick": item["tick"],
            "oldest_elapsed_ms": max(
                0, int(round((now - item["oldest_started"]) * 1000.0))),
        } for agent_id, item in sorted(grouped.items())]

    def runtime_status(self) -> dict[str, Any]:
        now = time.time()
        providers = []
        for provider in sorted(self.provider_gates):
            gate = self.provider_gates[provider]
            rows = self.store.query(
                "SELECT queue_wait_ms,provider_latency_ms,outcome,rate_limited,fallback_used,"
                "provider_peak_observed "
                "FROM llm_attempts WHERE provider=? ORDER BY id DESC LIMIT 1000",
                (provider,))
            queue_values = [float(row["queue_wait_ms"]) for row in rows]
            response_values = [float(row["provider_latency_ms"]) for row in rows]
            cooldown = self._rate_limits.get(provider)
            providers.append({
                "provider": provider,
                "capacity": gate.capacity,
                "in_flight": gate.active,
                "queue_depth": gate.queued,
                "peak_in_flight": max(
                    gate.peak_active,
                    max((int(row["provider_peak_observed"]) for row in rows), default=0)),
                "p50_queue_ms": self._percentile(queue_values, 0.50),
                "p95_queue_ms": self._percentile(queue_values, 0.95),
                "p50_response_ms": self._percentile(response_values, 0.50),
                "p95_response_ms": self._percentile(response_values, 0.95),
                "attempts": len(rows),
                "failures": sum(1 for row in rows if row["outcome"] != "success"),
                "rate_limits": sum(int(row["rate_limited"]) for row in rows),
                "fallbacks": sum(int(row["fallback_used"]) for row in rows),
                "cooldown_remaining_s": (
                    round(max(0.0, float(cooldown["retry_at_epoch"]) - now), 3)
                    if cooldown else 0.0),
            })
        global_row = self.store.query_one(
            "SELECT COALESCE(MAX(global_peak_observed),0) peak,"
            "COALESCE(MAX(global_queued_at_start),0) queued FROM llm_attempts")
        tick_rows = self.store.query(
            "SELECT wall_ms FROM runtime_tick_stats ORDER BY tick DESC LIMIT 1000")
        tick_wall_ms = [float(row["wall_ms"]) for row in tick_rows]
        persisted_queue_peak = int(self.store.scalar(
            "SELECT COALESCE(MAX(peak_queue_depth),0) FROM runtime_tick_stats",
            default=0))
        return {
            "live_only": bool(self.config.get("llm", {}).get("live_only", False)),
            "activity_revision": self._agent_activity_revision,
            "active_agents": self.active_agent_status(),
            "global": {
                "capacity": self.max_in_flight,
                "in_flight": self._live_in_flight,
                "queue_depth": self._global_queue_depth(),
                "peak_in_flight": max(
                    self._peak_live_in_flight, int(global_row["peak"] if global_row else 0)),
                "peak_queue_depth": max(
                    self.global_gate.peak_queued,
                    max((gate.peak_queued for gate in self.provider_gates.values()),
                        default=0),
                    int(global_row["queued"] if global_row else 0),
                    persisted_queue_peak),
                "logical_deadline_s": self.logical_deadline_s,
            },
            "providers": providers,
            "citizen_model_cohorts": self.citizen_model_assignment_status(),
            "simulated_days": {
                "samples": len(tick_wall_ms),
                "p50_wall_ms": self._percentile(tick_wall_ms, 0.50),
                "p95_wall_ms": self._percentile(tick_wall_ms, 0.95),
            },
        }

    async def _call_adapter(self, provider: str, adapter: Adapter, model: str, req: LLMRequest,
                            messages: list[dict], temperature: float,
                            provider_cache_key: str):
        last_error: Optional[Exception] = None
        transient_attempt = 0
        total_attempts = 0
        while True:
            await self._wait_for_provider(provider)
            try:
                total_attempts += 1
                async with self.semaphore:
                    if self._interrupt_event.is_set():
                        raise GatewayInterrupted(
                            f"operator interrupted {provider} request")
                    active_task = asyncio.current_task()
                    if active_task is not None:
                        self._active_adapter_tasks.add(active_task)
                    try:
                        self._live_dispatch_count += 1
                        result = await self._dispatch_completion(
                            provider, adapter, model, messages, purpose=req.purpose, context=req.context,
                            max_tokens=req.max_tokens, temperature=temperature,
                            cache_key=provider_cache_key)
                    finally:
                        if active_task is not None:
                            self._active_adapter_tasks.discard(active_task)
                self._clear_rate_limit(provider, model, req)
                return result, total_attempts
            except asyncio.CancelledError:
                if self._interrupt_event.is_set():
                    raise GatewayInterrupted(
                        f"operator interrupted {provider} request")
                raise
            except AdapterHTTPError as exc:
                if exc.rate_limited:
                    self._record_rate_limit(provider, model, req, exc)
                    continue
                last_error = exc
                if not (exc.status_code == 408 or 500 <= exc.status_code < 600):
                    # Contract, authentication, and routing rejections do not
                    # heal on retry; re-sending would only bill the same error.
                    break
                transient_attempt += 1
            except (GatewayInterrupted, ProviderConfigurationError, BudgetExceeded):
                raise
            except Exception as exc:
                last_error = exc
                if not _transient_provider_error(exc):
                    break
                transient_attempt += 1
            if transient_attempt <= self.provider_retries:
                operational_log(logger, logging.WARNING, "llm.request.retry",
                                run_id=self.run_id, provider=provider, model=model,
                                role=req.role, purpose=req.purpose, agent_id=req.agent_id,
                                tick=req.tick, attempt=transient_attempt,
                                next_attempt=transient_attempt + 1,
                                error_type=type(last_error).__name__,
                                error=sanitize_provider_error(last_error))
                await asyncio.sleep(min(0.25 * (2 ** (transient_attempt - 1)), 2.0))
                continue
            break
        if last_error is None:
            raise RuntimeError("provider retry loop ended without a result or error")
        raise last_error

    # ── parsing ──────────────────────────────────────────────────────────────
    @staticmethod
    def _parse(text: str) -> tuple[dict, bool]:
        text = (text or "").strip()
        if not text:
            return {}, False
        # Tolerate code fences / prose around the JSON object.
        try:
            return json.loads(text), True
        except json.JSONDecodeError:
            pass
        start, end = text.find("{"), text.rfind("}")
        if start != -1 and end != -1 and end > start:
            try:
                return json.loads(text[start:end + 1]), True
            except json.JSONDecodeError:
                return {}, False
        return {}, False

    @staticmethod
    @lru_cache(maxsize=64)
    def _schema_hint_keys(schema_hint: str) -> Optional[tuple[bool, tuple[str, ...]]]:
        """Return ``None`` for non-JSON hints, ``(False, ())`` for non-dict JSON, else ``(True, keys)``."""
        try:
            expected = json.loads(schema_hint)
        except (TypeError, ValueError, json.JSONDecodeError):
            return None
        if not isinstance(expected, dict):
            return False, ()
        return True, tuple(expected.keys())

    @classmethod
    def _matches_schema(cls, parsed: dict, schema_hint: str) -> bool:
        """Validate required top-level keys from a JSON example schema hint."""
        spec = cls._schema_hint_keys(schema_hint)
        if spec is None:
            return True
        is_dict_schema, keys = spec
        if not is_dict_schema or not isinstance(parsed, dict):
            return False
        return all(key in parsed for key in keys)

    @staticmethod
    def _parsed_validation_error(
            parsed: Any,
            parsed_validator: Optional[Callable[[Any], Optional[str]]],
            ) -> Optional[str]:
        """Return one bounded semantic-contract error for gateway repair."""
        if parsed_validator is None:
            return None
        error = parsed_validator(parsed)
        if error is None:
            return None
        if not isinstance(error, str) or not error.strip():
            return "response failed semantic contract validation"
        return error.strip()[:500]

    # ── caching + cost ───────────────────────────────────────────────────────
    def _price(self, model: str, in_tok: int, out_tok: int, cached_in: int,
               pricing: dict) -> tuple[bool, float]:
        cached_in = max(0, min(int(cached_in or 0), in_tok))
        cached = cached_in > 0
        noncached_in = in_tok - cached_in
        cost = (noncached_in / 1e6) * float(pricing.get("in", 0.0)) \
            + (cached_in / 1e6) * float(pricing.get("cache", 0.0)) \
            + (out_tok / 1e6) * float(pricing.get("out", 0.0))
        return cached, round(cost, 8)

    def _estimate_cost(self, req: LLMRequest, pricing: dict) -> float:
        in_rate = float(pricing.get("in", 0.0))
        out_rate = float(pricing.get("out", 0.0))
        if in_rate == 0.0 and out_rate == 0.0:
            return 0.0
        # UTF-8 bytes are a conservative tokenizer-independent upper bound for
        # normal byte/BPE tokenizers. Include message framing and reserve a second
        # full call because invalid JSON may trigger one repair completion.
        prompt_bytes = (sum(len(m["content"].encode("utf-8")) for m in req.messages())
                        if req.evaluation is not None else
                        len(req.system.encode("utf-8")) + len(req.user.encode("utf-8")))
        in_tok = max(1, prompt_bytes + 256)
        one_call = (in_tok / 1e6) * in_rate + (max(0, req.max_tokens) / 1e6) * out_rate
        return one_call * 2

    def _cache_key(self, req: LLMRequest, provider: str, model: str) -> str:
        identity = {"t": req.tick, "a": req.agent_id, "p": req.purpose,
                    "m": model, "msgs": req.messages()}
        if req.evaluation is not None:
            context_identity = req.context
            if self.decision_policy and self.decision_policy["version"] == "bounded-economic-choice-v4":
                from agents.decision_references import normalize_references, BINDINGS_KEY
                context_identity = normalize_references(req.context, req.context.get(BINDINGS_KEY, []))
            identity.update({"contract": DECISIONS_CONTRACT, "evaluation": req.evaluation,
                             "provider": provider, "decision_policy": self.decision_policy,
                             "evaluation_route": req.evaluation_route,
                             "context_hash": decision_hash(context_identity),
                             "provider_config_hash": decision_hash(self.provider_configs.get(provider, {})),
                             "max_tokens": req.max_tokens,
                             "temperature": self._sampling_temperature("primary", req.temperature)})
        if self.config.get("llm", {}).get("research_sampling") is not None:
            identity["research_sampling"] = self.config["llm"]["research_sampling"]
            identity["research_provider"] = provider
        if semantics_version(self.config, default=2) >= 16:
            # Scripted contexts can have the same rendered text but distinct
            # random calls (e.g. two outlets after their desk agents die).
            # Bind that seed so durable reuse cannot collapse their evidence.
            identity["daily_random_seed"] = (req.context or {}).get("rng_seed")
        blob = json.dumps(identity, sort_keys=True)
        return hashlib.sha1(blob.encode()).hexdigest()

    @staticmethod
    def _event_payload_identity(payload_json: str | None) -> str:
        return event_payload_identity(payload_json)

    def _local_event_id_for_replay(self, source_event_id: int) -> int:
        """Translate a source SQLite event ID to the same logical local event."""
        return local_event_id_for_replay(
            self.replay_conn, self.store, self._replay_event_id_map, source_event_id)

    def _localize_replay_event_references(self, value):
        """Localize event provenance embedded in a recorded model response."""
        return localize_replay_event_references(value, self._local_event_id_for_replay)

    def _replay_lookup(
            self, cache_key: str, req: LLMRequest, schema_hint: str = "",
            parsed_transform: Optional[Callable[[Any], Any]] = None,
            parsed_validator: Optional[Callable[[Any], Optional[str]]] = None,
            alternate_keys: tuple[str, ...] = (),
            allowed_models: tuple[str, ...] = ()):
        return lookup_recorded_call(
            self, cache_key, req, schema_hint,
            parsed_transform, parsed_validator, alternate_keys,
            allowed_models=allowed_models)

    def _durable_lookup(
            self, cache_key: str, schema_hint: str = "",
            parsed_validator: Optional[Callable[[Any], Optional[str]]] = None,
            ) -> Optional[LLMResponse]:
        """Reuse a completed same-run call when an interrupted phase is retried."""
        row = self.store.query_one(
            "SELECT * FROM llm_calls WHERE cache_key=? ORDER BY id LIMIT 1",
            (cache_key,))
        if not row:
            return None
        resp = json.loads(row["response_json"]) if row["response_json"] else {}
        parsed, ok = self._parse(resp.get("text", "{}"))
        if ok and schema_hint:
            ok = self._matches_schema(parsed, schema_hint)
        if ok and self._parsed_validation_error(parsed, parsed_validator) is not None:
            ok = False
        if not ok:
            parsed = {"reasoning": "unparseable output; no-op",
                      "actions": [{"type": "do_nothing"}]}
        return LLMResponse(
            text=resp.get("text", ""), parsed=parsed,
            provider=row["provider"], model=row["model"],
            in_tokens=int(row["in_tokens"]), out_tokens=int(row["out_tokens"]),
            cost_usd=float(row["cost_usd"]), cached=bool(row["cached"]), ok=ok,
            call_id=int(row["id"]))

    def _log_replay_call(self, req: LLMRequest, cache_key: str, row) -> int:
        """Copy original accounting so governor stages and scheduling replay exactly."""
        level_before = self.governor.level()
        call_id = self.store.insert(
            "llm_calls", tick=req.tick, agent_id=req.agent_id, role=req.role,
            provider=row["provider"], model=row["model"], purpose=req.purpose,
            cache_key=row["cache_key"] or cache_key, request_json=row["request_json"],
            response_json=row["response_json"], in_tokens=int(row["in_tokens"]),
            out_tokens=int(row["out_tokens"]), cached=int(row["cached"]),
            cost_usd=float(row["cost_usd"]), latency_ms=int(row["latency_ms"] or 0),
            created_at=row["created_at"] or datetime.now(timezone.utc).isoformat())
        self.governor.record_cost(call_id, float(row["cost_usd"]), req.purpose)
        self._log_governor_transitions(req.tick, level_before)
        return call_id

    def _encode_request_json(self, req: LLMRequest) -> str:
        """Byte-identical ``json.dumps(request)`` reusing cached pinned context sections."""
        ws = self._world_state
        if req.evaluation is not None or ws is None or not ws.valid or not isinstance(req.context, dict):
            request = {"system": req.system, "user": req.user, "context": req.context}
            if req.evaluation is not None:
                request.update({
                    "contract": DECISIONS_CONTRACT, "evaluation": req.evaluation,
                    "evaluation_route": req.evaluation_route,
                    "decision_policy": self.decision_policy,
                })
            return json.dumps(request)
        sys_str = req.system
        sys_json = self._system_json_cache.get(sys_str)
        if sys_json is None:
            sys_json = json.dumps(sys_str)
            if len(self._system_json_cache) >= 32:
                self._system_json_cache.clear()
            self._system_json_cache[sys_str] = sys_json
        pinned = ws.numeric_claims_cache
        dj_cache = ws.default_json_cache
        key_cache = self._key_json_cache
        ctx_parts: list[str] = []
        dumps = json.dumps
        for k, v in req.context.items():
            if type(k) is not str:
                return dumps({"system": req.system, "user": req.user, "context": req.context})
            kj = key_cache.get(k)
            if kj is None:
                kj = dumps(k)
                if len(key_cache) >= 256:
                    key_cache.clear()
                key_cache[k] = kj
            if v is None:
                vj = "null"
            else:
                tv = type(v)
                if tv is int:
                    vj = str(v)
                elif tv is bool:
                    vj = "true" if v else "false"
                elif tv is list and not v:
                    vj = "[]"
                elif tv is dict and not v:
                    vj = "{}"
                else:
                    vid = id(v)
                    if vid in pinned:
                        vj = dj_cache.get(vid)
                        if vj is None:
                            vj = dumps(v)
                            dj_cache[vid] = vj
                    else:
                        vj = dumps(v)
            ctx_parts.append(f"{kj}: {vj}")
        return f'{{"system": {sys_json}, "user": {dumps(req.user)}, "context": {{{", ".join(ctx_parts)}}}}}'

    def _log_call(self, req: LLMRequest, provider: str, model: str, cache_key: str,
                  result, cost: float, cached: bool, latency_ms: int,
                  *, reservation: Optional[BudgetReservation] = None,
                  reservations: list[BudgetReservation] | tuple[BudgetReservation, ...] = ()) -> int:
        level_before = self.governor.level() if cost > 0.0 else 0
        request_json = self._encode_request_json(req)
        safe_raw = (
            result.raw
            if provider == "scripted" and result.raw == {"scripted": True}
            else sanitize_provider_raw(result.raw)
        )
        call_id = self.store.insert(
            "llm_calls", tick=req.tick, agent_id=req.agent_id, role=req.role, provider=provider,
            model=model, purpose=req.purpose, cache_key=cache_key,
            request_json=request_json,
            response_json=json.dumps({"text": result.text, "raw": safe_raw,
                                      "cached_in_tokens": result.cached_in_tokens}),
            in_tokens=result.in_tokens, out_tokens=result.out_tokens, cached=1 if cached else 0,
            cost_usd=cost, latency_ms=latency_ms,
            created_at=datetime.now(timezone.utc).isoformat())
        tick_seen = self._tick_durable_keys.get(int(req.tick))
        if tick_seen is not None:
            tick_seen.add(cache_key)
        all_reservations = list(reservations)
        if reservation is not None and reservation not in all_reservations:
            all_reservations.append(reservation)
        if all_reservations:
            self.governor.settle_reservations(all_reservations, call_id, cost, req.purpose)
        else:
            self.governor.record_cost(call_id, cost, req.purpose)
        # End-of-run narration is an operational artifact: meter it against the
        # hard cap, but do not append simulated-world degradation events after
        # the final tick. Replay intentionally regenerates reports via the
        # deterministic engine fallback without dispatching a provider.
        if req.purpose not in REPLAY_OPERATIONAL_PURPOSES and cost > 0.0:
            self._log_governor_transitions(req.tick, level_before)
        return call_id

    def _log_governor_transitions(self, tick: int, level_before: int) -> None:
        """Persist every newly crossed budget stage for UI visibility and replay."""
        level_after = self.governor.level()
        for level in range(level_before + 1, level_after + 1):
            threshold = (self.governor.thresholds[level - 1]
                         if level <= len(self.governor.thresholds) else 1.0)
            self.store.log_event(tick, "budget_degradation", {
                "from_level": level - 1,
                "to_level": level,
                "threshold": threshold,
                "world_fraction": round(
                    self.governor.world_spend() / self.governor.world_budget, 6),
                "conversation_pairs": self.governor.conversation_pairs(),
                "cadence_multiplier": self.governor.cadence_multiplier(),
                "citizens_enabled": self.governor.citizens_enabled(),
                "paused": self.governor.should_pause(),
            }, phase="LLM", importance=3.0)
