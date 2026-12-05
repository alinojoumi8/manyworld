"""Phase 3C (MW-51): Endogenous Institutional Rule Evolution (Constitutional Sandbox).

Verifies all acceptance criteria:
1. Out-of-bounds, wrong-type, under-lagged, unknown, or non-conservation-safe
   rule proposals fail closed without mutating balances or institutional state.
2. Enacted revisions take effect at exact ``enacted_tick + effective_lag_ticks``,
   preserve zero-sum ledger conservation across Domain Packs, survive DB reload,
   and replay byte-exact across a 60-day multi-regime simulation.
3. ``causal_links`` traces unsealed lobbying DMs -> bill -> vote -> enactment ->
   rule revision -> macro shift while public projections keep sealed DMs hidden
   until ``unseal_lag_ticks`` elapses.
"""
from __future__ import annotations

import asyncio
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import yaml

from causal import CausalLinkService
from communications import CommunicationDelivery, CommunicationService
from engine.packs.constitutional_rules import (
    GovernableParameter,
    GovernableParameterRegistry,
    build_rule_revision_markers,
    list_rule_revisions,
)
from research.hashing import verify_hash_contract
from server.projections.workspaces import build_politics_law_workspace
from server.v2_api import install_v2_routes
from world.bootstrap import open_run, replay_headless
from world.replay_verify import verify_replay

REPO_ROOT = Path(__file__).resolve().parent.parent


def _constitutional_config(
    *,
    seed: int = 73,
    n_citizens: int = 24,
    unseal_lag_ticks: int = 3,
    shocks: list[dict] | None = None,
) -> dict:
    with open(REPO_ROOT / "runs" / "base.yaml", encoding="utf-8") as fh:
        cfg = deepcopy(yaml.safe_load(fh))
    cfg["engine_semantics_version"] = 20
    cfg["seed"] = seed
    cfg["ticks"] = 60
    cfg["citizens"] = {"n": n_citizens}
    cfg.setdefault("llm", {})["mock"] = True
    cfg.setdefault("political_model", {}).update(
        {
            "enabled": True,
            "constitutional_sandbox": True,
            "actor_bound_authorization": True,
        }
    )
    cfg.setdefault("communications", {}).update(
        {
            "enabled": True,
            "unseal_lag_ticks": unseal_lag_ticks,
        }
    )
    cfg.setdefault("living_world", {})["enabled"] = True
    cfg.setdefault("city", {})["enabled"] = True
    cfg.setdefault("cognition", {})["enabled"] = True
    if shocks is not None:
        cfg["shocks"] = list(shocks)
    return cfg


def _pass_bill_through_legislature(world, bill_id: int, tick: int) -> None:
    store = world.store
    politics = world.economy.politics
    committee_agents = [
        int(row["agent_id"])
        for row in store.query(
            "SELECT l.agent_id FROM committee_members cm "
            "JOIN legislators l ON l.id=cm.legislator_id "
            "JOIN bills b ON b.committee_id=cm.committee_id "
            "WHERE b.id=? ORDER BY l.seat_number",
            (bill_id,),
        )
    ]
    status = "committee"
    for agent_id in committee_agents:
        res = politics.committee_vote(tick, agent_id, bill_id, "yes")
        assert res["ok"], res
        status = res["status"]
        if status != "committee":
            break
    assert status == "floor_house"

    house_agents = [
        int(row["agent_id"])
        for row in store.query(
            "SELECT agent_id FROM legislators WHERE chamber='house' AND active=1 "
            "ORDER BY seat_number"
        )
    ]
    for agent_id in house_agents:
        res = politics.cast_vote(tick, agent_id, bill_id, "yes")
        assert res["ok"], res
        status = res["status"]
        if status == "floor_senate":
            break
    assert status == "floor_senate"

    senate_agents = [
        int(row["agent_id"])
        for row in store.query(
            "SELECT agent_id FROM legislators WHERE chamber='senate' AND active=1 "
            "ORDER BY seat_number"
        )
    ]
    for agent_id in senate_agents:
        res = politics.cast_vote(tick, agent_id, bill_id, "yes")
        assert res["ok"], res
        status = res["status"]
        if status == "executive":
            break
    assert status == "executive"


def test_registry_and_legislature_fail_closed_on_invalid_or_unsafe_proposals(tmp_path: Path):
    # 1. Direct registry guardrails: non-conservation-safe, out-of-bounds, wrong type,
    #    step delta overflow, under-lagged, and custom conservation validator failure.
    registry = GovernableParameterRegistry()
    registry.register(
        GovernableParameter(
            rule_key="unsafe.direct_mint_cents",
            pack_name="banking",
            value_type="int",
            default_value=0,
            min_value=0,
            max_value=10_000,
            conservation_safe=False,
        )
    )
    registry.register(
        GovernableParameter(
            rule_key="custom.even_only",
            pack_name="labor_firms",
            value_type="int",
            default_value=10,
            min_value=0,
            max_value=100,
            conservation_safe=True,
            conservation_validator=lambda new, _cur: int(new) % 2 == 0,
        )
    )

    rejected_cases = [
        ("ledger.mint_money", 1_000_000, None, None, "ungovernable"),
        ("accounts.balance_cents", 9_999_999, None, None, "ungovernable"),
        ("unsafe.direct_mint_cents", 100, 0, 2, "not conservation-safe"),
        ("custom.even_only", 13, 10, 1, "conservation check"),
        ("tax_rate_bps", 9000, 1500, 1, "exceeds constitutional maximum"),
        ("tax_rate_bps", -100, 1500, 1, "below constitutional minimum"),
        ("tax_rate_bps", True, 1500, 1, "must be an integer"),
        ("banking.reserve_requirement_bps", 100, 1000, 2, "below constitutional minimum"),
        ("banking.reserve_requirement_bps", 7500, 1000, 2, "exceeds constitutional maximum"),
        ("banking.reserve_requirement_bps", 1500.5, 1000, 2, "finite integer"),
        ("banking.reserve_requirement_bps", 4000, 1000, 2, "max_step_delta"),
        ("banking.reserve_requirement_bps", 1500, 1000, 1, "effective_lag_ticks >= 2"),
        ("cognition.flash_cost_cents", -50, 5000, 1, "below constitutional minimum"),
        ("civic_city.permit_decision_sla_ticks", 0, 3, 1, "below constitutional minimum"),
        ("competition.hhi_threshold", float("nan"), 1800.0, 1, "must be finite"),
    ]
    for key, val, cur, lag, expected_fragment in rejected_cases:
        ok, err, normalized = registry.validate_proposal(
            key, val, current_value=cur, effective_lag_ticks=lag
        )
        assert ok is False, f"{key}={val} unexpectedly passed"
        assert normalized is None
        assert err is not None and expected_fragment in err

    # 2. End-to-end legislature fail-closed rejection (zero DB mutations).
    cfg = _constitutional_config(seed=71, n_citizens=12)
    store, world, _ = open_run(cfg, resume=None, replay=None, data_dir=tmp_path)
    try:
        sponsor = int(
            store.scalar(
                "SELECT agent_id FROM legislators WHERE chamber='house' AND active=1 "
                "ORDER BY seat_number LIMIT 1"
            )
        )
        executive = int(
            store.scalar("SELECT id FROM agents WHERE role='executive' AND alive=1 LIMIT 1")
        )
        initial_reserve = int(
            store.scalar("SELECT reserve_requirement_bps FROM banks WHERE status='open' ORDER BY id LIMIT 1")
        )

        for bad_payload in (
            {"title": "Confiscatory Tax", "policy_changes": {"tax_rate_bps": 9000}},
            {"title": "Money Printer", "policy_changes": {"ledger.mint_money": 500_000}},
            {
                "title": "Under-Lagged Reserve",
                "policy_changes": {"banking.reserve_requirement_bps": 1600},
                "effective_lag_ticks": 1,
            },
            {
                "title": "Oversized Reserve Jump",
                "policy_changes": {"banking.reserve_requirement_bps": 4500},
                "effective_lag_ticks": 2,
            },
            {"title": "Bool Tax", "policy_changes": {"tax_rate_bps": True}},
        ):
            res = world.economy.politics.sponsor_bill(1, sponsor, bad_payload)
            assert res["ok"] is False, f"{bad_payload['title']} should have failed closed"

        assert int(store.scalar("SELECT COUNT(*) FROM bills", default=0)) == 0
        assert int(store.scalar("SELECT COUNT(*) FROM rule_revisions", default=0)) == 0

        # Valid bill still fails closed if executive attempts an under-lagged signing delay.
        good = world.economy.politics.sponsor_bill(
            1,
            sponsor,
            {
                "title": "Bounded Reserve Reform",
                "topic": "finance",
                "policy_changes": {"banking.reserve_requirement_bps": 1600},
                "effective_lag_ticks": 2,
            },
        )
        assert good["ok"] is True
        bill_id = int(good["bill_id"])
        _pass_bill_through_legislature(world, bill_id, tick=1)
        too_fast = world.economy.politics.executive_action(
            1, executive, bill_id, "sign", effective_delay_ticks=1
        )
        assert too_fast["ok"] is False
        assert "effective_lag_ticks >= 2" in too_fast["reason"]
        assert store.scalar("SELECT status FROM bills WHERE id=?", (bill_id,)) == "executive"
        assert int(store.scalar("SELECT COUNT(*) FROM rule_revisions", default=0)) == 0
        assert (
            int(store.scalar("SELECT reserve_requirement_bps FROM banks WHERE status='open' ORDER BY id LIMIT 1"))
            == initial_reserve
        )
        assert world.economy.ledger.reconcile()[0] is True
    finally:
        store.close()


def test_enacted_revisions_activate_at_exact_lag_across_domain_packs_and_sync_on_reload(
    tmp_path: Path,
):
    cfg = _constitutional_config(seed=72, n_citizens=16, unseal_lag_ticks=3)
    store, world, run_id = open_run(cfg, resume=None, replay=None, data_dir=tmp_path)
    try:
        sponsor = int(
            store.scalar(
                "SELECT agent_id FROM legislators WHERE chamber='house' AND active=1 "
                "ORDER BY seat_number LIMIT 1"
            )
        )
        executive = int(
            store.scalar("SELECT id FROM agents WHERE role='executive' AND alive=1 LIMIT 1")
        )
        changes = {
            "banking.reserve_requirement_bps": 1800,
            "tax_rate_bps": 2200,
            "cognition.flash_cost_cents": 8000,
            "civic_city.permit_decision_sla_ticks": 6,
            "communications.unseal_lag_ticks": 5,
        }
        sponsored = world.economy.politics.sponsor_bill(
            4,
            sponsor,
            {
                "bill_key": "CONST-MULTI-PACK-1",
                "title": "Omnibus Domain Pack Charter Amendment",
                "topic": "finance",
                "policy_changes": changes,
                "effective_lag_ticks": 3,
            },
        )
        assert sponsored["ok"] is True
        bill_id = int(sponsored["bill_id"])
        _pass_bill_through_legislature(world, bill_id, tick=4)
        signed = world.economy.politics.executive_action(4, executive, bill_id, "sign")
        assert signed["ok"] is True
        assert signed["effective_tick"] == 7

        # Ticks 4, 5, 6: strictly pending, zero premature effect on live subsystems.
        for pre_tick in (4, 5, 6):
            world.economy.politics.run_nightly(pre_tick)
            rows = list_rule_revisions(store, as_of_tick=pre_tick)
            assert len(rows) == 5
            assert all(r["status"] == "pending" and r["applied_tick"] is None for r in rows)
            assert (
                int(store.scalar("SELECT reserve_requirement_bps FROM banks WHERE status='open' ORDER BY id LIMIT 1"))
                == 1000
            )
            assert int(world.economy.cognition.p["flash_cost_cents"]) == 5_000
            assert int(world.economy.city.decision_sla_ticks) == 3

        # Tick 7: exact activation across all 5 Domain Pack targets + zero-sum conservation.
        world.economy.politics.run_nightly(7)
        store.set_meta(tick=7, status="paused")
        store.commit()

        active_rows = list_rule_revisions(store, as_of_tick=7)
        assert len(active_rows) == 5
        assert all(
            r["status"] == "active"
            and r["applied_tick"] == 7
            and r["effective_tick"] == 7
            and r["effective_lag_ticks"] == 3
            and len(r["revision_sha256"]) == 64
            for r in active_rows
        )
        assert (
            int(store.scalar("SELECT reserve_requirement_bps FROM banks WHERE status='open' ORDER BY id LIMIT 1"))
            == 1800
        )
        assert store.metric_latest("tax_rate_bps") == 2200.0
        assert int(world.economy.cognition.p["flash_cost_cents"]) == 8_000
        assert int(world.economy.city.decision_sla_ticks) == 6
        assert int(world.economy.config["communications"]["unseal_lag_ticks"]) == 5
        assert world.economy.ledger.reconcile()[0] is True
    finally:
        store.close()

    # Reload from SQLite DB and verify ConstitutionalSandbox.sync_active_revisions restores
    # active in-memory pack parameters automatically.
    resumed_store, resumed_world, _ = open_run(
        cfg, resume=run_id, replay=None, data_dir=tmp_path
    )
    try:
        assert int(resumed_world.economy.cognition.p["flash_cost_cents"]) == 8_000
        assert int(resumed_world.economy.city.decision_sla_ticks) == 6
        assert int(resumed_world.economy.config["communications"]["unseal_lag_ticks"]) == 5
        assert resumed_world.economy.ledger.reconcile()[0] is True
    finally:
        resumed_store.close()


def test_60_day_multi_regime_constitutional_replay_byte_exact(tmp_path: Path):
    """60-day multi-regime simulation across 3 constitutional rule shifts replays byte-exact."""
    source_dir = tmp_path / "source"
    replay_dir = tmp_path / "replay"
    source_dir.mkdir()
    replay_dir.mkdir()

    shocks = [
        {
            "kind": "policy_rule_change",
            "trigger": "shock",
            "tick": 10,
            "label": "Regime 1: Tighter Reserve Floor & Fiscal Expansion",
            "params": {
                "effective_lag_ticks": 3,
                "changes": {
                    "banking.reserve_requirement_bps": 1800,
                    "tax_rate_bps": 2100,
                },
            },
        },
        {
            "kind": "policy_rule_change",
            "trigger": "shock",
            "tick": 28,
            "label": "Regime 2: Safety Net & Compute Tariff Shift",
            "params": {
                "effective_lag_ticks": 2,
                "changes": {
                    "tax_rate_bps": 2800,
                    "unemployment_benefit_cents": 160_000,
                    "cognition.flash_cost_cents": 7_500,
                },
            },
        },
        {
            "kind": "policy_rule_change",
            "trigger": "shock",
            "tick": 45,
            "label": "Regime 3: Easing & Skills Charter",
            "params": {
                "effective_lag_ticks": 4,
                "changes": {
                    "banking.reserve_requirement_bps": 1200,
                    "tax_rate_bps": 1400,
                    "cognition.study_cost_cents": 3_500,
                },
            },
        },
    ]
    cfg = _constitutional_config(seed=73, n_citizens=8, shocks=shocks)
    cfg["political_model"].update({"house_seats": 4, "senate_seats": 2})
    cfg["city"]["enabled"] = False  # city parameter activation is covered in test_enacted_revisions_*; keeps 60-day replay fast in CI
    cfg["living_world"]["enabled"] = False
    store, world, run_id = open_run(cfg, resume=None, replay=None, data_dir=source_dir)
    source_db = Path(store.path)
    try:
        async def _run_60_days() -> None:
            for tick in range(1, 61):
                await world.step()
                ok, detail = world.economy.ledger.reconcile()
                assert ok is True, f"ledger reconciliation failed on tick {tick}: {detail}"
                if tick == 12:
                    # Regime 1 enacted at 10 (+3 lag = 13): must NOT be active yet on Day 12.
                    assert (
                        int(
                            store.scalar(
                                "SELECT reserve_requirement_bps FROM banks WHERE status='open' ORDER BY id LIMIT 1"
                            )
                        )
                        == 1000
                    )
                elif tick == 13:
                    assert (
                        int(
                            store.scalar(
                                "SELECT reserve_requirement_bps FROM banks WHERE status='open' ORDER BY id LIMIT 1"
                            )
                        )
                        == 1800
                    )
                    assert store.metric_latest("tax_rate_bps") == 2100.0
                elif tick == 30:
                    assert store.metric_latest("tax_rate_bps") == 2800.0
                    assert int(world.economy.cognition.p["flash_cost_cents"]) == 7_500
                elif tick == 49:
                    assert (
                        int(
                            store.scalar(
                                "SELECT reserve_requirement_bps FROM banks WHERE status='open' ORDER BY id LIMIT 1"
                            )
                        )
                        == 1200
                    )
                    assert store.metric_latest("tax_rate_bps") == 1400.0
                    assert int(world.economy.cognition.p["study_cost_cents"]) == 3_500

        asyncio.run(_run_60_days())
        store.set_meta(status="finished")
        store.commit()

        revs = list_rule_revisions(store, as_of_tick=60)
        assert len(revs) == 8
        assert [r["effective_tick"] for r in revs] == [13, 13, 30, 30, 30, 49, 49, 49]
        assert all(r["applied_tick"] == r["effective_tick"] for r in revs)
        by_key_status = [(r["rule_key"], r["effective_tick"], r["status"]) for r in revs]
        assert ("tax_rate_bps", 13, "superseded") in by_key_status
        assert ("tax_rate_bps", 30, "superseded") in by_key_status
        assert ("tax_rate_bps", 49, "active") in by_key_status
        assert ("banking.reserve_requirement_bps", 13, "superseded") in by_key_status
        assert ("banking.reserve_requirement_bps", 49, "active") in by_key_status

        # Hash contract v11 must validate populated rule_revisions cleanly.
        contract_result = verify_hash_contract(store)
        assert contract_result["contract_id"] == "hash-contract-v11"
        assert contract_result["schema_inventory_sha256"]
    finally:
        store.close()

    # Byte-exact 60-day replay across all 3 regime boundaries.
    replay_store, replay_world, _ = open_run(
        cfg,
        resume=None,
        replay=run_id,
        data_dir=replay_dir,
        replay_source_dir=source_dir,
    )
    replay_db = Path(replay_store.path)
    try:
        asyncio.run(replay_headless(replay_world, 60))
        replay_store.commit()
    finally:
        replay_store.close()

    proof = verify_replay(source_db, replay_db)
    assert proof["exact"] is True, proof


def test_full_causal_chain_lobbying_dm_to_macro_shift_and_unsealing_privacy(tmp_path: Path):
    """Traces lobbying DMs -> bill -> vote -> enactment -> rule revision -> macro shift
    while withholding sealed lobbying DM IDs from public projections until unseal_lag_ticks."""
    cfg = _constitutional_config(seed=74, n_citizens=16, unseal_lag_ticks=3)
    store, world, _ = open_run(cfg, resume=None, replay=None, data_dir=tmp_path)
    try:
        comm = CommunicationService(store, cfg)
        delivery = CommunicationDelivery(store, cfg)
        sponsor = int(
            store.scalar(
                "SELECT agent_id FROM legislators WHERE chamber='house' AND active=1 "
                "ORDER BY seat_number LIMIT 1"
            )
        )
        lobbyist = int(
            store.scalar("SELECT id FROM agents WHERE role='lobbyist' AND alive=1 ORDER BY id LIMIT 1")
        )
        executive = int(
            store.scalar("SELECT id FROM agents WHERE role='executive' AND alive=1 LIMIT 1")
        )

        # Tick 1: private pre-sponsorship lobbying DM (created_tick=1, unseals at tick 4).
        dm1 = comm.send(
            1,
            lobbyist,
            {
                "audience": {"kind": "direct", "agent_ids": [sponsor]},
                "subject": "Confidential Reserve Proposal",
                "body": "Private brief requesting reserve requirement increase to 1600 bps.",
            },
            phase="EXECUTION",
        )
        assert dm1["ok"] is True, dm1
        msg1_id = int(dm1["message_id"])
        delivery.deliver_due(1)

        sponsored = world.economy.politics.sponsor_bill(
            1,
            sponsor,
            {
                "bill_key": "CONST-CAUSAL-1",
                "title": "Depositor Stability Reserve Act",
                "topic": "finance",
                "policy_changes": {"banking.reserve_requirement_bps": 1600},
                "effective_lag_ticks": 2,
                "lobbying_message_ids": [msg1_id],
            },
        )
        assert sponsored["ok"] is True
        bill_id = int(sponsored["bill_id"])

        # Tick 2: second private lobbying DM during floor deliberations (unseals at tick 5),
        # linked via registered lobbying action with double-entry ledger payment.
        dm2 = comm.send(
            2,
            lobbyist,
            {
                "audience": {"kind": "direct", "agent_ids": [sponsor]},
                "subject": "Floor Whip Note",
                "body": "Confirming coalition support for 1600 bps reserve floor.",
            },
            phase="EXECUTION",
        )
        assert dm2["ok"] is True, dm2
        msg2_id = int(dm2["message_id"])
        delivery.deliver_due(2)

        lob = world.economy.politics.lobby(
            2,
            lobbyist,
            {
                "sponsor_type": "agent",
                "sponsor_id": lobbyist,
                "bill_id": bill_id,
                "target_agent_id": sponsor,
                "amount_cents": 5_000,
                "position": "support",
                "message_id": msg2_id,
            },
        )
        assert lob["ok"] is True, lob

        _pass_bill_through_legislature(world, bill_id, tick=2)
        signed = world.economy.politics.executive_action(2, executive, bill_id, "sign")
        assert signed["ok"] is True
        assert signed["effective_tick"] == 4

        world.economy.politics.run_nightly(3)
        delivery.deliver_due(3)
        world.economy.politics.run_nightly(4)
        world.economy.politics.run_nightly(5)
        store.set_meta(tick=5, status="paused")
        store.commit()
        assert world.economy.ledger.reconcile()[0] is True

        # Verify complete 5-hop causal chain in causal_links:
        # message:msg1 -> event:bill_introduced -> event:bill_vote_passed
        # -> event:bill_enacted -> event:rule_revision_effective -> event:constitutional_macro_shift
        rev_row = store.query_one("SELECT * FROM rule_revisions ORDER BY id DESC LIMIT 1")
        assert rev_row is not None
        intro_eid = int(rev_row["introduced_event_id"])
        vote_eid = int(rev_row["vote_event_id"])
        enact_eid = int(rev_row["enacted_event_id"])
        applied_eid = int(rev_row["applied_event_id"])
        macro_row = store.query_one(
            "SELECT id FROM events WHERE kind='constitutional_macro_shift' ORDER BY id DESC LIMIT 1"
        )
        assert macro_row is not None
        macro_eid = int(macro_row["id"])

        edges = {
            (r["source_kind"], int(r["source_id"]), r["target_kind"], int(r["target_id"]), r["relation"])
            for r in store.query(
                "SELECT source_kind, source_id, target_kind, target_id, relation "
                "FROM causal_links WHERE authority='engine'"
            )
        }
        assert ("message", msg1_id, "event", intro_eid, "triggered") in edges
        assert ("message", msg2_id, "event", vote_eid, "triggered") in edges
        assert ("event", intro_eid, "event", vote_eid, "triggered") in edges
        assert ("event", vote_eid, "event", enact_eid, "triggered") in edges
        assert ("event", enact_eid, "event", applied_eid, "triggered") in edges
        assert ("event", applied_eid, "event", macro_eid, "triggered") in edges

        # Also verify traversal via CausalLinkService from macro_shift back to lobbying DMs.
        causal_svc = CausalLinkService(store)
        upstream = causal_svc.neighborhood("event", macro_eid, depth=6)
        visited_nodes = {(item["kind"], int(item["id"])) for item in upstream["nodes"]}
        assert ("event", applied_eid) in visited_nodes
        assert ("event", enact_eid) in visited_nodes
        assert ("event", vote_eid) in visited_nodes
        assert ("event", intro_eid) in visited_nodes
        assert ("message", msg1_id) in visited_nodes
        assert ("message", msg2_id) in visited_nodes

        # Verify public REST + workspace projections respect both historical tick masking
        # and delayed unsealing privacy!
        app = FastAPI()
        install_v2_routes(
            app,
            SimpleNamespace(store=store, config=cfg, economy=world.economy),
            SimpleNamespace(hosted_safe=False),
        )
        try:
            with TestClient(app) as client:
                # At tick=2: enacted, NOT yet effective (tick 4), both DMs STILL SEALED.
                resp_t2 = client.get("/api/v2/workspaces/politics-law", params={"tick": 2})
                assert resp_t2.status_code == 200
                data_t2 = resp_t2.json()["data"]
                assert data_t2["constitutional_sandbox_enabled"] is True
                assert len(data_t2["rule_revisions"]) == 1
                rev_t2 = data_t2["rule_revisions"][0]
                assert rev_t2["status"] == "pending"
                assert rev_t2["applied_tick"] is None
                assert rev_t2["applied_event_id"] is None
                assert rev_t2["lobbying_message_ids"] == []
                assert rev_t2["sealed_lobbying_count"] == 2
                assert [m["kind"] for m in data_t2["rule_revision_markers"]] == ["enacted"]
                # Bills metadata and public events must also hide sealed lobbying IDs!
                bill_meta_t2 = data_t2["bills"][0]["metadata"]
                assert bill_meta_t2["lobbying_message_ids"] == []
                assert bill_meta_t2["sealed_lobbying_count"] == 2
                events_t2 = client.get(
                    "/api/v2/events", params={"tick": 2, "filters": "lobbying_activity"}
                ).json()["data"]["items"]
                assert events_t2
                assert all("message_id" not in ev["payload"] for ev in events_t2)

                # At tick=4: regime effective, DM1 unsealed (4 - 1 = 3 >= 3), DM2 still sealed (4 - 2 = 2 < 3).
                resp_t4 = client.get("/api/v2/constitutional/revisions", params={"tick": 4})
                assert resp_t4.status_code == 200
                data_t4 = resp_t4.json()["data"]
                rev_t4 = data_t4["revisions"][0]
                assert rev_t4["status"] == "active"
                assert rev_t4["applied_tick"] == 4
                assert rev_t4["lobbying_message_ids"] == [msg1_id]
                assert rev_t4["sealed_lobbying_count"] == 1
                assert [m["kind"] for m in data_t4["markers"]] == ["enacted", "effective"]

                # At tick=5: both lobbying DMs unsealed and publicly linked!
                resp_t5 = client.get("/api/v2/constitutional/revisions", params={"tick": 5})
                assert resp_t5.status_code == 200
                data_t5 = resp_t5.json()["data"]
                rev_t5 = data_t5["revisions"][0]
                assert rev_t5["lobbying_message_ids"] == sorted([msg1_id, msg2_id])
                assert rev_t5["sealed_lobbying_count"] == 0
                assert data_t5["registry"]["parameter_count"] == 15
                ws_t5 = client.get("/api/v2/workspaces/politics-law", params={"tick": 5}).json()["data"]
                assert ws_t5["bills"][0]["metadata"]["lobbying_message_ids"] == sorted([msg1_id, msg2_id])
        finally:
            if hasattr(app.state, "operator_workspace"):
                app.state.operator_workspace.close()

        # Verify markers match direct helper output.
        direct_ws = build_politics_law_workspace(store, as_of_tick=5)
        assert direct_ws["rule_revision_markers"] == build_rule_revision_markers(
            direct_ws["rule_revisions"]
        )
    finally:
        store.close()


def test_codex_review_invariants_legacy_overlap_activation_places_unsealing_and_disabled_politics(
    tmp_path: Path,
):
    """Covers Codex review findings:
    - Legacy policy validation preserved outside constitutional_sandbox
    - Overlapping pending bills cannot bypass max_step_delta and record true predecessor
    - Activation-order reconstruction when earlier-enacted revision activates later
    - civic_city.permit_office_capacity updates persisted places.capacity
    - Revised communications.unseal_lag_ticks applies to ordinary /communications/messages readers
    - Linked policy_rules activate even when political_model.enabled is False
    - Combined urban_development + constitutional_sandbox hashes under hash-contract-v11
    """
    # 1. Legacy non-sandbox validation still permits historical tax_rate_bps=5000.
    legacy_cfg = _constitutional_config(seed=75, n_citizens=8)
    legacy_cfg["engine_semantics_version"] = 7
    legacy_cfg["city"]["enabled"] = False
    legacy_cfg["living_world"]["enabled"] = False
    legacy_cfg["cognition"]["enabled"] = False
    legacy_cfg["political_model"]["constitutional_sandbox"] = False
    legacy_dir = tmp_path / "legacy"
    legacy_dir.mkdir()
    lstore, lworld, _ = open_run(legacy_cfg, resume=None, replay=None, data_dir=legacy_dir)
    try:
        assert lworld.economy.politics._validate_policy_changes({"tax_rate_bps": 5000}) is None
    finally:
        lstore.close()

    # 2. Overlapping step limits, activation ordering, places.capacity, revised unseal lag, and urban+constitutional hashing.
    cfg = _constitutional_config(seed=76, n_citizens=12, unseal_lag_ticks=3)
    cfg.setdefault("urban_development", {})["enabled"] = True
    main_dir = tmp_path / "main"
    main_dir.mkdir()
    store, world, _ = open_run(cfg, resume=None, replay=None, data_dir=main_dir)
    try:
        sponsor = int(
            store.scalar(
                "SELECT agent_id FROM legislators WHERE chamber='house' AND active=1 ORDER BY seat_number LIMIT 1"
            )
        )
        executive = int(
            store.scalar("SELECT id FROM agents WHERE role='executive' AND alive=1 LIMIT 1")
        )
        comm = CommunicationService(store, cfg)
        delivery = CommunicationDelivery(store, cfg)

        # Overlapping tax bills both targeting tick 10 (initial 1500, max_step_delta=2500):
        # Bill A -> 4000 (+2500 OK), then Bill B -> 0 (-4000 from 4000 -> MUST FAIL CLOSED!),
        # then Bill C -> 3000 (-1000 from 4000 -> OK, records previous_value=4000!).
        b_a = world.economy.politics.sponsor_bill(
            1, sponsor,
            {"title": "Tax Jump A", "topic": "finance", "policy_changes": {"tax_rate_bps": 4000}, "effective_lag_ticks": 9},
        )
        assert b_a["ok"] is True
        _pass_bill_through_legislature(world, int(b_a["bill_id"]), tick=1)
        assert world.economy.politics.executive_action(1, executive, int(b_a["bill_id"]), "sign")["ok"] is True

        b_bad = world.economy.politics.sponsor_bill(
            1, sponsor,
            {"title": "Overlap Bypass B", "topic": "finance", "policy_changes": {"tax_rate_bps": 0}, "effective_lag_ticks": 9},
        )
        assert b_bad["ok"] is False
        assert "max_step_delta" in b_bad["reason"]

        b_c = world.economy.politics.sponsor_bill(
            1, sponsor,
            {"title": "Overlap Valid C", "topic": "finance", "policy_changes": {"tax_rate_bps": 3000}, "effective_lag_ticks": 9},
        )
        assert b_c["ok"] is True
        _pass_bill_through_legislature(world, int(b_c["bill_id"]), tick=1)
        assert world.economy.politics.executive_action(1, executive, int(b_c["bill_id"]), "sign")["ok"] is True

        # Out-of-order enactment vs activation on banking.reserve_requirement_bps:
        # Enacted tick 1 with lag 10 -> effective tick 11 (1800)
        # Enacted tick 2 with lag 2  -> effective tick 4  (1400)
        # Note: |1400 - 1000| = 400 <= 2000 and |1800 - 1400| = 400 <= 2000!
        b_slow = world.economy.politics.sponsor_bill(
            1, sponsor,
            {
                "title": "Slow Reserve",
                "topic": "finance",
                "policy_changes": {
                    "banking.reserve_requirement_bps": 1800,
                    "civic_city.permit_office_capacity": 12,
                },
                "effective_lag_ticks": 10,
            },
        )
        assert b_slow["ok"] is True
        _pass_bill_through_legislature(world, int(b_slow["bill_id"]), tick=1)
        assert world.economy.politics.executive_action(1, executive, int(b_slow["bill_id"]), "sign")["ok"] is True

        b_fast = world.economy.politics.sponsor_bill(
            2, sponsor,
            {
                "title": "Fast Reserve & Longer Unseal Lag",
                "topic": "finance",
                "policy_changes": {
                    "banking.reserve_requirement_bps": 1400,
                    "communications.unseal_lag_ticks": 5,
                },
                "effective_lag_ticks": 2,
            },
        )
        assert b_fast["ok"] is True
        _pass_bill_through_legislature(world, int(b_fast["bill_id"]), tick=2)
        assert world.economy.politics.executive_action(2, executive, int(b_fast["bill_id"]), "sign")["ok"] is True

        # Send private DM at tick 2 (delivered at tick 3).
        # Original unseal_lag_ticks=3 would unseal at tick 5, but revised lag=5 (effective tick 4)
        # must keep it SEALED at tick 5 and tick 6, and unseal it at tick 7!
        dm = comm.send(
            2,
            sponsor,
            {
                "audience": {"kind": "direct", "agent_ids": [executive]},
                "subject": "Lag Test Secret",
                "body": "Must stay sealed until tick 7 under revised lag 5.",
            },
            phase="EXECUTION",
        )
        assert dm["ok"] is True
        dm_id = int(dm["message_id"])

        for t in range(1, 12):
            delivery.deliver_due(t)
            world.economy.politics.run_nightly(t)
        store.set_meta(tick=11, status="paused")
        store.commit()

        # Verify persisted places.capacity updated to 12 for licensing offices!
        capacities = [
            int(r["capacity"])
            for r in store.query("SELECT capacity FROM places WHERE kind='licensing_office' AND active=1")
        ]
        assert capacities and all(cap == 12 for cap in capacities)

        # Verify activation-order reconstruction at tick 11: slow revision (1800, enacted tick 1,
        # effective tick 11) MUST be active, while fast revision (1400, enacted tick 2, effective tick 4)
        # MUST be superseded!
        revs_11 = [
            r for r in list_rule_revisions(store, as_of_tick=11)
            if r["rule_key"] == "banking.reserve_requirement_bps"
        ]
        status_by_val = {r["new_value"]: r["status"] for r in revs_11}
        assert status_by_val == {1800: "active", 1400: "superseded"}

        # Verify overlapping tax_rate_bps bill C recorded actual predecessor 4000!
        tax_revs = [
            r for r in list_rule_revisions(store, as_of_tick=11)
            if r["rule_key"] == "tax_rate_bps"
        ]
        assert [(r["previous_value"], r["new_value"], r["status"]) for r in tax_revs] == [
            (1500, 4000, "superseded"),
            (4000, 3000, "active"),
        ]

        # Verify revised unseal_lag_ticks=5 is enforced on /api/v2/communications/messages/{id}!
        app = FastAPI()
        install_v2_routes(
            app,
            SimpleNamespace(store=store, config=cfg, economy=world.economy),
            SimpleNamespace(hosted_safe=False),
        )
        try:
            with TestClient(app) as client:
                # At tick 5 (5 - 2 = 3 < revised lag 5): MUST return 404 (sealed!)
                assert client.get(f"/api/v2/communications/messages/{dm_id}", params={"tick": 5}).status_code == 404
                # At tick 6 (6 - 2 = 4 < revised lag 5): STILL 404!
                assert client.get(f"/api/v2/communications/messages/{dm_id}", params={"tick": 6}).status_code == 404
                # At tick 7 (7 - 2 = 5 >= revised lag 5): NOW unsealed and readable!
                r7 = client.get(f"/api/v2/communications/messages/{dm_id}", params={"tick": 7})
                assert r7.status_code == 200
                assert "revised lag 5" in r7.json()["data"]["body_text"]
        finally:
            if hasattr(app.state, "operator_workspace"):
                app.state.operator_workspace.close()

        # Verify combined urban_development + constitutional_sandbox verifies under hash-contract-v11!
        contract = verify_hash_contract(store)
        assert contract["contract_id"] == "hash-contract-v11"
        assert "urban_parcels" in contract["tables"]["authoritative"]
        assert "rule_revisions" in contract["tables"]["authoritative"]
    finally:
        store.close()

    # 3. With political_model.enabled=False, constitutional shocks still activate linked policy_rules rows!
    nopol_cfg = _constitutional_config(
        seed=77,
        n_citizens=8,
        shocks=[
            {
                "kind": "policy_rule_change",
                "trigger": "shock",
                "tick": 2,
                "label": "Competition Tightening Shock",
                "params": {
                    "effective_lag_ticks": 2,
                    "changes": {"competition.hhi_threshold": 1200.0},
                },
            }
        ],
    )
    nopol_cfg["political_model"]["enabled"] = False
    nopol_cfg["city"]["enabled"] = False
    nopol_cfg["living_world"]["enabled"] = False
    nopol_dir = tmp_path / "nopol"
    nopol_dir.mkdir()
    np_store, np_world, _ = open_run(nopol_cfg, resume=None, replay=None, data_dir=nopol_dir)
    try:
        async def _step4() -> None:
            for _ in range(4):
                await np_world.step()
        asyncio.run(_step4())
        assert np_world.economy.politics.active_policy("competition.hhi_threshold") == 1200.0
    finally:
        np_store.close()


def test_multiverse_fork_overrides_win_over_inherited_active_rule_revisions(tmp_path: Path):
    """Declared multiverse fork policy_overrides must not be clobbered by inherited active rule_revisions."""
    from world.multiverse import fork_branch

    cfg = _constitutional_config(seed=78, n_citizens=10)
    cfg["city"]["enabled"] = False
    cfg["living_world"]["enabled"] = False
    cfg["checkpoint_every"] = 1
    parent_dir = tmp_path / "runs"
    parent_dir.mkdir()
    store, world, _ = open_run(cfg, resume=None, replay=None, data_dir=parent_dir)
    try:
        sponsor = int(
            store.scalar(
                "SELECT agent_id FROM legislators WHERE chamber='house' AND active=1 ORDER BY seat_number LIMIT 1"
            )
        )
        executive = int(
            store.scalar("SELECT id FROM agents WHERE role='executive' AND alive=1 LIMIT 1")
        )
        bill = world.economy.politics.sponsor_bill(
            1,
            sponsor,
            {
                "title": "Parent Regime Shift",
                "topic": "finance",
                "policy_changes": {
                    "cognition.flash_cost_cents": 8_000,
                    "banking.reserve_requirement_bps": 1800,
                },
                "effective_lag_ticks": 2,
            },
        )
        assert bill["ok"] is True
        _pass_bill_through_legislature(world, int(bill["bill_id"]), tick=1)
        assert world.economy.politics.executive_action(1, executive, int(bill["bill_id"]), "sign")["ok"] is True

        async def _step4() -> None:
            for _ in range(4):
                await world.step()

        asyncio.run(_step4())
        store.set_meta(status="paused")
        store.commit()
        assert int(world.economy.cognition.p["flash_cost_cents"]) == 8_000
        assert (
            int(store.scalar("SELECT reserve_requirement_bps FROM banks WHERE status='open' ORDER BY id LIMIT 1"))
            == 1800
        )

        fork_result = fork_branch(
            store,
            fork_tick=4,
            label="Override Compute & Reserves",
            policy_overrides={
                "cognition": {"flash_cost_cents": 12_000},
                "banks": {"reserve_requirement_bps": 1400},
            },
            advance_ticks=1,
        )
    finally:
        store.close()

    child_run_id = fork_result["run_id"]
    child_store, child_world, _ = open_run(
        cfg, resume=child_run_id, replay=None, data_dir=parent_dir
    )
    try:
        assert int(child_world.economy.cognition.p["flash_cost_cents"]) == 12_000
        assert (
            int(
                child_store.scalar(
                    "SELECT reserve_requirement_bps FROM banks WHERE status='open' ORDER BY id LIMIT 1"
                )
            )
            == 1400
        )
    finally:
        child_store.close()
