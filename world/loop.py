"""The world loop: ticks and phases in fixed order (TECH-SPEC §3).

Phase order per tick T (determinism requires ordered execution):
  1 NIGHT_CLOSE   interest, loan payments, payroll, production, lifecycle draws,
                  shock evaluation, pre-decision reconciliation check
  2 INBOX_DELIVERY due asynchronous mail resolves (Semantics 8 only)
  3 MORNING       scheduled agents perceive + decide (LLM, concurrent)
  4 EXECUTION     validator + engine apply queued actions (deterministic order)
  5 MARKET        order book matches; session closes
  6 NEWSROOM      outlets write stories from the day's true events
  7 EVENING       conversation pairs
  8 MEMORY        nightly compression, belief extraction
  9 FINALIZE      post-action metrics, Oracle resolution, reconciliation check

A failed reconciliation halts the run with a diagnostic dump (PRD R1). The budget
governor is consulted every tick; at 100% the run pauses cleanly (PRD R7).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import shutil
import tempfile
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
import functools
from pathlib import Path
from typing import Any, Callable, Optional

import psutil
from llm.completion_guard import CompletionGuard

from engine.core import Economy
from engine.checkpoint_manifest import (
    finalize_sqlite_artifact,
    publish_checkpoint,
    write_checkpoint_manifest,
)
from engine.ledger import (
    Leg,
    ReconciliationError,
    SYS_EXTERNAL,
    SYS_HOUSING,
    SYS_INFLOW,
)
from engine.semantics import semantics_version
from engine.keyed_random import daily_draw, daily_seed, person_key
from engine.store import Store, load_json
from llm.gateway import Gateway, BudgetExceeded, GatewayInterrupted, ProviderUnavailable
from agents.runtime import AgentRuntime
from communications.delivery import CommunicationDelivery
from agents.personas.library import (
    configured_outlet_ids, sample_arrival_persona, sample_persona,
)
from .genesis import Genesis
from .metrics import Metrics
from .newsroom import Newsroom, Conversations
from .commons import CommonsService
from .startup_authorizations import capture_startup_authorizations, restore_startup_authorizations
from .recovery import recovery_settings
from .shocks import Shocks
from .phases import (
    LEGACY_PHASE_SPECS,
    STANDARD_PHASE_SPECS,
    SEMANTICS_8_PHASE_SPECS,
    phase_names_for_semantics,
)
from oracle.analyst import Oracle
from observability import get_logger, log_event as operational_log, scrub_error_text
from engine.storage_policy import StoragePolicy, StorageBudgetExceeded, database_bytes
from engine.checkpoint_retention import (
    pin_path, prune_checkpoints, verify_for_retention, write_recovery_checkpoint,
)

LEGACY_PHASES = tuple(spec.name for spec in LEGACY_PHASE_SPECS)
PHASES = tuple(spec.name for spec in STANDARD_PHASE_SPECS)
SEMANTICS_8_PHASES = tuple(spec.name for spec in SEMANTICS_8_PHASE_SPECS)
logger = get_logger("world")


class _CancelledAfterWriterCompleted(BaseException):
    """Internal signal that cancellation landed after an atomic writer call finished."""

    def __init__(self, result: Any) -> None:
        super().__init__()
        self.result = result


class World:
    def __init__(self, store: Store, config: dict, *, replay: bool = False,
                 completion_guard: CompletionGuard | None = None,
                 extra_packs=()):
        self.store = store
        self.config = config
        from engine.checkpoint_formats import checkpoint_format
        self.checkpoint_format = checkpoint_format(config)
        self.storage_policy = StoragePolicy.from_mapping(config.get("storage_policy"))
        self.storage_guard = None  # optional hosted tenant-budget check
        self.engine_semantics_version = semantics_version(config, default=2)
        self.phases = phase_names_for_semantics(self.engine_semantics_version)
        seed = int(config.get("seed", 42))
        self.engine_prng = random.Random(seed)
        self.lifecycle_prng = random.Random(seed ^ 0x5F5E5F)
        self.persona_prng = random.Random(seed ^ 0xA11CE)

        cfg = dict(config)
        cfg["replay"] = replay
        self.economy = Economy(
            store, config, self.engine_prng, self.lifecycle_prng,
            extra_packs=extra_packs,
        )
        ws_cfg = config.get("world_state") or {}
        raw_offload = ws_cfg.get("offload_writer", "auto")
        if isinstance(raw_offload, str):
            offload_mode = raw_offload.strip().lower()
            if offload_mode in ("true", "1", "yes", "always"):
                self._offload_mode = "always"
            elif offload_mode in ("false", "0", "no", "never"):
                self._offload_mode = "never"
            else:
                self._offload_mode = "auto"
        else:
            self._offload_mode = "always" if bool(raw_offload) else "never"
        self._offload_writer = self._offload_mode != "never"
        self._offload_threshold_ms = float(ws_cfg.get("offload_threshold_ms", 80.0))
        self._last_night_close_ms: float = 0.0
        self._writer_executor: Optional[ThreadPoolExecutor] = (
            ThreadPoolExecutor(max_workers=1, thread_name_prefix="manyworld-writer")
            if self._offload_mode == "always"
            else None
        )
        self.population_scenario = None
        self.gateway = Gateway(store, cfg, completion_guard=completion_guard)
        self.gateway._world_state = self.economy.world_state
        self.runtime = AgentRuntime(
            self.economy, self.gateway, config,
            commons_factory=CommonsService,
            writer_executor=self._writer_executor,
        )
        self.commons = CommonsService(self.economy, self.runtime.mem)
        self.communication_delivery = CommunicationDelivery(store, config)
        self.metrics = Metrics(
            self.economy, semantics_version=self.engine_semantics_version)
        self.shocks = Shocks(self.economy, config)
        self.newsroom = Newsroom(self.economy, self.gateway, config, self.shocks)
        self.conversations = Conversations(self.economy, self.gateway, config)
        self.oracle = Oracle(self.economy, self.gateway, config)

        self.status = "created"      # created|running|paused|halted|finished
        self.speed_delay_s = float(config.get("speed_delay_s", 0.0))
        self.checkpoint_every = int(config.get("checkpoint_every", 10))
        self.resource_guard = dict(config.get("resource_guard", {}) or {})
        self._pause_requested = False
        self._stop_requested = False
        self._shared_store_server = False
        self._last_engine_prng_raw = None
        self._last_persona_prng_raw = None
        self._last_lifecycle_prng_raw = None
        self._last_engine_prng_json: Optional[str] = None
        self._last_lifecycle_prng_json: Optional[str] = None
        # Pause and Stop must be able to wake the world out of its inter-tick
        # speed delay instead of waiting for the whole delay to elapse.
        self._wake_event = asyncio.Event()
        # Tick whose pause checkpoint ``_pause_safely`` already wrote, so the
        # run loop's teardown does not copy the database a second time.
        self._pause_checkpoint_tick: Optional[int] = None
        self.last_report_path: Optional[str] = None
        self.last_pause_reason: Optional[dict] = None
        self.on_tick: Optional[Callable[[int, dict], None]] = None  # dashboard hook
        self.on_event: Optional[Callable[[dict], None]] = None

    # ── lifecycle of a run ───────────────────────────────────────────────────
    def initialize(self) -> None:
        """Genesis for a fresh run (no-op if already initialised)."""
        if self.store.scalar("SELECT COUNT(*) FROM agents", default=0):
            self.economy.production_network.validate_existing()
            self.economy.housing.check_invariants()
            if 12 <= self.engine_semantics_version < 20:
                # Preserve legacy replay. New semantics resume the committed
                # city; recalculating it here can apply later ownership to the
                # previous day's work and occupancy.
                self.economy.city.initialize(self.store.tick)
                self.economy.urban.initialize(self.store.tick)
                self.store.commit()
            operational_log(logger, logging.DEBUG, "world.initialize.skipped",
                            run_id=self.gateway.run_id, tick=self.store.tick)
            return
        with self.store.savepoint("world_initialize"):
            # Fresh R21 runs ingest verified supports before genesis. Replays remove
            # the mutable manifest path and restore these rows from the source DB.
            if self.config.get("dataset_manifest"):
                from research.datasets import ingest_manifest
                ingest_manifest(self.store, self.config["dataset_manifest"])
            from research.r21 import R21Calibration
            calibration = R21Calibration(
                self.store, self.config, int(self.config.get("seed", 42)))
            Genesis(
                self.economy, self.config, self.persona_prng,
                calibration=calibration).build()
            if self.config.get("behavioral_fixture", {}).get("enabled"):
                from world.behavioral_fixture import BehavioralFixtureSeeder
                BehavioralFixtureSeeder(self.economy, self.config).seed()
            if self.config.get("spec_closure_fixture", {}).get("enabled"):
                from world.spec_closure_fixture import SpecClosureFixtureSeeder
                SpecClosureFixtureSeeder(self.economy, self.config).seed()
            from engine.personal_names import assign_personal_names
            assign_personal_names(self.store, self.config, 0)
            self.economy.cognition.seed_world(0)
            self.economy.education.initialize()
            self.economy.production_network.initialize()
            self.shocks.load_from_config()
            self.economy.packs.run_phase_hook("on_initialize", self.economy)
            ok, diag = self.economy.ledger.reconcile()
            if not ok:
                raise ReconciliationError(f"genesis does not reconcile: {diag}")
            self.metrics.snapshot(0)
            self.store.set_meta(status="paused", tick=0)
            if self.engine_semantics_version >= 7:
                # Genesis consumes the persona stream. Persist it immediately so a
                # resume before tick 1 cannot reset arrival identities.
                self._save_prng_state()
        self.store.commit()
        operational_log(logger, logging.INFO, "world.initialized",
                        run_id=self.gateway.run_id, seed=self.config.get("seed", 42),
                        agents=self.store.scalar("SELECT COUNT(*) FROM agents", default=0))

    def close(self) -> None:
        """Release the run, writer executor, and any recorded-source handles idempotently."""
        executor = getattr(self, "_writer_executor", None)
        if executor is not None:
            self._writer_executor = None
            executor.shutdown(wait=True)
        self.gateway.close()
        self.store.close()

    def _invalidate_world_state(self) -> None:
        ws = getattr(self.economy, "world_state", None)
        if ws is not None:
            ws.invalidate()

    def _ensure_writer_executor(self) -> Optional[ThreadPoolExecutor]:
        if self._offload_mode == "never":
            return None
        executor = getattr(self, "_writer_executor", None)
        if executor is None:
            executor = ThreadPoolExecutor(
                max_workers=1, thread_name_prefix="manyworld-writer"
            )
            self._writer_executor = executor
            if hasattr(self, "runtime"):
                self.runtime._writer_executor = executor
        return executor

    async def _run_writer(self, fn, *args, force_offload: bool = False, **kwargs):
        use_executor = self._offload_mode == "always" or (
            self._offload_mode == "auto" and force_offload
        )
        executor = self._ensure_writer_executor() if use_executor else None
        if executor is None:
            res = fn(*args, **kwargs)
            try:
                await asyncio.sleep(0)
            except asyncio.CancelledError:
                raise _CancelledAfterWriterCompleted(res) from None
            return res
        loop = asyncio.get_running_loop()
        fut = (
            loop.run_in_executor(executor, functools.partial(fn, *args, **kwargs))
            if kwargs
            else loop.run_in_executor(executor, fn, *args)
        )
        try:
            return await asyncio.shield(fut)
        except asyncio.CancelledError:
            # Wait for the worker thread to finish before returning to the event
            # loop so the main thread never races on SQLite or WorldState.
            while not fut.done():
                try:
                    await asyncio.shield(fut)
                except asyncio.CancelledError:
                    pass
                except BaseException:
                    break
            if fut.cancelled():
                raise
            exc = fut.exception()
            if exc is not None:
                # Worker failed before committing; propagate its error (e.g.
                # ReconciliationError) rather than masking it with CancelledError.
                raise exc
            # Worker committed its savepoint before cancellation could interrupt it.
            raise _CancelledAfterWriterCompleted(fut.result()) from None

    def _can_batch_inference_phase_writes(self) -> bool:
        if getattr(self, "_shared_store_server", False):
            return False
        ws_cfg = self.config.get("world_state") or {}
        if not bool(ws_cfg.get("batched_commits", True)):
            return False
        if self.gateway.replay:
            return True
        from llm.adapters import MockAdapter, ScriptedAdapter
        adapters = self.gateway.adapters
        if not adapters:
            return False
        # Require EVERY registered adapter (including any unlisted fallback) to
        # be local/in-memory so a live network adapter can never be awaited
        # while a write batch savepoint is open.
        return all(
            isinstance(adapter, (ScriptedAdapter, MockAdapter))
            for adapter in adapters.values()
        )

    async def run(self, max_ticks: Optional[int] = None, *, pause_after_phase: str | None = None) -> None:
        if pause_after_phase is not None and pause_after_phase not in self.phases:
            raise ValueError("unknown pause phase")
        self.status = "running"
        self.store.set_meta(status="running")
        start_tick = self.store.tick
        # ``--ticks 0`` means "run nothing", not "run unbounded".
        end_tick = (start_tick + max_ticks) if max_ticks is not None else None
        operational_log(logger, logging.INFO, "world.run.started",
                        run_id=self.gateway.run_id, start_tick=start_tick,
                        max_ticks=max_ticks, replay=self.gateway.replay)
        resource_task = (
            asyncio.create_task(self._monitor_resources())
            if self.resource_guard.get("enabled") and not self.gateway.replay
            else None
        )
        try:
            while not self._stop_requested:
                if end_tick is not None and self.store.tick >= end_tick:
                    break
                if self._pause_requested:
                    break
                summary = (await self.step(pause_after_phase=pause_after_phase)
                           if pause_after_phase is not None else await self.step())
                if summary.get("paused"):
                    break
                if self.speed_delay_s > 0:
                    await self._sleep_between_ticks(self.speed_delay_s)
        finally:
            if resource_task is not None:
                resource_task.cancel()
                with suppress(asyncio.CancelledError):
                    await resource_task
            new_status = "halted" if self.status == "halted" else "paused"
            if self._stop_requested and new_status != "halted":
                # A Stop that raced a reconciliation halt must not relabel the
                # halted run as finished; the halt is the authoritative state.
                new_status = "finished"
            self.status = new_status
            self.store.set_meta(status=new_status)
            self._save_prng_state()
            self.store.commit()
            if self._stop_requested or self._pause_checkpoint_tick != self.store.tick:
                await self.checkpoint_async(
                    self.store.tick,
                    reason="stop" if self._stop_requested else "pause")
            self._pause_checkpoint_tick = None
            if self._stop_requested:
                meta = self.store.get_meta()
                if meta["active_tick"] is not None:
                    self.last_report_path = None
                    self.last_pause_reason = {
                        "reason": "report_deferred_partial_tick",
                        "active_tick": int(meta["active_tick"]),
                        "phase": str(meta["next_phase"] or meta["phase"] or "unknown"),
                        "detail": "finish the partial tick before generating an end-of-run report",
                    }
                    operational_log(
                        logger, logging.WARNING, "world.report.deferred",
                        run_id=self.gateway.run_id, tick=self.store.tick,
                        active_tick=int(meta["active_tick"]),
                        phase=self.last_pause_reason["phase"])
                else:
                    try:
                        from reports.generate import generate_report_async
                        # The run loop has exited and owns the only active provider
                        # workflow here, so the Stop interrupt can be retired before
                        # the separately bounded report request.
                        self.gateway.clear_interrupt()
                        self.last_report_path = await generate_report_async(
                            self.store, self,
                            out_dir=str(self.config.get("report_dir", "reports/out")))
                        operational_log(logger, logging.INFO, "world.report.generated",
                                        run_id=self.gateway.run_id, tick=self.store.tick,
                                        path=self.last_report_path)
                    except Exception as exc:
                        self.store.log_event(
                            self.store.tick, "report_failed",
                            {"error": scrub_error_text(exc)}, importance=3.0)
                        self.store.commit()
                        operational_log(logger, logging.ERROR, "world.report.failed",
                                        run_id=self.gateway.run_id, tick=self.store.tick,
                                        error_type=type(exc).__name__, error=str(exc))
            self._pause_requested = False
            operational_log(logger, logging.INFO, "world.run.finished",
                            run_id=self.gateway.run_id, start_tick=start_tick,
                            end_tick=self.store.tick, status=new_status,
                            stop_requested=self._stop_requested)

    def _resource_snapshot(self) -> dict:
        memory = psutil.virtual_memory()
        swap = psutil.swap_memory()
        process = psutil.Process()
        return {
            "system_cpu_percent": round(float(psutil.cpu_percent(interval=None)), 1),
            "system_memory_percent": round(float(memory.percent), 1),
            "available_memory_gb": round(float(memory.available) / (1024 ** 3), 2),
            "system_swap_percent": round(float(swap.percent), 1),
            "available_swap_gb": round(float(swap.free) / (1024 ** 3), 2),
            "process_rss_mb": round(float(process.memory_info().rss) / (1024 ** 2), 1),
            "global_in_flight": int(self.gateway._live_in_flight),
            "global_queue_depth": int(self.gateway._global_queue_depth()),
            "provider_in_flight": {
                name: int(gate.active)
                for name, gate in sorted(self.gateway.provider_gates.items())
            },
            "provider_queue_depth": {
                name: int(gate.queued)
                for name, gate in sorted(self.gateway.provider_gates.items())
            },
        }

    def _resource_breaches(self, sample: dict) -> list[str]:
        breaches = []
        if (float(self.resource_guard.get("max_cpu_percent", 0)) > 0
                and sample["system_cpu_percent"]
                >= float(self.resource_guard["max_cpu_percent"])):
            breaches.append("system_cpu")
        if (float(self.resource_guard.get("max_memory_percent", 0)) > 0
                and sample["system_memory_percent"]
                >= float(self.resource_guard["max_memory_percent"])):
            breaches.append("system_memory")
        if (float(self.resource_guard.get("min_available_memory_gb", 0)) > 0
                and sample["available_memory_gb"]
                <= float(self.resource_guard["min_available_memory_gb"])):
            breaches.append("available_memory")
        if (float(self.resource_guard.get("max_swap_percent", 0)) > 0
                and sample["system_swap_percent"]
                >= float(self.resource_guard["max_swap_percent"])):
            breaches.append("system_swap")
        return breaches

    async def _monitor_resources(self) -> None:
        interval_s = max(
            0.1, float(self.resource_guard.get("sample_interval_s", 5.0)))
        required = max(
            1, int(self.resource_guard.get("consecutive_breaches", 3)))
        consecutive = 0
        while self.status == "running" and not self._pause_requested:
            try:
                sample = self._resource_snapshot()
                breaches = self._resource_breaches(sample)
                consecutive = consecutive + 1 if breaches else 0
                operational_log(
                    logger, logging.INFO, "runtime.resource.sample",
                    run_id=self.gateway.run_id, tick=self.store.tick,
                    breaches=breaches, consecutive_breaches=consecutive,
                    **sample)
                if consecutive >= required:
                    self.last_pause_reason = {
                        "reason": "resource_guard",
                        "breaches": breaches,
                        **sample,
                    }
                    operational_log(
                        logger, logging.CRITICAL, "runtime.resource.limit_reached",
                        run_id=self.gateway.run_id, tick=self.store.tick,
                        consecutive_breaches=consecutive, **self.last_pause_reason)
                    self.request_pause()
                    return
            except Exception as exc:
                operational_log(
                    logger, logging.WARNING, "runtime.resource.sample_failed",
                    run_id=self.gateway.run_id, tick=self.store.tick,
                    error_type=type(exc).__name__, error=str(exc))
            await asyncio.sleep(interval_s)

    def request_pause(self) -> None:
        self._pause_requested = True
        self._wake_event.set()
        self.gateway.interrupt_pending()
        operational_log(logger, logging.INFO, "world.pause.requested",
                        run_id=self.gateway.run_id, tick=self.store.tick)

    def request_stop(self) -> None:
        self._stop_requested = True
        self._wake_event.set()
        self.gateway.interrupt_pending()
        operational_log(logger, logging.INFO, "world.stop.requested",
                        run_id=self.gateway.run_id, tick=self.store.tick)

    async def _sleep_between_ticks(self, seconds: float) -> None:
        """Honour the speed setting, but return as soon as Pause or Stop is asked."""
        self._wake_event.clear()
        if self._pause_requested or self._stop_requested:
            return
        try:
            await asyncio.wait_for(self._wake_event.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    def _persist_phase(
        self, tick: int, next_phase: str, state: dict, *, state_json: Optional[str] = None
    ) -> None:
        meta_cols = {
            "active_tick": tick,
            "next_phase": next_phase,
            "phase": next_phase,
            "phase_state_json": state_json if state_json is not None else json.dumps(state),
            "legacy_partial": 0,
            **self._prng_meta_columns(),
        }
        self.store.set_meta(**meta_cols)
        self.store.commit()

    # ── one tick ─────────────────────────────────────────────────────────────
    async def step(self, *, pause_after_phase: str | None = None, entry_guard=None) -> dict:
        # Prepared validation holds all artifact writer exclusions through this
        # entry read. Release before any normal admission/provider writes. Other
        # callers retain the same behavior and need no checkpoint guard.
        from contextlib import nullcontext
        with entry_guard if entry_guard is not None else nullcontext():
            if pause_after_phase is not None and pause_after_phase not in self.phases:
                raise ValueError("unknown pause phase")
            meta = self.store.get_meta()
        if self.storage_policy is not None and not self.gateway.replay:
            try:
                self.storage_policy.check_run(self.store.path)
                if self.storage_guard is not None:
                    await asyncio.to_thread(self.storage_guard)
            except StorageBudgetExceeded as exc:
                # Pause before acquiring an external turn or starting another
                # phase. Storage telemetry is operational, never a world event.
                self.status = "paused"
                self._pause_requested = True
                self.last_pause_reason = {"reason": "storage", **exc.as_dict()}
                self.store.set_meta(status="paused")
                self.store.commit()
                operational_log(
                    logger, logging.WARNING, "world.storage.paused",
                    run_id=self.gateway.run_id, tick=self.store.tick,
                    **exc.as_dict())
                summary = {"tick": self.store.tick, "paused": "storage",
                           "pause_reason": self.last_pause_reason,
                           "governor": self.gateway.governor.status()}
                self._notify_tick(self.store.tick, summary)
                return summary
        tick = int(meta["active_tick"]) if meta["active_tick"] is not None else int(meta["tick"]) + 1
        phase = str(meta["next_phase"] or "NIGHT_CLOSE")
        if phase not in self.phases:
            phase = "NIGHT_CLOSE"
        state = load_json(meta["phase_state_json"], {}) or {}
        startup_settings = self.config.get('entrepreneurship', {})
        save_startup_menus = (
            (self.config.get("llm", {}).get("decision_policy") or {}).get("version") == "bounded-economic-choice-v4"
            and bool(startup_settings.get('enabled', False))
            and tick >= max(0, int(startup_settings.get('activation_tick', 0))))
        persisted_key: tuple[int, str] | None = None
        persisted_state_json: str | None = None
        state_dirty = True
        batch_inference_writes = self._can_batch_inference_phase_writes()
        use_tick_commit_batch = (
            batch_inference_writes
            and pause_after_phase is None
            and self.economy.world_state is not None
        )
        tick_commit_batch: str | None = None
        tick_finalized = False
        last_safe_prng = self._capture_prng_snapshot()

        def _flush_tick_commit_batch(*, persist_frontier: bool = False) -> None:
            nonlocal tick_commit_batch
            if tick_commit_batch is not None:
                name = tick_commit_batch
                try:
                    if persist_frontier:
                        self._persist_phase(tick, phase, state)
                    self.store.end_write_batch(name, rollback=False)
                    tick_commit_batch = None
                    self.store.commit()
                except BaseException:
                    if tick_commit_batch is not None:
                        tick_commit_batch = None
                        try:
                            self.store.end_write_batch(name, rollback=True)
                        except BaseException:
                            pass
                    if self.store.conn.in_transaction:
                        try:
                            self.store.conn.execute("ROLLBACK")
                        except BaseException:
                            pass
                    raise

        async def _persist_if_changed(t: int, p: str, st: dict) -> None:
            nonlocal persisted_key, persisted_state_json, state_dirty
            if tick_commit_batch is not None:
                # Inside a single-tick commit batch, intermediate run_meta
                # checkpoints stay invisible until commit and are written once
                # on tick completion (or immediately in _flush_tick_commit_batch
                # if any exception/pause interrupts the tick).
                return
            key = (int(t), str(p))
            if not state_dirty and persisted_key == key:
                return
            if not state_dirty and persisted_state_json is not None:
                cached_json = persisted_state_json
                try:
                    await self._run_writer(
                        lambda: self._persist_phase(t, p, st, state_json=cached_json)
                    )
                except _CancelledAfterWriterCompleted:
                    persisted_key = key
                    raise asyncio.CancelledError() from None
                persisted_key = key
                return
            def _serialize_and_persist() -> str:
                sj = json.dumps(st)
                if persisted_key == key and persisted_state_json == sj:
                    return sj
                self._persist_phase(t, p, st, state_json=sj)
                return sj
            try:
                persisted_state_json = await self._run_writer(_serialize_and_persist)
            except _CancelledAfterWriterCompleted as completed:
                persisted_state_json = completed.result
                persisted_key = key
                state_dirty = False
                raise asyncio.CancelledError() from None
            persisted_key = key
            state_dirty = False

        # Collect online external turns BEFORE opening any tick write batch so
        # pre-loop errors or cancellations can never leak a SQLite savepoint.
        if meta["active_tick"] is None and self.engine_semantics_version >= 9:
            await self.runtime.external.collect_online_turns(tick)

        t0 = time.time()
        decisions_count = len(state.get("decisions", []))
        try:
            if use_tick_commit_batch:
                tick_commit_batch = self.store.begin_write_batch(
                    f"tick_{tick}_commit_batch"
                )
            if meta["active_tick"] is None:
                if tick_commit_batch is not None:
                    self.store.set_meta(active_tick=tick, next_phase=phase, phase=phase)
                else:
                    await _persist_if_changed(tick, phase, state)
            elif meta["legacy_partial"] and phase == "MEMORY":
                state["observations_captured"] = bool(self.store.scalar(
                    "SELECT COUNT(*) FROM memories WHERE tick=? AND kind='observation'",
                    (tick,), default=0))
                state_dirty = True
                await _persist_if_changed(tick, phase, state)

            for index in range(self.phases.index(phase), len(self.phases)):
                phase = self.phases[index]
                await _persist_if_changed(tick, phase, state)
                last_safe_prng = self._capture_prng_snapshot()
                cancel_after_phase = False
                phase_started = time.perf_counter()
                operational_log(
                    logger, logging.INFO, "world.phase.started",
                    run_id=self.gateway.run_id, tick=tick, phase=phase)
                if phase == "NIGHT_CLOSE":
                    def _run_night_close():
                        with self.store.savepoint(f"tick_{tick}_night_close"):
                            self._phase_night_close(tick)
                    try:
                        await self._run_writer(
                            _run_night_close,
                            force_offload=self._last_night_close_ms >= self._offload_threshold_ms,
                        )
                    except _CancelledAfterWriterCompleted:
                        cancel_after_phase = True
                    except ReconciliationError as exc:
                        # The savepoint rolled NIGHT_CLOSE back; restore PRNG
                        # state first, then flush any prior batched frontier and
                        # record the halt checkpoint.
                        self._restore_prng_snapshot(last_safe_prng)
                        _flush_tick_commit_batch(persist_frontier=True)
                        self.restore_prng_state()
                        self._record_reconciliation_halt(
                            tick, "NIGHT_CLOSE", getattr(exc, "diagnostic", {}))
                        raise
                    finally:
                        self._last_night_close_ms = (time.perf_counter() - phase_started) * 1000.0
                        self._invalidate_world_state()
                elif phase == "INBOX_DELIVERY":
                    try:
                        with self.store.savepoint(f"tick_{tick}_inbox_delivery"):
                            self.communication_delivery.deliver_due(tick)
                    finally:
                        self._invalidate_world_state()
                    try:
                        await asyncio.sleep(0)
                    except asyncio.CancelledError:
                        cancel_after_phase = True
                elif phase == "MORNING":
                    if self.gateway.governor.should_pause():
                        raise BudgetExceeded("world budget exhausted before MORNING")
                    batch_name = (
                        self.store.begin_write_batch(f"tick_{tick}_morning_batch")
                        if batch_inference_writes
                        else None
                    )
                    try:
                        if self.engine_semantics_version >= 7:
                            await self.runtime.enrich_pending_arrivals(tick)
                        decisions = await self.runtime.decide_all(tick)
                        if self.engine_semantics_version >= 9:
                            self.runtime.external.restore_replay_after_morning(tick)
                        state["decisions"] = decisions
                        if save_startup_menus:
                            state['startup_authorizations'] = capture_startup_authorizations(
                                tick, getattr(self.economy, '_startup_action_authorizations', {}))
                        state_dirty = True
                        decisions_count = len(decisions)
                    except BaseException as exc:
                        if batch_name is not None:
                            rollback = not isinstance(
                                exc, (BudgetExceeded, ProviderUnavailable, GatewayInterrupted)
                            )
                            self.store.end_write_batch(batch_name, rollback=rollback)
                        raise
                    else:
                        if batch_name is not None:
                            self.store.end_write_batch(batch_name, rollback=False)
                    finally:
                        self._invalidate_world_state()
                elif phase == "EXECUTION":
                    def _run_execution():
                        with self.store.savepoint(f"tick_{tick}_execution"):
                            if save_startup_menus:
                                self.economy._startup_action_authorizations = restore_startup_authorizations(
                                    tick, state.get('startup_authorizations'))
                            self.runtime.execute_decisions(tick, state.get("decisions", []))
                    try:
                        await self._run_writer(
                            _run_execution,
                            force_offload=len(state.get("decisions", [])) > 200,
                        )
                    except _CancelledAfterWriterCompleted:
                        cancel_after_phase = True
                    finally:
                        self._invalidate_world_state()
                elif phase == "MARKET":
                    try:
                        with self.store.savepoint(f"tick_{tick}_market"):
                            self._phase_market(tick)
                    finally:
                        self._invalidate_world_state()
                    try:
                        await asyncio.sleep(0)
                    except asyncio.CancelledError:
                        cancel_after_phase = True
                elif phase == "NEWSROOM":
                    batch_name = (
                        self.store.begin_write_batch(f"tick_{tick}_newsroom_batch")
                        if batch_inference_writes
                        else None
                    )
                    try:
                        await self.newsroom.publish(tick)
                    except BaseException as exc:
                        if batch_name is not None:
                            rollback = not isinstance(
                                exc, (BudgetExceeded, ProviderUnavailable, GatewayInterrupted)
                            )
                            self.store.end_write_batch(batch_name, rollback=rollback)
                        raise
                    else:
                        if batch_name is not None:
                            self.store.end_write_batch(batch_name, rollback=False)
                    finally:
                        self._invalidate_world_state()
                elif phase == "EVENING":
                    if "conversation_pairs" not in state:
                        if self.engine_semantics_version >= 24:
                            with self.store.savepoint(f"tick_{tick}_rental_evening"):
                                self.economy.city.refresh_paid_evening_presence(tick)
                        planned_pairs = self.conversations.plan_pairs(tick)
                        state["conversation_pairs"] = [
                            list(pair) for pair in planned_pairs]
                        state_dirty = True
                        last_safe_prng = self._capture_prng_snapshot()
                        await _persist_if_changed(tick, phase, state)
                        await asyncio.sleep(0)
                    pairs = [tuple(pair) for pair in state["conversation_pairs"]]
                    batch_name = (
                        self.store.begin_write_batch(f"tick_{tick}_evening_batch")
                        if batch_inference_writes
                        else None
                    )
                    try:
                        await self.conversations.evening(tick, pairs=pairs)
                    except BaseException as exc:
                        if batch_name is not None:
                            rollback = not isinstance(
                                exc, (BudgetExceeded, ProviderUnavailable, GatewayInterrupted)
                            )
                            self.store.end_write_batch(batch_name, rollback=rollback)
                            if rollback:
                                self.conversations.reload_history()
                        raise
                    else:
                        if batch_name is not None:
                            self.store.end_write_batch(batch_name, rollback=False)
                    finally:
                        self._invalidate_world_state()
                elif phase == "MEMORY":
                    if not state.get("observations_captured"):
                        with self.store.savepoint(f"tick_{tick}_observations"):
                            self.runtime.capture_event_observations(tick)
                        state["observations_captured"] = True
                        state_dirty = True
                        last_safe_prng = self._capture_prng_snapshot()
                        await _persist_if_changed(tick, phase, state)
                        await asyncio.sleep(0)
                    batch_name = (
                        self.store.begin_write_batch(f"tick_{tick}_memory_batch")
                        if batch_inference_writes
                        else None
                    )
                    try:
                        await self.runtime.compress_memories(tick)
                    except BaseException as exc:
                        if batch_name is not None:
                            rollback = not isinstance(
                                exc, (BudgetExceeded, ProviderUnavailable, GatewayInterrupted)
                            )
                            self.store.end_write_batch(batch_name, rollback=rollback)
                        raise
                    else:
                        if batch_name is not None:
                            self.store.end_write_batch(batch_name, rollback=False)
                    finally:
                        self._invalidate_world_state()
                elif phase == "FINALIZE":
                    try:
                        with self.store.savepoint(f"tick_{tick}_finalize"):
                            self._phase_finalize(tick)
                    except ReconciliationError as exc:
                        self._restore_prng_snapshot(last_safe_prng)
                        _flush_tick_commit_batch(persist_frontier=True)
                        self.restore_prng_state()
                        self._record_reconciliation_halt(
                            tick, "FINALIZE", getattr(exc, "diagnostic", {}))
                        raise
                    finally:
                        self._invalidate_world_state()
                    try:
                        await asyncio.sleep(0)
                    except asyncio.CancelledError:
                        cancel_after_phase = True

                # Phase completed atomically; advance safe PRNG & frontier
                # before honoring any deferred cancellation.
                last_safe_prng = self._capture_prng_snapshot()
                operational_log(
                    logger, logging.INFO, "world.phase.completed",
                    run_id=self.gateway.run_id, tick=tick, phase=phase,
                    duration_ms=round(
                        (time.perf_counter() - phase_started) * 1000.0, 2))
                if index + 1 < len(self.phases):
                    phase = self.phases[index + 1]
                    if cancel_after_phase:
                        if tick_commit_batch is not None:
                            _flush_tick_commit_batch(persist_frontier=True)
                        else:
                            self._persist_phase(tick, phase, state)
                        raise asyncio.CancelledError()
                    await _persist_if_changed(tick, phase, state)
                else:
                    self.store.set_meta(
                        tick=tick, active_tick=None, next_phase="NIGHT_CLOSE",
                        phase=self.phases[-1], phase_state_json="{}", legacy_partial=0,
                        **self._prng_meta_columns())
                    self.store.commit()
                    tick_finalized = True
                    persisted_key = None
                    persisted_state_json = None
                    state_dirty = True
                    if cancel_after_phase:
                        if tick_commit_batch is not None:
                            _flush_tick_commit_batch(persist_frontier=False)
                        raise asyncio.CancelledError()

                if self.phases[index] == pause_after_phase:
                    # Pause only after the atomic phase and its next frontier
                    # are committed. Queued decisions remain owned by that day.
                    self.request_pause()
                    if self.store.active_tick is not None:
                        return {"tick": self.store.tick, "active_tick": tick,
                                "phase": self.store.next_phase, "paused": "phase_boundary"}

            summary = {"tick": tick, "wall_s": round(time.time() - t0, 3),
                       "decisions": decisions_count,
                       "governor": self.gateway.governor.status()}
            self._record_runtime_tick(tick, summary)
            if tick_commit_batch is not None:
                wal_path = f"{self.store.path}-wal"
                try:
                    wal_near_checkpoint = os.path.getsize(wal_path) >= 64_000_000
                except OSError:
                    wal_near_checkpoint = False
                try:
                    await self._run_writer(
                        _flush_tick_commit_batch,
                        force_offload=wal_near_checkpoint,
                    )
                except _CancelledAfterWriterCompleted:
                    raise asyncio.CancelledError() from None
            if self.checkpoint_every and tick % self.checkpoint_every == 0:
                await self.checkpoint_async(tick)
            operational_log(logger, logging.INFO, "world.tick.completed",
                            run_id=self.gateway.run_id, tick=tick, phase=phase,
                            wall_s=summary["wall_s"], decisions=decisions_count)
            self._notify_tick(tick, summary)
            return summary
        except BudgetExceeded as exc:
            _flush_tick_commit_batch(persist_frontier=True)
            return await self._pause_safely(
                tick, phase, "budget", self.gateway.governor.status(), t0,
                detail=str(exc))
        except ProviderUnavailable as exc:
            _flush_tick_commit_batch(persist_frontier=True)
            return await self._pause_safely(
                tick, phase, "provider", exc.as_dict(), t0,
                detail=str(exc))
        except GatewayInterrupted as exc:
            _flush_tick_commit_batch(persist_frontier=True)
            summary = {
                "tick": self.store.tick,
                "active_tick": tick,
                "phase": phase,
                "interrupted": "stop" if self._stop_requested else "pause",
                "detail": str(exc),
                "governor": self.gateway.governor.status(),
            }
            self._notify_tick(self.store.tick, summary)
            return summary
        except BaseException:
            # A transactional phase rolled its database work back to the
            # phase-start snapshot, but the in-memory PRNGs kept the numbers
            # they had already drawn. Restore the phase-start PRNG snapshot
            # BEFORE flushing any batched frontier so neither in-memory PRNGs
            # nor run_meta retain post-rollback draws.
            self._restore_prng_snapshot(last_safe_prng)
            if tick_commit_batch is not None:
                _flush_tick_commit_batch(persist_frontier=not tick_finalized)
            else:
                self.restore_prng_state()
            raise

    def _record_runtime_tick(self, tick: int, summary: dict) -> None:
        """Persist host/provider timing as non-authoritative acceptance evidence."""
        if self.engine_semantics_version < 11:
            return
        attempts = self.store.query_one(
            "SELECT COUNT(*) attempts,"
            "SUM(CASE WHEN outcome='success' THEN 1 ELSE 0 END) successes,"
            "SUM(CASE WHEN outcome<>'success' THEN 1 ELSE 0 END) failures,"
            "SUM(fallback_used) fallbacks,SUM(rate_limited) rate_limits "
            "FROM llm_attempts WHERE tick=?", (int(tick),))
        runtime = self.gateway.runtime_status()
        global_runtime = runtime["global"]
        self.store.execute(
            "INSERT OR REPLACE INTO runtime_tick_stats("
            "tick,wall_ms,decisions,llm_attempts,llm_successes,llm_failures,"
            "fallbacks,rate_limits,peak_live_in_flight,peak_queue_depth) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                int(tick), round(float(summary.get("wall_s", 0.0)) * 1000.0, 3),
                max(0, int(summary.get("decisions", 0))),
                int(attempts["attempts"] or 0), int(attempts["successes"] or 0),
                int(attempts["failures"] or 0), int(attempts["fallbacks"] or 0),
                int(attempts["rate_limits"] or 0),
                int(global_runtime["peak_in_flight"]),
                int(global_runtime["peak_queue_depth"]),
            ),
        )
        self.store.commit()

    def _notify_tick(self, tick: int, summary: dict) -> None:
        if self.on_tick:
            try:
                self.on_tick(tick, summary)
            except Exception as exc:
                operational_log(logger, logging.WARNING, "world.tick_callback.failed",
                                run_id=self.gateway.run_id, tick=tick,
                                error_type=type(exc).__name__, error=str(exc))

    async def _pause_safely(self, tick: int, phase: str, reason: str, payload: dict,
                      started_at: float, *, detail: str = "") -> dict:
        """Commit a consistent partial tick and a durable, resumable pause record."""
        ok, diag = self.economy.ledger.reconcile()
        if not ok:
            self.status = "halted"
            self.store.log_event(tick, "reconciliation_failure", diag,
                                 phase=phase, importance=5.0)
            self.store.set_meta(
                status="halted", active_tick=tick, next_phase=phase, phase=phase)
            self.store.commit()
            await self.checkpoint_async(self.store.tick, reason="halt")
            operational_log(logger, logging.CRITICAL, "world.reconciliation.failed",
                            run_id=self.gateway.run_id, tick=tick, phase=phase,
                            pause_reason=reason, diagnostic=diag)
            raise ReconciliationError(
                f"tick {tick}: books failed while pausing after {reason}: {diag}")

        event_kind = "budget_pause" if reason == "budget" else "provider_pause"
        event_payload = {**payload, "phase": phase, "detail": detail[:500]}
        self.status = "paused"
        self._pause_requested = True
        self.last_pause_reason = {"reason": reason, **event_payload}
        self.store.log_event(tick, event_kind, event_payload, phase=phase, importance=4.5)
        self.store.set_meta(
            status="paused", active_tick=tick, next_phase=phase, phase=phase)
        self._save_prng_state()
        self.store.commit()
        # Off-loop copy: this pause can happen inside a served run, where a
        # blocking copy would take every dashboard reader down with it.
        await self.checkpoint_async(self.store.tick, reason=event_kind)
        self._pause_checkpoint_tick = self.store.tick
        operational_log(logger, logging.WARNING, "world.pause.completed",
                        run_id=self.gateway.run_id, tick=tick, phase=phase,
                        reason=reason, detail=detail)
        summary = {
            "tick": self.store.tick, "active_tick": tick,
            "wall_s": round(time.time() - started_at, 3),
            "decisions": 0, "paused": reason, "phase": phase,
            "pause_reason": self.last_pause_reason,
            "governor": self.gateway.governor.status(),
        }
        self._notify_tick(self.store.tick, summary)
        return summary

    # ── phases ───────────────────────────────────────────────────────────────
    def _record_reconciliation_halt(self, tick: int, phase: str, diag: dict) -> None:
        self.status = "halted"
        self.store.log_event(
            tick, "reconciliation_failure", diag,
            phase=phase, importance=5.0)
        self.store.set_meta(
            status="halted", active_tick=tick,
            next_phase=phase, phase=phase)
        self.store.commit()
        self.checkpoint(self.store.tick, reason="halt")

    def _phase_night_close(self, tick: int) -> None:
        e = self.economy
        if self.runtime.inventory_audit is not None:
            self.runtime.inventory_audit.open_tick(tick)
        # A legacy semantics-7 run may opt into a forward-only supply recovery.
        # Its one-time endowment is a normal balanced ledger transaction and is
        # applied before payroll/production at the configured untouched tick.
        self._apply_supply_recovery_recapitalization(tick)
        self._enforce_workforce_recovery_job_floor(tick)
        if 12 <= self.engine_semantics_version < 18:
            # Fixed-slot presence is resolved before production. An office
            # appointment removes a worker from output, but not from payroll.
            e.city.run_nightly(tick)
        # Interest on savings (annual rate ≈ policy - 200bps, floored at 0).
        self._accrue_savings_interest(tick)
        # Loan payments + defaults.
        e.bank.process_due_loans(tick)
        # Payroll.
        if self.engine_semantics_version < 18:
            e.firms.process_payroll(tick)
        # Production.
        if self.engine_semantics_version < 18:
            e.firms.produce(tick)
        # Lifecycle draws (illness, deaths + estates, aging, retirement, births).
        from engine.education import EducationError
        try:
            e.lifecycle.run_nightly(tick)
        except EducationError as error:
            raise ReconciliationError(f"tick {tick} NIGHT_CLOSE: {error}") from error
        # Government: unemployment benefits + periodic elections (P1 R12).
        e.gov.run_nightly(tick)
        # VC portfolio sweep: write-offs + stale pitches (P1 R13).
        e.vc.run_nightly(tick)
        # v2 legal kernel: activate contracts, detect due breaches, and expire orders.
        if self.engine_semantics_version >= 4:
            e.legal.run_nightly(tick)
            e.information.run_nightly(tick)
            e.politics.run_nightly(tick)
            if self.engine_semantics_version >= 5:
                e.regions.run_nightly(tick)
        if self.engine_semantics_version >= 17:
            e.families.run_nightly(tick)
        if self.engine_semantics_version >= 11:
            e.cognition.run_nightly(tick)
        # Arrivals due today (stable population).
        self._spawn_due_arrivals(tick)
        from engine.personal_names import assign_personal_names
        assign_personal_names(self.store, self.config, tick)
        # Bank liquidity check: any open bank below required reserves seeks support.
        if self.engine_semantics_version < 18:
            self._bank_liquidity_sweep(tick)
        # Shock evaluation.
        self.shocks.evaluate(tick)
        if self.engine_semantics_version >= 15:
            e.households.register_new_people(tick)
            e.households.reconcile_residence(tick)
            e.households.reconcile_custody(tick)
        if self.engine_semantics_version >= 20:
            e.legal_representation.reconcile(tick)
            e.business_control.refresh_custody(tick)
            if e.packs.is_enabled("estates"):
                e.project_rights.refresh(tick)
        if self.engine_semantics_version >= 18:
            # Resolve population and location before allocating this day's time.
            e.city.run_nightly(tick)
            e.daily_time.prepare_day(tick)
            try:
                e.education.settle_day(tick)
            except EducationError as error:
                raise ReconciliationError(f"tick {tick} NIGHT_CLOSE: {error}") from error
            e.firms.process_payroll(tick)
            from engine.production_network import ProductionError
            try:
                e.firms.produce(tick)
            except ProductionError as error:
                raise ReconciliationError(f"tick {tick} NIGHT_CLOSE: {error}") from error
            self._bank_liquidity_sweep(tick)
        if self.engine_semantics_version < 2:
            # Markerless historical databases retain their original tick contract.
            self.metrics.snapshot(tick)
            self.oracle.resolve_open(tick)
        self.economy.ballots.open_day(tick)
        self.economy.packs.run_phase_hook("on_night_close", self.economy, tick)
        # Reconcile scheduled/opening mechanics before any LLM decisions.
        self._assert_reconciled(tick, "NIGHT_CLOSE")

    def _apply_supply_recovery_recapitalization(self, tick: int) -> None:
        firms_config = self.config.get("firms", {})
        activation_tick = firms_config.get(
            "workforce_recovery_recapitalization_tick")
        if activation_tick is None or int(tick) < int(activation_tick):
            return
        if self.store.query_one(
                "SELECT 1 FROM events "
                "WHERE kind='supply_recovery_recapitalization_applied' LIMIT 1"):
            return

        target_headcount = max(0, int(firms_config.get(
            "workforce_recovery_target_headcount",
            firms_config.get("target_headcount", 0),
        )))
        capital_per_worker = max(0, int(firms_config.get(
            "workforce_recovery_capital_per_worker_cents", 0)))
        target_capital = target_headcount * capital_per_worker
        excluded = [
            str(value).strip().lower()
            for value in firms_config.get(
                "workforce_recovery_excluded_sectors",
                ["health", "insurance"],
            )
        ]
        where = "status IN ('private','listed')"
        params: list[object] = []
        if excluded:
            where += (
                " AND lower(COALESCE(sector,'')) NOT IN ("
                + ",".join("?" for _ in excluded)
                + ")"
            )
            params.extend(excluded)
        eligible = self.store.query(
            "SELECT id,account_id,currency_code,sector FROM firms "
            f"WHERE {where} ORDER BY id",
            params,
        )

        total_endowment = 0
        funded_firms = 0
        for firm in eligible:
            account_id = int(firm["account_id"])
            previous_balance = self.economy.ledger.balance(account_id)
            shortfall = max(0, target_capital - previous_balance)
            if shortfall <= 0:
                continue
            currency = str(firm["currency_code"] or "USD")
            external = self.economy.ledger.system_account(
                SYS_EXTERNAL, currency_code=currency)
            self.economy.ledger.post(
                tick,
                "supply_recovery_recapitalization",
                [
                    Leg(account_id, shortfall, "legacy operating-capital correction"),
                    Leg(external, -shortfall, "external recovery endowment"),
                ],
                memo=f"forward-only supply recovery firm {int(firm['id'])}",
            )
            self.store.log_event(
                tick,
                "supply_recovery_recapitalized",
                {
                    "firm_id": int(firm["id"]),
                    "sector": str(firm["sector"] or ""),
                    "currency_code": currency,
                    "previous_balance_cents": previous_balance,
                    "target_balance_cents": target_capital,
                    "endowment_cents": shortfall,
                    "source_account": SYS_EXTERNAL,
                },
                phase="NIGHT_CLOSE",
                subject_type="firm",
                subject_id=int(firm["id"]),
                importance=2.5,
            )
            total_endowment += shortfall
            funded_firms += 1

        self.store.log_event(
            tick,
            "supply_recovery_recapitalization_applied",
            {
                "activation_tick": int(activation_tick),
                "eligible_firms": len(eligible),
                "funded_firms": funded_firms,
                "target_headcount": target_headcount,
                "capital_per_worker_cents": capital_per_worker,
                "target_balance_cents": target_capital,
                "total_endowment_cents": total_endowment,
                "excluded_sectors": excluded,
            },
            phase="NIGHT_CLOSE",
            importance=3.0,
        )

    def _enforce_workforce_recovery_job_floor(self, tick: int) -> None:
        firms_config = self.config.get("firms", {})
        activation_tick = firms_config.get(
            "workforce_recovery_wage_floor_activation_tick")
        operational_tick = firms_config.get(
            "workforce_recovery_operational_activation_tick")
        if (
            activation_tick is None
            or operational_tick is None
            or tick < int(activation_tick)
        ):
            return
        minimum_wage = max(0, int(firms_config.get(
            "workforce_recovery_min_wage_cents", 0)))
        excluded = {
            str(value).strip().lower()
            for value in firms_config.get(
                "workforce_recovery_excluded_sectors",
                ["health", "insurance"],
            )
        }
        rows = self.store.query(
            "SELECT j.id,j.firm_id,j.wage_cents,f.sector "
            "FROM jobs j JOIN firms f ON f.id=j.firm_id "
            "WHERE j.status='open' AND j.tick>=? AND j.wage_cents<? "
            "AND f.status IN ('private','listed') ORDER BY j.id",
            (int(operational_tick), minimum_wage),
        )
        for job in rows:
            if str(job["sector"] or "").strip().lower() in excluded:
                continue
            job_id = int(job["id"])
            application_count = int(self.store.scalar(
                "SELECT COUNT(*) FROM applications WHERE job_id=? "
                "AND state IN ('pending','negotiating')",
                (job_id,),
                default=0,
            ))
            self.store.execute(
                "UPDATE job_offers SET status='expired',decided_tick=? "
                "WHERE status='pending' AND application_id IN "
                "(SELECT id FROM applications WHERE job_id=?)",
                (tick, job_id),
            )
            self.store.execute(
                "UPDATE applications SET state='rejected' "
                "WHERE job_id=? AND state IN ('pending','negotiating')",
                (job_id,),
            )
            self.store.update("jobs", job_id, status="closed")
            self.store.log_event(
                tick,
                "workforce_recovery_job_floor_enforced",
                {
                    "job_id": job_id,
                    "firm_id": int(job["firm_id"]),
                    "sector": str(job["sector"] or ""),
                    "posted_wage_cents": int(job["wage_cents"]),
                    "minimum_wage_cents": minimum_wage,
                    "applications_rejected": application_count,
                },
                phase="NIGHT_CLOSE",
                subject_type="job",
                subject_id=job_id,
                importance=2.0,
            )

    def _phase_finalize(self, tick: int) -> None:
        self.economy.ballots.close_day(tick)
        if self.engine_semantics_version >= 12:
            # Civic maintenance stays inside the existing single-writer phase.
            self.economy.city.finalize(tick)
        if self.engine_semantics_version >= 15:
            self.economy.households.register_new_people(tick)
            self.economy.households.reconcile_residence(tick)
            self.economy.households.reconcile_custody(tick)
            from engine.households import HouseholdError
            try:
                self.economy.households.record_census(tick)
            except HouseholdError as error:
                raise ReconciliationError(f"tick {tick} FINALIZE: {error}") from error
        self.economy.urban.finalize(tick)
        from engine.education import EducationError
        try:
            with self.store.event_phase_override("FINALIZE"):
                self.economy.education.reconcile(tick, end_of_day=True)
        except EducationError as error:
            raise ReconciliationError(f"tick {tick} FINALIZE: {error}") from error
        self.economy.packs.run_phase_hook("on_finalize", self.economy, tick)
        if self.engine_semantics_version >= 24:
            from engine.production_network import ProductionError
            try:
                self.economy.city.finalize_housing(tick)
            except ProductionError as error:
                raise ReconciliationError(f"tick {tick} FINALIZE: {error}") from error
        # Tick-T metrics describe the completed day, including its settled actions.
        self.metrics.snapshot(tick)
        # Predictions resolve against completed-day state.
        self.oracle.resolve_open(tick)
        # The completed-tick invariant includes every action settled today.
        self._assert_reconciled(tick, "FINALIZE")
        if self.runtime.inventory_audit is not None:
            self.runtime.inventory_audit.close_tick(tick)
        if self.engine_semantics_version >= 8:
            domains = [
                "summary", "events", "communications", "causal", "snapshot",
            ]
            if self.engine_semantics_version >= 12:
                domains.extend(["city", "attention"])
            self.store.execute(
                "INSERT OR IGNORE INTO projection_commits (tick,phase,domains_json) "
                "VALUES (?,'FINALIZE',?)",
                (
                    int(tick),
                    json.dumps(domains, separators=(",", ":")),
                ),
            )

    def _assert_reconciled(self, tick: int, phase: str) -> None:
        if self.engine_semantics_version >= 20:
            from engine.business_control import BusinessControlError
            try:
                self.economy.business_control.check_invariants()
            except BusinessControlError as error:
                raise ReconciliationError(f"tick {tick} {phase}: {error}") from error
        if self.engine_semantics_version >= 19:
            from engine.estates import EstateError
            try:
                if self.economy.packs.is_enabled("estates"):
                    self.economy.cash_estates.check_invariants()
                    if self.engine_semantics_version >= 20:
                        self.economy.estate_cases.check_invariants()
                        self.economy.project_rights.check_invariants()
                if self.engine_semantics_version >= 20:
                    self.economy.legal_awards.check_invariants()
            except EstateError as error:
                raise ReconciliationError(f"tick {tick} {phase}: {error}") from error
        if self.engine_semantics_version >= 18:
            from engine.daily_time import TimeBudgetError
            from engine.earned_wages import WageClaimError
            from engine.education import EducationError
            from engine.production_network import ProductionError
            try:
                self.economy.daily_time.check_invariants()
                self.economy.earned_wages.check_invariants()
                self.economy.education.check_invariants(tick=tick)
                self.economy.production_network.check_invariants(tick=tick)
                self.economy.housing.check_invariants(
                    tick=tick, completed_through=tick if phase == "FINALIZE" else self.store.tick)
            except (TimeBudgetError, WageClaimError, EducationError, ProductionError) as error:
                raise ReconciliationError(f"tick {tick} {phase}: {error}") from error
        if self.engine_semantics_version >= 15:
            from engine.households import HouseholdError
            try:
                self.economy.households.check_invariants(tick)
            except HouseholdError as error:
                raise ReconciliationError(f"tick {tick} {phase}: {error}") from error
        self.economy.packs.run_phase_hook("on_reconcile", self.economy, tick, phase)
        ok, diag = self.economy.ledger.reconcile()
        if not ok:
            dump_path = Path(self.store.path).with_suffix(f".halt_t{tick}.json")
            dump_path.write_text(json.dumps(diag, indent=2))
            exc = ReconciliationError(
                f"tick {tick} {phase}: books do not reconcile → {dump_path}")
            exc.diagnostic = diag
            raise exc

    def _accrue_savings_interest(self, tick: int) -> None:
        rate_bps = max(0, self.economy.policy_rate_bps() - 200)
        if rate_bps <= 0:
            return
        daily = rate_bps / 10000.0 / 365.0
        rows = self.store.query_tuples(
            "SELECT a.id, a.balance_cents, b.equity_account_id "
            "FROM accounts a JOIN banks b ON b.id=a.bank_id "
            "WHERE a.kind='savings' AND a.balance_cents>0 AND b.status='open'"
        )
        transfers: list[tuple[int, int, int]] = []
        append = transfers.append
        cap_to_equity = (
            self.economy.ledger.enforce_non_negative_balances
            and not self.economy.ledger.allow_negative_equity
        )
        remaining_equity: dict[int, int] = {}
        for acct_id, bal_cents, eq_id in rows:
            interest = int(bal_cents * daily)
            if interest <= 0:
                continue
            eq_int = int(eq_id)
            if cap_to_equity:
                if eq_int not in remaining_equity:
                    remaining_equity[eq_int] = max(0, self.economy.ledger.balance(eq_int))
                interest = min(interest, remaining_equity[eq_int])
                if interest <= 0:
                    continue
                remaining_equity[eq_int] -= interest
            # Legacy Semantics 1-20 allows equity to go negative (a weak bank);
            # Kernel v2 enforces strict non-negativity on every non-external account.
            append((int(acct_id), eq_int, interest))
        if transfers:
            self.economy.ledger.post_pair_transfers_batch(
                tick,
                "savings_interest",
                transfers,
                credit_memo="interest",
                debit_memo="interest expense",
            )

    def _bank_liquidity_sweep(self, tick: int) -> None:
        for b in self.store.query("SELECT * FROM banks WHERE status='open'"):
            bid = int(b["id"])
            cb = self.economy.central_bank_reserve_acct(
                str(b["currency_code"] or "USD"))
            required = int(self.economy.bank.deposits(bid) *
                           int(b["reserve_requirement_bps"]) / 10000)
            net_reserves = (
                self.economy.bank.reserves(bid)
                - self.economy.bank.clearing_overdraft_cents(bid)
            )
            shortfall = required - net_reserves
            if self.economy.bank.funding_policy is not None:
                shortfall = self.economy.bank.funding_shortfall(bid)
                shortfall -= self.economy.bank.capital_liquidity_support(tick, bid, shortfall)
            if shortfall > 0:
                supported = False
                if cb is not None:
                    supported = self.economy.bank.attempt_liquidity_support(
                        tick, bid, shortfall, cb,
                        require_authorized_decision=self.engine_semantics_version >= 6,
                        phase="NIGHT_CLOSE", source="night_close")
                # ``None`` is a durable semantics-6 request awaiting the normal
                # MORNING decision/EXECUTION proposal path. Only an explicit
                # legacy denial or missing central bank fails immediately.
                if supported is False:
                    self.economy.bank.fail_bank(tick, bid)
        if self.economy.bank.funding_policy is not None:
            # A later bank's interbank support must not invalidate an earlier
            # decision to retire a now-funded request. Check all live needs last.
            for row in self.store.query("SELECT id FROM banks WHERE status='open' ORDER BY id"):
                self.economy.bank.resolve_satisfied_liquidity_request(tick, row["id"], phase="NIGHT_CLOSE")

    def _phase_market(self, tick: int) -> None:
        self.economy.households.provision_children(tick)
        for f in self.store.query("SELECT id FROM firms WHERE status='listed'"):
            self.economy.exchange.match_firm(tick, int(f["id"]))
        self.economy.exchange.expire_session(tick)
        if self.engine_semantics_version >= 5:
            self.economy.regions.match_fx(tick)
        recovery = recovery_settings(self.config)
        recovery_active = (
            bool(recovery["enabled"])
            and int(tick) >= int(recovery["activation_tick"])
        )
        self.economy.labor.expire_stale_jobs(
            tick,
            terminalize_stale_applications=recovery_active,
            phase="MARKET")
        # Expire stale pending loan applications (older than a week).
        self.store.execute(
            "UPDATE loan_applications SET status='expired' WHERE status='pending' AND tick < ?",
            (tick - 7,))
        self.economy.packs.run_phase_hook("on_market", self.economy, tick)

    # ── arrivals (R11: minted from population_inflow, visible + conserved) ────
    def _spawn_due_arrivals(self, tick: int) -> None:
        due_ids = self.economy.lifecycle.pending_arrivals(tick)
        if not due_ids:
            return
        banks = [int(r["id"]) for r in self.store.query("SELECT id FROM banks WHERE status='open'")]
        if self.engine_semantics_version >= 16:
            banks.sort()
        if not banks:
            return
        outlets = self.config.get("outlets", [{"id": 1}, {"id": 2}])
        outlet_ids = configured_outlet_ids(outlets)
        for sched_id in due_ids:
            arrival_key = None
            if self.engine_semantics_version >= 16:
                arrival_key = self.store.scalar(
                    "SELECT json_extract(payload_json,'$.random_key') FROM events WHERE id=?", (sched_id,))
                if not arrival_key:
                    raise ValueError("Semantics 16 arrival schedule lacks its random identity")
                p = sample_arrival_persona(random.Random(daily_seed(
                    int(self.config.get("seed", 42)), "arrival.persona", tick, arrival_key)), outlet_ids)
            elif self.engine_semantics_version >= 7:
                p = sample_arrival_persona(self.persona_prng, outlet_ids)
            else:
                p = sample_persona(self.persona_prng, n_outlets=len(outlets))
            external_identity = self.runtime.external.arrival_overrides(sched_id)
            # The public identity is decided once so the agents row and the
            # public arrival event never disagree about who moved to town.
            arrival_name = (
                external_identity["name"] if external_identity else p.name)
            arrival_occupation = (
                external_identity["occupation"]
                if external_identity and external_identity["occupation"]
                else p.occupation)
            region_id = self.economy.regions.region_for_new_citizen() \
                if self.economy.regions.enabled else None
            bank_rng = (random.Random(daily_seed(int(self.config.get("seed", 42)),
                        "arrival.bank", tick, arrival_key)) if arrival_key else self.engine_prng)
            bank_id = self.economy.regions.bank_for_region(banks, region_id, rng=bank_rng) \
                if self.economy.regions.enabled else bank_rng.choice(banks)
            currency = self.economy.regions.currency_for_region(region_id)
            baseline_core = (
                self.engine_semantics_version >= 7
                and bool(self.config.get("population", {}).get(
                    "baseline_citizens_core", False))
                and not self.economy.regions.enabled)
            agent_id = self.store.insert(
                "agents", name=arrival_name,
                kind="citizen", occupation=arrival_occupation,
                age=max(20, min(55, p.age)), health="healthy", dependents=p.dependents,
                personality_json=json.dumps(p.personality), political_lean=p.political_lean,
                media_diet_json=json.dumps(p.media_diet), risk_tolerance=p.risk_tolerance,
                cadence_json=json.dumps({"act": 2, "portfolio": 7, "career": 30}),
                model_tier="citizen",
                population_tier="core" if baseline_core else "periphery",
                pinned_core=1 if baseline_core else 0, region_id=region_id,
                alive=1, retired=0, arrived_tick=tick)
            if self.engine_semantics_version >= 7:
                checking_cents = int(p.wealth_cents * 0.7)
                savings_cents = p.wealth_cents - checking_cents
            else:
                checking_cents = int(p.wealth_cents * 0.6)
                savings_cents = 0
            chk = self.economy.ledger.create_account(
                "agent", agent_id, "checking", bank_id=bank_id,
                label=f"agent:{agent_id}:checking", opening_cents=checking_cents,
                funding_label=SYS_INFLOW, tick=tick, currency_code=currency)
            if self.engine_semantics_version >= 7:
                sav = self.economy.ledger.create_account(
                    "agent", agent_id, "savings", bank_id=bank_id,
                    label=f"agent:{agent_id}:savings", opening_cents=savings_cents,
                    funding_label=SYS_INFLOW, tick=tick, currency_code=currency)
                self.store.update(
                    "agents", agent_id, checking_account_id=chk,
                    savings_account_id=sav)
            else:
                self.store.update("agents", agent_id, checking_account_id=chk)
            if arrival_key:
                self.economy.households.register_person(tick, agent_id, "arrival", random_key=arrival_key)
            self.economy.cognition.seed_agent(agent_id, tick)
            # A new adult immediately takes on a visible move-in/rent cost. The
            # system housing account keeps the payment conserved and auditable.
            housing_cost = max(0, int(self.config.get("lifecycle", {}).get(
                "housing_cost_cents", 75_000)))
            housing_paid = min(housing_cost, self.economy.ledger.balance(chk))
            if housing_paid:
                self.economy.ledger.transfer(
                    tick, chk, self.economy.ledger.system_account(
                        SYS_HOUSING, currency_code=currency),
                    housing_paid, kind="housing_cost", memo="arrival move-in and rent")
                self.store.log_event(
                    tick, "housing_cost", {"agent_id": agent_id,
                                           "amount_cents": housing_paid,
                                           "reason": "arrival"},
                    phase="NIGHT_CLOSE", subject_type="agent",
                    subject_id=agent_id, importance=1.5)
            # Social ties to a few residents + starting beliefs.
            residents = [int(r["id"]) for r in self.store.query(
                "SELECT id FROM agents WHERE alive=1 AND id<>? ORDER BY id", (agent_id,))]
            if arrival_key:
                seed = int(self.config.get("seed", 42))
                resident_keys = {other: person_key(self.store, other) for other in residents}
                contacts = sorted(residents, key=lambda other: (
                    daily_seed(seed, "arrival.contact", tick, arrival_key, resident_keys[other]),
                    resident_keys[other]))[:3]
            else:
                contacts = self.engine_prng.sample(residents, min(3, len(residents)))
            for other in contacts:
                lo, hi = min(agent_id, other), max(agent_id, other)
                weight = (0.2 + 0.5 * daily_draw(seed, "arrival.tie_weight", tick,
                          arrival_key, resident_keys[other]) if arrival_key else self.engine_prng.uniform(0.2, 0.7))
                self.store.insert("social_ties", agent_a=lo, agent_b=hi,
                                  weight=round(weight, 3))
            for bid in banks:
                self.store.insert("beliefs", agent_id=agent_id, key=f"trust:bank:{bid}",
                                  value=0.6, updated_tick=tick)
            self.runtime.mem.observe(agent_id, tick,
                                     "I just moved to town. I need to find work and settle in.",
                                     importance=3.0, entities=["self", "arrival"])
            self.store.log_event(
                tick, "job_search_started", {"agent_id": agent_id, "reason": "arrival"},
                phase="NIGHT_CLOSE", subject_type="agent", subject_id=agent_id,
                importance=1.5)
            self.runtime.external.bind_arrival(sched_id, agent_id, tick)
            arrival_payload = {
                "agent_id": agent_id, "name": arrival_name,
                "occupation": arrival_occupation,
                "schedule_event_id": sched_id}
            if self.engine_semantics_version >= 7:
                arrival_payload.update({
                    "checking_cents": checking_cents,
                    "savings_cents": savings_cents,
                })
            self.store.log_event(tick, "arrival", arrival_payload, phase="NIGHT_CLOSE",
                subject_type="agent", subject_id=agent_id, importance=2.0)
            self.economy.households.register_person(tick, agent_id, "arrival")

    # ── checkpoints (SQLite backup + PRNG state, TECH-SPEC §13) ──────────────
    def _checkpoint_prepare(self, tick: int) -> tuple[Path, str]:
        """Everything that must happen on the owning thread, before the copy."""
        self._save_prng_state()
        # SQLite backup only sees committed pages from its separate source
        # connection. Commit status/events/PRNG before taking the snapshot.
        self.store.commit()
        ckpt_dir = Path(
            self.config.get("checkpoint_dir", "data/checkpoints")).resolve()
        ckpt_dir.mkdir(parents=True, exist_ok=True)
        if self.storage_policy is not None:
            self.storage_policy.check_free(
                ckpt_dir, additional_bytes=2 * database_bytes(self.store.path))
        run_id = self.store.get_meta()["run_id"]
        from engine.checkpoint_formats import checkpoint_path
        return checkpoint_path(ckpt_dir, run_id, tick, self.config), run_id

    def _incremental_request(self, dest: Path, run_id: str) -> dict:
        """Read the catalog on its owner before dispatching archive I/O."""
        from engine.checkpoint_formats import checkpoint_path
        candidates = []
        for row in self.store.query("SELECT tick,path FROM checkpoints ORDER BY tick DESC,id DESC"):
            candidate = checkpoint_path(dest.parent, run_id, int(row["tick"]), self.config)
            if str(candidate) == row["path"] and candidate not in candidates:
                candidates.append(candidate)
        base = candidates[0] if candidates else None
        keep = (self.storage_policy.checkpoint_keep_last if self.storage_policy
                else self.config.get("checkpoint_keep_last"))
        discard = ()
        if type(keep) is int and keep > 0:
            ordered = sorted(set(candidates + [dest]),
                             key=lambda p: int(p.name.rsplit("_t", 1)[1].split(".", 1)[0]),
                             reverse=True)
            unpinned = [p for p in ordered if not pin_path(p).exists()]
            discard = tuple(p for p in unpinned[keep:] if p != dest)
        return {"base": base, "discard": discard,
                "recover_base": True,
                "collect": type(keep) is int and keep > 0,
                "max_archive_bytes": self.storage_policy.checkpoint_max_bytes if self.storage_policy else 0,
                "min_free_bytes": self.storage_policy.min_free_bytes if self.storage_policy else 0}

    def _incremental_catalog_cleanup(self, receipt: dict) -> None:
        if receipt.get("base_rejected"):
            operational_log(logger, logging.WARNING, "world.checkpoint.base_rejected",
                            run_id=self.store.get_meta()["run_id"], tick=self.store.tick,
                            recovery="fresh_base", reason=receipt.get("base_rejection_reason"))
        for path in (receipt.get("retention") or {}).get("removed", []):
            self.store.execute("DELETE FROM checkpoints WHERE path=?", (path,))
        if receipt.get("retention_error"):
            self.store.log_event(self.store.tick, "checkpoint_prune_failed",
                                 {"error_type": receipt["retention_error"]}, importance=2.0)
        if receipt.get("budget_exceeded"):
            operational_log(logger, logging.WARNING, "world.storage.checkpoint_budget",
                            run_id=self.store.get_meta()["run_id"], tick=self.store.tick,
                            retained_bytes=receipt["retained_bytes"])
        self.store.commit()

    @staticmethod
    def _checkpoint_write(
        source_path: str, dest: Path, *, phase_timings: dict[str, float] | None = None,
    ) -> None:
        """Copy the database page by page — the expensive half of a checkpoint.

        Touches no shared state: its own source and destination connections,
        both opened and closed here. That is what makes it safe to hand to a
        worker thread, which matters because this is a full copy of the run
        database and took 27-78 s of a *serving* event loop when it ran inline.
        Validation can collect nested writer timings in its own dictionary;
        ordinary checkpoints incur no clock reads or persisted observations.
        """
        import sqlite3
        dest = Path(dest).resolve()
        # A fresh destination avoids journaling the previous same-tick snapshot.
        # Keep both old artifacts until backup and manifest validation succeed.
        with tempfile.TemporaryDirectory(prefix=f".{dest.name}.", dir=dest.parent) as directory:
            staged = Path(directory) / dest.name
            started = time.perf_counter() if phase_timings is not None else None
            try:
                src = sqlite3.connect(f"{Path(source_path).resolve().as_uri()}?mode=ro", uri=True)
                try:
                    dst = sqlite3.connect(str(staged))
                    try:
                        with dst:
                            src.backup(dst)
                    finally:
                        dst.close()
                finally:
                    src.close()
            finally:
                if started is not None:
                    phase_timings["write_backup"] = round(time.perf_counter() - started, 6)
            started = time.perf_counter() if phase_timings is not None else None
            try:
                finalize_sqlite_artifact(staged)
            finally:
                if started is not None:
                    phase_timings["write_finalize"] = round(time.perf_counter() - started, 6)
            started = time.perf_counter() if phase_timings is not None else None
            try:
                write_checkpoint_manifest(staged)
                publish_checkpoint(staged, dest)
            finally:
                if started is not None:
                    phase_timings["write_manifest"] = round(time.perf_counter() - started, 6)

    def _checkpoint_failed(self, tick: int, reason: str, exc: Exception) -> None:
        self.store.log_event(
            tick, "checkpoint_failed", {"error": scrub_error_text(exc)}, importance=2.0)
        operational_log(logger, logging.ERROR, "world.checkpoint.failed",
                        run_id=self.gateway.run_id, tick=tick, reason=reason,
                        error_type=type(exc).__name__, error=str(exc))
        return None

    async def checkpoint_async(self, tick: int, reason: str = "interval") -> Optional[str]:
        """The same checkpoint, with the page copy off the serving event loop.

        Used from the async paths — the interval checkpoint inside a tick and
        the one on pause/stop — because the world shares its loop with the HTTP
        server, and a blocking copy there takes every reader down with it.
        """
        try:
            dest, run_id = self._checkpoint_prepare(tick)
            if self.checkpoint_format == "incremental-v2":
                from engine.incremental_checkpoint import save_incremental
                request = self._incremental_request(dest, run_id)
                request["catalog_tick"] = tick
                receipt = await asyncio.to_thread(save_incremental, self.store.path, dest, **request)
                self._incremental_catalog_cleanup(receipt)
                return self._checkpoint_record(tick, dest, run_id, reason)
            writer = write_recovery_checkpoint if self.storage_policy else self._checkpoint_write
            await asyncio.to_thread(writer, self.store.path, dest)
            if self.storage_policy is not None:
                paths = [dest]
                for row in self.store.query("SELECT tick,path FROM checkpoints"):
                    candidate = dest.parent / f"{run_id}_t{int(row['tick'])}.db"
                    if row["path"] == str(candidate):
                        paths.append(candidate)
                verified = await asyncio.to_thread(verify_for_retention, list(dict.fromkeys(paths)))
                return self._checkpoint_record(tick, dest, run_id, reason, verified=verified)
            return self._checkpoint_record(tick, dest, run_id, reason)
        except Exception as exc:
            return self._checkpoint_failed(tick, reason, exc)

    def checkpoint(self, tick: int, reason: str = "interval") -> Optional[str]:
        """Blocking checkpoint, for the CLI and halt paths that have no loop."""
        try:
            dest, run_id = self._checkpoint_prepare(tick)
            if self.checkpoint_format == "incremental-v2":
                from engine.incremental_checkpoint import save_incremental
                receipt = save_incremental(self.store.path, dest,
                                           catalog_tick=tick, **self._incremental_request(dest, run_id))
                self._incremental_catalog_cleanup(receipt)
                return self._checkpoint_record(tick, dest, run_id, reason)
            writer = write_recovery_checkpoint if self.storage_policy else self._checkpoint_write
            writer(self.store.path, dest)
            return self._checkpoint_record(tick, dest, run_id, reason)
        except Exception as exc:
            return self._checkpoint_failed(tick, reason, exc)

    def _checkpoint_record(self, tick: int, dest: Path, run_id: str,
                           reason: str, *, verified: dict | None = None) -> Optional[str]:
        try:
            created_at = __import__("datetime").datetime.now(
                __import__("datetime").timezone.utc).isoformat()
            existing = self.store.query_one(
                "SELECT id FROM checkpoints WHERE tick=? AND path=? ORDER BY id LIMIT 1",
                (tick, str(dest)),
            )
            if existing is None:
                self.store.insert(
                    "checkpoints", tick=tick, path=str(dest), created_at=created_at)
            else:
                # Interval completion, Run teardown, and an explicit Stop can all
                # checkpoint the same committed tick. The snapshot should be
                # refreshed, but its catalog entry is one logical artifact.
                self.store.execute(
                    "UPDATE checkpoints SET created_at=? WHERE id=?",
                    (created_at, int(existing["id"])),
                )
            self.store.commit()
            keep_last = (self.storage_policy.checkpoint_keep_last
                         if self.storage_policy is not None
                         else self.config.get("checkpoint_keep_last"))
            if (self.checkpoint_format != "incremental-v2"
                    and type(keep_last) is int and keep_last > 0):
                try:
                    if self.storage_policy is not None:
                        receipt = prune_checkpoints(self.store, dest.parent, self.storage_policy,
                                                    verified=verified)
                        if receipt["budget_exceeded"]:
                            operational_log(
                                logger, logging.WARNING, "world.storage.checkpoint_budget",
                                run_id=run_id, tick=tick,
                                retained_bytes=receipt["retained_bytes"])
                    else:
                        self._prune_checkpoints(run_id, keep_last)
                except Exception as exc:
                    # Retention is maintenance after the snapshot, manifest,
                    # and catalog row have already committed. Preserve that
                    # successful checkpoint while making pruning observable.
                    self.store.log_event(
                        tick,
                        "checkpoint_prune_failed",
                        {"error": type(exc).__name__,
                         "error_type": type(exc).__name__},
                        importance=2.0,
                    )
                    self.store.commit()
                    operational_log(
                        logger, logging.WARNING, "world.checkpoint.prune_failed",
                        run_id=run_id, tick=tick, reason=reason,
                        error_type=type(exc).__name__,
                    )
            operational_log(logger, logging.INFO, "world.checkpoint.created",
                            run_id=run_id, tick=tick, reason=reason, path=str(dest))
            return str(dest)
        except Exception as exc:
            # Both entry points wrap this too; catching here as well keeps the
            # failure attributable to the catalog step rather than the copy.
            return self._checkpoint_failed(tick, reason, exc)

    def _prune_checkpoints(self, run_id: str, keep_last: int) -> None:
        """Retain only the newest safe, current-run checkpoint rows and artifacts."""
        if keep_last <= 0:
            return
        checkpoint_dir = Path(
            self.config.get("checkpoint_dir", "data/checkpoints")).resolve()
        candidates = []
        for row in self.store.query("SELECT id,tick,path FROM checkpoints"):
            try:
                tick = int(row["tick"])
                database = checkpoint_dir / f"{run_id}_t{tick}.db"
                if not isinstance(row["path"], str) or row["path"] != str(database):
                    continue
                if database.parent != checkpoint_dir:
                    continue
                manifest = Path(f"{database}.manifest.json")
                if pin_path(database).exists():
                    continue
                if database.is_symlink() or manifest.is_symlink():
                    continue
                resolved_database = database.resolve()
            except (OSError, OverflowError, RuntimeError, TypeError, ValueError):
                continue
            if (resolved_database != database
                    or not resolved_database.is_relative_to(checkpoint_dir)):
                continue
            candidates.append((row, database))
        candidates.sort(
            key=lambda item: (int(item[0]["tick"]), int(item[0]["id"])),
            reverse=True)
        retained_paths = set()
        stale_rows = []
        for row, database in candidates:
            manifest = Path(f"{database}.manifest.json")
            try:
                complete = database.is_file() and manifest.is_file()
            except OSError:
                complete = False
            if not complete:
                stale_rows.append((row, database))
            elif database not in retained_paths and len(retained_paths) < keep_last:
                retained_paths.add(database)
            else:
                stale_rows.append((row, database))
        for row, database in stale_rows:
            if database not in retained_paths:
                deletion_failed = False
                manifest = Path(f"{database}.manifest.json")
                try:
                    if database.is_symlink() or manifest.is_symlink():
                        continue
                except OSError:
                    continue
                for artifact in (manifest, database):
                    try:
                        artifact.unlink()
                    except FileNotFoundError:
                        continue
                    except OSError as exc:
                        self.store.log_event(
                            self.store.tick,
                            "checkpoint_prune_failed",
                            {
                                "checkpoint_id": int(row["id"]),
                                "checkpoint_tick": int(row["tick"]),
                                "path": artifact.name,
                                "error": type(exc).__name__,
                                "error_type": type(exc).__name__,
                            },
                            importance=2.0,
                        )
                        self.store.commit()
                        deletion_failed = True
                        break
                if deletion_failed:
                    continue
            self.store.execute(
                "DELETE FROM checkpoints WHERE id=?", (int(row["id"]),))
            self.store.commit()

    def _prng_meta_columns(self) -> dict:
        eng_raw = self.engine_prng.getstate()
        per_raw = self.persona_prng.getstate() if self.engine_semantics_version >= 7 else None
        if (
            self._last_engine_prng_json is None
            or eng_raw != self._last_engine_prng_raw
            or per_raw != self._last_persona_prng_raw
        ):
            engine_state = _prng_state_from_raw(eng_raw)
            if self.engine_semantics_version >= 7:
                engine_state = {
                    "engine": engine_state,
                    "persona": _prng_state_from_raw(per_raw),
                }
            self._last_engine_prng_json = json.dumps(engine_state)
            self._last_engine_prng_raw = eng_raw
            self._last_persona_prng_raw = per_raw
        life_raw = self.lifecycle_prng.getstate()
        if (
            self._last_lifecycle_prng_json is None
            or life_raw != self._last_lifecycle_prng_raw
        ):
            self._last_lifecycle_prng_json = json.dumps(_prng_state_from_raw(life_raw))
            self._last_lifecycle_prng_raw = life_raw
        return {
            "prng_state": self._last_engine_prng_json,
            "lifecycle_prng_state": self._last_lifecycle_prng_json,
            "governor_json": json.dumps(self.gateway.governor.status()),
        }

    def _save_prng_state(self) -> None:
        self.store.set_meta(**self._prng_meta_columns())

    def _capture_prng_snapshot(self) -> tuple[Any, Any, Any]:
        return (
            self.engine_prng.getstate(),
            self.persona_prng.getstate(),
            self.lifecycle_prng.getstate(),
        )

    def _restore_prng_snapshot(self, snapshot: tuple[Any, Any, Any]) -> None:
        eng_state, per_state, life_state = snapshot
        self.engine_prng.setstate(eng_state)
        self.persona_prng.setstate(per_state)
        self.lifecycle_prng.setstate(life_state)
        self._last_engine_prng_json = None
        self._last_lifecycle_prng_json = None
        self._last_engine_prng_raw = None
        self._last_persona_prng_raw = None
        self._last_lifecycle_prng_raw = None

    def restore_prng_state(self) -> None:
        meta = self.store.get_meta()
        self._last_engine_prng_json = None
        self._last_lifecycle_prng_json = None
        self._last_engine_prng_raw = None
        self._last_persona_prng_raw = None
        self._last_lifecycle_prng_raw = None
        if meta["prng_state"]:
            engine_state = json.loads(meta["prng_state"])
            if isinstance(engine_state, dict):
                self.engine_prng.setstate(_from_state(engine_state["engine"]))
                self.persona_prng.setstate(_from_state(engine_state["persona"]))
            else:
                # Stored semantics 1-6 and pre-fix semantics-7 runs retain the
                # historical list-form resume contract.
                self.engine_prng.setstate(_from_state(engine_state))
        if meta["lifecycle_prng_state"]:
            self.lifecycle_prng.setstate(_from_state(json.loads(meta["lifecycle_prng_state"])))


def _prng_state_from_raw(s):
    return [s[0], list(s[1]), s[2]]


def _prng_state(r: random.Random):
    return _prng_state_from_raw(r.getstate())


def _from_state(s):
    return (s[0], tuple(s[1]), s[2])


def new_run_id() -> str:
    return uuid.uuid4().hex[:10]
