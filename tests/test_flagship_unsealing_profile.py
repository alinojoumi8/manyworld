"""End-to-end offline verification of the flagship Unsealing scenario (MW-44)."""
from __future__ import annotations

import asyncio
from pathlib import Path

from communications.policy import Principal, unseal_lag_from_config
from run import load_config, open_run, replay_headless
from server.projections.communications import build_unsealing_feed
from world.replay_verify import verify_replay


ROOT = Path(__file__).resolve().parents[1]


def test_flagship_unsealing_profile_runs_reconciles_unseals_and_replays_exactly(tmp_path: Path) -> None:
    config = load_config(str(ROOT / "runs" / "flagship-unsealing.yaml"))
    assert int(config["engine_semantics_version"]) == 20
    lag = unseal_lag_from_config(config)
    assert lag == 3

    store, world, _ = open_run(config, None, None, data_dir=tmp_path)
    source_path = Path(store.path)
    source_run_id = str(store.get_meta()["run_id"])
    try:
        for _ in range(12):
            asyncio.run(world.step())

        # 1. Double-entry ledger conservation holds cleanly across all 12 days.
        ok, diag = world.economy.ledger.reconcile()
        assert ok is True, diag
        assert diag["grand_sum_cents"] == 0

        # 2. Bank 1 rumor shock fired on Day 6.
        rumor_events = store.query(
            "SELECT tick, subject_type, subject_id FROM events WHERE kind='rumor' AND tick=6",
        )
        assert rumor_events, "expected Bank 1 rumor shock at tick 6"
        assert any(int(row["subject_id"]) == 1 for row in rumor_events)

        # 3. Pay-to-Think compute subscriptions and SYS_COMPUTE billing ran.
        sub_count = int(store.scalar("SELECT COUNT(*) FROM compute_subscriptions", default=0) or 0)
        assert sub_count > 0
        compute_txns = int(store.scalar(
            "SELECT COUNT(*) FROM transactions WHERE kind LIKE '%compute%' OR memo LIKE '%compute%'",
            default=0,
        ) or 0)
        assert compute_txns > 0

        # 4. Private messages were emitted, delivered, and unsealed strictly after the 3-day lag.
        principal = Principal("ordinary-dashboard", unseal_lag_ticks=lag)
        early_feed = build_unsealing_feed(store, principal, as_of_tick=3, limit=50)
        assert early_feed["unsealing_enabled"] is True
        assert early_feed["unsealed_total"] == 0

        late_feed = build_unsealing_feed(store, principal, as_of_tick=12, limit=50)
        assert late_feed["unsealing_enabled"] is True
        assert late_feed["unseal_lag_ticks"] == 3
        assert late_feed["private_total"] > 0
        assert late_feed["unsealed_total"] > 0
        assert late_feed["items"], "expected unsealed dossiers by tick 12"
        assert any(item["receipt"]["has_causal_chain"] for item in late_feed["items"])
        for item in late_feed["items"]:
            assert item["access_basis"] == "public_unsealing"
            assert 12 - int(item["created_tick"]) >= 3
            assert item["untrusted_world_data"] is True
    finally:
        world.close()

    # 5. Exact offline replay produces table-by-table canonical equality.
    replay_store, replay_world, _ = open_run({}, None, source_run_id, data_dir=tmp_path)
    try:
        asyncio.run(replay_headless(replay_world, 12))
        proof = verify_replay(source_path, replay_store.path)
        assert proof["exact"] is True, proof["differences"]
        assert proof["differences"] == []
        assert proof["source_hash"] == proof["replay_hash"]
    finally:
        replay_world.close()


def test_flagship_unsealing_live_overlay_loads_with_budget_guard() -> None:
    config = load_config(str(ROOT / "runs" / "flagship-unsealing-live.yaml"))
    assert int(config["engine_semantics_version"]) == 20
    assert float(config["budget"]["cap_usd"]) == 5.0
    assert unseal_lag_from_config(config) == 3
    assert config["llm"]["default_route"]["provider"] == "scripted"
