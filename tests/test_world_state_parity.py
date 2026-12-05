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
        assert replay_world.economy.world_state is not None, "replay must exercise WorldState=ON"
        asyncio.run(replay_headless(replay_world, 8))
        proof = verify_replay(db_off, replay_store.path)
        assert proof["exact"], f"replay diverged: {proof['differences']}"
        assert proof["differences"] == []
        assert proof["source_hash"] == proof["replay_hash"]
        assert replay_world.gateway._replay_compatibility_fallback_count == 0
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
        assert replay_world.economy.world_state is not None, "replay must exercise WorldState=ON"
        asyncio.run(replay_headless(replay_world, 4))
        proof = verify_replay(db_off, replay_store.path)
        assert proof["exact"], f"Semantics 8 replay diverged: {proof['differences']}"
        assert proof["differences"] == []
        assert replay_world.gateway._replay_compatibility_fallback_count == 0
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


def test_world_state_semantics5_listed_firm_stock_metric_fallback(tmp_path: Path) -> None:
    """Semantics 5 listed firms without trades inherit metrics['stock:{fid}'] identically."""
    cfg = load_config("runs/base.yaml")
    cfg["engine_semantics_version"] = 5
    cfg["checkpoint_every"] = 0
    cfg["population"]["size"] = 20

    cfg_off = copy.deepcopy(cfg)
    cfg_off["world_state"] = {"enabled": False, "batched_commits": False, "offload_writer": False}
    src_run_id, db_off = _run_ticks(cfg_off, 4, tmp_path / "s5_off")

    cfg_on = copy.deepcopy(cfg)
    cfg_on["world_state"] = {"enabled": True, "batched_commits": True, "offload_writer": "auto"}
    _, db_on = _run_ticks(cfg_on, 4, tmp_path / "s5_on")

    _assert_live_tables_identical(db_off, db_on)

    replay_store, replay_world, _ = open_run(
        {"world_state": {"enabled": True, "batched_commits": True, "offload_writer": "auto"}},
        None,
        src_run_id,
        data_dir=tmp_path / "s5_off",
    )
    try:
        assert replay_world.economy.world_state is not None
        asyncio.run(replay_headless(replay_world, 4))
        proof = verify_replay(db_off, replay_store.path)
        assert proof["exact"], f"Semantics 5 replay diverged: {proof['differences']}"
        assert replay_world.gateway._replay_compatibility_fallback_count == 0
    finally:
        replay_world.close()
        replay_store.close()


@pytest.mark.parametrize("batched", [False, True])
def test_night_close_exception_restores_prng_in_memory_and_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batched: bool
) -> None:
    """Crashing mid-NIGHT_CLOSE restores both in-memory PRNGs and run_meta PRNG state."""
    cfg = load_config("runs/base.yaml")
    cfg["checkpoint_every"] = 0
    cfg["population"]["size"] = 12
    cfg["world_state"] = {"enabled": True, "batched_commits": batched, "offload_writer": False}

    store, world, _ = open_run(cfg, None, None, data_dir=tmp_path / f"b_{int(batched)}")
    try:
        # Advance 1 clean tick so genesis/tick-1 PRNG state is persisted.
        asyncio.run(world.step())
        eng_before = world.engine_prng.getstate()
        life_before = world.lifecycle_prng.getstate()
        db_life_before = store.get_meta()["lifecycle_prng_state"]

        def crash_night_close(tick: int) -> None:
            world.engine_prng.random()
            world.lifecycle_prng.random()
            raise RuntimeError("boom after prng draw")

        monkeypatch.setattr(world, "_phase_night_close", crash_night_close)
        with pytest.raises(RuntimeError, match="boom after prng draw"):
            asyncio.run(world.step())

        assert world.engine_prng.getstate() == eng_before
        assert world.lifecycle_prng.getstate() == life_before
        assert store.get_meta()["lifecycle_prng_state"] == db_life_before
        assert store._savepoint_depth == 0
    finally:
        world.close()
        store.close()


def test_pre_loop_collect_online_turns_error_does_not_leak_savepoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Errors during Semantics >= 9 collect_online_turns must never leak a write batch."""
    cfg = load_config("runs/base.yaml")
    cfg["engine_semantics_version"] = 9
    cfg["checkpoint_every"] = 0
    cfg["population"]["size"] = 12
    cfg["world_state"] = {"enabled": True, "batched_commits": True, "offload_writer": False}

    store, world, _ = open_run(cfg, None, None, data_dir=tmp_path)
    try:
        async def boom_collect(tick: int) -> None:
            raise RuntimeError("online turn failure")

        monkeypatch.setattr(world.runtime.external, "collect_online_turns", boom_collect)
        with pytest.raises(RuntimeError, match="online turn failure"):
            asyncio.run(world.step())

        assert store._savepoint_depth == 0
        assert not store.conn.in_transaction
    finally:
        world.close()
        store.close()


def test_offload_writer_cancellation_mid_execution_prevents_double_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancelling step() while offloaded EXECUTION runs advances frontier instead of double-executing."""
    import threading

    cfg = load_config("runs/base.yaml")
    cfg["checkpoint_every"] = 0
    cfg["population"]["size"] = 16
    cfg["world_state"] = {"enabled": True, "batched_commits": True, "offload_writer": True}

    store, world, _ = open_run(cfg, None, None, data_dir=tmp_path)
    try:
        entered = threading.Event()
        release = threading.Event()
        orig_exec = world.runtime.execute_decisions

        def slow_exec(tick: int, decisions: list[dict]) -> None:
            entered.set()
            release.wait(timeout=2.0)
            orig_exec(tick, decisions)

        monkeypatch.setattr(world.runtime, "execute_decisions", slow_exec)

        async def _cancel_during_exec() -> None:
            task = asyncio.create_task(world.step())
            deadline = asyncio.get_running_loop().time() + 10.0
            try:
                while not entered.is_set() and not task.done():
                    if asyncio.get_running_loop().time() >= deadline:
                        raise TimeoutError("timed out waiting for offloaded EXECUTION handshake")
                    await asyncio.sleep(0.005)
                if task.done():
                    # Propagate any early failure instead of hanging.
                    await task
                    raise AssertionError("world.step() completed before entering slow_exec")
                task.cancel()
                await asyncio.sleep(0.01)
                release.set()
                with pytest.raises(asyncio.CancelledError):
                    await task
            finally:
                release.set()
                if not task.done():
                    task.cancel()
                    try:
                        await task
                    except BaseException:
                        pass

        asyncio.run(_cancel_during_exec())
        meta = store.get_meta()
        assert store._savepoint_depth == 0
        # EXECUTION completed atomically on the worker thread, so frontier MUST advance past it.
        assert int(meta["active_tick"]) == 1
        assert str(meta["next_phase"]) == "MARKET"
        proposals_after_cancel = int(store.scalar("SELECT COUNT(*) FROM action_proposals WHERE tick=1"))
        assert proposals_after_cancel > 0

        # Resuming tick 1 completes without re-running EXECUTION.
        monkeypatch.setattr(world.runtime, "execute_decisions", orig_exec)
        asyncio.run(world.step())
        assert int(store.scalar("SELECT COUNT(*) FROM action_proposals WHERE tick=1")) == proposals_after_cancel
        ok, diag = world.economy.ledger.reconcile()
        assert ok, diag
    finally:
        world.close()
        store.close()


def test_firms_batch_cache_ledger_self_transfer_and_belief_cache_safety(tmp_path: Path) -> None:
    """Verify firm_batch_cache DEFAULT_PRODUCT merge, Ledger self-transfer & bank cache rollback,
    and Memory.cache_beliefs resilience against uncached agents and concurrent SQL upserts.
    """
    cfg = load_config("runs/base.yaml")
    cfg["checkpoint_every"] = 0
    cfg["population"]["size"] = 10
    store, world, _ = open_run(cfg, None, None, data_dir=tmp_path)
    try:
        # 1. firm_batch_cache merges DEFAULT_PRODUCT even when product_json='{}'.
        firm_id = int(store.scalar("SELECT id FROM firms WHERE status<>'bankrupt' ORDER BY id LIMIT 1"))
        agent_id = int(store.scalar("SELECT id FROM agents WHERE alive=1 AND kind='citizen' ORDER BY id LIMIT 1"))
        store.execute("UPDATE firms SET product_json='{}', inventory=5 WHERE id=?", (firm_id,))
        store.commit()
        with world.economy.firms.firm_batch_cache():
            res = world.economy.firms.buy_goods(1, agent_id, firm_id, 1)
            assert res["ok"], res
            assert res["unit_price_cents"] == 500

        # 2. Ledger.transfer rejects self-transfers and invalidates _bank_reserve_cache on rollback.
        acct_id = int(store.scalar("SELECT checking_account_id FROM agents WHERE id=?", (agent_id,)))
        with pytest.raises(LedgerError, match="distinct accounts"):
            world.economy.ledger.transfer(1, acct_id, acct_id, 100)
        with pytest.raises(RuntimeError):
            with store.savepoint("bank_rb"):
                res_acct = world.economy.ledger.create_account("bank", 999, "reserve", opening_cents=0)
                bid = store.insert(
                    "banks", name="GhostBank", reserve_account_id=res_acct,
                    equity_account_id=res_acct, status="open", currency_code="USD",
                )
                assert world.economy.ledger._bank_reserve(bid) == res_acct
                raise RuntimeError("rollback bank")
        assert world.economy.ledger._bank_reserve(bid) is None

        # 3. Memory.cache_beliefs handles uncached agents & concurrent SQL upserts without IntegrityError.
        other_id = int(store.scalar(
            "SELECT id FROM agents WHERE alive=1 AND id<>? ORDER BY id LIMIT 1", (agent_id,)
        ))
        with world.runtime.mem.cache_beliefs([agent_id]):
            # Uncached agent write succeeds.
            world.runtime.mem.set_belief(other_id, "sentiment", 0.25, 1)
            # Concurrent direct SQL upsert for cached agent followed by cached update succeeds.
            store.execute(
                "INSERT INTO beliefs (agent_id, key, value, updated_tick) VALUES (?, 'claim:99', 0.4, 1)",
                (agent_id,),
            )
            world.runtime.mem.apply_belief_updates(agent_id, [{"key": "claim:99", "value": 0.7}], 1)
        assert float(store.scalar(
            "SELECT value FROM beliefs WHERE agent_id=? AND key='claim:99'", (agent_id,)
        )) == pytest.approx(0.7)

        # 4. Conversations._base_pool detects in-place social_ties.weight updates.
        tie = store.query_one("SELECT id, agent_a, agent_b, weight FROM social_ties ORDER BY id LIMIT 1")
        assert tie is not None
        world.conversations.plan_pairs(1)
        new_weight = float(tie["weight"]) + 0.5
        store.execute("UPDATE social_ties SET weight=? WHERE id=?", (new_weight, int(tie["id"])))
        world.conversations.plan_pairs(2)
        refreshed = [w for w, a, b in world.conversations._base_pool if a == int(tie["agent_a"]) and b == int(tie["agent_b"])]
        assert refreshed and refreshed[0] >= new_weight - 1e-9

        # 5. RunController disables cross-await inference write batching on shared server store.
        from server.controller import RunController
        assert world._can_batch_inference_phase_writes() is True
        RunController(world)
        assert world._can_batch_inference_phase_writes() is False

        # 6. firm_batch_cache invalidates on bankrupt_firm and savepoint rollback.
        store.execute("UPDATE firms SET inventory=10 WHERE id=?", (firm_id,))
        store.commit()
        with world.economy.firms.firm_batch_cache():
            with pytest.raises(RuntimeError):
                with store.savepoint("buy_rb"):
                    r_ok = world.economy.firms.buy_goods(1, agent_id, firm_id, 2)
                    assert r_ok["ok"]
                    raise RuntimeError("abort purchase")
            # Inventory after rolled-back buy must still be 10, not 8.
            r_after_rb = world.economy.firms.buy_goods(1, agent_id, firm_id, 10)
            assert r_after_rb["ok"] and r_after_rb["qty"] == 10
            # Re-stock and bankrupt inside firm_batch_cache; subsequent buy must fail.
            store.execute("UPDATE firms SET inventory=5 WHERE id=?", (firm_id,))
            world.economy.firms.bankrupt_firm(1, firm_id, reason="test")
            r_bankrupt = world.economy.firms.buy_goods(1, agent_id, firm_id, 1)
            assert r_bankrupt == {"ok": False, "reason": "firm unavailable"}

        # 7. WorldState._sync_memory_store catches in-place UPDATE memories.importance.
        ws = world.economy.world_state
        assert ws is not None
        mid = world.runtime.mem.observe(agent_id, 1, "Initial observation.", importance=1.0)
        ws.hydrate(1, cohort_ids=[agent_id], include_memories=True)
        imp_before = [m[4] for m in ws.recent_memories_by_agent[agent_id] if m[0] == mid]
        assert imp_before == [1.0]
        # Direct SQL UPDATE bypasses insert/delete counts; next hydrate must reflect 7.5.
        store.conn.execute("UPDATE memories SET importance=7.5 WHERE id=?", (mid,))
        ws.invalidate()
        ws.hydrate(2, cohort_ids=[agent_id], include_memories=True)
        imp_after = [m[4] for m in ws.recent_memories_by_agent[agent_id] if m[0] == mid]
        assert imp_after == [7.5]

        # 8. numeric_claims handles >4300-digit integers cleanly without ValueError
        #    and matches Decimal.normalize() precision semantics.
        from agents.numeric_grounding import numeric_claims
        huge_digits = "9" * 4500
        claims = numeric_claims(f"Observed {huge_digits} units.")
        assert claims == {"1" + "0" * 4500}

        # 9. Benchmark _percentile uses nearest-rank ceiling indexing.
        from scripts.benchmark_world_state import _percentile
        assert _percentile(list(range(20)), 0.95) == 18.0
        assert _percentile(list(range(30)), 0.95) == 28.0
    finally:
        world.close()
        store.close()


def test_pr149_codex_p1_regressions(tmp_path: Path) -> None:
    """Cover PR #149 P1 review findings:
    1. coverage_first=True under Semantics 16+ preserves person_key ordering.
    2. Metrics HHI sums in ascending firm_id order (bit-identical to GROUP BY firm_id).
    3. EVENING rollback restores Conversations utterance history caches.
    """
    from engine.keyed_random import person_key

    cfg = load_config("runs/base.yaml")
    cfg["engine_semantics_version"] = 16
    cfg["checkpoint_every"] = 0
    cfg["population"]["size"] = 12
    cfg.setdefault("conversations", {})["coverage_first"] = True
    store, world, _ = open_run(cfg, None, None, data_dir=tmp_path)
    try:
        # 1. coverage_first + Semantics 16+ preserves person_key ordering.
        pairs = world.conversations.plan_pairs(1)
        assert pairs, "expected at least one conversation pair"
        for a, b in pairs:
            assert person_key(store, a) <= person_key(store, b)

        # 2. HHI summation matches ascending firm_id order bit-for-bit.
        store.execute("DELETE FROM events WHERE kind='goods_sale'")
        for fid, rev in ((3, 79619), (2, 56724), (1, 51094)):
            store.log_event(1, "goods_sale", {"firm_id": fid, "total_cents": rev}, phase="EXECUTION")
        store.commit()
        snap = world.metrics.snapshot(1)
        assert snap["hhi"] == world.metrics._market_hhi(1)

        # 3. EVENING write-batch rollback restores conversation utterance caches.
        before_used = set(world.conversations._used_line_keys)
        before_global = list(world.conversations._recent_global)
        batch = store.begin_write_batch("evening_rb_test")
        asyncio.run(world.conversations._converse(1, pairs[0][0], pairs[0][1], topic_slot=0))
        assert len(world.conversations._used_line_keys) > len(before_used)
        store.end_write_batch(batch, rollback=True)
        world.conversations.reload_history()
        assert set(world.conversations._used_line_keys) == before_used
        assert list(world.conversations._recent_global) == before_global
    finally:
        world.close()
        store.close()
