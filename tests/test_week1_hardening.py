"""Regression tests for Week 1 security, persistence, and hosted blockers."""
from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from engine.ledger import Leg
from engine.payloads import MAGIC
from engine.schema import SCHEMA_VERSION
from engine.store import ReadOnlyReplaySnapshot, Store
from hosted.app import create_hosted_app
from hosted.artifacts import SnapshotError, _verify_sqlite_database
from hosted.config import HostedRuntimeConfig, create_supervisor, load_hosted_config
from hosted.supervisor import HostedRunSupervisor
from llm.decision_budget import open_run_budget
from llm.decisions import DECISIONS_CONTRACT
from llm.gateway import Gateway
from run import open_run
from run_config import load_config
from server.app import create_app
from server.request_limits import (
    LoginRateLimitMiddleware,
    OAuthRegistrationLimitMiddleware,
    client_ip_from_scope,
    parse_trusted_proxies,
)
from tests.test_hosted_app import (
    ADMIN_ID,
    EXTERNAL_AGENT_ID,
    FakeAuth,
    FakeCatalog,
    FakeSupervisor,
    NOW,
    RUN_A,
    RUN_CONNECTION_ID,
    TENANT_A,
    csrf_headers,
    login,
)


def _tiny_config(tmp_path: Path, *, semantics: int = 20) -> dict:
    cfg = load_config("runs/v2.yaml")
    cfg["engine_semantics_version"] = semantics
    cfg["population"]["size"] = 6
    cfg["checkpoint_dir"] = str(tmp_path / "checkpoints")
    cfg["report_dir"] = str(tmp_path / "reports")
    return cfg


def test_trusted_proxy_ip_extraction_ignores_untrusted_and_unwraps_caddy():
    trusted = parse_trusted_proxies("172.16.0.0/12,127.0.0.1/32")

    # Without trusted proxies configured, X-Forwarded-For is never trusted.
    untrusted_scope = {
        "client": ("172.18.0.5", 44321),
        "headers": [(b"x-forwarded-for", b"203.0.113.10")],
    }
    assert client_ip_from_scope(untrusted_scope, ()) == "172.18.0.5"

    # Direct internet peer outside trusted_proxies cannot spoof X-Forwarded-For.
    spoof_scope = {
        "client": ("198.51.100.77", 44321),
        "headers": [(b"x-forwarded-for", b"203.0.113.10")],
    }
    assert client_ip_from_scope(spoof_scope, trusted) == "198.51.100.77"

    # Caddy peer inside trusted_proxies uses rightmost untrusted hop, ignoring spoofed left hop.
    caddy_scope = {
        "client": ("172.18.0.5", 44321),
        "headers": [(b"x-forwarded-for", b"1.2.3.4, 203.0.113.42, 172.18.0.2")],
    }
    assert client_ip_from_scope(caddy_scope, trusted) == "203.0.113.42"

    # Malformed forwarded hop falls back safely to socket peer.
    bad_scope = {
        "client": ("172.18.0.5", 44321),
        "headers": [(b"x-forwarded-for", b"not-an-ip")],
    }
    assert client_ip_from_scope(bad_scope, trusted) == "172.18.0.5"


def test_login_rate_limiter_separates_clients_behind_trusted_proxy():
    now = [0.0]
    accepted: list[str] = []

    async def next_app(scope, _receive, _send):
        accepted.append(scope["path"])

    limiter = LoginRateLimitMiddleware(
        next_app,
        global_limit=10,
        client_limit=2,
        window_seconds=60,
        clock=lambda: now[0],
        trusted_proxies=("172.16.0.0/12",),
    )

    async def send_login(forwarded_ip: str):
        messages: list[dict] = []

        async def receive():
            return {"type": "http.request", "body": b""}

        async def send(msg):
            messages.append(msg)

        await limiter(
            {
                "type": "http",
                "method": "POST",
                "path": "/auth/login",
                "client": ("172.18.0.9", 50000),
                "headers": [(b"x-forwarded-for", forwarded_ip.encode("ascii"))],
            },
            receive,
            send,
        )
        return messages

    # Attacker exhausts their own per-client bucket (2 attempts).
    assert asyncio.run(send_login("203.0.113.1")) == []
    assert asyncio.run(send_login("203.0.113.1")) == []
    assert asyncio.run(send_login("203.0.113.1"))[0]["status"] == 429

    # Different user behind the same Caddy bridge IP is NOT locked out.
    assert asyncio.run(send_login("203.0.113.2")) == []
    assert len(accepted) == 3


def test_hosted_oauth_authorize_requires_registered_client_and_public_base_url():
    catalog = FakeCatalog()
    auth = FakeAuth(catalog)
    supervisor = FakeSupervisor(catalog)
    app = create_hosted_app(
        catalog=catalog,
        auth=auth,
        supervisor=supervisor,
        clock=lambda: NOW,
        public_base_url="https://manyworld.example",
    )
    with TestClient(app, base_url="https://evil.spoofed.host") as client:
        # Metadata uses configured public_base_url, ignoring spoofed Host header.
        meta = client.get("/.well-known/oauth-authorization-server")
        assert meta.status_code == 200
        assert meta.json()["issuer"] == "https://manyworld.example"
        assert meta.json()["authorization_endpoint"] == "https://manyworld.example/oauth/authorize"

        res_meta = client.get("/.well-known/oauth-protected-resource/mcp")
        assert res_meta.status_code == 200
        assert res_meta.json()["resource"] == "https://manyworld.example/mcp"

        login(client)

        # POST /oauth/authorize rejects unregistered client_id.
        unregistered = client.post(
            "/oauth/authorize",
            json={
                "tenant_id": str(TENANT_A),
                "connection_id": str(EXTERNAL_AGENT_ID),
                "client_id": "ae_client_unregistered_12345678",
                "redirect_uri": "https://attacker.example/steal",
                "code_challenge": "A" * 43,
                "scope": "world.read",
            },
            headers=csrf_headers(client),
        )
        assert unregistered.status_code == 400
        assert unregistered.json()["detail"]["code"] == "invalid_client"

        # Register a legitimate client, then test mismatched vs matching redirect_uri.
        reg = client.post(
            "/oauth/register",
            json={
                "client_name": "Trusted Client",
                "redirect_uris": ["https://client.example/cb"],
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "token_endpoint_auth_method": "none",
            },
        )
        assert reg.status_code == 201
        client_id = reg.json()["client_id"]

        wrong_redirect = client.post(
            "/oauth/authorize",
            json={
                "tenant_id": str(TENANT_A),
                "connection_id": str(EXTERNAL_AGENT_ID),
                "client_id": client_id,
                "redirect_uri": "https://evil.example/cb",
                "code_challenge": "A" * 43,
                "scope": "world.read",
            },
            headers=csrf_headers(client),
        )
        assert wrong_redirect.status_code == 400
        assert wrong_redirect.json()["detail"]["code"] == "invalid_client"

        valid = client.post(
            "/oauth/authorize",
            json={
                "tenant_id": str(TENANT_A),
                "connection_id": str(EXTERNAL_AGENT_ID),
                "client_id": client_id,
                "redirect_uri": "https://client.example/cb",
                "code_challenge": "A" * 43,
                "scope": "world.read",
            },
            headers=csrf_headers(client),
        )
        assert valid.status_code == 200
        assert valid.json()["code"] == "hosted-oauth-code"


def test_list_external_agents_does_not_cold_load_stopped_runs():
    catalog = FakeCatalog()
    auth = FakeAuth(catalog)
    supervisor = FakeSupervisor(catalog)
    load_flags: list[bool] = []
    original_get_handle = supervisor.get_handle

    def spy_get_handle(tenant_id, run_id, *, load=True):
        load_flags.append(bool(load))
        if not load:
            return None
        return original_get_handle(tenant_id, run_id, load=load)

    supervisor.get_handle = spy_get_handle
    app = create_hosted_app(
        catalog=catalog, auth=auth, supervisor=supervisor, clock=lambda: NOW,
    )
    with TestClient(app, base_url="https://testserver") as client:
        login(client)
        resp = client.get(f"/api/v2/tenants/{TENANT_A}/agent-connections")
        assert resp.status_code == 200
        assert len(resp.json()["connections"]) == 1
        assert load_flags == [False]


def test_proxy_external_protocol_verifies_pat_before_loading_run():
    catalog = FakeCatalog()
    auth = FakeAuth(catalog)
    supervisor = FakeSupervisor(catalog)
    checked: list[str] = []
    booted: list[UUID] = []

    def check_pat(tenant_id, agent_id, *, token_hash):
        checked.append(token_hash)
        return False

    original_get_handle = supervisor.get_handle

    def spy_get_handle(tenant_id, run_id, *, load=True):
        booted.append(run_id)
        return original_get_handle(tenant_id, run_id, load=load)

    catalog.lookup_external_agent_by_id = lambda cid: catalog.external_agents.get(cid)
    catalog.has_active_external_personal_credential = check_pat
    supervisor.get_handle = spy_get_handle
    app = create_hosted_app(
        catalog=catalog,
        auth=auth,
        supervisor=supervisor,
        clock=lambda: NOW,
        public_base_url="https://manyworld.example",
    )
    with TestClient(app, base_url="https://testserver") as client:
        resp = client.get(
            "/api/v2/agent/me",
            headers={"Authorization": f"Bearer ae_pat_{EXTERNAL_AGENT_ID}.forged-secret"},
        )
        assert resp.status_code == 401
        assert len(checked) == 1
        assert booted == []
        assert 'resource_metadata="https://manyworld.example/.well-known/oauth-protected-resource/mcp"' in resp.headers["www-authenticate"]

        # Valid PAT against a stopped run passes load=False instead of cold-booting.
        load_calls: list[bool] = []
        catalog.has_active_external_personal_credential = lambda *_a, **_kw: True
        catalog.runs[(TENANT_A, RUN_A)] = SimpleNamespace(
            **{**vars(catalog.runs[(TENANT_A, RUN_A)]), "status": "stopped"}
        )

        def record_load(tenant_id, run_id, *, load=True):
            load_calls.append(bool(load))
            return None

        supervisor.get_handle = record_load
        stopped_resp = client.get(
            "/api/v2/agent/me",
            headers={"Authorization": f"Bearer ae_pat_{EXTERNAL_AGENT_ID}.valid-secret"},
        )
        assert stopped_resp.status_code == 404
        assert load_calls == [False]


def test_compressed_llm_payloads_do_not_break_typed_budget_or_gateway(tmp_path: Path):
    db_path = tmp_path / "compressed.db"
    store = Store(str(db_path))
    store.compress_payloads = True
    try:
        store.init_run_meta("comp-run", 7, {"seed": 7})
        # > 1 KiB repetitive JSON ensures zlib compression produces a BLOB with MAGIC header.
        request_body = json.dumps({
            "contract": DECISIONS_CONTRACT,
            "padding": "economic-context-" * 120,
        })
        response_body = json.dumps({
            "text": json.dumps({"model": "vendor/model-a", "choice": "c1"}),
            "padding": "response-detail-" * 120,
        })
        call_id = store.insert(
            "llm_calls",
            tick=1,
            agent_id=1,
            role="citizen",
            provider="openrouter",
            model="vendor/model-a",
            purpose="decision",
            cache_key="ck-compressed-1",
            request_json=request_body,
            response_json=response_body,
            in_tokens=100,
            out_tokens=20,
            cached=0,
            cost_usd=0.001,
            latency_ms=10,
            created_at="2026-11-24T00:00:00+00:00",
        )
        raw_conn = sqlite3.connect(str(db_path))
        try:
            raw_val = raw_conn.execute(
                "SELECT request_json FROM llm_calls WHERE id=?", (call_id,)
            ).fetchone()[0]
            assert isinstance(raw_val, bytes) and raw_val.startswith(MAGIC)
        finally:
            raw_conn.close()

        # open_run_budget must detect the compressed typed call and refuse a fresh allowance
        # instead of crashing with sqlite3.OperationalError: malformed JSON.
        cfg = {
            "budget": {"cap_usd": 5.0},
            "llm": {
                "decision_policy": {
                    "primary": {"provider": "openrouter", "model": "vendor/model-a"},
                },
            },
        }
        pricing = {"vendor/model-a": {"in": 1.0, "out": 2.0}}
        with pytest.raises(Exception, match="original typed budget ledger is missing"):
            open_run_budget(store, cfg, pricing)

        # Verify ix_llm_agent_id index exists on llm_calls.
        indexes = {
            row[1]
            for row in store.conn.execute("PRAGMA index_list(llm_calls)").fetchall()
        }
        assert "ix_llm_agent_id" in indexes
    finally:
        store.close()


def test_ledger_post_rolls_back_atomically_outside_tick_savepoints(tmp_path: Path):
    from engine.ledger import Ledger

    store = Store(str(tmp_path / "ledger.db"))
    try:
        store.init_run_meta("ledger-run", 1, {"seed": 1})
        ledger = Ledger(store)
        a1 = ledger.create_account("agent", 1, "checking", opening_cents=10_000)
        a2 = ledger.create_account("agent", 2, "checking", opening_cents=0)
        assert ledger.reconcile()[0] is True

        # Install a trigger that aborts on the second ledger_entries insert inside a transfer.
        store.execute(
            f"CREATE TRIGGER trg_fail_second_leg BEFORE INSERT ON ledger_entries "
            f"WHEN NEW.account_id = {int(a2)} BEGIN SELECT RAISE(ABORT, 'injected leg failure'); END;"
        )
        with pytest.raises(sqlite3.IntegrityError, match="injected leg failure"):
            ledger.transfer(1, a1, a2, 4_000)

        # Both accounts and reconciliation must remain completely untouched.
        assert ledger.balance(a1) == 10_000
        assert ledger.balance(a2) == 0
        ok, diag = ledger.reconcile()
        assert ok is True, diag
    finally:
        store.close()


def test_events_table_remains_append_only_during_semantics20_actions(tmp_path: Path):
    store, world, _ = open_run(_tiny_config(tmp_path, semantics=20), None, None, data_dir=tmp_path)
    try:
        # Install a strict SQLite trigger that aborts any UPDATE on events.
        store.execute(
            "CREATE TRIGGER trg_events_strictly_append_only BEFORE UPDATE ON events "
            "BEGIN SELECT RAISE(ABORT, 'events table is append-only'); END;"
        )
        actor_id = int(store.scalar("SELECT id FROM agents WHERE alive=1 ORDER BY id LIMIT 1"))
        result = world.runtime.executor.execute_action(
            1, actor_id, {"type": "do_nothing"}, phase="EXECUTION",
        )
        assert result["ok"] is True

        # Verify event_phase_override rewrites default NIGHT_CLOSE phase at INSERT time.
        with store.event_phase_override("EXECUTION"):
            ev_id = store.log_event(1, "test_estate_receipt", {"k": 1}, phase="NIGHT_CLOSE")
            ev_explicit = store.log_event(1, "test_other", {"k": 2}, phase="MARKET")
        assert store.scalar("SELECT phase FROM events WHERE id=?", (ev_id,)) == "EXECUTION"
        assert store.scalar("SELECT phase FROM events WHERE id=?", (ev_explicit,)) == "MARKET"
    finally:
        store.close()


def test_server_historical_entity_honesty_god_action_observatory_and_reports_csp(tmp_path: Path):
    cfg = _tiny_config(tmp_path, semantics=20)
    store, world, _ = open_run(cfg, None, None, data_dir=tmp_path)
    try:
        asyncio.run(world.step())
        assert store.tick == 1
        actor_id = int(store.scalar("SELECT id FROM agents WHERE alive=1 ORDER BY id LIMIT 1"))
        report_file = Path(cfg["report_dir"]) / "sample.html"
        report_file.parent.mkdir(parents=True, exist_ok=True)
        report_file.write_text("<html><body><script>alert(1)</script></body></html>", encoding="utf-8")

        with TestClient(create_app(world)) as client:
            # Live entity query succeeds.
            live_resp = client.get(f"/api/v2/entities/agent/{actor_id}?tick=live")
            assert live_resp.status_code == 200
            assert live_resp.json()["data"]["id"] == actor_id

            # Historical tick query on mutable agent table fails honestly instead of stamping live data as tick 0.
            hist_resp = client.get(f"/api/v2/entities/agent/{actor_id}?tick=0")
            assert hist_resp.status_code == 409

            # /observatory serves the SPA shell instead of 404 when server/static exists.
            obs_resp = client.get("/observatory")
            assert obs_resp.status_code == 200

            # /reports enforces sandbox CSP.
            rep_resp = client.get("/reports/sample.html")
            assert rep_resp.status_code == 200
            assert rep_resp.headers.get("content-security-policy") == "sandbox"
            assert rep_resp.headers.get("x-content-type-options") == "nosniff"

            # God action reconciles and succeeds cleanly.
            god_resp = client.post(
                "/api/v2/god/action",
                json={
                    "actor_id": actor_id,
                    "expected_tick": 1,
                    "action": {"type": "do_nothing"},
                    "rationale_summary": "hardening test",
                },
            )
            assert god_resp.status_code == 200
            assert god_resp.json()["result"] == {"ok": True}
    finally:
        store.close()


def test_litestream_schema_verification_allows_upgraded_schema_and_rejects_downgrade(tmp_path: Path):
    db_path = tmp_path / "upgraded.db"
    store = Store(str(db_path))
    store.init_run_meta("upg-run", 1, {"seed": 1})
    store.close()

    # Exact verification rejects mismatch, while allow_migrated accepts SCHEMA_VERSION >= recorded.
    with pytest.raises(SnapshotError, match="does not match expected"):
        _verify_sqlite_database(db_path, SCHEMA_VERSION - 1, allow_migrated=False)
    assert _verify_sqlite_database(db_path, SCHEMA_VERSION - 1, allow_migrated=True) == SCHEMA_VERSION
    # Downgrade / future expected version is still rejected.
    with pytest.raises(SnapshotError, match="outside allowed range"):
        _verify_sqlite_database(db_path, SCHEMA_VERSION + 1, allow_migrated=True)


def test_supervisor_generates_unique_instance_ids_by_default(tmp_path: Path):
    from hosted.artifacts import FilesystemArtifactStore
    from tests.test_hosted_supervisor import FakeCatalog as SupCatalog, tiny_profile

    sup_a = HostedRunSupervisor(
        SupCatalog(),
        FilesystemArtifactStore(tmp_path / "a"),
        work_root=tmp_path / "runs-a",
        profiles={"tiny": tiny_profile()},
    )
    sup_b = HostedRunSupervisor(
        SupCatalog(),
        FilesystemArtifactStore(tmp_path / "b"),
        work_root=tmp_path / "runs-b",
        profiles={"tiny": tiny_profile()},
    )
    assert sup_a.instance_id != sup_b.instance_id
    assert sup_a.instance_id.startswith("hosted-supervisor-")


def test_replay_snapshot_honors_agent_economy_temp_dir(tmp_path: Path, monkeypatch):
    source_path = tmp_path / "source.db"
    store = Store(str(source_path))
    store.init_run_meta("tmp-run", 1, {"seed": 1})
    store.close()

    custom_tmp = tmp_path / "volume-tmp"
    monkeypatch.setenv("AGENT_ECONOMY_TEMP_DIR", str(custom_tmp))
    with ReadOnlyReplaySnapshot(str(source_path)) as snap:
        assert snap.path is not None
        assert snap.path.parent == custom_tmp
        assert snap.path.is_file()


def test_run_cli_refuses_non_loopback_host_without_explicit_opt_in(tmp_path: Path, monkeypatch):
    import sys
    import run as run_module

    cfg = tmp_path / "tiny.yaml"
    base = load_config("runs/base.yaml")
    base["population"]["size"] = 4
    base["checkpoint_dir"] = str(tmp_path / "checkpoints")
    base["report_dir"] = str(tmp_path / "reports")
    import yaml
    cfg.write_text(yaml.safe_dump(base), encoding="utf-8")

    monkeypatch.setattr(run_module, "DATA_DIR", tmp_path / "runs")
    monkeypatch.setattr(sys, "argv", ["run.py", "--config", str(cfg), "--host", "0.0.0.0"])
    with pytest.raises(SystemExit) as exc:
        run_module.main()
    assert exc.value.code == 2


def test_oauth_registration_prunes_expired_clients_before_enforcing_cap():
    from hosted.catalog import HostedCatalog
    from tests.test_hosted_catalog import CatalogConnection, Connections, Cursor

    row = {
        "client_id": "ae_client_0123456789abcdef",
        "client_name": "PruneCheck",
        "redirect_uris": ["https://client.example/cb"],
        "grant_types": ["authorization_code"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
    }
    conn = CatalogConnection([Cursor(), Cursor(one={"total": 0}), Cursor(one=row)])
    catalog = HostedCatalog("postgresql://example", connect=Connections(conn))
    created = catalog.register_external_oauth_client(
        client_name="PruneCheck",
        redirect_uris=["https://client.example/cb"],
        grant_types=["authorization_code"],
        response_types=["code"],
    )
    assert created["client_id"] == row["client_id"]
    prune_sql, prune_params = conn.calls[1]
    assert "DELETE FROM external_oauth_clients" in prune_sql
    assert prune_params == (int(catalog.oauth_client_ttl.total_seconds()),)

