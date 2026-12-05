"""Tests for read-only DuckDB / Parquet analytics helpers over SQLite runs."""
from __future__ import annotations

import asyncio
import hashlib
import os
from pathlib import Path

import pytest

from engine.store import Store, open_read_only_connection
from research.analytics_duckdb import (
    compare_branches_duckdb,
    export_run_parquet_rollup,
    open_readonly_duckdb,
)
from run import open_run
from tests.test_hosted_supervisor import tiny_profile


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(65536):
            h.update(chunk)
    return h.hexdigest()


def _create_run_db(
    tmp_path: Path, *, seed: int, ticks: int = 3, pop_size: int | None = None
) -> Path:
    cfg = tiny_profile()
    cfg["seed"] = seed
    cfg["checkpoint_every"] = 0
    if pop_size is not None:
        cfg["population"] = {**(cfg.get("population") or {}), "size": pop_size}
    store, world, _ = open_run(cfg, None, None, data_dir=tmp_path)
    try:
        for _ in range(ticks):
            asyncio.run(world.step())
        store.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return Path(store.path)
    finally:
        world.close()
        store.close()


def test_export_run_parquet_rollup_is_readonly_and_does_not_mutate_db(tmp_path: Path) -> None:
    pytest.importorskip("duckdb")
    db_path = _create_run_db(tmp_path / "run_a", seed=42, ticks=3)
    before_hash = _sha256(db_path)
    before_size = db_path.stat().st_size

    out_dir = tmp_path / "parquet_out"
    manifest = export_run_parquet_rollup(db_path, out_dir)

    assert manifest["tick"] == 3
    assert set(manifest["tables"].keys()) == {"macro_metrics", "entity_balances", "events_summary"}
    for name, info in manifest["tables"].items():
        pq = Path(info["path"])
        assert pq.is_file(), f"missing parquet output for {name}"
        assert info["rows"] > 0, f"expected non-empty rollup for {name}"
        assert info["bytes"] > 0

    # Source SQLite file must remain byte-for-byte untouched (no copy or mutation).
    assert _sha256(db_path) == before_hash
    assert db_path.stat().st_size == before_size
    assert list(out_dir.glob("*.db")) == []


def test_compare_branches_duckdb_computes_deltas_without_mutating_sources(tmp_path: Path) -> None:
    pytest.importorskip("duckdb")
    base_db = _create_run_db(tmp_path / "base", seed=42, ticks=3, pop_size=4)
    branch_db = _create_run_db(tmp_path / "branch", seed=777, ticks=3, pop_size=10)

    base_hash = _sha256(base_db)
    branch_hash = _sha256(branch_db)

    diff = compare_branches_duckdb(base_db, branch_db)
    assert diff["base"]["tick"] == 3
    assert diff["branch"]["tick"] == 3
    assert len(diff["metric_deltas"]) > 0
    assert any(
        row["delta"] is not None and abs(float(row["delta"])) > 0.0
        for row in diff["metric_deltas"]
    ), "expected divergent seeds to produce at least one non-zero metric delta"

    assert _sha256(base_db) == base_hash
    assert _sha256(branch_db) == branch_hash


def test_open_readonly_duckdb_rejects_invalid_inputs(tmp_path: Path) -> None:
    pytest.importorskip("duckdb")
    db_path = _create_run_db(tmp_path / "valid", seed=11, ticks=1)

    with pytest.raises(ValueError, match="at least one"):
        open_readonly_duckdb({})

    with pytest.raises(ValueError, match="invalid DuckDB attachment alias"):
        open_readonly_duckdb({"bad; DROP TABLE x": db_path})

    with pytest.raises(FileNotFoundError, match="run database not found"):
        open_readonly_duckdb({"missing": tmp_path / "does_not_exist.db"})


def test_duckdb_readonly_wal_invariance_zero_sidecars_and_null_phase_collapse(tmp_path: Path) -> None:
    """Closed WAL-header DBs in chmod 0444/0555 dirs work cleanly with zero -wal/-shm sidecars,
    preserving open_read_only_connection(require_closed=True) and collapsing NULL/'' phases.
    """
    duckdb = pytest.importorskip("duckdb")
    ro_dir = tmp_path / "ro_artifact_dir"
    ro_dir.mkdir()
    db_path = _create_run_db(ro_dir, seed=99, ticks=2)

    # Insert one NULL-phase and one empty-string-phase event on the same (tick, kind).
    s = Store(str(db_path))
    try:
        s.execute(
            "INSERT INTO events (tick, phase, kind, subject_type, subject_id, importance, payload_json, created_at) "
            "VALUES (99, NULL, 'null_phase_evt', 'system', NULL, 2.0, '{}', '2026-01-01T00:00:00Z')"
        )
        s.execute(
            "INSERT INTO events (tick, phase, kind, subject_type, subject_id, importance, payload_json, created_at) "
            "VALUES (99, '', 'null_phase_evt', 'system', NULL, 1.5, '{}', '2026-01-01T00:00:00Z')"
        )
        s.commit()
    finally:
        s.close()

    before_files = sorted(p.name for p in ro_dir.iterdir())
    assert before_files == [db_path.name], f"expected standalone DB, got {before_files}"
    before_hash = _sha256(db_path)

    # Lock both DB file (0444) and directory (0555) read-only.
    os.chmod(db_path, 0o444)
    os.chmod(ro_dir, 0o555)
    try:
        out_dir = tmp_path / "ro_parquet"
        manifest = export_run_parquet_rollup(db_path, out_dir)
        assert manifest["tick"] == 2
        ev_pq = manifest["tables"]["events_summary"]["path"]
        c = duckdb.connect(":memory:")
        try:
            null_rows = c.execute(
                "SELECT tick, phase, kind, event_count, total_importance "
                f"FROM read_parquet('{ev_pq}') WHERE kind='null_phase_evt'"
            ).fetchall()
        finally:
            c.close()
        assert null_rows == [(99, "", "null_phase_evt", 2, pytest.approx(3.5))]

        diff = compare_branches_duckdb(db_path, db_path)
        assert diff["base"]["tick"] == 2
        assert all(d["delta"] == 0.0 for d in diff["metric_deltas"])
    finally:
        os.chmod(ro_dir, 0o755)
        os.chmod(db_path, 0o644)

    # Zero -wal/-shm sidecars left behind and strict require_closed=True still passes.
    assert sorted(p.name for p in ro_dir.iterdir()) == [db_path.name]
    assert _sha256(db_path) == before_hash
    ro_conn = open_read_only_connection(str(db_path), require_closed=True)
    ro_conn.close()
