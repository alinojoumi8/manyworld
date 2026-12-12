"""Week 3 (Option A) tests: process-isolated SQLite workers and event-driven turns."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import signal
import time
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from hosted.app import create_hosted_app
from hosted.artifacts import FilesystemArtifactStore
from hosted.config import HostedRuntimeConfig, load_hosted_config
from hosted.supervisor import HostedRunSupervisor
from hosted.worker import WORKER_TOKEN_HEADER, sanitized_worker_env
from tests.test_hosted_app import (
    ADMIN_ID,
    FakeAuth,
    FakeCatalog as AppFakeCatalog,
    NOW,
    TENANT_A,
    TENANT_B,
    csrf_headers,
    login,
)
from tests.test_hosted_supervisor import FakeCatalog as SupervisorFakeCatalog, tiny_external_profile, tiny_profile


class UnifiedCatalog(SupervisorFakeCatalog):
    """Combine HostedRunSupervisor + HostedApp catalog protocols in memory."""

    def __init__(self) -> None:
        super().__init__()
        self._app = AppFakeCatalog()
        self.external_agents_by_id: dict[UUID, Any] = {}
        self.external_credentials: dict[UUID, set[str]] = {}
        self.oauth_clients: dict[str, dict[str, Any]] = {}

    def ready(self) -> bool:
        return True

    def get_membership(self, tenant_id: UUID, user_id: UUID):
        return self._app.get_membership(tenant_id, user_id)

    def list_members(self, tenant_id: UUID):
        return self._app.list_members(tenant_id)

    def create_invitation(self, *args, **kwargs):
        return self._app.create_invitation(*args, **kwargs)

    def lookup_invitation_by_hash(self, token_hash: str):
        return self._app.lookup_invitation_by_hash(token_hash)

    def consume_invitation(self, *args, **kwargs):
        return self._app.consume_invitation(*args, **kwargs)

    def list_external_agents(self, tenant_id: UUID, *, owner_user_id=None, limit: int = 200):
        return tuple(
            rec for rec in self.external_agents_by_id.values()
            if rec.tenant_id == UUID(str(tenant_id))
            and (owner_user_id is None or rec.owner_user_id == UUID(str(owner_user_id)))
        )[:limit]

    def get_external_agent(self, tenant_id: UUID, external_agent_id: UUID, *, owner_user_id=None):
        rec = self.external_agents_by_id.get(UUID(str(external_agent_id)))
        if rec is None or rec.tenant_id != UUID(str(tenant_id)):
            return None
        if owner_user_id is not None and rec.owner_user_id != UUID(str(owner_user_id)):
            return None
        return rec

    def lookup_external_agent_by_id(self, external_agent_id: UUID):
        return self.external_agents_by_id.get(UUID(str(external_agent_id)))

    def create_external_agent_with_credential(self, tenant_id: UUID, **kwargs: Any):
        rec = SimpleNamespace(
            id=kwargs["external_agent_id"],
            tenant_id=UUID(str(tenant_id)),
            owner_user_id=UUID(str(kwargs["owner_user_id"])),
            run_id=UUID(str(kwargs["run_id"])),
            run_connection_id=UUID(str(kwargs["run_connection_id"])),
            external_agent_id=kwargs["external_agent_id"],
            display_name=kwargs["display_name"],
            biography=kwargs["biography"],
            preferred_occupation=kwargs["preferred_occupation"],
            tier=kwargs["tier"],
            scopes=tuple(kwargs["scopes"]),
            status="active" if kwargs["tier"] == "observer" else "pending_actor",
            actor_id=None,
            last_seen_at=None,
            lease_expires_at=None,
            created_at=NOW,
        )
        self.external_agents_by_id[rec.id] = rec
        self.external_agents.append(rec)
        self.external_credentials.setdefault(rec.id, set()).add(kwargs["token_hash"])
        return rec, SimpleNamespace(token_hash=kwargs["token_hash"])

    def has_active_external_personal_credential(self, tenant_id: UUID, external_agent_id: UUID, *, token_hash: str) -> bool:
        rec = self.get_external_agent(tenant_id, external_agent_id)
        if rec is None or rec.status in {"revoked", "suspended"}:
            return False
        return token_hash in self.external_credentials.get(rec.id, set())

    def set_external_agent_status(self, tenant_id: UUID, external_agent_id: UUID, *, owner_user_id, status: str, admin: bool = False):
        rec = self.get_external_agent(tenant_id, external_agent_id)
        if rec is None:
            return None
        rec.status = status
        return rec

    def revoke_external_credentials(self, tenant_id: UUID, external_agent_id: UUID, *, owner_user_id, admin: bool = False):
        self.external_credentials[UUID(str(external_agent_id))] = set()

    def replace_external_personal_credential(self, tenant_id: UUID, external_agent_id: UUID, **kwargs: Any):
        self.external_credentials[UUID(str(external_agent_id))] = {kwargs["token_hash"]}
        return SimpleNamespace(token_hash=kwargs["token_hash"])

    def register_external_oauth_client(self, **kwargs: Any):
        return self._app.register_external_oauth_client(**kwargs)

    def get_external_oauth_client(self, client_id: str):
        return self._app.get_external_oauth_client(client_id)


def test_sanitized_worker_env_strips_control_plane_secrets() -> None:
    env = sanitized_worker_env({
        "PATH": "/usr/bin",
        "LC_ALL": "C.UTF-8",
        "PYTHONUNBUFFERED": "1",
        "AGENT_ECONOMY_TEMP_DIR": "/var/lib/agent-economy/tmp",
        "AGENT_ECONOMY_HOSTED_DATABASE_PASSWORD": "secret-db-password",
        "AGENT_ECONOMY_NEW_POSTGRES_PASSWORD": "new-pg-secret",
        "AGENT_ECONOMY_S3_ENDPOINT_URL": "http://minio:9000",
        "POSTGRES_PASSWORD": "pg-secret",
        "APP_DATABASE_PASSWORD": "app-secret",
        "SUPERVISOR_DATABASE_PASSWORD": "sup-secret",
        "AWS_SECRET_ACCESS_KEY": "aws-secret",
        "S3_SECRET_ACCESS_KEY": "s3-secret",
        "MINIO_ROOT_PASSWORD": "minio-secret",
        "AE_BACKUP_SFTP_HOST": "backup.internal",
        "DATABASE_URL": "postgresql://postgres:pw@db/ae",
        "DEEPSEEK_API_KEY": "ds-secret",
        "OPENAI_API_KEY": "oa-secret",
        "ANTHROPIC_API_KEY": "an-secret",
        "GEMINI_API_KEY": "gm-secret",
        "UNRELATED_HOST_VAR": "drop-me",
    })
    assert env["PATH"] == "/usr/bin"
    assert env["LC_ALL"] == "C.UTF-8"
    assert env["PYTHONUNBUFFERED"] == "1"
    assert env["AGENT_ECONOMY_TEMP_DIR"] == "/var/lib/agent-economy/tmp"
    for forbidden in (
        "AGENT_ECONOMY_HOSTED_DATABASE_PASSWORD",
        "AGENT_ECONOMY_NEW_POSTGRES_PASSWORD",
        "AGENT_ECONOMY_S3_ENDPOINT_URL",
        "POSTGRES_PASSWORD",
        "APP_DATABASE_PASSWORD",
        "SUPERVISOR_DATABASE_PASSWORD",
        "AWS_SECRET_ACCESS_KEY",
        "S3_SECRET_ACCESS_KEY",
        "MINIO_ROOT_PASSWORD",
        "AE_BACKUP_SFTP_HOST",
        "DATABASE_URL",
        "DEEPSEEK_API_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "UNRELATED_HOST_VAR",
    ):
        assert forbidden not in env

    opted_in = sanitized_worker_env(
        {
            "PATH": "/usr/bin",
            "DEEPSEEK_API_KEY": "ds-explicit",
            "CUSTOM_ALLOW": "ok",
            "POSTGRES_PASSWORD": "never",
            "AGENT_ECONOMY_HOSTED_SECRET": "never",
        },
        extra_allowed_keys=("CUSTOM_ALLOW", "DEEPSEEK_API_KEY", "POSTGRES_PASSWORD", "AGENT_ECONOMY_HOSTED_SECRET"),
    )
    assert opted_in["CUSTOM_ALLOW"] == "ok"
    assert opted_in["DEEPSEEK_API_KEY"] == "ds-explicit"
    assert "POSTGRES_PASSWORD" not in opted_in
    assert "AGENT_ECONOMY_HOSTED_SECRET" not in opted_in


def test_hosted_config_accepts_worker_mode_and_production_profiles_enable_process(tmp_path: Path) -> None:
    repo = Path(__file__).resolve().parents[1]
    env = {
        "AGENT_ECONOMY_PUBLIC_BASE_URL": "https://manyworld.example",
        "AGENT_ECONOMY_HOSTED_DATABASE_URL": "postgresql://agent_economy_app@postgres:5432/agent_economy",
        "AGENT_ECONOMY_HOSTED_DATABASE_PASSWORD": "app-password",
        "AGENT_ECONOMY_HOSTED_SUPERVISOR_DATABASE_URL": "postgresql://agent_economy_supervisor@postgres:5432/agent_economy",
        "AGENT_ECONOMY_HOSTED_SUPERVISOR_DATABASE_PASSWORD": "sup-password",
        "AGENT_ECONOMY_S3_ENDPOINT_URL": "http://minio:9000",
        "AWS_ACCESS_KEY_ID": "key",
        "AWS_SECRET_ACCESS_KEY": "secret",
    }
    docker_cfg = load_hosted_config(repo / "config" / "hosted.docker.yaml", environ=env)
    hostinger_cfg = load_hosted_config(repo / "config" / "hosted.hostinger.yaml", environ=env)
    assert docker_cfg.runtime.worker_mode == "process"
    assert hostinger_cfg.runtime.worker_mode == "process"
    assert hostinger_cfg.redacted()["runtime"]["worker_mode"] == "process"

    with pytest.raises(ValueError, match="worker_mode"):
        HostedRuntimeConfig(
            run_directory=tmp_path / "runs",
            snapshot_directory=tmp_path / "snaps",
            worker_mode="invalid",
        )


def test_process_workers_isolate_tenants_reject_unauthenticated_port_probes_and_contain_crashes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("POSTGRES_PASSWORD", "control-plane-only-secret")
    catalog = UnifiedCatalog()
    auth = FakeAuth(catalog)
    supervisor = HostedRunSupervisor(
        catalog,
        FilesystemArtifactStore(tmp_path / "artifacts"),
        work_root=tmp_path / "work",
        profiles={"tiny": tiny_profile()},
        worker_mode="process",
        snapshot_interval_ticks=1,
        lease_ttl_seconds=15,
    )
    app = create_hosted_app(
        catalog=catalog,
        auth=auth,
        supervisor=supervisor,
        clock=lambda: NOW,
        public_base_url="https://hosted.example",
    )

    try:
        with TestClient(app, base_url="https://hosted.example") as client:
            # Create run A for Tenant A and run B for Tenant B.
            login(client, tenant_id=TENANT_A)
            headers_a = csrf_headers(client)
            created_a = client.post(
                f"/api/v2/tenants/{TENANT_A}/runs",
                json={"profile_slug": "tiny", "display_name": "Worker Run A"},
                headers=headers_a,
            )
            assert created_a.status_code == 201, created_a.text
            run_a_id = created_a.json()["run_id"]

            login(client, tenant_id=TENANT_B)
            headers_b = csrf_headers(client)
            created_b = client.post(
                f"/api/v2/tenants/{TENANT_B}/runs",
                json={"profile_slug": "tiny", "display_name": "Worker Run B"},
                headers=headers_b,
            )
            assert created_b.status_code == 201, created_b.text
            run_b_id = created_b.json()["run_id"]

            handle_a = supervisor._handles[run_a_id]
            handle_b = supervisor._handles[run_b_id]
            assert handle_a.world is None
            assert handle_b.world is None
            assert handle_a.worker is not None and handle_b.worker is not None
            pid_a = handle_a.worker_pid
            pid_b = handle_b.worker_pid
            assert pid_a is not None and pid_b is not None
            assert len({os.getpid(), pid_a, pid_b}) == 3

            # Verify child /proc/<pid>/environ never inherited control-plane secrets.
            proc_env_path = Path(f"/proc/{pid_a}/environ")
            if proc_env_path.is_file():
                child_env = proc_env_path.read_bytes()
                assert b"POSTGRES_PASSWORD=" not in child_env
                assert b"control-plane-only-secret" not in child_env

            # Direct local port probes without the worker token fail closed (403).
            unauth_status = httpx.get(f"http://127.0.0.1:{handle_a.worker.port}/api/run/status", timeout=5.0)
            assert unauth_status.status_code == 403
            wrong_token = httpx.get(
                f"http://127.0.0.1:{handle_a.worker.port}/_worker/status",
                headers={WORKER_TOKEN_HEADER: "wrong-token"},
                timeout=5.0,
            )
            assert wrong_token.status_code == 403

            # Control step + world proxy + snapshot work across the process boundary.
            login(client, tenant_id=TENANT_A)
            headers_a = csrf_headers(client)
            stepped = client.post(
                f"/api/v2/tenants/{TENANT_A}/runs/{run_a_id}/control",
                json={"action": "step"},
                headers=headers_a,
            )
            assert stepped.status_code == 200, stepped.text
            assert stepped.json()["tick"] == 1

            proxied = client.get(f"/api/v2/tenants/{TENANT_A}/runs/{run_a_id}/world/run/status")
            assert proxied.status_code == 200
            assert proxied.json()["tick"] == 1

            snap = client.post(
                f"/api/v2/tenants/{TENANT_A}/runs/{run_a_id}/control",
                json={"action": "snapshot"},
                headers=headers_a,
            )
            assert snap.status_code == 200, snap.text

            # Hosted WebSocket receives run_status and live tick broadcast from worker B.
            from hosted.security import SESSION_COOKIE_NAME

            login(client, tenant_id=TENANT_B)
            headers_b = csrf_headers(client)
            session_b = client.cookies.get(SESSION_COOKIE_NAME)
            assert session_b
            with client.websocket_connect(
                f"wss://hosted.example/api/v2/tenants/{TENANT_B}/runs/{run_b_id}/ws",
                headers={
                    "Origin": "https://hosted.example",
                    "Cookie": f"{SESSION_COOKIE_NAME}={session_b}",
                },
            ) as ws:
                first = ws.receive_json()
                assert first["type"] == "run_status"
                assert first["tick"] == 0

                step_b = client.post(
                    f"/api/v2/tenants/{TENANT_B}/runs/{run_b_id}/control",
                    json={"action": "step"},
                    headers=headers_b,
                )
                assert step_b.status_code == 200
                received_types = []
                for _ in range(4):
                    msg = ws.receive_json()
                    received_types.append(msg.get("type"))
                    if msg.get("type") == "tick" and msg.get("tick") == 1:
                        break
                assert "tick" in received_types

            # Crash containment: SIGKILL worker A; worker B stays healthy and A recovers cleanly.
            os.kill(pid_a, signal.SIGKILL)
            deadline = time.monotonic() + 5.0
            while handle_a.worker.process.poll() is None and time.monotonic() < deadline:
                time.sleep(0.05)

            # Tenant B is completely unaffected by Tenant A's worker crash.
            status_b = client.get(f"/api/v2/tenants/{TENANT_B}/runs/{run_b_id}/world/run/status")
            assert status_b.status_code == 200
            assert status_b.json()["tick"] == 1
            assert supervisor._handles[run_b_id].worker_pid == pid_b

            # Tenant A lazily respawns a fresh worker PID on next request and resumes at tick 1.
            login(client, tenant_id=TENANT_A)
            recovered_a = client.get(f"/api/v2/tenants/{TENANT_A}/runs/{run_a_id}/world/run/status")
            assert recovered_a.status_code == 200, recovered_a.text
            assert recovered_a.json()["tick"] == 1
            new_pid_a = supervisor._handles[run_a_id].worker_pid
            assert new_pid_a is not None and new_pid_a != pid_a and new_pid_a != pid_b

            # Read-only World OS projection route proxies cleanly through the worker.
            world_map = client.get(
                f"/api/v2/tenants/{TENANT_A}/runs/{run_a_id}/world/v2/world-map?layers=regions,agents&population=all"
            )
            assert world_map.status_code == 200, world_map.text
            assert world_map.json()["projection"] == "world.map"

            # Hosted privacy lockdown: operator truth and agent-scoped reads fail closed (403).
            for forbidden_query in (
                "v2/communications/threads?truth=true",
                "v2/communications/threads?agent_id=1",
                "v2/communications/threads?disclosure_case_id=1",
                "v2/causal/event/1?truth=true",
                "v2/causal/event/1?agent_id=1",
            ):
                blocked = client.get(f"/api/v2/tenants/{TENANT_A}/runs/{run_a_id}/world/{forbidden_query}")
                assert blocked.status_code == 403, f"{forbidden_query}: {blocked.status_code} {blocked.text}"

            # Prometheus /metrics exposes live worker count, spawn modes, and unexpected exit count.
            metrics_resp = client.get("/metrics")
            assert metrics_resp.status_code == 200
            metrics_text = metrics_resp.text
            assert "agent_economy_hosted_active_workers 2.0" in metrics_text
            assert 'agent_economy_hosted_worker_spawns_total{mode="create"} 2.0' in metrics_text
            assert 'agent_economy_hosted_worker_spawns_total{mode="respawn"} 1.0' in metrics_text
            assert "agent_economy_hosted_worker_unexpected_exits_total 1.0" in metrics_text
    finally:
        asyncio.run(supervisor.shutdown())


def test_process_worker_external_agent_rpcs_and_protocol_proxy(tmp_path: Path) -> None:
    catalog = UnifiedCatalog()
    auth = FakeAuth(catalog)
    supervisor = HostedRunSupervisor(
        catalog,
        FilesystemArtifactStore(tmp_path / "artifacts"),
        work_root=tmp_path / "work",
        profiles={"ext": tiny_external_profile()},
        worker_mode="process",
        snapshot_interval_ticks=1,
    )
    app = create_hosted_app(
        catalog=catalog,
        auth=auth,
        supervisor=supervisor,
        clock=lambda: NOW,
        public_base_url="https://hosted.example",
    )

    try:
        with TestClient(app, base_url="https://hosted.example") as client:
            login(client, tenant_id=TENANT_A)
            headers = csrf_headers(client)
            run_resp = client.post(
                f"/api/v2/tenants/{TENANT_A}/runs",
                json={"profile_slug": "ext", "display_name": "External Worker Run"},
                headers=headers,
            )
            assert run_resp.status_code == 201, run_resp.text
            run_id = run_resp.json()["run_id"]

            conn_resp = client.post(
                f"/api/v2/tenants/{TENANT_A}/agent-connections",
                json={
                    "run_id": run_id,
                    "display_name": "Observer Bot",
                    "tier": "observer",
                    "scopes": ["world.read", "commons.read"],
                },
                headers=headers,
            )
            assert conn_resp.status_code == 201, conn_resp.text
            conn_id = conn_resp.json()["connection"]["id"]
            pat = conn_resp.json()["credential"]["token"]

            # List connections enriches from isolated worker via RPC.
            listed = client.get(f"/api/v2/tenants/{TENANT_A}/agent-connections")
            assert listed.status_code == 200
            assert any(item["id"] == conn_id for item in listed.json()["connections"])

            # External REST protocol proxies across the process boundary using the PAT.
            ext_turn = client.get(
                "/api/v2/agent/turn",
                headers={"Authorization": f"Bearer {pat}"},
            )
            assert ext_turn.status_code == 200, ext_turn.text
            assert ext_turn.json()["completed_tick"] == 0

            # Rotate credential via worker RPC; old PAT is rejected, new PAT succeeds.
            rotated = client.post(
                f"/api/v2/tenants/{TENANT_A}/agent-connections/{conn_id}/credentials",
                json={"action": "rotate"},
                headers=headers,
            )
            assert rotated.status_code == 200, rotated.text
            new_pat = rotated.json()["token"]
            assert new_pat != pat

            old_rejected = client.get(
                "/api/v2/agent/me",
                headers={"Authorization": f"Bearer {pat}"},
            )
            assert old_rejected.status_code == 401
            new_ok = client.get(
                "/api/v2/agent/me",
                headers={"Authorization": f"Bearer {new_pat}"},
            )
            assert new_ok.status_code == 200

            # Revoke connection via worker RPC.
            revoked = client.patch(
                f"/api/v2/tenants/{TENANT_A}/agent-connections/{conn_id}",
                json={"status": "revoked"},
                headers=headers,
            )
            assert revoked.status_code == 200
            assert revoked.json()["status"] == "revoked"
    finally:
        asyncio.run(supervisor.shutdown())


def test_external_turn_wait_wakes_immediately_on_submission_without_polling(tmp_path: Path) -> None:
    from run import open_run

    cfg = tiny_external_profile()
    cfg["external_gateway"]["decision_seconds"] = 30
    cfg["external_gateway"]["lease_seconds"] = 60
    store, world, _ = open_run(cfg, None, None, data_dir=tmp_path)
    try:
        ext = world.runtime.external
        created = ext.create_connection(
            tenant_id=str(TENANT_A),
            owner_id=str(ADMIN_ID),
            display_name="Fast Agent",
            tier="actor",
            scopes=["world.read", "world.act", "commons.read", "commons.write"],
        )
        token = created["credential"]["token"]
        # Advance one tick so the scheduled actor arrives.
        asyncio.run(world.step())
        auth = ext.authenticate(token)
        assert auth["actor_id"] is not None
        turn = ext.turn(auth)
        target_tick = int(turn["target_tick"])

        async def run_wakeup_check() -> float:
            wait_task = asyncio.create_task(ext.collect_online_turns(target_tick))
            await asyncio.sleep(0.03)
            assert not wait_task.done()
            t0 = time.monotonic()
            ext.submit_action(
                auth,
                {
                    "target_tick": target_tick,
                    "observed_projection_hash": turn["projection_hash"],
                    "idempotency_key": "wake-fast-1",
                    "action": {"type": "do_nothing"},
                },
            )
            await asyncio.wait_for(wait_task, timeout=1.0)
            return time.monotonic() - t0

        elapsed = asyncio.run(run_wakeup_check())
        # Old 4 Hz polling averaged 125ms and could take 250ms+; event wakeup is sub-100ms.
        assert elapsed < 0.12, f"turn wait took too long to wake: {elapsed:.3f}s"
    finally:
        world.close()


def test_lease_loss_terminates_isolated_worker_process(tmp_path: Path) -> None:
    catalog = UnifiedCatalog()
    supervisor = HostedRunSupervisor(
        catalog,
        FilesystemArtifactStore(tmp_path / "artifacts"),
        work_root=tmp_path / "work",
        profiles={"tiny": tiny_profile()},
        worker_mode="process",
        lease_ttl_seconds=5,
    )

    async def exercise() -> None:
        handle = await supervisor.create_run(TENANT_A, ADMIN_ID, "tiny", "Lease Loss Run")
        assert handle.worker is not None
        pid = handle.worker.pid
        # Simulate lease loss directly via supervisor boundary.
        supervisor._mark_lease_lost(handle)
        rc = await asyncio.wait_for(handle.worker.wait_exit(), timeout=5.0)
        assert rc is not None
        assert handle.lease_lost is True
        stats = supervisor.worker_metrics_snapshot()
        assert stats["lease_fences"] == 1
        assert stats["active_workers"] == 0
        await supervisor.close_run(handle)
        assert pid > 0

    asyncio.run(exercise())


def test_multi_run_dispatcher_process_mode_routes_and_enforces_tenant_isolation(tmp_path: Path) -> None:
    from hosted.dispatcher import HostedPrincipal, MultiRunDispatcher

    catalog = UnifiedCatalog()
    supervisor = HostedRunSupervisor(
        catalog,
        FilesystemArtifactStore(tmp_path / "artifacts"),
        work_root=tmp_path / "work",
        profiles={"tiny": tiny_profile()},
        worker_mode="process",
        snapshot_interval_ticks=1,
    )
    run_id = asyncio.run(supervisor.create_run(TENANT_A, ADMIN_ID, "tiny", "Dispatched Run")).public_run_id

    def auth_scope(scope: dict) -> HostedPrincipal | None:
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", ())}
        role = headers.get("x-test-role", "admin")
        tenant = headers.get("x-test-tenant")
        if not tenant:
            return None
        return HostedPrincipal(tenant_id=tenant, user_id=str(ADMIN_ID), role=role)

    dispatcher = MultiRunDispatcher(supervisor, auth_scope)
    try:
        with TestClient(dispatcher) as client:
            ok = client.get(
                f"/api/runs/{run_id}/api/run/status",
                headers={"x-test-tenant": str(TENANT_A), "x-test-role": "admin"},
            )
            assert ok.status_code == 200, ok.text
            assert ok.json()["tick"] == 0

            # Cross-tenant access fails closed with 404.
            cross = client.get(
                f"/api/runs/{run_id}/api/run/status",
                headers={"x-test-tenant": str(TENANT_B), "x-test-role": "admin"},
            )
            assert cross.status_code == 404

            # Observer role cannot mutate run controls.
            obs_step = client.post(
                f"/api/runs/{run_id}/api/run/step",
                headers={"x-test-tenant": str(TENANT_A), "x-test-role": "observer"},
            )
            assert obs_step.status_code == 403

            # Admin can step across the process boundary.
            stepped = client.post(
                f"/api/runs/{run_id}/api/run/step",
                headers={"x-test-tenant": str(TENANT_A), "x-test-role": "admin"},
            )
            assert stepped.status_code == 200, stepped.text
            assert stepped.json()["tick"] == 1
    finally:
        asyncio.run(supervisor.shutdown())


def test_store_rlock_prevents_concurrent_savepoint_and_external_rpc_races(tmp_path: Path) -> None:
    import threading
    from engine.store import Store

    store = Store(str(tmp_path / "concurrent.db"))
    store.init_run_meta("run-concurrent", 1, {"seed": 1})
    errors: list[BaseException] = []
    try:
        def writer(worker_id: int) -> None:
            try:
                for i in range(40):
                    with store.savepoint(f"sp_{worker_id}_{i}"):
                        store.log_event(i, "concurrent_probe", {"worker": worker_id, "i": i})
                        if i % 5 == 0:
                            store.query("SELECT id, tick, kind FROM events ORDER BY id DESC LIMIT 5")
                    store.commit()
            except BaseException as exc:  # pragma: no cover - regression assertion
                errors.append(exc)

        threads = [threading.Thread(target=writer, args=(idx,)) for idx in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert not errors, f"concurrent Store savepoints raised: {errors!r}"
        assert store._savepoint_depth == 0
        assert store.scalar("SELECT COUNT(*) FROM events WHERE kind='concurrent_probe'") == 160
    finally:
        store.close()


def test_worker_external_rpc_concurrent_with_step_does_not_corrupt_sqlite(tmp_path: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor

    catalog = UnifiedCatalog()
    auth = FakeAuth(catalog)
    supervisor = HostedRunSupervisor(
        catalog,
        FilesystemArtifactStore(tmp_path / "artifacts"),
        work_root=tmp_path / "work",
        profiles={"ext": tiny_external_profile()},
        worker_mode="process",
        snapshot_interval_ticks=1,
    )
    app = create_hosted_app(
        catalog=catalog,
        auth=auth,
        supervisor=supervisor,
        clock=lambda: NOW,
        public_base_url="https://hosted.example",
    )
    try:
        with TestClient(app, base_url="https://hosted.example") as client:
            login(client, tenant_id=TENANT_A)
            headers = csrf_headers(client)
            run_resp = client.post(
                f"/api/v2/tenants/{TENANT_A}/runs",
                json={"profile_slug": "ext", "display_name": "Concurrent Worker Run"},
                headers=headers,
            )
            assert run_resp.status_code == 201, run_resp.text
            run_id = run_resp.json()["run_id"]
            def create_conn(idx: int) -> int:
                resp = client.post(
                    f"/api/v2/tenants/{TENANT_A}/agent-connections",
                    json={
                        "run_id": run_id,
                        "display_name": f"Concurrent Bot {idx}",
                        "tier": "observer",
                        "scopes": ["world.read"],
                    },
                    headers=headers,
                )
                return resp.status_code

            def step_world() -> int:
                resp = client.post(
                    f"/api/v2/tenants/{TENANT_A}/runs/{run_id}/control",
                    json={"action": "step"},
                    headers=headers,
                )
                return resp.status_code

            with ThreadPoolExecutor(max_workers=4) as pool:
                futures = [pool.submit(step_world)] + [pool.submit(create_conn, i) for i in range(4)]
                statuses = [f.result() for f in futures]
            assert statuses[0] == 200
            assert all(code == 201 for code in statuses[1:]), statuses
    finally:
        asyncio.run(supervisor.shutdown())


def test_worker_spawn_cancellation_reaps_orphan_process(tmp_path: Path, monkeypatch) -> None:
    from collections import deque
    import subprocess
    import sys
    import threading
    from hosted import worker_client as wc

    spawned_procs: list[subprocess.Popen[bytes]] = []
    started = threading.Event()
    allow_return = threading.Event()

    def _slow_spawn_returning_live_proc(
        payload: bytes,
        *,
        repo_root: str,
        env: dict[str, str],
        timeout_seconds: float,
        cancel_event: threading.Event | None = None,
        process_holder: dict[str, Any] | None = None,
    ):
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        spawned_procs.append(proc)
        started.set()
        # Simulate handshake finishing right as cancellation arrives (ignoring cancel_event).
        allow_return.wait(timeout=5.0)
        return proc, {"ready": True, "port": 1, "world_run_id": "orphan-test"}, deque()

    monkeypatch.setattr(wc, "_spawn_and_handshake", _slow_spawn_returning_live_proc)

    async def _run_cancel() -> None:
        task = asyncio.create_task(
            wc.WorkerProcessClient.spawn(
                mode="create",
                config=tiny_profile(),
                data_dir=tmp_path / "cancel-work",
            )
        )
        await asyncio.to_thread(started.wait, 5.0)
        task.cancel()
        await asyncio.sleep(0.05)
        allow_return.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        # Assert inside the running loop (before asyncio.run shuts down its executor)
        # that the orphan subprocess was terminated and reaped before CancelledError propagated.
        assert len(spawned_procs) == 1
        assert spawned_procs[0].poll() is not None

    try:
        asyncio.run(_run_cancel())
    finally:
        for p in spawned_procs:
            if p.poll() is None:
                p.kill()
                p.wait(timeout=5.0)
