"""Canonical parity, batched-commit, and event-loop responsiveness tests for MW-46."""
from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path

import pytest

from engine.ledger import Ledger, LedgerError, Leg
from engine.store import Store
from run import load_config, open_run, replay_headless
from server.loop_watchdog import LoopWatchdog
from world.replay_verify import EXCLUDED_TABLES, verify_replay


def _run_ticks(cfg: dict, ticks: int, data_dir: Path) -> tuple[str, str]:
    store, world, _ = open_run(copy.deepcopy(cfg), None, None, data_dir=data_dir)
    try:
        for _ in range(ticks):
            asyncio.run(world.step())
        ok, diag = world.economy.ledger.reconcile()
        assert ok, f"ledger failed reconciliation: {diag}"
        run_id = str(store.get_meta()["run_id"])
        db_path = str(store.path)
    finally:
        world.close()
        store.close()
    return run_id, db_path


def _assert_live_tables_identical(db_off: str, db_on: str) -> None:
    """Assert every simulated table matches between WS=OFF and WS=ON live runs.

    Wall-clock operational timestamps and scripted ``llm_calls.latency_ms``
    (which may jitter between 0ms and 1ms across separate live runs) are
    excluded; every simulated economic, cognitive, and event column is checked
    strictly row-for-row.
    """
    s_off = Store(db_off, read_only=True)
    s_on = Store(db_on, read_only=True)
    try:
        tables_off = sorted(
            r[0]
            for r in s_off.query_tuples(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
            if r[0] not in EXCLUDED_TABLES
        )
        tables_on = sorted(
            r[0]
            for r in s_on.query_tuples(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
            if r[0] not in EXCLUDED_TABLES
        )
        assert tables_off == tables_on

        ignored = {"created_at", "updated_at", "applied_at"}
        per_table_ignored = {"llm_calls": {"latency_ms"}}

        def _normalize_rows(table_name: str, cols_list: list[str], rows: list[tuple]) -> list[tuple]:
            if table_name != "events" or "kind" not in cols_list or "payload_json" not in cols_list:
                return rows
            kind_i = cols_list.index("kind")
            payload_i = cols_list.index("payload_json")
            out: list[tuple] = []
            for row in rows:
                if row[kind_i] == "typed_decision" and isinstance(row[payload_i], str):
                    payload = json.loads(row[payload_i])
                    if isinstance(payload, dict) and isinstance(payload.get("calls"), list):
                        for call in payload["calls"]:
                            if isinstance(call, dict) and "latency_ms" in call:
                                call["latency_ms"] = 0
                        row = row[:payload_i] + (json.dumps(payload, sort_keys=True),) + row[payload_i + 1:]
                out.append(row)
            return out

        for table in tables_off:
            cols = [
                str(r[1])
                for r in s_off.query_tuples(f'PRAGMA table_info("{table}")')
                if str(r[1]) not in ignored and str(r[1]) not in per_table_ignored.get(table, set())
            ]
            col_sql = ", ".join(f'"{c}"' for c in cols)
            rows_off = _normalize_rows(table, cols, s_off.query_tuples(f'SELECT {col_sql} FROM "{table}"'))
            rows_on = _normalize_rows(table, cols, s_on.query_tuples(f'SELECT {col_sql} FROM "{table}"'))
            assert rows_off == rows_on, (
                f"table '{table}' diverged between world_state=OFF ({len(rows_off)} rows) "
                f"and world_state=ON ({len(rows_on)} rows)"
            )
    finally:
        s_off.close()
        s_on.close()


def test_world_state_exact_canonical_parity_base_profile(tmp_path: Path) -> None:
    """8 ticks of runs/base.yaml (spanning tick-7 weekly rollup + tick-8 demotion)
    produce bit-for-bit identical simulated state and exact recorded replay parity.
    """
    base = load_config("runs/base.yaml")
    base["checkpoint_every"] = 0

    cfg_off = copy.deepcopy(base)
    cfg_off["world_state"] = {
        "enabled": False,
        "batched_commits": False,
        "offload_writer": False,
    }
    src_run_id, db_off = _run_ticks(cfg_off, 8, tmp_path / "live_off")

    cfg_on = copy.deepcopy(base)
    cfg_on["world_state"] = {
        "enabled": True,
        "batched_commits": True,
        "offload_writer": "auto",
    }
    _, db_on = _run_ticks(cfg_on, 8, tmp_path / "live_on")

    # 1. Live-vs-live row-for-row parity across every simulated table.
    _assert_live_tables_identical(db_off, db_on)

    # 2. Exact recorded replay: WorldState=ON + batched commits replays the
    #    WorldState=OFF source DB with identical canonical replay hash.
    replay_store, replay_world, _ = open_run(
        {"world_state": {"enabled": True, "batched_commits": True, "offload_writer": "auto"}},
        None,
        src_run_id,
        data_dir=tmp_path / "live_off",
    )
    try:
        asyncio.run(replay_headless(replay_world, 8))
        proof = verify_replay(db_off, replay_store.path)
        assert proof["exact"], f"replay diverged: {proof['differences']}"
        assert proof["differences"] == []
        assert proof["source_hash"] == proof["replay_hash"]
    finally:
        replay_world.close()
        replay_store.close()


def test_world_state_exact_canonical_parity_flagship_semantics8(tmp_path: Path) -> None:
    """Semantics 8 (communications, unsealing, buffered beliefs + causal links)
    matches identically with WorldState ON vs OFF.
    """
    cfg = load_config("runs/flagship-unsealing.yaml")
    cfg["checkpoint_every"] = 0

    cfg_off = copy.deepcopy(cfg)
    cfg_off["world_state"] = {
        "enabled": False,
        "batched_commits": False,
        "offload_writer": False,
    }
    src_run_id, db_off = _run_ticks(cfg_off, 4, tmp_path / "s8_off")

    cfg_on = copy.deepcopy(cfg)
    cfg_on["world_state"] = {
        "enabled": True,
        "batched_commits": True,
        "offload_writer": True,
    }
    _, db_on = _run_ticks(cfg_on, 4, tmp_path / "s8_on")

    _assert_live_tables_identical(db_off, db_on)

    replay_store, replay_world, _ = open_run(
        {"world_state": {"enabled": True, "batched_commits": True, "offload_writer": True}},
        None,
        src_run_id,
        data_dir=tmp_path / "s8_off",
    )
    try:
        asyncio.run(replay_headless(replay_world, 4))
        proof = verify_replay(db_off, replay_store.path)
        assert proof["exact"], f"Semantics 8 replay diverged: {proof['differences']}"
        assert proof["differences"] == []
    finally:
        replay_world.close()
        replay_store.close()


def test_world_state_exact_canonical_parity_living_world_multiregion(tmp_path: Path) -> None:
    """Multi-region living-world profile (regions.decision_context + coverage_first
    newsroom + inverted-index similarity) stays 100% identical with WorldState ON.
    """
    cfg = load_config("runs/scale-270-rehearsal.yaml")
    cfg["checkpoint_every"] = 0
    cfg["population"]["size"] = 90
    cfg["budget"]["conversation_pairs"] = 5

    cfg_off = copy.deepcopy(cfg)
    cfg_off["world_state"] = {
        "enabled": False,
        "batched_commits": False,
        "offload_writer": False,
    }
    _, db_off = _run_ticks(cfg_off, 5, tmp_path / "lw_off")

    cfg_on = copy.deepcopy(cfg)
    cfg_on["world_state"] = {
        "enabled": True,
        "batched_commits": True,
        "offload_writer": "auto",
    }
    _, db_on = _run_ticks(cfg_on, 5, tmp_path / "lw_on")

    _assert_live_tables_identical(db_off, db_on)


def test_ledger_post_batch_atomic_rejection_and_reconciliation(tmp_path: Path) -> None:
    """Ledger.post_batch commits valid multi-txn batches and rolls back atomically on error."""
    store = Store(str(tmp_path / "ledger.db"))
    try:
        ledger = Ledger(store)
        bank_eq = ledger.create_account("bank", 1, "equity", opening_cents=100_000)
        a1 = ledger.create_account("agent", 1, "savings", opening_cents=50_000)
        a2 = ledger.create_account("agent", 2, "savings", opening_cents=25_000)
        eur_acct = ledger.create_account("agent", 3, "savings", opening_cents=10_000, currency_code="EUR")
        store.commit()

        # Valid batch posts sequentially and reconciles.
        txn_ids = ledger.post_batch(
            1,
            [
                ("savings_interest", [Leg(a1, 50, "interest"), Leg(bank_eq, -50, "expense")], ""),
                ("savings_interest", [Leg(a2, 25, "interest"), Leg(bank_eq, -25, "expense")], ""),
            ],
        )
        assert len(txn_ids) == 2
        assert txn_ids[1] == txn_ids[0] + 1
        assert ledger.balance(a1) == 50_050
        assert ledger.balance(a2) == 25_025
        assert ledger.balance(bank_eq) == 99_925
        ok, diag = ledger.reconcile()
        assert ok, diag

        # Invalid batch (2nd txn unbalanced) rolls back the 1st txn too.
        before_txns = store.scalar("SELECT COUNT(*) FROM transactions")
        before_entries = store.scalar("SELECT COUNT(*) FROM ledger_entries")
        with pytest.raises(LedgerError, match="unbalanced"):
            ledger.post_batch(
                2,
                [
                    ("savings_interest", [Leg(a1, 100, "interest"), Leg(bank_eq, -100, "expense")], ""),
                    ("savings_interest", [Leg(a2, 100, "interest"), Leg(bank_eq, -50, "expense")], ""),
                ],
            )
        assert ledger.balance(a1) == 50_050
        assert ledger.balance(bank_eq) == 99_925
        assert store.scalar("SELECT COUNT(*) FROM transactions") == before_txns
        assert store.scalar("SELECT COUNT(*) FROM ledger_entries") == before_entries

        # Cross-currency unbalanced batch is rejected atomically.
        with pytest.raises(LedgerError, match="unbalanced"):
            ledger.post_batch(
                2,
                [
                    ("savings_interest", [Leg(eur_acct, 10, "interest"), Leg(bank_eq, -10, "expense")], ""),
                ],
            )
        assert ledger.balance(eur_acct) == 10_000

        # Non-existent account is rejected atomically.
        with pytest.raises(LedgerError, match="does not exist"):
            ledger.post_batch(
                2,
                [
                    ("savings_interest", [Leg(999_999, 10, "interest"), Leg(bank_eq, -10, "expense")], ""),
                ],
            )
        ok, diag = ledger.reconcile()
        assert ok, diag
    finally:
        store.close()


def test_batched_tick_commits_prior_phase_frontier_on_mid_tick_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If an error interrupts a batched tick mid-way, earlier completed phases and
    the exact next_phase frontier are durably persisted while the failing phase rolls back.
    """
    cfg = load_config("runs/base.yaml")
    cfg["checkpoint_every"] = 0
    cfg["population"]["size"] = 20
    cfg["world_state"] = {"enabled": True, "batched_commits": True, "offload_writer": "auto"}

    store, world, _ = open_run(cfg, None, None, data_dir=tmp_path)
    try:
        def boom_market(tick: int) -> None:
            store.log_event(tick, "should_roll_back", {"x": 1}, phase="MARKET")
            raise RuntimeError("simulated market crash")

        monkeypatch.setattr(world, "_phase_market", boom_market)
        with pytest.raises(RuntimeError, match="simulated market crash"):
            asyncio.run(world.step())

        meta = store.get_meta()
        assert int(meta["active_tick"]) == 1
        assert str(meta["next_phase"]) == "MARKET"
        # The failing MARKET phase rolled back its partial event.
        assert store.scalar("SELECT COUNT(*) FROM events WHERE kind='should_roll_back'") == 0
        # Earlier phases (NIGHT_CLOSE, MORNING, EXECUTION) remained committed and books reconcile.
        ok, diag = world.economy.ledger.reconcile()
        assert ok, diag
    finally:
        world.close()
        store.close()


def test_loop_watchdog_zero_stalls_during_large_world_ticks(tmp_path: Path) -> None:
    """Running a 350-agent living-world under LoopWatchdog produces zero event-loop stalls."""
    cfg = load_config("runs/base.yaml")
    cfg["engine_semantics_version"] = 5
    cfg["checkpoint_every"] = 0
    cfg["population"]["baseline_citizens_core"] = False
    cfg["population"]["size"] = 320
    cfg["firms"]["count"] = 12
    cfg["information_economy"] = {"enabled": False}
    cfg["beliefs"] = {**(cfg.get("beliefs") or {}), "audit_history": False}
    cfg["budget"]["conversation_pairs"] = 5
    cfg["world_state"] = {"enabled": True, "batched_commits": True, "offload_writer": True}

    async def _run() -> tuple[dict, int]:
        store, world, _ = open_run(cfg, None, None, data_dir=tmp_path)
        loop = asyncio.get_running_loop()
        wd = LoopWatchdog(loop, poll_s=0.02, stall_s=0.25)
        wd.start()
        heartbeat_ticks = 0
        stop_probe = asyncio.Event()

        async def _probe() -> None:
            nonlocal heartbeat_ticks
            while not stop_probe.is_set():
                heartbeat_ticks += 1
                await asyncio.sleep(0.01)

        probe_task = loop.create_task(_probe())
        await asyncio.sleep(0.03)
        try:
            for _ in range(5):
                await world.step()
            status = wd.status()
        finally:
            stop_probe.set()
            await probe_task
            wd.stop()
            world.close()
            store.close()
        return status, heartbeat_ticks

    status, beats = asyncio.run(_run())
    assert status["stalls"] == 0, f"unexpected LoopWatchdog stalls: {status}"
    assert beats >= 5
