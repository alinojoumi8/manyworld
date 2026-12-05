"""Loop-agnostic subprocess RPC client and controller proxy for isolated run workers."""

from __future__ import annotations

import asyncio
from collections import deque
import json
import logging
import os
from pathlib import Path
import secrets
import selectors
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Mapping

import httpx

from agents.external_contract import ExternalAgentError
from hosted.worker import WORKER_TOKEN_HEADER, sanitized_worker_env
from observability import get_logger, log_event as operational_log
from server.controller import WebSocketHub

logger = get_logger("hosted.worker_client")


class WorkerProcessError(RuntimeError):
    """Raised when an isolated worker process fails to start or respond."""


class WorkerResponseTooLarge(WorkerProcessError):
    """Raised when a worker HTTP response exceeds the bounded gateway cap."""


def _drain_worker_pipes(
    stdout: Any, stderr: Any, stderr_tail: deque[bytes]
) -> None:
    """Drain worker stdout/stderr until EOF so 64 KiB pipe buffers never stall."""
    selector = selectors.DefaultSelector()
    open_streams: dict[int, tuple[Any, bool]] = {}
    for stream, capture in ((stdout, False), (stderr, True)):
        if stream is None:
            continue
        try:
            fd = stream.fileno()
            os.set_blocking(fd, False)
            selector.register(fd, selectors.EVENT_READ)
            open_streams[fd] = (stream, capture)
        except Exception:
            try:
                stream.close()
            except Exception:
                pass
    try:
        while open_streams:
            for key, _ in selector.select(timeout=1.0):
                fd = key.fd
                stream, capture = open_streams[fd]
                try:
                    chunk = os.read(fd, 4096)
                except BlockingIOError:
                    continue
                except OSError:
                    chunk = b""
                if not chunk:
                    selector.unregister(fd)
                    open_streams.pop(fd, None)
                    try:
                        stream.close()
                    except Exception:
                        pass
                    continue
                if capture:
                    stderr_tail.append(chunk)
    finally:
        selector.close()
        for stream, _ in open_streams.values():
            try:
                stream.close()
            except Exception:
                pass


def _terminate_and_reap_process(process: subprocess.Popen[bytes]) -> None:
    """Terminate (escalating to SIGKILL) and reap a worker subprocess synchronously."""
    if process.poll() is None:
        try:
            process.terminate()
        except OSError:
            pass
        try:
            process.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            try:
                process.kill()
            except OSError:
                pass
            try:
                process.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                pass
    for stream in (process.stdin, process.stdout, process.stderr):
        if stream is not None:
            try:
                stream.close()
            except Exception:
                pass


def _spawn_and_handshake(
    payload: bytes,
    *,
    repo_root: str,
    env: dict[str, str],
    timeout_seconds: float,
    cancel_event: threading.Event | None = None,
    process_holder: dict[str, Any] | None = None,
) -> tuple[subprocess.Popen[bytes], dict[str, Any], deque[bytes]]:
    if cancel_event is not None and cancel_event.is_set():
        raise WorkerProcessError("worker startup cancelled")
    process = subprocess.Popen(
        [sys.executable, "-m", "hosted.worker"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=repo_root,
        env=env,
    )
    if process_holder is not None:
        lock = process_holder["lock"]
        with lock:
            process_holder["process"] = process
            cancelled = cancel_event is not None and cancel_event.is_set()
        if cancelled:
            _terminate_and_reap_process(process)
            raise WorkerProcessError("worker startup cancelled")
    assert process.stdin is not None and process.stdout is not None and process.stderr is not None
    try:
        process.stdin.write(payload)
        process.stdin.flush()
        process.stdin.close()

        selector = selectors.DefaultSelector()
        events: list[Any] = []
        try:
            selector.register(process.stdout, selectors.EVENT_READ)
            deadline = time.monotonic() + float(timeout_seconds)
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    raise WorkerProcessError("worker startup cancelled")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                events = selector.select(timeout=min(0.1, remaining))
                if events:
                    break
        finally:
            selector.close()
        if cancel_event is not None and cancel_event.is_set():
            raise WorkerProcessError("worker startup cancelled")
        if not events:
            raise WorkerProcessError("timed out waiting for worker ready handshake")
        raw_line = process.stdout.readline()
        if not raw_line:
            stderr_tail = process.stderr.read(4096).decode("utf-8", errors="replace").strip()
            process.wait(timeout=5.0)
            raise WorkerProcessError(
                f"worker exited before ready (rc={process.returncode}): {stderr_tail[:240]}"
            )
        ready = json.loads(raw_line.decode("utf-8"))
        if not isinstance(ready, dict) or not ready.get("ready"):
            raise WorkerProcessError("worker returned malformed ready handshake")
        if cancel_event is not None and cancel_event.is_set():
            raise WorkerProcessError("worker startup cancelled")
        stderr_ring: deque[bytes] = deque(maxlen=16)
        drainer = threading.Thread(
            target=_drain_worker_pipes,
            args=(process.stdout, process.stderr, stderr_ring),
            name=f"worker-pipe-drain-{process.pid}",
            daemon=True,
        )
        drainer.start()
        return process, ready, stderr_ring
    except BaseException:
        _terminate_and_reap_process(process)
        raise


class WorkerProcessClient:
    """Manage one OS worker subprocess and its authenticated loopback channel."""

    def __init__(
        self,
        *,
        process: subprocess.Popen[bytes],
        port: int,
        token: str,
        world_run_id: str,
        tick: int,
        world_status: str,
        schema_version: int,
        stderr_tail: deque[bytes] | None = None,
    ) -> None:
        self.process = process
        self.pid = int(process.pid)
        self.port = int(port)
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._token = token
        self.world_run_id = world_run_id
        self.tick = int(tick)
        self.world_status = str(world_status)
        self.schema_version = int(schema_version)
        self._stderr_tail: deque[bytes] = stderr_tail if stderr_tail is not None else deque(maxlen=16)
        self.hub = WebSocketHub()
        self.event_task: asyncio.Task[Any] | None = None
        self.exit_task: asyncio.Task[Any] | None = None
        self._closed = False
        self._loop_clients: dict[asyncio.AbstractEventLoop, httpx.AsyncClient] = {}
        self._cleanup_tasks: set[asyncio.Task[Any]] = set()

    def _schedule_client_close(self, loop: asyncio.AbstractEventLoop, client: httpx.AsyncClient) -> None:
        if client.is_closed or not loop.is_running():
            return

        def _spawn_close() -> None:
            task = loop.create_task(client.aclose())
            self._cleanup_tasks.add(task)
            task.add_done_callback(self._cleanup_tasks.discard)

        try:
            loop.call_soon_threadsafe(_spawn_close)
        except RuntimeError:
            pass

    def stderr_tail(self) -> str:
        return b"".join(self._stderr_tail).decode("utf-8", errors="replace").strip()

    @property
    def alive(self) -> bool:
        return not self._closed and self.process.poll() is None

    def _client_for_loop(self, *, allow_closed: bool = False) -> httpx.AsyncClient:
        if self._closed and not allow_closed:
            raise WorkerProcessError("worker client is closed")
        loop = asyncio.get_running_loop()
        client = self._loop_clients.get(loop)
        if client is None or client.is_closed:
            client = httpx.AsyncClient(
                base_url=self.base_url,
                headers={WORKER_TOKEN_HEADER: self._token},
                limits=httpx.Limits(max_connections=32, max_keepalive_connections=16),
            )
            self._loop_clients[loop] = client
        return client

    @classmethod
    async def spawn(
        cls,
        *,
        mode: str,
        config: Mapping[str, Any],
        data_dir: Path,
        run_key: str | None = None,
        snapshot_interval_ticks: int = 5,
        streaming_backup_enabled: bool = False,
        tenant_id: str = "",
        public_run_id: str = "",
        reconcile_external: list[dict[str, Any]] | None = None,
        timeout_seconds: float = 30.0,
    ) -> "WorkerProcessClient":
        token = secrets.token_hex(32)
        payload = json.dumps(
            {
                "mode": mode,
                "config": dict(config),
                "data_dir": str(data_dir),
                "run_key": run_key,
                "worker_token": token,
                "snapshot_interval_ticks": int(snapshot_interval_ticks),
                "streaming_backup_enabled": bool(streaming_backup_enabled),
                "tenant_id": tenant_id,
                "public_run_id": public_run_id,
                "reconcile_external": list(reconcile_external or ()),
            },
            separators=(",", ":"),
        ).encode("utf-8")

        repo_root = str(Path(__file__).resolve().parents[1])
        env = sanitized_worker_env()
        existing_pythonpath = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = (
            f"{repo_root}{':' if existing_pythonpath else ''}{existing_pythonpath}"
            if repo_root not in existing_pythonpath.split(":")
            else existing_pythonpath
        )

        cancel_event = threading.Event()
        process_holder: dict[str, Any] = {"lock": threading.Lock(), "process": None}
        startup_task: asyncio.Task[tuple[subprocess.Popen[bytes], dict[str, Any], deque[bytes]]] = (
            asyncio.create_task(
                asyncio.to_thread(
                    _spawn_and_handshake,
                    payload,
                    repo_root=repo_root,
                    env=env,
                    timeout_seconds=timeout_seconds,
                    cancel_event=cancel_event,
                    process_holder=process_holder,
                )
            )
        )
        try:
            process, ready, stderr_ring = await asyncio.shield(startup_task)
        except BaseException:
            cancel_event.set()
            # Interrupt any blocking stdin.write / stdout.readline in the startup thread
            # by signaling the child directly (non-blocking).
            with process_holder["lock"]:
                live_proc = process_holder["process"]
            if live_proc is not None and live_proc.poll() is None:
                try:
                    live_proc.kill()
                except OSError:
                    pass
            while not startup_task.done():
                try:
                    await asyncio.shield(startup_task)
                except asyncio.CancelledError:
                    continue
                except BaseException:
                    break
            if not startup_task.cancelled() and startup_task.exception() is None:
                orphan_process, _, _ = startup_task.result()
                cleanup_task = asyncio.create_task(
                    asyncio.to_thread(_terminate_and_reap_process, orphan_process)
                )
                while not cleanup_task.done():
                    try:
                        await asyncio.shield(cleanup_task)
                    except asyncio.CancelledError:
                        continue
                    except BaseException:
                        break
            raise
        return cls(
            process=process,
            port=int(ready["port"]),
            token=token,
            world_run_id=str(ready["world_run_id"]),
            tick=int(ready.get("tick", 0)),
            world_status=str(ready.get("status", "paused")),
            schema_version=int(ready.get("schema_version", 0)),
            stderr_tail=stderr_ring,
        )

    async def wait_exit(self, *, poll_interval: float = 0.05) -> int:
        """Await worker exit via non-blocking waitpid(WNOHANG) so cancellation never stalls loop shutdown."""
        while True:
            rc = self.process.poll()
            if rc is not None:
                return int(rc)
            await asyncio.sleep(poll_interval)

    def kill_now(self) -> None:
        """Immediately fence the worker process with SIGKILL (used on lease loss)."""
        self._closed = True
        task = self.event_task
        self.event_task = None
        if task is not None and not task.done():
            task_loop = task.get_loop()
            if task_loop.is_running():
                task_loop.call_soon_threadsafe(task.cancel)
        for loop, client in list(self._loop_clients.items()):
            self._loop_clients.pop(loop, None)
            self._schedule_client_close(loop, client)
        if self.process.poll() is None:
            try:
                self.process.kill()
            except OSError:
                pass

    async def request_bounded(
        self,
        method: str,
        path: str,
        *,
        params: list[tuple[str, str]] | Mapping[str, Any] | None = None,
        content: bytes | None = None,
        headers: Mapping[str, str] | None = None,
        timeout: float = 10.0,
        max_bytes: int = 2_097_152,
    ) -> tuple[int, bytes, dict[str, str]]:
        if not self.alive:
            raise WorkerProcessError("worker process is not running")
        merged_headers = dict(headers or {})
        merged_headers[WORKER_TOKEN_HEADER] = self._token
        client = self._client_for_loop()
        chunks: list[bytes] = []
        total = 0
        async with client.stream(
            method,
            path,
            params=params,
            content=content,
            headers=merged_headers,
            timeout=httpx.Timeout(timeout),
        ) as response:
            status_code = int(response.status_code)
            resp_headers = {k.lower(): v for k, v in response.headers.items()}
            async for chunk in response.aiter_bytes():
                total += len(chunk)
                if total > max_bytes:
                    raise WorkerResponseTooLarge("worker response exceeded byte bound")
                chunks.append(chunk)
        return status_code, b"".join(chunks), resp_headers

    async def fetch_status(self, *, timeout: float = 5.0) -> dict[str, Any]:
        status_code, body, _ = await self.request_bounded(
            "GET", "/_worker/status", timeout=timeout
        )
        if status_code >= 400:
            raise WorkerProcessError(f"worker status failed with HTTP {status_code}")
        data = json.loads(body.decode("utf-8"))
        self.tick = int(data.get("tick", self.tick))
        self.world_status = str(data.get("world_status", self.world_status))
        return data

    async def control(
        self,
        action: str,
        payload: Mapping[str, Any] | None = None,
        *,
        timeout: float = 300.0,
    ) -> Any:
        raw = json.dumps(dict(payload or {}), separators=(",", ":")).encode("utf-8")
        status_code, body, _ = await self.request_bounded(
            "POST",
            f"/_worker/control/{action}",
            content=raw,
            headers={"content-type": "application/json"},
            timeout=timeout,
        )
        if status_code >= 400:
            detail = body.decode("utf-8", errors="replace")[:240]
            raise WorkerProcessError(f"worker control {action} failed ({status_code}): {detail}")
        data = json.loads(body.decode("utf-8")) if body else {}
        if isinstance(data, dict):
            if "tick" in data and isinstance(data["tick"], int):
                self.tick = int(data["tick"])
            if "status" in data and isinstance(data["status"], str):
                status_val = data["status"]
                if status_val in {"running", "paused", "finished", "halted"}:
                    self.world_status = status_val
        return data

    async def external_rpc(
        self,
        method: str,
        *args: Any,
        timeout: float = 30.0,
        **kwargs: Any,
    ) -> tuple[Any, str]:
        raw = json.dumps(
            {"args": list(args), "kwargs": kwargs},
            separators=(",", ":"),
        ).encode("utf-8")
        status_code, body, _ = await self.request_bounded(
            "POST",
            f"/_worker/external/{method}",
            content=raw,
            headers={"content-type": "application/json"},
            timeout=timeout,
        )
        data = json.loads(body.decode("utf-8")) if body else {}
        if isinstance(data, dict) and data.get("external_error"):
            raise ExternalAgentError(
                int(data.get("status_code", status_code)),
                str(data.get("message", "external agent error")),
                str(data.get("code", "external_agent_error")),
            )
        if status_code >= 400:
            raise WorkerProcessError(f"worker external RPC {method} failed ({status_code})")
        return data.get("result"), str(data.get("audience", "agent-economy"))

    def start_event_stream(
        self,
        *,
        on_boundary: Callable[[str, int, str], None],
    ) -> None:
        running_loop = asyncio.get_running_loop()
        if self.event_task is not None:
            if not self.event_task.done() and self.event_task.get_loop() is running_loop:
                return
            prior_loop = self.event_task.get_loop()
            if not self.event_task.done() and prior_loop.is_running():
                prior_loop.call_soon_threadsafe(self.event_task.cancel)
            self.event_task = None

        async def consume() -> None:
            try:
                client = self._client_for_loop()
                async with client.stream(
                    "GET",
                    "/_worker/events",
                    timeout=httpx.Timeout(connect=10.0, read=None, write=10.0, pool=10.0),
                ) as response:
                    if response.status_code >= 400:
                        return
                    async for line in response.aiter_lines():
                        if not line:
                            continue
                        try:
                            event = json.loads(line)
                        except ValueError:
                            continue
                        kind = event.get("type")
                        if kind == "_worker_ping":
                            continue
                        if kind == "_worker_hello":
                            if isinstance(event.get("tick"), int):
                                self.tick = int(event["tick"])
                            if isinstance(event.get("world_status"), str):
                                self.world_status = str(event["world_status"])
                            continue
                        if kind == "_worker_broadcast":
                            payload = event.get("payload")
                            if isinstance(payload, dict):
                                if isinstance(payload.get("tick"), int):
                                    self.tick = int(payload["tick"])
                                if isinstance(payload.get("status"), str):
                                    self.world_status = str(payload["status"])
                                await self.hub.broadcast(payload)
                            continue
                        if kind == "_worker_boundary":
                            reason = str(event.get("reason", "pause"))
                            tick = int(event.get("tick", self.tick))
                            world_status = str(event.get("world_status", self.world_status))
                            self.tick = tick
                            self.world_status = world_status
                            on_boundary(reason, tick, world_status)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if not self._closed:
                    operational_log(
                        logger,
                        logging.WARNING,
                        "hosted.worker.event_stream_closed",
                        pid=self.pid,
                        error_type=type(exc).__name__,
                    )

        self.event_task = asyncio.create_task(consume())

    async def shutdown(self, *, timeout_seconds: float = 15.0) -> None:
        already_closed = self._closed
        self._closed = True
        await self._cancel_event_task()
        if not already_closed and self.process.poll() is None:
            try:
                client = self._client_for_loop(allow_closed=True)
                raw = json.dumps({"timeout_seconds": max(0.5, float(timeout_seconds))}).encode("utf-8")
                response = await client.post(
                    "/_worker/shutdown",
                    content=raw,
                    headers={"content-type": "application/json"},
                    timeout=httpx.Timeout(max(2.0, float(timeout_seconds) + 2.0)),
                )
                if response.status_code == 200:
                    data = response.json()
                    if isinstance(data.get("tick"), int):
                        self.tick = int(data["tick"])
                    if isinstance(data.get("world_status"), str):
                        self.world_status = str(data["world_status"])
            except Exception:
                pass
            try:
                await asyncio.wait_for(
                    self.wait_exit(poll_interval=0.02),
                    timeout=max(1.0, float(timeout_seconds)),
                )
            except asyncio.TimeoutError:
                await self.force_terminate()
        elif self.process.poll() is None:
            await self.force_terminate()
        await self.close_clients()

    async def force_terminate(self) -> None:
        self._closed = True
        await self._cancel_event_task()
        if self.process.poll() is None:
            try:
                self.process.terminate()
            except OSError:
                pass
            try:
                await asyncio.wait_for(self.wait_exit(poll_interval=0.02), timeout=3.0)
            except asyncio.TimeoutError:
                try:
                    self.process.kill()
                except OSError:
                    pass
                await self.wait_exit(poll_interval=0.02)
        await self.close_clients()

    async def _cancel_event_task(self) -> None:
        task = self.event_task
        self.event_task = None
        if task is None or task.done():
            return
        task_loop = task.get_loop()
        if task_loop is asyncio.get_running_loop():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        elif task_loop.is_running():
            task_loop.call_soon_threadsafe(task.cancel)

    async def close_clients(self) -> None:
        running = asyncio.get_running_loop()
        current = self._loop_clients.pop(running, None)
        if current is not None and not current.is_closed:
            try:
                await current.aclose()
            except Exception:
                pass
        for loop, client in list(self._loop_clients.items()):
            self._loop_clients.pop(loop, None)
            self._schedule_client_close(loop, client)


class WorkerControllerProxy:
    """Expose the RunController control surface backed by an isolated worker."""

    def __init__(self, client: WorkerProcessClient) -> None:
        self.client = client
        self.hub = client.hub
        self.loop: asyncio.AbstractEventLoop | None = None
        self.task: asyncio.Task[Any] | None = None

    async def start(self, max_ticks: int | None = None) -> Any:
        return await self.client.control("start", {"max_ticks": max_ticks}, timeout=30.0)

    async def pause(self) -> Any:
        return await self.client.control("pause", {}, timeout=30.0)

    async def stop(self) -> Any:
        return await self.client.control("stop", {}, timeout=300.0)

    async def step(self) -> Any:
        return await self.client.control("step", {}, timeout=300.0)

    async def set_speed(self, delay_s: float) -> Any:
        return await self.client.control("speed", {"delay_s": float(delay_s)}, timeout=30.0)

    async def status(self) -> dict[str, Any]:
        return await self.client.fetch_status()
