"""CLI entrypoint for `manyworld arena` (`list`, `run`, `verify`, `leaderboard`)."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

from .bundle import verify_world_bundle
from .runner import run_arena
from .scenarios import list_scenarios
from .scoring import rank_scorecards


def _cmd_list(args: argparse.Namespace) -> int:
    specs = list_scenarios()
    if args.json:
        payload = [
            {
                "slug": s.slug,
                "version": s.version,
                "title": s.title,
                "ticks": s.ticks,
                "seed": s.seed,
                "scenario_sha256": s.scenario_sha256,
                "description": s.description,
            }
            for s in specs
        ]
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0
    for s in specs:
        print(f"{s.slug:24s}  {s.ticks:3d} ticks  {s.title}")
        if s.description:
            print(f"  {s.description}")
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    output = args.output
    if output is None and not args.no_bundle:
        output = Path.cwd() / f"{args.scenario}.world"
    result = run_arena(
        args.scenario,
        agent=args.agent,
        transport=args.transport,
        ticks=args.ticks,
        seed=args.seed,
        output_bundle=output,
        verify=bool(args.verify),
        overwrite=bool(args.overwrite),
        turn_timeout_seconds=float(args.turn_timeout),
        agent_label=args.label,
    )
    payload = {
        "scenario": result.scenario.slug,
        "agent_label": result.agent_label,
        "connector": result.connector,
        "actor_id": result.actor_id,
        "bundle_path": str(result.bundle_path) if result.bundle_path else None,
        "bundle_sha256": result.bundle_sha256,
        "scorecard": result.scorecard,
        "verification": result.verification.to_dict() if result.verification else None,
    }
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        sc = result.scorecard
        univ = sc["universal"]
        print(
            f"[manyworld arena] {sc['scenario_slug']} | agent={result.agent_label} "
            f"| score={sc['score_points']}/1000 (grade {sc['grade']}) "
            f"| net_worth={univ['final_net_worth_cents']}c "
            f"| attendance={univ['turns_attended']}/{univ['turns_total']}"
        )
        if result.bundle_path:
            sha_short = str(result.bundle_sha256 or "")[:16]
            print(f"  bundle: {result.bundle_path} (sha256={sha_short}...)")
        if result.verification:
            status = "VERIFIED" if result.verification.ok else "FAILED"
            print(f"  offline verify: {status} (replay_exact={result.verification.replay_exact})")
    if result.verification is not None and not result.verification.ok:
        return 1
    return 0


def _cmd_verify(args: argparse.Namespace) -> int:
    result = verify_world_bundle(
        args.bundle,
        verify_replay_execution=not bool(args.skip_replay),
        require_official_standard=bool(args.official),
    )
    if args.json:
        print(json.dumps(result.to_dict(), indent=2, sort_keys=True))
    else:
        status = "VERIFIED" if result.ok else "FAILED"
        sc = result.scorecard
        print(
            f"[manyworld arena verify] {status} | scenario={result.scenario_slug} "
            f"| score={sc.get('score_points', '?')}/1000 (grade {sc.get('grade', '?')}) "
            f"| replay_exact={result.replay_exact}"
        )
        for err in result.errors:
            print(f"  ERROR: {err}", file=sys.stderr)
    return 0 if result.ok else 1


def _discover_bundles(paths: list[str]) -> list[Path]:
    found: list[Path] = []
    for raw in paths:
        p = Path(raw).resolve()
        if (p / "arena-manifest.json").is_file():
            found.append(p)
        elif p.is_dir():
            for child in sorted(p.iterdir()):
                if child.is_dir() and (child / "arena-manifest.json").is_file():
                    found.append(child)
    return found


def _cmd_leaderboard(args: argparse.Namespace) -> int:
    bundles = _discover_bundles(args.paths)
    entries: list[dict[str, Any]] = []
    for bundle in bundles:
        if args.verify or args.official:
            ver = verify_world_bundle(
                bundle,
                verify_replay_execution=not bool(args.skip_replay),
                require_official_standard=bool(args.official),
            )
            if not ver.ok:
                continue
            entries.append(
                {
                    "agent_label": ver.agent_label or bundle.name,
                    "bundle_sha256": ver.bundle_sha256,
                    "scorecard": ver.scorecard,
                }
            )
            continue
        try:
            manifest = json.loads((bundle / "arena-manifest.json").read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        if not isinstance(manifest, dict):
            continue
        entries.append(
            {
                "agent_label": manifest.get("agent_label", bundle.name),
                "bundle_sha256": manifest.get("bundle_sha256", ""),
                "scorecard": manifest.get("scorecard", {}),
            }
        )
    ranked = rank_scorecards(entries)
    if args.json:
        print(json.dumps(ranked, indent=2, sort_keys=True))
        return 0
    if not ranked:
        print("No Arena `.world` bundles found.")
        return 0
    for row in ranked:
        print(
            f"#{row['rank']}  {row['agent_label']:24s}  {row['scenario_slug']:22s}  "
            f"score={row['score_points']:4d} ({row['grade']})  "
            f"net_worth={row['final_net_worth_cents']}c"
        )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="manyworld", description="Manyworld CLI and Arena benchmark league")
    sub = parser.add_subparsers(dest="command", required=True)

    arena_parser = sub.add_parser("arena", help="Run, verify, and rank Manyworld Arena benchmarks")
    arena_sub = arena_parser.add_subparsers(dest="arena_command", required=True)

    p_list = arena_sub.add_parser("list", help="List standardized Arena benchmark scenarios")
    p_list.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    p_list.set_defaults(func=_cmd_list)

    p_run = arena_sub.add_parser("run", help="Run one external agent against an Arena benchmark scenario")
    p_run.add_argument("--scenario", required=True, help="Scenario slug (e.g. bank-run-30d) or YAML path")
    p_run.add_argument(
        "--agent",
        default="builtin:conservative",
        help="Agent command (e.g. 'python clients/examples/python_basic_agent.py') or 'builtin:<policy>'",
    )
    p_run.add_argument("--transport", choices=("rest", "mcp"), default="rest", help="Gateway transport")
    p_run.add_argument("--ticks", type=int, default=None, help="Optional tick override")
    p_run.add_argument("--seed", type=int, default=None, help="Optional RNG seed override")
    p_run.add_argument("--output", type=Path, default=None, help="Destination `.world` bundle directory")
    p_run.add_argument("--overwrite", action="store_true", help="Replace an existing Arena `.world` bundle at --output")
    p_run.add_argument("--no-bundle", action="store_true", help="Skip `.world` bundle export")
    p_run.add_argument("--verify", action="store_true", help="Run offline exact-replay verification after export")
    p_run.add_argument("--turn-timeout", type=float, default=20.0, help="Per-turn timeout in seconds")
    p_run.add_argument("--label", default=None, help="Display label recorded in the bundle and leaderboard")
    p_run.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    p_run.set_defaults(func=_cmd_run)

    p_verify = arena_sub.add_parser("verify", help="Independently verify a `.world` bundle offline")
    p_verify.add_argument("bundle", type=Path, help="Path to `.world` bundle directory")
    p_verify.add_argument("--skip-replay", action="store_true", help="Verify hashes & scorecard without re-running replay")
    p_verify.add_argument("--official", action="store_true", help="Require official canonical standard track seed & horizon")
    p_verify.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    p_verify.set_defaults(func=_cmd_verify)

    p_lb = arena_sub.add_parser("leaderboard", help="Rank verified `.world` bundles deterministically")
    p_lb.add_argument("paths", nargs="+", help="Bundle directories or folders containing `.world` bundles")
    p_lb.add_argument("--verify", action="store_true", help="Verify each bundle before ranking")
    p_lb.add_argument("--skip-replay", action="store_true", help="Skip full replay when --verify is set")
    p_lb.add_argument("--official", action="store_true", help="Only rank official canonical standard track runs")
    p_lb.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    p_lb.set_defaults(func=_cmd_leaderboard)

    return parser


def main(argv: list[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    # Allow `python -m arena run ...` shorthand without repeating `arena`.
    if raw and raw[0] in {"list", "run", "verify", "leaderboard"}:
        raw = ["arena", *raw]
    parser = build_parser()
    args = parser.parse_args(raw)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
