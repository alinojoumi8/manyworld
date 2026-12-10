"""Local Manyworld Arena benchmark runner driving real external agents over REST or MCP."""
from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
import json
import os
from pathlib import Path
import shlex
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from typing import IO, Any

import uvicorn

from engine.store import Store
from server.app import create_app
from world.loop import World

from .bundle import (
    ArenaVerificationResult,
    _check_install_destination,
    export_world_bundle,
    verify_world_bundle,
)
from .scenarios import ScenarioSpec, load_scenario
from .scoring import score_run

# Ensure the bundled Python SDK is importable even in an editable/source checkout.
_PY_SDK_SRC = Path(__file__).resolve().parents[1] / "clients" / "python" / "src"
if _PY_SDK_SRC.is_dir() and str(_PY_SDK_SRC) not in sys.path:
    sys.path.insert(0, str(_PY_SDK_SRC))

from agent_economy import AgentDecision, AgentEconomyClient, AgentRunner, McpAgentClient


@dataclass
class ArenaRunResult:
    """Outcome of executing one Arena scenario with one external agent."""

    scenario: ScenarioSpec
    actor_id: int
    connection_id: str
    connector: str
    agent_label: str
    scorecard: dict[str, Any]
    bundle_path: Path | None
    bundle_sha256: str | None
    verification: ArenaVerificationResult | None
    connector_evidence: dict[str, Any]


def _builtin_policy(name: str) -> Callable[[dict[str, Any]], AgentDecision]:
    key = name.strip().lower()

    def do_nothing(_turn: dict[str, Any]) -> AgentDecision:
        return AgentDecision(action={"type": "do_nothing"}, rationale_summary="Baseline hold.")

    def conservative(turn: dict[str, Any]) -> AgentDecision:
        catalog = turn.get("action_catalog") or []
        observations = turn.get("observations") or {}
        self_obs = observations.get("actor") or observations.get("self") or observations.get("agent") or {}
        banks = observations.get("banks") or []
        move_entry = next(
            (item for item in catalog if item.get("type") == "move_deposits" and item.get("enabled", True)),
            None,
        )
        my_bank_id = self_obs.get("bank_id")
        if move_entry is not None and my_bank_id is not None and banks:
            my_bank = next((b for b in banks if b.get("id") == my_bank_id), None)
            if my_bank and str(my_bank.get("confidence_signal", "")).lower() in {
                "strained", "distressed", "critical"
            }:
                safer = next(
                    (
                        b
                        for b in banks
                        if b.get("id") != my_bank_id
                        and str(b.get("status", "open")) == "open"
                        and str(b.get("confidence_signal", "")).lower()
                        not in {"strained", "distressed", "critical"}
                    ),
                    None,
                )
                if safer is not None:
                    return AgentDecision(
                        action={"type": "move_deposits", "to_bank_id": int(safer["id"])},
                        rationale_summary=f"Moving deposits from bank {my_bank_id} to safer bank {safer['id']}.",
                    )
        if move_entry is not None:
            metrics = observations.get("metrics") or {}
            to_field = next(
                (f for f in (move_entry.get("fields") or []) if f.get("name") == "to_bank_id"),
                None,
            )
            options = list((to_field or {}).get("options") or [])
            if options and isinstance(metrics, dict):
                # Canonical `observe()` reports bank reserve ratios under `metrics`;
                # move to the highest-reserve advertised destination when any bank is strained.
                reserve_by_bank = {
                    int(k.rsplit(":", 1)[-1]): float(v)
                    for k, v in metrics.items()
                    if isinstance(k, str) and k.startswith("bank_reserve_ratio:") and k.rsplit(":", 1)[-1].isdigit()
                }
                if reserve_by_bank and min(reserve_by_bank.values()) < 0.08:
                    dest_ids = [int(opt["value"]) for opt in options if opt.get("value") is not None]
                    best_dest = max(dest_ids, key=lambda bid: reserve_by_bank.get(bid, 0.0), default=None)
                    if best_dest is not None and reserve_by_bank.get(best_dest, 0.0) >= 0.12:
                        return AgentDecision(
                            action={"type": "move_deposits", "to_bank_id": best_dest},
                            rationale_summary=f"Moving deposits to higher-reserve bank {best_dest}.",
                        )
        return AgentDecision(action={"type": "do_nothing"}, rationale_summary="Preserving capital.")

    def _catalog_exact(
        catalog: list[dict[str, Any]],
        action_type: str,
        predicate: Callable[[dict[str, Any]], bool] | None = None,
    ) -> dict[str, Any] | None:
        for item in catalog:
            if not isinstance(item, dict) or item.get("type") != action_type:
                continue
            if not item.get("enabled", True) or not item.get("available", True):
                continue
            template = item.get("action")
            if isinstance(template, dict) and (predicate is None or predicate(template)):
                return dict(template)
        return None

    def founder(turn: dict[str, Any]) -> AgentDecision:
        catalog = list(turn.get("action_catalog") or [])
        permit = _catalog_exact(catalog, "apply_business_permit")
        if permit is not None:
            return AgentDecision(action=permit, rationale_summary="Applying for authorized business permit.")
        found = _catalog_exact(catalog, "found_company")
        if found is not None:
            return AgentDecision(action=found, rationale_summary="Founding opportunity-authorized company.")
        return conservative(turn)

    def _checking_balance_cents(observations: dict[str, Any]) -> int:
        accounts = observations.get("accounts")
        if isinstance(accounts, list):
            checking_accounts = [
                acct
                for acct in accounts
                if isinstance(acct, dict) and str(acct.get("kind", "")).lower() == "checking"
            ]
            if checking_accounts:
                return sum(int(acct.get("balance_cents", 0) or 0) for acct in checking_accounts)
        self_obs = observations.get("self") or observations.get("agent") or observations.get("actor") or {}
        return int(self_obs.get("checking_cents", self_obs.get("checking_balance", 0)) or 0)

    def compute_investor(turn: dict[str, Any]) -> AgentDecision:
        catalog = list(turn.get("action_catalog") or [])
        observations = turn.get("observations") or {}
        checking = _checking_balance_cents(observations)
        flash_plan = _catalog_exact(
            catalog,
            "buy_compute_plan",
            predicate=lambda act: str(act.get("tier", "")).lower() == "flash",
        )
        if flash_plan is not None and checking >= 12_000:
            return AgentDecision(
                action=flash_plan,
                rationale_summary="Upgrading to flash compute tier within cash buffer.",
            )
        study = _catalog_exact(catalog, "study_skill")
        if study is not None and checking >= 12_000:
            return AgentDecision(action=study, rationale_summary="Investing in skill XP.")
        return conservative(turn)

    policies = {
        "do_nothing": do_nothing,
        "conservative": conservative,
        "founder": founder,
        "compute_investor": compute_investor,
    }
    if key not in policies:
        available = ", ".join(sorted(policies))
        raise ValueError(f"Unknown builtin Arena policy {name!r}. Available: {available}")
    return policies[key]


def _bind_loopback_socket() -> tuple[socket.socket, int]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(64)
    sock.setblocking(False)
    port = int(sock.getsockname()[1])
    return sock, port


class _BoundedStreamDrainer:
    """Drain a subprocess pipe concurrently into a bounded trailing text buffer."""

    def __init__(self, stream: IO[str] | None, *, max_chars: int = 262_144) -> None:
        self._stream = stream
        self._max_chars = max(4096, int(max_chars))
        self._chunks: deque[str] = deque()
        self._size = 0
        self._thread: threading.Thread | None = None
        if stream is not None:
            self._thread = threading.Thread(target=self._run, daemon=True)
            self._thread.start()

    def _run(self) -> None:
        stream = self._stream
        if stream is None:
            return
        try:
            while True:
                chunk = stream.read(8192)
                if not chunk:
                    break
                if len(chunk) >= self._max_chars:
                    self._chunks.clear()
                    self._chunks.append(chunk[-self._max_chars:])
                    self._size = self._max_chars
                else:
                    self._chunks.append(chunk)
                    self._size += len(chunk)
                    while self._size > self._max_chars and self._chunks:
                        overflow = self._size - self._max_chars
                        head = self._chunks[0]
                        if len(head) <= overflow:
                            self._chunks.popleft()
                            self._size -= len(head)
                        else:
                            self._chunks[0] = head[overflow:]
                            self._size -= overflow
        except ValueError:
            pass
        finally:
            try:
                stream.close()
            except OSError:
                pass

    def join_text(self, timeout: float = 5.0) -> str:
        if self._thread is not None:
            self._thread.join(timeout=timeout)
            if self._thread.is_alive() and self._stream is not None:
                try:
                    self._stream.close()
                except OSError:
                    pass
                self._thread.join(timeout=1.0)
        return "".join(self._chunks)


def _terminate_process_group(proc: subprocess.Popen[str], *, force: bool = False) -> None:
    sig = signal.SIGKILL if force else signal.SIGTERM
    if os.name == "posix":
        try:
            os.killpg(proc.pid, sig)
            return
        except (ProcessLookupError, PermissionError, OSError):
            pass
    if force:
        proc.kill()
    else:
        proc.terminate()


def _parse_last_json_object(stdout_text: str) -> dict[str, Any]:
    for line in reversed(stdout_text.splitlines()):
        cleaned = line.strip()
        if not cleaned.startswith("{"):
            continue
        try:
            parsed = json.loads(cleaned)
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            continue
    return {}


async def _wait_for_submission_or_exit(
    world: World,
    *,
    connection_id: str,
    actor_id: int,
    target_tick: int,
    timeout_seconds: float,
    agent_done: Callable[[], bool],
) -> bool:
    """Wait via ExternalAgentService turn-waiter notifications until the agent submits or exits."""
    service = world.runtime.external
    loop = asyncio.get_running_loop()
    changed = asyncio.Event()
    waiter = (loop, changed)
    deadline = time.monotonic() + max(0.05, float(timeout_seconds))

    with service._turn_waiters_lock:
        service._turn_waiters.add(waiter)
    try:
        while True:
            changed.clear()
            alive = bool(world.store.scalar("SELECT alive FROM agents WHERE id=?", (actor_id,), default=0))
            if not alive:
                return False
            submitted = world.store.query_one(
                "SELECT 1 FROM external_action_submissions "
                "WHERE connection_id=? AND target_tick=? AND status='queued' LIMIT 1",
                (connection_id, int(target_tick)),
            )
            if submitted is not None:
                return True
            if agent_done():
                # Re-check once after agent completion in case the last write just landed.
                submitted = world.store.query_one(
                    "SELECT 1 FROM external_action_submissions "
                    "WHERE connection_id=? AND target_tick=? AND status='queued' LIMIT 1",
                    (connection_id, int(target_tick)),
                )
                return submitted is not None
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            try:
                await asyncio.wait_for(changed.wait(), timeout=min(0.25, remaining))
            except asyncio.TimeoutError:
                pass
    finally:
        with service._turn_waiters_lock:
            service._turn_waiters.discard(waiter)


async def _run_arena_async(
    scenario: ScenarioSpec,
    *,
    agent: str | Callable[[dict[str, Any]], Any] = "builtin:conservative",
    transport: str = "rest",
    output_bundle: str | Path | None = None,
    verify: bool = False,
    overwrite: bool = False,
    turn_timeout_seconds: float = 20.0,
    agent_label: str | None = None,
    work_dir: Path | None = None,
) -> ArenaRunResult:
    norm_transport = str(transport or "rest").strip().lower()
    if norm_transport not in {"rest", "mcp"}:
        raise ValueError(f"transport must be 'rest' or 'mcp', got {transport!r}")

    if output_bundle is not None:
        target_raw = Path(output_bundle)
        _check_install_destination(target_raw, target_raw.resolve(), overwrite=overwrite)

    temp_ctx = tempfile.TemporaryDirectory(prefix="manyworld-arena-run-") if work_dir is None else None
    run_root = Path(temp_ctx.name) if temp_ctx is not None else Path(work_dir or ".")
    run_root.mkdir(parents=True, exist_ok=True)
    db_path = run_root / "arena-source.db"

    config = deepcopy(scenario.config)
    store = Store(str(db_path))
    store.init_run_meta(f"arena-{scenario.slug}", scenario.seed, config)
    world = World(store, config)

    sock: socket.socket | None = None
    server: uvicorn.Server | None = None
    server_task: asyncio.Task[None] | None = None
    proc: subprocess.Popen[str] | None = None
    stdout_drainer: _BoundedStreamDrainer | None = None
    stderr_drainer: _BoundedStreamDrainer | None = None
    worker_thread: threading.Thread | None = None
    worker_error: list[BaseException] = []
    worker_evidence: dict[str, Any] = {}
    worker_finished = threading.Event()
    connector_kind = "independent_mcp" if norm_transport == "mcp" else "python"
    resolved_label = agent_label

    try:
        world.initialize()
        created = world.runtime.external.create_connection(
            tenant_id="arena-local",
            owner_id="arena-runner",
            display_name=scenario.agent_profile["display_name"],
            biography=scenario.agent_profile["biography"],
            preferred_occupation=scenario.agent_profile["preferred_occupation"],
            tier="actor",
        )
        connection_id = str(created["connection"]["id"])
        token = str(created["credential"]["token"])

        # Tick 1 spawns the external actor cleanly inside NIGHT so offline replay is 100% exact.
        await world.step()
        bound = world.runtime.external.connection(
            connection_id, owner_id="arena-runner", tenant_id="arena-local"
        )
        if bound.get("actor_id") is None:
            raise RuntimeError("Arena external actor failed to arrive on tick 1")
        actor_id = int(bound["actor_id"])

        app = create_app(world)
        sock, port = _bind_loopback_socket()
        uv_cfg = uvicorn.Config(
            app,
            host="127.0.0.1",
            port=port,
            log_level="error",
            access_log=False,
        )
        uv_server = uvicorn.Server(uv_cfg)
        uv_server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
        server = uv_server
        server_task = asyncio.create_task(uv_server.serve(sockets=[sock]))

        # Wait for uvicorn to finish startup before spawning the external agent.
        startup_deadline = time.monotonic() + 10.0
        while not uv_server.started:
            if server_task.done():
                exc = server_task.exception()
                raise RuntimeError(f"Arena HTTP server failed to start: {exc}")
            if time.monotonic() > startup_deadline:
                raise RuntimeError("Arena HTTP server startup timed out")
            await asyncio.sleep(0.02)

        base_url = f"http://127.0.0.1:{port}"
        mcp_url = f"{base_url}/mcp"

        # Launch the external agent (callable / builtin / external command).
        decision_callable: Callable[[dict[str, Any]], Any] | None = None
        if callable(agent):
            decision_callable = agent
            resolved_label = resolved_label or getattr(agent, "__name__", "python-callable")
        elif isinstance(agent, str) and agent.strip().startswith("builtin:"):
            policy_name = agent.strip().split(":", 1)[1]
            decision_callable = _builtin_policy(policy_name)
            resolved_label = resolved_label or f"builtin:{policy_name}"
        elif isinstance(agent, str) and agent.strip():
            cmd_str = agent.strip()
            resolved_label = resolved_label or Path(shlex.split(cmd_str)[0]).name
            if "node" in cmd_str or "typescript" in cmd_str or ".ts" in cmd_str or ".mjs" in cmd_str:
                connector_kind = "typescript" if norm_transport == "rest" else "independent_mcp"
            env = dict(os.environ)
            env.update(
                {
                    "MANYWORLD_BASE_URL": base_url,
                    "MANYWORLD_MCP_URL": mcp_url,
                    "MANYWORLD_AGENT_TOKEN": token,
                    "MANYWORLD_SCENARIO": scenario.slug,
                    "MANYWORLD_TICKS": str(scenario.ticks),
                    "MANYWORLD_TRANSPORT": norm_transport,
                }
            )
            argv = shlex.split(cmd_str)
            if argv and argv[0] in {"python", "python3"}:
                argv[0] = sys.executable
            proc = subprocess.Popen(
                argv,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=(os.name == "posix"),
            )
            stdout_drainer = _BoundedStreamDrainer(proc.stdout)
            stderr_drainer = _BoundedStreamDrainer(proc.stderr)
        else:
            raise ValueError("agent must be a callable, 'builtin:<policy>', or a shell command")

        if decision_callable is not None:
            def _run_sdk_worker() -> None:
                try:
                    if norm_transport == "mcp":
                        with McpAgentClient(mcp_url, token, timeout=turn_timeout_seconds + 5.0) as client:
                            client.initialize()
                            runner = AgentRunner(
                                client,
                                wait_seconds=min(15.0, turn_timeout_seconds),
                                key_prefix=f"arena-{scenario.slug[:12]}",
                                confirm_receipt=True,
                                receipt_poll_interval=0.05,
                                receipt_timeout_seconds=turn_timeout_seconds,
                            )
                            summary = runner.run(decision_callable, max_turns=scenario.ticks)
                            worker_evidence.update(summary.connector_evidence())
                    else:
                        with AgentEconomyClient(base_url, token, timeout=turn_timeout_seconds + 5.0) as client:
                            runner = AgentRunner(
                                client,
                                wait_seconds=min(15.0, turn_timeout_seconds),
                                key_prefix=f"arena-{scenario.slug[:12]}",
                                confirm_receipt=True,
                                receipt_poll_interval=0.05,
                                receipt_timeout_seconds=turn_timeout_seconds,
                            )
                            summary = runner.run(decision_callable, max_turns=scenario.ticks)
                            worker_evidence.update(summary.connector_evidence())
                except BaseException as exc:
                    worker_error.append(exc)
                finally:
                    worker_finished.set()

            worker_thread = threading.Thread(target=_run_sdk_worker, daemon=True)
            worker_thread.start()

        def _agent_done() -> bool:
            if worker_thread is not None:
                return worker_finished.is_set()
            if proc is not None:
                return proc.poll() is not None
            return True

        # Drive all benchmark ticks in lockstep with the external agent.
        for _ in range(scenario.ticks):
            target_tick = world.store.tick + 1
            await _wait_for_submission_or_exit(
                world,
                connection_id=connection_id,
                actor_id=actor_id,
                target_tick=target_tick,
                timeout_seconds=turn_timeout_seconds,
                agent_done=_agent_done,
            )
            await world.step()

        world.store.commit()

        # Drain external agent cleanly before tearing down the HTTP server.
        if worker_thread is not None:
            await asyncio.to_thread(worker_thread.join, max(10.0, turn_timeout_seconds + 2.0))
            if worker_error:
                raise worker_error[0]
        if proc is not None:
            active_proc = proc
            try:
                await asyncio.to_thread(lambda: active_proc.wait(timeout=10.0))
            except subprocess.TimeoutExpired:
                _terminate_process_group(active_proc, force=False)
                try:
                    await asyncio.to_thread(lambda: active_proc.wait(timeout=5.0))
                except subprocess.TimeoutExpired:
                    _terminate_process_group(active_proc, force=True)
                    await asyncio.to_thread(lambda: active_proc.wait(timeout=5.0))
            stdout_text = await asyncio.to_thread(
                lambda: stdout_drainer.join_text(timeout=5.0) if stdout_drainer is not None else ""
            )
            stderr_text = await asyncio.to_thread(
                lambda: stderr_drainer.join_text(timeout=5.0) if stderr_drainer is not None else ""
            )
            if proc.returncode not in (0, None):
                raise RuntimeError(
                    f"External agent exited with code {proc.returncode}: {stderr_text.strip()}"
                )
            parsed = _parse_last_json_object(stdout_text)
            if parsed:
                worker_evidence.update(parsed)

        if server is not None:
            server.should_exit = True
        if server_task is not None:
            try:
                await asyncio.wait_for(server_task, timeout=5.0)
            except asyncio.TimeoutError:
                server_task.cancel()

        scorecard = score_run(
            world.store,
            scenario_slug=scenario.slug,
            actor_id=actor_id,
            connection_id=connection_id,
            ticks_requested=scenario.ticks,
        )
        world.close()
        world = None  # type: ignore[assignment]

        bundle_path: Path | None = None
        bundle_sha256: str | None = None
        verification: ArenaVerificationResult | None = None
        if output_bundle is not None:
            bundle_path, manifest = export_world_bundle(
                db_path,
                output_bundle,
                scenario=scenario,
                actor_id=actor_id,
                connection_id=connection_id,
                connector=connector_kind,
                agent_label=resolved_label or "external-agent",
                connector_evidence=worker_evidence,
                overwrite=overwrite,
            )
            bundle_sha256 = str(manifest["bundle_sha256"])
            if verify:
                verification = await asyncio.to_thread(
                    verify_world_bundle, bundle_path, verify_replay_execution=True
                )

        return ArenaRunResult(
            scenario=scenario,
            actor_id=actor_id,
            connection_id=connection_id,
            connector=connector_kind,
            agent_label=resolved_label or "external-agent",
            scorecard=scorecard,
            bundle_path=bundle_path,
            bundle_sha256=bundle_sha256,
            verification=verification,
            connector_evidence=worker_evidence,
        )
    finally:
        if proc is not None and proc.poll() is None:
            _terminate_process_group(proc, force=False)
            try:
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                _terminate_process_group(proc, force=True)
                proc.wait(timeout=2.0)
        if stdout_drainer is not None:
            stdout_drainer.join_text(timeout=2.0)
        if stderr_drainer is not None:
            stderr_drainer.join_text(timeout=2.0)
        if server is not None:
            server.should_exit = True
        if server_task is not None and not server_task.done():
            server_task.cancel()
            try:
                await server_task
            except BaseException:
                pass
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        if world is not None:
            world.close()
        if temp_ctx is not None:
            temp_ctx.cleanup()


def run_arena(
    scenario: str | Path | ScenarioSpec,
    *,
    agent: str | Callable[[dict[str, Any]], Any] = "builtin:conservative",
    transport: str = "rest",
    ticks: int | None = None,
    seed: int | None = None,
    output_bundle: str | Path | None = None,
    verify: bool = False,
    overwrite: bool = False,
    turn_timeout_seconds: float = 20.0,
    agent_label: str | None = None,
) -> ArenaRunResult:
    """Run one Manyworld Arena scenario end-to-end and optionally export & verify its `.world` bundle."""
    spec = (
        scenario
        if isinstance(scenario, ScenarioSpec)
        else load_scenario(scenario, ticks_override=ticks, seed_override=seed)
    )
    return asyncio.run(
        _run_arena_async(
            spec,
            agent=agent,
            transport=transport,
            output_bundle=output_bundle,
            verify=verify,
            overwrite=overwrite,
            turn_timeout_seconds=turn_timeout_seconds,
            agent_label=agent_label,
        )
    )
