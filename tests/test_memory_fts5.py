"""Tests for SQLite FTS5 BM25 memory retrieval, batched access updates, and v29 migration."""
from __future__ import annotations

from pathlib import Path

import pytest

from agents.memory import Memory, build_fts5_query
from engine.schema import SCHEMA_VERSION
from engine.store import Store


def _seed_agent(store: Store, agent_id: int = 1) -> int:
    store.execute(
        "INSERT INTO agents (id, name, kind) VALUES (?, ?, 'citizen')",
        (agent_id, f"Agent {agent_id}"),
    )
    store.commit()
    return agent_id


def test_fts5_recalls_historical_memories_beyond_200_rows_deterministically(tmp_path: Path) -> None:
    """FTS5 BM25 retrieval recalls relevant old memories past the legacy LIMIT 200 cutoff."""
    store = Store(str(tmp_path / "fts5.db"))
    try:
        agent_id = _seed_agent(store, 1)
        mem = Memory(store, config={"memory": {"fts5_enabled": True}})

        # Insert historical target memories at ticks 1-3 (will sit well beyond the newest 200 rows).
        target_1 = mem.observe(
            agent_id,
            1,
            "Northstar semiconductor foundry suffered a severe cobalt supply shortage.",
            importance=2.0,
            entities=["firm:7", "cobalt"],
        )
        target_2 = mem.observe(
            agent_id,
            2,
            "Emergency cobalt rationing raised semiconductor wafer quotes by forty percent.",
            importance=2.5,
            entities=["firm:7", "cobalt"],
        )

        # Push those memories well beyond the 200-row recency window with 320 newer observations.
        filler_rows = [
            (
                agent_id,
                10 + i,
                "observation",
                f"Routine neighborhood grocery shopping trip number {i} for bread and milk.",
                1.0,
                '["self"]',
                10 + i,
                0,
            )
            for i in range(320)
        ]
        mem.observe_many(filler_rows)
        store.commit()

        # Legacy retrieval (use_fts5=False) only scans the latest 200 rows and misses ticks 1-2.
        legacy_hits = mem.retrieve(
            agent_id,
            tick=340,
            k=5,
            query_entities=["firm:7"],
            use_fts5=False,
        )
        legacy_ids = {int(r["id"]) for r in legacy_hits}
        assert target_1 not in legacy_ids
        assert target_2 not in legacy_ids

        # FTS5 retrieval recalls both historical cobalt/semiconductor memories deterministically.
        fts_hits_1 = mem.retrieve(
            agent_id,
            tick=340,
            k=5,
            query_entities=["firm:7"],
            query_text="semiconductor cobalt supply shortage rationing",
            use_fts5=True,
        )
        fts_hits_2 = mem.retrieve(
            agent_id,
            tick=340,
            k=5,
            query_entities=["firm:7"],
            query_text="semiconductor cobalt supply shortage rationing",
            use_fts5=True,
        )
        hit_ids_1 = [int(r["id"]) for r in fts_hits_1]
        hit_ids_2 = [int(r["id"]) for r in fts_hits_2]
        assert hit_ids_1 == hit_ids_2, "FTS5 BM25 retrieval must be deterministic"
        assert target_1 in hit_ids_1
        assert target_2 in hit_ids_1
    finally:
        store.close()


def test_fts5_query_sanitization_handles_operators_and_punctuation(tmp_path: Path) -> None:
    """Arbitrary punctuation and FTS5 boolean operators never trigger SQLite syntax errors."""
    assert build_fts5_query("AND OR NOT NEAR") == ""
    q = build_fts5_query('bank:1 AND "run*" OR (insolvency) -panic^2 NEAR/3 deposit')
    assert "AND" not in q.split('"')[0]
    assert '"bank 1"' in q
    assert '"insolvency"' in q
    assert '"deposit"' in q

    store = Store(str(tmp_path / "fts5_inject.db"))
    try:
        agent_id = _seed_agent(store, 1)
        mem = Memory(store, config={"memory": {"fts5_enabled": True}})
        mem.observe(agent_id, 1, "Depositors questioned bank insolvency during the run.", importance=2.0)
        store.commit()

        # Must not raise sqlite3.OperationalError on hostile syntax.
        for nasty in (
            '"""***)))(((',
            "AND OR NOT NEAR",
            'text:insolvency OR -bank* ^99 :foo',
            "insolvency; DROP TABLE memories; --",
        ):
            rows = mem.retrieve(agent_id, tick=5, k=3, query_text=nasty, use_fts5=True)
            assert isinstance(rows, list)
    finally:
        store.close()


def test_fts5_update_and_delete_triggers_keep_index_consistent(tmp_path: Path) -> None:
    """UPDATE OF text and DELETE on memories mark memories_fts_state dirty and rebuild cleanly."""
    store = Store(str(tmp_path / "fts5_mut.db"))
    try:
        agent_id = _seed_agent(store, 1)
        mem = Memory(store, config={"memory": {"fts5_enabled": True}})
        mid_keep = mem.observe(agent_id, 1, "Unique titanium refinery expansion approved.", importance=2.0)
        mid_edit = mem.observe(agent_id, 2, "Old zirconium rumor circulated briefly.", importance=2.0)
        mid_del = mem.observe(agent_id, 3, "Temporary vanadium shipment delayed.", importance=2.0)
        store.commit()

        # Initial sync indexes all three.
        assert mem.sync_fts5() == 3
        assert store.scalar("SELECT dirty FROM memories_fts_state WHERE id=1") == 0

        # Mutate text and delete one row -> triggers set dirty=1.
        store.execute(
            "UPDATE memories SET text=? WHERE id=?",
            ("Revised lithium battery contract finalized.", mid_edit),
        )
        assert store.scalar("SELECT dirty FROM memories_fts_state WHERE id=1") == 1
        store.execute("DELETE FROM memories WHERE id=?", (mid_del,))
        store.commit()

        # Next retrieve syncs/rebuilds cleanly: old/deleted terms vanish, new term is found.
        lithium_hits = mem.retrieve(agent_id, tick=10, k=5, query_text="lithium battery", use_fts5=True)
        assert [int(r["id"]) for r in lithium_hits if int(r["id"]) == mid_edit] == [mid_edit]
        assert store.scalar("SELECT dirty FROM memories_fts_state WHERE id=1") == 0

        # Old text and deleted row must not match via FTS5.
        assert store.scalar(
            "SELECT COUNT(*) FROM memories_fts WHERE memories_fts MATCH '\"zirconium\"'"
        ) == 0
        assert store.scalar(
            "SELECT COUNT(*) FROM memories_fts WHERE memories_fts MATCH '\"vanadium\"'"
        ) == 0
        assert store.scalar(
            "SELECT COUNT(*) FROM memories_fts WHERE memories_fts MATCH '\"titanium\"'"
        ) == 1
        assert mid_keep > 0
    finally:
        store.close()


def test_retrieve_defers_and_batches_access_updates_without_read_time_writes(tmp_path: Path) -> None:
    """Inside batch_access_updates(), retrieve() performs zero SQL UPDATEs until context exit."""
    store = Store(str(tmp_path / "batch_access.db"))
    try:
        agent_id = _seed_agent(store, 1)
        mem = Memory(store)
        ids = [
            mem.observe(agent_id, t, f"Economic observation {t} about interest rates.", importance=1.5)
            for t in range(1, 12)
        ]
        store.commit()

        update_sqls: list[str] = []
        orig_execute = store.execute
        orig_update = store.update

        def spy_execute(sql: str, params=()):
            if "UPDATE memories" in sql:
                update_sqls.append(sql)
            return orig_execute(sql, params)

        def spy_update(table: str, row_id: int, **cols):
            if table == "memories":
                update_sqls.append(f"UPDATE {table}")
            return orig_update(table, row_id, **cols)

        store.execute = spy_execute  # type: ignore[assignment]
        store.update = spy_update  # type: ignore[assignment]
        try:
            with mem.batch_access_updates():
                rows_a = mem.retrieve(agent_id, tick=20, k=4)
                rows_b = mem.retrieve(agent_id, tick=21, k=4)
                # Zero UPDATE statements executed during reads!
                assert update_sqls == [], f"unexpected read-time UPDATEs: {update_sqls}"
                assert len(rows_a) == 4 and len(rows_b) == 4
            # Exactly one batched UPDATE flushed on context exit.
            assert len(update_sqls) == 1
        finally:
            store.execute = orig_execute  # type: ignore[assignment]
            store.update = orig_update  # type: ignore[assignment]

        accessed_ids = {int(r["id"]) for r in rows_a} | {int(r["id"]) for r in rows_b}
        for mid in ids:
            last_acc = int(store.scalar("SELECT last_accessed_tick FROM memories WHERE id=?", (mid,)))
            if mid in accessed_ids:
                assert last_acc == 21
            else:
                assert last_acc < 20
    finally:
        store.close()


def test_v029_migration_backfills_existing_memories_from_v28(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Upgrading a pre-v29 database backfills memories_fts for all pre-existing rows."""
    db_path = tmp_path / "v28_upgrade.db"
    # Build only the historical schema rather than rewinding a current DB
    # while leaving newer migration objects in place.
    with monkeypatch.context() as historical:
        historical.setattr("engine.schema.SCHEMA_VERSION", 28)
        historical.setattr("engine.store.SCHEMA_VERSION", 28)
        store = Store(str(db_path))
        try:
            store.init_run_meta("legacy-v28", 1, {"seed": 1})
            store.execute("INSERT INTO agents (id, name, kind) VALUES (1, 'Legacy Agent', 'citizen')")
            store.execute(
                "INSERT INTO memories (agent_id, tick, kind, text, importance, entities_json, last_accessed_tick, demoted) "
                "VALUES (1, 1, 'observation', 'Pre-migration tungsten foundry merger confirmed.', 2.0, '[]', 1, 0)"
            )
            store.commit()
            assert store.scalar("SELECT MAX(version) FROM schema_migrations") == 28
            assert store.scalar("SELECT schema_version FROM run_meta WHERE id=1") == 28
            assert store.scalar(
                "SELECT COUNT(*) FROM sqlite_master WHERE name IN ('memories_fts','education_schools')"
            ) == 0
        finally:
            store.close()

    # Re-opening with Store runs initialize_schema -> v029 migration + backfill automatically.
    upgraded = Store(str(db_path))
    try:
        assert int(upgraded.scalar("SELECT schema_version FROM run_meta WHERE id=1")) == SCHEMA_VERSION
        mig_row = upgraded.query_one(
            "SELECT version, name, status FROM schema_migrations WHERE version=29"
        )
        assert (int(mig_row["version"]), str(mig_row["name"]), str(mig_row["status"])) == (
            29,
            "memories_fts5",
            "applied",
        )
        hits = upgraded.query_tuples(
            "SELECT rowid FROM memories_fts WHERE memories_fts MATCH '\"tungsten\"'"
        )
        assert len(hits) == 1
    finally:
        upgraded.close()


def test_fts5_readonly_unsynced_fallback_gap_insert_unicode_and_batch_abort(tmp_path: Path) -> None:
    """Verify read-only fallback on unsynced DBs, gap-ID insert trigger, Unicode/entity queries,
    and batch_access_updates not flushing partial writes on exception.
    """
    db_path = tmp_path / "fts_edge.db"
    store = Store(str(db_path))
    try:
        store.init_run_meta("fts-edge", 1, {"seed": 1})
        store.execute("INSERT INTO agents (id, name, kind) VALUES (1, 'Edge Agent', 'citizen')")
        mem = Memory(store, {"memory": {"fts5_enabled": False}})
        target_id = mem.observe(
            1, 1, "Molybdenum foundry in café München 東京 negotiated with bank:2.", importance=1.0
        )
        for t in range(2, 240):
            mem.observe(1, t, f"Routine daily errand number {t}.", importance=1.0)
        store.commit()

        # Unicode + entity:id query builder preserves Unicode letters and entity phrase.
        q = build_fts5_query(query_text="café München 東京", query_entities=["bank:2"])
        assert '"café"' in q and '"münchen"' in q and '"東京"' in q
        assert '"bank 2"' in q and '"2"' not in q.split(" OR ")

        # Batch access updates must NOT flush when the wrapped block raises.
        with pytest.raises(RuntimeError, match="abort batch"):
            with mem.batch_access_updates():
                mem.retrieve(1, 250, k=3, use_fts5=False)
                raise RuntimeError("abort batch")
        assert int(store.scalar("SELECT COUNT(*) FROM memories WHERE last_accessed_tick=250")) == 0

        # Gap-ID insert below max_synced_id marks memories_fts_state dirty and syncs cleanly.
        mem.sync_fts5()
        store.execute("DELETE FROM memories WHERE id=?", (target_id + 1,))
        mem.sync_fts5()
        store.execute(
            "INSERT INTO memories (id, agent_id, tick, kind, text, importance, entities_json, last_accessed_tick, demoted) "
            "VALUES (?, 1, 2, 'observation', 'Gap inserted zirconium contract.', 2.0, '[]', 2, 0)",
            (target_id + 1,),
        )
        assert int(store.scalar("SELECT dirty FROM memories_fts_state WHERE id=1")) == 1
        mem.sync_fts5()
        gap_hits = mem.retrieve(1, 260, k=5, query_text="zirconium contract", use_fts5=True)
        assert any(int(r["id"]) == target_id + 1 for r in gap_hits)

        # Write a fresh unsynced historical row (with fts5_enabled=False so it stays unsynced).
        store.execute("UPDATE memories_fts_state SET max_synced_id=0, dirty=0 WHERE id=1")
        store.commit()
    finally:
        store.close()

    # Reopen strictly read-only with max_synced_id=0; FTS5 retrieval must still recall target_id!
    ro_store = Store(str(db_path), create=False, read_only=True)
    try:
        ro_mem = Memory(ro_store, {"memory": {"fts5_enabled": True}})
        hits = ro_mem.retrieve(
            1, 260, k=5, query_text="molybdenum café München 東京",
            query_entities=["bank:2"], use_fts5=True, mark_access=False,
        )
        assert any(int(r["id"]) == target_id for r in hits), (
            f"read-only fallback missed target_id={target_id}; got {[r['id'] for r in hits]}"
        )
    finally:
        ro_store.close()


def test_v029_migration_degrades_safely_when_sqlite_lacks_fts5(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fresh Store creation and recall degrade cleanly on SQLite builds without FTS5."""
    from engine.migrations import v029_memories_fts

    monkeypatch.setattr(v029_memories_fts, "sqlite_has_fts5", lambda _conn: False)
    db_path = tmp_path / "no_fts5.db"
    store = Store(str(db_path))
    try:
        assert int(store.scalar("SELECT schema_version FROM run_meta WHERE id=1") or 0) == 0
        assert store.query_one(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memories_fts'"
        ) is None
        assert store.query_one(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memories_fts_state'"
        ) is not None
        store.init_run_meta("no-fts5", 1, {"seed": 1})
        store.execute("INSERT INTO agents (id, name, kind) VALUES (1, 'Fallback Agent', 'citizen')")
        mem = Memory(store, {"memory": {"fts5_enabled": False}})
        target_id = mem.observe(1, 1, "Rare palladium smelter announcement.", importance=1.0)
        for t in range(2, 230):
            mem.observe(1, t, f"Routine note {t}.", importance=1.0)
        store.commit()
        # Even without memories_fts, both default recall and explicit use_fts5=True succeed.
        assert len(mem.retrieve(1, 240, k=4, use_fts5=False)) == 4
        hits = mem.retrieve(1, 240, k=4, query_text="palladium smelter", use_fts5=True)
        assert any(int(r["id"]) == target_id for r in hits)
    finally:
        store.close()
