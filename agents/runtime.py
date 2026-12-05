"""Agent runtime — the perceive → decide → execute loop (PRD R2, TECH-SPEC §3).

Decisions for a tick are computed concurrently (LLM calls parallelise), then the
executor applies them in deterministic agent-id order so replay is exact. This
module also captures engine events as agent observations, and runs nightly memory
compression + belief extraction.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from typing import Any, NamedTuple, Optional

from engine.actions import ActionExecutor
from engine.core import Economy
from engine.inventory_audit import InventoryAudit
from engine.keyed_random import policy_seed
from engine.local_participation import is_local
from engine.store import load_json
from engine.types import positive_integer_id
from causal import CausalLinkService
from engine.recovery import (
    RecoveryAssessment,
    assess_recovery,
    minimum_viable_price_cents,
)
from llm.gateway import (
    BudgetExceeded, Gateway, GatewayInterrupted, LLMRequest, ProviderUnavailable,
)
from llm.readiness import ProviderConfigurationError
from .memory import Memory
from .numeric_grounding import (
    model_grounding_active,
    sanitize_model_numeric_narrative,
)
from .personas.library import (
    PERSONA_SCHEMA_HINT,
    configured_outlet_ids,
    persona_request,
    scripted_persona_enrichment,
    validate_persona_enrichment,
)
from .prompts import ContextBuilder
from .policies import (
    SUPPLIER_WARNING_POLICY_CONTRACT_HASH,
    SUPPLIER_WARNING_POLICY_ID,
    register_scripted_policies,
    scripted_decision,
    probe_consumption_demand,
    workforce_recovery_actions,
)
from .scheduler import Scheduler
from .participant import ParticipantService
from .external import ExternalAgentService
from .decision_candidates import DecisionMenu
from .typed_policy import TypedDecisionPolicy, record_execution_receipt
from observability import get_logger, log_event as operational_log


logger = get_logger("agents")


class RecoveryHiringState(NamedTuple):
    wage_floor_cents: int
    assessment: RecoveryAssessment | None
    max_hires: int
    open_vacancies: int
    error: str | None


class PreparedDecision(NamedTuple):
    agent_id: int
    purpose: str
    context: dict
    request: LLMRequest | None
    scripted_envelope: dict | None
    attention_context_key: str
    attention_source_event_ids: list[int]
    typed_menu: DecisionMenu | None = None


def _decision_output_budget(llm_config: dict, purpose: str) -> int:
    """Return a purpose override without shrinking ordinary decision bounds."""
    return int(llm_config.get(
        f"{purpose}_max_tokens",
        llm_config.get("decision_max_tokens", 900),
    ))


def _decision_numeric_sources(context: dict) -> dict:
    """Expose only the current authoritative sections named by the prompt contract."""
    return {
        key: context[key]
        for key in ("state", "metrics", "banks", "prices", "jobs", "my_firm", "estate_securities", "estate_property_market", "estate_unlisted_market")
        if key in context
    }


async def _gather_fail_fast(coroutines):
    """Preserve input ordering while cancelling queued work after a failure."""
    tasks = [asyncio.create_task(coroutine) for coroutine in coroutines]
    try:
        return await asyncio.gather(*tasks)
    except BaseException:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


def _bounded(coroutine_factories, width: int):
    """Admit `width` coroutines at a time, in order, without a barrier.

    The world shares its event loop with the HTTP server, and asyncio runs every
    ready callback in one batch before it polls I/O again. Handing it 300 agents
    at once therefore buries the server for as long as all 300 take: the context
    build in front of each decision is synchronous SQL, so a 300-agent tick
    stalled the loop for 45 s and the dashboard sat on a stale payload without
    ever looking broken.

    A semaphore keeps the batch to `width` heavy items — the rest suspend on
    acquire, which is cheap — so the loop polls I/O every few hundred
    milliseconds instead of once a tick. `asyncio.Semaphore` wakes waiters
    first-in-first-out, so agents still proceed in list order and results still
    come back in input order; this changes when work runs, never what it is.

    Deliberately not a barrier: a slow agent delays only its own slot, not the
    whole cohort, which matters once a live provider is answering.
    """
    gate = asyncio.Semaphore(max(1, int(width)))

    async def admit(factory):
        async with gate:
            # The gate alone does not bound the batch. On Python 3.11
            # `Semaphore.locked()` is `_value == 0`, so a release that happens
            # while the batch is still draining lets the next task acquire
            # without ever suspending, and all 300 run back to back exactly as
            # before — measured, after the gate was added and changed nothing.
            # An unconditional yield is what actually ends the batch and lets
            # the loop poll I/O, so the cost is bounded by `width`, not by the
            # size of the cohort.
            await asyncio.sleep(0)
            return await factory()

    # Factories, not coroutines: a cohort cancelled by fail-fast must not leave
    # coroutine objects that were created and never awaited.
    return [admit(factory) for factory in coroutine_factories]


def _maximum_candidate_job_matching(offers: list[dict]) -> list[dict]:
    """Return a deterministic maximum matching of candidate offers to jobs."""
    offers_by_job: dict[int, list[dict]] = {}
    for offer in offers:
        offers_by_job.setdefault(int(offer["job_id"]), []).append(offer)

    job_by_candidate: dict[int, int] = {}
    selected_by_job: dict[int, dict] = {}

    def reserve(job_id: int, seen_candidates: set[int]) -> bool:
        candidates = sorted(
            offers_by_job[job_id],
            key=lambda row: (
                -int(row["offered_wage"]),
                int(row["candidate_agent_id"]),
                int(row["offer_id"]),
            ),
        )
        for offer in candidates:
            candidate_id = int(offer["candidate_agent_id"])
            if candidate_id in seen_candidates:
                continue
            seen_candidates.add(candidate_id)
            previous_job = job_by_candidate.get(candidate_id)
            if previous_job is None or reserve(previous_job, seen_candidates):
                job_by_candidate[candidate_id] = job_id
                selected_by_job[job_id] = offer
                return True
        return False

    for job_id in sorted(
            offers_by_job,
            key=lambda value: (len(offers_by_job[value]), value)):
        reserve(job_id, set())
    return sorted(
        selected_by_job.values(),
        key=lambda row: int(row["candidate_agent_id"]),
    )


def _normalize_model_action(action: object) -> object:
    """Unwrap the common model-only ``{"type": ..., "params": {...}}`` shape."""
    if not isinstance(action, dict):
        return action
    params = action.get("params")
    if not isinstance(params, dict) or "payload" in action:
        return action
    # Ambiguous top-level/nested collisions must still fail strict validation.
    if any(key in action for key in params):
        return action
    normalized = {key: value for key, value in action.items() if key != "params"}
    normalized.update(params)
    return normalized


class AgentRuntime:
    def __init__(
        self,
        economy: Economy,
        gateway: Gateway,
        config: dict,
        *,
        commons_factory=None,
        writer_executor=None,
    ):
        self.e = economy
        self.store = economy.store
        self.gw = gateway
        self.config = config
        self._writer_executor = writer_executor
        self.inventory_audit = InventoryAudit.from_config(self.store, config)
        self.e.firms.inventory_audit = self.inventory_audit
        self.mem = Memory(self.store, config, world_state=getattr(economy, "world_state", None))
        self.ctx = ContextBuilder(economy, self.mem, config)
        self.participant = ParticipantService(self.store, self.ctx, config)
        self.external = ExternalAgentService(
            economy, self.participant, config, commons_factory=commons_factory
        )
        gateway_width = max(1, int(getattr(gateway, "max_in_flight", 8)))
        llm_config = config.get("llm", {})
        self.decision_preparation_width = max(1, int(
            llm_config.get("decision_preparation_concurrency", gateway_width)))
        pipeline_buffer = max(0, int(
            llm_config.get(
                "decision_pipeline_buffer",
                self.decision_preparation_width,
            )
        ))
        self.decision_pipeline_width = gateway_width + pipeline_buffer
        self._decision_pipeline_active = 0
        self._decision_pipeline_peak = 0
        self._decision_preparing = 0
        self._decision_preparing_peak = 0
        self._recovery_hire_tick: int | None = None
        self._recovery_completed_hires: dict[int, int] = {}
        self._recovery_approved_hires: dict[
            tuple[int, int, str, str, int], int
        ] = {}
        self.executor = ActionExecutor(
            economy,
            pre_action_hook=self._pre_recovery_employment_action,
            post_action_hook=self._post_recovery_employment_action,
        )
        self.causal = CausalLinkService(self.store)
        self.scheduler = Scheduler(self.store, config)
        register_scripted_policies(self.gw.scripted)
        self.gw.scripted.register("persona", scripted_persona_enrichment)
        self.typed_policy = TypedDecisionPolicy(gateway, config)

    async def enrich_pending_arrivals(self, tick: int) -> None:
        """Run each semantics-7 arrival's one governed persona enrichment call.

        Completion is marked by a logical public event, while the gateway owns
        private call provenance and durable same-run reuse.  If a process stops
        after the call is recorded but before the marker is written, retrying
        this phase reuses the stored response and applies the update once.
        """
        arrivals = self.store.query(
            "SELECT a.* FROM agents a WHERE a.arrived_tick=? AND a.kind='citizen' "
            "AND NOT EXISTS ("
            "  SELECT 1 FROM events e WHERE e.subject_type='agent' "
            "  AND e.subject_id=a.id AND e.kind IN "
            "  ('persona_enriched','persona_enrichment_fallback')"
            ") ORDER BY a.id",
            (tick,),
        )
        if not arrivals:
            return

        outlet_ids = configured_outlet_ids(
            self.config.get("outlets", [{"id": 1}, {"id": 2}]))
        for agent in arrivals:
            agent_id = int(agent["id"])
            if int(self.config.get("engine_semantics_version", 1)) >= 15:
                origin = self.store.scalar("SELECT origin FROM person_lifecycle WHERE agent_id=?", (agent_id,))
                if origin != "arrival" or int(agent["age"]) < 18:
                    continue
            system, user, context = persona_request(agent, outlet_ids)
            request = LLMRequest(
                role="persona",
                purpose="persona",
                system=system,
                user=user,
                context=context,
                agent_id=agent_id,
                tick=tick,
                max_tokens=int(self.config.get("llm", {}).get(
                    "persona_max_tokens", 350)),
                temperature=0.4,
            )
            # Budget/provider/replay failures deliberately propagate to World,
            # which pauses the partial tick instead of silently skipping a call.
            response = await self.gw.complete(
                request, schema_hint=PERSONA_SCHEMA_HINT)
            enrichment, error = validate_persona_enrichment(
                response.parsed, outlet_ids)
            if not response.ok or enrichment is None:
                reason = "gateway_contract_invalid" if not response.ok else str(error)
                with self.store.savepoint(
                        f"persona_fallback_{tick}_{agent_id}"):
                    self.store.log_event(
                        tick,
                        "persona_enrichment_fallback",
                        {"agent_id": agent_id, "reason": reason,
                         "source": "deterministic_base_persona"},
                        phase="MORNING",
                        subject_type="agent",
                        subject_id=agent_id,
                        importance=1.0,
                    )
                continue

            # The state update and its completion marker must commit together.
            # The preceding gateway row is already durable, so a process stop
            # before this savepoint releases retries against the unchanged base
            # prompt and reuses that one logical call.
            with self.store.savepoint(f"persona_enrich_{tick}_{agent_id}"):
                self.store.update(
                    "agents",
                    agent_id,
                    occupation=enrichment["occupation"],
                    personality_json=json.dumps(
                        enrichment["personality"], sort_keys=True),
                    political_lean=enrichment["political_lean"],
                    media_diet_json=json.dumps(enrichment["media_diet"]),
                    risk_tolerance=enrichment["risk_tolerance"],
                )
                self.store.log_event(
                    tick,
                    "persona_enriched",
                    {"agent_id": agent_id,
                     "fields": ["occupation", "personality", "political_lean",
                                "media_diet", "risk_tolerance"],
                     "source": "governed_llm"},
                    phase="MORNING",
                    subject_type="agent",
                    subject_id=agent_id,
                    importance=1.0,
                )

    async def _run_sync_writer(self, fn, *args, **kwargs):
        executor = getattr(self, "_writer_executor", None)
        if executor is None:
            res = fn(*args, **kwargs)
            await asyncio.sleep(0)
            return res
        loop = asyncio.get_running_loop()
        fut = (
            loop.run_in_executor(executor, lambda: fn(*args, **kwargs))
            if kwargs
            else loop.run_in_executor(executor, fn, *args)
        )
        try:
            return await asyncio.shield(fut)
        except asyncio.CancelledError:
            # Wait for the worker thread to finish before returning to the event
            # loop so cleanup on the main thread never races with an active
            # SQLite / WorldState / Memory writer call.
            while not fut.done():
                try:
                    await asyncio.shield(fut)
                except asyncio.CancelledError:
                    pass
                except BaseException:
                    break
            raise

    # ── MORNING: decide (concurrent) ─────────────────────────────────────────
    async def decide_all(self, tick: int) -> list[dict]:
        gov = self.gw.governor
        cadence = max(1, gov.cadence_multiplier())
        citizens_enabled = gov.citizens_enabled()

        def _prepare_cohort_sync():
            scheduled = self.scheduler.scheduled_agents(
                tick, cadence_multiplier=cadence, citizens_enabled=citizens_enabled)
            if self.e.ballots.active(tick) and citizens_enabled:
                by_id = {int(a["id"]): a for a in scheduled}
                for aid in self.e.ballots.pending_actors(tick):
                    # Ballot wakes cannot undo governor throttling. Stable phases
                    # preserve replay and leave undispatched voters as nonvotes.
                    if aid not in by_id and aid % cadence == tick % cadence:
                        by_id[aid] = self.store.query_one("SELECT * FROM agents WHERE id=?", (aid,))
                scheduled = [by_id[aid] for aid in sorted(by_id)]
            self.ctx.prepare_decision_cohort(scheduled, tick)
            if self.inventory_audit is not None:
                self.inventory_audit.record_cohort(tick, scheduled)
            part_decision = self.participant.decision_for_tick(tick)
            ext_ids, ext_decisions = self.external.decisions_for_tick(tick)
            return scheduled, part_decision, ext_ids, ext_decisions

        agents, participant_decision, external_agent_ids, external_decisions = (
            await self._run_sync_writer(_prepare_cohort_sync)
        )
        participant_agent_id = (
            int(participant_decision["agent_id"]) if participant_decision is not None else None)
        if participant_agent_id is not None:
            agents = [a for a in agents if int(a["id"]) != participant_agent_id]
        if external_agent_ids:
            agents = [a for a in agents if int(a["id"]) not in external_agent_ids]
        # Context construction is synchronous and SQL-heavy, while provider
        # completion is remote I/O.  Keep the preparation batch small enough
        # for the serving loop to poll, but allow one bounded prepared batch to
        # wait behind the gateway so a provider slot can refill immediately.
        preparation_gate = asyncio.Semaphore(self.decision_preparation_width)
        dispatch_gate = asyncio.Semaphore(max(
            1, int(getattr(self.gw, "max_in_flight", 8))))
        pipeline_gate = asyncio.Semaphore(self.decision_pipeline_width)
        with self.mem.batch_access_updates():
            semantics = int(self.config.get("engine_semantics_version", 1))
            can_fast_periphery = (
                semantics == 7
                and getattr(self._decide_one, "__func__", None) is AgentRuntime._decide_one
            )
            if can_fast_periphery:
                indexed_results: list[Any] = [None] * len(agents)
                core_entries = []
                periphery_entries = []
                for idx, agent in enumerate(agents):
                    if agent["population_tier"] != "core":
                        periphery_entries.append((idx, agent))
                    else:
                        core_entries.append((idx, agent))

                def _run_periphery_chunk(chunk):
                    chunk_out = []
                    for idx, ag in chunk:
                        try:
                            prepared = self._prepare_decision(tick, ag)
                            env = prepared.scripted_envelope
                            res = {
                                "agent_id": prepared.agent_id,
                                "purpose": prepared.purpose,
                                "envelope": env,
                                "reasoning": env.get("reasoning", ""),
                                "llm_call_id": None,
                                "communication_sources": prepared.context.get("communication_sources", []),
                                "communication_read_context_key": prepared.context.get(
                                    "communication_read_context_key"),
                                "attention_context_key": prepared.attention_context_key or None,
                                "attention_source_event_ids": prepared.attention_source_event_ids,
                            }
                        except Exception as exc:
                            res = exc
                        chunk_out.append((idx, res))
                    return chunk_out

                for start in range(0, len(periphery_entries), 64):
                    chunk = periphery_entries[start:start + 64]
                    chunk_results = await self._run_sync_writer(_run_periphery_chunk, chunk)
                    for idx, res in chunk_results:
                        indexed_results[idx] = res

                if core_entries:
                    core_tasks = [
                        self._decide_pipelined_guarded(
                            tick,
                            agent,
                            preparation_gate=preparation_gate,
                            dispatch_gate=dispatch_gate,
                            pipeline_gate=pipeline_gate,
                        )
                        for _, agent in core_entries
                    ]
                    core_results = await _gather_fail_fast(core_tasks)
                    for (idx, _), res in zip(core_entries, core_results):
                        indexed_results[idx] = res
                results = indexed_results
            else:
                tasks = [
                    self._decide_pipelined_guarded(
                        tick,
                        agent,
                        preparation_gate=preparation_gate,
                        dispatch_gate=dispatch_gate,
                        pipeline_gate=pipeline_gate,
                    )
                    for agent in agents
                ]
                results = await _gather_fail_fast(tasks)
        decisions = []
        errors = 0
        for a, res in zip(agents, results):
            if isinstance(res, (BudgetExceeded, GatewayInterrupted, ProviderUnavailable)):
                raise res
            if isinstance(res, Exception):
                errors += 1
                self.store.log_event(tick, "decision_error", {
                    "agent_id": int(a["id"]), "error": str(res)}, phase="MORNING", importance=0.5)
                operational_log(logger, logging.WARNING, "agent.decision.failed",
                                run_id=self.gw.run_id, tick=tick, agent_id=int(a["id"]),
                                role=a["role"] or "citizen",
                                error_type=type(res).__name__, error=str(res))
                continue
            if res is not None:
                # Parallel provider completion must not reorder the event spine.
                # Prepared context effects precede service receipts in actor order.
                from .selection_services import SelectionService
                for receipt in res.pop("selection_receipts", []):
                    SelectionService(self.gw, self.config).record_receipt(receipt)
                decisions.append(res)
        if participant_decision is not None:
            self._attach_civic_decision_context(tick, participant_decision)
            decisions.append(participant_decision)
        for decision in external_decisions:
            self._attach_civic_decision_context(tick, decision)
        decisions.extend(external_decisions)
        # An LLM outage pauses the sim rather than skipping agents silently (§8).
        if agents and errors > len(agents) // 2:
            operational_log(logger, logging.ERROR, "agent.decision.outage_suspected",
                            run_id=self.gw.run_id, tick=tick, errors=errors,
                            scheduled_agents=len(agents))
            raise RuntimeError(
                f"LLM outage suspected: {errors}/{len(agents)} decisions failed at tick {tick}")
        self._replace_operational_workforce_actions(
            tick,
            decisions,
            participant_agent_id=participant_agent_id,
        )
        decisions.extend(self._workforce_recovery_decisions(
            tick,
            decisions,
            participant_agent_id=participant_agent_id,
        ))
        decisions.extend(self._workforce_recovery_candidate_decisions(
            tick,
            decisions,
            participant_agent_id=participant_agent_id,
        ))
        self._coordinate_workforce_recovery_candidate_acceptances(
            tick,
            decisions,
            participant_agent_id=participant_agent_id,
        )
        # deterministic execution order
        decisions.sort(key=lambda d: d["agent_id"])
        return decisions

    def _replace_operational_workforce_actions(
            self, tick: int, decisions: list[dict], *,
            participant_agent_id: int | None) -> None:
        """Reserve recovery staffing transitions for the deterministic overlay."""
        firms_config = self.config.get("firms", {})
        activation_tick = firms_config.get(
            "workforce_recovery_operational_activation_tick")
        if activation_tick is None or tick < int(activation_tick):
            return
        excluded_sectors = {
            str(value).strip().lower()
            for value in firms_config.get(
                "workforce_recovery_excluded_sectors",
                ["health", "insurance"],
            )
        }
        eligible_founders = {
            int(row["founder_agent_id"])
            for row in self.store.query(
                f"SELECT {self.e.business_control.column} AS founder_agent_id,sector FROM {self.e.business_control.table} "
                f"WHERE {self.e.business_control.column} IS NOT NULL "
                f"AND status IN ('private','listed') ORDER BY {self.e.business_control.column}")
            if str(row["sector"] or "").strip().lower() not in excluded_sectors
            and (self.e.engine_semantics_version < 21
                 or self.e.population.is_local(int(row["founder_agent_id"]), tick))
        }
        controlled_types = {
            "post_job",
            "hire",
            "make_job_offer",
            "counter_job_offer",
            "accept_job_offer",
            "reject_job_offer",
        }
        for decision in decisions:
            agent_id = int(decision["agent_id"])
            if (
                agent_id not in eligible_founders
                or (
                    participant_agent_id is not None
                    and agent_id == participant_agent_id
                )
            ):
                continue
            envelope = decision.get("envelope")
            if not isinstance(envelope, dict):
                continue
            actions = envelope.get("actions", [])
            if not isinstance(actions, list):
                continue
            overrides = [
                dict(action)
                for action in actions
                if (
                    isinstance(action, dict)
                    and action.get("type") in controlled_types
                )
            ]
            if not overrides:
                continue
            envelope["actions"] = [
                action for action in actions
                if not (
                    isinstance(action, dict)
                    and action.get("type") in controlled_types
                )
            ]
            decision["operational_overrides"] = overrides

    def _workforce_recovery_decisions(
            self, tick: int, existing_decisions: list[dict], *,
            participant_agent_id: int | None) -> list[dict]:
        """Advance every eligible legacy firm's labor pipeline without LLM cadence."""
        firms_config = self.config.get("firms", {})
        activation_tick = firms_config.get(
            "workforce_recovery_operational_activation_tick")
        if activation_tick is None or tick < int(activation_tick):
            return []

        excluded_sectors = {
            str(value).strip().lower()
            for value in firms_config.get(
                "workforce_recovery_excluded_sectors",
                ["health", "insurance"],
            )
        }
        proposed_by_agent: dict[int, list[dict]] = {}
        for decision in existing_decisions:
            agent_id = int(decision["agent_id"])
            envelope = decision.get("envelope") or {}
            proposed_by_agent.setdefault(agent_id, []).extend(
                action for action in envelope.get("actions", [])
                if isinstance(action, dict)
            )

        recovery: list[dict] = []
        firms = self.store.query(
            "SELECT a.*,f.id AS recovery_firm_id,f.sector AS recovery_sector "
            f"FROM {self.e.business_control.table} f JOIN agents a ON a.id=f.{self.e.business_control.column} "
            "WHERE f.status IN ('private','listed') AND a.alive=1 "
            "ORDER BY f.id")
        if self.e.engine_semantics_version >= 21:
            firms = [firm for firm in firms
                     if self.e.population.is_local(int(firm["id"]), tick)]
        for founder in firms:
            agent_id = int(founder["id"])
            firm_id = int(founder["recovery_firm_id"])
            if (
                participant_agent_id is not None
                and agent_id == participant_agent_id
            ):
                continue
            if str(founder["recovery_sector"] or "").strip().lower() in excluded_sectors:
                continue
            context = self.ctx.build(founder, tick, firm_id=firm_id)
            actions = workforce_recovery_actions(
                context,
                proposed_actions=proposed_by_agent.get(agent_id, []),
            )
            if not actions:
                continue
            reasoning = (
                "advancing the configured forward-only workforce recovery "
                "pipeline from recorded vacancies and applications"
            )
            recovery.append({
                "agent_id": agent_id,
                "purpose": "workforce_recovery",
                "envelope": {
                    "reasoning": reasoning,
                    "actions": actions,
                    "belief_updates": [],
                },
                "reasoning": reasoning,
                "llm_call_id": None,
                "recovery_firm_id": firm_id,
            })
        return recovery

    def _workforce_recovery_firm_slots(self, tick: int) -> dict[int, int]:
        """Remaining hires each recovery firm may still accept this tick."""
        firms_config = self.config.get("firms", {})
        target = max(0, int(firms_config.get(
            "workforce_recovery_target_headcount",
            firms_config.get("target_headcount", 3),
        )))
        excluded_sectors = {
            str(value).strip().lower()
            for value in firms_config.get(
                "workforce_recovery_excluded_sectors",
                ["health", "insurance"],
            )
        }
        slots: dict[int, int] = {}
        for row in self.store.query(
                "SELECT f.id,f.sector,"
                "(SELECT COUNT(*) FROM employments e "
                " WHERE e.firm_id=f.id AND e.status='active') AS employees "
                "FROM firms f WHERE f.status IN ('private','listed') "
                "ORDER BY f.id"):
            if str(row["sector"] or "").strip().lower() in excluded_sectors:
                continue
            slots[int(row["id"])] = max(0, target - int(row["employees"] or 0))
        return slots

    def _offer_firm_id(self, offer_id: int) -> int | None:
        row = self.store.query_one(
            "SELECT j.firm_id FROM job_offers jo "
            "JOIN applications ap ON ap.id=jo.application_id "
            "JOIN jobs j ON j.id=ap.job_id WHERE jo.id=?",
            (offer_id,),
        )
        return int(row["firm_id"]) if row else None

    def _consume_accept_slots(
            self, decisions: list[dict], slots: dict[int, int], *, tick: int) -> None:
        """Debit firm hiring slots for already-planned accept_job_offer actions."""
        remaining = dict(slots)
        for decision in decisions:
            envelope = decision.get("envelope") or {}
            actions = envelope.get("actions", []) if isinstance(
                envelope, dict) else []
            if not isinstance(actions, list):
                continue
            for action in actions:
                if not (
                    isinstance(action, dict)
                    and action.get("type") == "accept_job_offer"
                ):
                    continue
                offer_id = positive_integer_id(action.get("offer_id"))
                if offer_id is None:
                    continue
                if self.e.engine_semantics_version >= 21:
                    actor_id = positive_integer_id(decision.get("agent_id"))
                    if actor_id is None:
                        continue
                    actor_local = self.e.population.is_local(actor_id, tick)
                    offer = self.store.query_one(
                        "SELECT j.firm_id,ap.agent_id FROM job_offers jo "
                        "JOIN applications ap ON ap.id=jo.application_id "
                        "JOIN jobs j ON j.id=ap.job_id WHERE jo.id=?", (offer_id,))
                    if offer is None:
                        continue
                    candidate_local = self.e.population.is_local(int(offer["agent_id"]), tick)
                    if not actor_local or not candidate_local:
                        continue
                    firm_id = int(offer["firm_id"])
                else:
                    firm_id = self._offer_firm_id(offer_id)
                if firm_id is None or firm_id not in remaining:
                    continue
                remaining[firm_id] = max(0, remaining[firm_id] - 1)
        # Resolve every referenced actor before publishing a reservation batch.
        slots.update(remaining)

    def _select_offers_within_firm_slots(
            self, offers: list[dict], slots: dict[int, int]) -> list[dict]:
        """Match candidates to jobs then keep only accepts that fit firm capacity."""
        matched = _maximum_candidate_job_matching(offers)
        selected: list[dict] = []
        # Prefer higher wages so capacity is spent on the best recorded offers.
        for offer in sorted(
                matched,
                key=lambda row: (
                    -int(row["offered_wage"]),
                    int(row["candidate_agent_id"]),
                    int(row["offer_id"]),
                )):
            firm_id = int(offer["firm_id"])
            if slots.get(firm_id, 0) <= 0:
                continue
            slots[firm_id] -= 1
            selected.append(offer)
        return selected

    def _workforce_recovery_candidate_decisions(
            self, tick: int, existing_decisions: list[dict], *,
            participant_agent_id: int | None) -> list[dict]:
        """Wake unscheduled candidates to answer fair, already-recorded offers."""
        firms_config = self.config.get("firms", {})
        activation_tick = firms_config.get(
            "workforce_recovery_operational_activation_tick")
        if activation_tick is None or tick < int(activation_tick):
            return []
        excluded_sectors = {
            str(value).strip().lower()
            for value in firms_config.get(
                "workforce_recovery_excluded_sectors",
                ["health", "insurance"],
            )
        }
        already_scheduled = {
            int(decision["agent_id"]) for decision in existing_decisions
        }
        slots = self._workforce_recovery_firm_slots(tick)
        # Firm recovery decisions are already in existing_decisions and must
        # share the same headcount budget as candidate auto-accepts.
        self._consume_accept_slots(existing_decisions, slots, tick=tick)
        eligible_offers: list[dict] = []
        rows = self.store.query(
            "SELECT jo.id AS offer_id,jo.wage_cents AS offered_wage,"
            "ap.agent_id AS candidate_agent_id,j.wage_cents AS posted_wage,"
            "j.id AS job_id,j.firm_id,f.sector,f.currency_code AS firm_currency,"
            "candidate_wallet.currency_code AS candidate_currency,a.alive,a.retired,"
            "EXISTS(SELECT 1 FROM employments e "
            "WHERE e.agent_id=ap.agent_id AND e.status='active') AS employed "
            "FROM job_offers jo "
            "JOIN applications ap ON ap.id=jo.application_id "
            "JOIN jobs j ON j.id=ap.job_id "
            "JOIN firms f ON f.id=j.firm_id "
            "JOIN agents a ON a.id=ap.agent_id "
            "JOIN accounts candidate_wallet ON candidate_wallet.id=a.checking_account_id "
            "WHERE jo.status='pending' AND ap.state='negotiating' "
            "AND jo.proposer_agent_id<>ap.agent_id AND j.status='open' "
            "AND f.status IN ('private','listed') "
            "ORDER BY ap.agent_id,jo.wage_cents DESC,jo.id")
        for offer in rows:
            candidate_id = int(offer["candidate_agent_id"])
            if (self.e.engine_semantics_version >= 21
                    and not self.e.population.is_local(candidate_id, tick)):
                continue
            firm_id = int(offer["firm_id"])
            if (
                candidate_id in already_scheduled
                or (
                    participant_agent_id is not None
                    and candidate_id == participant_agent_id
                )
                or not bool(offer["alive"])
                or bool(offer["retired"])
                or bool(offer["employed"])
                or str(offer["sector"] or "").strip().lower() in excluded_sectors
                or int(offer["offered_wage"]) < int(offer["posted_wage"])
                or str(offer["candidate_currency"] or "USD")
                != str(offer["firm_currency"] or "USD")
                or slots.get(firm_id, 0) <= 0
            ):
                continue
            eligible_offers.append(dict(offer))

        decisions: list[dict] = []
        reasoning = "accepting a fair recorded recovery offer"
        for offer in self._select_offers_within_firm_slots(
                eligible_offers, slots):
            candidate_id = int(offer["candidate_agent_id"])
            decisions.append({
                "agent_id": candidate_id,
                "purpose": "workforce_recovery_candidate",
                "envelope": {
                    "reasoning": reasoning,
                    "actions": [{
                        "type": "accept_job_offer",
                        "offer_id": int(offer["offer_id"]),
                    }],
                    "belief_updates": [],
                },
                "reasoning": reasoning,
                "llm_call_id": None,
            })
        return decisions

    def _coordinate_workforce_recovery_candidate_acceptances(
            self, tick: int, decisions: list[dict], *,
            participant_agent_id: int | None) -> None:
        """Make scheduled and recovery candidate acceptances race-free."""
        firms_config = self.config.get("firms", {})
        activation_tick = firms_config.get(
            "workforce_recovery_operational_activation_tick")
        if activation_tick is None or tick < int(activation_tick):
            return
        excluded_sectors = {
            str(value).strip().lower()
            for value in firms_config.get(
                "workforce_recovery_excluded_sectors",
                ["health", "insurance"],
            )
        }
        offer_cache: dict[int, dict | None] = {}

        def offer_row(offer_id: int) -> dict | None:
            if offer_id not in offer_cache:
                row = self.store.query_one(
                    "SELECT jo.id AS offer_id,jo.status AS offer_status,"
                    "jo.proposer_agent_id,jo.wage_cents AS offered_wage,"
                    "ap.agent_id AS candidate_agent_id,ap.state AS application_state,"
                    "j.id AS job_id,j.status AS job_status,"
                    "j.wage_cents AS posted_wage,f.status AS firm_status,"
                    "f.sector,f.currency_code AS firm_currency,"
                    "candidate_wallet.currency_code AS candidate_currency,"
                    "a.alive,a.retired,"
                    "EXISTS(SELECT 1 FROM employments e "
                    " WHERE e.agent_id=ap.agent_id AND e.status='active') AS employed "
                    "FROM job_offers jo "
                    "JOIN applications ap ON ap.id=jo.application_id "
                    "JOIN jobs j ON j.id=ap.job_id "
                    "JOIN firms f ON f.id=j.firm_id "
                    "JOIN agents a ON a.id=ap.agent_id "
                    "JOIN accounts candidate_wallet "
                    " ON candidate_wallet.id=a.checking_account_id "
                    "WHERE jo.id=?",
                    (offer_id,),
                )
                offer_cache[offer_id] = dict(row) if row else None
            return offer_cache[offer_id]

        controlled_by_agent: dict[int, set[int]] = {}
        eligible_by_offer: dict[int, dict] = {}
        participant_jobs: set[int] = set()
        participant_candidates: set[int] = set()
        for decision in decisions:
            candidate_id = int(decision["agent_id"])
            envelope = decision.get("envelope") or {}
            actions = envelope.get("actions", []) if isinstance(
                envelope, dict) else []
            if not isinstance(actions, list):
                continue
            for action in actions:
                if not (
                    isinstance(action, dict)
                    and action.get("type") == "accept_job_offer"
                ):
                    continue
                offer_id = positive_integer_id(action.get("offer_id"))
                if offer_id is None:
                    continue
                offer = offer_row(offer_id)
                if (
                    not offer
                    or int(offer["candidate_agent_id"]) != candidate_id
                    or int(offer["proposer_agent_id"]) == candidate_id
                    or str(offer["sector"] or "").strip().lower()
                    in excluded_sectors
                ):
                    continue
                valid = (
                    offer["offer_status"] == "pending"
                    and offer["application_state"] == "negotiating"
                    and offer["job_status"] == "open"
                    and offer["firm_status"] in ("private", "listed")
                    and bool(offer["alive"])
                    and (self.e.engine_semantics_version < 21
                         or self.e.population.is_local(candidate_id, tick))
                    and not bool(offer["retired"])
                    and not bool(offer["employed"])
                    and int(offer["offered_wage"]) >= int(offer["posted_wage"])
                    and str(offer["candidate_currency"] or "USD")
                    == str(offer["firm_currency"] or "USD")
                )
                if (
                    participant_agent_id is not None
                    and candidate_id == participant_agent_id
                ):
                    if valid:
                        participant_jobs.add(int(offer["job_id"]))
                        participant_candidates.add(candidate_id)
                    continue
                controlled_by_agent.setdefault(candidate_id, set()).add(
                    offer_id)
                if valid:
                    eligible_by_offer[offer_id] = offer

        eligible = [
            offer for offer in eligible_by_offer.values()
            if int(offer["job_id"]) not in participant_jobs
            and int(offer["candidate_agent_id"]) not in participant_candidates
        ]
        # Share the remaining headcount budget with firm-side recovery accepts
        # already present on founder decisions (not candidate-controlled).
        slots = self._workforce_recovery_firm_slots(tick)
        self._consume_accept_slots(
            [decision for decision in decisions
             if int(decision["agent_id"]) not in controlled_by_agent],
            slots, tick=tick,
        )
        for offer in eligible:
            firm_id = self._offer_firm_id(int(offer["offer_id"]))
            if firm_id is not None:
                offer["firm_id"] = firm_id
        selected_by_candidate = {
            int(offer["candidate_agent_id"]): int(offer["offer_id"])
            for offer in self._select_offers_within_firm_slots(
                [row for row in eligible if "firm_id" in row], slots)
        }
        for decision in decisions:
            candidate_id = int(decision["agent_id"])
            controlled_ids = controlled_by_agent.get(candidate_id)
            if not controlled_ids:
                continue
            envelope = decision.get("envelope") or {}
            actions = envelope.get("actions", [])
            selected_offer_id = selected_by_candidate.get(candidate_id)
            selected_action = None
            removed = []
            retained = []
            for action in actions:
                offer_id = (
                    positive_integer_id(action.get("offer_id"))
                    if isinstance(action, dict)
                    and action.get("type") == "accept_job_offer"
                    else None
                )
                if offer_id not in controlled_ids:
                    retained.append(action)
                    continue
                if (
                    selected_offer_id == offer_id
                    and selected_action is None
                ):
                    selected_action = dict(action)
                else:
                    removed.append(dict(action))
            if selected_action is not None:
                retained.append(selected_action)
            envelope["actions"] = retained
            if removed or selected_action is None:
                decision["candidate_acceptance_overrides"] = {
                    "removed": removed,
                    "selected_offer_id": selected_offer_id,
                }

    def _attach_civic_decision_context(self, tick: int, decision: dict) -> None:
        if (
            int(self.config.get("engine_semantics_version", 1)) < 12
            or not self.e.city.enabled
            or decision.get("attention_context_key")
        ):
            return
        agent_id = int(decision["agent_id"])
        agent = self.store.query_one(
            "SELECT * FROM agents WHERE id=? AND alive=1", (agent_id,))
        if agent is None:
            return
        if int(self.config.get("engine_semantics_version", 1)) >= 21 and (
                int(agent['age']) < 18 or not self.e.population.is_local(agent_id, tick)):
            # Outside controls can submit return commands without doing local
            # memory work or recording attention in the city they have left.
            return
        context = self.ctx.build(agent, tick)
        purpose = str(decision.get("purpose") or context.get("purpose") or "decision")
        context_key, source_event_ids = self.e.city.persist_attention_context(
            agent_id,
            tick,
            purpose,
            context.get("attention", {}),
        )
        decision["attention_context_key"] = context_key or None
        decision["attention_source_event_ids"] = source_event_ids

    async def _decide_guarded(self, tick: int, agent):
        try:
            return await self._decide_one(tick, agent)
        except (BudgetExceeded, GatewayInterrupted, ProviderUnavailable,
                ProviderConfigurationError):
            # A route/configuration failure is not one citizen's bad luck; it
            # must pause the run visibly like any other provider failure.
            raise
        except Exception as exc:
            return exc

    async def _decide_pipelined_guarded(
        self,
        tick: int,
        agent,
        *,
        preparation_gate: asyncio.Semaphore,
        dispatch_gate: asyncio.Semaphore,
        pipeline_gate: asyncio.Semaphore,
    ):
        """Prepare ahead of dispatch without creating an unbounded cohort."""
        try:
            async with pipeline_gate:
                self._decision_pipeline_active += 1
                self._decision_pipeline_peak = max(
                    self._decision_pipeline_peak,
                    self._decision_pipeline_active,
                )
                try:
                    # Preserve the long-standing _decide_one override seam used
                    # by replay fault injection and specialized runtimes.  Only
                    # the built-in implementation is safe to split in two.
                    if (
                        getattr(self._decide_one, "__func__", None)
                        is not AgentRuntime._decide_one
                    ):
                        async with dispatch_gate:
                            await asyncio.sleep(0)
                            return await self._decide_one(tick, agent)
                    async with preparation_gate:
                        # This unconditional yield is the serving-loop boundary
                        # retained from _bounded: only one configured batch may
                        # perform synchronous SQL before I/O is polled again.
                        await asyncio.sleep(0)
                        self._decision_preparing += 1
                        self._decision_preparing_peak = max(
                            self._decision_preparing_peak,
                            self._decision_preparing,
                        )
                        try:
                            prepared = self._prepare_decision(tick, agent)
                        finally:
                            self._decision_preparing -= 1
                    # FIFO semaphore admission preserves the old cohort order.
                    # Gateway gates remain authoritative for provider capacity.
                    async with dispatch_gate:
                        return await self._complete_prepared_decision(prepared)
                finally:
                    self._decision_pipeline_active -= 1
        except (BudgetExceeded, GatewayInterrupted, ProviderUnavailable,
                ProviderConfigurationError):
            # A route/configuration failure is not one citizen's bad luck; it
            # must pause the run visibly like any other provider failure.
            raise
        except Exception as exc:
            return exc

    def decision_pipeline_status(self) -> dict[str, int]:
        """Return content-free scheduling telemetry for the operator view."""
        return {
            "preparation_width": self.decision_preparation_width,
            "pipeline_width": self.decision_pipeline_width,
            "active": self._decision_pipeline_active,
            "peak_active": self._decision_pipeline_peak,
            "preparing": self._decision_preparing,
            "peak_preparing": self._decision_preparing_peak,
        }

    def _prepare_decision(self, tick: int, a) -> PreparedDecision:
        """Build and persist one authoritative prompt context synchronously."""
        context = self.ctx.build(a, tick)
        agent_id = int(a["id"])
        self.ctx.persist_inbox_read_context(agent_id, tick, context)
        purpose = context.get("purpose", "decision")
        if self.inventory_audit is not None:
            currency = str(self.store.scalar(
                "SELECT currency_code FROM accounts WHERE id=?",
                (a["checking_account_id"],), default="USD"))
            observation = probe_consumption_demand(
                str(purpose), context, self.inventory_audit.goods_catalog(currency))
            self.inventory_audit.record_demand(tick, a, currency, observation)
        attention_context_key, attention_source_event_ids = (
            self.e.city.persist_attention_context(
                agent_id,
                tick,
                str(purpose),
                context.get("attention", {}),
            )
            if int(self.config.get("engine_semantics_version", 1)) >= 12
            else ("", [])
        )
        semantics = int(self.config.get("engine_semantics_version", 1))
        if 7 <= semantics < 11 and a["population_tier"] != "core":
            return PreparedDecision(
                agent_id=agent_id,
                purpose=str(purpose),
                context=context,
                request=None,
                scripted_envelope=scripted_decision(purpose, context),
                attention_context_key=attention_context_key,
                attention_source_event_ids=attention_source_event_ids,
            )

        system, user = self.ctx.render_prompt(context)
        llm_config = self.config.get("llm", {})
        request = LLMRequest(
            role=a["role"] or "citizen",
            purpose=purpose,
            system=system,
            user=user,
            context=context,
            agent_id=agent_id,
            tick=tick,
            max_tokens=_decision_output_budget(llm_config, str(purpose)),
        )
        return PreparedDecision(
            agent_id=agent_id,
            purpose=str(purpose),
            context=context,
            request=request,
            scripted_envelope=None,
            attention_context_key=attention_context_key,
            attention_source_event_ids=attention_source_event_ids,
            typed_menu=self.typed_policy.prepare(context, tick),
        )

    async def _complete_prepared_decision(
        self,
        prepared: PreparedDecision,
    ) -> Optional[dict]:
        """Dispatch a prepared request and normalize its decision envelope."""
        context = prepared.context
        if prepared.scripted_envelope is not None:
            env = prepared.scripted_envelope
            return {
                "agent_id": prepared.agent_id,
                "purpose": prepared.purpose,
                "envelope": env,
                "reasoning": env.get("reasoning", ""),
                "llm_call_id": None,
                "communication_sources": context.get("communication_sources", []),
                "communication_read_context_key": context.get(
                    "communication_read_context_key"),
                "attention_context_key": prepared.attention_context_key or None,
                "attention_source_event_ids": prepared.attention_source_event_ids,
            }

        if prepared.request is None:
            raise RuntimeError("prepared model decision has no request")
        from .selection_services import SelectionService
        selector = SelectionService(self.gw, self.config)
        selection_receipts = []
        if selector.enabled("attention", prepared.request.tick) and context.get("memories"):
            from dataclasses import replace
            memories, receipt = await selector.rank_attention(
                prepared.agent_id, prepared.request.tick, context["memories"],
                goals=context.get("decision_goals", context.get("beliefs", {})), record_event=False)
            if receipt:
                selection_receipts.append(receipt)
            context = {**context, "memories": memories}
            system, user = self.ctx.render_prompt(context)
            prepared = prepared._replace(context=context,
                request=replace(prepared.request, context=context, system=system, user=user),
                typed_menu=self.typed_policy.prepare(context, prepared.request.tick))
        typed = (await self.typed_policy.complete(prepared.request, prepared.typed_menu)
                 if prepared.typed_menu is not None else None)
        resp = typed.response if typed is not None else await self.gw.complete(prepared.request)
        env = typed.envelope if typed is not None else (dict(resp.parsed) if isinstance(resp.parsed, dict) else {})
        raw_reasoning = str(env.get("reasoning", "")).strip()
        ws = getattr(self.e, "world_state", None)
        claims_cache = (
            ws.numeric_claims_cache
            if ws is not None and ws.is_ready(prepared.request.tick)
            else None
        )
        public_reasoning = sanitize_model_numeric_narrative(
            raw_reasoning,
            grounding_enabled=model_grounding_active(
                self.config, prepared.request.tick),
            fallback=(
                "I used the current structured engine facts to choose this action."
            ),
            sources=_decision_numeric_sources(context),
            claims_cache=claims_cache,
        )
        if typed is not None and typed.suppress_reasoning:
            public_reasoning = ""
        if raw_reasoning or public_reasoning:
            env["reasoning"] = public_reasoning
        return {
            "agent_id": prepared.agent_id,
            "purpose": prepared.purpose,
            "envelope": env,
            "reasoning": public_reasoning,
            "numeric_claims_redacted": public_reasoning != raw_reasoning,
            "llm_call_id": getattr(resp, "call_id", None),
            **({"typed_receipt": typed.receipt} if typed is not None else {}),
            "selection_receipts": selection_receipts,
            "communication_sources": context.get("communication_sources", []),
            "communication_read_context_key": context.get(
                "communication_read_context_key"),
            "attention_context_key": prepared.attention_context_key or None,
            "attention_source_event_ids": prepared.attention_source_event_ids,
        }

    async def _decide_one(self, tick: int, a) -> Optional[dict]:
        prepared = self._prepare_decision(tick, a)
        return await self._complete_prepared_decision(prepared)

    def _recovery_employment_target(
            self, actor_id: int, action: dict, phase: str) -> tuple[int, int, str] | None:
        """Return only a currently authorized, live recovery employment action."""
        action_type = str(action.get("type") or "")
        if action_type not in {
                "post_job", "make_job_offer", "counter_job_offer",
                "accept_job_offer", "hire"}:
            return None
        try:
            if action_type == "post_job":
                firm_id = int(action.get("firm_id", 0))
                if firm_id <= 0:
                    firm_id = int(self.executor._owned_firm(actor_id) or 0)
                if firm_id <= 0 or not self.executor._controls_firm(actor_id, firm_id):
                    return None
                return firm_id, int(action.get("wage", -1)), action_type
            if action_type == "make_job_offer":
                if self.executor.engine_semantics_version < 6:
                    return None
                application_id = int(action.get("application_id", 0))
                application = self.executor._job_offer_application(application_id)
                if application is None:
                    return None
                if not self.executor._controls_firm(actor_id, int(application["firm_id"])):
                    return None
                if int(application["agent_id"]) == actor_id:
                    return None
                if not self.executor._alive(int(application["agent_id"])):
                    return None
                wage_cents = int(action.get("wage", -1))
                if wage_cents < 0 or not self.executor._job_currency_matches(application):
                    return None
                pending_offer = self.store.query_one(
                    "SELECT 1 FROM job_offers WHERE application_id=? AND status='pending' LIMIT 1",
                    (application_id,),
                )
                if pending_offer is not None:
                    return None
                return int(application["firm_id"]), wage_cents, action_type
            if action_type == "hire":
                if self.executor.engine_semantics_version >= 6 and phase != "FIXTURE":
                    return None
                application_id = int(action.get("application_id", 0))
                application = self.store.query_one(
                    "SELECT * FROM applications WHERE id=? AND state='pending'", (application_id,))
                if application is None or not self.executor._alive(int(application["agent_id"])):
                    return None
                job = self.store.query_one(
                    "SELECT firm_id,wage_cents FROM jobs WHERE id=? AND status='open'",
                    (int(application["job_id"]),))
                if job is None or not self.executor._controls_firm(actor_id, int(job["firm_id"])):
                    return None
                return int(job["firm_id"]), int(job["wage_cents"]), action_type
            if self.executor.engine_semantics_version < 6:
                return None
            offer_id = int(action.get("offer_id", 0))
            offer = self.executor._job_offer(offer_id)
            if (self.executor._job_offer_counterparty_error(actor_id, offer)
                    or not self.executor._alive(int(offer["agent_id"]))
                    or not self.executor._job_currency_matches(offer)):
                return None
            wage = (int(action.get("wage", -1))
                    if action_type == "counter_job_offer" else int(offer["wage_cents"]))
            return int(offer["firm_id"]), wage, action_type
        except (KeyError, IndexError, TypeError, ValueError):
            return None

    def _recovery_hiring_state(
            self, tick: int, firm_id: int,
            wage_cents: int) -> RecoveryHiringState | None:
        """Reassess live firm economics at the actual action wage."""
        firm = self.store.query_one("SELECT * FROM firms WHERE id=?", (firm_id,))
        if firm is None:
            return None
        recovery = self.ctx._firm_view(firm, tick).get("recovery")
        if not isinstance(recovery, dict) or not bool(recovery.get("active")):
            return None
        settings = recovery.get("settings")
        inputs = recovery.get("inputs")
        if not isinstance(settings, dict) or not isinstance(inputs, dict):
            return RecoveryHiringState(
                0, None, 0, 1, "recovery pricing inputs are invalid")
        try:
            floor = int(settings["wage_floor_cents"])
            assessment = assess_recovery(
                enabled=True,
                settings=settings,
                price_cents=int(inputs["price_cents"]),
                input_cost_cents=int(inputs["input_cost_cents"]),
                output_per_worker=int(inputs["output_per_worker"]),
                pay_interval_ticks=int(inputs["pay_interval_ticks"]),
                wage_cents=int(wage_cents),
                cash_cents=int(inputs["cash_cents"]),
                current_payroll_cents=int(inputs["current_payroll_cents"]),
                current_headcount=int(inputs["current_headcount"]),
                target_headcount=int(inputs["target_headcount"]),
                recent_sales_units=int(inputs["recent_sales_units"]),
                unmet_demand_units=int(inputs.get("unmet_demand_units", 0)),
            )
            max_hires = max(0, int(settings["max_hires_per_firm_per_period"]))
            open_vacancies = max(0, int(recovery.get("open_vacancies", 1)))
        except (KeyError, TypeError, ValueError):
            return RecoveryHiringState(
                0, None, 0, 1, "recovery pricing inputs are invalid")
        return RecoveryHiringState(
            floor, assessment, max_hires, open_vacancies, None)

    @staticmethod
    def _recovery_hire_approval_key(
            tick: int, actor_id: int, action: dict,
            phase: str) -> tuple[int, int, str, str, int] | None:
        action_type = str(action.get("type") or "")
        target_field = {
            "hire": "application_id",
            "accept_job_offer": "offer_id",
        }.get(action_type)
        if target_field is None:
            return None
        try:
            target_id = int(action.get(target_field, 0))
        except (TypeError, ValueError):
            return None
        if target_id <= 0:
            return None
        return int(tick), int(actor_id), str(phase), action_type, target_id

    def _recovery_pricing_target(
            self, actor_id: int, action: dict) -> tuple[int, int] | None:
        """Return a controlled firm's requested price, if this is one."""
        if str(action.get("type") or "") != "set_price":
            return None
        try:
            firm_id = int(action.get("firm_id", 0))
            if firm_id <= 0:
                firm_id = int(self.executor._owned_firm(actor_id) or 0)
            price_cents = int(action.get("price", 0))
        except (TypeError, ValueError):
            return None
        if firm_id <= 0 or not self.executor._controls_firm(actor_id, firm_id):
            return None
        return firm_id, price_cents

    def _recovery_price_floor(
            self, tick: int, firm_id: int) -> tuple[int | None, str | None] | None:
        """Return the live recovery price floor or a fail-closed reason."""
        firm = self.store.query_one("SELECT * FROM firms WHERE id=?", (firm_id,))
        if firm is None:
            return None
        recovery = self.ctx._firm_view(firm, tick).get("recovery")
        if not isinstance(recovery, dict) or not bool(recovery.get("active")):
            return None
        settings = recovery.get("settings")
        inputs = recovery.get("inputs")
        if not isinstance(settings, dict) or not isinstance(inputs, dict):
            return None, "recovery pricing inputs are invalid"
        try:
            floor = int(settings["wage_floor_cents"])
            minimum_prices = [minimum_viable_price_cents(
                input_cost_cents=int(inputs["input_cost_cents"]),
                output_per_worker=int(inputs["output_per_worker"]),
                pay_interval_ticks=int(inputs["pay_interval_ticks"]),
                wage_cents=floor,
                settings=settings,
            )]
            for employment in self.store.query(
                    "SELECT wage_cents,pay_interval_ticks FROM employments "
                    "WHERE firm_id=? AND status='active' ORDER BY id", (firm_id,)):
                minimum_prices.append(minimum_viable_price_cents(
                    input_cost_cents=int(inputs["input_cost_cents"]),
                    output_per_worker=int(inputs["output_per_worker"]),
                    pay_interval_ticks=int(employment["pay_interval_ticks"]),
                    wage_cents=int(employment["wage_cents"]),
                    settings=settings,
                ))
        except (KeyError, TypeError, ValueError):
            return None, "recovery pricing inputs are invalid"
        if any(value is None for value in minimum_prices):
            return None, "nonpositive output cannot support a recovery wage"
        return max(int(value) for value in minimum_prices), None

    def _pre_recovery_employment_action(
            self, tick: int, actor_id: int, action: dict, phase: str) -> str | None:
        self._reset_recovery_hire_count(tick)
        approval_key = self._recovery_hire_approval_key(
            tick, actor_id, action, phase)
        if approval_key is not None:
            self._recovery_approved_hires.pop(approval_key, None)
        target = self._recovery_employment_target(actor_id, action, phase)
        if target is not None:
            firm_id, wage_cents, action_type = target
            state = self._recovery_hiring_state(tick, firm_id, wage_cents)
            if state is not None:
                if state.error is not None:
                    return f"recovery policy rejects action: {state.error}"
                if (state.assessment is None
                        or state.wage_floor_cents <= 0
                        or wage_cents < state.wage_floor_cents):
                    return "recovery policy rejects a wage below the configured floor"
                if state.assessment.allowed_new_hires < 1:
                    return f"recovery policy rejects action: {state.assessment.reason}"
                if action_type == "post_job" and state.open_vacancies > 0:
                    return "recovery policy rejects duplicate live vacancy"
                if (action_type in {"hire", "accept_job_offer"}
                        and self._recovery_completed_hires.get(firm_id, 0)
                        >= state.max_hires):
                    return "recovery policy rejects hire cap for this period"
                if approval_key is not None:
                    self._recovery_approved_hires[approval_key] = firm_id

        pricing_target = self._recovery_pricing_target(actor_id, action)
        if pricing_target is None:
            return None
        firm_id, requested_price = pricing_target
        constraint = self._recovery_price_floor(tick, firm_id)
        if constraint is None:
            return None
        minimum_price, error = constraint
        if error is not None:
            return f"recovery policy rejects price: {error}"
        if requested_price < int(minimum_price):
            return "recovery policy rejects price below the recovery wage margin"
        return None

    def _post_recovery_employment_action(
            self, tick: int, actor_id: int, action: dict, phase: str, result: dict) -> None:
        approval_key = self._recovery_hire_approval_key(
            tick, actor_id, action, phase)
        approved_firm_id = (
            self._recovery_approved_hires.pop(approval_key, None)
            if approval_key is not None else None
        )
        if approved_firm_id is None or not result.get("ok"):
            return
        employment_id = int(result.get("employment_id") or 0)
        if employment_id <= 0:
            return
        employment = self.store.query_one(
            "SELECT firm_id,wage_cents FROM employments WHERE id=?", (employment_id,))
        if employment is None:
            return
        firm_key = int(employment["firm_id"])
        if firm_key != approved_firm_id:
            return
        self._recovery_completed_hires[firm_key] = (
            self._recovery_completed_hires.get(firm_key, 0) + 1)

    def _reset_recovery_hire_count(self, tick: int) -> None:
        if getattr(self, "_recovery_hire_tick", None) != int(tick):
            self._recovery_hire_tick = int(tick)
            self._recovery_completed_hires = {}
            self._recovery_approved_hires = {}
        elif not hasattr(self, "_recovery_completed_hires"):
            self._recovery_completed_hires = {}
        if not hasattr(self, "_recovery_approved_hires"):
            self._recovery_approved_hires = {}

    # ── EXECUTION: apply (deterministic order) ───────────────────────────────
    def execute_decisions(self, tick: int, decisions: list[dict]) -> None:
        self._reset_recovery_hire_count(tick)
        agent_ids = [int(d["agent_id"]) for d in decisions]
        with self.executor.batch_cache(agent_ids), self.mem.cache_beliefs(agent_ids):
            self._execute_decisions_inner(tick, decisions)

    def _execute_decisions_inner(self, tick: int, decisions: list[dict]) -> None:
        decision_memories: list[tuple[int, int, str, str, float, str, int, int]] = []
        for d in decisions:
            agent_id = d["agent_id"]
            if d.get("numeric_claims_redacted"):
                self.store.log_event(
                    tick,
                    "model_numeric_narrative_redacted",
                    {
                        "agent_id": int(agent_id),
                        "model_call_id": d.get("llm_call_id"),
                        "purpose": str(d.get("purpose") or "decision"),
                        "reason": "ungrounded_numeric_claim",
                    },
                    phase="EXECUTION",
                    subject_type="agent",
                    subject_id=int(agent_id),
                    importance=1.0,
                )
            operational_overrides = d.get("operational_overrides") or []
            if operational_overrides:
                self.store.log_event(
                    tick,
                    "workforce_recovery_model_action_replaced",
                    {
                        "agent_id": int(agent_id),
                        "model_call_id": d.get("llm_call_id"),
                        "actions": operational_overrides,
                        "replacement": "deterministic_workforce_recovery",
                    },
                    phase="EXECUTION",
                    subject_type="agent",
                    subject_id=int(agent_id),
                    importance=1.5,
                )
            candidate_overrides = d.get(
                "candidate_acceptance_overrides") or {}
            if candidate_overrides:
                self.store.log_event(
                    tick,
                    "workforce_recovery_candidate_actions_coordinated",
                    {
                        "agent_id": int(agent_id),
                        "model_call_id": d.get("llm_call_id"),
                        **candidate_overrides,
                    },
                    phase="EXECUTION",
                    subject_type="agent",
                    subject_id=int(agent_id),
                    importance=1.0,
                )
            env = d["envelope"] or {}
            actions = env.get("actions", []) if isinstance(env, dict) else []
            if not isinstance(actions, list):
                # Model output is a proposal: a malformed action list is
                # rejected, never allowed to crash the phase into a stuck pause.
                actions = []
            supplier_warning_protocol = (
                d.get("llm_call_id") is None
                and any(
                    isinstance(action, dict)
                    and action.get("policy_contract_hash")
                    == SUPPLIER_WARNING_POLICY_CONTRACT_HASH
                    for action in actions
                )
            )
            decision_id = None
            method = None
            if int(self.config.get("engine_semantics_version", 1)) >= 8:
                decision_id, method = self._record_decision(tick, d)
                if int(self.config.get("engine_semantics_version", 1)) >= 12:
                    self.e.city.bind_attention_decision(
                        d.get("attention_context_key"), decision_id)
                    for source_event_id in d.get(
                            "attention_source_event_ids", []):
                        self.causal.create(
                            "event",
                            int(source_event_id),
                            "decision",
                            decision_id,
                            "cited",
                            "actor_claim",
                            created_tick=tick,
                            actor_agent_id=int(agent_id),
                            method=method,
                            provenance={
                                "attention_context_key": d.get(
                                    "attention_context_key"),
                                "lane_limit": self.e.city.lane_limit,
                            },
                        )
                if not supplier_warning_protocol:
                    for source in d.get("communication_sources", []):
                        self.causal.create(
                            "memory", int(source["memory_id"]),
                            "decision", decision_id,
                            "motivated", "actor_claim",
                            actor_agent_id=int(agent_id),
                            method=method,
                            provenance={
                                "message_id": int(source["message_id"]),
                                "read_context_key": d.get("communication_read_context_key"),
                            },
                        )
            model_call_id = d.get("llm_call_id")
            rationale = str(d.get("reasoning") or "").strip()[:500]
            attributed_actions = []
            for action in actions:
                if model_call_id is not None:
                    action = _normalize_model_action(action)
                if not isinstance(action, dict):
                    attributed_actions.append(action)
                    continue
                attributed = dict(action)
                # Provenance is execution metadata, not model-controlled state.
                # Always bind an LLM-originated action to the authoritative call
                # record returned by the gateway, regardless of model output.
                if model_call_id is not None:
                    attributed["model_call_id"] = model_call_id
                if rationale and not attributed.get("rationale_summary"):
                    attributed["rationale_summary"] = rationale
                attributed_actions.append(attributed)
            ext_sub_id = d.get("external_submission_id")
            need_proposals = decision_id is not None and not supplier_warning_protocol or supplier_warning_protocol
            need_events = ext_sub_id is not None
            last_proposal_id = (
                int(self.store.scalar(
                    "SELECT COALESCE(MAX(id),0) FROM action_proposals", default=0))
                if need_proposals else 0
            )
            last_event_id = (
                int(self.store.scalar(
                    "SELECT COALESCE(MAX(id),0) FROM events", default=0))
                if need_events else 0
            )
            results = self.executor.execute_actions(
                tick, agent_id, attributed_actions, phase="EXECUTION")
            record_execution_receipt(self.store, tick, d, results)
            proposals = (
                self.store.query(
                    "SELECT id,payload_json FROM action_proposals WHERE id>? AND tick=? AND actor_id=? "
                    "ORDER BY id",
                    (last_proposal_id, tick, agent_id),
                )
                if need_proposals else []
            )
            if decision_id is not None and not supplier_warning_protocol:
                for proposal in proposals:
                    self.causal.create(
                        "decision", decision_id,
                        "action_proposal", int(proposal["id"]),
                        "triggered", "engine",
                        created_tick=tick,
                        provenance={"execution_order": "agent_id_action_sequence"},
                    )
            if d.get("participant_action_id") is not None:
                self.participant.complete(d.get("participant_action_id"), results, tick)
            external = getattr(self, "external", None)
            if external is not None and ext_sub_id is not None:
                self.mem.flush_belief_updates()
                external_event_ids = [int(row["id"]) for row in self.store.query(
                    "SELECT id FROM events WHERE id>? ORDER BY id", (last_event_id,))]
                external.complete(
                    ext_sub_id, results, tick,
                    event_ids=external_event_ids,
                    resulting_state_hash=external.state_hash(agent_id))
            belief_updates = env.get("belief_updates", [])
            self.mem.apply_belief_updates(
                agent_id, belief_updates, tick,
                source=str(d.get("purpose") or "decision"),
                source_llm_call_id=d.get("llm_call_id"))
            if decision_id is not None:
                if belief_updates:
                    self.mem.flush_belief_updates()
                for update in belief_updates or []:
                    if not isinstance(update, dict) or update.get("key") is None:
                        continue
                    belief = self.store.query_one(
                        "SELECT id FROM beliefs WHERE agent_id=? AND key=?",
                        (agent_id, str(update["key"])),
                    )
                    if belief is None:
                        continue
                    for source in d.get("communication_sources", []):
                        self.causal.create(
                            "memory", int(source["memory_id"]),
                            "belief", int(belief["id"]),
                            "triggered", "engine",
                            created_tick=tick,
                            provenance={
                                "decision_id": decision_id,
                                "rule": (
                                    SUPPLIER_WARNING_POLICY_ID
                                    if supplier_warning_protocol else "decision_belief_update"
                                ),
                            },
                        )
                    if supplier_warning_protocol:
                        for action, proposal in zip(attributed_actions, proposals):
                            if (not isinstance(action, dict)
                                    or action.get("causal_belief_key") != str(update["key"])):
                                continue
                            self.causal.create(
                                "belief", int(belief["id"]),
                                "action_proposal", int(proposal["id"]),
                                "motivated", "actor_claim",
                                created_tick=tick,
                                actor_agent_id=int(agent_id),
                                method=SUPPLIER_WARNING_POLICY_ID,
                                provenance={
                                    "decision_id": decision_id,
                                    "policy_contract_hash": action["policy_contract_hash"],
                                    "policy_input_hash": action["policy_input_hash"],
                                    "read_context_key": d.get(
                                        "communication_read_context_key"),
                                },
                            )
            reasoning = (d.get("reasoning") or "").strip()
            if reasoning:
                decision_memories.append((
                    agent_id, tick, "observation", f"I decided: {reasoning}",
                    1.0, '["self"]', tick, 0,
                ))
        if decision_memories:
            self.mem.observe_many(decision_memories)

    def _record_decision(self, tick: int, decision: dict) -> tuple[int, str]:
        agent_id = int(decision["agent_id"])
        purpose = str(decision.get("purpose") or "decision")
        if decision.get("participant_action_id") is not None:
            method = "participant"
        elif decision.get("llm_call_id") is not None:
            method = "model_call"
        else:
            method = "scripted_policy"
        identity = {
            "tick": int(tick),
            "agent_id": agent_id,
            "purpose": purpose,
            "method": method,
        }
        dedupe_key = hashlib.sha256(
            json.dumps(identity, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        reasoning_fingerprint = hashlib.sha256(
            str(decision.get("reasoning") or "").encode("utf-8")
        ).hexdigest()
        self.store.execute(
            "INSERT OR IGNORE INTO agent_decisions "
            "(dedupe_key,tick,agent_id,purpose,method,model_call_id,read_context_key,"
            "attention_context_key,reasoning_fingerprint) VALUES (?,?,?,?,?,?,?,?,?)",
            (
                dedupe_key, tick, agent_id, purpose, method,
                decision.get("llm_call_id"),
                decision.get("communication_read_context_key"),
                decision.get("attention_context_key"),
                reasoning_fingerprint,
            ),
        )
        row = self.store.query_one(
            "SELECT id,reasoning_fingerprint,attention_context_key "
            "FROM agent_decisions WHERE dedupe_key=?",
            (dedupe_key,),
        )
        if row["reasoning_fingerprint"] != reasoning_fingerprint:
            raise RuntimeError("decision replay identity mismatch")
        if row["attention_context_key"] != decision.get("attention_context_key"):
            raise RuntimeError("decision attention context replay identity mismatch")
        return int(row["id"]), method

    # ── observation capture from engine events ───────────────────────────────
    _STATIC_OBSERVATION_TEXT = {
        "hired": "I got a job.",
        "fired": "I was let go from my job.",
        "loan_default": "I defaulted on a loan.",
        "loan_arrears": "I missed a loan payment.",
        "illness_onset": "I fell ill.",
        "recovery": "I recovered.",
        "goods_sale": "I bought goods.",
        "retirement": "I retired.",
        "benefit_paid": "I received an unemployment benefit payment.",
        "policy_bought": "I took out health insurance.",
        "policy_lapsed": "My health insurance lapsed - I couldn't pay the premium.",
        "insurance_claim": "My insurance covered part of my medical bill.",
        "pitch_made": "I pitched my company to the venture fund.",
        "vc_funded": "My company raised a venture round.",
    }
    _PAYLOAD_OBSERVATION_KINDS = frozenset({
        "wage_paid", "loan_originated", "deposit_move", "birth",
        "parenthood", "household_child_support", "bank_failure", "death",
    })

    def capture_event_observations(self, tick: int) -> None:
        events = self.store.query_tuples(
            "SELECT kind, subject_type, subject_id, importance, payload_json "
            "FROM events WHERE tick=? AND kind NOT IN "
            "('action_rejected','metrics_snapshot','arrival_scheduled',"
            "'belief_updated','belief_update_normalized','belief_update_rejected',"
            "'model_numeric_narrative_redacted') "
            "ORDER BY id", (tick,))
        semantics = int(self.config.get("engine_semantics_version", 1))
        static_desc = self._STATIC_OBSERVATION_TEXT
        payload_kinds = self._PAYLOAD_OBSERVATION_KINDS
        obs_rows: list[tuple[int, int, str, str, float, str, int, int]] = []
        for kind, subject_type, subject_id, importance_raw, payload_raw in events:
            if semantics >= 21 and kind in {
                "participant_control_acquired", "participant_control_released",
                "participant_action_queued", "participant_action_replaced", "participant_idle",
            }:
                # Controller leases are operational input, never lived memories.
                continue
            needs_payload = (
                kind in payload_kinds
                or (
                    isinstance(payload_raw, str)
                    and ("bank_id" in payload_raw or "to_bank" in payload_raw or "firm_id" in payload_raw)
                )
            )
            payload = (load_json(payload_raw, {}) or {}) if needs_payload else None
            importance = float(importance_raw)
            # Direct-subject observation.
            if subject_type == "agent" and subject_id:
                if payload is None:
                    desc = static_desc.get(kind) or f"Something happened: {kind}."
                    ents_json = '["self"]'
                else:
                    desc = self._describe(kind, payload)
                    ents = self._entities(kind, payload)
                    ents_json = '["self"]' if len(ents) == 1 else json.dumps(ents)
                obs_rows.append((
                    int(subject_id), tick, "observation",
                    desc, importance, ents_json, tick, 0,
                ))
            # Bank failure / rumor concern depositors of that bank.
            if kind == "bank_failure":
                bank_id = payload.get("bank_id") if payload else None
                ents_json = json.dumps([f"bank:{bank_id}", f"rumor_bank:{bank_id}"])
                text = f"My bank (bank {bank_id}) failed."
                for dep in self._depositors(bank_id):
                    obs_rows.append((dep, tick, "observation", text, 5.0, ents_json, tick, 0))
            if kind == "death":
                text = f"{(payload or {}).get('name','Someone')} has died."
                for tie in self._ties((payload or {}).get("agent_id")):
                    obs_rows.append((tie, tick, "observation", text, 3.0, '["death"]', tick, 0))
        if obs_rows:
            self.mem.observe_many(obs_rows)

    def _describe(self, kind: str, payload: dict) -> str:
        static = self._STATIC_OBSERVATION_TEXT.get(kind)
        if static is not None:
            return static
        if kind == "wage_paid":
            return f"I was paid {payload.get('wage_cents',0)}c."
        if kind == "loan_originated":
            return f"My loan of {payload.get('amount_cents',0)}c was approved."
        if kind == "deposit_move":
            return f"I moved my deposits to bank {payload.get('to_bank')}."
        if kind == "birth":
            return ("I was born." if int(self.config.get("engine_semantics_version", 1)) >= 15
                    and "birth_key" in payload else "A new dependent joined my household.")
        if kind == "parenthood":
            return f"I became responsible for child {payload.get('child_agent_id')}'s household needs."
        if kind == "household_child_support":
            return (
                f"Child {payload.get('child_agent_id')} received {payload.get('purchased_units', 0)} food units "
                f"from my budget for {payload.get('spent_cents', 0)} {payload.get('currency_code', '')} minor units; "
                f"{payload.get('unmet_units', 0)} units remain unmet."
            )
        return f"Something happened: {kind}."

    def _entities(self, kind: str, payload: dict) -> list[str]:
        ents = ["self"]
        if "bank_id" in payload:
            ents.append(f"bank:{payload['bank_id']}")
        if "to_bank" in payload:
            ents.append(f"bank:{payload['to_bank']}")
        if "firm_id" in payload:
            ents.append(f"firm:{payload['firm_id']}")
        return ents

    def _depositors(self, bank_id) -> list[int]:
        if bank_id is None:
            return []
        rows = self.store.query(
            "SELECT DISTINCT owner_id FROM accounts WHERE bank_id=? AND owner_type='agent'", (bank_id,))
        return [int(r["owner_id"]) for r in rows if r["owner_id"] is not None]

    def _ties(self, agent_id) -> list[int]:
        if agent_id is None:
            return []
        rows = self.store.query(
            "SELECT CASE WHEN agent_a=? THEN agent_b ELSE agent_a END AS other FROM social_ties "
            "WHERE agent_a=? OR agent_b=?", (agent_id, agent_id, agent_id))
        return [int(r["other"]) for r in rows]

    # ── MEMORY: nightly compression + belief extraction ──────────────────────
    async def compress_memories(self, tick: int) -> None:
        # Only agents with observations today need compressing.
        living_world = int(self.config.get("engine_semantics_version", 1)) >= 5
        if living_world:
            rows = self.store.query(
                "SELECT DISTINCT m.agent_id,a.population_tier FROM memories m "
                "JOIN agents a ON a.id=m.agent_id "
                "WHERE m.tick=? AND m.kind='observation' "
                "AND m.agent_id NOT IN (SELECT agent_id FROM memories "
                "WHERE tick=? AND kind='summary') ORDER BY m.agent_id", (tick, tick))
        else:
            rows = self.store.query(
                "SELECT DISTINCT agent_id,NULL AS population_tier FROM memories "
                "WHERE tick=? AND kind='observation' "
                "AND agent_id NOT IN (SELECT agent_id FROM memories "
                "WHERE tick=? AND kind='summary') ORDER BY agent_id", (tick, tick))
        rollup_every = max(1, int(
            self.config.get("cognition", {}).get("memory_rollup_every", 7)))
        eligible = None
        if self.e.engine_semantics_version >= 21:
            candidates = {int(row['agent_id']) for row in rows}
            if tick % rollup_every == 0:
                candidates.update(int(row['agent_id']) for row in self.store.query(
                    "SELECT DISTINCT agent_id FROM memories WHERE kind='summary' AND demoted=0 "
                    "AND tick BETWEEN ? AND ? ORDER BY agent_id", (tick - rollup_every + 1, tick)))
            # Check the complete daily/weekly cohort before writing a summary
            # or starting a model task. Raw owner observations stay intact.
            eligible = {aid: is_local(self.e, aid, tick=tick) for aid in sorted(candidates)}
            rows = [row for row in rows if eligible[int(row['agent_id'])]]
        # Semantics-v5 uses deterministic daily compression for everyone and a
        # model-capable weekly reflection for the core below. Older semantics
        # retain their daily model path unchanged.
        agent_ids = [] if living_world else [int(r["agent_id"]) for r in rows]
        if living_world and rows:
            obs_by_agent: dict[int, list[tuple[str, float]]] = {}
            for obs_row in self.store.query(
                "SELECT agent_id, text, importance FROM memories "
                "WHERE tick=? AND kind='observation' ORDER BY id",
                (tick,),
            ):
                obs_by_agent.setdefault(int(obs_row["agent_id"]), []).append(
                    (str(obs_row["text"]), float(obs_row["importance"]))
                )
            summary_rows: list[tuple[int, int, str, str, float, str, int, int]] = []
            for row in rows:
                aid = int(row["agent_id"])
                observations = obs_by_agent.get(aid)
                if not observations:
                    continue
                summary = " | ".join(text for text, _ in observations)[:1800]
                if not summary:
                    continue
                importance = max((imp for _, imp in observations), default=1.0)
                summary_rows.append(
                    (aid, tick, "summary", summary, float(importance), "[]", tick, 0)
                )
            if summary_rows:
                with self.store.savepoint(f"tick_{tick}_compress_daily"):
                    self.mem.observe_many(summary_rows)
        sem_tasks = [self._compress_one(tick, aid) for aid in agent_ids]
        results = await _gather_fail_fast(sem_tasks)
        for aid, res in zip(agent_ids, results):
            if isinstance(res, BudgetExceeded):
                raise res
            if isinstance(res, Exception):
                raise res
            if res is None:
                continue
            summary, importance, belief_updates, llm_call_id = res
            self.mem.apply_belief_updates(
                aid, belief_updates, tick, source="memory",
                source_llm_call_id=llm_call_id)
            self.mem.write_summary(aid, tick, summary, importance)

        if tick % rollup_every == 0:
            rollup_start = tick - rollup_every + 1
            if living_world:
                weekly_rows = self.store.query(
                    "SELECT DISTINCT m.agent_id,a.population_tier FROM memories m "
                    "JOIN agents a ON a.id=m.agent_id WHERE m.kind='summary' "
                    "AND m.demoted=0 AND m.tick BETWEEN ? AND ? ORDER BY m.agent_id",
                    (rollup_start, tick))
            else:
                weekly_rows = self.store.query(
                    "SELECT DISTINCT agent_id,NULL AS population_tier FROM memories "
                    "WHERE kind='summary' AND demoted=0 AND tick BETWEEN ? AND ? "
                    "ORDER BY agent_id", (rollup_start, tick))
            if eligible is not None:
                weekly_rows = [row for row in weekly_rows if eligible[int(row['agent_id'])]]
            if int(self.config.get("engine_semantics_version", 1)) >= 15:
                minors = {int(row["id"]) for row in self.store.query("SELECT id FROM agents WHERE age<18")}
                weekly_rows = [dict(row, population_tier="periphery") if int(row["agent_id"]) in minors else row
                               for row in weekly_rows]
            weekly_ids = [
                int(r["agent_id"]) for r in weekly_rows
                if not living_world or r["population_tier"] == "core"
            ]
            periphery_weekly = [
                int(r["agent_id"]) for r in weekly_rows
                if living_world and r["population_tier"] != "core"
            ]
            if periphery_weekly:
                daily_by_agent: dict[int, list[tuple[str, float]]] = {}
                for d_aid, d_text, d_imp in self.store.query_tuples(
                    "SELECT agent_id, text, importance FROM memories "
                    "WHERE kind='summary' AND demoted=0 AND tick BETWEEN ? AND ? "
                    "ORDER BY tick, id",
                    (rollup_start, tick),
                ):
                    daily_by_agent.setdefault(int(d_aid), []).append(
                        (str(d_text), float(d_imp))
                    )
                periphery_rollups: list[tuple[int, str, float]] = []
                for aid in periphery_weekly:
                    daily = daily_by_agent.get(aid)
                    if daily:
                        summary = "Week summary: " + " | ".join(
                            text for text, _ in daily)[:1800]
                        importance = max(imp for _, imp in daily)
                        periphery_rollups.append((aid, summary, importance))
                if periphery_rollups:
                    with self.store.savepoint(f"tick_{tick}_compress_weekly"):
                        self.mem.weekly_rollup_many(
                            tick, periphery_rollups, window_start=rollup_start
                        )
            weekly_daily_by_agent: Optional[dict[int, list[dict]]] = None
            weekly_obs_by_agent: Optional[dict[int, list[dict]]] = None
            if weekly_ids:
                weekly_daily_by_agent = {}
                for start_i in range(0, len(weekly_ids), 500):
                    chunk = weekly_ids[start_i:start_i + 500]
                    marks = ",".join("?" for _ in chunk)
                    for w_aid, w_tick, w_text, w_imp in self.store.query_tuples(
                        f"SELECT agent_id, tick, text, importance FROM memories "
                        f"WHERE agent_id IN ({marks}) AND kind='summary' AND demoted=0 "
                        f"AND tick BETWEEN ? AND ? ORDER BY tick, id",
                        (*chunk, rollup_start, tick),
                    ):
                        weekly_daily_by_agent.setdefault(int(w_aid), []).append({
                            "tick": int(w_tick),
                            "text": w_text,
                            "importance": float(w_imp),
                        })
                if model_grounding_active(self.config, tick):
                    weekly_obs_by_agent = {}
                    for start_i in range(0, len(weekly_ids), 500):
                        chunk = weekly_ids[start_i:start_i + 500]
                        marks = ",".join("?" for _ in chunk)
                        for o_aid, o_tick, o_text in self.store.query_tuples(
                            f"SELECT agent_id, tick, text FROM memories "
                            f"WHERE agent_id IN ({marks}) AND kind='observation' "
                            f"AND tick BETWEEN ? AND ? ORDER BY tick, id",
                            (*chunk, rollup_start, tick),
                        ):
                            weekly_obs_by_agent.setdefault(int(o_aid), []).append({
                                "tick": int(o_tick),
                                "text": o_text,
                            })
                else:
                    weekly_obs_by_agent = {}
            weekly_results = await _gather_fail_fast(
                self._rollup_week(
                    tick,
                    aid,
                    rollup_start,
                    prefetched_daily=(
                        weekly_daily_by_agent.get(aid, [])
                        if weekly_daily_by_agent is not None else None
                    ),
                    prefetched_obs=(
                        weekly_obs_by_agent.get(aid, [])
                        if weekly_obs_by_agent is not None else None
                    ),
                )
                for aid in weekly_ids
            )
            weekly_batch: list[tuple[int, str, float]] = []
            for aid, res in zip(weekly_ids, weekly_results, strict=True):
                if isinstance(res, Exception):
                    raise res
                if res is None:
                    continue
                summary, importance = res
                weekly_batch.append((aid, summary, importance))
            if weekly_batch:
                self.mem.weekly_rollup_many(
                    tick, weekly_batch, window_start=rollup_start
                )

    async def _compress_one(
        self, tick: int, agent_id: int,
    ) -> Optional[tuple[str, float, list[dict], Optional[int]]]:
        if not is_local(self.e, agent_id, tick=tick):
            return None
        obs = self.mem.todays_observations(agent_id, tick)
        if not obs:
            return
        context = {"observations": obs, "tick": tick, "rng_seed": agent_id * 7 + tick,
                   "infl_hint": self.ctx.inflation_signal()}
        context["rng_seed"] = policy_seed(self.e, "policy.daily_memory", tick, agent_id, context["rng_seed"])
        schema = '{"summary":"concise memory","importance":1.0,"belief_updates":[]}'
        req = LLMRequest(
            role="citizen", purpose="memory",
            system=(
                "Compress today's observations into one concise first-person memory. "
                "Respond ONLY with JSON matching " + schema
                + ". importance must be a number from 0 to 5. belief_updates must "
                  "contain only objects with key and numeric value fields."),
            user=json.dumps(context)[:4000], context=context,
            agent_id=agent_id, tick=tick,
            max_tokens=int(self.config.get("llm", {}).get(
                "memory_max_tokens", 200)))
        resp = await self.gw.complete(req, schema_hint=schema)
        env = resp.parsed if isinstance(resp.parsed, dict) else {}
        raw_summary = str(env.get("summary", "")).strip()
        if raw_summary:
            summary = sanitize_model_numeric_narrative(
                raw_summary,
                grounding_enabled=model_grounding_active(self.config, tick),
                fallback="I reviewed today's recorded observations.",
                sources=[
                    {"tick": tick, "text": str(item.get("text", item))}
                    for item in obs
                ],
            )
        else:
            summary = " | ".join(str(item.get("text", item)) for item in obs)[:1800]
        try:
            importance = float(env.get("importance", 1.0))
        except (TypeError, ValueError):
            importance = 1.0
        updates = env.get("belief_updates", [])
        return (summary, importance, updates if isinstance(updates, list) else [],
                getattr(resp, "call_id", None))

    async def _rollup_week(
        self,
        tick: int,
        agent_id: int,
        rollup_start: Optional[int] = None,
        *,
        prefetched_daily: Optional[list[dict]] = None,
        prefetched_obs: Optional[list[dict]] = None,
    ) -> Optional[tuple[str, float]]:
        if not is_local(self.e, agent_id, tick=tick):
            return None
        start = tick - 6 if rollup_start is None else int(rollup_start)
        if prefetched_daily is not None:
            daily = prefetched_daily
            if not daily:
                return None
        else:
            rows = self.store.query(
                "SELECT tick, text, importance FROM memories WHERE agent_id=? "
                "AND kind='summary' AND demoted=0 AND tick BETWEEN ? AND ? ORDER BY tick, id",
                (agent_id, start, tick))
            if not rows:
                return None
            daily = [{"tick": int(r["tick"]), "text": r["text"],
                      "importance": float(r["importance"])} for r in rows]
        grounding = model_grounding_active(self.config, tick)
        if prefetched_obs is not None:
            observations = prefetched_obs
        else:
            observations = (
                [
                    {"tick": int(row["tick"]), "text": row["text"]}
                    for row in self.store.query(
                        "SELECT tick,text FROM memories WHERE agent_id=? "
                        "AND kind='observation' AND tick BETWEEN ? AND ? ORDER BY tick,id",
                        (agent_id, start, tick),
                    )
                ]
                if grounding else []
            )
        context = {"weekly_summaries": daily, "tick": tick,
                   "rng_seed": agent_id * 701 + tick}
        context["rng_seed"] = policy_seed(self.e, "policy.weekly_memory", tick, agent_id, context["rng_seed"])
        schema = '{"summary":"concise weekly memory","importance":1.0}'
        req = LLMRequest(
            role="citizen", purpose="memory",
            system=("Synthesize the daily summaries into one concise weekly memory. "
                    "Respond ONLY with JSON matching " + schema + "."),
            user=json.dumps(daily)[:4000], context=context,
            agent_id=agent_id, tick=tick,
            max_tokens=int(self.config.get("llm", {}).get(
                "memory_max_tokens", 240)))
        resp = await self.gw.complete(req, schema_hint=schema)
        env = resp.parsed if isinstance(resp.parsed, dict) else {}
        raw_summary = str(env.get("summary", "")).strip()
        if raw_summary:
            summary = sanitize_model_numeric_narrative(
                raw_summary,
                grounding_enabled=model_grounding_active(self.config, tick),
                fallback="I reviewed the recorded weekly summaries.",
                sources=observations + [
                    {"tick": item["tick"], "text": item["text"]}
                    for item in daily
                ],
            )
        else:
            summary = "Week summary: " + " | ".join(r["text"] for r in daily)[:1800]
        fallback_importance = max(r["importance"] for r in daily)
        try:
            importance = float(env.get("importance", fallback_importance))
        except (TypeError, ValueError):
            importance = fallback_importance
        return summary, importance
