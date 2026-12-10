"""Semantics 27 tests: external authorship guards, self-inbox/events, grounded EVENING, replay."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient
import httpx
import pytest
import yaml

from arena.runner import _builtin_policy
from engine.actions import ActionExecutor
from engine.semantics import (
    AGENT_HARNESS_SEMANTICS_VERSION,
    CURRENT_ENGINE_SEMANTICS_VERSION,
)
from engine.store import Store
from run_config import load_config
from server.app import create_app
from world.loop import World
from world.newsroom import Conversations
from world.replay_verify import verify_replay


def _sdk_imports():
    import sys

    src = Path(__file__).resolve().parents[1] / "clients" / "python" / "src"
    if str(src) not in sys.path:
        sys.path.insert(0, str(src))
    from agent_economy import AgentEconomyClient, McpAgentClient

    return AgentEconomyClient, McpAgentClient


def _base_config(tmp_path: Path, *, semantics: int = AGENT_HARNESS_SEMANTICS_VERSION,
                 civic: bool = False, replay_source_path: str | None = None) -> dict:
    cfg = load_config("runs/world-os-external.yaml")
    cfg["engine_semantics_version"] = int(semantics)
    cfg["population"]["size"] = 4
    cfg["population"]["baseline_citizens_core"] = True
    cfg["firms"]["count"] = 2
    cfg["firms"]["listed"] = 1
    cfg["banks"]["count"] = 1
    cfg["checkpoint_every"] = 0
    cfg["checkpoint_dir"] = str(tmp_path / "checkpoints")
    cfg["external_gateway"]["decision_window_seconds"] = 0.05
    cfg["external_gateway"]["lease_seconds"] = 60
    cfg["communications"] = {"enabled": True}
    if civic:
        cfg["living_world"] = {**dict(cfg.get("living_world") or {}), "enabled": True}
        cfg["city"] = {"enabled": True}
    if replay_source_path is not None:
        cfg["replay_source_path"] = replay_source_path
    return cfg


def _make_world(tmp_path: Path, *, semantics: int = AGENT_HARNESS_SEMANTICS_VERSION,
                civic: bool = False, name: str = "world",
                db_path: Path | None = None,
                replay_source_path: str | None = None,
                replay: bool = False) -> World:
    work_dir = tmp_path / name
    work_dir.mkdir(parents=True, exist_ok=True)
    cfg = _base_config(work_dir, semantics=semantics, civic=civic,
                       replay_source_path=replay_source_path)
    target_db = db_path if db_path is not None else (work_dir / f"{name}.db")
    store = Store(str(target_db))
    store.init_run_meta(f"sem27-{name}", 4242, cfg)
    world = World(store, cfg, replay=replay)
    world.initialize()
    return world


def _create_actor(world: World, *, owner: str = "owner-a", name: str = "External Alice",
                  wake_interval_ticks: int = 1) -> dict:
    created = world.runtime.external.create_connection(
        tenant_id="tenant-a",
        owner_id=owner,
        display_name=name,
        tier="actor",
        scopes=["world.read", "world.act", "commons.read", "commons.write"],
        wake_interval_ticks=wake_interval_ticks,
    )
    return created


def test_semantics27_is_current_and_supported():
    assert AGENT_HARNESS_SEMANTICS_VERSION == 27
    assert CURRENT_ENGINE_SEMANTICS_VERSION >= 27


def test_off_wake_external_citizen_never_impersonated_and_replays_exact(tmp_path):
    source_path = tmp_path / "source.db"
    world = _make_world(tmp_path, semantics=AGENT_HARNESS_SEMANTICS_VERSION,
                        name="src", db_path=source_path)
    try:
        created = _create_actor(world, name="Wake3 Citizen", wake_interval_ticks=3)
        # Advance 4 ticks covering off-wake ticks (1, 2, 4) and wake tick (3).
        for _ in range(4):
            asyncio.run(world.step())
        world.store.commit()
        actor_id = int(
            world.store.scalar(
                "SELECT actor_id FROM external_agent_connections WHERE id=?",
                (created["connection"]["id"],),
            )
        )
        ok, rec = world.economy.ledger.reconcile()
        assert ok and rec["grand_sum_cents"] == 0

        # Off-wake ticks (1, 2, 4) must never produce native decisions for the external actor.
        off_wake_decisions = world.store.query(
            "SELECT tick, purpose FROM agent_decisions WHERE agent_id=? ORDER BY tick",
            (actor_id,),
        )
        assert [int(r["tick"]) for r in off_wake_decisions] == [3]
        assert all(str(r["purpose"]).startswith("external_") for r in off_wake_decisions)

        # No evening conversations for external actor.
        convo_rows = world.store.query("SELECT participant_ids FROM conversations")
        for row in convo_rows:
            assert actor_id not in json.loads(row["participant_ids"])
    finally:
        world.close()

    # Exact replay of the Semantics-27 run with off-wake external actor.
    replay_path = tmp_path / "replay.db"
    replay_world = _make_world(tmp_path, semantics=AGENT_HARNESS_SEMANTICS_VERSION,
                               name="rep", db_path=replay_path,
                               replay_source_path=str(source_path), replay=True)
    try:
        for _ in range(4):
            asyncio.run(replay_world.step())
        replay_world.store.commit()
        ok, rec = replay_world.economy.ledger.reconcile()
        assert ok and rec["grand_sum_cents"] == 0
    finally:
        replay_world.close()

    report = verify_replay(str(source_path), str(replay_path))
    assert report["exact"], report.get("differences")


@pytest.mark.parametrize("civic", [False, True])
def test_evening_conversations_exclude_external_citizens_under_semantics27(tmp_path, civic):
    world = _make_world(tmp_path, semantics=AGENT_HARNESS_SEMANTICS_VERSION, civic=civic,
                        name=f"civic_{civic}")
    try:
        created = _create_actor(world, name="Quiet External", wake_interval_ticks=1)
        world._spawn_due_arrivals(1)
        actor_id = int(
            world.store.scalar(
                "SELECT actor_id FROM external_agent_connections WHERE id=?",
                (created["connection"]["id"],),
            )
        )
        # Boost tie weights heavily so the external citizen would otherwise be picked first.
        world.store.execute(
            "UPDATE social_ties SET weight=1000.0 WHERE agent_a=? OR agent_b=?",
            (actor_id, actor_id),
        )
        world.store.commit()
        asyncio.run(world.run(5))
        for row in world.store.query("SELECT participant_ids FROM conversations"):
            assert actor_id not in json.loads(row["participant_ids"])
    finally:
        world.close()


def test_weekly_memory_rollups_exclude_external_citizens_under_semantics27(tmp_path, monkeypatch):
    world = _make_world(tmp_path, semantics=AGENT_HARNESS_SEMANTICS_VERSION, name="rollup")
    try:
        created = _create_actor(world, name="Core External", wake_interval_ticks=1)
        world._spawn_due_arrivals(1)
        actor_id = int(
            world.store.scalar(
                "SELECT actor_id FROM external_agent_connections WHERE id=?",
                (created["connection"]["id"],),
            )
        )
        # Seed daily summaries for both the external citizen and a native core citizen.
        native_id = int(
            world.store.scalar(
                "SELECT id FROM agents WHERE alive=1 AND kind='citizen' AND id<>? ORDER BY id LIMIT 1",
                (actor_id,),
            )
        )
        world.store.execute(
            "UPDATE agents SET population_tier='core' WHERE id IN (?,?)",
            (actor_id, native_id),
        )
        world.runtime.mem.write_summary(actor_id, 7, "external summary", 2.0)
        world.runtime.mem.write_summary(native_id, 7, "native summary", 2.0)
        world.store.commit()

        rolled_up: list[int] = []

        async def spy_rollup(tick: int, aid: int, window_start: int, **kwargs):
            rolled_up.append(int(aid))
            return None

        monkeypatch.setattr(world.runtime, "_rollup_week", spy_rollup)
        asyncio.run(world.runtime.compress_memories(7))
        assert native_id in rolled_up
        assert actor_id not in rolled_up
    finally:
        world.close()


def test_external_inbox_and_events_rest_mcp_privacy_and_replay(tmp_path):
    AgentEconomyClient, McpAgentClient = _sdk_imports()
    source_path = tmp_path / "inbox_source.db"
    world = _make_world(tmp_path, semantics=AGENT_HARNESS_SEMANTICS_VERSION,
                        name="inbox_src", db_path=source_path)
    try:
        alice = _create_actor(world, owner="owner-alice", name="External Alice", wake_interval_ticks=1)
        bob = _create_actor(world, owner="owner-bob", name="External Bob", wake_interval_ticks=1)
        observer = world.runtime.external.create_connection(
            tenant_id="tenant-a",
            owner_id="owner-obs",
            display_name="Observer One",
            tier="observer",
            scopes=["world.read", "commons.read"],
        )
        commons_only = world.runtime.external.create_connection(
            tenant_id="tenant-a",
            owner_id="owner-comm",
            display_name="Commons Only",
            tier="commons",
            scopes=["commons.read", "commons.write"],
        )
        asyncio.run(world.step())  # tick 1 spawns arrivals

        alice_id = int(
            world.store.scalar(
                "SELECT actor_id FROM external_agent_connections WHERE id=?",
                (alice["connection"]["id"],),
            )
        )
        bob_id = int(
            world.store.scalar(
                "SELECT actor_id FROM external_agent_connections WHERE id=?",
                (bob["connection"]["id"],),
            )
        )
        native_id = int(
            world.store.scalar(
                "SELECT id FROM agents WHERE alive=1 AND kind='citizen' AND id NOT IN (?,?) ORDER BY id LIMIT 1",
                (alice_id, bob_id),
            )
        )
        # Deliver a private message from native_id to Alice on tick 1, and another to Bob.
        executor = ActionExecutor(world.economy)
        res_alice = executor.execute_actions(
            1,
            native_id,
            [{
                "type": "send_message",
                "audience": {"kind": "direct", "agent_ids": [alice_id]},
                "subject": "Private note for Alice",
                "body": "Alice-only offer details",
            }],
        )
        assert res_alice[0]["ok"], res_alice
        res_bob = executor.execute_actions(
            1,
            native_id,
            [{
                "type": "send_message",
                "audience": {"kind": "direct", "agent_ids": [bob_id]},
                "subject": "Private note for Bob",
                "body": "Bob-only secret details",
            }],
        )
        assert res_bob[0]["ok"], res_bob
        # Advance to tick 2 so INBOX_DELIVERY delivers both messages (deliver_at_tick=2).
        asyncio.run(world.step())

        app = create_app(world)
        tc = TestClient(app)

        # Rejection checks: observer has no actor -> 409; commons_only lacks world.read -> 403.
        obs_headers = {"Authorization": f"Bearer {observer['credential']['token']}"}
        assert tc.get("/api/v2/agent/inbox", headers=obs_headers).status_code == 409
        obs_tools = tc.post(
            "/mcp",
            headers=obs_headers,
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        ).json()["result"]["tools"]
        obs_tool_names = {t["name"] for t in obs_tools}
        assert "ae_events_list" in obs_tool_names
        assert "ae_inbox_read" not in obs_tool_names

        comm_headers = {"Authorization": f"Bearer {commons_only['credential']['token']}"}
        assert tc.get("/api/v2/agent/inbox", headers=comm_headers).status_code == 403

        # Authorized self-inbox & events via both REST and MCP SDKs using TestClient ASGI transport.
        transport = httpx.ASGITransport(app=app)
        # Wrap async ASGI transport via TestClient for sync SDK clients:
        alice_token = alice["credential"]["token"]
        alice_headers = {"Authorization": f"Bearer {alice_token}"}
        rest_inbox = tc.get("/api/v2/agent/inbox", headers=alice_headers)
        assert rest_inbox.status_code == 200
        inbox_payload = rest_inbox.json()
        assert inbox_payload["version"] == "ae.inbox.v1"
        assert inbox_payload["actor_id"] == alice_id
        assert inbox_payload["untrusted_world_data"] is True
        assert [m["subject"] for m in inbox_payload["messages"]] == ["Private note for Alice"]
        assert "Bob-only" not in json.dumps(inbox_payload)
        assert isinstance(inbox_payload["directory"], list)

        # Verify HTTP GET stayed strictly read-only (no read_tick mutated yet).
        assert world.store.scalar(
            "SELECT read_tick FROM comm_deliveries WHERE recipient_agent_id=?",
            (alice_id,),
        ) is None

        # Verify MCP ae_inbox_read and ae_events_list return matching authorized data.
        mcp_inbox_resp = tc.post(
            "/mcp",
            headers=alice_headers,
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "ae_inbox_read", "arguments": {"limit": 5}},
            },
        ).json()
        mcp_inbox = mcp_inbox_resp["result"]["structuredContent"]
        assert [m["subject"] for m in mcp_inbox["messages"]] == ["Private note for Alice"]

        mcp_events_resp = tc.post(
            "/mcp",
            headers=alice_headers,
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "ae_events_list", "arguments": {"cursor": 0, "limit": 10}},
            },
        ).json()
        mcp_events = mcp_events_resp["result"]["structuredContent"]
        assert "events" in mcp_events and isinstance(mcp_events["cursor"], int)

        # Verify Python SDK methods exist and talk to the right paths/tools.
        rest_calls: list[tuple[str, str]] = []

        def rest_handler(req: httpx.Request) -> httpx.Response:
            rest_calls.append((req.method, req.url.path))
            r = tc.request(req.method, str(req.url), headers=dict(req.headers), content=req.content)
            return httpx.Response(r.status_code, content=r.content, headers=dict(r.headers))

        with AgentEconomyClient("http://testserver", alice_token, transport=httpx.MockTransport(rest_handler)) as c:
            sdk_inbox = c.inbox(limit=5)
            assert [m["subject"] for m in sdk_inbox["messages"]] == ["Private note for Alice"]
        assert ("GET", "/api/v2/agent/inbox") in rest_calls

        with McpAgentClient("http://testserver/mcp", alice_token, transport=httpx.MockTransport(rest_handler)) as m:
            sdk_mcp_inbox = m.inbox(limit=5)
            sdk_mcp_events = m.events(cursor=0, limit=5)
            assert [x["subject"] for x in sdk_mcp_inbox["messages"]] == ["Private note for Alice"]
            assert isinstance(sdk_mcp_events["events"], list)

        # Alice submits a reply for target_tick=3; MORNING persists read_context_key deterministically.
        turn = tc.get("/api/v2/agent/turn", headers=alice_headers).json()
        reply_item = next(
            item for item in turn["action_catalog"] if item["type"] == "reply_message"
        )
        parent_id = next(
            f["default"] for f in reply_item["fields"] if f["name"] == "parent_message_id"
        )
        submit = tc.post(
            "/api/v2/agent/actions",
            headers=alice_headers,
            json={
                "target_tick": turn["target_tick"],
                "observed_projection_hash": turn["projection_hash"],
                "idempotency_key": "alice-reply-1",
                "action": {
                    "type": "reply_message",
                    "variant": reply_item["variant"],
                    "parent_message_id": parent_id,
                    "body": "Thanks, I received your note.",
                },
            },
        )
        assert submit.status_code == 202
        assert submit.json()["status"] == "queued"

        asyncio.run(world.step())  # tick 3 executes Alice's reply and persists read context
        assert world.store.scalar(
            "SELECT read_tick FROM comm_deliveries WHERE recipient_agent_id=?",
            (alice_id,),
        ) == 3
        assert world.store.scalar(
            "SELECT COUNT(*) FROM events WHERE tick=3 AND kind='communication_read_context' AND subject_id=?",
            (alice_id,),
        ) == 1
        # Bob was offline (missed wake) so Bob's unread mail stays unread!
        assert world.store.scalar(
            "SELECT read_tick FROM comm_deliveries WHERE recipient_agent_id=?",
            (bob_id,),
        ) is None
        ok, rec = world.economy.ledger.reconcile()
        assert ok and rec["grand_sum_cents"] == 0
    finally:
        world.close()


def test_external_direct_message_and_reply_read_context_replays_exact(tmp_path):
    source_path = tmp_path / "mail_replay_src.db"
    world = _make_world(tmp_path, semantics=AGENT_HARNESS_SEMANTICS_VERSION,
                        name="mail_src", db_path=source_path)
    try:
        alice = _create_actor(world, owner="owner-alice", name="External Alice", wake_interval_ticks=1)
        bob = _create_actor(world, owner="owner-bob", name="External Bob", wake_interval_ticks=1)
        asyncio.run(world.step())  # tick 1: spawn arrivals

        alice_id = int(
            world.store.scalar(
                "SELECT actor_id FROM external_agent_connections WHERE id=?",
                (alice["connection"]["id"],),
            )
        )
        bob_id = int(
            world.store.scalar(
                "SELECT actor_id FROM external_agent_connections WHERE id=?",
                (bob["connection"]["id"],),
            )
        )
        # Ensure Bob has at least one known contact (his social tie partner) and Alice receives a message.
        app = create_app(world)
        tc = TestClient(app)
        bob_headers = {"Authorization": f"Bearer {bob['credential']['token']}"}
        alice_headers = {"Authorization": f"Bearer {alice['credential']['token']}"}

        # Pick an existing contact from Bob's directory (no manual DB edits so replay starts identically).
        bob_turn = tc.get("/api/v2/agent/turn", headers=bob_headers).json()
        send_entry = next(
            (
                item for item in bob_turn["action_catalog"]
                if item["type"] == "send_message"
                and item.get("variant") != "public"
                and item.get("enabled", True)
            ),
            None,
        )
        assert send_entry is not None
        send_action = {
            **dict(send_entry["action"]),
            "subject": "Market check",
            "body": "How are local wages looking today?",
        }
        resp = tc.post(
            "/api/v2/agent/actions",
            headers=bob_headers,
            json={
                "target_tick": bob_turn["target_tick"],
                "observed_projection_hash": bob_turn["projection_hash"],
                "idempotency_key": "bob-send-1",
                "action": send_action,
            },
        )
        assert resp.status_code == 202 and resp.json()["status"] == "queued"

        # Alice submits a valid action on tick 2 too so both actors exercise replay.
        alice_turn = tc.get("/api/v2/agent/turn", headers=alice_headers).json()
        resp2 = tc.post(
            "/api/v2/agent/actions",
            headers=alice_headers,
            json={
                "target_tick": alice_turn["target_tick"],
                "observed_projection_hash": alice_turn["projection_hash"],
                "idempotency_key": "alice-hold-1",
                "action": {"type": "do_nothing"},
            },
        )
        assert resp2.status_code == 202 and resp2.json()["status"] == "queued"

        asyncio.run(world.step())  # tick 2: execute Bob's direct message & Alice's hold
        asyncio.run(world.step())  # tick 3: deliver direct message
        world.store.commit()
        ok, rec = world.economy.ledger.reconcile()
        assert ok and rec["grand_sum_cents"] == 0
    finally:
        world.close()

    replay_path = tmp_path / "mail_replay_dst.db"
    replay_world = _make_world(tmp_path, semantics=AGENT_HARNESS_SEMANTICS_VERSION,
                               name="mail_dst", db_path=replay_path,
                               replay_source_path=str(source_path), replay=True)
    try:
        for _ in range(3):
            asyncio.run(replay_world.step())
        replay_world.store.commit()
        ok, rec = replay_world.economy.ledger.reconcile()
        assert ok and rec["grand_sum_cents"] == 0
    finally:
        replay_world.close()

    report = verify_replay(str(source_path), str(replay_path))
    assert report["exact"], report.get("differences")


def test_grounded_evening_conversations_allow_first_person_and_block_offworld_under_semantics27(tmp_path):
    world = _make_world(tmp_path, semantics=AGENT_HARNESS_SEMANTICS_VERSION, name="evening27")
    try:
        agent_ids = [
            int(row["id"])
            for row in world.store.query(
                "SELECT id FROM agents WHERE alive=1 AND kind='citizen' ORDER BY id LIMIT 2"
            )
        ]
        world.store.execute(
            "UPDATE agents SET population_tier='core' WHERE id IN (?,?)",
            (agent_ids[0], agent_ids[1]),
        )
        world.store.commit()

        grounded_first_person = "I am watching my checking account closely while food prices settle."
        seen_contexts: list[dict] = []

        async def provider_completion(request, **kwargs):
            seen_contexts.append(dict(request.context))
            if len(seen_contexts) == 1:
                return SimpleNamespace(parsed={"text": grounded_first_person, "rumor_bank": None})
            return SimpleNamespace(
                parsed={"text": "I saw it on LinkedIn and called my attorneys.", "rumor_bank": None}
            )

        world.conversations.gw.complete = provider_completion
        asyncio.run(world.conversations._converse(1, agent_ids[0], agent_ids[1]))

        assert "speaker_state" in seen_contexts[0]
        assert "speaker_memories" in seen_contexts[0]
        conv_id = world.store.scalar("SELECT id FROM conversations ORDER BY id DESC LIMIT 1")
        transcript = [
            dict(row)
            for row in world.store.query(
                "SELECT agent_id, text FROM messages WHERE conv_id=? ORDER BY seq",
                (conv_id,),
            )
        ]
        # First turn's grounded first-person line is kept verbatim (NOT overwritten!).
        assert transcript[0]["text"] == grounded_first_person
        # Second turn's off-world LinkedIn/attorneys line is still rejected and replaced.
        assert "LinkedIn" not in transcript[1]["text"]
        assert "attorneys" not in transcript[1]["text"]
    finally:
        world.close()

    # Legacy static helper contract remains intact when grounded_persona=False.
    assert Conversations._has_ungrounded_detail("I am watching my checking account closely.")
    assert not Conversations._has_ungrounded_detail(
        "I am watching my checking account closely.", grounded_persona=True
    )
    assert Conversations._has_ungrounded_detail(
        "I saw it on LinkedIn and called my attorneys.", grounded_persona=True
    )


def test_conservative_policy_reads_canonical_actor_and_metrics_reserve_ratio():
    policy = _builtin_policy("conservative")
    turn = {
        "observations": {
            "actor": {"id": 45, "name": "Alice"},
            "metrics": {
                "bank_reserve_ratio:1": 0.04,
                "bank_reserve_ratio:2": 0.22,
            },
        },
        "action_catalog": [
            {
                "type": "move_deposits",
                "enabled": True,
                "fields": [
                    {
                        "name": "to_bank_id",
                        "kind": "select",
                        "options": [{"value": 2, "label": "Safe Bank"}],
                    }
                ],
            }
        ],
    }
    decision = policy(turn)
    assert decision.action == {"type": "move_deposits", "to_bank_id": 2}


def test_workforce_recovery_never_acts_for_external_citizen_on_skipped_wake(tmp_path):
    world = _make_world(tmp_path, semantics=AGENT_HARNESS_SEMANTICS_VERSION, name="wfrec")
    try:
        world.config["firms"]["workforce_recovery_operational_activation_tick"] = 1
        created = _create_actor(world, name="Recovery Guard Citizen", wake_interval_ticks=3)
        world._spawn_due_arrivals(1)
        actor_id = int(
            world.store.scalar(
                "SELECT actor_id FROM external_agent_connections WHERE id=?",
                (created["connection"]["id"],),
            )
        )
        firm = world.store.query_one(
            "SELECT id, founder_agent_id FROM firms WHERE status IN ('private','listed') "
            "AND lower(COALESCE(sector,'')) NOT IN ('health','insurance') ORDER BY id LIMIT 1"
        )
        assert firm is not None
        firm_id = int(firm["id"])
        founder_id = int(firm["founder_agent_id"])
        job_id = world.store.insert(
            "jobs",
            tick=1,
            firm_id=firm_id,
            title="Analyst",
            wage_cents=4000,
            status="open",
        )
        app_id = world.store.insert(
            "applications",
            tick=1,
            job_id=job_id,
            agent_id=actor_id,
            state="negotiating",
        )
        world.store.insert(
            "job_offers",
            tick=1,
            application_id=app_id,
            proposer_agent_id=founder_id,
            wage_cents=4500,
            status="pending",
        )
        world.store.commit()

        # Tick 1 is an off-wake tick for wake_interval_ticks=3; recovery must not accept for actor_id.
        decisions = asyncio.run(world.runtime.decide_all(1))
        assert not any(int(d["agent_id"]) == actor_id for d in decisions)
    finally:
        world.close()


def test_external_turn_does_not_mark_newly_delivered_same_tick_mail_read(tmp_path):
    """Mail delivered in tick T's INBOX_DELIVERY must stay unread if the actor
    already submitted their tick-T turn before tick T ran."""
    world = _make_world(tmp_path, semantics=AGENT_HARNESS_SEMANTICS_VERSION, name="same_tick_mail")
    try:
        alice = _create_actor(world, owner="owner-a", name="Daily External", wake_interval_ticks=1)
        asyncio.run(world.step())  # tick 1: spawn arrival
        alice_id = int(
            world.store.scalar(
                "SELECT actor_id FROM external_agent_connections WHERE id=?",
                (alice["connection"]["id"],),
            )
        )
        native_id = int(
            world.store.scalar(
                "SELECT id FROM agents WHERE alive=1 AND kind='citizen' AND id<>? ORDER BY id LIMIT 1",
                (alice_id,),
            )
        )
        # Native sends a direct message on tick 1 -> due in INBOX_DELIVERY of tick 2.
        executor = ActionExecutor(world.economy)
        res = executor.execute_actions(
            1,
            native_id,
            [{
                "type": "send_message",
                "audience": {"kind": "direct", "agent_ids": [alice_id]},
                "subject": "Arrives on tick 2",
                "body": "Important note delivered during tick 2.",
            }],
        )
        assert res[0]["ok"], res

        # Before tick 2 starts, Alice reads inbox (empty) and submits her tick-2 action.
        service = world.runtime.external
        auth = service.authenticate(alice["credential"]["token"], rate_limit=False)
        assert service.inbox(auth)["messages"] == []
        turn2 = service.turn(auth)
        assert turn2["target_tick"] == 2
        service.submit_action(auth, {
            "target_tick": 2,
            "action": {"type": "do_nothing"},
            "observed_projection_hash": turn2["projection_hash"],
            "idempotency_key": "daily-tick-2",
        })

        # Step tick 2: INBOX_DELIVERY delivers the message at delivery_tick=2, then MORNING runs.
        asyncio.run(world.step())

        # Message delivered on tick 2 MUST still be unread and visible in inbox()!
        read_tick_after_2 = world.store.scalar(
            "SELECT read_tick FROM comm_deliveries WHERE recipient_agent_id=?",
            (alice_id,),
        )
        assert read_tick_after_2 is None
        inbox_after_2 = service.inbox(auth)
        assert [m["subject"] for m in inbox_after_2["messages"]] == ["Arrives on tick 2"]

        # Now Alice submits for tick 3 after observing the mail -> tick 3 marks it read.
        turn3 = service.turn(auth)
        assert turn3["target_tick"] == 3
        service.submit_action(auth, {
            "target_tick": 3,
            "action": {"type": "do_nothing"},
            "observed_projection_hash": turn3["projection_hash"],
            "idempotency_key": "daily-tick-3",
        })
        asyncio.run(world.step())

        read_tick_after_3 = world.store.scalar(
            "SELECT read_tick FROM comm_deliveries WHERE recipient_agent_id=?",
            (alice_id,),
        )
        assert read_tick_after_3 == 3
        assert service.inbox(auth)["messages"] == []
    finally:
        world.close()


def test_grounded_speaker_state_uses_primary_checking_account_after_move_deposits(tmp_path):
    """After move_deposits, _grounded_speaker_state must report the destination bank
    and balance from agents.checking_account_id rather than the emptied source account."""
    cfg = load_config("runs/world-os-external.yaml")
    cfg["engine_semantics_version"] = AGENT_HARNESS_SEMANTICS_VERSION
    cfg["population"]["size"] = 4
    cfg["firms"]["count"] = 2
    cfg["firms"]["listed"] = 1
    cfg["banks"]["count"] = 2
    cfg["checkpoint_every"] = 0
    cfg["checkpoint_dir"] = str(tmp_path / "checkpoints_banks")
    store = Store(str(tmp_path / "banks.db"))
    store.init_run_meta("banks-grounding", 42, cfg)
    world = World(store, cfg)
    world.initialize()
    try:
        banks = world.store.query("SELECT id, name FROM banks WHERE status='open' ORDER BY id")
        assert len(banks) >= 2
        agent = world.store.query_one(
            "SELECT a.id, a.checking_account_id, acc.bank_id "
            "FROM agents a JOIN accounts acc ON acc.id=a.checking_account_id "
            "WHERE a.alive=1 AND a.kind='citizen' AND acc.balance_cents > 0 ORDER BY a.id LIMIT 1"
        )
        assert agent is not None
        aid = int(agent["id"])
        src_bank_id = int(agent["bank_id"])
        dest_bank = next(b for b in banks if int(b["id"]) != src_bank_id)
        dest_bank_id = int(dest_bank["id"])
        dest_bank_name = str(dest_bank["name"])

        executor = ActionExecutor(world.economy)
        res = executor.execute_actions(1, aid, [{"type": "move_deposits", "to_bank_id": dest_bank_id}])
        assert res[0]["ok"], res

        grounded = world.conversations._grounded_speaker_state(aid, 1)
        assert grounded["state"]["bank_name"] == dest_bank_name
        assert grounded["state"]["checking_balance_cents"] > 0
    finally:
        world.close()
