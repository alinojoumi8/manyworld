"""Parallel Counterfactual Studio: multi-seed Monte Carlo, DuckDB/Parquet rollups & proofs.

Executes ``N`` seeds x ``M`` treatment/control intervention arms in parallel across
isolated SQLite worlds, verifies ledger reconciliation and recorded-input offline
replay for every cell, streams all runs read-only into a ZSTD-compressed DuckDB /
Parquet analytical lake, computes paired bootstrap treatment effects + coupling-gain
(``γ``) emergence diagnostics, and exports verifiable publication-ready study bundles.

Execution boundary:
- Deterministic / local / scripted configurations run freely with $0 external spend.
- Paid external LLM providers are blocked by default unless explicitly authorized
  with ``allow_paid_providers=True``, a non-empty ``spend_approval_token``, and a
  positive ``max_spend_usd`` cap.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor, as_completed
import csv
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import io
import json
import math
import multiprocessing as mp
import os
from pathlib import Path
import re
import sqlite3
import sys
from typing import Any, Callable, Mapping, Sequence

from engine.store import Store, load_json, open_read_only_connection
from research.analysis import paired_summary
from research.analytics_duckdb import open_readonly_duckdb
from research.artifacts import digest_json, file_sha256, publish_bytes, publish_json, safe_key
from research.attempts import execute_attempt, verify_attempt
from research.emergence_diagnostics import (
    aggregate_arm_emergence,
    compare_coupled_vs_uncoupled,
    extract_world_emergence_diagnostics,
)
from run_config import deep_merge, load_config

STUDIO_BUNDLE_SCHEMA = "manyworld-counterfactual-studio-v1"
REPLAY_PROOFS_SCHEMA = "manyworld-studio-replay-proofs-v1"
STUDIO_SUMMARY_SCHEMA = "manyworld-studio-summary-v1"

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SAFE_STUDY_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
_FREE_PROVIDER_NAMES: frozenset[str] = frozenset({
    "",
    "none",
    "null",
    "mock",
    "fake",
    "scripted",
    "deterministic",
    "rule",
    "disabled",
})

DEFAULT_STUDIO_METRICS: tuple[str, ...] = (
    "gdp_proxy",
    "unemployment",
    "cpi",
    "gini",
    "money_supply",
    "bank_reserve_ratio:1",
    "sentiment",
)


class CounterfactualStudioError(ValueError):
    """Raised when a Counterfactual Studio specification or bundle is invalid."""


class SpendApprovalRequiredError(CounterfactualStudioError):
    """Raised when a study requests paid external LLM inference without approval."""


@dataclass(frozen=True)
class ArmSpec:
    """One experimental arm (baseline control or counterfactual intervention)."""

    name: str
    label: str = ""
    description: str = ""
    config_overrides: dict[str, Any] = field(default_factory=dict)
    shocks: list[dict[str, Any]] = field(default_factory=list)
    treatment_variables: dict[str, Any] = field(default_factory=dict)
    is_baseline: bool = False

    def normalized(self) -> "ArmSpec":
        clean_name = safe_key(self.name)
        if not isinstance(self.config_overrides, dict):
            raise CounterfactualStudioError(f"arm {clean_name!r} config_overrides must be a dict")
        if not isinstance(self.shocks, list):
            raise CounterfactualStudioError(f"arm {clean_name!r} shocks must be a list")
        if not isinstance(self.treatment_variables, dict):
            raise CounterfactualStudioError(
                f"arm {clean_name!r} treatment_variables must be a dict"
            )
        return ArmSpec(
            name=clean_name,
            label=(self.label or clean_name.replace("_", " ").title()).strip()[:120],
            description=(self.description or "").strip()[:500],
            config_overrides=json.loads(json.dumps(self.config_overrides)),
            shocks=json.loads(json.dumps(self.shocks)),
            treatment_variables=json.loads(json.dumps(self.treatment_variables)),
            is_baseline=bool(self.is_baseline),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "label": self.label,
            "description": self.description,
            "config_overrides": self.config_overrides,
            "shocks": self.shocks,
            "treatment_variables": self.treatment_variables,
            "is_baseline": self.is_baseline,
        }


@dataclass(frozen=True)
class CounterfactualStudySpec:
    """Immutable specification for an N-seed x M-arm counterfactual study."""

    study_id: str
    title: str
    seeds: tuple[int, ...]
    ticks: int
    arms: tuple[ArmSpec, ...]
    metrics: tuple[str, ...] = DEFAULT_STUDIO_METRICS
    description: str = ""
    base_config_path: str | None = "runs/base.yaml"
    base_config: dict[str, Any] | None = None
    common_overrides: dict[str, Any] = field(default_factory=dict)
    common_shocks: tuple[dict[str, Any], ...] = ()
    max_workers: int = 2
    compute_emergence: bool = True
    allow_paid_providers: bool = False
    spend_approval_token: str | None = None
    max_spend_usd: float = 0.0

    def validated(self) -> "CounterfactualStudySpec":
        sid = str(self.study_id or "").strip()
        if not _SAFE_STUDY_ID_RE.match(sid):
            raise CounterfactualStudioError(
                f"study_id must match {_SAFE_STUDY_ID_RE.pattern}: {sid!r}"
            )
        title = str(self.title or sid).strip()[:160]
        if not title:
            raise CounterfactualStudioError("title must be non-empty")
        seeds = tuple(int(s) for s in self.seeds)
        if not seeds or len(set(seeds)) != len(seeds):
            raise CounterfactualStudioError("seeds must be non-empty and unique")
        ticks = int(self.ticks)
        if ticks < 1:
            raise CounterfactualStudioError("ticks must be >= 1")
        if len(self.arms) < 1:
            raise CounterfactualStudioError("at least one experimental arm is required")
        arms = tuple(arm.normalized() for arm in self.arms)
        arm_names = [a.name for a in arms]
        if len(set(arm_names)) != len(arm_names):
            raise CounterfactualStudioError("arm names must be unique")
        baselines = [a.name for a in arms if a.is_baseline]
        if len(baselines) > 1:
            raise CounterfactualStudioError("at most one arm may set is_baseline=True")
        if not baselines:
            default_base = "control" if "control" in arm_names else arms[0].name
            arms = tuple(
                ArmSpec(**{**a.to_dict(), "is_baseline": a.name == default_base})
                for a in arms
            )
        metrics = tuple(dict.fromkeys(str(m).strip() for m in self.metrics if str(m).strip()))
        if not metrics:
            raise CounterfactualStudioError("metrics must be non-empty")
        workers = max(1, int(self.max_workers))
        max_spend = float(self.max_spend_usd)
        if not math.isfinite(max_spend) or max_spend < 0.0:
            raise CounterfactualStudioError("max_spend_usd must be a non-negative finite number")
        return CounterfactualStudySpec(
            study_id=sid,
            title=title,
            seeds=seeds,
            ticks=ticks,
            arms=arms,
            metrics=metrics,
            description=str(self.description or "").strip()[:1000],
            base_config_path=self.base_config_path,
            base_config=json.loads(json.dumps(self.base_config))
            if self.base_config is not None
            else None,
            common_overrides=json.loads(json.dumps(self.common_overrides or {})),
            common_shocks=tuple(json.loads(json.dumps(list(self.common_shocks or ())))),
            max_workers=workers,
            compute_emergence=bool(self.compute_emergence),
            allow_paid_providers=bool(self.allow_paid_providers),
            spend_approval_token=(
                str(self.spend_approval_token).strip()
                if self.spend_approval_token is not None
                else None
            ),
            max_spend_usd=max_spend,
        )

    @property
    def baseline_arm(self) -> str:
        for arm in self.arms:
            if arm.is_baseline:
                return arm.name
        return self.arms[0].name


def _resolve_config_path(raw_path: str) -> Path:
    path = Path(raw_path)
    if path.is_absolute():
        return path
    candidate = (_REPO_ROOT / path).resolve()
    if candidate.is_file():
        return candidate
    return path.resolve()


def _resolve_base_config(spec: CounterfactualStudySpec) -> dict[str, Any]:
    if spec.base_config is not None:
        cfg = json.loads(json.dumps(spec.base_config))
    elif spec.base_config_path:
        cfg = load_config(str(_resolve_config_path(spec.base_config_path)))
    else:
        cfg = load_config(str(_REPO_ROOT / "runs/base.yaml"))
    if spec.common_overrides:
        cfg = deep_merge(cfg, spec.common_overrides)
    # Normalize relative dataset_manifest path so spawned workers resolve reliably from any CWD.
    dm = cfg.get("dataset_manifest")
    if isinstance(dm, str) and dm.strip() and not Path(dm).is_absolute():
        candidate = (_REPO_ROOT / dm).resolve()
        if candidate.is_file():
            cfg["dataset_manifest"] = str(candidate)
    return cfg


def _extract_provider_names(config: Mapping[str, Any]) -> list[str]:
    """Recursively inspect every executable provider route under ``config['llm']``."""
    found: list[str] = []
    llm = config.get("llm")
    if not isinstance(llm, Mapping):
        return found

    def _walk(node: Any) -> None:
        if isinstance(node, Mapping):
            for key, val in node.items():
                k = str(key).strip().lower()
                if k in {"provider", "fallback_provider"}:
                    if isinstance(val, str) and val.strip():
                        found.append(val.strip().lower())
                elif k == "providers" and isinstance(val, Sequence) and not isinstance(val, (str, bytes)):
                    for item in val:
                        if isinstance(item, str) and item.strip():
                            found.append(item.strip().lower())
                        else:
                            _walk(item)
                else:
                    _walk(val)
        elif isinstance(node, Sequence) and not isinstance(node, (str, bytes)):
            for item in node:
                _walk(item)

    _walk(llm)
    return found


def enforce_spend_boundary(
    spec: CounterfactualStudySpec, resolved_configs: Sequence[Mapping[str, Any]]
) -> None:
    """Block paid external LLM inference until shared cross-worker campaign accounting is wired."""
    paid_detected: set[str] = set()
    for cfg in resolved_configs:
        for provider in _extract_provider_names(cfg):
            if provider not in _FREE_PROVIDER_NAMES:
                paid_detected.add(provider)
    if not paid_detected:
        return
    raise SpendApprovalRequiredError(
        "Paid external provider(s) detected in executable LLM routing "
        f"({', '.join(sorted(paid_detected))}): Counterfactual Studio executes provider-free "
        "deterministic/scripted studies only until shared cross-worker CompletionGuard campaign "
        "budget accounting is enabled."
    )


def _build_arm_config(
    base_cfg: Mapping[str, Any],
    arm: ArmSpec,
    common_shocks: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    merged = deep_merge(json.loads(json.dumps(base_cfg)), arm.config_overrides)
    existing_shocks = list(merged.get("shocks") or [])
    merged["shocks"] = existing_shocks + list(common_shocks) + list(arm.shocks)
    return merged


def _extract_r21_evidence(store: Store) -> dict[str, Any] | None:
    row = store.query_one(
        "SELECT payload_json FROM events WHERE kind='r21_calibration_applied' ORDER BY id DESC LIMIT 1"
    )
    if row is None:
        return None
    parsed = load_json(row["payload_json"], None)
    return parsed if isinstance(parsed, dict) else None


def _run_studio_cell_worker(task: dict[str, Any]) -> dict[str, Any]:
    """Picklable top-level worker executing one isolated (seed, arm) world + replay + emergence."""
    study_id = str(task["study_id"])
    seed = int(task["seed"])
    arm = str(task["arm"])
    ticks = int(task["ticks"])
    metrics = list(task["metrics"])
    config = task["config"]
    cells_dir = Path(task["cells_dir"])
    compute_emergence = bool(task["compute_emergence"])

    def collect(store: Store) -> dict[str, Any]:
        latest_metrics: dict[str, float | None] = {}
        for name in metrics:
            val_row = store.query_one(
                "SELECT value FROM metrics WHERE name=? AND value IS NOT NULL ORDER BY tick DESC, id DESC LIMIT 1",
                (name,),
            )
            latest_metrics[name] = float(val_row["value"]) if val_row is not None else None
        r21_ev = _extract_r21_evidence(store)
        return {
            "metrics": latest_metrics,
            "r21_evidence": r21_ev,
        }

    row = execute_attempt(
        run_id=f"{study_id}-s{seed}-{arm}",
        seed=seed,
        arm=arm,
        config=config,
        ticks=ticks,
        data_dir=cells_dir,
        collect=collect,
    )

    if row.get("eligibility", {}).get("status") == "eligible":
        reasons = verify_attempt(row, expected_ticks=ticks)
        if reasons:
            row["eligibility"] = {"status": "ineligible", "reasons": reasons}

    emergence: dict[str, Any] | None = None
    source_db = Path(row["source_database"])
    if compute_emergence and source_db.is_file() and row.get("execution_status") == "completed":
        emergence = extract_world_emergence_diagnostics(
            source_db,
            as_of_tick=ticks,
            bootstrap_samples=300,
            permutation_samples=250,
            seed=seed * 101 + 7,
        )
    row["emergence"] = emergence

    # Capture compact replay comparison metadata from replay-receipt.json if present.
    replay_exact = False
    replay_source_hash = row.get("source_state_hash")
    replay_receipt_path = row.get("replay_receipt")
    if replay_receipt_path and Path(replay_receipt_path).is_file():
        receipt = json.loads(Path(replay_receipt_path).read_text(encoding="utf-8"))
        comp = receipt.get("comparison") or {}
        replay_exact = bool(comp.get("exact", False))
        if comp.get("source_hash"):
            replay_source_hash = str(comp["source_hash"])
    row["replay_exact"] = replay_exact
    row["replay_source_hash"] = replay_source_hash
    return row


def _quote_sql_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _build_parquet_lake(
    cells: Sequence[Mapping[str, Any]],
    parquet_dir: Path,
) -> dict[str, dict[str, Any]]:
    """Stream all completed SQLite cell DBs read-only into 4 unified ZSTD Parquet tables."""
    import duckdb  # type: ignore[import-not-found]

    parquet_dir.mkdir(parents=True, exist_ok=True)
    duck = duckdb.connect(":memory:")
    try:
        duck.execute(
            """
            CREATE TABLE cells (
                arm VARCHAR,
                seed BIGINT,
                run_id VARCHAR,
                execution_status VARCHAR,
                eligibility_status VARCHAR,
                ticks BIGINT,
                expected_ticks BIGINT,
                reconciled BOOLEAN,
                replay_exact BOOLEAN,
                genesis_hash VARCHAR,
                source_state_hash VARCHAR,
                replay_hash VARCHAR,
                config_sha256 VARCHAR,
                coupling_gain_gamma DOUBLE,
                bank_withdrawal_gamma DOUBLE,
                cascade_branching_ratio DOUBLE,
                r21_real_us_composite DOUBLE,
                r21_synthetic_composite DOUBLE
            )
            """
        )
        duck.execute(
            """
            CREATE TABLE macro_series (
                arm VARCHAR,
                seed BIGINT,
                run_id VARCHAR,
                tick BIGINT,
                metric VARCHAR,
                value DOUBLE
            )
            """
        )
        duck.execute(
            """
            CREATE TABLE entity_balances (
                arm VARCHAR,
                seed BIGINT,
                run_id VARCHAR,
                owner_type VARCHAR,
                currency_code VARCHAR,
                kind VARCHAR,
                account_count BIGINT,
                total_balance_cents BIGINT
            )
            """
        )
        duck.execute(
            """
            CREATE TABLE events_summary (
                arm VARCHAR,
                seed BIGINT,
                run_id VARCHAR,
                tick BIGINT,
                phase VARCHAR,
                kind VARCHAR,
                event_count BIGINT,
                total_importance DOUBLE
            )
            """
        )

        ordered_cells = sorted(cells, key=lambda c: (str(c["arm"]), int(c["seed"])))
        for cell in ordered_cells:
            arm = str(cell["arm"])
            seed = int(cell["seed"])
            run_id = str(cell["run_id"])
            em = cell.get("emergence") or {}
            bw = em.get("bank_withdrawal") or {}
            mc = em.get("message_cascade") or {}
            r21 = cell.get("r21_evidence") or {}
            r21_dist = r21.get("distance") or {}
            r21_real = (r21_dist.get("real_us") or {}).get("composite")
            r21_synth = (r21_dist.get("synthetic_baseline") or {}).get("composite")
            duck.execute(
                "INSERT INTO cells VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    arm,
                    seed,
                    run_id,
                    str(cell.get("execution_status") or "unknown"),
                    str((cell.get("eligibility") or {}).get("status") or "ineligible"),
                    int(cell.get("ticks") or 0),
                    int(cell.get("expected_ticks") or 0),
                    bool(cell.get("reconciled", False)),
                    bool(cell.get("replay_exact", False)),
                    str(cell.get("genesis_hash") or ""),
                    str(cell.get("source_state_hash") or ""),
                    str(cell.get("replay_hash") or ""),
                    str(cell.get("config_sha256") or ""),
                    float(em["coupling_gain_gamma"])
                    if isinstance(em.get("coupling_gain_gamma"), (int, float))
                    else None,
                    float(bw["gamma"])
                    if bw.get("signal_present") and isinstance(bw.get("gamma"), (int, float))
                    else None,
                    float(mc["cascade_branching_ratio"])
                    if isinstance(mc.get("cascade_branching_ratio"), (int, float))
                    else None,
                    float(r21_real) if isinstance(r21_real, (int, float)) else None,
                    float(r21_synth) if isinstance(r21_synth, (int, float)) else None,
                ),
            )

            db_path = Path(str(cell["source_database"]))
            if not db_path.is_file():
                continue
            ro_duck = open_readonly_duckdb(
                {"cell": db_path},
                tables=("metrics", "accounts", "events"),
            )
            try:
                m_rows = ro_duck.execute(
                    """
                    SELECT tick, name, arg_max(value, id) AS value
                    FROM "cell".main.metrics
                    WHERE value IS NOT NULL
                    GROUP BY tick, name
                    ORDER BY tick, name
                    """
                ).fetchall()
                if m_rows:
                    duck.executemany(
                        "INSERT INTO macro_series VALUES (?, ?, ?, ?, ?, ?)",
                        [(arm, seed, run_id, int(t), str(n), float(v)) for t, n, v in m_rows],
                    )

                b_rows = ro_duck.execute(
                    """
                    SELECT owner_type, currency_code, kind,
                           COUNT(*) AS account_count,
                           COALESCE(SUM(balance_cents), 0) AS total_balance_cents
                    FROM "cell".main.accounts
                    GROUP BY owner_type, currency_code, kind
                    ORDER BY owner_type, currency_code, kind
                    """
                ).fetchall()
                if b_rows:
                    duck.executemany(
                        "INSERT INTO entity_balances VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        [
                            (arm, seed, run_id, str(ot), str(cc), str(k), int(cnt), int(bal))
                            for ot, cc, k, cnt, bal in b_rows
                        ],
                    )

                e_rows = ro_duck.execute(
                    """
                    SELECT tick, COALESCE(phase, '') AS phase, kind,
                           COUNT(*) AS event_count,
                           COALESCE(SUM(importance), 0.0) AS total_importance
                    FROM "cell".main.events
                    GROUP BY tick, COALESCE(phase, ''), kind
                    ORDER BY tick, COALESCE(phase, ''), kind
                    """
                ).fetchall()
                if e_rows:
                    duck.executemany(
                        "INSERT INTO events_summary VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        [
                            (arm, seed, run_id, int(t), str(ph), str(k), int(cnt), float(imp))
                            for t, ph, k, cnt, imp in e_rows
                        ],
                    )
            finally:
                ro_duck.close()

        exports = {
            "cells": "SELECT * FROM cells ORDER BY arm, seed",
            "macro_series": "SELECT * FROM macro_series ORDER BY arm, seed, tick, metric",
            "entity_balances": (
                "SELECT * FROM entity_balances "
                "ORDER BY arm, seed, owner_type, currency_code, kind"
            ),
            "events_summary": (
                "SELECT * FROM events_summary ORDER BY arm, seed, tick, phase, kind"
            ),
        }
        table_meta: dict[str, dict[str, Any]] = {}
        for name, query in exports.items():
            target = parquet_dir / f"{name}.parquet"
            duck.execute(
                f"COPY ({query}) TO {_quote_sql_literal(str(target))} "
                "(FORMAT PARQUET, COMPRESSION ZSTD)"
            )
            count_row = duck.execute(
                f"SELECT COUNT(*) FROM read_parquet({_quote_sql_literal(str(target))})"
            ).fetchone()
            row_count = int(count_row[0]) if count_row is not None else 0
            table_meta[name] = {
                "relative_path": f"parquet/{name}.parquet",
                "rows": row_count,
                "bytes": target.stat().st_size,
                "sha256": file_sha256(target),
            }
        return table_meta
    finally:
        duck.close()


def _query_duckdb_rollups(
    parquet_dir: Path,
    *,
    horizon_tick: int,
    metrics: Sequence[str],
) -> tuple[dict[str, dict[str, dict[str, Any]]], dict[str, dict[str, list[dict[str, Any]]]]]:
    """Compute horizon distributions & per-tick fan-chart curves directly from Parquet in DuckDB."""
    import duckdb  # type: ignore[import-not-found]

    macro_pq = _quote_sql_literal(str(parquet_dir / "macro_series.parquet"))
    cells_pq = _quote_sql_literal(str(parquet_dir / "cells.parquet"))
    duck = duckdb.connect(":memory:")
    try:
        metric_filter = ", ".join(_quote_sql_literal(str(m)) for m in metrics)
        horizon_rows = duck.execute(
            f"""
            WITH eligible AS (
                SELECT arm, seed FROM read_parquet({cells_pq})
                WHERE eligibility_status = 'eligible'
            ),
            latest_per_cell AS (
                SELECT m.arm, m.seed, m.metric, arg_max(m.value, m.tick) AS val
                FROM read_parquet({macro_pq}) m
                JOIN eligible e ON e.arm = m.arm AND e.seed = m.seed
                WHERE m.tick <= {int(horizon_tick)} AND m.metric IN ({metric_filter})
                GROUP BY m.arm, m.seed, m.metric
            )
            SELECT metric, arm,
                   COUNT(*) AS n,
                   AVG(val) AS mean_v,
                   MEDIAN(val) AS median_v,
                   STDDEV_SAMP(val) AS std_v,
                   QUANTILE_CONT(val, 0.05) AS p05,
                   QUANTILE_CONT(val, 0.25) AS p25,
                   QUANTILE_CONT(val, 0.75) AS p75,
                   QUANTILE_CONT(val, 0.95) AS p95,
                   MIN(val) AS min_v,
                   MAX(val) AS max_v
            FROM latest_per_cell
            GROUP BY metric, arm
            ORDER BY metric, arm
            """
        ).fetchall()

        horizon_rollups: dict[str, dict[str, dict[str, Any]]] = {str(m): {} for m in metrics}
        for row in horizon_rows:
            metric, arm = str(row[0]), str(row[1])
            horizon_rollups.setdefault(metric, {})[arm] = {
                "n": int(row[2]),
                "mean": round(float(row[3]), 6) if row[3] is not None else None,
                "median": round(float(row[4]), 6) if row[4] is not None else None,
                "std": round(float(row[5]), 6) if row[5] is not None else None,
                "p05": round(float(row[6]), 6) if row[6] is not None else None,
                "p25": round(float(row[7]), 6) if row[7] is not None else None,
                "p75": round(float(row[8]), 6) if row[8] is not None else None,
                "p95": round(float(row[9]), 6) if row[9] is not None else None,
                "min": round(float(row[10]), 6) if row[10] is not None else None,
                "max": round(float(row[11]), 6) if row[11] is not None else None,
            }

        fan_rows = duck.execute(
            f"""
            WITH eligible AS (
                SELECT arm, seed FROM read_parquet({cells_pq})
                WHERE eligibility_status = 'eligible'
            )
            SELECT m.metric, m.arm, m.tick,
                   COUNT(*) AS n,
                   AVG(m.value) AS mean_v,
                   QUANTILE_CONT(m.value, 0.10) AS p10,
                   MEDIAN(m.value) AS p50,
                   QUANTILE_CONT(m.value, 0.90) AS p90,
                   MIN(m.value) AS min_v,
                   MAX(m.value) AS max_v
            FROM read_parquet({macro_pq}) m
            JOIN eligible e ON e.arm = m.arm AND e.seed = m.seed
            WHERE m.tick <= {int(horizon_tick)} AND m.metric IN ({metric_filter})
            GROUP BY m.metric, m.arm, m.tick
            ORDER BY m.metric, m.arm, m.tick
            """
        ).fetchall()

        fan_series: dict[str, dict[str, list[dict[str, Any]]]] = {str(m): {} for m in metrics}
        for row in fan_rows:
            metric, arm = str(row[0]), str(row[1])
            fan_series.setdefault(metric, {}).setdefault(arm, []).append({
                "tick": int(row[2]),
                "n": int(row[3]),
                "mean": round(float(row[4]), 6) if row[4] is not None else None,
                "p10": round(float(row[5]), 6) if row[5] is not None else None,
                "p50": round(float(row[6]), 6) if row[6] is not None else None,
                "p90": round(float(row[7]), 6) if row[7] is not None else None,
                "min": round(float(row[8]), 6) if row[8] is not None else None,
                "max": round(float(row[9]), 6) if row[9] is not None else None,
            })

        return horizon_rollups, fan_series
    finally:
        duck.close()


def _summarize_r21_across_cells(cells: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    real_composites: list[float] = []
    synth_composites: list[float] = []
    households_sampled: list[int] = []
    firms_sampled: list[int] = []
    sources: dict[str, Any] = {}
    seen_seeds: set[int] = set()
    for cell in sorted(cells, key=lambda c: (int(c["seed"]), str(c["arm"]))):
        ev = cell.get("r21_evidence")
        if not isinstance(ev, Mapping) or ev.get("mode") != "real_us":
            continue
        seed = int(cell["seed"])
        if seed in seen_seeds:
            continue
        seen_seeds.add(seed)
        dist = ev.get("distance") or {}
        rc = (dist.get("real_us") or {}).get("composite")
        sc = (dist.get("synthetic_baseline") or {}).get("composite")
        if isinstance(rc, (int, float)) and isinstance(sc, (int, float)):
            real_composites.append(float(rc))
            synth_composites.append(float(sc))
        if isinstance(ev.get("households_sampled"), int):
            households_sampled.append(int(ev["households_sampled"]))
        if isinstance(ev.get("firms_sampled"), int):
            firms_sampled.append(int(ev["firms_sampled"]))
        if not sources and isinstance(ev.get("sources"), Mapping):
            sources = dict(ev["sources"])
    if not real_composites:
        return {"enabled": False, "seeds_calibrated": 0}
    mean_real = sum(real_composites) / len(real_composites)
    mean_synth = sum(synth_composites) / len(synth_composites)
    better_count = sum(1 for r, s in zip(real_composites, synth_composites) if r < s)
    return {
        "enabled": True,
        "mode": "real_us",
        "seeds_calibrated": len(real_composites),
        "seeds_beating_synthetic": better_count,
        "mean_real_us_composite": round(mean_real, 6),
        "mean_synthetic_composite": round(mean_synth, 6),
        "improvement_pct": (
            round((1.0 - mean_real / mean_synth) * 100.0, 2) if mean_synth > 0 else 0.0
        ),
        "households_per_seed": households_sampled[0] if households_sampled else None,
        "firms_per_seed": firms_sampled[0] if firms_sampled else None,
        "sources": sources,
    }


def _summarize_emergence(
    cells: Sequence[Mapping[str, Any]],
    *,
    baseline_arm: str,
    arms: Sequence[str],
    seeds: Sequence[int],
) -> dict[str, Any]:
    by_arm: dict[str, list[dict[str, Any]]] = {a: [] for a in arms}
    panel_lookup: dict[tuple[str, str, int], tuple[float, bool]] = {}
    for cell in cells:
        em = cell.get("emergence")
        if isinstance(em, Mapping):
            arm = str(cell["arm"])
            seed = int(cell["seed"])
            by_arm.setdefault(arm, []).append(dict(em))
            for panel_name in ("bank_withdrawal", "economic_activity"):
                p_obj = em.get(panel_name)
                if isinstance(p_obj, Mapping):
                    g_val = p_obj.get("gamma")
                    if isinstance(g_val, (int, float)) and math.isfinite(float(g_val)):
                        panel_lookup[(panel_name, arm, seed)] = (
                            float(g_val),
                            bool(p_obj.get("signal_present", False)),
                        )

    arm_summaries = {
        arm: aggregate_arm_emergence(by_arm.get(arm, []), seed=42 + idx)
        for idx, arm in enumerate(arms)
    }
    pairwise_vs_baseline: dict[str, dict[str, Any]] = {}
    for idx, arm in enumerate(arms):
        if arm == baseline_arm:
            continue
        by_panel: dict[str, dict[str, Any]] = {}
        panel_has_signal: dict[str, bool] = {}
        for p_offset, panel_name in enumerate(("bank_withdrawal", "economic_activity")):
            coupled_vals: list[float] = []
            base_vals: list[float] = []
            matched: list[int] = []
            any_signal = False
            for s in seeds:
                c_entry = panel_lookup.get((panel_name, arm, int(s)))
                b_entry = panel_lookup.get((panel_name, baseline_arm, int(s)))
                if c_entry is not None and b_entry is not None:
                    coupled_vals.append(c_entry[0])
                    base_vals.append(b_entry[0])
                    matched.append(int(s))
                    if c_entry[1] or b_entry[1]:
                        any_signal = True
            panel_has_signal[panel_name] = any_signal
            by_panel[panel_name] = {
                "panel": panel_name,
                **compare_coupled_vs_uncoupled(
                    coupled_vals,
                    base_vals,
                    seeds=matched,
                    seed=100 + idx * 10 + p_offset,
                ),
            }
        # Always compare both arms on the SAME behavioral observable (never cross-panel).
        chosen_panel = (
            "bank_withdrawal" if panel_has_signal.get("bank_withdrawal") else "economic_activity"
        )
        pairwise_vs_baseline[arm] = {
            **by_panel[chosen_panel],
            "panel": chosen_panel,
            "by_panel": by_panel,
        }
    return {
        "baseline_arm": baseline_arm,
        "by_arm": arm_summaries,
        "pairwise_vs_baseline": pairwise_vs_baseline,
    }


def _render_report_markdown(summary: Mapping[str, Any], manifest: Mapping[str, Any]) -> str:
    study = summary["study"]
    paired = summary["paired_effects"]
    emergence = summary["emergence"]
    r21 = summary["r21_calibration"]
    baseline = paired["baseline_arm"]

    lines = [
        f"# {study['title']}",
        "",
        study.get("description") or "Parallel multi-seed counterfactual study.",
        "",
        f"- **Study ID:** `{study['study_id']}`",
        f"- **Design:** {len(study['seeds'])} seeds × {len(study['arms'])} arms × {study['ticks']} ticks",
        f"- **Design Commitment SHA-256:** `{manifest['design_commitment_sha256']}`",
        f"- **Core Evidence SHA-256:** `{manifest['core_evidence_sha256']}` (final `bundle_sha256` including reports is recorded in `study-manifest.json`)",
        f"- **Verified Cells:** {manifest['counts']['replay_verified_cells']}/{manifest['counts']['total_cells']} offline replay exact, {manifest['counts']['reconciled_cells']}/{manifest['counts']['total_cells']} ledger reconciled",
        "",
        "## Paired Treatment Effects (95% Percentile Bootstrap CI)",
        "",
        "| Metric | Arm | Mean | Paired Δ vs Baseline | 95% CI | Standardized Effect | Pairs | Status |",
        "|---|---|---:|---:|---|---:|---:|---|",
    ]
    for metric, arm_map in paired["metrics"].items():
        for arm, stats in arm_map.items():
            eff = stats.get("paired_effect")
            mean_str = f"{stats['mean']:.4f}" if isinstance(stats.get("mean"), (int, float)) else "—"
            if arm == baseline or not eff:
                lines.append(f"| `{metric}` | `{arm}` | {mean_str} | baseline | — | — | {stats['n']} | baseline |")
            else:
                diff = eff.get("mean_difference")
                ci = eff.get("ci95_bootstrap")
                se = eff.get("standardized_effect")
                diff_str = f"{diff:+.4f}" if isinstance(diff, (int, float)) else "—"
                ci_str = f"[{ci[0]:+.4f}, {ci[1]:+.4f}]" if ci else "—"
                se_str = f"{se:+.3f}" if isinstance(se, (int, float)) else "—"
                lines.append(
                    f"| `{metric}` | `{arm}` | {mean_str} | {diff_str} | {ci_str} | "
                    f"{se_str} | {eff['n_pairs']} | {eff['status']} |"
                )

    lines.extend([
        "",
        "## Emergence & Coupling-Gain (γ) Diagnostics",
        "",
        "| Arm | Seeds | Mean γ | 95% Bootstrap CI | Bank Withdrawal γ | Branching Ratio | Verdict |",
        "|---|---:|---:|---|---:|---:|---|",
    ])
    for arm, diag in emergence["by_arm"].items():
        mg = f"{diag['mean_gamma']:.4f}" if isinstance(diag.get("mean_gamma"), (int, float)) else "—"
        ci = diag.get("ci95_bootstrap")
        ci_str = f"[{ci[0]:.4f}, {ci[1]:.4f}]" if ci else "—"
        bw = (
            f"{diag['mean_bank_withdrawal_gamma']:.4f}"
            if isinstance(diag.get("mean_bank_withdrawal_gamma"), (int, float))
            else "—"
        )
        br = (
            f"{diag['mean_cascade_branching_ratio']:.3f}"
            if isinstance(diag.get("mean_cascade_branching_ratio"), (int, float))
            else "—"
        )
        lines.append(f"| `{arm}` | {diag['n_seeds']} | {mg} | {ci_str} | {bw} | {br} | {diag['verdict']} |")

    if r21.get("enabled"):
        lines.extend([
            "",
            "## R21 Real-U.S. Calibration Provenance",
            "",
            f"- Calibrated seeds: **{r21['seeds_calibrated']}** ({r21['seeds_beating_synthetic']} beating synthetic baseline)",
            f"- Mean composite distance (Real-U.S. SCF/SUSB vs Synthetic): **{r21['mean_real_us_composite']:.4f}** vs **{r21['mean_synthetic_composite']:.4f}** ({r21['improvement_pct']:+.2f}% improvement)",
        ])

    lines.extend([
        "",
        "## Validity & Execution Boundary",
        "",
        "Effects are model-conditional over deterministic/scripted seeds and do not claim real-world policy causality. All Parquet rollups and replay verification proofs are cryptographically committed in `study-manifest.json` and `proofs/replay_proofs.json`.",
    ])
    return "\n".join(lines) + "\n"


def _render_report_csv(summary: Mapping[str, Any]) -> str:
    paired = summary["paired_effects"]
    baseline = paired["baseline_arm"]
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "metric",
        "arm",
        "is_baseline",
        "n",
        "mean",
        "median",
        "std",
        "paired_mean_diff",
        "ci95_low",
        "ci95_high",
        "standardized_effect",
        "n_pairs",
        "status",
    ])
    for metric, arm_map in paired["metrics"].items():
        for arm, stats in arm_map.items():
            eff = stats.get("paired_effect") or {}
            ci = eff.get("ci95_bootstrap") or [None, None]
            writer.writerow([
                metric,
                arm,
                arm == baseline,
                stats.get("n"),
                stats.get("mean"),
                stats.get("median"),
                stats.get("std"),
                eff.get("mean_difference"),
                ci[0],
                ci[1],
                eff.get("standardized_effect"),
                eff.get("n_pairs"),
                "baseline" if arm == baseline else eff.get("status"),
            ])
    return buf.getvalue()


def run_counterfactual_study(
    spec: CounterfactualStudySpec,
    *,
    output_dir: str | Path,
    progress_callback: Callable[[int, int, dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Execute an N-seed x M-arm counterfactual study in parallel and export a verified bundle."""
    clean = spec.validated()
    base_cfg = _resolve_base_config(clean)
    arm_configs = {
        arm.name: _build_arm_config(base_cfg, arm, clean.common_shocks) for arm in clean.arms
    }
    enforce_spend_boundary(clean, list(arm_configs.values()))

    bundle_dir = Path(output_dir).resolve()
    if bundle_dir.exists() and any(bundle_dir.iterdir()):
        raise CounterfactualStudioError(
            f"output_dir must be a new or empty directory: {bundle_dir}"
        )
    bundle_dir.mkdir(parents=True, exist_ok=True)
    cells_dir = bundle_dir / "cells"
    cells_dir.mkdir(parents=True, exist_ok=True)
    parquet_dir = bundle_dir / "parquet"
    proofs_dir = bundle_dir / "proofs"
    proofs_dir.mkdir(parents=True, exist_ok=True)

    design_commitment = {
        "schema": STUDIO_BUNDLE_SCHEMA,
        "study_id": clean.study_id,
        "title": clean.title,
        "seeds": list(clean.seeds),
        "ticks": clean.ticks,
        "baseline_arm": clean.baseline_arm,
        "metrics": list(clean.metrics),
        "base_config_sha256": digest_json(base_cfg),
        "arm_config_sha256": {name: digest_json(cfg) for name, cfg in sorted(arm_configs.items())},
        "arms": [arm.to_dict() for arm in clean.arms],
    }
    design_commitment_sha256 = digest_json(design_commitment)

    tasks: list[dict[str, Any]] = []
    for seed in clean.seeds:
        for arm in clean.arms:
            tasks.append({
                "study_id": clean.study_id,
                "seed": int(seed),
                "arm": arm.name,
                "ticks": clean.ticks,
                "metrics": list(clean.metrics),
                "config": arm_configs[arm.name],
                "cells_dir": str(cells_dir),
                "compute_emergence": clean.compute_emergence,
            })

    total_cells = len(tasks)
    raw_cells: list[dict[str, Any]] = []
    workers = min(clean.max_workers, total_cells)

    if workers <= 1:
        for idx, task in enumerate(tasks, start=1):
            row = _run_studio_cell_worker(task)
            raw_cells.append(row)
            if progress_callback is not None:
                progress_callback(idx, total_cells, row)
    else:
        ctx = mp.get_context("spawn")
        with ProcessPoolExecutor(max_workers=workers, mp_context=ctx) as pool:
            futures = [pool.submit(_run_studio_cell_worker, task) for task in tasks]
            completed = 0
            for fut in as_completed(futures):
                row = fut.result()
                raw_cells.append(row)
                completed += 1
                if progress_callback is not None:
                    progress_callback(completed, total_cells, row)

    raw_cells.sort(key=lambda r: (str(r["arm"]), int(r["seed"])))

    # Stream all SQLite cell DBs read-only into DuckDB/Parquet lake (zero .db mutation).
    parquet_meta = _build_parquet_lake(raw_cells, parquet_dir)
    duckdb_rollups, fan_series = _query_duckdb_rollups(
        parquet_dir,
        horizon_tick=clean.ticks,
        metrics=clean.metrics,
    )

    arm_names = [a.name for a in clean.arms]
    minimum_pairs = 2 if len(clean.seeds) >= 2 else 2
    paired_effects = paired_summary(
        raw_cells,
        clean.baseline_arm,
        expected_ticks=clean.ticks,
        expected_arms=arm_names,
        expected_seeds=list(clean.seeds),
        expected_metrics=list(clean.metrics),
        minimum_pairs=minimum_pairs,
    )
    emergence_summary = _summarize_emergence(
        raw_cells,
        baseline_arm=clean.baseline_arm,
        arms=arm_names,
        seeds=clean.seeds,
    )
    r21_summary = _summarize_r21_across_cells(raw_cells)

    # Machine-verifiable offline replay proof ledger for every cell.
    replay_proofs_list: list[dict[str, Any]] = []
    compact_cells: list[dict[str, Any]] = []
    for row in raw_cells:
        src_rel = str(Path(row["source_database"]).resolve().relative_to(bundle_dir))
        claim_rel = str(Path(row["attempt_claim"]).resolve().relative_to(bundle_dir))
        replay_rel = (
            str(Path(row["replay_receipt"]).resolve().relative_to(bundle_dir))
            if row.get("replay_receipt") and Path(row["replay_receipt"]).is_file()
            else None
        )
        proof_entry = {
            "arm": row["arm"],
            "seed": int(row["seed"]),
            "run_id": row["run_id"],
            "ticks": int(row["ticks"]),
            "expected_ticks": int(row["expected_ticks"]),
            "execution_status": row["execution_status"],
            "eligibility_status": (row.get("eligibility") or {}).get("status", "ineligible"),
            "eligibility_reasons": (row.get("eligibility") or {}).get("reasons", []),
            "reconciled": bool(row.get("reconciled", False)),
            "replay_exact": bool(row.get("replay_exact", False)),
            "config_sha256": row.get("config_sha256"),
            "genesis_hash": row.get("genesis_hash"),
            "source_state_hash": row.get("source_state_hash"),
            "replay_source_hash": row.get("replay_source_hash"),
            "replay_hash": row.get("replay_hash"),
            "event_hash": row.get("event_hash"),
            "source_database_sha256": row.get("source_database_sha256"),
            "attempt_claim_sha256": row.get("attempt_claim_sha256"),
            "replay_receipt_sha256": row.get("replay_receipt_sha256"),
            "source_database_rel": src_rel,
            "attempt_claim_rel": claim_rel,
            "replay_receipt_rel": replay_rel,
        }
        replay_proofs_list.append(proof_entry)
        compact_cells.append({
            "arm": row["arm"],
            "seed": int(row["seed"]),
            "run_id": row["run_id"],
            "ticks": int(row["ticks"]),
            "execution_status": row["execution_status"],
            "eligibility_status": proof_entry["eligibility_status"],
            "reconciled": proof_entry["reconciled"],
            "replay_exact": proof_entry["replay_exact"],
            "genesis_hash": row.get("genesis_hash"),
            "source_state_hash": row.get("source_state_hash"),
            "replay_hash": row.get("replay_hash"),
            "metrics": row.get("metrics") or {},
            "coupling_gain_gamma": (row.get("emergence") or {}).get("coupling_gain_gamma"),
            "emergence_verdict": (row.get("emergence") or {}).get("verdict"),
        })

    replay_proofs_doc = {
        "schema": REPLAY_PROOFS_SCHEMA,
        "study_id": clean.study_id,
        "design_commitment_sha256": design_commitment_sha256,
        "total_cells": total_cells,
        "replay_verified_cells": sum(1 for p in replay_proofs_list if p["replay_exact"]),
        "reconciled_cells": sum(1 for p in replay_proofs_list if p["reconciled"]),
        "eligible_cells": sum(
            1 for p in replay_proofs_list if p["eligibility_status"] == "eligible"
        ),
        "proofs": replay_proofs_list,
    }
    proofs_path = publish_json(proofs_dir / "replay_proofs.json", replay_proofs_doc)

    created_at = datetime.now(timezone.utc).isoformat()
    summary_doc: dict[str, Any] = {
        "schema": STUDIO_SUMMARY_SCHEMA,
        "created_at": created_at,
        "study": {
            "study_id": clean.study_id,
            "title": clean.title,
            "description": clean.description,
            "seeds": list(clean.seeds),
            "ticks": clean.ticks,
            "baseline_arm": clean.baseline_arm,
            "arms": [a.to_dict() for a in clean.arms],
            "metrics": list(clean.metrics),
            "design_commitment_sha256": design_commitment_sha256,
        },
        "execution_boundary": {
            "paid_providers_allowed": clean.allow_paid_providers,
            "max_spend_usd": clean.max_spend_usd,
            "total_spend_usd": round(sum(float(r.get("spend_usd") or 0.0) for r in raw_cells), 6),
        },
        "duckdb_rollups": duckdb_rollups,
        "fan_series": fan_series,
        "paired_effects": paired_effects,
        "emergence": emergence_summary,
        "r21_calibration": r21_summary,
        "cells": compact_cells,
    }
    summary_path = publish_json(bundle_dir / "summary.json", summary_doc)

    counts = {
        "seeds": len(clean.seeds),
        "arms": len(clean.arms),
        "total_cells": total_cells,
        "completed_cells": sum(1 for r in raw_cells if r.get("execution_status") == "completed"),
        "eligible_cells": replay_proofs_doc["eligible_cells"],
        "replay_verified_cells": replay_proofs_doc["replay_verified_cells"],
        "reconciled_cells": replay_proofs_doc["reconciled_cells"],
    }

    # Pre-build core evidence manifest (before reports) and commit its exact digest.
    provisional_manifest = {
        "schema": STUDIO_BUNDLE_SCHEMA,
        "study_id": clean.study_id,
        "title": clean.title,
        "description": clean.description,
        "created_at": created_at,
        "design_commitment_sha256": design_commitment_sha256,
        "execution_boundary": summary_doc["execution_boundary"],
        "counts": counts,
        "parquet_tables": parquet_meta,
        "r21_calibration": {
            "enabled": bool(r21_summary.get("enabled")),
            "seeds_calibrated": int(r21_summary.get("seeds_calibrated", 0)),
        },
        "artifacts": {
            "summary": {
                "relative_path": "summary.json",
                "sha256": file_sha256(summary_path),
                "bytes": summary_path.stat().st_size,
            },
            "replay_proofs": {
                "relative_path": "proofs/replay_proofs.json",
                "sha256": file_sha256(proofs_path),
                "bytes": proofs_path.stat().st_size,
            },
        },
    }
    core_evidence_sha256 = digest_json(provisional_manifest)
    manifest_for_report = {**provisional_manifest, "core_evidence_sha256": core_evidence_sha256}

    report_md = _render_report_markdown(summary_doc, manifest_for_report)
    report_csv = _render_report_csv(summary_doc)
    md_path = publish_bytes(bundle_dir / "report.md", report_md.encode("utf-8"))
    csv_path = publish_bytes(bundle_dir / "report.csv", report_csv.encode("utf-8"))

    final_core = {
        **provisional_manifest,
        "core_evidence_sha256": core_evidence_sha256,
        "artifacts": {
            **provisional_manifest["artifacts"],
            "report_md": {
                "relative_path": "report.md",
                "sha256": file_sha256(md_path),
                "bytes": md_path.stat().st_size,
            },
            "report_csv": {
                "relative_path": "report.csv",
                "sha256": file_sha256(csv_path),
                "bytes": csv_path.stat().st_size,
            },
        },
    }
    bundle_sha256 = digest_json(final_core)
    manifest = {**final_core, "bundle_sha256": bundle_sha256}
    publish_json(bundle_dir / "study-manifest.json", manifest)

    return {
        "bundle_dir": str(bundle_dir),
        "manifest": manifest,
        "summary": summary_doc,
        "replay_proofs": replay_proofs_doc,
    }


def _safe_bundle_child(bundle_dir: Path, rel_path: str) -> Path:
    candidate = (bundle_dir / rel_path).resolve()
    root = bundle_dir.resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise CounterfactualStudioError(f"bundle path escapes root: {rel_path!r}") from exc
    return candidate


def _verify_parquet_matches_sqlite(bundle_dir: Path, proofs: Sequence[Mapping[str, Any]]) -> list[str]:
    """Cross-check Parquet rollups against raw SQLite cell DBs read-only for zero drift."""
    import duckdb  # type: ignore[import-not-found]

    errors: list[str] = []
    macro_pq = _quote_sql_literal(str(bundle_dir / "parquet/macro_series.parquet"))
    bal_pq = _quote_sql_literal(str(bundle_dir / "parquet/entity_balances.parquet"))
    ev_pq = _quote_sql_literal(str(bundle_dir / "parquet/events_summary.parquet"))

    duck = duckdb.connect(":memory:")
    try:
        for proof in proofs:
            rel_db = proof.get("source_database_rel")
            if not rel_db:
                continue
            db_path = _safe_bundle_child(bundle_dir, str(rel_db))
            if not db_path.is_file():
                continue
            arm = str(proof["arm"])
            seed = int(proof["seed"])
            has_sidecars = any(
                Path(str(db_path) + suf).exists() for suf in ("-wal", "-shm", "-journal")
            )
            sq = open_read_only_connection(str(db_path), require_closed=not has_sidecars)
            try:
                # 1. Macro series exact match (per tick, metric).
                sq_metrics = sq.execute(
                    """
                    SELECT m.tick, m.name, m.value
                    FROM metrics m
                    JOIN (SELECT tick, name, MAX(id) AS mid FROM metrics WHERE value IS NOT NULL GROUP BY tick, name) latest
                      ON latest.mid = m.id
                    ORDER BY m.tick, m.name
                    """
                ).fetchall()
                pq_metrics = duck.execute(
                    f"SELECT tick, metric, value FROM read_parquet({macro_pq}) "
                    "WHERE arm = ? AND seed = ? ORDER BY tick, metric",
                    [arm, seed],
                ).fetchall()
                if len(sq_metrics) != len(pq_metrics):
                    errors.append(
                        f"macro_series row mismatch for {arm}/s{seed}: sqlite={len(sq_metrics)} parquet={len(pq_metrics)}"
                    )
                else:
                    for (st, sn, sv), (pt, pn, pv) in zip(sq_metrics, pq_metrics):
                        if int(st) != int(pt) or str(sn) != str(pn) or not math.isclose(
                            float(sv), float(pv), rel_tol=1e-12, abs_tol=1e-12
                        ):
                            errors.append(
                                f"macro_series value drift for {arm}/s{seed} tick={st} metric={sn}"
                            )
                            break

                # 2. Entity balances exact cent-for-cent match.
                sq_bal = sq.execute(
                    """
                    SELECT owner_type, currency_code, kind, COUNT(*), COALESCE(SUM(balance_cents), 0)
                    FROM accounts
                    GROUP BY owner_type, currency_code, kind
                    ORDER BY owner_type, currency_code, kind
                    """
                ).fetchall()
                pq_bal = duck.execute(
                    f"SELECT owner_type, currency_code, kind, account_count, total_balance_cents "
                    f"FROM read_parquet({bal_pq}) WHERE arm = ? AND seed = ? "
                    "ORDER BY owner_type, currency_code, kind",
                    [arm, seed],
                ).fetchall()
                if [tuple(r) for r in sq_bal] != [tuple(r) for r in pq_bal]:
                    errors.append(f"entity_balances mismatch for {arm}/s{seed}")

                # 3. Events summary exact count & importance match.
                sq_ev = sq.execute(
                    """
                    SELECT tick, COALESCE(phase, ''), kind, COUNT(*), COALESCE(SUM(importance), 0.0)
                    FROM events
                    GROUP BY tick, COALESCE(phase, ''), kind
                    ORDER BY tick, COALESCE(phase, ''), kind
                    """
                ).fetchall()
                pq_ev = duck.execute(
                    f"SELECT tick, phase, kind, event_count, total_importance "
                    f"FROM read_parquet({ev_pq}) WHERE arm = ? AND seed = ? "
                    "ORDER BY tick, phase, kind",
                    [arm, seed],
                ).fetchall()
                if len(sq_ev) != len(pq_ev):
                    errors.append(f"events_summary count mismatch for {arm}/s{seed}")
                else:
                    for s_row, p_row in zip(sq_ev, pq_ev):
                        if s_row[:4] != p_row[:4] or not math.isclose(
                            float(s_row[4]), float(p_row[4]), rel_tol=1e-9, abs_tol=1e-9
                        ):
                            errors.append(f"events_summary drift for {arm}/s{seed}")
                            break
            finally:
                sq.close()
    finally:
        duck.close()
    return errors


def verify_studio_bundle(
    bundle_dir: str | Path,
    *,
    verify_sqlite_rollups: bool = True,
) -> dict[str, Any]:
    """Independently verify study manifest hashes, Parquet integrity, replay proofs & SQLite rollups."""
    import duckdb  # type: ignore[import-not-found]

    root = Path(bundle_dir).resolve()
    errors: list[str] = []
    manifest_path = root / "study-manifest.json"
    if not manifest_path.is_file():
        return {"ok": False, "bundle_dir": str(root), "errors": ["missing study-manifest.json"]}
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return {"ok": False, "bundle_dir": str(root), "errors": [f"invalid manifest JSON: {exc}"]}
    if not isinstance(manifest, dict) or manifest.get("schema") != STUDIO_BUNDLE_SCHEMA:
        return {"ok": False, "bundle_dir": str(root), "errors": ["unsupported manifest schema"]}

    claimed_bundle_sha = str(manifest.get("bundle_sha256") or "")
    core = {k: v for k, v in manifest.items() if k != "bundle_sha256"}
    computed_bundle_sha = digest_json(core)
    if computed_bundle_sha != claimed_bundle_sha:
        errors.append("bundle_sha256 mismatch (manifest was modified)")

    # Verify Parquet tables (SHA-256 + row count via DuckDB).
    duck = duckdb.connect(":memory:")
    parquet_checked = 0
    try:
        for table_name, meta in (manifest.get("parquet_tables") or {}).items():
            try:
                pq_path = _safe_bundle_child(root, str(meta["relative_path"]))
            except CounterfactualStudioError as exc:
                errors.append(str(exc))
                continue
            if not pq_path.is_file():
                errors.append(f"missing parquet table: {table_name}")
                continue
            actual_sha = file_sha256(pq_path)
            if actual_sha != meta.get("sha256"):
                errors.append(f"parquet sha256 mismatch for {table_name}")
            try:
                count_row = duck.execute(
                    f"SELECT COUNT(*) FROM read_parquet({_quote_sql_literal(str(pq_path))})"
                ).fetchone()
                actual_rows = int(count_row[0]) if count_row is not None else -1
            except Exception as exc:
                errors.append(f"unreadable parquet table {table_name}: {type(exc).__name__}")
                continue
            if actual_rows != int(meta.get("rows", -1)):
                errors.append(
                    f"parquet row count mismatch for {table_name}: expected {meta.get('rows')} got {actual_rows}"
                )
            parquet_checked += 1
    finally:
        duck.close()

    # Verify non-parquet committed artifacts.
    for name, meta in (manifest.get("artifacts") or {}).items():
        try:
            art_path = _safe_bundle_child(root, str(meta["relative_path"]))
        except CounterfactualStudioError as exc:
            errors.append(str(exc))
            continue
        if not art_path.is_file():
            errors.append(f"missing artifact: {name}")
            continue
        if file_sha256(art_path) != meta.get("sha256"):
            errors.append(f"artifact sha256 mismatch for {name}")

    # Verify offline replay proof ledger & source DB SHA-256s when local cell DBs exist.
    proofs_path = root / "proofs/replay_proofs.json"
    replay_verified = 0
    reconciled_count = 0
    total_proofs = 0
    sqlite_checked = False
    if proofs_path.is_file():
        proofs_doc = json.loads(proofs_path.read_text(encoding="utf-8"))
        if proofs_doc.get("design_commitment_sha256") != manifest.get("design_commitment_sha256"):
            errors.append("replay_proofs design_commitment_sha256 mismatch")
        proofs_list = proofs_doc.get("proofs") or []
        total_proofs = len(proofs_list)
        for p in proofs_list:
            cell_label = f"{p.get('arm')}/s{p.get('seed')}"
            cell_replay_ok = True
            if not (p.get("replay_exact") and p.get("genesis_hash") and p.get("replay_hash")):
                errors.append(f"cell {cell_label} lacks exact replay proof")
                cell_replay_ok = False
            if p.get("reconciled"):
                reconciled_count += 1
            else:
                errors.append(f"cell {cell_label} ledger not reconciled")

            cells_present = (root / "cells").is_dir()
            rel_db = p.get("source_database_rel")
            if rel_db:
                try:
                    db_path = _safe_bundle_child(root, str(rel_db))
                    if db_path.is_file():
                        if file_sha256(db_path) != p.get("source_database_sha256"):
                            errors.append(f"source DB sha256 mismatch for {cell_label}")
                            cell_replay_ok = False
                    elif cells_present:
                        errors.append(f"missing source DB for {cell_label}")
                        cell_replay_ok = False
                except CounterfactualStudioError as exc:
                    errors.append(str(exc))
                    cell_replay_ok = False

            # Validate bound replay-receipt.json and replay database when cell artifacts exist.
            rel_receipt = p.get("replay_receipt_rel")
            expected_receipt_sha = p.get("replay_receipt_sha256")
            if not rel_receipt or not expected_receipt_sha:
                errors.append(f"cell {cell_label} missing replay_receipt binding")
                cell_replay_ok = False
            else:
                try:
                    receipt_path = _safe_bundle_child(root, str(rel_receipt))
                    if receipt_path.is_file():
                        if file_sha256(receipt_path) != expected_receipt_sha:
                            errors.append(f"replay_receipt sha256 mismatch for {cell_label}")
                            cell_replay_ok = False
                        else:
                            try:
                                receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
                            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                                errors.append(f"unreadable replay_receipt for {cell_label}")
                                cell_replay_ok = False
                            else:
                                comp = receipt.get("comparison") or {}
                                if not comp.get("exact") or comp.get("replay_hash") != p.get("replay_hash"):
                                    errors.append(f"replay_receipt comparison mismatch for {cell_label}")
                                    cell_replay_ok = False
                                if receipt.get("source_database_sha256") != p.get("source_database_sha256"):
                                    errors.append(f"replay_receipt source sha mismatch for {cell_label}")
                                    cell_replay_ok = False
                                replay_db_raw = receipt.get("replay_database")
                                replay_db_sha = receipt.get("replay_database_sha256")
                                if replay_db_raw and replay_db_sha:
                                    replay_db_path = Path(str(replay_db_raw))
                                    if not replay_db_path.is_file():
                                        # Also check relative to receipt_path parent for moved bundles.
                                        replay_db_path = receipt_path.parent / "replay" / replay_db_path.name
                                    if replay_db_path.is_file():
                                        if file_sha256(replay_db_path) != replay_db_sha:
                                            errors.append(f"replay DB sha256 mismatch for {cell_label}")
                                            cell_replay_ok = False
                                    elif cells_present:
                                        errors.append(f"missing replay DB for {cell_label}")
                                        cell_replay_ok = False
                    elif cells_present:
                        errors.append(f"missing replay_receipt for {cell_label}")
                        cell_replay_ok = False
                except CounterfactualStudioError as exc:
                    errors.append(str(exc))
                    cell_replay_ok = False

            if cell_replay_ok:
                replay_verified += 1
        if verify_sqlite_rollups and proofs_list:
            sqlite_errors = _verify_parquet_matches_sqlite(root, proofs_list)
            errors.extend(sqlite_errors)
            sqlite_checked = True
    else:
        errors.append("missing proofs/replay_proofs.json")

    return {
        "ok": len(errors) == 0,
        "bundle_dir": str(root),
        "study_id": manifest.get("study_id"),
        "design_commitment_sha256": manifest.get("design_commitment_sha256"),
        "bundle_sha256": claimed_bundle_sha,
        "parquet_tables_checked": parquet_checked,
        "total_cells": total_proofs,
        "replay_verified_cells": replay_verified,
        "reconciled_cells": reconciled_count,
        "sqlite_rollups_checked": sqlite_checked,
        "errors": errors,
    }


def studio_presets() -> dict[str, dict[str, Any]]:
    """Curated deterministic/scripted Counterfactual Studio presets ($0 paid spend)."""
    return {
        "r21-fiscal-stimulus": {
            "preset_id": "r21-fiscal-stimulus",
            "title": "R21 Real-U.S. Fiscal Relief Counterfactual",
            "description": (
                "Multi-seed counterfactual over SCF/SUSB real-U.S. calibrated populations "
                "(research/r21.py) comparing baseline policy vs targeted household unemployment "
                "relief and tax cuts."
            ),
            "base_config_path": "runs/r21-real-us.yaml",
            "default_seeds": 10,
            "default_ticks": 8,
            "common_overrides": {
                "population": {"size": 24},
                "firms": {"count": 6, "listed": 2, "pay_interval_ticks": 4},
            },
            "metrics": [
                "gov_balance",
                "gdp_proxy",
                "unemployment",
                "cpi",
                "gini",
                "money_supply",
                "bank_reserve_ratio:1",
            ],
            "arms": [
                {
                    "name": "control",
                    "label": "Baseline Policy (Control)",
                    "description": "Unmodified R21 real-U.S. baseline rules.",
                    "is_baseline": True,
                    "config_overrides": {},
                    "shocks": [],
                    "treatment_variables": {"fiscal_regime": "baseline"},
                },
                {
                    "name": "household_relief",
                    "label": "Targeted Household Relief",
                    "description": "Raises unemployment support and trims labor tax at Day 2.",
                    "is_baseline": False,
                    "config_overrides": {},
                    "shocks": [
                        {
                            "kind": "policy_rule_change",
                            "trigger": "shock",
                            "trigger_params": {"tick": 2},
                            "params": {
                                "changes": {
                                    "unemployment_benefit_cents": 320000,
                                    "tax_rate_bps": 800,
                                }
                            },
                            "label": "R21 targeted fiscal relief",
                        }
                    ],
                    "treatment_variables": {
                        "fiscal_regime": "targeted_relief",
                        "unemployment_benefit_cents": 320000,
                        "tax_rate_bps": 800,
                    },
                },
            ],
        },
        "bank-rumor-coupling": {
            "preset_id": "bank-rumor-coupling",
            "title": "Bank Rumor Social Coupling & γ Diagnostic",
            "description": (
                "Falsifiable emergence study comparing an uncoupled baseline (no rumor shock) "
                "against a socially coupled city with scripted backchannel rumors "
                "and depositor bank-run stress."
            ),
            "base_config_path": "runs/agentscity-rehearsal-14d.yaml",
            "default_seeds": 6,
            "default_ticks": 10,
            "common_overrides": {"population": {"size": 20}, "shocks": []},
            "metrics": [
                "bank_reserve_ratio:1",
                "bank_deposits:1",
                "gdp_proxy",
                "sentiment",
                "unemployment",
            ],
            "arms": [
                {
                    "name": "uncoupled_control",
                    "label": "Uncoupled Baseline (No Rumor)",
                    "description": "No rumor shock; autonomous baseline city dynamics.",
                    "is_baseline": True,
                    "config_overrides": {},
                    "shocks": [],
                    "treatment_variables": {"social_coupling": False},
                },
                {
                    "name": "coupled_rumor_cascade",
                    "label": "Socially Coupled Bank Rumor",
                    "description": "Day 4 bank-solvency rumor targeting Bank 1 depositors.",
                    "is_baseline": False,
                    "config_overrides": {},
                    "shocks": [
                        {
                            "kind": "rumor",
                            "trigger": "shock",
                            "trigger_params": {"tick": 4},
                            "params": {
                                "bank_id": 1,
                                "audience": "current_depositors",
                                "n_agents": 14,
                            },
                            "label": "Coupled bank solvency rumor",
                        }
                    ],
                    "treatment_variables": {"social_coupling": True, "rumor_tick": 4},
                },
            ],
        },
        "pay-to-think-cognitive-gap": {
            "preset_id": "pay-to-think-cognitive-gap",
            "title": "Pay-to-Think Liquidity & Rate Regime",
            "description": (
                "Compares baseline monetary policy against an aggressive rate-tightening "
                "shock over deterministic city dynamics."
            ),
            "base_config_path": "runs/base.yaml",
            "default_seeds": 8,
            "default_ticks": 8,
            "common_overrides": {"population": {"size": 24}},
            "metrics": [
                "gdp_proxy",
                "unemployment",
                "cpi",
                "gini",
                "policy_rate",
                "bank_reserve_ratio:1",
            ],
            "arms": [
                {
                    "name": "control",
                    "label": "Baseline Policy Rate",
                    "description": "Default central bank trajectory.",
                    "is_baseline": True,
                    "config_overrides": {},
                    "shocks": [],
                    "treatment_variables": {"rate_shock": "none"},
                },
                {
                    "name": "tight_money",
                    "label": "Monetary Tightening (+300bps)",
                    "description": "Applies a Day 3 supply-and-tax tightening intervention.",
                    "is_baseline": False,
                    "config_overrides": {},
                    "shocks": [
                        {
                            "kind": "policy_rule_change",
                            "trigger": "shock",
                            "trigger_params": {"tick": 3},
                            "params": {"changes": {"tax_rate_bps": 2400}},
                            "label": "Fiscal/monetary tightening",
                        }
                    ],
                    "treatment_variables": {"rate_shock": "tight", "tax_rate_bps": 2400},
                },
            ],
        },
    }


def build_spec_from_preset(
    preset_id: str,
    *,
    study_id: str | None = None,
    title: str | None = None,
    seeds: int | Sequence[int] | None = None,
    ticks: int | None = None,
    max_workers: int = 2,
    population_size: int | None = None,
    arms_override: Sequence[Mapping[str, Any]] | None = None,
    metrics_override: Sequence[str] | None = None,
) -> CounterfactualStudySpec:
    presets = studio_presets()
    if preset_id not in presets:
        raise CounterfactualStudioError(f"unknown studio preset: {preset_id!r}")
    p = presets[preset_id]
    raw_seeds = p["default_seeds"] if seeds is None else seeds
    seed_tuple = (
        tuple(range(1, int(raw_seeds) + 1))
        if isinstance(raw_seeds, int)
        else tuple(int(s) for s in raw_seeds)
    )
    common_overrides = json.loads(json.dumps(p.get("common_overrides") or {}))
    if population_size is not None:
        common_overrides.setdefault("population", {})["size"] = int(population_size)
    raw_arms = list(arms_override) if arms_override is not None else list(p["arms"])
    arms = tuple(
        ArmSpec(
            name=str(a["name"]),
            label=str(a.get("label") or ""),
            description=str(a.get("description") or ""),
            config_overrides=dict(a.get("config_overrides") or {}),
            shocks=list(a.get("shocks") or []),
            treatment_variables=dict(a.get("treatment_variables") or {}),
            is_baseline=bool(a.get("is_baseline", False)),
        )
        for a in raw_arms
    )
    metrics = tuple(metrics_override) if metrics_override is not None else tuple(p["metrics"])
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    sid = study_id or f"{preset_id}-{stamp}"
    return CounterfactualStudySpec(
        study_id=sid,
        title=title or str(p["title"]),
        description=str(p["description"]),
        base_config_path=str(p["base_config_path"]),
        seeds=seed_tuple,
        ticks=int(p["default_ticks"] if ticks is None else ticks),
        arms=arms,
        metrics=metrics,
        common_overrides=common_overrides,
        max_workers=max_workers,
    ).validated()


def _main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m research.counterfactual_studio",
        description="Manyworld Parallel Counterfactual Studio CLI",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    run_p = sub.add_parser("run", help="Execute a parallel multi-seed counterfactual study")
    run_p.add_argument("--preset", required=True, choices=sorted(studio_presets()))
    run_p.add_argument("--study-id", default=None)
    run_p.add_argument("--seeds", type=int, default=None)
    run_p.add_argument("--ticks", type=int, default=None)
    run_p.add_argument("--workers", type=int, default=min(4, os.cpu_count() or 2))
    run_p.add_argument("--population", type=int, default=None)
    run_p.add_argument("--out", required=True, help="Output study bundle directory")

    ver_p = sub.add_parser("verify", help="Offline verify an exported Counterfactual Studio bundle")
    ver_p.add_argument("bundle_dir", help="Path to exported study bundle directory")
    ver_p.add_argument("--no-sqlite", action="store_true", help="Skip raw SQLite rollup cross-check")

    args = parser.parse_args(argv)
    if args.cmd == "run":
        spec = build_spec_from_preset(
            args.preset,
            study_id=args.study_id,
            seeds=args.seeds,
            ticks=args.ticks,
            max_workers=args.workers,
            population_size=args.population,
        )
        result = run_counterfactual_study(spec, output_dir=args.out)
        print(json.dumps(result["manifest"], indent=2))
        return 0
    if args.cmd == "verify":
        report = verify_studio_bundle(args.bundle_dir, verify_sqlite_rollups=not args.no_sqlite)
        print(json.dumps(report, indent=2))
        return 0 if report["ok"] else 1
    return 1


if __name__ == "__main__":
    sys.exit(_main())
