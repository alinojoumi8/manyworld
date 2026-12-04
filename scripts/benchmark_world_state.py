#!/usr/bin/env python3
"""Benchmark 1,000-agent tick latency & event-loop health for Phase 2B (MW-46).

Runs a deterministic, provider-free living-world profile with at least
``--agents`` living agents for ``--ticks`` ticks under ``LoopWatchdog`` and
reports mean / p50 / p95 / max tick latency plus event-loop stall count.

Example:
    .venv/bin/python scripts/benchmark_world_state.py --agents 1000 --ticks 30 --assert-p95-ms 100
"""
from __future__ import annotations

import argparse
import asyncio
import copy
import gc
import json
import math
from pathlib import Path
import statistics
import sys
import tempfile
import time
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from run import load_config, open_run  # noqa: E402
from server.loop_watchdog import LoopWatchdog  # noqa: E402


def build_benchmark_config(
    *,
    agents: int = 1000,
    firms: int = 30,
    conversation_pairs: int = 5,
    world_state_enabled: bool = True,
    batched_commits: bool = True,
    offload_writer: str | bool = "auto",
) -> dict[str, Any]:
    """Build a deterministic scripted living-world config with >= ``agents`` living agents."""
    cfg = load_config(str(REPO_ROOT / "runs" / "base.yaml"))
    cfg["engine_semantics_version"] = 5
    cfg["checkpoint_every"] = 0
    # Genesis adds ~37 institutional + health-founder staff on top of population.size.
    citizen_size = max(10, int(agents) - 35)
    cfg["population"] = {
        **(cfg.get("population") or {}),
        "baseline_citizens_core": False,
        "size": citizen_size,
    }
    cfg["firms"] = {**(cfg.get("firms") or {}), "count": int(firms)}
    cfg["information_economy"] = {"enabled": False}
    cfg["beliefs"] = {**(cfg.get("beliefs") or {}), "audit_history": False}
    cfg["budget"] = {
        **(cfg.get("budget") or {}),
        "conversation_pairs": int(conversation_pairs),
    }
    cfg["world_state"] = {
        "enabled": bool(world_state_enabled),
        "batched_commits": bool(batched_commits),
        "offload_writer": offload_writer,
    }
    return cfg


def _percentile(sorted_values: list[float], pct: float) -> float:
    if not sorted_values:
        return 0.0
    idx = max(0, min(len(sorted_values) - 1, math.ceil(pct * len(sorted_values)) - 1))
    return float(sorted_values[idx])


async def run_benchmark(
    cfg: dict[str, Any],
    *,
    ticks: int,
    stall_ms: float = 250.0,
) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="manyworld-bench-") as td:
        store, world, _ = open_run(copy.deepcopy(cfg), None, None, data_dir=Path(td))
        loop = asyncio.get_running_loop()
        watchdog = LoopWatchdog(
            loop,
            poll_s=0.05,
            stall_s=max(0.05, float(stall_ms) / 1000.0),
        )
        watchdog.start()
        await asyncio.sleep(0.06)
        gc.collect()
        tick_ms: list[float] = []
        try:
            for _ in range(int(ticks)):
                t0 = time.perf_counter()
                await world.step()
                tick_ms.append((time.perf_counter() - t0) * 1000.0)
            alive = int(store.scalar(
                "SELECT COUNT(*) FROM agents WHERE alive=1", default=0
            ))
            core = int(store.scalar(
                "SELECT COUNT(*) FROM agents WHERE alive=1 AND population_tier='core'",
                default=0,
            ))
            reconciled, diag = world.economy.ledger.reconcile()
            wd_status = watchdog.status()
        finally:
            watchdog.stop()
            world.close()
            store.close()

    ordered = sorted(tick_ms)
    return {
        "alive_agents": alive,
        "core_agents": core,
        "ticks": len(tick_ms),
        "mean_ms": round(statistics.mean(ordered), 2) if ordered else 0.0,
        "p50_ms": round(statistics.median(ordered), 2) if ordered else 0.0,
        "p95_ms": round(_percentile(ordered, 0.95), 2) if ordered else 0.0,
        "max_ms": round(max(ordered), 2) if ordered else 0.0,
        "min_ms": round(min(ordered), 2) if ordered else 0.0,
        "loop_stalls": int(wd_status["stalls"]),
        "worst_stall_s": float(wd_status["worst_stall_s"]),
        "reconciled": bool(reconciled),
        "reconcile_grand_sum_cents": int(diag.get("grand_sum_cents", 0)),
        "per_tick_ms": [round(x, 2) for x in tick_ms],
    }


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Benchmark Manyworld tick latency at scale with LoopWatchdog.",
    )
    parser.add_argument("--agents", type=int, default=1000, help="Target living agent count (default: 1000)")
    parser.add_argument("--ticks", type=int, default=30, help="Number of ticks to run (default: 30)")
    parser.add_argument("--firms", type=int, default=30, help="Number of genesis firms (default: 30)")
    parser.add_argument(
        "--assert-p95-ms",
        type=float,
        default=None,
        help="Fail with non-zero exit if p95 tick latency >= this threshold in ms.",
    )
    parser.add_argument(
        "--stall-ms",
        type=float,
        default=250.0,
        help="LoopWatchdog stall threshold in ms (default: 250.0).",
    )
    parser.add_argument(
        "--compare-baseline",
        action="store_true",
        help="Also run a baseline comparison with world_state and batched_commits disabled.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON summary.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    ws_cfg = build_benchmark_config(
        agents=args.agents,
        firms=args.firms,
        world_state_enabled=True,
        batched_commits=True,
        offload_writer="auto",
    )
    result = asyncio.run(run_benchmark(ws_cfg, ticks=args.ticks, stall_ms=args.stall_ms))
    output: dict[str, Any] = {"world_state": result}

    if args.compare_baseline:
        base_cfg = build_benchmark_config(
            agents=args.agents,
            firms=args.firms,
            world_state_enabled=False,
            batched_commits=False,
            offload_writer=False,
        )
        output["baseline"] = asyncio.run(
            run_benchmark(base_cfg, ticks=args.ticks, stall_ms=args.stall_ms)
        )

    if args.json:
        print(json.dumps(output, indent=2))
    else:
        print(
            f"world_state=ON  alive={result['alive_agents']} (core={result['core_agents']}) "
            f"ticks={result['ticks']} mean={result['mean_ms']:.1f}ms "
            f"p50={result['p50_ms']:.1f}ms p95={result['p95_ms']:.1f}ms "
            f"max={result['max_ms']:.1f}ms loop_stalls={result['loop_stalls']} "
            f"reconciled={result['reconciled']}"
        )
        if "baseline" in output:
            b = output["baseline"]
            print(
                f"world_state=OFF alive={b['alive_agents']} (core={b['core_agents']}) "
                f"ticks={b['ticks']} mean={b['mean_ms']:.1f}ms "
                f"p50={b['p50_ms']:.1f}ms p95={b['p95_ms']:.1f}ms "
                f"max={b['max_ms']:.1f}ms loop_stalls={b['loop_stalls']} "
                f"reconciled={b['reconciled']}"
            )

    failed = False
    if result["alive_agents"] < args.agents:
        print(
            f"FAIL: alive_agents={result['alive_agents']} < requested {args.agents}",
            file=sys.stderr,
        )
        failed = True
    if not result["reconciled"]:
        print("FAIL: ledger reconciliation failed after benchmark run", file=sys.stderr)
        failed = True
    if result["loop_stalls"] > 0:
        print(
            f"FAIL: detected {result['loop_stalls']} event-loop stalls "
            f"(worst={result['worst_stall_s']}s)",
            file=sys.stderr,
        )
        failed = True
    if args.assert_p95_ms is not None and result["p95_ms"] >= args.assert_p95_ms:
        print(
            f"FAIL: p95_ms={result['p95_ms']:.2f}ms >= threshold {args.assert_p95_ms:.2f}ms",
            file=sys.stderr,
        )
        failed = True
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
