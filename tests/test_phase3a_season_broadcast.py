"""Phase 3A (MW-49) verification: Read-only Narrative Director, Hosted Public Spectator & 14-day Rehearsal."""
from __future__ import annotations

import asyncio
from copy import deepcopy
import json
from pathlib import Path
import sqlite3
from typing import Any
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest

from engine.store import Store
from hosted.app import create_hosted_app
from hosted.artifacts import FilesystemArtifactStore
from hosted.config import HostedConfig, HostedRuntimeConfig, HostedSpectatorConfig, load_hosted_config, default_hosted_profiles
from hosted.supervisor import HostedRunSupervisor
from research.export_bundle import validate_bundle
from research.hashing import canonical_hashes
from run_config import load_config
from server.app import create_app as create_local_app
from tests.test_hosted_app import FakeAuth, NOW, TENANT_A, ADMIN_ID, csrf_headers, login
from tests.test_hosted_worker_isolation import UnifiedCatalog
from world.loop import World
from world.narrative_director import (
    DOSSIER_SCHEMA,
    SEASON_BROADCAST_SCHEMA,
    NarrativeDirector,
    _open_read_only,
    build_daily_dossier,
    build_season_broadcast,
    render_dossier_html,
)
from world.replay_verify import verify_replay

REPO_ROOT = Path(__file__).resolve().parents[1]
REHEARSAL_PROFILE = REPO_ROOT / "runs" / "agentscity-rehearsal-14d.yaml"


def _run_world_ticks(db_path: Path, config: dict[str, Any], *, seed: int, ticks: int) -> World:
    cfg = deepcopy(config)
    cfg["checkpoint_every"] = 0
    store = Store(str(db_path))
    store.init_run_meta("agentscity-rehearsal", seed, cfg)
    world = World(store, cfg)
    world.initialize()

    async def _advance() -> None:
        for _ in range(ticks):
            await world.step()

    asyncio.run(_advance())
    world.store.commit()
    return world


def test_narrative_director_is_strictly_read_only_and_replay_invariant(tmp_path: Path):
    """Acceptance #1: Narrative Director performs zero simulation-table writes and preserves bit-identical replay."""
    cfg = load_config(REHEARSAL_PROFILE)
    cfg["population"] = {"size": 16}
    source_db = tmp_path / "source.db"
    world = _run_world_ticks(source_db, cfg, seed=202631, ticks=8)
    try:
        # Collect sealed private message bodies that exist on tick 2 (before 3-tick lag unlocks them on tick 5+).
        early_private = [
            (int(r["id"]), int(r["created_tick"]), str(r["body_text"]))
            for r in world.store.query(
                "SELECT id, created_tick, body_text FROM comm_messages "
                "WHERE visibility <> 'public' AND created_tick <= 3 ORDER BY id"
            )
        ]
        assert early_private, "Expected autonomous scripted private communications in rehearsal run"

        before_changes = world.store.conn.total_changes
        before_hashes = canonical_hashes(world.store.conn)

        # Verify read-only adapter explicitly rejects writes.
        ro, _ = _open_read_only(world.store)
        with pytest.raises(PermissionError):
            ro.execute("DELETE FROM events")
        with pytest.raises(PermissionError):
            ro.commit()
        with pytest.raises(PermissionError):
            ro.query("UPDATE run_meta SET tick = 999")

        # 1. Run Narrative Director BEFORE unseal lag (tick 3) -> ZERO sealed bodies may appear.
        dossier_early = build_daily_dossier(world.store, as_of_tick=3)
        html_early = render_dossier_html(dossier_early)
        assert dossier_early["schema"] == DOSSIER_SCHEMA
        assert dossier_early["unsealing_enabled"] is True
        assert dossier_early["unseal_lag_ticks"] == 3
        assert dossier_early["sealed_private_total"] > 0
        early_json = json.dumps(dossier_early)
        for _mid, created_tick, body in early_private:
            if created_tick + 3 > 3 and len(body) >= 12:
                assert body not in early_json
                assert body not in html_early

        # 2. Run Narrative Director AFTER unseal lag (tick 8) on BOTH live Store and read-only file path.
        director_live = NarrativeDirector(world.store, season_title="Rehearsal Alpha")
        broadcast_live = director_live.season_broadcast(as_of_tick=8)
        dossier_live = broadcast_live["dossier"]
        html_live = director_live.daily_dossier_html(as_of_tick=8)

        assert broadcast_live["schema"] == SEASON_BROADCAST_SCHEMA
        assert dossier_live["run_id"] == "agentscity-rehearsal"
        assert dossier_live["tick"] == 8
        assert dossier_live["unseal_lag_ticks"] == 3
        assert dossier_live["canonical_hash"] == before_hashes["authoritative_sha256"]
        assert len(dossier_live["dossier_sha256"]) == 64
        assert dossier_live["unsealed_total"] > 0
        unsealed_stories = [
            s for s in dossier_live["stories"] if s["story_kind"] == "unsealed_message"
        ]
        assert unsealed_stories, "Expected at least one lag-unsealed backchannel story on tick 8"
        for story in unsealed_stories:
            assert story["untrusted_world_data"] is True
            assert story["citations"]["message_id"] is not None
            assert story["authority_labels"]
            assert story["message"]["body_text"]

        # Verify zero simulation writes occurred on the live connection.
        after_changes = world.store.conn.total_changes
        after_hashes = canonical_hashes(world.store.conn)
        assert after_changes == before_changes
        assert after_hashes == before_hashes

        # Verify XSS payloads in untrusted text are escaped in static HTML dossier cards.
        xss_dossier = deepcopy(dossier_live)
        xss_dossier["headline"] = 'Day 8 <script>alert("xss")</script>'
        xss_dossier["stories"][0]["message"] = {
            "message_id": 999,
            "sender_name": "<img src=x onerror=alert(1)>",
            "body_text": "<b>secret</b> <script>evil()</script>",
        }
        rendered_xss = render_dossier_html(xss_dossier)
        assert "<script>" not in rendered_xss
        assert "<img src=x" not in rendered_xss
        assert "&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;" in rendered_xss
        assert "&lt;script&gt;evil()&lt;/script&gt;" in rendered_xss
        assert html_live.startswith("<!doctype html>")
    finally:
        world.close()

    # 3. Run Narrative Director against the SQLite path directly (SQLite URI mode=ro) -> identical output!
    director_ro = NarrativeDirector(source_db, season_title="Rehearsal Alpha")
    broadcast_ro = director_ro.season_broadcast(as_of_tick=8)
    assert broadcast_ro == broadcast_live

    # 4. Exact replay verification proves zero impact on canonical replay determinism.
    replay_db = tmp_path / "replay.db"
    replay_cfg = deepcopy(cfg)
    replay_cfg["checkpoint_every"] = 0
    replay_cfg["replay_source_path"] = str(source_db.resolve())
    replay_store = Store(str(replay_db))
    replay_world = None
    try:
        replay_store.init_run_meta("agentscity-replay", 202631, replay_cfg)
        replay_world = World(replay_store, replay_cfg, replay=True)
        replay_world.initialize()

        async def _replay() -> None:
            for _ in range(8):
                await replay_world.step()

        asyncio.run(_replay())
        replay_world.store.commit()
    finally:
        if replay_world is not None:
            replay_world.close()
        else:
            replay_store.close()

    proof = verify_replay(source_db, replay_db, allow_compatibility_fallback=False)
    assert proof["exact"] is True, proof.get("differences")


def test_hosted_worker_mode_defaults_to_process_and_spectator_config_validates(tmp_path: Path):
    """Hosted config promotes worker_mode='process' as default and validates opt-in spectator settings."""
    assert HostedRuntimeConfig().worker_mode == "process"
    assert "agentscity-rehearsal-14d" in default_hosted_profiles()

    cfg_path = tmp_path / "hosted.yaml"
    tid = str(uuid4())
    rid = str(uuid4())
    cfg_path.write_text(
        f"""enabled: true
public_base_url: http://127.0.0.1:8000
database:
  dsn_env: TEST_HOSTED_DSN
artifacts:
  backend: filesystem
  root: {tmp_path / "artifacts"}
runtime:
  run_directory: {tmp_path / "runs"}
  snapshot_directory: {tmp_path / "snapshots"}
spectator:
  enabled: true
  tenant_id: "{tid}"
  run_id: "{rid}"
  season_title: "AgentsCity Rehearsal Season"
  rate_limit_per_minute: 60
  global_rate_limit_per_minute: 600
  cache_max_age_seconds: 15
  max_external_agents_per_season: 10
""",
        encoding="utf-8",
    )
    loaded = load_hosted_config(cfg_path, environ={"TEST_HOSTED_DSN": "postgresql://u@localhost/db"})
    assert isinstance(loaded, HostedConfig)
    assert loaded.runtime.worker_mode == "process"
    assert loaded.spectator.enabled is True
    assert loaded.spectator.tenant_id == tid
    assert loaded.spectator.run_id == rid
    assert loaded.spectator.max_external_agents_per_season == 10
    assert loaded.redacted()["runtime"]["worker_mode"] == "process"
    assert loaded.redacted()["spectator"]["enabled"] is True

    # Explicit opt-in to inprocess remains supported for fast unit tests.
    inproc = load_hosted_config(
        cfg_path,
        environ={"TEST_HOSTED_DSN": "postgresql://u@localhost/db", "AGENT_ECONOMY_WORKER_MODE": "inprocess"},
    )
    assert inproc.runtime.worker_mode == "inprocess"

    # Enabled spectator without tenant_id / run_id fails closed.
    with pytest.raises(ValueError, match="tenant_id and run_id"):
        HostedSpectatorConfig(enabled=True)
    with pytest.raises(ValueError, match="valid UUIDs"):
        HostedSpectatorConfig(enabled=True, tenant_id="not-a-uuid", run_id=rid)


def test_hosted_public_spectator_isolation_rate_limits_and_unsealing_privacy(tmp_path: Path):
    """Acceptance #2: Public spectator mode enforces read-only isolation, rate limits, quotas & zero sealed leakage."""
    catalog = UnifiedCatalog()
    auth = FakeAuth(catalog)

    cfg = load_config(REHEARSAL_PROFILE)
    cfg["population"] = {"size": 14}
    supervisor = HostedRunSupervisor(
        catalog,
        FilesystemArtifactStore(tmp_path / "artifacts"),
        work_root=tmp_path / "runs",
        profiles={"rehearsal": cfg},
        worker_mode="inprocess",
    )
    handle = asyncio.run(supervisor.create_run(TENANT_A, ADMIN_ID, "rehearsal", "Season 1 Rehearsal"))

    # Advance to tick 3 (private messages exist, ALL still inside 3-tick unseal lag!).
    async def _step(n: int) -> None:
        for _ in range(n):
            await handle.world.step()
        handle.world.store.commit()

    asyncio.run(_step(3))
    sealed_bodies = [
        str(r["body_text"])
        for r in handle.world.store.query(
            "SELECT body_text FROM comm_messages WHERE visibility <> 'public' AND created_tick <= 3"
        )
        if len(str(r["body_text"] or "")) >= 12
    ]
    assert sealed_bodies, "Expected sealed private messages by tick 3"

    spectator_cfg = HostedSpectatorConfig(
        enabled=True,
        tenant_id=str(TENANT_A),
        run_id=handle.public_run_id,
        season_title="AgentsCity Season 1 Rehearsal",
        rate_limit_per_minute=12,
        global_rate_limit_per_minute=40,
        cache_max_age_seconds=15,
        max_external_agents_per_season=2,
    )
    app = create_hosted_app(
        catalog=catalog,
        auth=auth,
        supervisor=supervisor,
        clock=lambda: NOW,
        public_base_url="https://hosted.example",
        spectator=spectator_cfg,
    )

    try:
        with TestClient(app, base_url="https://hosted.example") as client:
            # 1. Mode advertises spectator endpoints; zero cookies required.
            mode = client.get("/api/v2/mode")
            assert mode.status_code == 200
            assert mode.json()["spectator"]["enabled"] is True
            assert mode.json()["spectator"]["broadcast_path"] == "/api/v2/public/season"

            # 2. Cookie-free spectator GET returns cacheable broadcast with ZERO sealed message leakage!
            pub = client.get("/api/v2/public/season")
            assert pub.status_code == 200
            assert "set-cookie" not in {k.lower() for k in pub.headers}
            assert pub.headers["cache-control"].startswith("public, max-age=15")
            pub_text = pub.text
            for body in sealed_bodies:
                assert body not in pub_text
            pub_data = pub.json()["data"]
            assert pub_data["season"]["title"] == "AgentsCity Season 1 Rehearsal"
            assert pub_data["season"]["sealed_private_total"] > 0
            assert pub_data["season"]["unsealed_total"] == 0

            # 3. Static HTML dossier endpoint works cookie-free with zero sealed leakage.
            html_resp = client.get("/api/v2/public/season/dossier.html")
            assert html_resp.status_code == 200
            assert "text/html" in html_resp.headers["content-type"]
            assert html_resp.headers["cache-control"].startswith("public, max-age=15")
            for body in sealed_bodies:
                assert body not in html_resp.text

            # 4. Forbidden spectator paths & truth/agent overrides fail closed!
            assert client.get("/api/v2/public/season?truth=true").status_code == 403
            assert client.get("/api/v2/public/season/world/v2/communications/unsealing?agent_id=1").status_code == 403
            assert client.get("/api/v2/public/season/world/agents/1").status_code == 404
            assert client.get("/api/v2/public/season/world/participant").status_code == 404
            # Legacy numeric causal endpoint must NOT be exposed to anonymous spectators.
            assert client.get("/api/v2/public/season/world/v2/causal/1").status_code == 404
            assert client.post("/api/v2/public/season").status_code == 405
            assert client.post("/api/v2/public/season/world/run/step").status_code == 405

            # 5. Authenticated tenant routes remain strictly isolated without session cookie.
            assert client.get(f"/api/v2/tenants/{TENANT_A}/runs").status_code == 401
            assert (
                client.get(
                    f"/api/v2/tenants/{TENANT_A}/runs/{handle.public_run_id}/season/dossier.html"
                ).status_code
                == 401
            )
            assert client.post(
                f"/api/v2/tenants/{TENANT_A}/runs/{handle.public_run_id}/control",
                json={"action": "step"},
            ).status_code == 403

            # 6. Rate limiting triggers 429 on burst past 12 req/min for one IP.
            statuses = [client.get("/api/v2/public/season").status_code for _ in range(15)]
            assert 429 in statuses

            # 7. Per-season external-agent onboarding quota (max_external_agents_per_season=2)
            # including reactivation after revocation, plus signed-in HTML dossier download.
            login(client, tenant_id=TENANT_A)
            auth_html = client.get(
                f"/api/v2/tenants/{TENANT_A}/runs/{handle.public_run_id}/season/dossier.html?tick=2"
            )
            assert auth_html.status_code == 200
            assert "text/html" in auth_html.headers["content-type"]
            assert "no-store" in auth_html.headers["cache-control"]
            assert "Manyworld · AgentsCity Daily Unsealing Dossier" in auth_html.text
            for body in sealed_bodies:
                assert body not in auth_html.text
            headers = csrf_headers(client)
            conn_ids: list[str] = []
            for idx in range(2):
                r = client.post(
                    f"/api/v2/tenants/{TENANT_A}/agent-connections",
                    json={
                        "run_id": handle.public_run_id,
                        "display_name": f"Entrant {idx + 1}",
                        "tier": "actor",
                    },
                    headers=headers,
                )
                assert r.status_code == 201, r.text
                conn_ids.append(r.json()["connection"]["id"])
            r3 = client.post(
                f"/api/v2/tenants/{TENANT_A}/agent-connections",
                json={
                    "run_id": handle.public_run_id,
                    "display_name": "Entrant 3 Over Quota",
                    "tier": "actor",
                },
                headers=headers,
            )
            assert r3.status_code == 409
            assert r3.json()["detail"]["code"] == "season_agent_quota_reached"

            # Revoke Entrant 1, add Entrant 3 (filling quota back to 2), then ensure reactivating Entrant 1 is blocked.
            rev = client.patch(
                f"/api/v2/tenants/{TENANT_A}/agent-connections/{conn_ids[0]}",
                json={"status": "revoked"},
                headers=headers,
            )
            assert rev.status_code == 200, rev.text
            r3_ok = client.post(
                f"/api/v2/tenants/{TENANT_A}/agent-connections",
                json={
                    "run_id": handle.public_run_id,
                    "display_name": "Entrant 3 Replacement",
                    "tier": "actor",
                },
                headers=headers,
            )
            assert r3_ok.status_code == 201, r3_ok.text
            reactivate = client.patch(
                f"/api/v2/tenants/{TENANT_A}/agent-connections/{conn_ids[0]}",
                json={"status": "active"},
                headers=headers,
            )
            assert reactivate.status_code == 409
            assert reactivate.json()["detail"]["code"] == "season_agent_quota_reached"
    finally:
        asyncio.run(supervisor.shutdown())


def test_closed_14_day_rehearsal_season_with_five_external_agents_and_archive_export(tmp_path: Path):
    """Acceptance #3 (automated rehearsal drill): 14-day run with 5 external agents, unsealing dossiers & verified archive."""
    catalog = UnifiedCatalog()

    cfg = load_config(REHEARSAL_PROFILE)
    cfg["population"] = {"size": 14}
    supervisor = HostedRunSupervisor(
        catalog,
        FilesystemArtifactStore(tmp_path / "artifacts"),
        work_root=tmp_path / "runs",
        profiles={"rehearsal-14d": cfg},
        worker_mode="inprocess",
    )
    handle = asyncio.run(
        supervisor.create_run(TENANT_A, ADMIN_ID, "rehearsal-14d", "Closed 14-Day Rehearsal")
    )
    try:
        # Register 5 external agents (mixed archetypes) before tick 1 arrival.
        ext = handle.world.runtime.external
        tokens: list[tuple[str, str]] = []
        for idx, (name, occ) in enumerate(
            [
                ("Atlas Quant", "analyst"),
                ("Boreal Founder", "founder"),
                ("Cinder Trader", "trader"),
                ("Delta Policy", "analyst"),
                ("Echo Strategist", "worker"),
            ],
            start=1,
        ):
            created = ext.create_connection(
                tenant_id=str(TENANT_A),
                owner_id=f"owner-{idx}",
                display_name=name,
                biography=f"Closed rehearsal entrant #{idx}.",
                preferred_occupation=occ,
                tier="actor",
            )
            tokens.append((str(created["connection"]["id"]), str(created["credential"]["token"])))

        # Advance 14 simulated days with all 5 external agents submitting valid catalog actions each day.
        async def _run_14_days() -> None:
            # Tick 1 spawns all 5 external actors in NIGHT.
            await handle.world.step()
            for day in range(2, 15):
                for _conn_id, raw_tok in tokens:
                    auth = ext.authenticate(raw_tok)
                    turn = ext.turn(auth)
                    ext.submit_action(
                        auth,
                        {
                            "target_tick": int(turn["target_tick"]),
                            "action": {"type": "do_nothing"},
                            "observed_projection_hash": str(turn["projection_hash"]),
                            "idempotency_key": f"rehearsal-d{day}-{_conn_id[:8]}",
                            "rationale_summary": "Rehearsal hold.",
                        },
                    )
                await handle.world.step()
            handle.world.store.commit()

        asyncio.run(_run_14_days())
        assert handle.current_tick == 14

        # Verify local v2 API endpoints (/api/v2/season/broadcast and /api/v2/season/dossier) directly.
        local_app = create_local_app(handle.world)
        with TestClient(local_app) as local_client:
            b_resp = local_client.get("/api/v2/season/broadcast")
            assert b_resp.status_code == 200
            broadcast = b_resp.json()["data"]
            assert broadcast["season"]["tick"] == 14
            assert broadcast["season"]["ledger_reconciled"] is True
            assert broadcast["season"]["unsealed_total"] > 0
            assert len(broadcast["leaderboard"]) == 5
            assert all(row["audit_status"] == "verified" for row in broadcast["leaderboard"])
            assert all(row["attendance_bps"] == 10_000 for row in broadcast["leaderboard"])
            assert all(row["survival_days"] >= 13 for row in broadcast["leaderboard"])

            d_html = local_client.get("/api/v2/season/dossier?format=html")
            assert d_html.status_code == 200
            assert "Manyworld · AgentsCity Daily Unsealing Dossier" in d_html.text
            assert local_client.get("/api/v2/season/broadcast?truth=true").status_code == 403

            # Historical tick broadcast omits current-only mutable leaderboard positions & compute mix.
            hist_resp = local_client.get("/api/v2/season/broadcast?tick=5")
            assert hist_resp.status_code == 200
            hist_broadcast = hist_resp.json()["data"]
            assert hist_broadcast["season"]["tick"] == 5
            assert hist_broadcast["season"]["committed_tick"] == 14
            assert hist_broadcast["leaderboard"] == []
            assert hist_broadcast["leaderboard_scope"] == "current_only_omitted"
            assert hist_broadcast["macro_weather"]["compute_tiers"] is None

            # Future tick parameter is rejected with 409 (cannot force early unsealing).
            future_resp = local_client.get("/api/v2/season/broadcast?tick=999")
            assert future_resp.status_code == 409
            # Direct library call with future tick clamps strictly to committed tick.
            clamped = build_season_broadcast(handle.world.store, as_of_tick=999)
            assert clamped["season"]["tick"] == 14

            # CTE write attempts are rejected even via WITH prefix.
            from world.narrative_director import _assert_read_only_sql

            with pytest.raises(PermissionError):
                _assert_read_only_sql("WITH x AS (SELECT 1) UPDATE run_meta SET tick=99")
            with pytest.raises(PermissionError):
                _assert_read_only_sql("SELECT 1; DELETE FROM run_meta")

        # Export refuses in-progress partial tick (`active_tick IS NOT NULL`).
        from hosted.supervisor import HostedRunError

        handle.world.store.set_meta(active_tick=15)
        handle.world.store.commit()
        with pytest.raises(HostedRunError, match="in-progress tick"):
            asyncio.run(
                supervisor.export_season_archive(
                    handle, tmp_path / "partial-tick.world", season_title="Partial"
                )
            )
        handle.world.store.set_meta(active_tick=None)
        handle.world.store.commit()

        # Export verifiable season-end archive and validate its Parquet bundle + exact replay!
        archive_dir = tmp_path / "season-14d-archive.world"
        manifest = asyncio.run(
            supervisor.export_season_archive(
                handle, archive_dir, season_title="AgentsCity Closed 14-Day Rehearsal"
            )
        )
        assert manifest["format"] == "manyworld-season-archive-v1"
        assert manifest["tick"] == 14
        assert manifest["ledger_reconciled"] is True
        assert (archive_dir / "season-manifest.json").is_file()
        assert (archive_dir / "daily-dossier.html").is_file()
        assert (archive_dir / "broadcast.json").is_file()

        conn = sqlite3.connect(f"file:{archive_dir / 'source.db'}?mode=ro", uri=True)
        try:
            validated = validate_bundle(archive_dir / "research-bundle", database=conn)
            assert validated["bundle_sha256"] == manifest["research_bundle_sha256"]
        finally:
            conn.close()
    finally:
        asyncio.run(supervisor.shutdown())


def test_narrative_director_opens_dedicated_snapshot_on_live_store(tmp_path: Path, monkeypatch) -> None:
    cfg = load_config(REHEARSAL_PROFILE)
    cfg["population"] = {"size": 12}
    run_dir = tmp_path / "run_a"
    decoy_dir = tmp_path / "run_b"
    run_dir.mkdir()
    decoy_dir.mkdir()
    monkeypatch.chdir(run_dir)
    world = _run_world_ticks(Path("shared.db"), cfg, seed=202633, ticks=2)
    store = world.store
    try:
        committed_hash = canonical_hashes(store.conn)["authoritative_sha256"]

        # Create a different decoy database with the same relative filename in another directory
        # and chdir there to prove _open_read_only resolves SQLite's actual main DB file.
        decoy_world = _run_world_ticks(decoy_dir / "shared.db", cfg, seed=202699, ticks=1)
        decoy_world.close()
        monkeypatch.chdir(decoy_dir)

        # _open_read_only(store) must recognize SQLite's actual opened file and open a distinct connection.
        ro_store, should_close = _open_read_only(store)
        try:
            assert should_close is True
            assert ro_store.conn is not store.conn
            assert ro_store.tick == 2
        finally:
            ro_store.close()

        # Open an uncommitted writer savepoint introducing an unbalanced account balance drift.
        acct = store.query_one("SELECT id FROM accounts LIMIT 1")
        assert acct is not None
        store.conn.execute("SAVEPOINT dirty_writer_probe")
        try:
            store.conn.execute(
                "UPDATE accounts SET balance_cents = balance_cents + 999999 WHERE id = ?",
                (int(acct["id"]),),
            )
            director = NarrativeDirector(store, season_title="Live Snapshot Probe")
            broadcast = director.season_broadcast(as_of_tick=2)
            assert broadcast["season"]["ledger_reconciled"] is True
            assert broadcast["season"]["canonical_hash"] == committed_hash
            dossier = director.daily_dossier(as_of_tick=2)
            assert dossier["canonical_hash"] == committed_hash
        finally:
            store.conn.execute("ROLLBACK TO SAVEPOINT dirty_writer_probe")
            store.conn.execute("RELEASE SAVEPOINT dirty_writer_probe")
    finally:
        world.close()
