"""Phase 3B (MW-50) verification: Falsifiable emergence & coupling-gain (γ) diagnostics."""
from __future__ import annotations

import asyncio
from pathlib import Path
import sqlite3

import numpy as np
import pytest

from engine.store import Store
from research.emergence_diagnostics import (
    EMERGENCE_DIAGNOSTICS_SCHEMA,
    aggregate_arm_emergence,
    compare_coupled_vs_uncoupled,
    compute_coupling_gain,
    extract_world_emergence_diagnostics,
    simulate_coupled_cascade,
    simulate_uncoupled_agents,
)
from research.hashing import canonical_hashes
from run_config import load_config
from world.loop import World


def test_uncoupled_agents_yield_gamma_near_zero():
    """Acceptance #1a: Uncoupled heterogeneous independent agents yield γ ≈ 0."""
    gammas: list[float] = []
    for s in range(1, 16):
        mat = simulate_uncoupled_agents(n_agents=50, n_ticks=45, base_prob=0.18, seed=100 + s)
        res = compute_coupling_gain(mat, bootstrap_samples=400, permutation_samples=300, seed=s)
        assert res.signal_present is True
        gammas.append(res.gamma)
        # No individual uncoupled seed should look like a strong cascade.
        assert res.gamma < 0.08
    mean_gamma = float(np.mean(gammas))
    assert abs(mean_gamma) < 0.02, f"Expected γ ≈ 0 for uncoupled agents, got {mean_gamma}"
    # Single-world uncoupled null verdict check on representative seed.
    rep = compute_coupling_gain(
        simulate_uncoupled_agents(n_agents=60, n_ticks=60, base_prob=0.15, seed=777),
        bootstrap_samples=600,
        permutation_samples=400,
        seed=777,
    )
    assert rep.verdict == "uncoupled_null"
    assert abs(rep.gamma) < 0.03
    assert abs(rep.lagged_peer_coupling) < 0.08


def test_socially_coupled_rumor_cascade_yields_positive_gamma_and_significant_delta():
    """Acceptance #1b: Socially coupled rumor/bank-run cascades yield γ > 0 and Δγ > 0."""
    uncoupled_gammas: list[float] = []
    coupled_gammas: list[float] = []
    seeds = list(range(1, 13))
    for s in seeds:
        u_mat = simulate_uncoupled_agents(n_agents=45, n_ticks=40, base_prob=0.12, seed=200 + s)
        c_mat = simulate_coupled_cascade(
            n_agents=45,
            n_ticks=40,
            base_prob=0.03,
            coupling_strength=0.75,
            rumor_ticks=(10, 24),
            seed=200 + s,
        )
        u_res = compute_coupling_gain(u_mat, bootstrap_samples=400, permutation_samples=300, seed=s)
        c_res = compute_coupling_gain(c_mat, bootstrap_samples=400, permutation_samples=300, seed=s)
        assert c_res.verdict == "emergent_coupled_cascade"
        assert c_res.gamma > 0.15
        assert c_res.ci95_bootstrap is not None and c_res.ci95_bootstrap[0] > 0.05
        assert c_res.permutation_p_value is not None and c_res.permutation_p_value < 0.01
        assert c_res.lagged_peer_coupling > 0.15
        assert c_res.variance_amplification_ratio > 5.0
        uncoupled_gammas.append(u_res.gamma)
        coupled_gammas.append(c_res.gamma)

    comp = compare_coupled_vs_uncoupled(
        coupled_gammas,
        uncoupled_gammas,
        seeds=seeds,
        bootstrap_samples=1000,
        permutation_samples=1000,
        seed=42,
    )
    assert comp["status"] == "estimated"
    assert comp["verdict"] == "statistically_significant_coupling"
    assert comp["mean_gamma_delta"] > 0.15
    assert comp["ci95_bootstrap"][0] > 0.10
    assert comp["permutation_p_value"] < 0.01


def test_coupling_gain_validation_and_zero_variance_edge_cases():
    """Zero-variance or degenerate matrices report insufficient_signal cleanly; non-finite rejects."""
    flat = np.zeros((10, 10), dtype=np.float64)
    res = compute_coupling_gain(flat)
    assert res.signal_present is False
    assert res.verdict == "insufficient_signal"
    assert res.gamma == 0.0

    tiny = np.ones((1, 10), dtype=np.float64)
    assert compute_coupling_gain(tiny).verdict == "insufficient_signal"

    bad = np.array([[1.0, float("nan"), 0.0], [0.0, 1.0, 0.0]])
    with pytest.raises(ValueError, match="finite"):
        compute_coupling_gain(bad)

    with pytest.raises(ValueError, match="identical length"):
        compare_coupled_vs_uncoupled([0.1, 0.2], [0.1])


def test_extract_world_emergence_diagnostics_is_read_only_and_hash_invariant(tmp_path: Path):
    """World DB emergence extraction never mutates SQLite artifacts or leaves sidecars."""
    cfg = load_config("runs/agentscity-rehearsal-14d.yaml")
    cfg["population"] = {"size": 14}
    db_path = tmp_path / "emergence-run.db"
    store = Store(str(db_path))
    store.init_run_meta("emergence-ro-test", 42, cfg)
    world = World(store, cfg)
    world.initialize()
    asyncio.run(world.run(max_ticks=8))
    store.commit()
    before_hash = canonical_hashes(store.conn)["authoritative_sha256"]
    world.close()

    # Force journal cleanup so DB is standalone closed, then check zero sidecars created.
    conn_cleanup = sqlite3.connect(str(db_path))
    conn_cleanup.execute("PRAGMA journal_mode=DELETE")
    conn_cleanup.close()
    before_bytes = db_path.read_bytes()

    diag = extract_world_emergence_diagnostics(db_path, bootstrap_samples=200, permutation_samples=200)
    assert diag["schema"] == EMERGENCE_DIAGNOSTICS_SCHEMA
    assert diag["run_id"] == "emergence-ro-test"
    assert diag["as_of_tick"] == 8
    assert diag["agents_analyzed"] >= 14
    assert diag["ticks_analyzed"] == 8
    assert isinstance(diag["coupling_gain_gamma"], float)
    assert diag["message_cascade"]["total_messages"] >= 1

    # Byte-identical DB file + zero WAL/SHM sidecar pollution!
    assert db_path.read_bytes() == before_bytes
    assert not Path(str(db_path) + "-wal").exists()
    assert not Path(str(db_path) + "-shm").exists()

    ro_conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        assert canonical_hashes(ro_conn)["authoritative_sha256"] == before_hash
    finally:
        ro_conn.close()

    agg = aggregate_arm_emergence([diag, diag])
    assert agg["n_seeds"] == 2
    assert agg["mean_gamma"] == diag["coupling_gain_gamma"]
