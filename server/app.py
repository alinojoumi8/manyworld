"""FastAPI app: run controls, world queries, Oracle chat, shock console, WS stream.

The world loop runs as an asyncio task inside this process; each completed tick is
broadcast over WebSocket so the dashboard updates within 2s of tick completion
(PRD R8 acceptance).
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import hashlib
import json
import logging
import re
import time
from pathlib import Path
from typing import Any, Literal, Mapping, Optional
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from engine.store import load_json
from agents.participant import ParticipantError
from server.controller import RunController
from server.request_limits import same_origin, RequestBodyLimitMiddleware
from world.loop import World
from world.shocks import SHOCK_KINDS, TRIGGER_TYPES
from observability import get_logger, log_event as operational_log
from server.projections.metric_series import metric_series_for_display
from server.projections.population import population_at, resident_regions_at


logger = get_logger("server")

# Local research payloads (study launch drafts, oracle questions) stay far
# below this; the bound exists so no handler can buffer an unbounded body.
MAX_LOCAL_REQUEST_BODY_BYTES = 1_048_576


class AskBody(BaseModel):
    question: str


class ShockBody(BaseModel):
    kind: str
    trigger_type: str = "shock"
    trigger: dict = {}
    duration_ticks: int = 0
    params: dict = {}
    label: str = ""


class SpeedBody(BaseModel):
    # Bounded like the hosted control body: an unbounded or non-finite delay
    # would park the world task in its inter-tick sleep, where Pause and Stop
    # could not reach it.
    delay_s: float = Field(ge=0.0, le=3600.0, allow_inf_nan=False)


class AdvanceOneBody(BaseModel):
    expected_run_id: str = Field(strict=True, pattern=r"^[a-zA-Z0-9_-]+$")
    expected_tick: int = Field(strict=True, ge=0)


class ParticipantControlBody(BaseModel):
    agent_id: int
    expected_tick: int


class ParticipantActionBody(BaseModel):
    expected_tick: int
    action: dict
    reasoning: str = ""


class ParticipantReleaseBody(BaseModel):
    expected_tick: int


_HOSTED_PATH_KEYS = frozenset({"path", "database", "db", "db_path"})
_HOSTED_PATH_KEY_SUFFIXES = (
    "_path", "_paths", "_dir", "_directory", "_file", "_root")
_FILESYSTEM_PATH_VALUE = re.compile(
    # Absolute/drive/UNC paths, or any value carrying a directory separator
    # (a relative path such as "reports/out/run.html" must not slip through).
    r"^(?!https?://)(?:(?:[A-Za-z]:[\\/]|\\\\|/(?!/))|[^\r\n]*[\\/])[^\r\n]*"
    r"\.(?:db|sqlite3?|json|jsonl|html|md|log|yaml|yml|txt|csv|parquet)$",
    re.IGNORECASE,
)


def _hosted_path_key(key: object) -> bool:
    name = str(key)
    return name in _HOSTED_PATH_KEYS or name.endswith(_HOSTED_PATH_KEY_SUFFIXES)


def _same_origin(ws: WebSocket, origin: str) -> bool:
    return same_origin(origin, ws.url)


def _hosted_safe_document(value):
    """Remove filesystem-bearing fields and values from a hosted JSON document.

    Acceptance receipts name their run database under ``database`` and report
    directories under ``*_dir``; a hosted reader must learn neither the key nor
    any absolute artifact path that reaches a string value.
    """
    if isinstance(value, dict):
        return {
            key: _hosted_safe_document(item)
            for key, item in value.items()
            if not _hosted_path_key(key)
        }
    if isinstance(value, list):
        return [_hosted_safe_document(item) for item in value]
    if isinstance(value, str) and _FILESYSTEM_PATH_VALUE.match(value.strip()):
        return "[redacted-path]"
    return value


ACCEPTANCE_CACHE_TTL_SECONDS = 2.0
# A hosted run is shared by every reader of its tenant. Without a floor, one
# authenticated observer can keep the full-database acceptance evaluation
# running on a worker thread; after the short coalescing window, hosted readers
# receive the cached document marked stale until this interval elapses.
ACCEPTANCE_HOSTED_REFRESH_SECONDS = 30.0


def _acceptance_document(value, *, hosted_safe: bool, stale: bool = False,
                         retry_after: int | None = None):
    """Render an acceptance document, flagging a served cache entry as stale.

    Local mode is a single operator and returns the document unchanged. Hosted
    readers never see local paths, and a stale response stays HTTP 200 with a
    ``Retry-After`` hint instead of forcing another full evaluation.
    """
    if not hosted_safe:
        return value
    document = _hosted_safe_document(value)
    if not stale:
        return document
    if isinstance(document, dict):
        document = {**document, "stale": True}
    headers = {"Retry-After": str(retry_after)} if retry_after is not None else None
    return JSONResponse(status_code=200, content=document, headers=headers)


def _report_artifact_metadata(path: str, tick: int) -> dict:
    report = Path(path)
    digest = hashlib.sha256()
    size = 0
    with report.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
            size += len(chunk)
    return {
        "kind": "report",
        "tick": int(tick),
        "sha256": digest.hexdigest(),
        "size_bytes": size,
        "media_type": "text/html",
    }


def _utc_time(value: object) -> datetime | None:
    if value in (None, ""):
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _agent_execution_document(
    *,
    latest_route: Mapping[str, Any] | None,
    readiness_mode: str,
    current_tick: int | None = None,
    connection: Mapping[str, Any] | None = None,
    latest_turn: Mapping[str, Any] | None = None,
    latest_submission: Mapping[str, Any] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Describe the decision source using durable evidence, never configuration alone."""
    if connection is not None:
        current_time = now or datetime.now(timezone.utc)
        connection_status = str(connection.get("status") or "pending_actor")
        lease_expires_at = connection.get("lease_expires_at")
        lease_expiry = _utc_time(lease_expires_at)
        actor_id = connection.get("actor_id")
        receipt_is_current = (
            latest_submission is not None
            and str(latest_submission.get("status")) == "executed"
            and current_tick is not None
            and int(latest_submission.get("target_tick", -1)) == int(current_tick)
        )
        if actor_id is None or connection_status == "pending_actor":
            state = "hermes_pending"
        elif connection_status == "active" and (
            receipt_is_current
            or (lease_expiry is not None and lease_expiry > current_time)
        ):
            state = "hermes_connected"
        else:
            state = "offline_fallback"
        document: dict[str, Any] = {
            "source": "external",
            "state": state,
            "provider": None,
            "model": None,
            "purpose": "external_agent",
            "tick": None,
            "connection_status": connection_status,
            "last_seen_at": connection.get("last_seen_at"),
            "lease_expires_at": lease_expires_at,
            "latest_turn": dict(latest_turn) if latest_turn else None,
            "latest_receipt": dict(latest_submission) if latest_submission else None,
        }
        if latest_submission is not None:
            document["tick"] = latest_submission.get("target_tick")
        elif latest_turn is not None:
            document["tick"] = latest_turn.get("target_tick")
        return document

    if latest_route is not None:
        provider = str(latest_route.get("provider") or "scripted")
        lowered = provider.lower()
        if lowered in {"scripted", "mock"}:
            state = "scripted"
        elif lowered == "replay":
            state = "recorded_replay"
        else:
            state = "live"
        return {
            "source": "native",
            "state": state,
            "provider": provider,
            "model": latest_route.get("model"),
            "purpose": latest_route.get("purpose"),
            "tick": latest_route.get("tick"),
            "connection_status": None,
            "last_seen_at": None,
            "lease_expires_at": None,
            "latest_turn": None,
            "latest_receipt": {
                "kind": "llm_call",
                "id": latest_route.get("id"),
                "status": "recorded",
                "tick": latest_route.get("tick"),
            },
        }

    state = "awaiting_live" if str(readiness_mode).lower() == "network" else "scripted"
    return {
        "source": "native",
        "state": state,
        "provider": None,
        "model": None,
        "purpose": None,
        "tick": None,
        "connection_status": None,
        "last_seen_at": None,
        "lease_expires_at": None,
        "latest_turn": None,
        "latest_receipt": None,
    }


def create_app(world: World, *, served_ticks: int | None = None,
               hosted_safe: bool = False, passport_repository=None,
               operator_workspace=None) -> FastAPI:
    controller = RunController(
        world, served_ticks=served_ticks, hosted_safe=hosted_safe)
    hub = controller.hub
    store = world.store
    app = FastAPI(title="Manyworld Observatory", lifespan=controller.lifespan)
    # Local mode is single-operator, but its handlers parse request bodies
    # directly; cap the real stream (chunked encoding has no Content-Length)
    # with a generous research-payload bound. Hosted mode installs its own,
    # stricter 64 KiB limit on top of this one.
    app.add_middleware(
        RequestBodyLimitMiddleware, max_bytes=MAX_LOCAL_REQUEST_BODY_BYTES)
    if hosted_safe:
        @app.middleware("http")
        async def storage_admission(request: Request, call_next):
            # The hosted control plane authorizes run controls before forwarding.
            # External protocols perform admission after checking credentials.
            policy = getattr(world, "storage_policy", None)
            if (policy is not None and request.method in {"POST", "PUT", "PATCH"}
                    and request.url.path.startswith("/api/run/")
                    and request.url.path not in {"/api/run/pause", "/api/run/stop"}):
                from engine.storage_policy import StorageBudgetExceeded
                try:
                    await asyncio.to_thread(policy.check_run, store.path)
                    guard = getattr(world, "storage_guard", None)
                    if guard is not None:
                        await asyncio.to_thread(guard)
                except StorageBudgetExceeded:
                    return JSONResponse(status_code=507, content={"error": "storage_capacity_reached"})
            return await call_next(request)
    app.state.run_controller = controller
    from server.v2_api import install_v2_routes
    install_v2_routes(app, world, controller, operator_workspace=operator_workspace)
    from server.external_api import install_external_routes
    install_external_routes(app, world, hosted_safe=hosted_safe,
                            passport_repository=passport_repository)
    acceptance_cache = {"result": None, "evaluated_at": 0.0}
    acceptance_lock = asyncio.Lock()

    def agent_execution_maps() -> tuple[dict[int, dict[str, Any]], dict[int, str]]:
        readiness_mode = str(world.gateway.readiness().get("mode") or "offline")
        latest_routes = {
            int(row["agent_id"]): dict(row)
            for row in store.query(
                "SELECT c.id,c.agent_id,c.provider,c.model,c.purpose,c.tick "
                "FROM llm_calls c JOIN ("
                "SELECT agent_id,MAX(id) AS id FROM llm_calls "
                "WHERE agent_id IS NOT NULL GROUP BY agent_id"
                ") latest ON latest.id=c.id"
            )
        }
        connections: dict[int, dict[str, Any]] = {}
        connection_ids: dict[int, str] = {}
        for row in store.query(
            "SELECT id,status,actor_id,last_seen_at,lease_expires_at FROM ("
            "SELECT id,status,actor_id,last_seen_at,lease_expires_at,"
            "ROW_NUMBER() OVER (PARTITION BY actor_id "
            "ORDER BY created_at DESC,id DESC) AS row_rank "
            "FROM external_agent_connections WHERE actor_id IS NOT NULL"
            ") WHERE row_rank=1"
        ):
            actor_id = int(row["actor_id"])
            connections[actor_id] = dict(row)
            connection_ids[actor_id] = str(row["id"])
        turns: dict[str, dict[str, Any]] = {}
        for row in store.query(
            "SELECT connection_id,target_tick,status,projection_hash,"
            "action_catalog_version,deadline_at,updated_at FROM ("
            "SELECT connection_id,target_tick,status,projection_hash,"
            "action_catalog_version,deadline_at,updated_at,"
            "ROW_NUMBER() OVER (PARTITION BY connection_id "
            "ORDER BY created_at DESC,id DESC) AS row_rank "
            "FROM external_agent_turns"
            ") WHERE row_rank=1"
        ):
            turns[str(row["connection_id"])] = {
                "target_tick": int(row["target_tick"]),
                "status": str(row["status"]),
                "projection_hash": str(row["projection_hash"]),
                "catalog_version": str(row["action_catalog_version"]),
                "deadline_at": str(row["deadline_at"]),
                "updated_at": str(row["updated_at"]),
            }
        submissions: dict[str, dict[str, Any]] = {}
        for row in store.query(
            "SELECT id,connection_id,target_tick,status,action_json,"
            "validator_results_json,result_json,event_ids_json,resulting_state_hash,"
            "created_at,completed_at FROM ("
            "SELECT id,connection_id,target_tick,status,action_json,"
            "validator_results_json,result_json,event_ids_json,resulting_state_hash,"
            "created_at,completed_at,"
            "ROW_NUMBER() OVER (PARTITION BY connection_id "
            "ORDER BY created_at DESC,id DESC) AS row_rank "
            "FROM external_action_submissions"
            ") WHERE row_rank=1"
        ):
            action = load_json(row["action_json"], {})
            validators = load_json(row["validator_results_json"], [])
            results = load_json(row["result_json"], [])
            submissions[str(row["connection_id"])] = {
                "kind": "external_action",
                "id": str(row["id"]),
                "target_tick": int(row["target_tick"]),
                "status": str(row["status"]),
                "action_type": (
                    str(action.get("type")) if isinstance(action, dict) and action.get("type")
                    else None
                ),
                "validators": [
                    {"validator": item.get("validator"), "ok": bool(item.get("ok"))}
                    for item in validators if isinstance(item, dict)
                ],
                "result_count": len(results) if isinstance(results, list) else 0,
                "all_results_ok": (
                    bool(results) and all(
                        isinstance(item, dict) and bool(item.get("ok")) for item in results
                    )
                ),
                "event_ids": load_json(row["event_ids_json"], []),
                "resulting_state_hash": row["resulting_state_hash"],
                "created_at": str(row["created_at"]),
                "completed_at": row["completed_at"],
            }
        agent_ids = {
            int(row["id"]) for row in store.query("SELECT id FROM agents")
        }
        execution = {}
        for agent_id in agent_ids:
            connection = connections.get(agent_id)
            connection_id = connection_ids.get(agent_id)
            execution[agent_id] = _agent_execution_document(
                latest_route=latest_routes.get(agent_id),
                readiness_mode=readiness_mode,
                current_tick=store.tick,
                connection=connection,
                latest_turn=turns.get(connection_id) if connection_id else None,
                latest_submission=(
                    submissions.get(connection_id) if connection_id else None
                ),
            )
        return execution, connection_ids

    def external_activity(connection_id: str | None) -> dict[str, list[dict[str, Any]]]:
        if connection_id is None:
            return {"turns": [], "receipts": []}
        turns = [
            {
                "target_tick": int(row["target_tick"]),
                "status": str(row["status"]),
                "projection_hash": str(row["projection_hash"]),
                "catalog_version": str(row["action_catalog_version"]),
                "deadline_at": str(row["deadline_at"]),
                "updated_at": str(row["updated_at"]),
            }
            for row in store.query(
                "SELECT target_tick,status,projection_hash,action_catalog_version,"
                "deadline_at,updated_at FROM external_agent_turns "
                "WHERE connection_id=? ORDER BY created_at DESC,id DESC LIMIT 10",
                (connection_id,),
            )
        ]
        receipts = []
        for row in store.query(
            "SELECT id,target_tick,status,action_json,validator_results_json,"
            "result_json,event_ids_json,resulting_state_hash,created_at,completed_at "
            "FROM external_action_submissions WHERE connection_id=? "
            "ORDER BY created_at DESC,id DESC LIMIT 10",
            (connection_id,),
        ):
            action = load_json(row["action_json"], {})
            validators = load_json(row["validator_results_json"], [])
            results = load_json(row["result_json"], [])
            receipts.append({
                "kind": "external_action",
                "id": str(row["id"]),
                "target_tick": int(row["target_tick"]),
                "status": str(row["status"]),
                "action_type": (
                    str(action.get("type")) if isinstance(action, dict) and action.get("type")
                    else None
                ),
                "validators": [
                    {"validator": item.get("validator"), "ok": bool(item.get("ok"))}
                    for item in validators if isinstance(item, dict)
                ],
                "result_count": len(results) if isinstance(results, list) else 0,
                "all_results_ok": (
                    bool(results) and all(
                        isinstance(item, dict) and bool(item.get("ok")) for item in results
                    )
                ),
                "event_ids": load_json(row["event_ids_json"], []),
                "resulting_state_hash": row["resulting_state_hash"],
                "created_at": str(row["created_at"]),
                "completed_at": row["completed_at"],
            })
        return {"turns": turns, "receipts": receipts}

    @app.get("/api/commons")
    async def commons_public_projection(
        kind: str = Query(default="chronological"),
        limit: int = Query(default=50, ge=1, le=100),
    ):
        from world.commons import CommonsError
        try:
            return world.commons.public_overview(kind=kind, limit=limit)
        except CommonsError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc

    @app.middleware("http")
    async def log_http_request(request: Request, call_next):
        started = time.perf_counter()
        logged_path = (
            "/claim/[REDACTED]"
            if request.url.path.startswith("/claim/")
            else request.url.path
        )
        operational_log(
            logger, logging.DEBUG, "http.request.started",
            method=request.method, path=logged_path,
        )
        try:
            response = await call_next(request)
        except Exception as exc:
            operational_log(
                logger, logging.ERROR, "http.request.failed",
                method=request.method, path=logged_path,
                duration_ms=round((time.perf_counter() - started) * 1000, 2),
                error_type=type(exc).__name__, error=str(exc),
            )
            raise
        level = (
            logging.WARNING if response.status_code >= 400
            else logging.DEBUG if request.method in {"GET", "HEAD"}
            else logging.INFO
        )
        operational_log(
            logger, level, "http.request.completed",
            method=request.method, path=logged_path,
            status_code=response.status_code,
            duration_ms=round((time.perf_counter() - started) * 1000, 2),
        )
        return response

    # ── run controls (PRD R7) ────────────────────────────────────────────────
    @app.post("/api/run/start")
    async def start_run(max_ticks: Optional[int] = Query(default=None, ge=1)):
        return await controller.start(max_ticks)

    @app.post("/api/run/pause")
    async def pause_run():
        return controller.pause()

    @app.post("/api/run/stop")
    async def stop_run():
        result = await controller.stop()
        return _hosted_safe_document(result) if hosted_safe else result

    @app.post("/api/run/step")
    async def step_once():
        return await controller.step()

    # Local operator diagnostics only. Existing hosted authorization surfaces
    # and the production Step endpoint retain their contracts.
    if not hosted_safe:
        @app.get("/api/run/diagnostics")
        async def diagnostic_state():
            return await asyncio.to_thread(controller.diagnostic_snapshot)

        @app.post("/api/run/advance-one")
        async def advance_one(body: AdvanceOneBody):
            return await controller.advance_one(body.expected_run_id, body.expected_tick)

        @app.post("/api/run/snapshot-for-replay")
        async def snapshot_for_replay(body: AdvanceOneBody):
            return await controller.snapshot_for_replay(body.expected_run_id, body.expected_tick)

    @app.post("/api/run/speed")
    async def set_speed(body: SpeedBody):
        return controller.set_speed(body.delay_s)

    @app.get("/api/run/status")
    async def run_status():
        payload = controller.status()
        citizenship = getattr(app.state, "citizenship_service", None)
        if citizenship is not None and citizenship.enabled:
            from server.citizenship_api import navigation_document
            payload["navigation"] = navigation_document(citizenship)
        return payload

    @app.get("/api/acceptance/status")
    async def acceptance_status():
        meta = store.get_meta()
        config = load_json(meta["config_json"], {})
        if not config.get("acceptance"):
            result = {"configured": False, "passed": False, "checks": []}
            return _hosted_safe_document(result) if hosted_safe else result
        # A completed receipt includes run-specific experiment/phenomena
        # attachments that cannot be reconstructed from the DB alone. Prefer it
        # only when it is bound to this run and current completed tick.
        receipt_path = Path(str(config.get("report_dir", "reports/out"))) / (
            f"acceptance_{meta['run_id']}.json")
        if receipt_path.exists():
            try:
                receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                receipt = None
            if (isinstance(receipt, dict)
                    and receipt.get("run", {}).get("run_id") == str(meta["run_id"])
                    and int(receipt.get("progress", {}).get("completed_ticks", -1))
                    == int(meta["tick"])):
                result = {
                    "configured": True, **receipt,
                    "orchestration": controller.status()["acceptance_orchestration"],
                }
                return _hosted_safe_document(result) if hosted_safe else result
        # A production database can be hundreds of MB. The evidence evaluator
        # reconciles the ledger and builds causal shock traces, so keep it off
        # the asyncio event loop and coalesce dashboard refreshes for two
        # seconds. Hosted readers additionally get a stale-flagged cache hit
        # until ACCEPTANCE_HOSTED_REFRESH_SECONDS passes, so one authenticated
        # observer cannot pin a full evaluation on a worker thread.
        def cached_response(*, stale: bool = False):
            age = time.monotonic() - acceptance_cache["evaluated_at"]
            retry_after = max(1, int(ACCEPTANCE_HOSTED_REFRESH_SECONDS - age) + 1)
            return _acceptance_document(
                acceptance_cache["result"], hosted_safe=hosted_safe,
                stale=stale, retry_after=retry_after)

        now = time.monotonic()
        cached = acceptance_cache["result"]
        if cached is not None:
            age = now - acceptance_cache["evaluated_at"]
            if age < ACCEPTANCE_CACHE_TTL_SECONDS:
                return cached_response()
            if hosted_safe and age < ACCEPTANCE_HOSTED_REFRESH_SECONDS:
                return cached_response(stale=True)
        async with acceptance_lock:
            now = time.monotonic()
            cached = acceptance_cache["result"]
            if cached is not None:
                age = now - acceptance_cache["evaluated_at"]
                if age < ACCEPTANCE_CACHE_TTL_SECONDS:
                    return cached_response()
                if hosted_safe and age < ACCEPTANCE_HOSTED_REFRESH_SECONDS:
                    return cached_response(stale=True)
            from reports.acceptance import evaluate_acceptance
            result = {
                "configured": True,
                **await asyncio.to_thread(evaluate_acceptance, store.path),
            }
            result["orchestration"] = controller.status()["acceptance_orchestration"]
            acceptance_cache.update(result=result, evaluated_at=time.monotonic())
            return _acceptance_document(result, hosted_safe=hosted_safe)

    # ── participant mode (P2 R18, sandbox only) ─────────────────────────────
    def participant_error(exc: ParticipantError):
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)

    def participant_public_receipt(item):
        if not item or not isinstance(item.get("result"), list):
            return item
        from server.projections.decisions import redact_firm_finance_action_result
        action_type = (item.get("action") or {}).get("type")
        return {**item, "result": [redact_firm_finance_action_result(store, action_type, result)
                                    for result in item["result"]]}

    @app.get("/api/participant")
    async def participant_status():
        status = controller.participant.status(running=controller.is_running())
        if status.get("last_result"):
            status = {**status, "last_result": participant_public_receipt(status["last_result"])}
        return status

    @app.get("/api/participant/history")
    async def participant_history(
        agent_id: int,
        limit: int = Query(default=50, ge=1, le=100),
        before_id: Optional[int] = Query(default=None, ge=1),
    ):
        try:
            history = controller.participant.history(
                agent_id, limit=limit, before_id=before_id)
            return {**history, "items": [participant_public_receipt(item) for item in history["items"]]}
        except ParticipantError as exc:
            participant_error(exc)

    @app.post("/api/participant/control")
    async def participant_control(body: ParticipantControlBody):
        async with controller._control_lock:
            try:
                result = controller.participant.acquire(
                    body.agent_id, body.expected_tick, running=controller.is_running())
                controller.projection_cache.clear()
                return result
            except ParticipantError as exc:
                participant_error(exc)

    @app.post("/api/participant/action")
    async def participant_action(body: ParticipantActionBody):
        async with controller._control_lock:
            try:
                result = controller.participant.queue_action(
                    body.expected_tick, body.action, body.reasoning,
                    running=controller.is_running())
                controller.projection_cache.clear()
                return result
            except ParticipantError as exc:
                participant_error(exc)

    @app.post("/api/participant/release")
    async def participant_release(body: ParticipantReleaseBody):
        async with controller._control_lock:
            try:
                result = controller.participant.release(
                    body.expected_tick, running=controller.is_running())
                controller.projection_cache.clear()
                return result
            except ParticipantError as exc:
                participant_error(exc)

    # ── world queries (dashboard panels, PRD R8) ─────────────────────────────
    @app.get("/api/metrics")
    async def metrics(names: str = Query(
        default="gdp_proxy,gdp_proxy_30d,labor_income,cpi,inflation_30d,cpi_yoy,unemployment,index,policy_rate,money_supply,gini,sentiment",
        max_length=1000,
    )):
        return metric_series_for_display(store.conn, [name.strip() for name in names.split(',')[:50] if name.strip()])

    @app.get("/api/agents")
    async def agents(
        limit: Optional[int] = Query(default=None, ge=1, le=200),
        after_id: Optional[int] = Query(default=None, ge=0),
        q: str = Query(default="", max_length=120),
        population_tier: Optional[Literal["core", "periphery"]] = None,
    ):
        columns = (
            "a.id, a.name, a.kind, a.role, a.occupation, a.age, a.health, "
            "a.alive, a.retired, a.employer_id, a.model_tier, a.population_tier, "
            "a.region_id, r.region_key"
        )
        base = " FROM agents a LEFT JOIN regions r ON r.id=a.region_id"
        filters: list[str] = []
        filter_params: list[object] = []
        needle = q.strip()
        if population_tier:
            filters.append("a.population_tier=?")
            filter_params.append(population_tier)
        if needle:
            escaped = (needle.replace("\\", "\\\\")
                       .replace("%", "\\%")
                       .replace("_", "\\_"))
            pattern = f"%{escaped}%"
            searchable = (
                "a.name", "a.occupation", "a.role", "a.kind", "a.health",
                "a.population_tier", "r.region_key",
            )
            filters.append("(" + " OR ".join(
                f"COALESCE({field}, '') LIKE ? ESCAPE '\\'"
                for field in searchable) + ")")
            filter_params.extend([pattern] * len(searchable))
        filter_sql = " WHERE " + " AND ".join(filters) if filters else ""

        # Keep the original no-parameter array contract for integrations while
        # exposing a bounded cursor page to the 1,000-agent observatory.
        execution, _connection_ids = agent_execution_maps()
        cohort = population_at(store, int(store.tick))

        def project_people(rows):
            items = [{**dict(row), 'execution': execution[int(row['id'])]} for row in rows]
            if cohort is not None:
                living = [row for row in items if row['id'] in cohort]
                regions = resident_regions_at(store, living, int(store.tick), cohort)
                keys = {row['id']: row['region_key'] for row in store.query('SELECT id,region_key FROM regions')}
                for row in items:
                    residence = cohort.get(row['id'])
                    row.update(modeled_residence=residence, as_of_tick=int(store.tick))
                    row['region_id'] = regions.get(row['id'])
                    row['region_key'] = keys.get(row['region_id'])
                    if residence is not None and residence['state'] == 'outside':
                        row['employer_id'] = None
            return items

        paged = bool(limit is not None or after_id is not None or needle or population_tier)
        if not paged:
            rows = store.query("SELECT " + columns + base + " ORDER BY a.id")
            return project_people(rows)

        page_limit = int(limit or 100)
        page_filters = list(filters)
        page_params = list(filter_params)
        if after_id is not None:
            page_filters.append("a.id>?")
            page_params.append(after_id)
        page_where = " WHERE " + " AND ".join(page_filters) if page_filters else ""
        rows = store.query(
            "SELECT " + columns + base + page_where
            + " ORDER BY a.id LIMIT ?",
            (*page_params, page_limit + 1),
        )
        items = project_people(rows[:page_limit])
        matched_total = int(store.scalar(
            "SELECT COUNT(*)" + base + filter_sql,
            filter_params,
            default=0,
        ))
        population_total = int(store.scalar(
            "SELECT COUNT(*) FROM agents", default=0))
        return {
            "items": items,
            "total": matched_total,
            "population_total": population_total,
            "limit": page_limit,
            "next_after_id": items[-1]["id"] if len(rows) > page_limit else None,
        }

    def agent_output_page(
        agent_id: int,
        kind: Literal["model", "action"],
        limit: int,
        before_id: int | None = None,
    ) -> dict:
        cursor_clause = " AND id<?" if before_id is not None else ""
        params = [agent_id]
        if before_id is not None:
            params.append(before_id)
        params.append(limit + 1)
        if kind == "model":
            rows = store.query(
                "SELECT * FROM llm_calls WHERE agent_id=?" + cursor_clause
                + " ORDER BY id DESC LIMIT ?", params)
            items = []
            for row in rows[:limit]:
                item = {
                    "id": int(row["id"]),
                    "tick": int(row["tick"]),
                    "role": row["role"],
                    "purpose": row["purpose"],
                    "provider": row["provider"],
                    "model": row["model"],
                    "cached": bool(row["cached"]),
                    "cost_usd": float(row["cost_usd"] or 0.0),
                    "latency_ms": row["latency_ms"],
                }
                if not hosted_safe:
                    item.update({
                        "request": load_json(row["request_json"], {}),
                        "response": load_json(row["response_json"], {}),
                    })
                items.append(item)
        else:
            rows = store.query(
                "SELECT * FROM action_proposals WHERE actor_id=?" + cursor_clause
                + " ORDER BY id DESC LIMIT ?", params)
            comm_policy = None
            comm_principal = None
            current_tick = int(store.tick)
            if hosted_safe:
                from communications.policy import CommunicationPolicy, MessageField
                from server.projections.envelope import ordinary_principal_for_store
                comm_policy = CommunicationPolicy(store)
                comm_principal = ordinary_principal_for_store(store, getattr(world, "config", None))
            items = []
            for row in rows[:limit]:
                payload = load_json(row["payload_json"], {})
                result = load_json(row["result_json"], None)
                from server.projections.decisions import redact_firm_finance_action_result
                result = redact_firm_finance_action_result(store, row["action_type"], result)
                rationale = None if hosted_safe else row["rationale_summary"]
                from server.projections.education import PRIVATE_ACTION_TYPES, private_action_receipt
                if row["action_type"] in PRIVATE_ACTION_TYPES:
                    payload, result = private_action_receipt(row["action_type"], result)
                    rationale = None
                if hosted_safe and isinstance(payload, dict):
                    payload = dict(payload)
                    payload.pop("rationale_summary", None)
                    if str(row["action_type"] or "") in {"send_message", "reply_message", "forward_message"}:
                        msg_id = result.get("message_id") if isinstance(result, dict) else None
                        body_ok = (
                            msg_id is not None
                            and comm_policy is not None
                            and comm_principal is not None
                            and comm_policy.can_read_field(
                                comm_principal, int(msg_id), MessageField.BODY, current_tick,
                            ).allowed
                        )
                        if not body_ok:
                            payload.pop("body", None)
                            payload.pop("subject", None)
                            payload.pop("audience", None)
                items.append({
                    "id": int(row["id"]),
                    "tick": int(row["tick"]),
                    "action_type": row["action_type"],
                    "validation_status": row["validation_status"],
                    "model_call_id": row["model_call_id"],
                    "rationale": rationale,
                    "payload": payload,
                    "evidence_event_ids": load_json(
                        row["evidence_event_ids_json"], []),
                    "result": result,
                })
        return {
            "kind": kind,
            "items": items,
            "next_before_id": items[-1]["id"] if len(rows) > limit else None,
        }

    def agent_output_counts(agent_id: int) -> dict:
        row = store.query_one(
            "SELECT "
            "(SELECT COUNT(*) FROM llm_calls WHERE agent_id=?) AS model_calls, "
            "(SELECT COUNT(*) FROM action_proposals WHERE actor_id=?) AS actions, "
            "(SELECT COUNT(*) FROM action_proposals WHERE actor_id=? "
            " AND validation_status='accepted') AS accepted_actions, "
            "(SELECT COUNT(*) FROM action_proposals WHERE actor_id=? "
            " AND validation_status='rejected') AS rejected_actions, "
            "(SELECT COUNT(*) FROM action_proposals WHERE actor_id=? "
            " AND model_call_id IS NULL) AS deterministic_actions, "
            "(SELECT COUNT(*) FROM messages WHERE agent_id=?) AS messages, "
            "(SELECT COUNT(*) FROM memories WHERE agent_id=?) AS memories, "
            "(SELECT COUNT(*) FROM events WHERE subject_type='agent' AND subject_id=? "
            " AND kind IN ('belief_updated','belief_update_normalized',"
            "'belief_update_rejected')) AS belief_updates, "
            "(SELECT COUNT(*) FROM information_items WHERE author_agent_id=?) "
            " AS authored_information_items",
            (agent_id,) * 9,
        )
        return {key: int(row[key] or 0) for key in row.keys()}

    @app.get("/api/agents/{agent_id}")
    async def agent_detail(agent_id: int):
        a = store.query_one("SELECT * FROM agents WHERE id=?", (agent_id,))
        if not a:
            return JSONResponse({"error": "not found"}, status_code=404)
        execution, connection_ids = agent_execution_maps()
        accounts = [dict(r) for r in store.query(
            "SELECT id, kind, bank_id, balance_cents FROM accounts "
            "WHERE owner_type='agent' AND owner_id=?", (agent_id,))]
        loans = [dict(r) for r in store.query(
            "SELECT * FROM loans WHERE borrower_type='agent' AND borrower_id=?", (agent_id,))]
        beliefs = {r["key"]: r["value"] for r in store.query(
            "SELECT key, value FROM beliefs WHERE agent_id=?", (agent_id,))}
        belief_history = [
            {"event_id": int(r["id"]), "tick": int(r["tick"]), "kind": r["kind"],
             **load_json(r["payload_json"], {})}
            for r in store.query(
                "SELECT id, tick, kind, payload_json FROM events "
                "WHERE subject_type='agent' AND subject_id=? AND kind IN "
                "('belief_updated','belief_update_normalized','belief_update_rejected') "
                "ORDER BY id DESC LIMIT 100", (agent_id,))]
        from communications.policy import CommunicationPolicy, MessageField
        from server.projections.envelope import ordinary_principal_for_store

        hosted_safe = bool(getattr(controller, "hosted_safe", False))
        comm_policy = CommunicationPolicy(store)
        comm_principal = ordinary_principal_for_store(store, getattr(world, "config", None))
        current_tick = int(store.tick)
        raw_memories = store.query(
            "SELECT id, tick, kind, text, importance FROM memories WHERE agent_id=? "
            "ORDER BY id DESC LIMIT 60", (agent_id,))
        memories = []
        for r in raw_memories:
            kind = str(r["kind"] or "")
            text = str(r["text"] or "")
            if kind == "communication":
                msg_id = store.scalar(
                    "SELECT message_id FROM comm_deliveries WHERE memory_id=?",
                    (int(r["id"]),),
                    default=None,
                )
                if msg_id is None or not comm_policy.can_read_field(
                    comm_principal, int(msg_id), MessageField.BODY, current_tick,
                ).allowed:
                    continue
            if hosted_safe and (
                text.startswith("I decided:") or kind in {"summary", "weekly_summary"}
            ):
                continue
            memories.append({
                "tick": int(r["tick"]),
                "kind": kind,
                "text": text,
                "importance": float(r["importance"]),
            })
            if len(memories) >= 30:
                break
        shares = [dict(r) for r in store.query(
            "SELECT firm_id, qty FROM shares WHERE holder_type='agent' AND holder_id=?", (agent_id,))]
        model_outputs = agent_output_page(agent_id, "model", 20)
        actions = agent_output_page(agent_id, "action", 20)
        persona = {k: load_json(a[k], None) for k in
                   ("personality_json", "media_diet_json", "cadence_json")}
        calibration_event = store.query_one(
            "SELECT id,tick,payload_json FROM events "
            "WHERE kind='r21_household_sampled' AND subject_type='agent' "
            "AND subject_id=? ORDER BY id DESC LIMIT 1", (agent_id,))
        calibration_profile = None
        if calibration_event:
            payload = load_json(calibration_event["payload_json"], {})
            if not isinstance(payload, dict):
                payload = {}
            calibration_profile = dict(payload)
            if ("non_liquid_net_worth_cents" not in calibration_profile
                    and "net_worth_cents" in calibration_profile
                    and "liquid_wealth_cents" in calibration_profile):
                calibration_profile["non_liquid_net_worth_cents"] = (
                    int(calibration_profile["net_worth_cents"])
                    - int(calibration_profile["liquid_wealth_cents"]))
            calibration_profile["event_id"] = int(calibration_event["id"])
            calibration_profile["tick"] = int(calibration_event["tick"])
        cognition = world.economy.cognition.agent_projection(agent_id)
        latest_route = store.query_one(
            "SELECT provider,model,purpose,tick FROM llm_calls WHERE agent_id=? "
            "ORDER BY id DESC LIMIT 1", (agent_id,))
        cognition["latest_route"] = dict(latest_route) if latest_route else None
        return {"agent": dict(a), "persona": persona, "accounts": accounts, "loans": loans,
                "beliefs": beliefs, "belief_history": belief_history,
                "memories": memories, "shares": shares,
                # Keep the established key for API compatibility while widening
                # it to every model purpose, not just five historical roles.
                "recent_decisions": model_outputs["items"],
                "recent_actions": actions["items"],
                "output_counts": agent_output_counts(agent_id),
                "output_cursors": {
                    "model": model_outputs["next_before_id"],
                    "action": actions["next_before_id"],
                },
                "calibration_profile": calibration_profile,
                "cognition": cognition,
                "execution": execution[agent_id],
                "external_activity": external_activity(connection_ids.get(agent_id))}

    @app.get("/api/agents/{agent_id}/outputs")
    async def agent_outputs(
        agent_id: int,
        kind: Literal["model", "action"] = "model",
        limit: int = Query(default=20, ge=1, le=100),
        before_id: Optional[int] = Query(default=None, ge=1),
    ):
        if not store.query_one("SELECT id FROM agents WHERE id=?", (agent_id,)):
            raise HTTPException(status_code=404, detail="agent not found")
        return agent_output_page(agent_id, kind, limit, before_id)

    @app.get("/api/banks")
    async def banks():
        out = []
        for b in store.query("SELECT * FROM banks"):
            bid = int(b["id"])
            trust = store.scalar("SELECT AVG(value) FROM beliefs WHERE key=?",
                                 (f"trust:bank:{bid}",), default=None)
            out.append({"id": bid, "name": b["name"], "status": b["status"],
                        "deposits_cents": world.economy.bank.deposits(bid),
                        "reserves_cents": world.economy.bank.reserves(bid),
                        "reserve_ratio": world.economy.bank.reserve_ratio(bid),
                        "loans_outstanding_cents": world.economy.bank.outstanding_loans(bid),
                        "avg_trust": round(float(trust), 4) if trust is not None else None})
        return out

    @app.get("/api/firms")
    async def firms():
        rows = store.query("SELECT * FROM firms ORDER BY id")
        out = []
        for f in rows:
            prod = load_json(f["product_json"], {}) or {}
            employees = int(store.scalar(
                "SELECT COUNT(*) FROM employments WHERE firm_id=? AND status='active'",
                (int(f["id"]),), default=0))
            out.append({"id": int(f["id"]), "name": f["name"], "sector": f["sector"],
                        "status": f["status"], "inventory": int(f["inventory"]),
                        "price_cents": prod.get("unit_price_cents"),
                        "product": prod.get("product"),
                        "employees": employees,
                        "last_stock_price": world.economy.exchange.last_price(int(f["id"])),
                        "cash_cents": world.economy.ledger.balance(int(f["account_id"]))
                        if f["account_id"] else None})
        return out

    @app.get("/api/news")
    async def news(limit: int = Query(default=30, ge=1, le=200)):
        rows = store.query("SELECT * FROM news_articles ORDER BY id DESC LIMIT ?", (limit,))
        meta = store.get_meta()
        enforcement_tick = (
            int(meta["active_tick"])
            if meta["active_tick"] is not None else int(meta["tick"])
        )
        return [
            world.newsroom.public_article_projection(
                row, enforcement_tick=enforcement_tick)
            for row in rows
        ]

    @app.get("/api/conversations")
    async def conversations(
        limit: int = Query(default=20, ge=1, le=200),
        q: Optional[str] = Query(default=None, max_length=200),
        agent_id: Optional[int] = Query(default=None, ge=1),
        tick_from: Optional[int] = Query(default=None, ge=0),
        tick_to: Optional[int] = Query(default=None, ge=0),
        before_id: Optional[int] = Query(default=None, ge=1),
    ):
        if tick_from is not None and tick_to is not None and tick_from > tick_to:
            raise HTTPException(status_code=422, detail="tick_from must be <= tick_to")

        clauses = []
        params: list[object] = []
        search = (q or "").strip()
        if search:
            # Treat wildcard characters literally: this is a substring search,
            # not a way to turn an empty query into an unbounded table scan.
            escaped = (search.replace("\\", "\\\\")
                       .replace("%", "\\%")
                       .replace("_", "\\_"))
            pattern = f"%{escaped}%"
            clauses.append(
                "(COALESCE(c.topic,'') COLLATE NOCASE LIKE ? ESCAPE '\\' OR EXISTS ("
                "SELECT 1 FROM messages sm LEFT JOIN agents sa ON sa.id=sm.agent_id "
                "WHERE sm.conv_id=c.id AND (sm.text COLLATE NOCASE LIKE ? ESCAPE '\\' "
                "OR COALESCE(sa.name,'') COLLATE NOCASE LIKE ? ESCAPE '\\')))"
            )
            params.extend((pattern, pattern, pattern))
        if agent_id is not None:
            clauses.append(
                "(EXISTS (SELECT 1 FROM json_each(c.participant_ids) "
                "WHERE CAST(json_each.value AS INTEGER)=?) OR EXISTS ("
                "SELECT 1 FROM messages am WHERE am.conv_id=c.id AND am.agent_id=?))")
            params.extend((agent_id, agent_id))
        if tick_from is not None:
            clauses.append("c.tick>=?")
            params.append(tick_from)
        if tick_to is not None:
            clauses.append("c.tick<=?")
            params.append(tick_to)
        if before_id is not None:
            clauses.append("c.id<?")
            params.append(before_id)

        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        convs = store.query(
            f"SELECT c.* FROM conversations c{where} ORDER BY c.id DESC LIMIT ?",
            (*params, limit))
        out = []
        for c in convs:
            msgs = store.query(
                "SELECT m.agent_id, a.name, m.text, m.seq FROM messages m "
                "LEFT JOIN agents a ON a.id=m.agent_id WHERE m.conv_id=? ORDER BY m.seq",
                (int(c["id"]),))
            out.append({"id": int(c["id"]), "tick": int(c["tick"]),
                        "participants": load_json(c["participant_ids"], []),
                        "topic": c["topic"],
                        "messages": [dict(m) for m in msgs]})
        return out

    @app.get("/api/events")
    async def events(
        limit: int = Query(default=80, ge=1, le=500),
        min_importance: float = Query(default=0.0, ge=0.0, le=1.0),
    ):
        from server.projections.decisions import (observer_event_payload, is_private_bank_funding_event,
                                                   is_private_firm_finance_event, VISIBLE_FIRM_FINANCE_EVENT)
        from server.projections.education import is_private_education_event
        with store.transaction_lock():
            rows = store.query(
                f"SELECT * FROM events WHERE importance>=? AND {VISIBLE_FIRM_FINANCE_EVENT} ORDER BY id DESC LIMIT ?",
                (min_importance, store.committed_tick, limit))
        out = []
        for r in rows:
            raw_payload = load_json(r["payload_json"], {})
            payload = (
                observer_event_payload(r["kind"], raw_payload if isinstance(raw_payload, dict) else {})
                if hosted_safe or is_private_education_event(r["kind"],raw_payload) or is_private_bank_funding_event(r["kind"],raw_payload)
                or is_private_firm_finance_event(r["kind"],raw_payload)
                else raw_payload
            )
            out.append({
                "id": int(r["id"]), "tick": int(r["tick"]), "phase": r["phase"],
                "kind": r["kind"], "importance": r["importance"],
                "payload": payload,
            })
        return out

    @app.get("/api/trades")
    async def trades(limit: int = Query(default=50, ge=1, le=500)):
        rows = store.query("SELECT * FROM trades ORDER BY id DESC LIMIT ?", (limit,))
        return [dict(r) for r in rows]

    @app.get("/api/cost")
    async def cost():
        by_provider = [dict(r) for r in store.query(
            "SELECT provider, COUNT(*) AS calls, SUM(in_tokens) AS in_tokens, "
            "SUM(out_tokens) AS out_tokens, SUM(cost_usd) AS cost_usd "
            "FROM llm_calls GROUP BY provider ORDER BY cost_usd DESC")]
        by_model = [dict(r) for r in store.query(
            "SELECT model, COUNT(*) AS calls, SUM(in_tokens) AS in_tokens, "
            "SUM(out_tokens) AS out_tokens, SUM(cost_usd) AS cost_usd "
            "FROM llm_calls GROUP BY model")]
        by_purpose = [dict(r) for r in store.query(
            "SELECT purpose, COUNT(*) AS calls, SUM(cost_usd) AS cost_usd "
            "FROM llm_calls GROUP BY purpose")]
        by_agent = [dict(r) for r in store.query(
            "SELECT c.agent_id, COALESCE(a.name, 'Shared / system') AS agent_name, "
            "COALESCE(c.role, 'shared') AS role, COUNT(*) AS calls, "
            "SUM(c.in_tokens) AS in_tokens, SUM(c.out_tokens) AS out_tokens, "
            "SUM(c.cost_usd) AS cost_usd FROM llm_calls c "
            "LEFT JOIN agents a ON a.id=c.agent_id "
            "GROUP BY c.agent_id, a.name, c.role ORDER BY cost_usd DESC, calls DESC LIMIT 12")]
        return {"governor": world.gateway.governor.status(),
                "runtime": world.gateway.runtime_status(),
                "by_provider": by_provider, "by_model": by_model,
                "by_purpose": by_purpose, "by_agent": by_agent}

    @app.get("/api/llm/runtime")
    async def llm_runtime():
        from server.projections.envelope import lineage as runtime_lineage
        context = runtime_lineage(store)
        return JSONResponse({**world.gateway.runtime_status(), "context": {
            "run_id": context["run_id"], "fork_id": context["fork_id"], "tick": "live"}},
            headers={"Cache-Control": "private, no-store"})

    # ── Oracle (PRD R6) ──────────────────────────────────────────────────────
    @app.post("/api/oracle/ask")
    async def oracle_ask(body: AskBody):
        answer = await world.oracle.ask(body.question)
        await hub.broadcast({"type": "oracle", "question": body.question, "answer": answer})
        return answer

    @app.get("/api/oracle/predictions")
    async def oracle_predictions():
        rows = store.query("SELECT * FROM predictions ORDER BY id DESC")
        preds = []
        for r in rows:
            d = dict(r)
            d["resolution_rule"] = load_json(r["resolution_rule_json"], {})
            d["drivers"] = load_json(r["drivers_json"], [])
            d["evidence"] = load_json(r["evidence_json"], [])
            preds.append(d)
        return {"predictions": preds, "scorecard": world.oracle.scorecard()}

    # ── Oracle calibration (P1 R15): this run, or pooled across all runs ────
    @app.get("/api/oracle/calibration")
    async def oracle_calibration(scope: str = "run"):
        from oracle.calibration import aggregate_calibration, run_calibration
        if scope == "all":
            if hosted_safe:
                raise HTTPException(
                    status_code=403,
                    detail="pooled cross-run calibration is disabled in hosted run apps")
            # Pooled calibration opens and scans every run database. Keep that
            # read-only filesystem/SQLite work off the serving event loop.
            return await asyncio.to_thread(aggregate_calibration)
        return run_calibration(store)

    # ── government / health / VC status strip (P1 R12/R13/R17) ─────────────
    @app.get("/api/institutions")
    async def institutions():
        e = world.economy
        gov = {"enabled": e.gov.enabled}
        if e.gov.enabled:
            last_election = store.query_one(
                "SELECT payload_json FROM events WHERE kind='election_held' ORDER BY id DESC")
            gov.update({"tax_rate_bps": e.gov.tax_rate_bps(),
                        "unemployment_benefit_cents": e.gov.benefit_cents(),
                        "treasury_cents": e.gov.treasury_balance(),
                        "last_election": load_json(last_election["payload_json"], None)
                        if last_election else None})
        vc_row = store.query_one("SELECT id FROM agents WHERE role='vc_partner' AND alive=1")
        vc = {"exists": vc_row is not None}
        if vc_row:
            acct = e.ledger.agent_checking_id(int(vc_row["id"]))
            vc.update({"fund_cents": e.ledger.balance(acct) if acct else 0,
                       "portfolio": e.vc.portfolio(int(vc_row["id"]))})
        hospital = store.query_one(
            "SELECT id, name, status FROM firms WHERE sector='health' ORDER BY id LIMIT 1")
        insurer = store.query_one(
            "SELECT id, name, status FROM firms WHERE sector='insurance' ORDER BY id LIMIT 1")
        health = {
            "hospital": dict(hospital) if hospital else None,
            "insurer": dict(insurer) if insurer else None,
            "insured_count": int(store.scalar(
                "SELECT COUNT(*) FROM insurance_policies WHERE status='active'", default=0)),
            "epidemic_multiplier": store.metric_latest("epidemic_multiplier", 1.0)}
        outlets = world.config.get("outlets", [])
        return {"government": gov, "vc": vc, "health": health, "outlets": outlets}

    # ── replay viewer (P1 R16): browse any stored run tick-by-tick ──────────
    if not hosted_safe:
        from server.replay import ReplayReader
        reader = ReplayReader()
        app.state.replay_reader = reader

        @app.get("/api/replay/runs")
        async def replay_runs():
            return reader.list_runs()

        @app.get("/api/replay/{run_id}/summary")
        async def replay_summary(run_id: str):
            s = reader.summary(run_id)
            return s if s else JSONResponse({"error": "run not found"}, status_code=404)

        @app.get("/api/replay/{run_id}/metrics")
        async def replay_metrics(run_id: str, names: Optional[str] = None):
            m = reader.metrics(run_id, names)
            return m if m is not None else JSONResponse({"error": "run not found"}, status_code=404)

        @app.get("/api/replay/{run_id}/tick/{tick}")
        async def replay_tick(run_id: str, tick: int):
            v = reader.tick_view(run_id, tick)
            return v if v else JSONResponse({"error": "run not found"}, status_code=404)

    # ── shocks (PRD R9) ──────────────────────────────────────────────────────
    @app.get("/api/shocks")
    async def list_shocks():
        return {"library": {"kinds": SHOCK_KINDS, "trigger_types": TRIGGER_TYPES},
                "scheduled": [dict(r) for r in store.query("SELECT * FROM shocks ORDER BY id")]}

    @app.post("/api/shocks")
    async def fire_shock(body: ShockBody):
        async with controller._control_lock:
            controller._require_mutable("shock scheduling")
            if body.kind not in SHOCK_KINDS:
                operational_log(logger, logging.WARNING, "shock.rejected",
                                run_id=world.gateway.run_id, tick=store.tick,
                                kind=body.kind, reason="unknown_kind")
                return JSONResponse({"error": f"unknown kind {body.kind}"}, status_code=400)
            if body.trigger_type not in TRIGGER_TYPES:
                operational_log(logger, logging.WARNING, "shock.rejected",
                                run_id=world.gateway.run_id, tick=store.tick,
                                kind=body.kind, trigger_type=body.trigger_type,
                                reason="unknown_trigger_type")
                return JSONResponse(
                    {"error": f"unknown trigger type {body.trigger_type}"}, status_code=400)
            if body.duration_ticks < 0:
                operational_log(logger, logging.WARNING, "shock.rejected",
                                run_id=world.gateway.run_id, tick=store.tick,
                                kind=body.kind, duration_ticks=body.duration_ticks,
                                reason="negative_duration")
                return JSONResponse(
                    {"error": "duration_ticks must be non-negative"}, status_code=400)
            trigger = body.trigger or {"tick": store.tick + 1}
            try:
                sid = world.shocks.schedule(body.kind, body.trigger_type, trigger,
                                            duration_ticks=body.duration_ticks, params=body.params,
                                            label=body.label)
            except ValueError as exc:
                operational_log(logger, logging.WARNING, "shock.rejected",
                                run_id=world.gateway.run_id, tick=store.tick,
                                kind=body.kind, trigger_type=body.trigger_type,
                                reason="invalid_fields")
                return JSONResponse({"error": str(exc)[:300]}, status_code=400)
            controller.projection_cache.clear()
            operational_log(logger, logging.INFO, "shock.scheduled",
                            run_id=world.gateway.run_id, tick=store.tick,
                            shock_id=sid, kind=body.kind,
                            trigger_type=body.trigger_type)
            return {"shock_id": sid, "scheduled": True}

    # ── report (PRD R10) ─────────────────────────────────────────────────────
    @app.post("/api/report")
    async def generate_report():
        path = await controller.generate_report()
        operational_log(logger, logging.INFO, "report.generated",
                        run_id=world.gateway.run_id, tick=store.tick, path=path)
        if hosted_safe:
            return {"artifact": _report_artifact_metadata(path, store.tick)}
        return {
            "path": path,
            "url": f"/reports/{Path(path).name}",
        }

    # ── WebSocket ────────────────────────────────────────────────────────────
    @app.websocket("/ws")
    async def websocket_endpoint(ws: WebSocket):
        origin = ws.headers.get("origin")
        allowed_origins = set(world.config.get("server", {}).get("allowed_origins", []))
        # Deny-by-default: a browser from any other origin may not subscribe
        # to the simulation stream. Same-origin is always acceptable, and a
        # request without an Origin header is not a browser.
        if origin is not None and origin not in allowed_origins and not _same_origin(ws, origin):
            operational_log(
                logger, logging.WARNING, "websocket.origin_denied",
                run_id=world.gateway.run_id)
            await ws.close(code=1008)
            return
        await hub.connect(ws)
        try:
            await ws.send_text(json.dumps(controller.tick_payload(
                store.tick, {"tick": store.tick})))
            if int(getattr(world, "engine_semantics_version", 1)) >= 8:
                from server.projections.transport import hello_message
                await ws.send_text(json.dumps(hello_message(
                    store, status=world.status)))
            while True:
                raw = await ws.receive_text()   # controls still go over REST
                if int(getattr(world, "engine_semantics_version", 1)) < 8:
                    continue
                try:
                    request = json.loads(raw)
                except (json.JSONDecodeError, TypeError):
                    continue
                if not isinstance(request, dict) or request.get("type") != "hello":
                    continue
                from server.projections.transport import recovery_messages
                try:
                    after_cursor = int(request.get("event_cursor", 0))
                except (TypeError, ValueError):
                    await ws.send_text(json.dumps({
                        "type": "error", "code": "invalid_cursor"}))
                    continue
                for message in recovery_messages(store, after_cursor=after_cursor):
                    await ws.send_text(json.dumps(message))
        except WebSocketDisconnect:
            hub.disconnect(ws)
        except Exception as exc:
            operational_log(logger, logging.WARNING, "websocket.failed",
                            run_id=world.gateway.run_id,
                            error_type=type(exc).__name__, error=str(exc))
            hub.disconnect(ws)

    # ── static dashboard + generated reports ────────────────────────────────
    if not hosted_safe:
        @app.middleware("http")
        async def sandbox_generated_reports(request: Request, call_next):
            response = await call_next(request)
            if request.url.path == "/reports" or request.url.path.startswith("/reports/"):
                response.headers["Content-Security-Policy"] = "sandbox"
                response.headers["X-Content-Type-Options"] = "nosniff"
            return response

        static_dir = Path(__file__).parent / "static"
        if static_dir.exists():
            @app.get("/")
            @app.get("/observatory", include_in_schema=False)
            @app.get("/runs/{run_id}", include_in_schema=False)
            @app.get("/runs/{run_id}/{workspace_path:path}", include_in_schema=False)
            @app.get("/commons", include_in_schema=False)
            @app.get("/commons/{workspace_path:path}", include_in_schema=False)
            async def index(
                run_id: Optional[str] = None,
                workspace_path: Optional[str] = None,
            ):
                return FileResponse(str(static_dir / "index.html"))
            app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")
        reports_dir = Path(str(world.config.get("report_dir", "reports/out")))
        reports_dir.mkdir(parents=True, exist_ok=True)
        app.mount("/reports", StaticFiles(directory=str(reports_dir)), name="reports")

    return app
