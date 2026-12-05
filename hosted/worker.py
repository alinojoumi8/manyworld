"""Process-isolated hosted simulation run worker (Option A).

Each active hosted run executes in its own OS process owning a single SQLite
writer connection.  The control-plane gateway communicates with the worker over
loopback HTTP authenticated by a per-worker 256-bit token delivered over stdin
(never command-line arguments or inherited control-plane secrets).
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import hmac
import json
import os
from pathlib import Path
import socket
import sys
from typing import Any, Awaitable, Callable, Iterable, Mapping

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
import uvicorn

from agents.external_contract import ExternalAgentError
from engine.schema import SCHEMA_VERSION
from world.bootstrap import open_run
from server.app import create_app


WORKER_TOKEN_HEADER = "x-worker-token"

# Strict allowlist for isolated simulation worker environments. Control-plane
# DB/S3/backup secrets, password rotation variables, and ambient LLM API keys
# never leak into child workers unless explicitly allowlisted for a profile.
_ALLOWED_ENV_KEYS = frozenset({
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "LANG",
    "TZ",
    "TMPDIR",
    "TEMP",
    "TMP",
    "TERM",
    "SYSTEMROOT",
    "COMSPEC",
    "PATHEXT",
    "WINDIR",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
    "VIRTUAL_ENV",
    "LD_LIBRARY_PATH",
    "DYLD_LIBRARY_PATH",
    "AGENT_ECONOMY_TEMP_DIR",
    "AGENT_ECONOMY_LOG_LEVEL",
    "AGENT_ECONOMY_LOG_FILE",
})
_ALLOWED_ENV_PREFIXES = (
    "LC_",
    "PYTHON",
)
_FORBIDDEN_ENV_SUBSTRINGS = (
    "POSTGRES",
    "DATABASE_URL",
    "DATABASE_PASSWORD",
    "AWS_SECRET",
    "S3_SECRET",
    "MINIO_",
    "BACKUP_",
    "RESTORE_",
    "AGENT_ECONOMY_HOSTED_",
)
_ALLOWED_EXTERNAL_METHODS = frozenset({
    "connection",
    "create_connection",
    "update_connection",
    "revoke_credentials",
    "rotate_personal_credential",
    "create_authorization_code",
})


def _is_forbidden_control_plane_key(key: str) -> bool:
    upper = key.upper()
    return any(token in upper for token in _FORBIDDEN_ENV_SUBSTRINGS)


def sanitized_worker_env(
    source: Mapping[str, str] | None = None,
    *,
    extra_allowed_keys: Iterable[str] = (),
) -> dict[str, str]:
    """Return a minimal allowlisted child environment free of control-plane secrets."""
    env = dict(os.environ if source is None else source)
    extras = frozenset(
        str(k) for k in extra_allowed_keys
        if isinstance(k, str) and k and not _is_forbidden_control_plane_key(k)
    )
    allowed_exact = _ALLOWED_ENV_KEYS | extras
    return {
        key: value
        for key, value in env.items()
        if not _is_forbidden_control_plane_key(key)
        and (
            key in allowed_exact
            or any(key.startswith(prefix) for prefix in _ALLOWED_ENV_PREFIXES)
        )
    }


class _WorkerTokenMiddleware:
    """Require the per-worker constant-time bearer token on every request."""

    def __init__(self, app: Any, token: str) -> None:
        self.app = app
        self._token_bytes = token.encode("ascii")

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        scope_type = scope.get("type")
        if scope_type == "lifespan":
            await self.app(scope, receive, send)
            return
        headers = {
            key.lower(): value for key, value in scope.get("headers", ())
        }
        supplied = headers.get(WORKER_TOKEN_HEADER.encode("ascii"), b"")
        if not supplied or not hmac.compare_digest(supplied, self._token_bytes):
            if scope_type == "http":
                body = b'{"error":"forbidden"}'
                await send({
                    "type": "http.response.start",
                    "status": 403,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(body)).encode("ascii")),
                        (b"cache-control", b"no-store"),
                    ],
                })
                await send({"type": "http.response.body", "body": body, "more_body": False})
                return
            if scope_type == "websocket":
                await send({"type": "websocket.close", "code": 4403})
                return
            return
        await self.app(scope, receive, send)


def _reconcile_external_connections(
    world: Any, tenant_id: str, durable_records: list[dict[str, Any]]
) -> None:
    service = getattr(getattr(world, "runtime", None), "external", None)
    if service is None:
        return
    durable_by_local_id = {
        str(item["run_connection_id"]): str(item.get("status", ""))
        for item in durable_records
    }
    reconciliation_owner = "hosted-reconciliation"
    local_connections = service.list_connections(
        tenant_id=tenant_id, owner_id=reconciliation_owner, admin=True
    )
    for local in local_connections:
        local_id = str(local["id"])
        catalog_status = durable_by_local_id.get(local_id)
        desired_status = (
            "revoked"
            if catalog_status is None or catalog_status == "revoked"
            else "suspended" if catalog_status == "suspended" else None
        )
        if desired_status is None or str(local.get("status")) == desired_status:
            continue
        service.update_connection(
            local_id,
            owner_id=reconciliation_owner,
            tenant_id=tenant_id,
            status=desired_status,
            admin=True,
        )


def build_worker_app(
    world: Any,
    *,
    world_run_id: str,
    worker_token: str,
    snapshot_interval_ticks: int = 5,
    on_ready: Callable[[], None] | None = None,
    request_server_exit: Callable[[], None] | None = None,
    should_exit: Callable[[], bool] | None = None,
) -> Any:
    """Wrap one isolated ``World`` ASGI app with authenticated control/event RPCs."""
    app: FastAPI = create_app(world, hosted_safe=True)
    controller = app.state.run_controller
    subscribers: set[asyncio.Queue[dict[str, Any] | None]] = set()
    event_loop_holder: list[asyncio.AbstractEventLoop] = []
    observed_task: list[asyncio.Task[Any] | None] = [None]

    def publish_event(event: dict[str, Any]) -> None:
        if not event_loop_holder:
            return
        loop = event_loop_holder[0]
        if loop.is_closed():
            return

        def enqueue() -> None:
            for queue in tuple(subscribers):
                try:
                    queue.put_nowait(event)
                except asyncio.QueueFull:
                    pass

        loop.call_soon_threadsafe(enqueue)

    original_broadcast = controller.hub.broadcast

    async def mirrored_broadcast(message: dict[str, Any]) -> None:
        await original_broadcast(message)
        publish_event({"type": "_worker_broadcast", "payload": message})

    controller.hub.broadcast = mirrored_broadcast

    controller_tick = world.on_tick

    def worker_tick_boundary(tick: int, summary: dict[str, Any]) -> None:
        if controller_tick is not None:
            controller_tick(tick, summary)
        reason = "pause" if summary.get("paused") or summary.get("interrupted") else "tick"
        if summary.get("paused") == "storage":
            publish_event({
                "type": "_worker_boundary",
                "reason": "storage",
                "tick": int(tick),
                "world_status": str(world.status),
            })
            return
        if reason != "tick" or (
            snapshot_interval_ticks and int(tick) % int(snapshot_interval_ticks) == 0
        ):
            publish_event({
                "type": "_worker_boundary",
                "reason": reason,
                "tick": int(tick),
                "world_status": str(world.status),
            })

    world.on_tick = worker_tick_boundary

    def watch_controller_task() -> None:
        task = controller.task
        if task is None or task.done() or observed_task[0] is task:
            return
        observed_task[0] = task

        def done(_completed: asyncio.Task[Any]) -> None:
            reason = "stop" if str(world.status) == "finished" else "pause"
            publish_event({
                "type": "_worker_boundary",
                "reason": reason,
                "tick": int(world.store.tick),
                "world_status": str(world.status),
            })

        task.add_done_callback(done)

    inner_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def worker_lifespan(fastapi_app: FastAPI):
        event_loop_holder.append(asyncio.get_running_loop())
        async with inner_lifespan(fastapi_app):
            if on_ready is not None:
                on_ready()
            try:
                yield
            finally:
                for queue in tuple(subscribers):
                    try:
                        queue.put_nowait(None)
                    except asyncio.QueueFull:
                        pass

    app.router.lifespan_context = worker_lifespan

    @app.get("/_worker/status", include_in_schema=False)
    async def worker_status() -> dict[str, Any]:
        meta = world.store.get_meta()
        payload = controller.run_status_payload()
        payload.update({
            "pid": os.getpid(),
            "world_run_id": world_run_id,
            "tick": int(world.store.tick),
            "world_status": str(world.status),
            "running": bool(controller.is_running()),
            "schema_version": int(meta["schema_version"]),
        })
        return payload

    @app.post("/_worker/control/{action}", include_in_schema=False)
    async def worker_control(action: str, request: Request) -> Any:
        raw = await request.body()
        body = json.loads(raw.decode("utf-8")) if raw else {}
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="invalid_control_body")
        if action == "start":
            result = await controller.start(body.get("max_ticks"))
            watch_controller_task()
            return result
        if action == "pause":
            result = controller.pause()
            if controller.task is not None and not controller.task.done():
                watch_controller_task()
            else:
                publish_event({
                    "type": "_worker_boundary",
                    "reason": "pause",
                    "tick": int(world.store.tick),
                    "world_status": str(world.status),
                })
            return result
        if action == "stop":
            result = await controller.stop()
            if controller.task is not None and not controller.task.done():
                watch_controller_task()
            else:
                publish_event({
                    "type": "_worker_boundary",
                    "reason": "stop",
                    "tick": int(world.store.tick),
                    "world_status": str(world.status),
                })
            return result
        if action == "step":
            return await controller.step()
        if action == "speed":
            return controller.set_speed(float(body["delay_s"]))
        raise HTTPException(status_code=404, detail="unknown_control_action")

    @app.post("/_worker/external/{method}", include_in_schema=False)
    async def worker_external_rpc(method: str, request: Request) -> Any:
        if method not in _ALLOWED_EXTERNAL_METHODS:
            raise HTTPException(status_code=404, detail="unknown_external_method")
        service = getattr(getattr(world, "runtime", None), "external", None)
        if service is None:
            raise HTTPException(status_code=503, detail="external_service_unavailable")
        raw = await request.body()
        payload = json.loads(raw.decode("utf-8")) if raw else {}
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="invalid_external_payload")
        args = payload.get("args") or []
        kwargs = payload.get("kwargs") or {}
        if not isinstance(args, list) or not isinstance(kwargs, dict):
            raise HTTPException(status_code=400, detail="invalid_external_arguments")
        fn = getattr(service, method, None)
        if not callable(fn):
            raise HTTPException(status_code=404, detail="unknown_external_method")
        def _invoke_serialized() -> Any:
            with world.store.transaction_lock():
                return fn(*args, **kwargs)

        try:
            result = await asyncio.to_thread(_invoke_serialized)
        except ExternalAgentError as exc:
            return JSONResponse(
                status_code=exc.status_code,
                content={
                    "external_error": True,
                    "status_code": exc.status_code,
                    "code": exc.code,
                    "message": str(exc),
                },
            )
        return {
            "result": result,
            "audience": str(getattr(service, "audience", "agent-economy")),
        }

    @app.get("/_worker/events", include_in_schema=False)
    async def worker_events(request: Request) -> StreamingResponse:
        queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(maxsize=256)
        subscribers.add(queue)

        async def stream():
            try:
                hello = {
                    "type": "_worker_hello",
                    "pid": os.getpid(),
                    "tick": int(world.store.tick),
                    "world_status": str(world.status),
                }
                yield (json.dumps(hello, separators=(",", ":")) + "\n").encode("utf-8")
                idle_slices = 0
                while True:
                    if should_exit is not None and should_exit():
                        break
                    if await request.is_disconnected():
                        break
                    try:
                        item = await asyncio.wait_for(queue.get(), timeout=0.25)
                    except asyncio.TimeoutError:
                        idle_slices += 1
                        if idle_slices >= 60:
                            idle_slices = 0
                            yield b'{"type":"_worker_ping"}\n'
                        continue
                    idle_slices = 0
                    if item is None:
                        break
                    yield (json.dumps(item, separators=(",", ":")) + "\n").encode("utf-8")
            finally:
                subscribers.discard(queue)

        return StreamingResponse(stream(), media_type="application/x-ndjson")

    @app.post("/_worker/shutdown", include_in_schema=False)
    async def worker_shutdown(request: Request) -> dict[str, Any]:
        raw = await request.body()
        body = json.loads(raw.decode("utf-8")) if raw else {}
        timeout_s = max(0.5, min(float(body.get("timeout_seconds", 15.0)), 300.0))
        task = controller.task
        if task is not None and not task.done():
            world.request_pause()
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=timeout_s)
            except asyncio.TimeoutError:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        await controller._drain_tick_broadcasts()
        tick = int(world.store.tick)
        status = str(world.status)
        for queue in tuple(subscribers):
            try:
                queue.put_nowait(None)
            except asyncio.QueueFull:
                pass
        if request_server_exit is not None:
            loop = asyncio.get_running_loop()
            loop.call_soon(request_server_exit)
        return {"ok": True, "tick": tick, "world_status": status}

    return _WorkerTokenMiddleware(app, worker_token)


def _run_worker_main() -> int:
    raw = sys.stdin.read()
    if not raw.strip():
        sys.stderr.write("worker bootstrap payload missing\n")
        return 2
    bootstrap = json.loads(raw)
    mode = str(bootstrap["mode"])
    config = dict(bootstrap["config"])
    data_dir = Path(bootstrap["data_dir"])
    run_key = bootstrap.get("run_key")
    worker_token = str(bootstrap["worker_token"])
    snapshot_interval_ticks = int(bootstrap.get("snapshot_interval_ticks", 5))
    streaming_backup_enabled = bool(bootstrap.get("streaming_backup_enabled", False))
    tenant_id = str(bootstrap.get("tenant_id", ""))
    reconcile_records = list(bootstrap.get("reconcile_external") or [])

    if mode == "create":
        _, world, world_run_id = open_run(config, None, None, data_dir=data_dir)
    elif mode == "open":
        _, world, world_run_id = open_run(config, str(run_key), None, data_dir=data_dir)
        world.config["checkpoint_dir"] = config["checkpoint_dir"]
        world.config["report_dir"] = config["report_dir"]
        if streaming_backup_enabled:
            world.checkpoint_every = 0
        if world_run_id != str(run_key):
            world.close()
            raise RuntimeError("resumed simulator run key changed unexpectedly")
        if tenant_id:
            _reconcile_external_connections(world, tenant_id, reconcile_records)
    else:
        raise ValueError(f"unsupported worker mode: {mode}")

    world.status = "paused"
    world._pause_requested = False
    world._stop_requested = False
    world.store.set_meta(status="paused")
    world.store.commit()
    meta = world.store.get_meta()
    schema_version = int(meta["schema_version"])
    if schema_version < SCHEMA_VERSION:
        schema_version = SCHEMA_VERSION

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(128)
    port = int(sock.getsockname()[1])

    server_holder: list[uvicorn.Server] = []

    def emit_ready() -> None:
        announcement = {
            "ready": True,
            "port": port,
            "pid": os.getpid(),
            "world_run_id": world_run_id,
            "tick": int(world.store.tick),
            "schema_version": schema_version,
            "status": str(world.status),
        }
        sys.stdout.write(json.dumps(announcement, separators=(",", ":")) + "\n")
        sys.stdout.flush()

    def trigger_exit() -> None:
        if server_holder:
            server_holder[0].should_exit = True

    asgi_app = build_worker_app(
        world,
        world_run_id=world_run_id,
        worker_token=worker_token,
        snapshot_interval_ticks=snapshot_interval_ticks,
        on_ready=emit_ready,
        request_server_exit=trigger_exit,
        should_exit=lambda: bool(server_holder and server_holder[0].should_exit),
    )
    server = uvicorn.Server(
        uvicorn.Config(
            asgi_app,
            host="127.0.0.1",
            port=port,
            log_level="warning",
            access_log=False,
            timeout_graceful_shutdown=2,
        )
    )
    server_holder.append(server)
    try:
        server.run(sockets=[sock])
    finally:
        try:
            world.close()
        finally:
            sock.close()
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(_run_worker_main())
