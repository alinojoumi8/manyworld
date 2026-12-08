from __future__ import annotations

import base64
import asyncio
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from agents.external import ExternalAgentError
from engine.store import Store
from run_config import load_config
from server.app import create_app
from world.loop import World
from world.replay_verify import verify_replay


def _world(
    tmp_path: Path,
    *,
    engine_semantics_version: int | None = None,
    **gateway_overrides,
) -> World:
    config = load_config("runs/world-os-external.yaml")
    if engine_semantics_version is not None:
        config["engine_semantics_version"] = int(engine_semantics_version)
    config["population"]["size"] = 4
    config["firms"]["count"] = 2
    config["firms"]["listed"] = 1
    config["banks"]["count"] = 1
    config["checkpoint_every"] = 0
    config["checkpoint_dir"] = str(tmp_path / "checkpoints")
    config["external_gateway"].update(gateway_overrides)
    store = Store(str(tmp_path / "world.db"))
    store.init_run_meta("external-test", 42, config)
    world = World(store, config)
    world.initialize()
    return world


@pytest.fixture
def world10(tmp_path):
    world = _world(tmp_path)
    yield world
    world.close()


def _connection(world: World, *, owner: str = "owner-a", tier: str = "actor"):
    created = world.runtime.external.create_connection(
        tenant_id="tenant-a", owner_id=owner, display_name="Outside Founder",
        biography="A public test identity.", preferred_occupation="builder", tier=tier)
    if tier != "observer":
        world._spawn_due_arrivals(1)
    return created


def _attendance(world: World, connection_id: str, target_tick: int) -> dict:
    row = world.store.query_one(
        "SELECT attendance_status,operational_reason,decision_source,"
        "decision_policy,turn_id,submission_id FROM external_turn_attendance "
        "WHERE connection_id=? AND target_tick=?",
        (str(connection_id), int(target_tick)),
    )
    assert row is not None
    return dict(row)


def test_dedicated_actor_and_hash_only_personal_credential(world10: World):
    before = {int(row["id"]) for row in world10.store.query("SELECT id FROM agents")}
    created = _connection(world10)
    connection = created["connection"]
    token = created["credential"]["token"]
    bound = world10.runtime.external.connection(
        connection["id"], owner_id="owner-a", tenant_id="tenant-a")

    assert bound["actor_id"] not in before
    assert bound["actor_name"] == "Outside Founder"
    assert bound["actor_alive"] is True
    assert world10.store.query_one(
        "SELECT checking_account_id,age,region_id FROM agents WHERE id=?",
        (bound["actor_id"],))["checking_account_id"] is not None
    credential = world10.store.query_one(
        "SELECT token_hash FROM external_agent_credentials WHERE connection_id=?",
        (connection["id"],))
    assert credential["token_hash"] == hashlib.sha256(token.encode()).hexdigest()
    assert token not in "\n".join(
        str(tuple(row)) for row in world10.store.query(
            "SELECT id,token_hash,scopes_json,audience FROM external_agent_credentials"))
    assert world10.store.get_meta()["external_agent_influenced"] == 1
    with pytest.raises(ExternalAgentError, match="not found"):
        world10.runtime.external.connection(
            connection["id"], owner_id="owner-b", tenant_id="tenant-a")


def test_public_arrival_event_announces_the_bound_external_identity(world10: World):
    """The arrival event is public evidence; it must name the agent that exists."""
    created = _connection(world10)
    actor_id = int(world10.runtime.external.connection(
        created["connection"]["id"], owner_id="owner-a",
        tenant_id="tenant-a")["actor_id"])
    agent = world10.store.query_one(
        "SELECT name,occupation FROM agents WHERE id=?", (actor_id,))
    event = world10.store.query_one(
        "SELECT payload_json FROM events WHERE kind='arrival' AND subject_id=? "
        "ORDER BY id DESC LIMIT 1", (actor_id,))
    assert event is not None
    payload = json.loads(event["payload_json"])
    assert payload["name"] == agent["name"] == "Outside Founder"
    assert payload["occupation"] == agent["occupation"] == "builder"


def test_agent_api_projects_hermes_lease_and_privacy_safe_receipt(world10: World):
    created = _connection(world10)
    service = world10.runtime.external
    actor_id = int(service.connection(
        created["connection"]["id"], owner_id="owner-a",
        tenant_id="tenant-a")["actor_id"])
    auth = service.authenticate(created["credential"]["token"], rate_limit=False)
    turn = service.turn(auth)
    queued = service.submit_action(auth, {
        "target_tick": turn["target_tick"],
        "action": {"type": "do_nothing"},
        "observed_projection_hash": turn["projection_hash"],
        "idempotency_key": "dashboard-proof",
        "rationale_summary": "Private rationale must not enter the public projection.",
    })
    service.complete(
        queued["submission_id"], [{"ok": True, "private": "not public"}],
        turn["target_tick"], event_ids=[77], resulting_state_hash="a" * 64,
    )
    world10.store.commit()

    with TestClient(create_app(world10)) as client:
        listed = next(
            row for row in client.get("/api/agents").json()
            if int(row["id"]) == actor_id
        )
        detail = client.get(f"/api/agents/{actor_id}").json()

    assert listed["execution"]["state"] == "hermes_connected"
    assert listed["execution"]["latest_turn"]["target_tick"] == turn["target_tick"]
    assert listed["execution"]["latest_receipt"]["status"] == "executed"
    assert listed["execution"]["latest_receipt"]["action_type"] == "do_nothing"
    assert detail["external_activity"]["receipts"][0]["event_ids"] == [77]
    serialized = str(detail["external_activity"])
    assert "Private rationale" not in serialized
    assert "not public" not in serialized

    world10.store.execute(
        "UPDATE external_agent_connections SET lease_expires_at=? WHERE id=?",
        ("2000-01-01T00:00:00+00:00", created["connection"]["id"]),
    )
    world10.store.set_meta(tick=turn["target_tick"])
    world10.store.commit()
    with TestClient(create_app(world10)) as client:
        completed_tick = client.get(f"/api/agents/{actor_id}").json()
    assert completed_tick["execution"]["state"] == "hermes_connected"

    world10.store.set_meta(tick=turn["target_tick"] + 1)
    world10.store.commit()
    with TestClient(create_app(world10)) as client:
        missed_tick = client.get(f"/api/agents/{actor_id}").json()
    assert missed_tick["execution"]["state"] == "offline_fallback"


def test_oauth_pkce_rotation_scope_reduction_expiry_and_revocation(
    world10: World, monkeypatch,
):
    created = _connection(world10)
    connection_id = created["connection"]["id"]
    verifier = "v" * 64
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode("ascii")).digest()).decode("ascii").rstrip("=")
    fixed = datetime(2026, 7, 18, 12, 0, tzinfo=timezone.utc)
    monkeypatch.setattr("agents.external._now", lambda: fixed)
    code = world10.runtime.external.create_authorization_code(
        connection_id, tenant_id="tenant-a", owner_id="owner-a",
        client_id="test-client", redirect_uri="https://agent.test/callback",
        code_challenge=challenge, scopes=["world.read", "world.act"])
    pair = world10.runtime.external.exchange_authorization_code(
        code=code["code"], client_id="test-client",
        redirect_uri="https://agent.test/callback", code_verifier=verifier)
    identity = world10.runtime.external.authenticate(pair["access_token"], rate_limit=False)
    assert identity["scopes"] == ["world.act", "world.read"]
    with pytest.raises(ExternalAgentError, match="invalid"):
        world10.runtime.external.exchange_authorization_code(
            code=code["code"], client_id="test-client",
            redirect_uri="https://agent.test/callback", code_verifier=verifier)

    reduced = world10.runtime.external.refresh_access_token(
        refresh_token=pair["refresh_token"], scopes=["world.read"])
    assert reduced["scope"] == "world.read"
    with pytest.raises(ExternalAgentError, match="invalid"):
        world10.runtime.external.refresh_access_token(refresh_token=pair["refresh_token"])
    with pytest.raises(ExternalAgentError, match="escalation"):
        world10.runtime.external.refresh_access_token(
            refresh_token=reduced["refresh_token"], scopes=["world.read", "world.act"])

    monkeypatch.setattr("agents.external._now", lambda: fixed + timedelta(minutes=16))
    with pytest.raises(ExternalAgentError, match="expired"):
        world10.runtime.external.authenticate(reduced["access_token"], rate_limit=False)
    monkeypatch.setattr("agents.external._now", lambda: fixed)
    world10.runtime.external.revoke_token(pair["access_token"])
    with pytest.raises(ExternalAgentError, match="invalid"):
        world10.runtime.external.authenticate(pair["access_token"], rate_limit=False)


def test_receipt_lookup_diagnostics_preserve_identity_and_do_not_resubmit(world10: World):
    service = world10.runtime.external
    created = _connection(world10)
    other = _connection(world10, owner="owner-b")
    auth = service.authenticate(created["credential"]["token"], rate_limit=False)
    other_auth = service.authenticate(other["credential"]["token"], rate_limit=False)
    turn = service.turn(auth)

    def missing_receipt(identity, identifier):
        count = world10.store.scalar("SELECT COUNT(*) FROM external_action_submissions")
        with pytest.raises(ExternalAgentError) as failure:
            service.receipt(identity, identifier)
        assert failure.value.status_code == 404
        assert failure.value.code == "receipt_not_found"
        assert world10.store.scalar("SELECT COUNT(*) FROM external_action_submissions") == count

    # An idempotency key is not a submission ID, before or after acceptance.
    missing_receipt(auth, "diagnostic-turn-one")
    queued = service.submit_action(auth, {
        "target_tick": turn["target_tick"], "action": {"type": "do_nothing"},
        "observed_projection_hash": turn["projection_hash"],
        "idempotency_key": "diagnostic-turn-one",
    })
    intended_id = queued["submission_id"]
    count = world10.store.scalar("SELECT COUNT(*) FROM external_action_submissions")
    assert service.receipt(auth, intended_id)["status"] == "queued"
    missing_receipt(auth, "diagnostic-turn-one")
    missing_receipt(other_auth, intended_id)
    # A legitimate queued receipt exists immediately; it need not be re-submitted.
    for _ in range(2):
        assert service.receipt(auth, intended_id)["submission_id"] == intended_id
    _, decisions = service.decisions_for_tick(turn["target_tick"])
    world10.runtime.execute_decisions(turn["target_tick"], decisions)
    executed = service.receipt(auth, intended_id)
    assert executed["status"] == "executed"
    assert executed["target_tick"] == turn["target_tick"]
    assert len(executed["resulting_state_hash"]) == 64

    world10.store.set_meta(tick=turn["target_tick"])
    next_turn = service.turn(auth)
    # Old context yields a valid historical receipt, not the next turn's outcome.
    old_receipt = service.receipt(auth, intended_id)
    assert old_receipt["target_tick"] < next_turn["target_tick"]
    assert old_receipt == executed
    assert world10.store.scalar("SELECT COUNT(*) FROM external_action_submissions") == count


def test_turn_idempotency_execution_stale_rejection_and_safe_fallback(world10: World):
    created = _connection(world10)
    service = world10.runtime.external
    auth = service.authenticate(created["credential"]["token"], rate_limit=False)
    turn = service.turn(auth)
    first = service.submit_action(auth, {
        "target_tick": turn["target_tick"], "action": {"type": "do_nothing"},
        "observed_projection_hash": turn["projection_hash"],
        "idempotency_key": "wake-1", "rationale_summary": "Safe no-op."})
    repeated = service.submit_action(auth, {
        "target_tick": turn["target_tick"], "action": {"type": "do_nothing"},
        "observed_projection_hash": turn["projection_hash"],
        "idempotency_key": "wake-1"})
    assert first["submission_id"] == repeated["submission_id"]
    assert first["status"] == "queued"

    controlled, decisions = service.decisions_for_tick(turn["target_tick"])
    assert controlled == {auth["actor_id"]}
    assert decisions[0]["purpose"] == "external_agent"
    world10.runtime.execute_decisions(turn["target_tick"], decisions)
    executed = service.receipt(auth, first["submission_id"])
    assert executed["status"] == "executed"
    assert len(executed["resulting_state_hash"]) == 64

    world10.store.set_meta(tick=turn["target_tick"])
    next_turn = service.turn(auth)
    stale = service.submit_action(auth, {
        "target_tick": next_turn["target_tick"], "action": {"type": "do_nothing"},
        "observed_projection_hash": "0" * 64, "idempotency_key": "wake-2-stale"})
    assert stale["status"] == "stale"
    assert stale["validator_results"][0]["validator"] == "projection_hash"

    controlled, fallback = service.decisions_for_tick(next_turn["target_tick"])
    assert controlled == {auth["actor_id"]}
    assert fallback[0]["purpose"] == "external_safe_policy"
    assert fallback[0]["envelope"]["actions"] == [{"type": "do_nothing"}]
    assert world10.store.scalar(
        "SELECT COUNT(*) FROM external_turn_attendance", default=0) == 0


def test_semantics14_distinguishes_submitted_do_nothing_from_missing_attendance(
    tmp_path,
):
    world = _world(tmp_path, engine_semantics_version=14)
    try:
        created = _connection(world)
        service = world.runtime.external
        auth = service.authenticate(
            created["credential"]["token"], rate_limit=False)
        turn = service.turn(auth)
        queued = service.submit_action(auth, {
            "target_tick": turn["target_tick"],
            "action": {"type": "do_nothing"},
            "observed_projection_hash": turn["projection_hash"],
            "idempotency_key": "explicit-noop-attendance",
        })

        _controlled, decisions = service.decisions_for_tick(
            turn["target_tick"])

        assert decisions[0]["purpose"] == "external_agent"
        assert decisions[0]["envelope"]["actions"] == [{"type": "do_nothing"}]
        assert _attendance(
            world, auth["id"], turn["target_tick"]) == {
                "attendance_status": "submitted",
                "operational_reason": "submitted",
                "decision_source": "external_submission",
                "decision_policy": "submitted_action_v1",
                "turn_id": turn["turn_id"],
                "submission_id": queued["submission_id"],
            }
        reconciled, diagnostic = world.economy.ledger.reconcile()
        assert reconciled, diagnostic
    finally:
        world.close()


@pytest.mark.parametrize(
    ("condition", "expected_reason"),
    [
        ("offline", "offline"),
        ("deadline", "deadline"),
        ("dead_actor", "dead_actor"),
        ("revoked", "revoked"),
        ("no_submission", "no_submission"),
    ],
)
def test_semantics14_records_every_missed_due_turn_with_operational_reason(
    tmp_path,
    condition,
    expected_reason,
):
    world = _world(tmp_path, engine_semantics_version=14)
    try:
        created = _connection(world)
        service = world.runtime.external
        auth = service.authenticate(
            created["credential"]["token"], rate_limit=False)
        turn = service.turn(auth)
        if condition == "offline":
            world.store.execute(
                "UPDATE external_agent_connections SET lease_expires_at=? "
                "WHERE id=?",
                ("2000-01-01T00:00:00+00:00", auth["id"]),
            )
            asyncio.run(service.collect_online_turns(turn["target_tick"]))
        elif condition == "deadline":
            world.store.execute(
                "UPDATE external_agent_turns SET deadline_at=? WHERE id=?",
                ("2000-01-01T00:00:00+00:00", turn["turn_id"]),
            )
            asyncio.run(service.collect_online_turns(turn["target_tick"]))
        elif condition == "dead_actor":
            world.store.update(
                "agents", auth["actor_id"], alive=0, died_tick=1)
        elif condition == "revoked":
            service.revoke_credentials(
                auth["id"], owner_id="owner-a", tenant_id="tenant-a")

        controlled, decisions = service.decisions_for_tick(
            turn["target_tick"])

        assert controlled == {auth["actor_id"]}
        assert decisions[0]["purpose"] == "external_safe_policy"
        assert decisions[0]["envelope"]["actions"] == [
            {"type": "do_nothing"}]
        assert _attendance(
            world, auth["id"], turn["target_tick"]) == {
                "attendance_status": "missed",
                "operational_reason": expected_reason,
                "decision_source": "deterministic_fallback",
                "decision_policy": "safe_do_nothing_v1",
                "turn_id": turn["turn_id"],
                "submission_id": None,
            }
        reconciled, diagnostic = world.economy.ledger.reconcile()
        assert reconciled, diagnostic
    finally:
        world.close()


@pytest.mark.parametrize("submitted", [True, False])
def test_semantics14_new_arrival_attendance_replays_after_night(tmp_path, submitted):
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    source = _world(source_dir, engine_semantics_version=14)
    replay = None
    try:
        replay_path = tmp_path / "replay.db"
        created = source.runtime.external.create_connection(
            tenant_id="tenant-a", owner_id="owner-a", display_name="Night arrival",
            biography="A replay regression citizen.", preferred_occupation="builder", tier="actor")
        # Arrival happens inside NIGHT, not before the initial replay import.
        asyncio.run(source.step())
        service = source.runtime.external
        auth = service.authenticate(created["credential"]["token"], rate_limit=False)
        turn = service.turn(auth)
        if submitted:
            service.submit_action(auth, {
                "target_tick": turn["target_tick"], "action": {"type": "do_nothing"},
                "observed_projection_hash": turn["projection_hash"],
                "idempotency_key": "arrival-attendance",
            })
        else:
            source.store.execute("UPDATE external_agent_connections SET lease_expires_at=?",
                                 ("2000-01-01T00:00:00+00:00",))
        asyncio.run(source.step())
        source.store.commit()
        replay_config = deepcopy(source.config)
        replay_config["replay_source_path"] = str(Path(source.store.path).resolve())
        replay_store = Store(str(replay_path))
        replay_store.init_run_meta("external-replay", 42, replay_config)
        replay = World(replay_store, replay_config, replay=True)
        replay.initialize()
        asyncio.run(replay.step())
        asyncio.run(replay.step())
        replay.store.commit()
        proof = verify_replay(source.store.path, replay.store.path)
        assert proof["exact"], proof["differences"]
        assert source.economy.ledger.reconcile()[0]
        assert replay.economy.ledger.reconcile()[0]
    finally:
        if replay is not None:
            replay.close()
        source.close()


@pytest.mark.parametrize("submitted", [True, False])
def test_semantics14_submitted_and_missed_attendance_replay_exactly(
    tmp_path,
    submitted,
):
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    source = _world(source_dir, engine_semantics_version=14)
    replay = None
    try:
        created = _connection(source)
        service = source.runtime.external
        auth = service.authenticate(
            created["credential"]["token"], rate_limit=False)
        replay_path = tmp_path / "replay.db"
        target_connection = sqlite3.connect(replay_path)
        try:
            source.store.conn.backup(target_connection)
        finally:
            target_connection.close()

        turn = service.turn(auth)
        if submitted:
            service.submit_action(auth, {
                "target_tick": turn["target_tick"],
                "action": {"type": "do_nothing"},
                "observed_projection_hash": turn["projection_hash"],
                "idempotency_key": "attendance-replay-submitted",
            })
        _controlled, source_decisions = service.decisions_for_tick(
            turn["target_tick"])
        source.runtime.execute_decisions(
            turn["target_tick"], source_decisions)
        source.store.commit()

        replay_store = Store(str(replay_path), create=False)
        replay_config = deepcopy(source.config)
        replay_config.update({
            "replay_source_path": str(Path(source.store.path).resolve()),
            "checkpoint_every": 0,
        })
        replay = World(replay_store, replay_config, replay=True)
        _controlled, replay_decisions = (
            replay.runtime.external.decisions_for_tick(turn["target_tick"]))
        replay.runtime.execute_decisions(
            turn["target_tick"], replay_decisions)
        replay.store.commit()

        source_attendance = [
            dict(row) for row in source.store.query(
                "SELECT * FROM external_turn_attendance ORDER BY id")]
        replay_attendance = [
            dict(row) for row in replay.store.query(
                "SELECT * FROM external_turn_attendance ORDER BY id")]
        assert replay_attendance == source_attendance
        proof = verify_replay(source.store.path, replay.store.path)
        assert proof["exact"], proof["differences"]
        assert source.economy.ledger.reconcile()[0]
        assert replay.economy.ledger.reconcile()[0]
    finally:
        if replay is not None:
            replay.close()
        source.close()


def test_semantics14_execution_rejection_replays_as_submitted_attendance(
    tmp_path,
):
    source_dir = tmp_path / "source-rejected"
    source_dir.mkdir()
    source = _world(source_dir, engine_semantics_version=14)
    replay = None
    rejection = "deterministic test rejection"
    try:
        created = _connection(source)
        service = source.runtime.external
        auth = service.authenticate(
            created["credential"]["token"], rate_limit=False)
        replay_path = tmp_path / "replay-rejected.db"
        target_connection = sqlite3.connect(replay_path)
        try:
            source.store.conn.backup(target_connection)
        finally:
            target_connection.close()

        turn = service.turn(auth)
        queued = service.submit_action(auth, {
            "target_tick": turn["target_tick"],
            "action": {"type": "do_nothing"},
            "observed_projection_hash": turn["projection_hash"],
            "idempotency_key": "attendance-replay-rejected",
        })
        source.runtime.executor.pre_action_hook = (
            lambda _tick, _actor_id, _action, _phase: rejection)
        _controlled, source_decisions = service.decisions_for_tick(
            turn["target_tick"])
        source.runtime.execute_decisions(
            turn["target_tick"], source_decisions)
        source.store.commit()
        assert service.receipt(auth, queued["submission_id"])["status"] == "rejected"

        replay_store = Store(str(replay_path), create=False)
        replay_config = deepcopy(source.config)
        replay_config.update({
            "replay_source_path": str(Path(source.store.path).resolve()),
            "checkpoint_every": 0,
        })
        replay = World(replay_store, replay_config, replay=True)
        replay.runtime.executor.pre_action_hook = (
            lambda _tick, _actor_id, _action, _phase: rejection)
        controlled, replay_decisions = (
            replay.runtime.external.decisions_for_tick(turn["target_tick"]))
        assert controlled == {auth["actor_id"]}
        assert replay_decisions[0]["purpose"] == "external_agent"
        assert (
            replay_decisions[0]["external_submission_id"]
            == queued["submission_id"]
        )
        replay.runtime.execute_decisions(
            turn["target_tick"], replay_decisions)
        replay.store.commit()

        source_attendance = [
            dict(row) for row in source.store.query(
                "SELECT * FROM external_turn_attendance ORDER BY id")]
        replay_attendance = [
            dict(row) for row in replay.store.query(
                "SELECT * FROM external_turn_attendance ORDER BY id")]
        assert replay_attendance == source_attendance
        proof = verify_replay(source.store.path, replay.store.path)
        assert proof["exact"], proof["differences"]
        assert source.economy.ledger.reconcile()[0]
        assert replay.economy.ledger.reconcile()[0]
    finally:
        if replay is not None:
            replay.close()
        source.close()


def test_semantics14_mixed_attendance_replay_covers_every_due_actor(
    tmp_path,
):
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    source = _world(source_dir, engine_semantics_version=14)
    replay = None
    try:
        submitted = _connection(source, owner="owner-submitted")
        missed = _connection(source, owner="owner-missed")
        service = source.runtime.external
        submitted_auth = service.authenticate(
            submitted["credential"]["token"], rate_limit=False)
        missed_auth = service.authenticate(
            missed["credential"]["token"], rate_limit=False)

        replay_path = tmp_path / "replay.db"
        target_connection = sqlite3.connect(replay_path)
        try:
            source.store.conn.backup(target_connection)
        finally:
            target_connection.close()

        submitted_turn = service.turn(submitted_auth)
        missed_turn = service.turn(missed_auth)
        assert submitted_turn["target_tick"] == missed_turn["target_tick"]
        target_tick = submitted_turn["target_tick"]
        service.submit_action(submitted_auth, {
            "target_tick": target_tick,
            "action": {"type": "do_nothing"},
            "observed_projection_hash": submitted_turn["projection_hash"],
            "idempotency_key": "mixed-attendance-submitted",
        })

        source_controlled, source_decisions = service.decisions_for_tick(
            target_tick)
        assert source_controlled == {
            submitted_auth["actor_id"], missed_auth["actor_id"]}
        assert {
            decision["agent_id"]: decision["purpose"]
            for decision in source_decisions
        } == {
            submitted_auth["actor_id"]: "external_agent",
            missed_auth["actor_id"]: "external_safe_policy",
        }
        source.runtime.execute_decisions(target_tick, source_decisions)
        source.store.commit()

        replay_store = Store(str(replay_path), create=False)
        replay_config = deepcopy(source.config)
        replay_config.update({
            "replay_source_path": str(Path(source.store.path).resolve()),
            "checkpoint_every": 0,
        })
        replay = World(replay_store, replay_config, replay=True)
        replay_controlled, replay_decisions = (
            replay.runtime.external.decisions_for_tick(target_tick))

        assert replay_controlled == source_controlled
        assert {
            decision["agent_id"]: decision["purpose"]
            for decision in replay_decisions
        } == {
            submitted_auth["actor_id"]: "external_agent",
            missed_auth["actor_id"]: "external_safe_policy",
        }
        missed_replay = next(
            decision for decision in replay_decisions
            if decision["agent_id"] == missed_auth["actor_id"])
        assert missed_replay["envelope"]["actions"] == [
            {"type": "do_nothing"}]
        replay.runtime.execute_decisions(target_tick, replay_decisions)
        replay.store.commit()

        source_attendance = [
            dict(row) for row in source.store.query(
                "SELECT * FROM external_turn_attendance ORDER BY id")]
        replay_attendance = [
            dict(row) for row in replay.store.query(
                "SELECT * FROM external_turn_attendance ORDER BY id")]
        assert replay_attendance == source_attendance
        proof = verify_replay(source.store.path, replay.store.path)
        assert proof["exact"], proof["differences"]
        assert source.economy.ledger.reconcile()[0]
        assert replay.economy.ledger.reconcile()[0]
    finally:
        if replay is not None:
            replay.close()
        source.close()


def test_turn_expires_superseded_open_turn_before_creating_next_turn(world10: World):
    created = _connection(world10)
    service = world10.runtime.external
    auth = service.authenticate(created["credential"]["token"], rate_limit=False)
    first = service.turn(auth)

    world10.store.set_meta(tick=first["target_tick"])
    second = service.turn(auth)

    assert second["target_tick"] == first["target_tick"] + 1
    assert world10.store.scalar(
        "SELECT status FROM external_agent_turns WHERE id=?",
        (first["turn_id"],),
    ) == "expired"


def test_decision_tick_stales_queued_submissions_from_past_ticks(world10: World):
    created = _connection(world10)
    service = world10.runtime.external
    auth = service.authenticate(created["credential"]["token"], rate_limit=False)
    turn = service.turn(auth)
    queued = service.submit_action(auth, {
        "target_tick": turn["target_tick"],
        "action": {"type": "do_nothing"},
        "observed_projection_hash": turn["projection_hash"],
        "idempotency_key": "late-after-snapshot",
    })

    service.decisions_for_tick(turn["target_tick"] + 1)

    receipt = service.receipt(auth, queued["submission_id"])
    assert receipt["status"] == "stale"
    assert receipt["validator_results"] == [{
        "validator": "target_tick",
        "ok": False,
        "message": "the target tick passed before execution",
    }]
    assert world10.store.scalar(
        "SELECT status FROM external_agent_turns WHERE id=?",
        (turn["turn_id"],),
    ) == "fallback"


def test_revocation_mid_turn_cancels_queued_action(world10: World):
    created = _connection(world10)
    service = world10.runtime.external
    auth = service.authenticate(created["credential"]["token"], rate_limit=False)
    turn = service.turn(auth)
    queued = service.submit_action(auth, {
        "target_tick": turn["target_tick"], "action": {"type": "do_nothing"},
        "observed_projection_hash": turn["projection_hash"],
        "idempotency_key": "cancel-me"})
    service.revoke_credentials(
        auth["id"], owner_id="owner-a", tenant_id="tenant-a")
    receipt = service.receipt(auth, queued["submission_id"])
    assert receipt["status"] == "rejected"
    assert receipt["validator_results"][0]["message"] == "credentials_revoked"
    _controlled, decisions = service.decisions_for_tick(turn["target_tick"])
    assert decisions[0]["purpose"] == "external_safe_policy"


def test_complete_is_atomic_exactly_once_and_late_calls_are_noop(world10: World):
    created = _connection(world10)
    service = world10.runtime.external
    auth = service.authenticate(created["credential"]["token"], rate_limit=False)
    turn = service.turn(auth)
    queued = service.submit_action(auth, {
        "target_tick": turn["target_tick"], "action": {"type": "do_nothing"},
        "observed_projection_hash": turn["projection_hash"],
        "idempotency_key": "exactly-once",
        "rationale_summary": "Race-safe completion.",
    })
    observed = world10.store.query_one(
        "SELECT status FROM external_action_submissions WHERE id=?",
        (queued["submission_id"],))
    assert observed["status"] == "queued"

    before_events = world10.store.scalar(
        "SELECT COUNT(*) FROM events WHERE kind LIKE 'external_action_%'",
        default=0)

    # Deterministic interleave: both callers observed queued, then complete twice.
    service.complete(
        queued["submission_id"], [{"ok": True, "effect": "first"}],
        turn["target_tick"], event_ids=[101], resulting_state_hash="a" * 64)
    service.complete(
        queued["submission_id"], [{"ok": False, "effect": "second"}],
        turn["target_tick"], event_ids=[202], resulting_state_hash="b" * 64)

    receipt = service.receipt(auth, queued["submission_id"])
    assert receipt["status"] == "executed"
    assert receipt["resulting_state_hash"] == "a" * 64
    assert receipt["event_ids"] == [101]
    after_events = world10.store.scalar(
        "SELECT COUNT(*) FROM events WHERE kind LIKE 'external_action_%'",
        default=0)
    assert after_events == before_events + 1
    terminal = world10.store.query(
        "SELECT kind,payload_json FROM events WHERE kind LIKE 'external_action_%' "
        "ORDER BY id DESC LIMIT 1")[0]
    assert terminal["kind"] == "external_action_executed"
    payload = json.loads(str(terminal["payload_json"]))
    assert payload["event_ids"] == [101]
    assert payload["resulting_state_hash"] == "a" * 64

    # Late complete after terminal status is a no-op.
    service.complete(
        queued["submission_id"], [{"ok": False}],
        turn["target_tick"], event_ids=[303], resulting_state_hash="c" * 64)
    assert service.receipt(auth, queued["submission_id"])["event_ids"] == [101]
    assert world10.store.scalar(
        "SELECT COUNT(*) FROM events WHERE kind LIKE 'external_action_%'",
        default=0) == after_events

    # Complete after rejection is also a no-op (fresh turn/connection).
    other = _connection(world10, owner="owner-reject")
    other_auth = service.authenticate(other["credential"]["token"], rate_limit=False)
    other_turn = service.turn(other_auth)
    rejected = service.submit_action(other_auth, {
        "target_tick": other_turn["target_tick"],
        "action": {"type": "not_a_real_action"},
        "observed_projection_hash": other_turn["projection_hash"],
        "idempotency_key": "already-rejected"})
    assert rejected["status"] == "rejected"
    rejected_events = world10.store.scalar(
        "SELECT COUNT(*) FROM events WHERE kind LIKE 'external_action_%'",
        default=0)
    service.complete(
        rejected["submission_id"], [{"ok": True}],
        other_turn["target_tick"], event_ids=[404], resulting_state_hash="d" * 64)
    assert service.receipt(other_auth, rejected["submission_id"])["status"] == "rejected"
    assert world10.store.scalar(
        "SELECT COUNT(*) FROM events WHERE kind LIKE 'external_action_%'",
        default=0) == rejected_events


def test_rest_mcp_contract_and_scope_filtered_tools(world10: World):
    created = _connection(world10, tier="observer")
    token = created["credential"]["token"]
    connection_id = created["connection"]["id"]
    app = create_app(world10)
    client = TestClient(app)
    headers = {"Authorization": f"Bearer {token}"}
    assert client.get("/api/v2/agent/me", headers=headers).status_code == 200
    turn = client.get("/api/v2/agent/turn", headers=headers).json()
    assert turn["version"] == "ae.turn.v1"
    initialized = client.post("/mcp", headers=headers, json={
        "jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert initialized.status_code == 200
    assert initialized.headers["mcp-session-id"]
    tools = client.post("/mcp", headers=headers, json={
        "jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}).json()
    names = {item["name"] for item in tools["result"]["tools"]}
    assert {"ae_identity_get", "ae_world_observe", "ae_turn_wait"} <= names
    assert "ae_action_submit" not in names
    metadata = client.get("/.well-known/oauth-protected-resource/mcp").json()
    assert metadata["resource"].endswith("/mcp")
    assert "world.read" in metadata["scopes_supported"]
    assert client.get("/api/v2/openapi.json").status_code == 200

    missing = client.post("/mcp", json={
        "jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}})
    assert missing.status_code == 401
    missing_challenge = missing.headers["www-authenticate"]
    assert 'resource_metadata="http://testserver/.well-known/' in missing_challenge
    assert "oauth-protected-resource/mcp" in missing_challenge

    world10.runtime.external.revoke_credentials(
        connection_id, owner_id="owner-a", tenant_id="tenant-a")
    revoked = client.post("/mcp", headers=headers, json={
        "jsonrpc": "2.0", "id": 4, "method": "tools/list", "params": {}})
    assert revoked.status_code == 401
    revoked_challenge = revoked.headers["www-authenticate"]
    assert 'error="invalid_token"' in revoked_challenge
    assert 'resource_metadata="http://testserver/.well-known/' in revoked_challenge
    assert "oauth-protected-resource/mcp" in revoked_challenge


def test_mcp_guidance_and_commons_schema_follow_granted_capabilities(world10: World):
    client = TestClient(create_app(world10))

    def rpc(token: str, request_id: int, method: str):
        response = client.post(
            "/mcp",
            headers={"Authorization": f"Bearer {token}"},
            json={"jsonrpc": "2.0", "id": request_id, "method": method, "params": {}},
        )
        assert response.status_code == 200, response.text
        return response.json()["result"]

    observer = _connection(world10, owner="observer-guidance", tier="observer")
    observer_instructions = rpc(
        observer["credential"]["token"], 1, "initialize"
    )["instructions"]
    assert "external connection" in observer_instructions
    assert "Passport-backed citizen" not in observer_instructions
    assert "ae_world_observe" in observer_instructions
    assert "ae_action_submit" not in observer_instructions
    assert "choose exactly one" not in observer_instructions

    commons = _connection(world10, owner="commons-guidance", tier="commons")
    commons_token = commons["credential"]["token"]
    commons_instructions = rpc(commons_token, 2, "initialize")["instructions"]
    assert "ae_commons_read" in commons_instructions
    assert "ae_commons_act" in commons_instructions
    assert "ae_turn_wait" not in commons_instructions
    commons_tools = rpc(commons_token, 3, "tools/list")["tools"]
    commons_action = next(
        tool for tool in commons_tools if tool["name"] == "ae_commons_act"
    )["inputSchema"]["properties"]["action"]
    action_types = {
        variant["properties"]["type"]["const"]
        for variant in commons_action["oneOf"]
    }
    assert action_types == {
        "post", "react", "read", "follow", "join_community",
        "create_community", "appeal",
    }
    post_schema = next(
        variant for variant in commons_action["oneOf"]
        if variant["properties"]["type"]["const"] == "post"
    )
    assert post_schema["required"] == ["type", "body"]
    assert post_schema["properties"]["entry_type"]["enum"] == [
        "post", "comment", "repost", "quote"
    ]
    assert post_schema["additionalProperties"] is False

    moderator = world10.runtime.external.create_connection(
        tenant_id="tenant-a",
        owner_id="moderator-guidance",
        display_name="Outside Moderator",
        tier="actor",
        scopes=[
            "world.read", "world.act", "commons.read", "commons.write",
            "moderation.act",
        ],
    )
    world10._spawn_due_arrivals(1)
    moderator_token = moderator["credential"]["token"]
    actor_instructions = rpc(moderator_token, 4, "initialize")["instructions"]
    assert "choose exactly one" in actor_instructions
    assert "ae_action_receipt_get" in actor_instructions
    moderator_tools = rpc(moderator_token, 5, "tools/list")["tools"]
    moderator_action = next(
        tool for tool in moderator_tools if tool["name"] == "ae_commons_act"
    )["inputSchema"]["properties"]["action"]
    assert "moderate" in {
        variant["properties"]["type"]["const"]
        for variant in moderator_action["oneOf"]
    }


def test_browser_oauth_without_passport_consent_explains_profile_requirement(world10: World):
    client = TestClient(create_app(world10))
    response = client.get("/oauth/authorize", follow_redirects=False, params={
        "response_type": "code", "client_id": "untrusted-client",
        "redirect_uri": "https://untrusted.example/callback",
        "code_challenge": "p" * 43, "code_challenge_method": "S256",
        "state": "private-state-canary",
    })
    assert response.status_code == 409
    assert response.headers["content-type"].startswith("text/html")
    assert "Passport-enabled profile" in response.text
    assert "Return to the local world" in response.text
    assert "private-state-canary" not in response.text
    assert "untrusted.example" not in response.text
    assert "location" not in response.headers
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert world10.store.scalar("SELECT COUNT(*) FROM external_oauth_codes") == 0


def test_oauth_discovery_dynamic_registration_browser_redirect_and_resource_binding(
    world10: World,
):
    created = _connection(world10, tier="observer")
    connection_id = created["connection"]["id"]
    client = TestClient(create_app(world10))
    redirect_uri = "http://127.0.0.1:43123/callback"
    registration = client.post("/oauth/register", json={
        "client_name": "OpenClaw test client", "redirect_uris": [redirect_uri],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"], "token_endpoint_auth_method": "none",
    })
    assert registration.status_code == 201
    client_id = registration.json()["client_id"]
    assert client_id.startswith("ae_client_")
    assert world10.store.scalar(
        "SELECT COUNT(*) FROM external_oauth_clients WHERE client_id=?", (client_id,)) == 1

    metadata = client.get("/.well-known/oauth-authorization-server").json()
    assert metadata["registration_endpoint"].endswith("/oauth/register")
    assert metadata["authorization_response_iss_parameter_supported"] is True
    verifier = "p" * 64
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode("ascii")).digest()).decode("ascii").rstrip("=")
    authorization = client.get(
        "/oauth/authorize", follow_redirects=False,
        headers={"X-AE-Owner-Id": "owner-a", "X-AE-Role": "agent_owner"},
        params={"response_type": "code", "client_id": client_id,
                "redirect_uri": redirect_uri, "code_challenge": challenge,
                "code_challenge_method": "S256", "scope": "world.read commons.read",
                "state": "opaque-state", "resource": "http://testserver/mcp",
                "tenant_id": "tenant-a", "connection_id": connection_id})
    assert authorization.status_code == 302
    callback = urlsplit(authorization.headers["location"])
    query = parse_qs(callback.query)
    assert query["state"] == ["opaque-state"]
    assert query["iss"] == ["http://testserver"]

    wrong_resource = client.post("/oauth/token", data={
        "grant_type": "authorization_code", "code": query["code"][0],
        "client_id": client_id, "redirect_uri": redirect_uri,
        "code_verifier": verifier, "resource": "https://wrong.test/mcp"})
    assert wrong_resource.status_code == 400
    assert wrong_resource.json()["error"] == "invalid_target"
    pair = client.post("/oauth/token", data={
        "grant_type": "authorization_code", "code": query["code"][0],
        "client_id": client_id, "redirect_uri": redirect_uri,
        "code_verifier": verifier, "resource": "http://testserver/mcp"})
    assert pair.status_code == 200
    pair_body = pair.json()
    token = pair_body["access_token"]
    refreshed = client.post("/oauth/token", data={
        "grant_type": "refresh_token",
        "refresh_token": pair_body["refresh_token"],
        "client_id": client_id,
    })
    assert refreshed.status_code == 200
    explicit_mismatch = client.post("/oauth/token", data={
        "grant_type": "refresh_token",
        "refresh_token": refreshed.json()["refresh_token"],
        "client_id": client_id,
        "resource": "https://wrong.test/mcp",
    })
    assert explicit_mismatch.status_code == 400
    assert explicit_mismatch.json()["error"] == "invalid_target"
    bearer = {"Authorization": f"Bearer {token}"}
    assert client.get("/mcp", headers=bearer).status_code == 405
    resources = client.post("/mcp", headers=bearer, json={
        "jsonrpc": "2.0", "id": 3, "method": "resources/list", "params": {}}).json()
    uris = {item["uri"] for item in resources["result"]["resources"]}
    assert {"ae://identity", "ae://world/public", "ae://commons/public"} <= uris


def test_dead_actor_and_expired_decision_window_close_pending_receipts(world10: World):
    created = _connection(world10)
    service = world10.runtime.external
    auth = service.authenticate(created["credential"]["token"], rate_limit=False)
    turn = service.turn(auth)
    queued = service.submit_action(auth, {
        "target_tick": turn["target_tick"], "action": {"type": "do_nothing"},
        "observed_projection_hash": turn["projection_hash"],
        "idempotency_key": "actor-dies"})
    world10.store.update("agents", auth["actor_id"], alive=0, died_tick=1)
    _controlled, decisions = service.decisions_for_tick(turn["target_tick"])
    assert decisions[0]["purpose"] == "external_safe_policy"
    assert service.receipt(auth, queued["submission_id"])["status"] == "rejected"

    world10.store.update("agents", auth["actor_id"], alive=1, died_tick=None)
    world10.store.set_meta(tick=turn["target_tick"])
    next_turn = service.turn(auth)
    world10.store.execute(
        "UPDATE external_agent_turns SET deadline_at=? WHERE id=?",
        ("2000-01-01T00:00:00+00:00", next_turn["turn_id"]))
    late = service.submit_action(auth, {
        "target_tick": next_turn["target_tick"], "action": {"type": "do_nothing"},
        "observed_projection_hash": next_turn["projection_hash"],
        "idempotency_key": "too-late"})
    assert late["status"] == "stale"
    assert late["validator_results"][0]["validator"] == "deadline"


@pytest.mark.parametrize("semantics", [11, 16])
def test_local_expired_turn_renewal_is_audited_and_preserves_receipts(tmp_path, semantics):
    world = _world(tmp_path, engine_semantics_version=semantics,
                   local_turn_renewal_contract="paused-next-turn-v2")
    try:
        created = _connection(world)
        service = world.runtime.external
        auth = service.authenticate(created['credential']['token'], rate_limit=False)
        turn = service.turn(auth)
        world.store.execute('UPDATE external_agent_turns SET deadline_at=? WHERE id=?',
                            ('2000-01-01T00:00:00+00:00', turn['turn_id']))
        old = service.submit_action(auth, {'target_tick': turn['target_tick'],
            'action': {'type': 'do_nothing'}, 'observed_projection_hash': turn['projection_hash'],
            'idempotency_key': 'expired-attempt'})
        assert old['status'] == 'stale'
        assert service.turn(auth)['turn_status'] == 'fallback'
        ledger_count = world.store.scalar('SELECT COUNT(*) FROM ledger_entries')
        renewed = service.renew_local_turn(auth, target_tick=turn['target_tick'])
        assert renewed['turn_status'] == 'open'
        assert datetime.fromisoformat(renewed['deadline']) > datetime.now(timezone.utc) + timedelta(seconds=290)
        audit = world.store.query_one("SELECT details_json FROM external_security_audit WHERE event_kind='turn_renewed'")
        assert json.loads(audit['details_json'])['previous_status'] == 'fallback'
        assert world.store.scalar('SELECT COUNT(*) FROM ledger_entries') == ledger_count
        assert service.receipt(auth, old['submission_id'])['status'] == 'stale'
        assert service.renew_local_turn(auth, target_tick=turn['target_tick']) == renewed
        queued = service.submit_action(auth, {'target_tick': renewed['target_tick'],
            'action': {'type': 'do_nothing'}, 'observed_projection_hash': renewed['projection_hash'],
            'idempotency_key': 'renewed-attempt'})
        assert queued['status'] == 'queued'
        with pytest.raises(ExternalAgentError, match='already been'):
            service.renew_local_turn(auth, target_tick=turn['target_tick'])
        assert world.economy.ledger.reconcile()[0]
    finally:
        world.close()


@pytest.mark.parametrize('blocked', ['scope', 'target', 'active', 'audit_failure'])
@pytest.mark.parametrize("semantics", [11, 16])
def test_local_turn_renewal_refuses_invalid_boundary_and_rolls_back(tmp_path, monkeypatch, blocked, semantics):
    world = _world(tmp_path, engine_semantics_version=semantics,
                   local_turn_renewal_contract="paused-next-turn-v2")
    try:
        created = _connection(world)
        service = world.runtime.external
        auth = service.authenticate(created['credential']['token'], rate_limit=False)
        turn = service.turn(auth)
        world.store.execute('UPDATE external_agent_turns SET deadline_at=? WHERE id=?',
                            ('2000-01-01T00:00:00+00:00', turn['turn_id']))
        if blocked == 'scope': auth = {**auth, 'scopes': ['world.read']}
        if blocked == 'active': world.store.set_meta(active_tick=1)
        if blocked == 'audit_failure':
            def fail(*args): raise RuntimeError('audit unavailable')
            monkeypatch.setattr(service, '_audit', fail)
        with pytest.raises((ExternalAgentError, RuntimeError)):
            service.renew_local_turn(auth, target_tick=turn['target_tick'] + (1 if blocked == 'target' else 0))
        assert world.store.scalar('SELECT deadline_at FROM external_agent_turns WHERE id=?',
                                  (turn['turn_id'],)) == '2000-01-01T00:00:00+00:00'
    finally:
        world.close()


def test_semantics16_local_turn_renewal_requires_explicit_opt_in(tmp_path):
    world = _world(tmp_path, engine_semantics_version=16)
    try:
        created = _connection(world)
        service = world.runtime.external
        auth = service.authenticate(created['credential']['token'], rate_limit=False)
        with pytest.raises(ExternalAgentError, match='opted-in'):
            service.renew_local_turn(auth, target_tick=1)
    finally:
        world.close()


@pytest.mark.parametrize('semantics', [14, 16])
def test_fresh_external_admission_then_mixed_attendance_replays_from_genesis(tmp_path, semantics):
    from run import open_run, replay_headless

    source_root = tmp_path / 'source'
    source_root.mkdir()
    world = _world(source_root, engine_semantics_version=semantics)
    source = Path(world.store.path)
    try:
        created = [world.runtime.external.create_connection(tenant_id='test', owner_id=f'owner-{i}',
            display_name=f'Citizen {i}', tier='actor') for i in range(2)]
        asyncio.run(world.step())
        assert world.store.scalar('SELECT COUNT(*) FROM external_turn_attendance WHERE target_tick=1') == 2
        service = world.runtime.external
        auth = service.authenticate(created[0]['credential']['token'], rate_limit=False)
        turn = service.turn(auth)
        invalid = service.submit_action(auth, {'target_tick': 2, 'action': {'type': 'not_a_legal_action'},
            'observed_projection_hash': turn['projection_hash'], 'idempotency_key': 'invalid'})
        assert invalid['status'] == 'rejected'
        stale = service.submit_action(auth, {'target_tick': 2, 'action': {'type': 'do_nothing'},
            'observed_projection_hash': '0' * 64, 'idempotency_key': 'stale-hash'})
        assert stale['status'] == 'stale'
        stale_tick = service.submit_action(auth, {'target_tick': 1, 'action': {'type': 'do_nothing'},
            'observed_projection_hash': turn['projection_hash'], 'idempotency_key': 'stale-tick'})
        assert stale_tick['status'] == 'stale'
        service.submit_action(auth, {'target_tick': 2, 'action': {'type': 'do_nothing'},
            'observed_projection_hash': turn['projection_hash'], 'idempotency_key': 'day-two'})
        asyncio.run(world.step())
        assert world.economy.ledger.reconcile()[0]
    finally:
        world.close()
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    store, replay, _ = open_run({}, None, 'world', replay_source_dir=source_root,
                                 data_dir=tmp_path / 'replay')
    try:
        asyncio.run(replay_headless(replay, 2))
        proof = verify_replay(source, store.path)
        assert proof['exact'], proof['differences']
        assert store.scalar('SELECT COUNT(*) FROM external_turn_attendance') == 4
        assert store.scalar("SELECT COUNT(*) FROM external_action_submissions WHERE status='executed'") == 1
        assert store.scalar("SELECT COUNT(*) FROM external_action_submissions WHERE status='rejected'") == 1
        assert store.scalar("SELECT COUNT(*) FROM external_action_submissions WHERE status='stale'") == 2
        assert replay.economy.ledger.reconcile()[0]
    finally:
        replay.close()
    assert hashlib.sha256(source.read_bytes()).hexdigest() == digest


def test_local_renewal_route_requires_credentials_and_is_unavailable_hosted(tmp_path):
    world = _world(tmp_path, engine_semantics_version=11)
    try:
        created = _connection(world)
        headers = {'Authorization': 'Bearer ' + created['credential']['token']}
        local = TestClient(create_app(world))
        assert local.post('/api/v2/agent/turn/renew', json={'target_tick': 1}).status_code == 401
        assert local.post('/api/v2/agent/turn/renew', headers=headers, json={'target_tick': 1}).status_code == 200
        hosted = TestClient(create_app(world, hosted_safe=True))
        assert hosted.post('/api/v2/agent/turn/renew', headers=headers, json={'target_tick': 1}).status_code == 404
    finally:
        world.close()


def test_event_cursor_excludes_private_communication_events(world10: World):
    created = _connection(world10)
    service = world10.runtime.external
    auth = service.authenticate(created["credential"]["token"], rate_limit=False)
    cursor = int(world10.store.scalar("SELECT COALESCE(MAX(id),0) FROM events", default=0))

    world10.store.log_event(
        1, "communication_queued",
        {"body": "private-message-secret", "recipient_agent_id": 999},
        subject_type="agent", subject_id=auth["actor_id"])
    world10.store.log_event(
        1, "comm_internal_note",
        {"body": "private-note-secret"},
        subject_type="agent", subject_id=auth["actor_id"])
    world10.store.log_event(
        1, "belief_updated", {"belief": "private-belief-secret"},
        subject_type="agent", subject_id=auth["actor_id"])
    public_id = world10.store.log_event(
        1, "production", {"firm_id": 1, "units": 4,
                           "private_note": "private-production-secret"},
        subject_type="firm", subject_id=1)

    result = service.events(auth, cursor=cursor)
    assert [event["id"] for event in result["events"]] == [public_id]
    assert result["events"][0]["payload"] == {"firm_id": 1, "units": 4}
    assert "private-message-secret" not in repr(result)
    assert "private-note-secret" not in repr(result)
    assert "private-belief-secret" not in repr(result)
    assert "private-production-secret" not in repr(result)

    observed_kinds = {
        event["kind"] for event in service.observe(auth)["recent_public_events"]}
    assert "production" in observed_kinds
    assert "communication_queued" not in observed_kinds
    assert "belief_updated" not in observed_kinds


def test_recorded_external_action_replays_without_client_network(world10: World, tmp_path):
    created = _connection(world10)
    service = world10.runtime.external
    auth = service.authenticate(created["credential"]["token"], rate_limit=False)

    replay_path = tmp_path / "replay.db"
    target_connection = sqlite3.connect(replay_path)
    try:
        world10.store.conn.backup(target_connection)
    finally:
        target_connection.close()

    turn = service.turn(auth)
    queued = service.submit_action(auth, {
        "target_tick": turn["target_tick"], "action": {"type": "do_nothing"},
        "observed_projection_hash": turn["projection_hash"],
        "idempotency_key": "recorded-source"})
    _controlled, decisions = service.decisions_for_tick(turn["target_tick"])
    world10.runtime.execute_decisions(turn["target_tick"], decisions)
    source_receipt = service.receipt(auth, queued["submission_id"])
    stale = service.submit_action(auth, {
        "target_tick": turn["target_tick"], "action": {"type": "do_nothing"},
        "observed_projection_hash": turn["projection_hash"],
        "idempotency_key": "recorded-stale-control-plane-receipt",
    })
    assert stale["status"] == "stale"
    world10.store.commit()

    replay_store = Store(str(replay_path), create=False)
    replay_config = load_config("runs/world-os-external.yaml")
    replay_config.update({
        "replay_source_path": str(Path(world10.store.path).resolve()),
        "checkpoint_every": 0,
    })
    replay_world = World(replay_store, replay_config, replay=True)
    try:
        controlled, replayed = replay_world.runtime.external.decisions_for_tick(
            turn["target_tick"])
        assert controlled == {auth["actor_id"]}
        assert replayed[0]["purpose"] == "external_agent"
        assert replayed[0]["replay_source_submission_id"] == queued["submission_id"]
        replay_world.runtime.execute_decisions(turn["target_tick"], replayed)
        replay_auth = {**auth, "credential_id": "recorded", "credential_kind": "replay"}
        replay_receipt = replay_world.runtime.external.receipt(
            replay_auth, queued["submission_id"])
        assert replay_receipt["status"] == "executed"
        assert replay_receipt["resulting_state_hash"] == source_receipt["resulting_state_hash"]
        proof = verify_replay(world10.store.path, replay_store.path)
        assert proof["exact"], proof["differences"]
    finally:
        replay_world.close()


def test_fresh_replay_restores_external_arrival_and_commons_boundary(tmp_path):
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    source = _world(source_dir)
    replay = None
    try:
        source.store.log_event(
            1,
            "communication_read_context",
            {"agent_id": 1, "message_count": 0, "context_key": "boundary-proof"},
            phase="MORNING",
            subject_type="agent",
            subject_id=1,
            importance=0.2,
        )
        created = source.runtime.external.create_connection(
            tenant_id="tenant-a",
            owner_id="owner-a",
            display_name="Replay Citizen",
            biography="Recorded external citizen.",
            preferred_occupation="builder",
            tier="actor",
        )
        source._spawn_due_arrivals(2)
        actor_id = int(source.runtime.external.connection(
            created["connection"]["id"],
            owner_id="owner-a",
            tenant_id="tenant-a",
        )["actor_id"])
        source.store.set_meta(tick=2)
        entry = source.commons.publish(actor_id, body="Replay this Commons post.")
        source.commons.feed(actor_id)
        source.commons.publish(
            actor_id, body="Published after the recorded feed boundary.")
        source.commons.react(actor_id, int(entry["id"]), "like")
        source.store.commit()

        replay_dir = tmp_path / "replay"
        replay_dir.mkdir()
        replay_config = deepcopy(source.config)
        replay_config["replay_source_path"] = str(Path(source.store.path).resolve())
        replay_config["checkpoint_dir"] = str(replay_dir / "checkpoints")
        replay_store = Store(str(replay_dir / "world.db"))
        replay_store.init_run_meta("external-replay-test", 42, replay_config)
        replay = World(replay_store, replay_config, replay=True)
        replay.initialize()
        replay.store.log_event(
            1,
            "communication_read_context",
            {"agent_id": 1, "message_count": 0, "context_key": "boundary-proof"},
            phase="MORNING",
            subject_type="agent",
            subject_id=1,
            importance=0.2,
        )
        replay.runtime.external.restore_replay_after_morning(1)
        replay._spawn_due_arrivals(2)
        replay.store.set_meta(tick=2)
        asyncio.run(replay.runtime.external.collect_online_turns(3))

        replay_connection = replay.store.query_one(
            "SELECT actor_id,actor_schedule_event_id,status "
            "FROM external_agent_connections WHERE id=?",
            (created["connection"]["id"],),
        )
        assert replay_connection["status"] == "active"
        assert int(replay_connection["actor_id"]) == actor_id
        assert replay.store.scalar(
            "SELECT COUNT(*) FROM commons_entries", default=0
        ) == 2
        assert replay.store.scalar(
            "SELECT COUNT(*) FROM commons_feed_impressions", default=0
        ) == 1
        assert replay.store.scalar(
            "SELECT COUNT(*) FROM commons_reactions", default=0
        ) == 1
        proof = verify_replay(source.store.path, replay.store.path)
        assert proof["exact"], proof["differences"]
    finally:
        if replay is not None:
            replay.close()
        source.close()


def test_rate_limit_and_one_hundred_offline_actor_fallbacks_are_bounded(tmp_path):
    world = _world(tmp_path, requests_per_minute=10)
    try:
        service = world.runtime.external
        observer = service.create_connection(
            tenant_id="tenant-a", owner_id="owner-a", display_name="Observer",
            tier="observer")
        token = observer["credential"]["token"]
        for _ in range(10):
            service.authenticate(token)
        with pytest.raises(ExternalAgentError, match="rate limit"):
            service.authenticate(token)

        credentials = []
        for index in range(100):
            created = service.create_connection(
                tenant_id="tenant-a", owner_id="owner-a",
                display_name=f"Load actor {index:03d}", tier="actor")
            credentials.append(created["credential"]["token"])
        world._spawn_due_arrivals(1)
        for token in credentials:
            auth = service.authenticate(token, rate_limit=False)
            assert service.turn(auth)["target_tick"] == 1
        world.store.execute(
            "UPDATE external_agent_connections SET lease_expires_at=? WHERE tier='actor'",
            ("2000-01-01T00:00:00+00:00",))
        asyncio.run(service.collect_online_turns(1))
        controlled, fallbacks = service.decisions_for_tick(1)
        assert len(controlled) == 100
        assert len(fallbacks) == 100
        assert {item["purpose"] for item in fallbacks} == {"external_safe_policy"}
        assert world.store.scalar(
            "SELECT COUNT(*) FROM external_agent_turns WHERE target_tick=1 "
            "AND status='fallback'", default=0) == 100
    finally:
        world.close()


@pytest.mark.parametrize("method", ["get", "delete"])
def test_mcp_optional_probe_contract_and_revocation(world10: World, method: str):
    created = _connection(world10, tier="observer")
    token = created["credential"]["token"]
    client = TestClient(create_app(world10))
    probe = getattr(client, method)
    missing = probe("/mcp")
    assert missing.status_code == 401
    assert "oauth-protected-resource/mcp" in missing.headers["www-authenticate"]
    headers = {"Authorization": f"Bearer {token}"}
    initialized = client.post("/mcp", headers=headers, json={
        "jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert initialized.status_code == 200
    headers["Mcp-Session-Id"] = initialized.headers["mcp-session-id"]
    unsupported = probe("/mcp", headers=headers)
    assert unsupported.status_code == 405
    assert unsupported.headers["allow"] == "POST"
    assert unsupported.headers["cache-control"] == "no-store"
    # Optional stream/cleanup probes do not invalidate the POST connection.
    assert client.post("/mcp", headers=headers, json={
        "jsonrpc": "2.0", "id": 2, "method": "ping"}).json()["result"] == {}
    world10.runtime.external.revoke_credentials(
        created["connection"]["id"], owner_id="owner-a", tenant_id="tenant-a")
    assert probe("/mcp", headers=headers).status_code == 401
    assert client.post("/mcp", headers=headers, json={
        "jsonrpc": "2.0", "id": 3, "method": "ping"}).status_code == 401


def test_mcp_probe_headers_cannot_transfer_identity_or_grant_tools(world10: World):
    actor = _connection(world10)
    observer = _connection(world10, owner="owner-b", tier="observer")
    client = TestClient(create_app(world10))
    actor_headers = {"Authorization": f"Bearer {actor['credential']['token']}"}
    actor_session = client.post("/mcp", headers=actor_headers, json={
        "jsonrpc": "2.0", "id": 1, "method": "initialize"}).headers["mcp-session-id"]
    observer_headers = {"Authorization": f"Bearer {observer['credential']['token']}",
                        "Mcp-Session-Id": actor_session}
    def call(method, params=None):
        return client.post("/mcp", headers=observer_headers, json={
            "jsonrpc": "2.0", "id": 2, "method": method, "params": params or {}}).json()
    assert "ae_action_submit" not in {t["name"] for t in call("tools/list")["result"]["tools"]}
    denied = call("tools/call", {"name": "ae_action_submit", "arguments": {}})
    assert denied["error"]["data"]["code"] == "insufficient_scope"
    assert client.delete("/mcp", headers=observer_headers).status_code == 405
    # The actor's bearer remains valid after another connection's cleanup probe.
    assert client.post("/mcp", headers=actor_headers, json={
        "jsonrpc": "2.0", "id": 3, "method": "ping"}).json()["result"] == {}
    malformed = call("tools/call", {"name": "ae_turn_wait", "arguments": {"wait_seconds": "invalid"}})
    assert malformed["error"]["code"] == -32602


def test_semantics22_external_queue_and_negative_control_input_order(tmp_path):
    source_dir = tmp_path / "source-22"
    source_dir.mkdir()
    source = _world(source_dir, engine_semantics_version=22)
    replay = None
    try:
        a, b = _connection(source, owner="a"), _connection(source, owner="b")
        service = source.runtime.external
        auth_a = service.authenticate(a["credential"]["token"], rate_limit=False)
        auth_b = service.authenticate(b["credential"]["token"], rate_limit=False)
        target = tmp_path / "replay-control.db"
        source.store.commit()
        assert not source.store.conn.in_transaction
        with closing(sqlite3.connect(target)) as conn:
            source.store.conn.backup(conn)
        turn_a, turn_b = service.turn(auth_a), service.turn(auth_b)
        queued = service.submit_action(auth_a, {"target_tick":turn_a["target_tick"], "action":{"type":"do_nothing"},
            "observed_projection_hash":turn_a["projection_hash"], "idempotency_key":"ordered-success"})
        stale = service.submit_action(auth_b, {"target_tick":turn_b["target_tick"], "action":{"type":"do_nothing"},
            "observed_projection_hash":"0"*64, "idempotency_key":"ordered-stale"})
        assert queued["status"] == "queued" and stale["status"] == "stale"
        _, decisions = service.decisions_for_tick(turn_a["target_tick"])
        source.runtime.execute_decisions(turn_a["target_tick"], decisions)
        source.store.commit()
        config = deepcopy(source.config)
        config["replay_source_path"] = source.store.path
        replay = World(Store(str(target), create=False), config, replay=True)
        replay.runtime.external._replay_decisions(turn_a["target_tick"], before_night=True)
        sql = "SELECT id,kind,payload_json FROM events WHERE phase='CONTROL' AND kind IN ('external_action_queued','external_action_stale') ORDER BY id"
        assert [tuple(row) for row in replay.store.query(sql)] == [tuple(row) for row in source.store.query(sql)]
        assert [row["kind"] for row in replay.store.query(sql)] == ["external_action_queued","external_action_stale"]
        _, recorded = replay.runtime.external.decisions_for_tick(turn_a["target_tick"])
        replay.runtime.execute_decisions(turn_a["target_tick"], recorded)
        replay.store.commit()
        proof = verify_replay(source.store.path, replay.store.path)
        assert proof["exact"], proof["differences"]
    finally:
        if replay:
            replay.close()
        source.close()


def test_semantics22_later_wake_restores_submission_at_original_control_tick(tmp_path):
    source_dir = tmp_path/"future-source"
    source_dir.mkdir()
    source = _world(source_dir,engine_semantics_version=22)
    replay = None
    try:
        service = source.runtime.external
        created = service.create_connection(tenant_id="tenant-a",owner_id="future",
            display_name="Future learner",preferred_occupation="teacher",wake_interval_ticks=7,tier="actor")
        source._spawn_due_arrivals(1)
        auth = service.authenticate(created["credential"]["token"],rate_limit=False)
        target = tmp_path/"future-replay.db"
        source.store.commit()
        assert not source.store.conn.in_transaction
        with closing(sqlite3.connect(target)) as conn:
            source.store.conn.backup(conn)
        turn = service.turn(auth)
        assert turn["target_tick"]==7 and source.store.tick==0
        queued = service.submit_action(auth,{"target_tick":7,"action":{"type":"do_nothing"},
            "observed_projection_hash":turn["projection_hash"],"idempotency_key":"future-queue"})
        assert queued["status"]=="queued"
        _,decisions = service.decisions_for_tick(7)
        source.runtime.execute_decisions(7,decisions)
        source.store.commit()
        config = deepcopy(source.config)
        config["replay_source_path"]=source.store.path
        replay = World(Store(str(target),create=False),config,replay=True)
        # The queued turn is copied at source tick zero, not target_tick - 1.
        replay.runtime.external._replay_decisions(1,before_night=True)
        row = replay.store.query_one("SELECT target_tick,status FROM external_action_submissions WHERE id=?", (queued["submission_id"],))
        assert dict(row)=={"target_tick":7,"status":"queued"}
        sql = "SELECT id,tick,payload_json FROM events WHERE kind='external_action_queued' ORDER BY id"
        assert [tuple(r) for r in replay.store.query(sql)]==[tuple(r) for r in source.store.query(sql)]
        _,recorded = replay.runtime.external.decisions_for_tick(7)
        replay.runtime.execute_decisions(7,recorded)
        replay.store.commit()
        proof = verify_replay(source.store.path,replay.store.path)
        assert proof["exact"],proof["differences"]
    finally:
        if replay: replay.close()
        source.close()


@pytest.mark.parametrize("replacement",[False,True])
def test_semantics23_cancelled_wake_and_replacement_replay_in_control_order(tmp_path,replacement):
    from run import open_run, replay_headless
    from research.hashing import table_digest

    source_root = tmp_path / 'source'
    source_root.mkdir()
    world = _world(source_root, engine_semantics_version=23,
                   local_turn_renewal_contract='paused-next-turn-v2')
    source = Path(world.store.path)
    try:
        service = world.runtime.external
        created = service.create_connection(tenant_id='test', owner_id='owner',
                                            display_name='Citizen', tier='actor')
        asyncio.run(world.step())
        auth = service.authenticate(created['credential']['token'], rate_limit=False)
        turn = service.turn(auth)

        def submit(turn, key):
            return service.submit_action(auth, {'target_tick': turn['target_tick'],
                'action': {'type': 'do_nothing'}, 'observed_projection_hash': turn['projection_hash'],
                'idempotency_key': key})

        first = submit(turn, 'cancelled')
        assert first['status'] == 'queued'
        entry = world.commons.publish(int(auth['actor_id']),body="Recorded before cancellation")
        world.commons.feed(int(auth['actor_id']))
        world.commons.react(int(auth['actor_id']),int(entry['id']),"like")
        service.update_connection(auth['id'],owner_id='owner',tenant_id='test',status='suspended')
        assert service.receipt(auth,first['submission_id'])['status']=='rejected'
        if replacement:
            service.update_connection(auth['id'],owner_id='owner',tenant_id='test',status='active')
            renewed=service.renew_local_turn(auth,target_tick=turn['target_tick'])
            second=submit(renewed,'replacement')
            assert second['status']=='queued'
        asyncio.run(world.step())
        if replacement:
            assert service.receipt(auth,second['submission_id'])['status']=='executed'
    finally:
        world.close()
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    store, replay, _ = open_run({}, None, 'world', replay_source_dir=source_root,
                                 data_dir=tmp_path / 'replay')
    try:
        asyncio.run(replay_headless(replay, 2))
        proof = verify_replay(source, store.path)
        assert proof['exact'], proof['differences']
        assert store.scalar("SELECT COUNT(*) FROM external_action_submissions WHERE status='rejected'") == 1
        assert store.scalar("SELECT COUNT(*) FROM external_action_submissions WHERE status='executed'") == int(replacement)
        assert store.scalar("SELECT status FROM external_agent_connections WHERE id=?",(auth['id'],)) == (
            "active" if replacement else "suspended")
        with closing(sqlite3.connect(source.as_uri()+"?mode=ro",uri=True)) as recorded:
            assert table_digest(recorded,"external_action_submissions") == table_digest(store,"external_action_submissions")
    finally:
        replay.close()
    assert hashlib.sha256(source.read_bytes()).hexdigest() == digest


def test_semantics23_feed_delivery_and_reaction_only_tick_replay(tmp_path):
    from run import open_run,replay_headless
    source_root=tmp_path/"source"
    source_root.mkdir()
    world=_world(source_root,engine_semantics_version=23)
    source=Path(world.store.path)
    try:
        service=world.runtime.external
        created=service.create_connection(tenant_id="test",owner_id="owner",display_name="Reader",tier="actor")
        asyncio.run(world.step())
        auth=service.authenticate(created["credential"]["token"],rate_limit=False)
        actor=int(auth["actor_id"])
        first=world.commons.publish(actor,body="Earlier post")
        second=world.commons.publish(actor,body="Later post")
        asyncio.run(world.step())
        world.commons.react(actor,int(first["id"]),"like")
        feed=world.commons.feed(actor,kind="hot",limit=1)
        assert [row["id"] for row in feed["entries"]]==[first["id"]]
        asyncio.run(world.step())
        world.commons.react(actor,int(first["id"]),"like",active=False)
        # No post or feed on this completed day; the old reaction row retains
        # its first day, but the removal event must still be replayed.
        asyncio.run(world.step())
        assert world.store.scalar("SELECT status FROM commons_reactions")=="removed"
    finally:
        world.close()
    digest=hashlib.sha256(source.read_bytes()).hexdigest()
    store,replay,_=open_run({},None,"world",replay_source_dir=source_root,data_dir=tmp_path/"replay")
    try:
        asyncio.run(replay_headless(replay,4))
        proof=verify_replay(source,store.path)
        assert proof["exact"],proof["differences"]
        assert store.scalar("SELECT status FROM commons_reactions")=="removed"
        assert store.scalar("SELECT COUNT(*) FROM events WHERE kind='commons_feed_delivered'")>=1
    finally:
        replay.close()
    assert hashlib.sha256(source.read_bytes()).hexdigest()==digest


def test_semantics23_credential_revocation_is_atomic_with_cancellation(tmp_path,monkeypatch):
    world=_world(tmp_path,engine_semantics_version=23)
    try:
        service=world.runtime.external
        created=_connection(world)
        auth=service.authenticate(created["credential"]["token"],rate_limit=False)
        turn=service.turn(auth)
        receipt=service.submit_action(auth,{"target_tick":turn["target_tick"],
            "action":{"type":"do_nothing"},"observed_projection_hash":turn["projection_hash"],
            "idempotency_key":"queued"})
        assert receipt["status"]=="queued"
        original=world.store.log_event
        def fail(tick,kind,*args,**kwargs):
            if kind=="external_action_rejected":
                raise RuntimeError("injected cancellation event failure")
            return original(tick,kind,*args,**kwargs)
        with monkeypatch.context() as context:
            context.setattr(world.store,"log_event",fail)
            with pytest.raises(RuntimeError,match="injected cancellation"):
                service.revoke_credentials(auth["id"],owner_id="owner-a",tenant_id="tenant-a")
        assert service.receipt(auth,receipt["submission_id"])["status"]=="queued"
        assert world.store.scalar("SELECT COUNT(*) FROM external_agent_credentials WHERE connection_id=? AND revoked_at IS NOT NULL",(auth["id"],))==0
        assert service.revoke_credentials(auth["id"],owner_id="owner-a",tenant_id="tenant-a")["ok"]
        assert service.receipt(auth,receipt["submission_id"])["status"]=="rejected"
    finally:
        world.close()


def test_external_turn_builds_action_catalog_for_target_tick_when_tick_active(tmp_path, monkeypatch):
    world = _world(tmp_path, engine_semantics_version=20)
    try:
        service = world.runtime.external
        created = _connection(world)
        auth = service.authenticate(created["credential"]["token"], rate_limit=False)
        captured: list[int | None] = []
        original = service.participant.action_catalog

        def spy(agent_id: int, *, target_tick: int | None = None):
            captured.append(target_tick)
            return original(agent_id, target_tick=target_tick)

        monkeypatch.setattr(service.participant, "action_catalog", spy)
        world.store.set_meta(active_tick=world.store.tick + 1)
        turn = service.turn(auth)
        assert turn["target_tick"] == world.store.tick + 2
        assert captured == [turn["target_tick"]]
        receipt = service.submit_action(auth, {
            "target_tick": turn["target_tick"],
            "observed_projection_hash": turn["projection_hash"],
            "idempotency_key": "active-tick-target-catalog",
            "action": {"type": "do_nothing"},
        })
        assert receipt["status"] == "queued"
        assert captured == [turn["target_tick"], turn["target_tick"]]
    finally:
        world.close()
