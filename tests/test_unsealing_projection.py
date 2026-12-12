"""Tests for pure projection-layer Unsealing and enriched Causal Receipts (MW-43)."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from causal import CausalLinkService
from communications.delivery import CommunicationDelivery
from communications.policy import AccessBasis, CommunicationPolicy, MessageField, Principal, unseal_lag_from_config
from communications.projections import AgentKnowledgeProjection
from engine.actions import ActionExecutor
from world.replay_verify import verify_replay
from hosted.app import create_hosted_app
from hosted.artifacts import FilesystemArtifactStore
from hosted.supervisor import HostedRunSupervisor
from run import open_run
from server.projections import build_envelope
from server.projections.transport import hello_message, projection_delta_message
from server.v2_api import install_v2_routes
from tests.conftest import make_agent, make_bank
from tests.test_hosted_app import FakeAuth, NOW, TENANT_A, csrf_headers, login
from tests.test_hosted_supervisor import tiny_profile
from tests.test_hosted_worker_isolation import UnifiedCatalog


def _build_unsealing_app(economy, tmp_path: Path, *, unseal_lag_ticks: int | None, hosted_safe: bool = False):
    comm_cfg = {}
    if unseal_lag_ticks is not None:
        comm_cfg["unseal_lag_ticks"] = unseal_lag_ticks
    economy.config.update({
        "engine_semantics_version": 8,
        "communications": comm_cfg,
        "operator_workspace": {
            "path": str(tmp_path / "operator.db"),
            "csrf_token": "test-csrf",
        },
    })
    economy.store.set_meta(
        tick=6, status="paused", phase="FINALIZE",
        config_json=json.dumps(economy.config, sort_keys=True),
    )
    bank_id = make_bank(economy)
    sender_id, sender_acct = make_agent(
        economy, bank_id, name="Alice", role="supplier_officer", population_tier="core", cash=50_000,
    )
    recipient_id, recip_acct = make_agent(
        economy, bank_id, name="Bob", population_tier="core", cash=25_000,
    )
    outside_id, _ = make_agent(
        economy, bank_id, name="Carol", population_tier="core", cash=25_000,
    )

    executor = ActionExecutor(economy)
    # Private message sent at tick 2, delivered at tick 3 -> unseals at tick 5 when lag=3.
    private = executor.execute_action(2, sender_id, {
        "type": "send_message",
        "audience": {"kind": "direct", "agent_ids": [recipient_id]},
        "subject": "Bank 1 liquidity whisper",
        "body": "Move funds before day 6; Bank 1 reserves look thin.",
    })
    # Recent private message sent at tick 5, delivered at tick 6 -> still sealed at tick 6 when lag=3.
    recent_private = executor.execute_action(5, sender_id, {
        "type": "send_message",
        "audience": {"kind": "direct", "agent_ids": [recipient_id]},
        "subject": "Fresh private note",
        "body": "Keep this quiet until day 8.",
    })
    # Public message sent at tick 2, published at tick 3.
    public = executor.execute_action(2, sender_id, {
        "type": "send_message",
        "audience": {"kind": "public"},
        "subject": "Public bulletin",
        "body": "Market opens at dawn.",
    })
    delivery = CommunicationDelivery(economy.store, economy.config)
    delivery.deliver_due(3)
    delivery.deliver_due(6)

    # Link a downstream belief and balanced ledger transfer from Bob's memory so causal receipts are rich.
    mem_row = economy.store.query_one(
        "SELECT memory_id FROM comm_deliveries WHERE message_id=? AND recipient_agent_id=?",
        (private["message_id"], recipient_id),
    )
    assert mem_row is not None and mem_row["memory_id"] is not None
    memory_id = int(mem_row["memory_id"])
    belief_id = economy.store.insert(
        "beliefs",
        agent_id=recipient_id,
        key=f"trust:bank:{bank_id}",
        value=0.25,
        updated_tick=4,
    )
    proposal_id = economy.store.insert(
        "action_proposals",
        tick=4,
        actor_id=recipient_id,
        action_type="move_deposits",
        payload_json=json.dumps({"from_bank_id": bank_id, "amount_cents": 12_500}),
        validation_status="executed",
        result_json=json.dumps({"ok": True, "amount_cents": 12_500}),
    )
    txn_id = economy.ledger.transfer(4, recip_acct, sender_acct, 12_500, "bank_run_transfer", "precautionary transfer")
    links = CausalLinkService(economy.store)
    links.create(
        "memory", memory_id,
        "belief", belief_id,
        "triggered", "engine",
        created_tick=4,
    )
    links.create(
        "belief", belief_id,
        "action_proposal", proposal_id,
        "motivated", "actor_claim",
        created_tick=4,
        actor_agent_id=recipient_id,
        confidence=0.85,
        method="test_belief_motivation",
    )
    links.create(
        "action_proposal", proposal_id,
        "ledger_transaction", txn_id,
        "settled", "engine",
        created_tick=4,
    )

    economy.store.execute(
        "INSERT OR IGNORE INTO projection_commits (tick,phase,domains_json) "
        "VALUES (6,'FINALIZE','[\"summary\",\"events\",\"communications\"]')"
    )
    economy.store.commit()

    world = SimpleNamespace(store=economy.store, config=economy.config, economy=economy)
    controller = SimpleNamespace(hosted_safe=hosted_safe)
    app = FastAPI()
    install_v2_routes(app, world, controller)
    return app, {
        "private_id": int(private["message_id"]),
        "recent_private_id": int(recent_private["message_id"]),
        "public_id": int(public["message_id"]),
        "memory_id": memory_id,
        "belief_id": int(belief_id),
        "proposal_id": int(proposal_id),
        "txn_id": int(txn_id),
        "sender_id": sender_id,
        "recipient_id": recipient_id,
        "outside_id": outside_id,
    }


def test_unseal_lag_from_config_validates_strictly() -> None:
    assert unseal_lag_from_config(None) is None
    assert unseal_lag_from_config({}) is None
    assert unseal_lag_from_config({"communications": {}}) is None
    assert unseal_lag_from_config({"communications": {"unseal_lag_ticks": None}}) is None
    assert unseal_lag_from_config({"communications": {"unseal_lag_ticks": 0}}) is None
    assert unseal_lag_from_config({"communications": {"unseal_lag_ticks": -3}}) is None
    assert unseal_lag_from_config({"communications": {"unseal_lag_ticks": True}}) is None
    assert unseal_lag_from_config({"communications": {"unseal_lag_ticks": "bad"}}) is None
    assert unseal_lag_from_config({"communications": {"unseal_lag_ticks": 3}}) == 3


def test_default_deny_unchanged_when_unsealing_disabled(economy, tmp_path: Path) -> None:
    app, ctx = _build_unsealing_app(economy, tmp_path, unseal_lag_ticks=None)
    try:
        with TestClient(app) as client:
            # Private messages stay 404 for ordinary observers even after many ticks.
            assert client.get(f"/api/v2/communications/messages/{ctx['private_id']}").status_code == 404
            assert client.get(f"/api/v2/communications/messages/{ctx['recent_private_id']}").status_code == 404

            # Legacy communications/summary preserves exact 3-key shape when unsealing is off.
            summary = client.get("/api/v2/communications/summary").json()["data"]
            assert summary == {"total": 3, "published": 1, "private_total": 2}

            # Dedicated unsealing endpoint explicitly reports disabled with zero leaked items.
            unsealing = client.get("/api/v2/communications/unsealing").json()["data"]
            assert unsealing["unsealing_enabled"] is False
            assert unsealing["unseal_lag_ticks"] is None
            assert unsealing["items"] == []
            assert unsealing["sealed_private_total"] == 2
            assert unsealing["unsealed_total"] == 0

            # Causal query rooted at private message returns 404.
            causal = client.get(f"/api/v2/causal/message/{ctx['private_id']}")
            assert causal.status_code == 404
    finally:
        app.state.operator_workspace.close()


def test_unsealing_enforces_lag_unlocks_receipts_and_keeps_view_key_consistent(economy, tmp_path: Path) -> None:
    app, ctx = _build_unsealing_app(economy, tmp_path, unseal_lag_ticks=3)
    try:
        with TestClient(app) as client:
            # Before lag expires (ticks 2, 3, 4), private message sent at tick 2 stays sealed (404).
            for sealed_tick in (2, 3, 4):
                resp = client.get(
                    f"/api/v2/communications/messages/{ctx['private_id']}",
                    params={"tick": sealed_tick},
                )
                assert resp.status_code == 404
                sum_data = client.get(
                    "/api/v2/communications/summary", params={"tick": sealed_tick},
                ).json()["data"]
                assert sum_data["unsealing_enabled"] is True
                assert sum_data["unseal_lag_ticks"] == 3
                assert sum_data["unsealed_total"] == 0
                assert sum_data["sealed_private_total"] == 1
                assert sum_data["next_unseal_tick"] == 5

            # At tick 5 (5 - 2 >= 3), private message #1 unseals; private message #2 (created tick 5) stays sealed.
            unsealed_msg = client.get(
                f"/api/v2/communications/messages/{ctx['private_id']}",
                params={"tick": 5},
            )
            assert unsealed_msg.status_code == 200, unsealed_msg.text
            msg_data = unsealed_msg.json()["data"]
            assert msg_data["access_basis"] == AccessBasis.PUBLIC_UNSEALING.value
            assert msg_data["unsealed_at_tick"] == 5
            assert msg_data["body_text"] == "Move funds before day 6; Bank 1 reserves look thin."
            assert msg_data["audience"] == [{"kind": "direct", "agent_id": ctx["recipient_id"]}]
            assert len(msg_data["deliveries"]) == 1
            assert msg_data["deliveries"][0]["recipient_agent_id"] == ctx["recipient_id"]

            # Recent private message sent at tick 5 is still sealed at tick 6 (6 - 5 < 3).
            still_sealed = client.get(
                f"/api/v2/communications/messages/{ctx['recent_private_id']}",
                params={"tick": 6},
            )
            assert still_sealed.status_code == 404

            # Unsealing feed at tick 6 returns message #1 with enriched causal receipt and countdown for #2.
            feed_env = client.get("/api/v2/communications/unsealing", params={"tick": 6}).json()
            feed = feed_env["data"]
            assert feed["unsealing_enabled"] is True
            assert feed["unseal_lag_ticks"] == 3
            assert feed["unsealed_total"] == 1
            assert feed["sealed_private_total"] == 1
            assert feed["next_unseal_tick"] == 8
            assert len(feed["items"]) == 1
            dossier = feed["items"][0]
            assert dossier["id"] == ctx["private_id"]
            assert dossier["untrusted_world_data"] is True
            assert dossier["recipients"][0]["name"] == "Bob"

            receipt = dossier["receipt"]
            assert receipt["has_causal_chain"] is True
            assert receipt["ledger_total_cents"] == 12_500
            step_kinds = [step["kind"] for step in receipt["chain_steps"]]
            assert step_kinds == ["message", "memory", "belief", "action_proposal", "ledger_transaction"]
            txn_step = receipt["chain_steps"][-1]
            assert txn_step["amount_cents"] == 12_500
            assert txn_step["currency_code"] == "USD"
            assert txn_step["authority"] == "engine"

            # Direct causal projection enriches message, memory, belief, and ledger_transaction rows,
            # and deduplicates causal edges (never emitting the same edge ID twice across endpoints).
            causal_env = client.get(
                f"/api/v2/causal/message/{ctx['private_id']}", params={"tick": 6, "depth": 4},
            ).json()
            edge_ids = [int(e["id"]) for e in causal_env["data"]["edges"]]
            assert len(edge_ids) == len(set(edge_ids)), f"Duplicate causal edge IDs: {edge_ids}"
            rows_by_kind = {row["kind"]: row for row in causal_env["data"]["semantic_rows"]}
            assert rows_by_kind["message"]["sender_name"] == "Alice"
            assert "Bank 1" in rows_by_kind["memory"]["excerpt"]
            assert rows_by_kind["belief"]["key"].startswith("trust:bank:")
            assert rows_by_kind["ledger_transaction"]["amount_cents"] == 12_500
            assert receipt["ledger_totals_by_currency"] == {"USD": 12_500}

            # M1 regression: unlinked observation/decision memories never leak text excerpts via /causal/memory/{id}.
            reasoning_mem_id = economy.store.insert(
                "memories",
                agent_id=ctx["recipient_id"],
                tick=4,
                kind="observation",
                text="I decided: secret private reasoning mentioning sealed rumor canary-999",
                importance=1.0,
            )
            economy.store.commit()
            mem_causal = client.get(f"/api/v2/causal/memory/{reasoning_mem_id}", params={"tick": 6})
            assert mem_causal.status_code == 200
            mem_sem = mem_causal.json()["data"]["semantic_rows"][0]
            assert mem_sem["label"] == "memory"
            assert "excerpt" not in mem_sem
            assert "canary-999" not in json.dumps(mem_causal.json())

            # M2 regression: historical tick=5 receipt stays byte-identical after later read_tick and belief overwrite.
            before_unseal_t5 = client.get("/api/v2/communications/unsealing", params={"tick": 5}).json()
            assert before_unseal_t5["data"]["items"][0]["recipients"][0]["read_tick"] is None
            economy.store.execute(
                "UPDATE comm_deliveries SET read_tick=6, read_context_key='test-read-t6' "
                "WHERE message_id=? AND recipient_agent_id=?",
                (ctx["private_id"], ctx["recipient_id"]),
            )
            economy.store.execute(
                "UPDATE beliefs SET value=0.91, updated_tick=6 WHERE id=?",
                (ctx["belief_id"],),
            )
            economy.store.commit()
            after_unseal_t5 = client.get("/api/v2/communications/unsealing", params={"tick": 5}).json()
            # Future read_tick (6) must stay hidden at tick 5, and belief node must remain present without leaking future value 0.91.
            assert after_unseal_t5["data"]["items"][0]["recipients"][0]["read_tick"] is None
            after_steps = after_unseal_t5["data"]["items"][0]["receipt"]["chain_steps"]
            assert [s["kind"] for s in after_steps] == [
                "message", "memory", "belief", "action_proposal", "ledger_transaction",
            ]
            assert "0.91" not in json.dumps(after_unseal_t5)
            # Non-root steps never get mislabeled as root/engine/1.0.
            assert all(s["relation"] != "root" for s in after_steps[1:])
            # Belief order_key in tick=5 causal projection must not carry future tick 6.
            causal_t5 = client.get(
                f"/api/v2/causal/message/{ctx['private_id']}", params={"tick": 5, "depth": 4},
            ).json()
            belief_nodes_t5 = [n for n in causal_t5["data"]["nodes"] if n["kind"] == "belief"]
            assert belief_nodes_t5 and belief_nodes_t5[0]["tick"] == 4
            assert str(belief_nodes_t5[0]["order_key"]).startswith("000000000004:")
            # Future edge (tick 6) connecting a tick-4 transaction must not leak into tick=5 receipt or totals.
            old_txn_id = economy.ledger.transfer(
                4,
                int(economy.store.scalar("SELECT checking_account_id FROM agents WHERE id=?", (ctx["recipient_id"],))),
                int(economy.store.scalar("SELECT checking_account_id FROM agents WHERE id=?", (ctx["sender_id"],))),
                99_900,
                "unrelated_early_transfer",
                "linked later",
            )
            CausalLinkService(economy.store).create(
                "action_proposal", ctx["proposal_id"],
                "ledger_transaction", old_txn_id,
                "settled", "engine",
                created_tick=6,
            )
            economy.store.commit()
            t5_after_future_edge = client.get("/api/v2/communications/unsealing", params={"tick": 5}).json()
            assert t5_after_future_edge["data"]["items"][0]["receipt"]["ledger_totals_by_currency"] == {"USD": 12_500}
            assert str(old_txn_id) not in {
                str(s["id"]) for s in t5_after_future_edge["data"]["items"][0]["receipt"]["chain_steps"]
                if s["kind"] == "ledger_transaction"
            }
            # At tick 6, the tick-6 read_tick becomes visible.
            at_t6 = client.get("/api/v2/communications/unsealing", params={"tick": 6}).json()
            assert at_t6["data"]["items"][0]["recipients"][0]["read_tick"] == 6

            # Cross-bank transfer: reserve-settlement legs must not double-count amount_cents in causal receipts.
            bank2_id = make_bank(economy, name="Second Bank")
            recip2_id, recip2_acct = make_agent(
                economy, bank2_id, name="Dana", population_tier="core", cash=10_000,
            )
            cross_txn_id = economy.ledger.transfer(
                4,
                int(economy.store.scalar("SELECT checking_account_id FROM agents WHERE id=?", (ctx["recipient_id"],))),
                recip2_acct,
                7_500,
                "cross_bank_transfer",
                "two-bank transfer with reserve settlement",
            )
            economy.store.commit()
            cross_causal = client.get(
                f"/api/v2/causal/ledger_transaction/{cross_txn_id}", params={"tick": 6, "depth": 1},
            ).json()
            assert cross_causal["data"]["semantic_rows"][0]["amount_cents"] == 7_500

            # In-world agent projection NEVER leaks unsealed messages to outsiders, even if lag is passed.
            outside_inbox = AgentKnowledgeProjection(economy.store, economy.config).build(ctx["outside_id"], 6)
            assert outside_inbox["items"] == []
            for outside_principal in (
                Principal(f"agent:{ctx['outside_id']}", agent_id=ctx["outside_id"]),
                Principal(f"agent:{ctx['outside_id']}", agent_id=ctx["outside_id"], unseal_lag_ticks=1),
            ):
                assert not CommunicationPolicy(economy.store).can_read_field(
                    outside_principal, ctx["private_id"], MessageField.BODY, 6,
                ).allowed

            # View keys stay identical across REST endpoints and WS transport so City projection validation passes.
            snap_env = client.get("/api/v2/snapshot", params={"tick": 6, "domains": "summary,communications"}).json()
            map_env = client.get("/api/v2/world-map", params={"tick": 6, "layers": "regions"}).json()
            act_env = client.get("/api/v2/city/activity", params={"tick": 6}).json()
            ws_hello = hello_message(economy.store, status="paused")
            ws_delta = projection_delta_message(economy.store, tick=6)
            assert len({
                feed_env["view_key"],
                snap_env["view_key"],
                map_env["view_key"],
                act_env["view_key"],
                ws_hello["view_key"],
                ws_delta["view_key"],
            }) == 1
            assert snap_env["data"]["communications"]["unsealed_total"] == 1
            assert ws_delta["payload"]["communications"]["unsealed_total"] == 1

            # Composite cursor pagination: a lower-id message that unseals LATER (tick 6) sorts before
            # a higher-id message that unseals EARLIER (tick 5). Page 2 must still return the higher-id message.
            higher_id_earlier = ActionExecutor(economy).execute_action(2, ctx["sender_id"], {
                "type": "send_message",
                "audience": {"kind": "direct", "agent_ids": [ctx["recipient_id"]]},
                "subject": "Higher ID earlier unseal",
                "body": "Delivered at tick 3, unseals at tick 5.",
            })
            CommunicationDelivery(economy.store, economy.config).deliver_due(3)
            economy.store.execute(
                "UPDATE comm_messages SET deliver_at_tick=6 WHERE id=?", (ctx["private_id"],),
            )
            economy.store.commit()
            page1 = client.get("/api/v2/communications/unsealing", params={"tick": 6, "limit": 1}).json()["data"]
            assert [item["id"] for item in page1["items"]] == [ctx["private_id"]]
            assert page1["truncated"] is True and page1["next_before_id"] == ctx["private_id"]
            page2 = client.get(
                "/api/v2/communications/unsealing",
                params={"tick": 6, "limit": 10, "before_id": page1["next_before_id"]},
            ).json()["data"]
            assert [item["id"] for item in page2["items"]] == [higher_id_earlier["message_id"]]
            assert page2["truncated"] is False and page2["next_before_id"] is None
    finally:
        app.state.operator_workspace.close()


def test_unsealing_is_pure_projection_and_preserves_exact_world_hash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import llm.gateway as llm_gateway

    class _FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 1, 1, tzinfo=tz or timezone.utc)

    # Freeze gateway wall-clock timestamps across the two independent live runs
    # so scripted llm_calls.latency_ms does not jitter between 0 ms and 1 ms
    # under host load while verify_replay keeps checking every column strictly.
    monkeypatch.setattr(llm_gateway, "datetime", _FixedDateTime)

    base_cfg = tiny_profile()
    base_cfg["engine_semantics_version"] = 8
    base_cfg["communications"] = {
        "autonomous_scripted_enabled": True,
        "autonomous_cadence_ticks": 1,
    }
    unsealed_cfg = json.loads(json.dumps(base_cfg))
    unsealed_cfg["communications"]["unseal_lag_ticks"] = 2

    store_a, world_a, _ = open_run(base_cfg, None, None, data_dir=tmp_path / "a")
    store_b, world_b, _ = open_run(unsealed_cfg, None, None, data_dir=tmp_path / "b")
    path_a = store_a.path
    path_b = store_b.path
    try:
        for _ in range(5):
            asyncio.run(world_a.step())
            asyncio.run(world_b.step())
    finally:
        world_a.close()
        world_b.close()
    proof = verify_replay(path_a, path_b)
    assert proof["exact"] is True, proof
    assert proof["source_hash"] == proof["replay_hash"]


def test_hosted_proxy_allows_read_only_unsealing_and_blocks_truth_and_agent_queries(tmp_path: Path) -> None:
    profile = tiny_profile()
    profile["engine_semantics_version"] = 8
    profile["communications"] = {
        "autonomous_scripted_enabled": True,
        "autonomous_cadence_ticks": 1,
        "unseal_lag_ticks": 2,
    }
    catalog = UnifiedCatalog()
    auth = FakeAuth(catalog)
    supervisor = HostedRunSupervisor(
        catalog,
        FilesystemArtifactStore(tmp_path / "artifacts"),
        work_root=tmp_path / "work",
        profiles={"unseal": profile},
        worker_mode="inprocess",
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
            created = client.post(
                f"/api/v2/tenants/{TENANT_A}/runs",
                json={"profile_slug": "unseal", "display_name": "Hosted Unsealing Run"},
                headers=headers,
            )
            assert created.status_code == 201, created.text
            run_id = created.json()["run_id"]
            for _ in range(4):
                step = client.post(
                    f"/api/v2/tenants/{TENANT_A}/runs/{run_id}/control",
                    json={"action": "step"},
                    headers=headers,
                )
                assert step.status_code == 200, step.text

            unsealing = client.get(
                f"/api/v2/tenants/{TENANT_A}/runs/{run_id}/world/v2/communications/unsealing",
            )
            assert unsealing.status_code == 200, unsealing.text
            payload = unsealing.json()
            assert payload["projection"] == "communications.unsealing"
            assert payload["data"]["unsealing_enabled"] is True
            assert payload["data"]["unseal_lag_ticks"] == 2

            for forbidden in (
                "v2/communications/threads?truth=true",
                "v2/communications/threads?agent_id=1",
                "v2/communications/threads?disclosure_case_id=1",
                "v2/communications/unsealing?truth=true",
                "v2/communications/unsealing?agent_id=1",
            ):
                blocked = client.get(f"/api/v2/tenants/{TENANT_A}/runs/{run_id}/world/{forbidden}")
                assert blocked.status_code == 403, f"{forbidden}: {blocked.status_code} {blocked.text}"

            # C1 regression: sealed communication bodies and 'I decided:' reasoning never leak through /world/agents/{id}.
            handle = supervisor._handles[run_id]
            assert handle.world is not None
            agents = handle.world.store.query("SELECT id FROM agents ORDER BY id LIMIT 2")
            sender_id, recip_id = int(agents[0]["id"]), int(agents[1]["id"])
            # Send a private message at tick 3 (deliver_at_tick=4) and deliver at current tick 4 so a
            # kind='communication' memory exists while still sealed (lag=2 -> unseals at tick 5).
            sealed_canary = "SEALED-PRIVATE-CANARY-7731"
            exec_res = ActionExecutor(handle.world.economy).execute_action(3, sender_id, {
                "type": "send_message",
                "audience": {"kind": "direct", "agent_ids": [recip_id]},
                "subject": "Sealed canary",
                "body": sealed_canary,
            })
            assert exec_res.get("ok") is True and exec_res.get("message_id"), exec_res
            CommunicationDelivery(handle.world.store, handle.world.config).deliver_due(4)
            handle.world.store.commit()
            handle.world.store.insert(
                "memories",
                agent_id=recip_id,
                tick=4,
                kind="summary",
                text=f"Daily summary: I decided to act on {sealed_canary}",
                importance=1.0,
            )
            handle.world.store.insert(
                "action_proposals",
                tick=4,
                actor_id=sender_id,
                action_type="send_message",
                rationale_summary=f"Private rationale mentioning {sealed_canary}",
                payload_json=json.dumps({"type": "send_message", "body": sealed_canary, "subject": "Secret"}),
                validation_status="accepted",
                result_json=json.dumps({"ok": True, "message_id": exec_res["message_id"]}),
            )
            handle.world.store.commit()
            raw_comm_mems = handle.world.store.query(
                "SELECT text FROM memories WHERE agent_id=? AND kind='communication' AND text LIKE ?",
                (recip_id, f"%{sealed_canary}%"),
            )
            assert raw_comm_mems, "Expected delivered sealed communication memory in SQLite"

            # Legacy /world/events in hosted mode must filter typed_decision payloads via observer_event_payload.
            handle.world.store.log_event(
                4,
                "typed_decision",
                {
                    "agent_id": recip_id,
                    "domains": ["banking"],
                    "evaluation": {
                        "state": {"memories": [f"Private msg: {sealed_canary}"]},
                    },
                },
                phase="EXECUTION",
                importance=1.0,
            )
            handle.world.store.commit()
            legacy_events = client.get(f"/api/v2/tenants/{TENANT_A}/runs/{run_id}/world/events")
            assert legacy_events.status_code == 200, legacy_events.text
            assert sealed_canary not in json.dumps(legacy_events.json())

            for target_agent_id in (recip_id, sender_id):
                agent_detail = client.get(
                    f"/api/v2/tenants/{TENANT_A}/runs/{run_id}/world/agents/{target_agent_id}"
                )
                assert agent_detail.status_code == 200, agent_detail.text
                body_payload = agent_detail.json()
                assert sealed_canary not in json.dumps(body_payload)
                assert not any(
                    str(m.get("text", "")).startswith("I decided:")
                    or str(m.get("kind", "")) in {"summary", "weekly_summary"}
                    for m in body_payload.get("memories", [])
                )
                assert all(a.get("rationale") is None for a in body_payload.get("recent_actions", []))
    finally:
        asyncio.run(supervisor.shutdown())
