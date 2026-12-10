"""Small fresh-world W9 variance/runtime pilot (never a confirmatory or scale run)."""
from __future__ import annotations

import argparse
from copy import deepcopy
from pathlib import Path
import statistics
import time
import traceback
from typing import Any, cast

import psutil

from engine.store import Store
from research.artifacts import code_identity, digest_json, file_sha256, publish_json
from research.production_network_experiment import _advance
from research.w9_validation import pilot_sample_size
from run_config import load_config
from world.loop import World
from world.replay_verify import canonical_state_receipt

PROFILE = Path(__file__).resolve().parents[1] / "runs/firm-finance-rehearsal.yaml"
SEEDS = (4101, 4102, 4103, 4104, 4105)
ARMS = ("legacy_rule", "utility_v2")
DAYS = 14
LONGER_PILOT_SEEDS = (4201, 4202, 4203, 4204, 4205)
LONGER_PILOT_DAYS = 90
PRESETS = {"short": (SEEDS, DAYS), "longer": (LONGER_PILOT_SEEDS, LONGER_PILOT_DAYS)}


class ScriptedOnly:
    """Reject a physical non-scripted completion before dispatch."""

    def validate_config(self, config: dict) -> None:
        routes = config["llm"]
        if routes.get("default_route", {}).get("provider") != "scripted" or routes.get("routes"):
            raise ValueError("W9 pilot requires only the scripted provider")

    async def complete(self, provider, adapter, model, messages, **kwargs):
        if provider != "scripted" or adapter.name != "scripted":
            raise RuntimeError("W9 pilot refuses physical non-scripted completion")
        return await adapter.complete(model, messages, **kwargs)


def employed_share(store: Store, low: int, high: int) -> dict:
    population = int(store.scalar("SELECT COUNT(*) FROM agents WHERE kind='citizen' AND alive=1 "
                                  "AND age BETWEEN ? AND ?", (low, high)) or 0)
    employed = int(store.scalar(
        "SELECT COUNT(*) FROM agents a WHERE a.kind='citizen' AND a.alive=1 AND a.age BETWEEN ? AND ? AND ("
        "EXISTS (SELECT 1 FROM employments j WHERE j.agent_id=a.id AND j.status='active') OR EXISTS ("
        "SELECT 1 FROM firm_operations o JOIN firms f ON f.id=o.id "
        "WHERE o.operator_agent_id=a.id AND f.status IN ('private','listed')))", (low, high)) or 0)
    if not 0 <= employed <= population:
        raise ValueError("inconsistent recorded employment cohort")
    return {"population": population, "employed": employed,
            "fraction": employed / population if population else None}


def _moments(store: Store) -> dict:
    return {"25_54": employed_share(store, 25, 54), "55_64": employed_share(store, 55, 64)}


def _case(base: dict, directory: Path, seed: int, arm: str, days: int) -> dict:
    directory.mkdir()
    cfg = deepcopy(base)
    cfg["seed"] = seed
    cfg.setdefault("behavior", {})["periphery_policy_mode"] = arm
    cfg["checkpoint_dir"] = str(directory / "checkpoints")
    cfg["report_dir"] = str(directory / "reports")
    if (cfg["engine_semantics_version"] != 26 or cfg["population"]["size"] != 14
            or cfg.get("resource_guard")):
        raise ValueError("pilot must retain the declared small current-semantics world")
    guard = ScriptedOnly()
    guard.validate_config(cfg)
    publish_json(directory / "resolved-config.json", cfg)
    source = directory / "source.db"
    source.touch(exist_ok=False)
    start = time.monotonic()
    proc = psutil.Process()
    durations, rss = [], []
    row: dict = {"seed": seed, "arm": arm, "config_sha256": digest_json(cfg),
                 "horizon": days, "execution_status": "started", "tick": None}
    store = None
    world = None
    try:
        store = Store(str(source))
        store.init_run_meta(source.stem, seed, cfg)
        world = World(store, cfg, completion_guard=guard)
        world.initialize()
        genesis = canonical_state_receipt(store.conn)
        if not genesis["references_valid"]:
            raise ValueError("pilot genesis references invalid")
        meta = store.get_meta()
        row["genesis_sha256"] = digest_json({"state": genesis["sha256"],
            "prng_state": meta["prng_state"], "lifecycle_prng_state": meta["lifecycle_prng_state"]})
        row["genesis_table_sha256"] = {k: v["sha256"] for k, v in genesis["tables"].items()}
        row["baseline"] = _moments(store)
        for day in range(1, days + 1):
            t = time.monotonic()
            _advance(world)
            durations.append(time.monotonic() - t)
            rss.append(proc.memory_info().rss)
            if store.tick != day or store.active_tick is not None:
                raise RuntimeError("unclosed daily frontier")
        economy = cast(Any, world.economy)  # Economy services are bound by engine.wiring.
        economy.production_network.check_invariants()
        counts = dict(store.query_tuples("SELECT provider,COUNT(*) FROM llm_calls GROUP BY provider"))
        cost = store.scalar("SELECT COALESCE(SUM(cost_usd),0) FROM llm_calls")
        if (not economy.ledger.reconcile()[0] or cost != 0 or set(counts) - {"scripted"}
                or store.scalar("PRAGMA quick_check") != "ok" or store.query("PRAGMA foreign_key_check")):
            raise RuntimeError("pilot operational or provider-free contract failed")
        final = canonical_state_receipt(store.conn)
        if not final["references_valid"]:
            raise ValueError("pilot terminal references invalid")
        row.update(execution_status="completed", tick=store.tick, outcome=_moments(store),
                   provider_counts=counts, cost_usd=cost, database_integrity=True,
                   produced_units=store.scalar("SELECT COALESCE(SUM(produced_units),0) FROM production_batches"),
                   action_counts=dict(store.query_tuples("SELECT action_type,COUNT(*) FROM action_proposals GROUP BY action_type")),
                   terminal_state_sha256=final["sha256"])
    except Exception as exc:
        # Retain the assigned failed attempt; never replace it or count it as zero.
        row.update(execution_status="failed", tick=store.tick if store else None,
                   error_type=type(exc).__name__)
        # Detailed diagnostics remain in the private local attempt directory.
        (directory / "traceback.txt").write_text(traceback.format_exc(), encoding="utf-8")
    finally:
        if world:
            world.close()
        elif store:
            store.close()
    row.update(wall_seconds=time.monotonic() - start, per_day_wall_seconds=durations,
               rss_per_day_bytes=rss, source_bytes=source.stat().st_size,
               source_sha256=file_sha256(source))
    publish_json(directory / "receipt.json", row)
    return row


def summarize(rows: list[dict], *, seeds: tuple[int, ...] = SEEDS, days: int = DAYS) -> dict:
    by_key = {(r["seed"], r["arm"]): r for r in rows}
    expected = {(seed, arm) for seed in seeds for arm in ARMS}
    if len(by_key) != len(rows) or set(by_key) != expected:
        raise ValueError("pilot must report every assigned world exactly once")
    means: dict[str, list[float | None]] = {arm: [] for arm in ARMS}
    differences = []
    exclusions = []
    older_values: dict[str, list[float | None]] = {arm: [] for arm in ARMS}
    older_exclusions = []
    different_action_counts = []
    for seed in seeds:
        a, b = (by_key[(seed, arm)] for arm in ARMS)
        values = [r.get("outcome", {}).get("25_54", {}).get("fraction") for r in (a, b)]
        matched = (all(r["execution_status"] == "completed" and r.get("tick") == days
                       and r.get("database_integrity") is True and r.get("cost_usd") == 0
                       and set(r.get("provider_counts", {})) <= {"scripted"} for r in (a, b))
                   and a.get("genesis_sha256") and a.get("genesis_sha256") == b.get("genesis_sha256"))
        if not matched or any(v is None for v in values):
            exclusions.append(seed)
            values = [None, None]
        means[ARMS[0]].append(values[0])
        means[ARMS[1]].append(values[1])
        differences.append(values[1] - values[0] if values[0] is not None and values[1] is not None else None)
        older = [r.get("outcome", {}).get("55_64", {}).get("fraction") for r in (a, b)]
        if not matched or any(v is None for v in older):
            older_exclusions.append(seed)
            older = [None, None]
        for arm, value in zip(ARMS, older):
            older_values[arm].append(value)
        if matched and "action_counts" in a and "action_counts" in b and a["action_counts"] != b["action_counts"]:
            different_action_counts.append(seed)
    completed = [r for r in rows if r["execution_status"] == "completed"]
    daytimes = [t for r in rows for t in r["per_day_wall_seconds"]]
    samples = [x for r in rows for x in r["rss_per_day_bytes"]]
    return {"pilot_only": True, "assigned_worlds": len(rows), "completed_worlds": len(completed),
            "excluded_primary_pairs": exclusions,
            "primary_values": means, "paired_differences": differences,
            "older_exploratory_values": older_values, "excluded_older_pairs": older_exclusions,
            "pairs_with_different_action_counts": different_action_counts,
            "mean_sizing": {arm: pilot_sample_size(v, lower=0, upper=1, half_width=.05) for arm, v in means.items()},
            "paired_sizing": pilot_sample_size(differences, lower=-1, upper=1, half_width=.05, detectable_difference=.1),
            "median_recorded_day_seconds": statistics.median(daytimes) if daytimes else None,
            "sampled_parent_rss_max_bytes": max(samples) if samples else None,
            "closed_source_bytes": sum(r["source_bytes"] for r in rows),
            "scripted_calls_completed_worlds": sum(r["provider_counts"].get("scripted", 0) for r in completed),
            "produced_units_completed_worlds": sum(r["produced_units"] for r in completed),
            "limitations": ["Small synthetic pilot; no multi-decade, scale, replay, empirical-fit or live-model claim.",
                            "RSS samples are process-only at daily boundaries, not a system peak."]}


def run(output: Path, preset: str = "short") -> dict:
    seeds, days = PRESETS[preset]
    output.mkdir(parents=True, exist_ok=False)
    base = load_config(PROFILE)
    publish_json(output / "plan.json", {"contract": "w9-variance-pilot-v1", "code": code_identity(),
        "base_config_sha256": digest_json(base), "preset": preset, "seeds": seeds, "arms": ARMS, "days": days,
        "treatment_unit": "independent world seed pair", "primary": "civilian modeled employed share ages 25–54",
        "exploratory": "ages 55–64", "half_width": .05, "detectable_difference": .1})
    rows = [_case(base, output / f"{seed}-{arm}", seed, arm, days) for seed in seeds for arm in ARMS]
    summary = summarize(rows, seeds=seeds, days=days)
    publish_json(output / "summary.json", summary)
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--preset", choices=tuple(PRESETS), default="short")
    args = parser.parse_args()
    summary = run(args.output, args.preset)
    if summary["completed_worlds"] != summary["assigned_worlds"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
