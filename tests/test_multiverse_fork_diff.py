"""Tests for Phase 2A Multiverse forking, branch diffing, privacy, and replay integrity."""
from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from communications.delivery import CommunicationDelivery
from engine.actions import ActionExecutor
from engine.store import Store
from run import open_run
from server.v2_api import install_v2_routes
from tests.test_hosted_supervisor import tiny_profile
from world.multiverse import fork_branch, list_run_family


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(65536):
            h.update(chunk)
    return h.hexdigest()


def _build_local_run(tmp_path: Path, *, ticks: int = 5, checkpoint_every: int = 2):
    cfg = tiny_profile()
    cfg["engine_semantics_version"] = 8
    cfg["checkpoint_every"] = checkpoint_every
    cfg["checkpoint_dir"] = str(tmp_path / "checkpoints")
    cfg["communications"] = {
        "autonomous_scripted_enabled": True,
        "autonomous_cadence_ticks": 1,
        "unseal_lag_ticks": 5,
    }
    store, world, _ = open_run(cfg, None, None, data_dir=tmp_path / "data")
    for _ in range(ticks):
        asyncio.run(world.step())
    world.status = "paused"
    store.set_meta(status="paused")
    store.commit()
    return store, world


def _make_app(world, *, hosted_safe: bool = False, running: bool = False, csrf_token: str = "test-csrf"):
    world.config["operator_workspace"] = {
        "path": str(Path(world.store.path).parent / "operator-workspace.db"),
        "csrf_token": csrf_token,
    }
    controller = SimpleNamespace(
        hosted_safe=hosted_safe,
        is_running=lambda: running,
        _control_lock=asyncio.Lock(),
    )
    app = FastAPI()
    install_v2_routes(app, world, controller)
    return app


def test_fork_preserves_parent_db_and_diverges_deterministically(tmp_path: Path) -> None:
    store, world = _build_local_run(tmp_path, ticks=4, checkpoint_every=2)
    parent_path = Path(store.path)
    parent_run_id = str(store.get_meta()["run_id"])

    # Also drop an unrelated run DB in the same data_dir to verify family isolation.
    other_cfg = tiny_profile()
    other_cfg["seed"] = 999
    other_cfg["checkpoint_every"] = 0
    other_store, other_world, _ = open_run(other_cfg, None, None, data_dir=parent_path.parent)
    unrelated_run_id = str(other_store.get_meta()["run_id"])
    other_world.close()

    try:
        # Flush WAL before taking hash snapshot so parent file bytes are stable.
        store.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        before_hash = _sha256(parent_path)

        # Fork from historical checkpoint tick 2 and inject a dramatic policy_rate shock at tick 3.
        result = fork_branch(
            store,
            fork_tick=2,
            label="Hawkish +450bps hike",
            advance_ticks=2,
            interventions=[{
                "kind": "policy_rate",
                "tick": 3,
                "params": {"rate_bps": 950},
                "label": "Emergency rate hike",
            }],
        )
        assert result["parent_run_id"] == parent_run_id
        assert result["fork_tick"] == 2
        assert result["tick"] == 4
        assert result["label"] == "Hawkish +450bps hike"

        # Parent database must be byte-for-byte untouched.
        assert _sha256(parent_path) == before_hash

        # Lineage family includes root + child, never the unrelated run.
        family = list_run_family(store)
        family_ids = {b["run_id"] for b in family["branches"]}
        assert family_ids == {parent_run_id, result["run_id"]}
        assert unrelated_run_id not in family_ids

        # Child database reconciles cleanly and records parent_run_id / fork_tick.
        child_store = Store(result["db_path"], read_only=True)
        try:
            child_meta = child_store.get_meta()
            assert child_meta["parent_run_id"] == parent_run_id
            assert int(child_meta["fork_tick"]) == 2
            assert int(child_meta["tick"]) == 4
            assert child_store.metric_latest("policy_rate") == 950.0
        finally:
            child_store.close()
    finally:
        world.close()


def test_multiverse_api_fork_diff_overlay_privacy_and_security(tmp_path: Path) -> None:
    store, world = _build_local_run(tmp_path, ticks=4, checkpoint_every=2)
    parent_path = Path(store.path)
    parent_run_id = str(store.get_meta()["run_id"])

    # Create an unrelated DB to test cross-family rejection.
    other_cfg = tiny_profile()
    other_cfg["seed"] = 777
    other_cfg["checkpoint_every"] = 0
    other_store, other_world, _ = open_run(other_cfg, None, None, data_dir=parent_path.parent)
    unrelated_run_id = str(other_store.get_meta()["run_id"])
    other_world.close()

    csrf = "mv-csrf-secret"
    app = _make_app(world, hosted_safe=False, running=False, csrf_token=csrf)
    try:
        with TestClient(app) as client:
            # 1. Initial branch family has only base run.
            fam0 = client.get("/api/v2/branches")
            assert fam0.status_code == 200, fam0.text
            assert fam0.json()["projection"] == "multiverse.branches"
            assert fam0.json()["data"]["family_count"] == 1
            assert 2 in fam0.json()["data"]["branches"][0]["available_checkpoints"]

            # 2. Missing CSRF token is rejected with 403.
            no_csrf = client.post(
                "/api/v2/operator/branches/fork",
                json={"fork_tick": 2, "advance_ticks": 2},
            )
            assert no_csrf.status_code == 403

            # 3. Unsafe policy overrides (NaN, llm.pricing, unknown sections, bad intervention shapes) return 422.
            for bad_body in (
                {
                    "fork_tick": 2,
                    "advance_ticks": 1,
                    "policy_overrides": {"central_bank": {"checkpoint_dir": "/tmp/evil"}},
                },
                {
                    "fork_tick": 2,
                    "advance_ticks": 1,
                    "policy_overrides": {"storage": {"root": "/tmp"}},
                },
                {
                    "fork_tick": 2,
                    "advance_ticks": 1,
                    "policy_overrides": {"llm": {"pricing": {"fast": 0.0}}},
                },
                {
                    "fork_tick": 2,
                    "advance_ticks": 1,
                    "policy_overrides": {"central_bank": {"taylor_inflation_weight": float("nan")}},
                },
                {
                    "fork_tick": 2,
                    "advance_ticks": 1,
                    "interventions": [{"kind": "policy_rate", "trigger_params": 5}],
                },
                {
                    "fork_tick": 2,
                    "advance_ticks": 1,
                    "interventions": [{"kind": "policy_rate", "tick": 3, "duration_ticks": None}],
                },
            ):
                if bad_body.get("policy_overrides", {}).get("central_bank", {}).get("taylor_inflation_weight") is not None:
                    # Send raw JSON with NaN via bytes to exercise Python json NaN parsing or FastAPI validation.
                    resp = client.post(
                        "/api/v2/operator/branches/fork",
                        headers={"X-CSRF-Token": csrf, "Content-Type": "application/json"},
                        content=b'{"fork_tick":2,"advance_ticks":1,"policy_overrides":{"central_bank":{"taylor_inflation_weight":NaN}}}',
                    )
                else:
                    resp = client.post(
                        "/api/v2/operator/branches/fork",
                        headers={"X-CSRF-Token": csrf},
                        json=bad_body,
                    )
                assert resp.status_code == 422, f"{bad_body}: {resp.status_code} {resp.text}"
            # Ensure failed attempts never polluted the branch family.
            assert client.get("/api/v2/branches").json()["data"]["family_count"] == 1

            # 4. Valid operator fork at checkpoint tick 2 with rumor + policy_rate shock.
            fork_resp = client.post(
                "/api/v2/operator/branches/fork",
                headers={"X-CSRF-Token": csrf},
                json={
                    "fork_tick": 2,
                    "label": "Bank 1 panic + rate hike",
                    "advance_ticks": 2,
                    "interventions": [
                        {
                            "kind": "policy_rate",
                            "tick": 3,
                            "params": {"rate_bps": 1100},
                            "label": "Emergency hike",
                        },
                        {
                            "kind": "rumor",
                            "tick": 3,
                            "params": {"bank_id": 1, "n_agents": 8},
                            "label": "Bank 1 insolvency rumor",
                        },
                    ],
                },
            )
            assert fork_resp.status_code == 201, fork_resp.text
            fork_body = fork_resp.json()
            branch_id = fork_body["branch"]["run_id"]
            assert "db_path" not in fork_body["branch"]
            assert fork_body["family"]["family_count"] == 2

            # Newly published fork DB starts completely standalone without -wal/-shm sidecars.
            branch_db = parent_path.parent / f"{branch_id}.db"
            assert not Path(f"{branch_db}-wal").exists()
            assert not Path(f"{branch_db}-shm").exists()

            # Inject a sealed private message directly into the branch at tick 3 (unseals at tick 8 > 4)
            # and confirm it NEVER leaks into /api/v2/branches/diff!
            sealed_secret = "MULTIVERSE-SEALED-CANARY-9042"
            b_store = Store(str(branch_db))
            try:
                import random
                from engine.core import Economy
                b_cfg = json.loads(b_store.get_meta()["config_json"])
                b_econ = Economy(b_store, b_cfg, random.Random(1), random.Random(2))
                agents = b_store.query("SELECT id FROM agents ORDER BY id LIMIT 2")
                s_id, r_id = int(agents[0]["id"]), int(agents[1]["id"])
                res = ActionExecutor(b_econ).execute_action(3, s_id, {
                    "type": "send_message",
                    "audience": {"kind": "direct", "agent_ids": [r_id]},
                    "subject": "Sealed branch note",
                    "body": sealed_secret,
                })
                assert res.get("ok") is True
                CommunicationDelivery(b_store, b_cfg).deliver_due(4)
                b_store.commit()
                b_store.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                b_store.conn.execute("PRAGMA journal_mode=DELETE")
            finally:
                b_store.close()

            # 5. Diff returns deterministic macro deltas, entity fates, 3D overlay map, and first divergence.
            diff_resp = client.get(
                "/api/v2/branches/diff",
                params={"base_run_id": parent_run_id, "branch_run_id": branch_id, "tick": "4"},
            )
            assert diff_resp.status_code == 200, diff_resp.text
            env = diff_resp.json()
            assert env["projection"] == "branch.diff"
            data = env["data"]
            assert data["fork_tick"] == 2
            assert data["compare_tick"] == 4
            assert data["comparison_mode"] == "aligned_tick"

            # Policy rate delta must reflect the 1100 bps shock vs base rate.
            cards = {c["metric"]: c for c in data["macro"]["summary_cards"]}
            assert "policy_rate" in cards
            assert cards["policy_rate"]["branch_value"] == 1100.0
            assert cards["policy_rate"]["delta"] != 0.0
            assert len(data["macro"]["series"]) >= 3

            # Entity overlay map must cover banks, firms, and agents with valid fate tags.
            overlay = data["overlay_map"]
            assert any(k.startswith("bank:") for k in overlay)
            assert any(k.startswith("firm:") for k in overlay)
            assert any(k.startswith("agent:") for k in overlay)
            assert set(overlay.values()).issubset({"improved", "distressed", "unchanged"})

            # First divergence occurs at tick 3 and carries a policy-filtered inline causal trace.
            # Sealed base communication events are redacted (no subject_id/body leak), and causal_path
            # stays None instead of pointing active-run /investigations at a branch-only event ID.
            div = data["first_divergence"]
            assert div["diverged"] is True
            assert div["tick"] == 3
            assert div["causal_source_run_id"] == branch_id
            assert div["causal_trace"] is not None
            if div["base_event"] and div["base_event"]["redacted"]:
                assert div["base_event"]["subject_id"] is None
                assert div["causal_path"] is None
            assert sealed_secret not in json.dumps(env)

            # Determinism: repeating the diff produces an identical snapshot_version.
            diff_resp2 = client.get(
                "/api/v2/branches/diff",
                params={"base_run_id": parent_run_id, "branch_run_id": branch_id, "tick": "4"},
            )
            assert diff_resp2.json()["snapshot_version"] == env["snapshot_version"]

            # 6. Path traversal, self-diff (base == branch), and unrelated-run diffing are strictly rejected.
            for bad_id in ("../evil", "a/b", parent_run_id, unrelated_run_id, "nonexistent-branch"):
                resp = client.get(
                    "/api/v2/branches/diff",
                    params={"base_run_id": parent_run_id, "branch_run_id": bad_id},
                )
                assert resp.status_code in (400, 404), f"{bad_id}: {resp.status_code}"

            # 6b. Family scan must not leave -wal/-shm sidecars on closed DBs.
            assert not Path(f"{other_store.path}-wal").exists()
            assert not Path(f"{other_store.path}-shm").exists()
            assert not Path(f"{branch_db}-wal").exists()
            assert not Path(f"{branch_db}-shm").exists()

            # 7. Privileged query params are blocked with 403.
            for q in (
                {"truth": "true"},
                {"agent_id": "1"},
                {"disclosure_case_id": "1"},
            ):
                r1 = client.get("/api/v2/branches", params=q)
                assert r1.status_code == 403
                r2 = client.get(
                    "/api/v2/branches/diff",
                    params={"base_run_id": parent_run_id, "branch_run_id": branch_id, **q},
                )
                assert r2.status_code == 403
    finally:
        app.state.operator_workspace.close()
        world.close()


def test_multiverse_hosted_safe_and_running_guards(tmp_path: Path) -> None:
    store, world = _build_local_run(tmp_path, ticks=3, checkpoint_every=0)
    try:
        # Hosted-safe blocks operator fork mutation even with a valid CSRF token.
        hosted_app = _make_app(world, hosted_safe=True, running=False, csrf_token="tok")
        try:
            with TestClient(hosted_app) as client:
                assert client.get("/api/v2/branches").status_code == 200
                blocked = client.post(
                    "/api/v2/operator/branches/fork",
                    headers={"X-CSRF-Token": "tok"},
                    json={"advance_ticks": 1},
                )
                assert blocked.status_code == 403
        finally:
            hosted_app.state.operator_workspace.close()

        # Running live world rejects live-tick fork with 409 Conflict.
        running_app = _make_app(world, hosted_safe=False, running=True, csrf_token="tok")
        try:
            with TestClient(running_app) as client:
                conflict = client.post(
                    "/api/v2/operator/branches/fork",
                    headers={"X-CSRF-Token": "tok"},
                    json={"advance_ticks": 1},
                )
                assert conflict.status_code == 409
        finally:
            running_app.state.operator_workspace.close()
    finally:
        world.close()


def test_multiverse_fork_at_live_tick_aligned_and_control_pair(tmp_path: Path) -> None:
    # Include '#' in path to verify escaped SQLite URIs work cleanly (Opus Minor).
    work = tmp_path / "run#1"
    store, world = _build_local_run(work, ticks=3, checkpoint_every=0)
    parent_run_id = str(store.get_meta()["run_id"])
    app = _make_app(world, hosted_safe=False, running=False, csrf_token="live-tok")
    try:
        with TestClient(app) as client:
            # Fork at live tick 3 WITH create_control=True so both control & shock advance to Day 6.
            fork_resp = client.post(
                "/api/v2/operator/branches/fork",
                headers={"X-CSRF-Token": "live-tok"},
                json={
                    "label": "Oil shock continuation",
                    "advance_ticks": 3,
                    "create_control": True,
                    "interventions": [{
                        "kind": "oil",
                        "tick": 4,
                        "params": {"multiplier": 2.2},
                        "label": "Supply crunch",
                    }],
                },
            )
            assert fork_resp.status_code == 201, fork_resp.text
            branch = fork_resp.json()["branch"]
            control = fork_resp.json()["control_branch"]
            assert branch["fork_tick"] == 3 and branch["tick"] == 6
            assert control is not None and control["fork_tick"] == 3 and control["tick"] == 6

            # Diffing paused base (Day 3) vs branch (Day 6) strictly clamps compare_tick=3 (no fake divergence!).
            paused_diff = client.get(
                "/api/v2/branches/diff",
                params={"base_run_id": parent_run_id, "branch_run_id": branch["run_id"]},
            ).json()["data"]
            assert paused_diff["comparison_mode"] == "same_boundary_only"
            assert paused_diff["compare_tick"] == 3
            assert paused_diff["branch_ahead_ticks"] == 3
            assert paused_diff["first_divergence"]["diverged"] is False

            # Diffing control (Day 6) vs shock branch (Day 6) yields exact aligned-tick divergence at Day 4!
            aligned = client.get(
                "/api/v2/branches/diff",
                params={"base_run_id": control["run_id"], "branch_run_id": branch["run_id"]},
            ).json()["data"]
            assert aligned["comparison_mode"] == "aligned_tick"
            assert aligned["compare_tick"] == 6
            assert aligned["first_divergence"]["diverged"] is True
            assert aligned["first_divergence"]["tick"] == 4

            # Grandchild fork at tick 5 off branch: LCA between root and grandchild must be tick 3, NOT 5!
            grandchild_resp = client.post(
                "/api/v2/operator/branches/fork",
                headers={"X-CSRF-Token": "live-tok"},
                json={
                    "source_run_id": branch["run_id"],
                    "label": "Grandchild follow-up",
                    "advance_ticks": 1,
                    "interventions": [{
                        "kind": "policy_rate",
                        "tick": 7,
                        "params": {"rate_bps": 1200},
                    }],
                },
            )
            assert grandchild_resp.status_code == 201, grandchild_resp.text
            grandchild = grandchild_resp.json()["branch"]
            assert grandchild["parent_run_id"] == branch["run_id"]
            assert grandchild["fork_tick"] == 6

            gc_diff = client.get(
                "/api/v2/branches/diff",
                params={"base_run_id": control["run_id"], "branch_run_id": grandchild["run_id"]},
            ).json()["data"]
            assert gc_diff["fork_tick"] == 3
            assert gc_diff["first_divergence"]["tick"] == 4
    finally:
        app.state.operator_workspace.close()
        world.close()


def test_fork_from_running_checkpoint_saved_by_world_run(tmp_path: Path) -> None:
    """World.run() writes interval checkpoints with status='running'; forking them must succeed (Major 1)."""
    cfg = tiny_profile()
    cfg["engine_semantics_version"] = 8
    cfg["checkpoint_every"] = 2
    cfg["checkpoint_dir"] = str(tmp_path / "checkpoints")
    store, world, _ = open_run(cfg, None, None, data_dir=tmp_path / "data")
    try:
        asyncio.run(world.run(max_ticks=4))
        world.status = "paused"
        store.set_meta(status="paused")
        store.commit()

        # Verify checkpoint at tick 2 indeed had status='running' when written by World.run().
        cp_path = tmp_path / "checkpoints" / f"{store.get_meta()['run_id']}_t2.db"
        assert cp_path.exists()
        cp_store = Store(str(cp_path), read_only=True)
        try:
            assert cp_store.get_meta()["status"] == "running"
        finally:
            cp_store.close()

        # Forking from tick 2 must succeed cleanly and preserve the checkpoint, applying fiscal & reserve overrides.
        res = fork_branch(
            store,
            fork_tick=2,
            label="Fork from World.run checkpoint",
            advance_ticks=2,
            interventions=[{"kind": "policy_rate", "tick": 3, "params": {"rate_bps": 875}}],
            policy_overrides={
                "central_bank": {"neutral_rate_bps": 625},
                "government": {"tax_rate_bps": 2100},
                "banks": {"reserve_requirement_bps": 1500},
            },
        )
        assert res["fork_tick"] == 2
        assert res["tick"] == 4
        assert res["paused_reason"] is None
        child_check = Store(res["db_path"], read_only=True)
        try:
            assert int(child_check.metric_latest("tax_rate_bps")) == 2100
            bank_reqs = [int(r["reserve_requirement_bps"]) for r in child_check.query("SELECT reserve_requirement_bps FROM banks")]
            assert bank_reqs and all(r == 1500 for r in bank_reqs)
        finally:
            child_check.close()

        # Explicit historical compare_tick must not leak later branch-only ticks in macro.series.
        from communications.policy import Principal
        from server.projections.branch_diff import build_branch_diff
        child_ro = Store(res["db_path"], read_only=True)
        try:
            hist = build_branch_diff(store, child_ro, Principal("ordinary-dashboard"), as_of_tick=2, fork_tick=2)
            assert all(int(pt["tick"]) <= 2 for pt in hist["macro"]["series"])
        finally:
            child_ro.close()

        # llm.default_route must resolve configured route mapping (not string) without ProviderConfigurationError.
        cfg_routes = json.loads(store.get_meta()["config_json"])
        cfg_routes.setdefault("llm", {})["routes"] = {"fast_scripted": {"provider": "scripted", "model": "scripted"}}
        store.set_meta(config_json=json.dumps(cfg_routes, sort_keys=True))
        store.commit()
        route_res = fork_branch(
            store,
            fork_tick=4,
            advance_ticks=0,
            policy_overrides={"llm": {"default_route": "fast_scripted"}},
        )
        route_store = Store(route_res["db_path"], read_only=True)
        try:
            saved_cfg = json.loads(route_store.get_meta()["config_json"])
            assert saved_cfg["llm"]["default_route"] == {"provider": "scripted", "model": "scripted"}
        finally:
            route_store.close()

        # An unknown llm.default_route must fail cleanly with MultiverseError (422) and leave no temp files.
        import pytest
        from world.multiverse import MultiverseError
        with pytest.raises(MultiverseError, match="not defined"):
            fork_branch(
                store,
                fork_tick=2,
                advance_ticks=0,
                policy_overrides={"llm": {"default_route": "nonexistent-route"}},
            )
    finally:
        world.close()
