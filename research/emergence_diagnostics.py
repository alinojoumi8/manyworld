"""Falsifiable emergence and social-coupling diagnostics (coupling gain γ).

Separates genuine multi-agent social cascades (rumor propagation, bank runs,
synchronized panic) from uncoupled individual/LLM prior artifacts using:

1. Cross-agent excess-variance coupling gain ``γ`` (exact null expectation 0
   for independent agents regardless of heterogeneous individual base rates;
   approaches 1 under synchronized multi-agent cascades).
2. Phase-preserving circular-shift / time-permutation null p-value.
3. Tick-resampling percentile bootstrap 95% confidence interval (zero
   duplicate-agent diagonal bias).
4. Leave-one-out lagged peer-influence correlation (t-1 peers -> t actor).
5. Paired-seed coupled-vs-uncoupled Δγ bootstrap + sign-flip permutation test.
6. Strictly read-only world SQLite extractor (zero DB mutation, zero sidecars).
"""
from __future__ import annotations

from dataclasses import dataclass
import math
from pathlib import Path
import sqlite3
from typing import Any, Mapping, Sequence

import numpy as np

from engine.store import open_read_only_connection

EMERGENCE_DIAGNOSTICS_SCHEMA = "manyworld-emergence-diagnostics-v1"

_WITHDRAWAL_EVENT_KINDS: frozenset[str] = frozenset({
    "bank_run",
    "bank_withdrawal",
    "bank_distress",
    "bank_failure",
    "depositor_haircut",
    "deposit_move",
    "panic_withdrawal",
    "savings_withdrawal",
})


@dataclass(frozen=True)
class CouplingGainResult:
    """Falsifiable coupling-gain summary for one agent-by-tick behavioral panel."""

    gamma: float
    variance_amplification_ratio: float
    lagged_peer_coupling: float
    ci95_bootstrap: tuple[float, float] | None
    permutation_p_value: float | None
    n_agents: int
    n_ticks: int
    mean_agent_variance: float
    macro_variance: float
    null_macro_variance: float
    signal_present: bool
    verdict: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "gamma": round(self.gamma, 6),
            "variance_amplification_ratio": round(self.variance_amplification_ratio, 6),
            "lagged_peer_coupling": round(self.lagged_peer_coupling, 6),
            "ci95_bootstrap": (
                [round(self.ci95_bootstrap[0], 6), round(self.ci95_bootstrap[1], 6)]
                if self.ci95_bootstrap is not None
                else None
            ),
            "permutation_p_value": (
                round(self.permutation_p_value, 6)
                if self.permutation_p_value is not None
                else None
            ),
            "n_agents": self.n_agents,
            "n_ticks": self.n_ticks,
            "mean_agent_variance": round(self.mean_agent_variance, 8),
            "macro_variance": round(self.macro_variance, 8),
            "null_macro_variance": round(self.null_macro_variance, 8),
            "signal_present": self.signal_present,
            "verdict": self.verdict,
        }


def _gamma_components(mat: np.ndarray) -> tuple[float, float, float, float, float]:
    """Compute (gamma, variance_ratio, mean_agent_var, macro_var, null_var) for K x T array."""
    n_agents, n_ticks = mat.shape
    if n_agents < 2 or n_ticks < 2:
        return 0.0, 1.0, 0.0, 0.0, 0.0
    agent_vars = np.var(mat, axis=1, ddof=1)
    mean_agent_var = float(np.mean(agent_vars))
    null_macro_var = mean_agent_var / float(n_agents)
    macro_series = np.mean(mat, axis=0)
    macro_var = float(np.var(macro_series, ddof=1))
    denom = mean_agent_var - null_macro_var
    if not math.isfinite(denom) or denom <= 1e-12:
        return 0.0, 1.0, mean_agent_var, macro_var, null_macro_var
    gamma = (macro_var - null_macro_var) / denom
    ratio = macro_var / null_macro_var if null_macro_var > 1e-12 else 1.0
    # Clamp numerical epsilon noise to exact theoretical bounds [-1/(K-1), 1].
    lower = -1.0 / float(n_agents - 1)
    gamma = max(lower, min(1.0, float(gamma)))
    return gamma, float(ratio), mean_agent_var, macro_var, null_macro_var


def _lagged_peer_coupling(mat: np.ndarray) -> float:
    """Pooled correlation between actor i at tick t and leave-one-out peers at tick t-1."""
    n_agents, n_ticks = mat.shape
    if n_agents < 2 or n_ticks < 3:
        return 0.0
    # Center each agent over time so heterogeneous static baselines cannot masquerade as contagion.
    centered = mat - np.mean(mat, axis=1, keepdims=True)
    total_prev = np.sum(centered[:, :-1], axis=0, keepdims=True)
    peer_prev = (total_prev - centered[:, :-1]) / float(n_agents - 1)
    curr = centered[:, 1:]
    x = peer_prev.ravel()
    y = curr.ravel()
    sx = float(np.std(x))
    sy = float(np.std(y))
    if sx <= 1e-12 or sy <= 1e-12:
        return 0.0
    corr = float(np.mean((x - np.mean(x)) * (y - np.mean(y))) / (sx * sy))
    if not math.isfinite(corr):
        return 0.0
    return max(-1.0, min(1.0, corr))


def compute_coupling_gain(
    matrix: Sequence[Sequence[float]] | np.ndarray,
    *,
    bootstrap_samples: int = 1000,
    permutation_samples: int = 500,
    seed: int = 42,
) -> CouplingGainResult:
    """Compute cross-agent coupling gain γ with bootstrap CI and permutation null test.

    ``matrix`` has shape ``(n_agents, n_ticks)``. Rows with non-finite values
    are rejected; a matrix with fewer than 2 agents, fewer than 3 ticks, or
    zero temporal variance reports ``verdict="insufficient_signal"``.
    """
    if bootstrap_samples < 1 or permutation_samples < 1:
        raise ValueError("bootstrap_samples and permutation_samples must be positive")
    arr = np.asarray(matrix, dtype=np.float64)
    if arr.ndim != 2:
        raise ValueError("matrix must be a 2D array of shape (n_agents, n_ticks)")
    if arr.size and not np.all(np.isfinite(arr)):
        raise ValueError("matrix must contain only finite numeric values")
    n_agents, n_ticks = int(arr.shape[0]), int(arr.shape[1])
    if n_agents < 2 or n_ticks < 3:
        return CouplingGainResult(
            gamma=0.0,
            variance_amplification_ratio=1.0,
            lagged_peer_coupling=0.0,
            ci95_bootstrap=None,
            permutation_p_value=None,
            n_agents=n_agents,
            n_ticks=n_ticks,
            mean_agent_variance=0.0,
            macro_variance=0.0,
            null_macro_variance=0.0,
            signal_present=False,
            verdict="insufficient_signal",
        )

    gamma, ratio, mean_var, macro_var, null_var = _gamma_components(arr)
    if mean_var <= 1e-12:
        return CouplingGainResult(
            gamma=0.0,
            variance_amplification_ratio=1.0,
            lagged_peer_coupling=0.0,
            ci95_bootstrap=None,
            permutation_p_value=None,
            n_agents=n_agents,
            n_ticks=n_ticks,
            mean_agent_variance=mean_var,
            macro_variance=macro_var,
            null_macro_variance=null_var,
            signal_present=False,
            verdict="insufficient_signal",
        )

    lagged_r = _lagged_peer_coupling(arr)
    rng = np.random.default_rng(int(seed))

    # 1. Tick-resampling bootstrap CI: preserves distinct agents with zero self-pair bias.
    boot_gammas: list[float] = []
    for _ in range(bootstrap_samples):
        tick_idx = rng.integers(0, n_ticks, size=n_ticks)
        sample = arr[:, tick_idx]
        g_b, _, mv_b, _, _ = _gamma_components(sample)
        if mv_b > 1e-12 and math.isfinite(g_b):
            boot_gammas.append(g_b)
    ci95: tuple[float, float] | None = None
    if boot_gammas:
        boot_arr = np.sort(np.asarray(boot_gammas, dtype=np.float64))
        lo = float(np.quantile(boot_arr, 0.025))
        hi = float(np.quantile(boot_arr, 0.975))
        ci95 = (lo, hi)

    # 2. Phase-preserving circular-shift null test (or per-row shuffle when T < 6).
    # Circular shifts preserve every agent's marginal distribution and autocorrelation
    # while destroying cross-agent synchronization.
    exceed = 0
    use_circular = n_ticks >= 6
    row_indices = np.arange(n_agents)[:, None]
    col_base = np.arange(n_ticks)[None, :]
    for _ in range(permutation_samples):
        if use_circular:
            shifts = rng.integers(0, n_ticks, size=(n_agents, 1))
            shifted = arr[row_indices, (col_base + shifts) % n_ticks]
        else:
            shifted = np.empty_like(arr)
            for i in range(n_agents):
                shifted[i] = arr[i, rng.permutation(n_ticks)]
        g_null, _, _, _, _ = _gamma_components(shifted)
        if g_null >= gamma - 1e-12:
            exceed += 1
    p_val = float(1 + exceed) / float(1 + permutation_samples)

    if gamma > 0.05 and (ci95 is not None and ci95[0] > 0.0) and p_val < 0.05:
        verdict = "emergent_coupled_cascade"
    elif gamma > 0.02 and p_val < 0.10:
        verdict = "weak_coupling"
    else:
        verdict = "uncoupled_null"

    return CouplingGainResult(
        gamma=gamma,
        variance_amplification_ratio=ratio,
        lagged_peer_coupling=lagged_r,
        ci95_bootstrap=ci95,
        permutation_p_value=p_val,
        n_agents=n_agents,
        n_ticks=n_ticks,
        mean_agent_variance=mean_var,
        macro_variance=macro_var,
        null_macro_variance=null_var,
        signal_present=True,
        verdict=verdict,
    )


def compare_coupled_vs_uncoupled(
    coupled_gammas: Sequence[float],
    uncoupled_gammas: Sequence[float],
    *,
    seeds: Sequence[int] | None = None,
    bootstrap_samples: int = 2000,
    permutation_samples: int = 2000,
    seed: int = 42,
) -> dict[str, Any]:
    """Paired-seed comparison of coupling gain Δγ = γ_coupled − γ_uncoupled."""
    if len(coupled_gammas) != len(uncoupled_gammas):
        raise ValueError("coupled_gammas and uncoupled_gammas must have identical length")
    if bootstrap_samples < 1 or permutation_samples < 1:
        raise ValueError("bootstrap_samples and permutation_samples must be positive")
    diffs: list[float] = []
    matched_seeds: list[int] = []
    for idx, (c_val, u_val) in enumerate(zip(coupled_gammas, uncoupled_gammas)):
        if math.isfinite(c_val) and math.isfinite(u_val):
            diffs.append(float(c_val) - float(u_val))
            matched_seeds.append(int(seeds[idx]) if seeds is not None else idx)
    n_pairs = len(diffs)
    if n_pairs < 2:
        return {
            "n_pairs": n_pairs,
            "matched_seeds": matched_seeds,
            "mean_coupled_gamma": float(np.mean(coupled_gammas)) if coupled_gammas else None,
            "mean_uncoupled_gamma": float(np.mean(uncoupled_gammas)) if uncoupled_gammas else None,
            "mean_gamma_delta": diffs[0] if n_pairs == 1 else None,
            "ci95_bootstrap": None,
            "permutation_p_value": None,
            "status": "insufficient_pairs",
            "verdict": "insufficient_pairs",
        }

    arr = np.asarray(diffs, dtype=np.float64)
    mean_delta = float(np.mean(arr))
    sd_delta = float(np.std(arr, ddof=1))
    rng = np.random.default_rng(int(seed))

    boot_idx = rng.integers(0, n_pairs, size=(bootstrap_samples, n_pairs))
    boot_means = np.mean(arr[boot_idx], axis=1)
    ci_lo = float(np.quantile(boot_means, 0.025))
    ci_hi = float(np.quantile(boot_means, 0.975))

    # Paired sign-flip permutation test for H1: E[Δγ] > 0.
    signs = rng.choice(np.asarray([-1.0, 1.0]), size=(permutation_samples, n_pairs))
    perm_means = np.mean(signs * arr[None, :], axis=1)
    p_val = float(1 + int(np.sum(perm_means >= mean_delta - 1e-12))) / float(
        1 + permutation_samples
    )

    if mean_delta > 0.02 and ci_lo > 0.0 and p_val < 0.05:
        verdict = "statistically_significant_coupling"
    elif mean_delta > 0.0 and p_val < 0.10:
        verdict = "weak_or_ambiguous_coupling"
    else:
        verdict = "no_excess_coupling"

    return {
        "n_pairs": n_pairs,
        "matched_seeds": matched_seeds,
        "mean_coupled_gamma": round(float(np.mean(coupled_gammas)), 6),
        "mean_uncoupled_gamma": round(float(np.mean(uncoupled_gammas)), 6),
        "mean_gamma_delta": round(mean_delta, 6),
        "std_gamma_delta": round(sd_delta, 6),
        "ci95_bootstrap": [round(ci_lo, 6), round(ci_hi, 6)],
        "permutation_p_value": round(p_val, 6),
        "status": "estimated",
        "verdict": verdict,
    }


def simulate_uncoupled_agents(
    *,
    n_agents: int = 40,
    n_ticks: int = 40,
    base_prob: float = 0.15,
    heterogeneity: float = 0.08,
    seed: int = 42,
) -> np.ndarray:
    """Synthetic null model: independent heterogeneous agents with zero social coupling."""
    if n_agents < 2 or n_ticks < 3:
        raise ValueError("n_agents must be >= 2 and n_ticks >= 3")
    rng = np.random.default_rng(int(seed))
    probs = np.clip(
        rng.normal(loc=base_prob, scale=heterogeneity, size=(n_agents, 1)),
        0.02,
        0.95,
    )
    return (rng.random((n_agents, n_ticks)) < probs).astype(np.float64)


def simulate_coupled_cascade(
    *,
    n_agents: int = 40,
    n_ticks: int = 40,
    base_prob: float = 0.03,
    coupling_strength: float = 0.72,
    rumor_ticks: Sequence[int] = (10, 24),
    seed_fraction: float = 0.18,
    decay: float = 0.55,
    seed: int = 42,
) -> np.ndarray:
    """Synthetic socially coupled rumor/bank-run contagion panel (expect γ > 0)."""
    if n_agents < 2 or n_ticks < 3:
        raise ValueError("n_agents must be >= 2 and n_ticks >= 3")
    rng = np.random.default_rng(int(seed))
    mat = np.zeros((n_agents, n_ticks), dtype=np.float64)
    rumor_set = {int(t) for t in rumor_ticks if 0 <= int(t) < n_ticks}
    peer_pressure = 0.0
    for t in range(n_ticks):
        # Agents observe peer withdrawals / forwarded rumors from tick t-1.
        prob = min(0.95, max(0.0, base_prob + coupling_strength * peer_pressure))
        draws = (rng.random(n_agents) < prob).astype(np.float64)
        if t in rumor_set:
            # A subset of agents receive a private bank rumor and react first.
            n_seed = max(2, int(round(n_agents * seed_fraction)))
            chosen = rng.choice(n_agents, size=min(n_agents, n_seed), replace=False)
            draws[chosen] = 1.0
        mat[:, t] = draws
        excess_rate = max(0.0, float(np.mean(draws)) - base_prob)
        peer_pressure = min(1.0, decay * peer_pressure + excess_rate)
    return mat


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    return row is not None


def _open_ro_sqlite(database: str | Path | Any) -> tuple[sqlite3.Connection, bool]:
    if isinstance(database, (str, Path)):
        path = Path(database).resolve()
        if not path.is_file():
            raise FileNotFoundError(f"Simulation database not found: {path}")
        has_sidecars = any(
            Path(str(path) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")
        )
        conn = open_read_only_connection(str(path), require_closed=not has_sidecars)
        conn.row_factory = sqlite3.Row
        return conn, True
    raw_conn = getattr(database, "conn", database)
    if not isinstance(raw_conn, sqlite3.Connection):
        raise TypeError("database must be a database path, Store, or sqlite3.Connection")
    if raw_conn.row_factory is None:
        raw_conn.row_factory = sqlite3.Row
    return raw_conn, False


def _extract_matrix(
    agent_ids: list[int],
    ticks: list[int],
    values: Mapping[tuple[int, int], float],
) -> np.ndarray:
    agent_idx = {aid: i for i, aid in enumerate(agent_ids)}
    tick_idx = {t: j for j, t in enumerate(ticks)}
    mat = np.zeros((len(agent_ids), len(ticks)), dtype=np.float64)
    for (aid, t), val in values.items():
        i = agent_idx.get(aid)
        j = tick_idx.get(t)
        if i is not None and j is not None:
            mat[i, j] = float(val)
    return mat


def extract_world_emergence_diagnostics(
    database: str | Path | Any,
    *,
    as_of_tick: int | None = None,
    bootstrap_samples: int = 500,
    permutation_samples: int = 400,
    seed: int = 42,
) -> dict[str, Any]:
    """Extract read-only emergence & social-coupling diagnostics from one run database."""
    conn, should_close = _open_ro_sqlite(database)
    try:
        meta = conn.execute("SELECT run_id, tick FROM run_meta WHERE id=1").fetchone()
        run_id = str(meta["run_id"]) if meta else "unknown"
        committed_tick = int(meta["tick"] or 0) if meta else 0
        max_tick = (
            committed_tick
            if as_of_tick is None
            else min(committed_tick, max(0, int(as_of_tick)))
        )

        agent_rows = conn.execute(
            "SELECT id FROM agents WHERE arrived_tick <= ? ORDER BY id",
            (max_tick,),
        ).fetchall()
        agent_ids = [int(r["id"]) for r in agent_rows]
        ticks = list(range(1, max_tick + 1))

        # 1. Bank withdrawal / liquidity-stress panel (binary withdrawal indicator per agent-tick).
        withdrawal_map: dict[tuple[int, int], float] = {}
        if agent_ids and ticks and _table_exists(conn, "ledger_entries"):
            for r in conn.execute(
                "SELECT a.owner_id AS aid, le.tick AS t "
                "FROM ledger_entries le JOIN accounts a ON a.id = le.account_id "
                "WHERE a.owner_type='agent' AND le.delta_cents < 0 AND le.tick BETWEEN 1 AND ? "
                "AND (a.kind='savings' OR LOWER(COALESCE(le.memo, '')) LIKE 'move to bank%') "
                "GROUP BY a.owner_id, le.tick",
                (max_tick,),
            ).fetchall():
                withdrawal_map[(int(r["aid"]), int(r["t"]))] = 1.0
        if agent_ids and ticks and _table_exists(conn, "events"):
            placeholders = ",".join("?" for _ in _WITHDRAWAL_EVENT_KINDS)
            for r in conn.execute(
                f"SELECT subject_id AS aid, tick AS t FROM events "
                f"WHERE subject_type='agent' AND subject_id IS NOT NULL "
                f"AND tick BETWEEN 1 AND ? AND kind IN ({placeholders}) "
                f"GROUP BY subject_id, tick",
                (max_tick, *sorted(_WITHDRAWAL_EVENT_KINDS)),
            ).fetchall():
                withdrawal_map[(int(r["aid"]), int(r["t"]))] = 1.0

        # 2. General economic action intensity panel (per-agent per-tick ledger debit activity).
        activity_map: dict[tuple[int, int], float] = {}
        if agent_ids and ticks and _table_exists(conn, "ledger_entries"):
            for r in conn.execute(
                "SELECT a.owner_id AS aid, le.tick AS t, COUNT(*) AS cnt "
                "FROM ledger_entries le JOIN accounts a ON a.id = le.account_id "
                "WHERE a.owner_type='agent' AND le.delta_cents < 0 AND le.tick BETWEEN 1 AND ? "
                "GROUP BY a.owner_id, le.tick",
                (max_tick,),
            ).fetchall():
                activity_map[(int(r["aid"]), int(r["t"]))] = float(
                    math.log1p(int(r["cnt"] or 0))
                )

        if agent_ids and len(ticks) >= 3:
            w_mat = _extract_matrix(agent_ids, ticks, withdrawal_map)
            a_mat = _extract_matrix(agent_ids, ticks, activity_map)
            withdrawal_diag = compute_coupling_gain(
                w_mat,
                bootstrap_samples=bootstrap_samples,
                permutation_samples=permutation_samples,
                seed=seed,
            )
            activity_diag = compute_coupling_gain(
                a_mat,
                bootstrap_samples=bootstrap_samples,
                permutation_samples=permutation_samples,
                seed=seed + 1,
            )
        else:
            empty_mat = np.zeros((0, 0), dtype=np.float64)
            withdrawal_diag = compute_coupling_gain(empty_mat, seed=seed)
            activity_diag = compute_coupling_gain(empty_mat, seed=seed + 1)

        # 3. Communication & causal cascade metrics.
        total_messages = 0
        private_messages = 0
        forwarded_messages = 0
        causal_message_links = 0
        if _table_exists(conn, "comm_messages"):
            m_row = conn.execute(
                "SELECT COUNT(*) AS total, "
                "SUM(CASE WHEN visibility <> 'public' THEN 1 ELSE 0 END) AS priv, "
                "SUM(CASE WHEN forwarded_from_id IS NOT NULL OR parent_message_id IS NOT NULL THEN 1 ELSE 0 END) AS fwd "
                "FROM comm_messages WHERE created_tick <= ?",
                (max_tick,),
            ).fetchone()
            if m_row is not None:
                total_messages = int(m_row["total"] or 0)
                private_messages = int(m_row["priv"] or 0)
                forwarded_messages = int(m_row["fwd"] or 0)
        if _table_exists(conn, "causal_links"):
            c_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM causal_links "
                "WHERE source_kind='message' AND target_tick <= ?",
                (max_tick,),
            ).fetchone()
            if c_row is not None:
                causal_message_links = int(c_row["cnt"] or 0)

        branching_ratio = (
            float(forwarded_messages + causal_message_links) / float(total_messages)
            if total_messages > 0
            else 0.0
        )

        # Primary coupling metric prioritizes bank-withdrawal synchronization when present.
        primary = withdrawal_diag if withdrawal_diag.signal_present else activity_diag
        primary_source = (
            "bank_withdrawal" if withdrawal_diag.signal_present else "economic_activity"
        )

        return {
            "schema": EMERGENCE_DIAGNOSTICS_SCHEMA,
            "run_id": run_id,
            "as_of_tick": max_tick,
            "agents_analyzed": len(agent_ids),
            "ticks_analyzed": len(ticks),
            "primary_source": primary_source,
            "coupling_gain_gamma": round(primary.gamma, 6),
            "variance_amplification_ratio": round(primary.variance_amplification_ratio, 6),
            "lagged_peer_coupling": round(primary.lagged_peer_coupling, 6),
            "ci95_bootstrap": (
                [round(primary.ci95_bootstrap[0], 6), round(primary.ci95_bootstrap[1], 6)]
                if primary.ci95_bootstrap is not None
                else None
            ),
            "permutation_p_value": (
                round(primary.permutation_p_value, 6)
                if primary.permutation_p_value is not None
                else None
            ),
            "verdict": primary.verdict,
            "bank_withdrawal": withdrawal_diag.to_dict(),
            "economic_activity": activity_diag.to_dict(),
            "message_cascade": {
                "total_messages": total_messages,
                "private_messages": private_messages,
                "forwarded_messages": forwarded_messages,
                "causal_message_links": causal_message_links,
                "cascade_branching_ratio": round(branching_ratio, 6),
            },
        }
    finally:
        if should_close:
            conn.close()


def aggregate_arm_emergence(
    per_seed_diagnostics: Sequence[Mapping[str, Any]],
    *,
    bootstrap_samples: int = 1000,
    seed: int = 42,
) -> dict[str, Any]:
    """Aggregate per-seed emergence diagnostics across one study arm."""
    gammas = [
        float(row["coupling_gain_gamma"])
        for row in per_seed_diagnostics
        if isinstance(row.get("coupling_gain_gamma"), (int, float))
        and math.isfinite(float(row["coupling_gain_gamma"]))
    ]
    withdrawal_gammas = [
        float(row["bank_withdrawal"]["gamma"])
        for row in per_seed_diagnostics
        if isinstance(row.get("bank_withdrawal"), Mapping)
        and row["bank_withdrawal"].get("signal_present")
        and isinstance(row["bank_withdrawal"].get("gamma"), (int, float))
    ]
    branching = [
        float(row["message_cascade"]["cascade_branching_ratio"])
        for row in per_seed_diagnostics
        if isinstance(row.get("message_cascade"), Mapping)
        and isinstance(row["message_cascade"].get("cascade_branching_ratio"), (int, float))
    ]
    n = len(gammas)
    if n == 0:
        return {
            "n_seeds": 0,
            "mean_gamma": None,
            "median_gamma": None,
            "std_gamma": None,
            "ci95_bootstrap": None,
            "mean_bank_withdrawal_gamma": None,
            "mean_cascade_branching_ratio": None,
            "emergent_seed_count": 0,
            "verdict": "insufficient_signal",
        }

    arr = np.asarray(gammas, dtype=np.float64)
    mean_g = float(np.mean(arr))
    med_g = float(np.median(arr))
    std_g = float(np.std(arr, ddof=1)) if n > 1 else 0.0
    ci95: list[float] | None = None
    if n >= 2:
        rng = np.random.default_rng(int(seed))
        idx = rng.integers(0, n, size=(bootstrap_samples, n))
        b_means = np.mean(arr[idx], axis=1)
        ci95 = [
            round(float(np.quantile(b_means, 0.025)), 6),
            round(float(np.quantile(b_means, 0.975)), 6),
        ]
    emergent_count = sum(
        1 for row in per_seed_diagnostics if row.get("verdict") == "emergent_coupled_cascade"
    )
    if mean_g > 0.05 and (ci95 is not None and ci95[0] > 0.0):
        verdict = "emergent_coupled_cascade"
    elif mean_g > 0.02:
        verdict = "weak_coupling"
    else:
        verdict = "uncoupled_null"

    return {
        "n_seeds": n,
        "mean_gamma": round(mean_g, 6),
        "median_gamma": round(med_g, 6),
        "std_gamma": round(std_g, 6),
        "ci95_bootstrap": ci95,
        "mean_bank_withdrawal_gamma": (
            round(float(np.mean(withdrawal_gammas)), 6) if withdrawal_gammas else None
        ),
        "mean_cascade_branching_ratio": (
            round(float(np.mean(branching)), 6) if branching else 0.0
        ),
        "emergent_seed_count": emergent_count,
        "verdict": verdict,
    }
