"""Tests for read-only DuckDB / Parquet analytics helpers over SQLite runs."""
from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path

import pytest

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
