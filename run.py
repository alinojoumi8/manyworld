"""Manyworld entrypoint.

  python run.py --preflight-live --serve --approve-live-inference  # default evolving live dashboard
  python run.py --config runs/evolving-live.yaml --ticks 10 --preflight-live --approve-live-inference
  python run.py --config runs/base.yaml --ticks 30      # explicit provider-free mechanics profile
  python run.py --config runs/production.yaml --preflight       # validate real-provider config
  python run.py --config runs/production.yaml --preflight-live  # authenticate + confirm models
  python run.py --config runs/base.yaml --resume RUNID  # resume an existing run db
  python run.py --config runs/base.yaml --replay RUNID  # exact replay from stored LLM calls
  python run.py --config runs/base.yaml --fork RUNID@TICK   # what-if branch from a checkpoint
  python run.py --report RUNID                          # generate report for a stored run
  python run.py --experiment runs/experiments/x.yaml    # multi-seed experiment + comparison report
  python run.py --acceptance-report RUNID               # evaluate persisted production evidence
  python run.py --oracle-calibration-report MANIFEST    # curated Oracle campaign evidence
  python run.py --release-evidence-report MANIFEST --output reports/out/release-v1
  python run.py --config runs/oracle/v4-seed-7331-control.yaml --oracle-campaign-run --approve-live-inference
  python run.py --config runs/acceptance/production.yaml --acceptance-run  # paid; approval required

One process: FastAPI serves the static dashboard and drives the world loop.
"""
from __future__ import annotations

import argparse
import asyncio
import ipaddress
import json
import logging
import math
import re
import sys
from pathlib import Path
from dotenv import load_dotenv

from engine.store import Store
from llm.completion_guard import CompletionGuard
from world.bootstrap import (
    DATA_DIR as _DEFAULT_DATA_DIR,
    LIVE_ENTREPRENEURSHIP_DEFAULTS,
    LIVE_NUMERIC_GROUNDING_DEFAULTS,
    LLM_OUTPUT_BUDGET_KEYS,
    REPLAY_EXTERNAL_SOURCE_TABLES,
    REPLAY_INPUT_TABLES,
    RUN_ID_PATTERN,
    _adopt_resume_local_citizenship,
    _close_run,
    _contained_run_database as _bootstrap_contained_run_database,
    _hydrate_resumed_world,
    _recorded_acceptance_side_effects,
    _recorded_replay_inputs,
    _restore_replay_inputs,
    _tighten_resume_operational_limits,
    activate_entrepreneurship_for_run,
    activate_llm_output_budgets_for_run,
    activate_numeric_grounding_for_run,
    activate_supply_recovery_for_run,
    fork_run as _bootstrap_fork_run,
    headless,
    open_run as _bootstrap_open_run,
    provider_preflight as _bootstrap_provider_preflight,
    replay_headless as _bootstrap_replay_headless,
    require_live_inference_approval,
    validate_open_oracle_campaign_source,
)
from world.loop import World, new_run_id
from observability import configure_logging, get_logger, log_event as operational_log
from run_config import load_config

DATA_DIR = _DEFAULT_DATA_DIR
DEFAULT_CONFIG = "runs/evolving-live.yaml"
logger = get_logger("cli")


def _contained_run_database(value: str, data_dir: Path | None = None, *,
                            accept_explicit_path: bool = False) -> Path:
    return _bootstrap_contained_run_database(
        value, DATA_DIR if data_dir is None else data_dir,
        accept_explicit_path=accept_explicit_path,
    )


async def provider_preflight(config: dict, *, live: bool = False) -> dict:
    return await _bootstrap_provider_preflight(config, live=live, data_dir=DATA_DIR)


async def replay_headless(world: World, target_tick: int) -> None:
    await _bootstrap_replay_headless(
        world,
        target_tick,
        recorded_side_effects_fn=_recorded_acceptance_side_effects,
    )


def open_run(config: dict, resume: str | None, replay: str | None, *,
             data_dir: Path | None = None,
             replay_source_dir: Path | None = None,
             new_run_id_override: str | None = None,
             activate_entrepreneurship: bool = False,
             activate_numeric_grounding: bool = False,
             allow_compatibility_fallback: bool = False,
             extra_packs=(),
             completion_guard: CompletionGuard | None = None) -> tuple[Store, World, str]:
    return _bootstrap_open_run(
        config,
        resume,
        replay,
        data_dir=DATA_DIR if data_dir is None else data_dir,
        replay_source_dir=replay_source_dir,
        new_run_id_override=new_run_id_override,
        activate_entrepreneurship=activate_entrepreneurship,
        activate_numeric_grounding=activate_numeric_grounding,
        allow_compatibility_fallback=allow_compatibility_fallback,
        extra_packs=extra_packs,
        completion_guard=completion_guard,
    )


def fork_run(spec: str, data_dir: Path | None = None, *, upgrade_semantics: int | None = None) -> str:
    return _bootstrap_fork_run(
        spec,
        data_dir=DATA_DIR if data_dir is None else data_dir,
        upgrade_semantics=upgrade_semantics,
    )


def _validate_oracle_cli_exclusivity(args, parser: argparse.ArgumentParser) -> None:
    """Reject ambiguous Oracle evidence commands before any side effect."""
    primary = {
        "--refresh-datasets": args.refresh_datasets,
        "--verify-datasets": args.verify_datasets,
        "--counterfactual": args.counterfactual,
        "--experiment": args.experiment,
        "--report": args.report,
        "--export-static": args.export_static,
        "--acceptance-report": args.acceptance_report,
        "--release-evidence-report": args.release_evidence_report,
        "--supply-recovery-report": args.supply_recovery_report,
        "--acceptance-run": args.acceptance_run,
        "--replay": args.replay,
        "--fork": args.fork,
        "--serve": args.serve,
        "--preflight": args.preflight,
        "--preflight-live": args.preflight_live,
    }
    modifiers = {
        "--output": args.output,
        "--refresh-dataset-key": args.refresh_dataset_key,
        "--experiment-evidence": args.experiment_evidence,
        "--phenomena-evidence": args.phenomena_evidence,
        "--scenario-ticks": args.scenario_ticks,
        "--upgrade-semantics": args.upgrade_semantics,
        "--activate-entrepreneurship": args.activate_entrepreneurship,
        "--activate-numeric-grounding": args.activate_numeric_grounding,
    }
    if args.oracle_campaign_run:
        incompatible = [name for name, value in {
            "--oracle-calibration-report": args.oracle_calibration_report,
            **primary, **modifiers,
        }.items() if value]
        if incompatible:
            parser.error(
                "--oracle-campaign-run is mutually exclusive with "
                + ", ".join(incompatible))
    if args.oracle_calibration_report:
        incompatible = [name for name, value in {
            "--oracle-campaign-run": args.oracle_campaign_run,
            "--resume": args.resume,
            "--ticks": args.ticks,
            **primary, **modifiers,
        }.items() if value]
        if incompatible:
            parser.error(
                "--oracle-calibration-report is mutually exclusive with "
                + ", ".join(incompatible))


def _validate_release_evidence_cli_exclusivity(
    args, parser: argparse.ArgumentParser
) -> None:
    """Keep offline evidence rendering separate from every runtime boundary."""
    if not args.release_evidence_report:
        return
    if not args.output:
        parser.error("--release-evidence-report requires --output")
    incompatible = [
        name
        for name, active in {
            "--ticks": args.ticks is not None,
            "--resume": bool(args.resume),
            "--activate-entrepreneurship": args.activate_entrepreneurship,
            "--activate-numeric-grounding": args.activate_numeric_grounding,
            "--activate-supply-recovery": args.activate_supply_recovery,
            "--supply-recovery-target-headcount": (
                args.supply_recovery_target_headcount is not None
            ),
            "--activate-llm-output-budgets": args.activate_llm_output_budgets,
            "--replay": bool(args.replay),
            "--fork": bool(args.fork),
            "--upgrade-semantics": args.upgrade_semantics is not None,
            "--report": bool(args.report),
            "--export-static": bool(args.export_static),
            "--experiment": bool(args.experiment),
            "--counterfactual": bool(args.counterfactual),
            "--scenario-ticks": args.scenario_ticks is not None,
            "--refresh-datasets": bool(args.refresh_datasets),
            "--refresh-dataset-key": bool(args.refresh_dataset_key),
            "--verify-datasets": bool(args.verify_datasets),
            "--acceptance-report": bool(args.acceptance_report),
            "--oracle-calibration-report": bool(args.oracle_calibration_report),
            "--oracle-campaign-run": args.oracle_campaign_run,
            "--acceptance-run": args.acceptance_run,
            "--approve-live-inference": args.approve_live_inference,
            "--experiment-evidence": bool(args.experiment_evidence),
            "--phenomena-evidence": bool(args.phenomena_evidence),
            "--serve": args.serve,
            "--preflight": args.preflight,
            "--preflight-live": args.preflight_live,
        }.items()
        if active
    ]
    if incompatible:
        parser.error(
            "--release-evidence-report is mutually exclusive with "
            + ", ".join(incompatible)
        )


def _validate_supply_recovery_report_cli(
        args, parser: argparse.ArgumentParser) -> None:
    """Keep a persisted-evidence receipt command free of ignored run modifiers."""
    if not args.supply_recovery_report:
        return
    allowed_destinations = {"supply_recovery_report", "output"}
    incompatible = [
        "--" + destination.replace("_", "-")
        for destination, value in vars(args).items()
        if destination not in allowed_destinations
        and value != parser.get_default(destination)
    ]
    if incompatible:
        parser.error(
            "--supply-recovery-report only accepts --output; incompatible options: "
            + ", ".join(incompatible))


def _initialize_claimed_oracle_genesis(
        config: dict, campaign_claim: dict, *, data_dir: Path) -> Path:
    """Build genesis in a unique directory, then publish it without clobbering."""
    import shutil
    import tempfile
    from reports.oracle_campaign import (
        finalize_sqlite_artifact,
        publish_claimed_oracle_genesis,
        recover_claimed_oracle_genesis,
        validate_claimed_oracle_genesis,
    )

    recovered = recover_claimed_oracle_genesis(
        campaign_claim, config, data_dir=data_dir)
    if recovered is not None:
        return recovered
    pending_root = data_dir.resolve() / "oracle-pending"
    pending_root.mkdir(parents=True, exist_ok=True)
    staging_dir = Path(tempfile.mkdtemp(
        prefix=f".{campaign_claim['run_id']}-", dir=pending_root)).resolve()
    staged_path = staging_dir / f"{campaign_claim['run_id']}.db"
    try:
        pending_store, pending_world, _ = open_run(
            config, None, None, data_dir=staging_dir,
            new_run_id_override=str(campaign_claim["run_id"]))
        _close_run(pending_world, pending_store)
        finalize_sqlite_artifact(staged_path)
        validate_claimed_oracle_genesis(
            staged_path, campaign_claim, config)
        return publish_claimed_oracle_genesis(
            staged_path, campaign_claim, config, data_dir=data_dir)
    finally:
        shutil.rmtree(staging_dir, ignore_errors=True)


def _execute_oracle_campaign_run(config: dict, args) -> None:
    """Execute the sole CLI path that may construct live campaign receipts."""
    from reports.oracle_campaign import (
        finalize_sqlite_artifact,
        load_existing_oracle_source_receipt,
        mark_oracle_campaign_initialized,
        oracle_campaign_execution_lock,
        prepare_oracle_campaign_run,
        recover_claimed_oracle_genesis,
        write_oracle_source_receipt,
        write_replay_execution_receipt,
    )

    require_live_inference_approval(
        config, approved=args.approve_live_inference)
    campaign_claim = prepare_oracle_campaign_run(
        config, args.config, data_dir=DATA_DIR,
        resume_run_id=args.resume)
    with oracle_campaign_execution_lock(campaign_claim, data_dir=DATA_DIR):
        if campaign_claim.get("create_pending_database"):
            _initialize_claimed_oracle_genesis(
                config, campaign_claim, data_dir=DATA_DIR)
        else:
            recover_claimed_oracle_genesis(
                campaign_claim, config, data_dir=DATA_DIR)
        out_dir = str(config.get("report_dir", "reports/out"))
        existing_receipt = load_existing_oracle_source_receipt(
            campaign_claim=campaign_claim, profile_path=args.config,
            out_dir=out_dir, data_dir=DATA_DIR)
        if existing_receipt is not None:
            replay_evidence = existing_receipt.get("run", {}).get("replay", {})
            print(json.dumps({
                "run_id": campaign_claim["run_id"],
                "replay_run_id": replay_evidence.get("replay_run_id"),
                "report": None,
                "source_receipt": existing_receipt["artifact"],
                "replay_execution_receipt": existing_receipt[
                    "manifest_entry"]["replay_execution_receipt"],
                "manifest_entry": existing_receipt["manifest_entry"],
                "passed": True,
                "reused": True,
            }, indent=2))
            return
        store, world, run_id = open_run(
            config, str(campaign_claim["run_id"]), None, data_dir=DATA_DIR)
        try:
            mark_oracle_campaign_initialized(campaign_claim, store.path)
            validate_open_oracle_campaign_source(store, config, args.config)
        except BaseException:
            _close_run(world, store)
            raise

        operational_log(
            logger, logging.INFO, "run.opened", run_id=run_id,
            tick=store.tick, seed=store.get_meta()["seed"], replay=False,
            resumed=bool(args.resume))
        print(f"[agent-economy] run {run_id} @ tick {store.tick} "
              f"(seed {store.get_meta()['seed']}, live)")

        from reports.acceptance import execute_acceptance_run
        from reports.generate import generate_report_async
        target_tick = args.ticks or int(config["acceptance"]["min_ticks"])
        source_path = Path(store.path).resolve()
        report_path = None

        async def execute_and_report_campaign_source() -> str:
            await execute_acceptance_run(world, target_tick=target_tick)
            return await generate_report_async(
                store, world,
                out_dir=str(config.get("report_dir", "reports/out")))

        try:
            if store.tick < target_tick:
                report_path = asyncio.run(execute_and_report_campaign_source())
            elif store.tick > target_tick:
                raise RuntimeError(
                    "Oracle campaign source advanced beyond its fixed horizon")
        finally:
            _close_run(world, store)
        finalize_sqlite_artifact(source_path)

        replay_store, replay_world, replay_run_id = open_run(
            config, None, run_id, data_dir=DATA_DIR)
        replay_path = Path(replay_store.path).resolve()
        replay_tracker = None
        try:
            asyncio.run(replay_headless(replay_world, target_tick))
            replay_tracker = replay_world.gateway.replay_execution_stats()
        finally:
            _close_run(replay_world, replay_store)
        finalize_sqlite_artifact(replay_path)

        replay_execution = write_replay_execution_receipt(
            source_path, replay_path, args.config,
            replay_tracker=replay_tracker, campaign_claim=campaign_claim,
            out_dir=out_dir)
        receipt = write_oracle_source_receipt(
            source_path, replay_path, args.config,
            replay_execution_receipt=replay_execution["artifact"],
            campaign_claim=campaign_claim, out_dir=out_dir)
        print(json.dumps({
            "run_id": run_id,
            "replay_run_id": replay_run_id,
            "report": report_path,
            "source_receipt": receipt["artifact"],
            "replay_execution_receipt": replay_execution["artifact"],
            "manifest_entry": receipt["manifest_entry"],
            "passed": receipt["passed"],
        }, indent=2))
        if not receipt["passed"]:
            raise SystemExit(5)


def main() -> None:
    load_dotenv()
    read_only_report_flags = (
        "--supply-recovery-report",
        "--release-evidence-report",
    )
    read_only_report = any(
        argument == flag or argument.startswith(f"{flag}=")
        for argument in sys.argv[1:]
        for flag in read_only_report_flags
    )
    if not read_only_report:
        configure_logging()
    ap = argparse.ArgumentParser(description="Manyworld")
    ap.add_argument("--config", default=DEFAULT_CONFIG,
                    help="world config (default: evolving live-agent desktop profile)")
    ap.add_argument("--storage-policy", type=Path,
                    help="operational storage policy YAML; also applies on resume")
    ap.add_argument("--ticks", type=int, default=None,
                    help="run N ticks; with --serve, set a hard N-tick session boundary")
    ap.add_argument("--resume", default=None, help="resume run id")
    ap.add_argument(
        "--activate-entrepreneurship",
        action="store_true",
        help=(
            "only with --resume: enable bounded startup entry from the next "
            "untouched decision boundary"
        ),
    )
    ap.add_argument(
        "--activate-numeric-grounding",
        action="store_true",
        help=(
            "only with --resume: ground model-authored numeric claims from "
            "the next untouched decision boundary"
        ),
    )
    ap.add_argument(
        "--activate-supply-recovery",
        action="store_true",
        help=(
            "only with --resume/--fork: activate inventory-aware shopping and "
            "workforce recovery after the current partial tick"
        ),
    )
    ap.add_argument(
        "--supply-recovery-target-headcount",
        type=int,
        default=None,
        help=(
            "with --activate-supply-recovery: forward-only recovery headcount "
            "per firm (default: persisted workforce_recovery_target_headcount, "
            "else 80). Never aliases genesis firms.target_headcount."
        ),
    )
    ap.add_argument(
        "--activate-llm-output-budgets",
        action="store_true",
        help=(
            "only with --resume/--fork: persist the configured memory, "
            "reporter, newsroom, and conversation output budgets at the next tick"
        ),
    )
    ap.add_argument("--replay", default=None, help="replay run id from stored LLM responses")
    ap.add_argument(
        "--allow-fuzzy-replay",
        action="store_true",
        help=(
            "only with --replay: opt into semantic (tick, agent, role, purpose) "
            "compatibility fallback when exact cache keys differ across prompt edits"
        ),
    )
    ap.add_argument(
        "--replay-source-dir",
        type=Path,
        default=None,
        help=(
            "only with --replay: read the source database from this distinct "
            "directory while writing replay artifacts under data/runs"
        ),
    )
    ap.add_argument("--fork", default=None,
                    help="fork a what-if branch: checkpoint .db path or RUNID@TICK")
    ap.add_argument("--upgrade-semantics", type=int, default=None,
                    help="only with --fork: explicitly upgrade the child engine semantics")
    ap.add_argument("--report", default=None, help="generate end-of-run report for run id and exit")
    ap.add_argument("--export-static", default=None,
                    help="export a self-contained replay from a run id or database path")
    ap.add_argument("--output", default=None, help="output path for export commands")
    ap.add_argument("--experiment", default=None,
                    help="run a multi-seed experiment from a spec yaml (P1 R14) and exit")
    ap.add_argument("--counterfactual", default=None,
                    help="run a validated paired-seed scenario pack and exit")
    ap.add_argument("--seeds", type=int, default=20,
                    help="paired seed count for --counterfactual (default: 20)")
    ap.add_argument("--scenario-ticks", type=int, default=None,
                    help="override a scenario pack's horizon")
    ap.add_argument("--refresh-datasets", default=None,
                    help="explicitly refresh and repin a dataset manifest (networked)")
    ap.add_argument("--refresh-dataset-key", action="append", default=None,
                    help="with --refresh-datasets, refresh only this dataset key (repeatable)")
    ap.add_argument("--verify-datasets", default=None,
                    help="verify pinned checksums and vintages without network access")
    ap.add_argument("--acceptance-report", default=None,
                    help="evaluate a run id or .db path and write JSON/Markdown acceptance evidence")
    ap.add_argument("--supply-recovery-report", default=None,
                    help="evaluate a supply-recovery run id or .db path from persisted evidence")
    ap.add_argument("--oracle-calibration-report", default=None,
                    help="evaluate an explicit Oracle campaign manifest and write receipts")
    ap.add_argument(
        "--release-evidence-report",
        default=None,
        help="offline validation of a content-addressed release manifest",
    )
    ap.add_argument("--oracle-campaign-run", action="store_true",
                    help="run one predeclared live-Oracle campaign arm and exact replay")
    ap.add_argument("--acceptance-run", action="store_true",
                    help="execute the configured acceptance horizon and scheduled Oracle checks")
    ap.add_argument("--approve-live-inference", "--approve-live-spend",
                    dest="approve_live_inference", action="store_true",
                    help="explicitly authorize real-provider inference")
    ap.add_argument("--experiment-evidence", default=None,
                    help="experiment JSON to attach to an acceptance receipt")
    ap.add_argument("--phenomena-evidence", default=None,
                    help="reviewed phenomena YAML to attach to an acceptance receipt")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument(
        "--allow-unauthenticated-non-loopback",
        action="store_true",
        help="explicitly allow binding the unauthenticated local server to a non-loopback host",
    )
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--serve", action="store_true", help="serve dashboard even with --ticks")
    ap.add_argument("--preflight", action="store_true",
                    help="validate provider routes and required environment variables, then exit")
    ap.add_argument("--preflight-live", action="store_true",
                    help="also authenticate and confirm configured models through provider /models APIs")
    from server.prepared import add_arguments, handle_cli
    add_arguments(ap)
    args = ap.parse_args()
    if handle_cli(ap, args):
        return
    if args.replay_source_dir is not None and not args.replay:
        ap.error("--replay-source-dir requires --replay")
    if args.allow_fuzzy_replay and not args.replay:
        ap.error("--allow-fuzzy-replay requires --replay")
    if args.activate_entrepreneurship and (
            not args.resume or args.replay or args.fork):
        ap.error(
            "--activate-entrepreneurship requires --resume and cannot use "
            "--replay/--fork"
        )
    if args.activate_numeric_grounding and (
            not args.resume or args.replay or args.fork):
        ap.error(
            "--activate-numeric-grounding requires --resume and cannot use "
            "--replay/--fork"
        )
    if args.activate_supply_recovery and not (args.resume or args.fork):
        ap.error("--activate-supply-recovery requires --resume or --fork")
    if args.activate_supply_recovery and args.replay:
        ap.error("--activate-supply-recovery cannot modify a replay")
    if args.activate_llm_output_budgets and not (args.resume or args.fork):
        ap.error("--activate-llm-output-budgets requires --resume or --fork")
    if args.activate_llm_output_budgets and args.replay:
        ap.error("--activate-llm-output-budgets cannot modify a replay")
    _validate_supply_recovery_report_cli(args, ap)
    _validate_oracle_cli_exclusivity(args, ap)
    _validate_release_evidence_cli_exclusivity(args, ap)
    report_modes = {
        "--acceptance-report": args.acceptance_report,
        "--supply-recovery-report": args.supply_recovery_report,
        "--oracle-calibration-report": args.oracle_calibration_report,
        "--release-evidence-report": args.release_evidence_report,
    }
    if sum(bool(value) for value in report_modes.values()) > 1:
        ap.error("report evidence commands are mutually exclusive")
    if args.acceptance_run and args.oracle_campaign_run:
        ap.error("--acceptance-run and --oracle-campaign-run are mutually exclusive")
    if args.oracle_campaign_run and args.serve:
        ap.error("--oracle-campaign-run is a finalized headless evidence command")
    if args.ticks is not None and args.ticks < 0:
        ap.error("--ticks must be zero or a positive tick count")
    if args.oracle_campaign_run and (args.fork or args.replay):
        ap.error("--oracle-campaign-run cannot use fork or replay inputs")
    mode = (
        "supply_recovery_report" if args.supply_recovery_report else
        "dataset_refresh" if args.refresh_datasets else
        "dataset_verify" if args.verify_datasets else
        "counterfactual" if args.counterfactual else
        "static_export" if args.export_static else
        "experiment" if args.experiment else
        "oracle_calibration_report" if args.oracle_calibration_report else
        "release_evidence_report" if args.release_evidence_report else
        "acceptance_report" if args.acceptance_report else
        "oracle_campaign_run" if args.oracle_campaign_run else
        "acceptance_run" if args.acceptance_run else
        "report" if args.report else
        "preflight" if (args.preflight or args.preflight_live) else
        "fork" if args.fork else
        "resume" if args.resume else
        "replay" if args.replay else
        "run"
    )
    if args.replay_source_dir is not None and mode != "replay":
        ap.error(
            "--replay-source-dir requires replay mode without competing "
            "command modes"
        )
    if args.storage_policy is not None and mode not in {"run", "resume", "fork", "replay"}:
        ap.error("--storage-policy requires run, resume, fork, or replay mode")
    # This command is a read-only persisted-evidence boundary. Dispatch it
    # before logging setup so the default invocation produces no log or SQLite
    # sidecar artifacts; explicit --output remains its only filesystem output.
    if args.supply_recovery_report:
        from reports.supply_recovery import (
            resolve_supply_recovery_db,
            write_supply_recovery_receipt,
        )
        receipt = write_supply_recovery_receipt(
            resolve_supply_recovery_db(args.supply_recovery_report),
            output=args.output,
        )
        print(json.dumps(receipt, indent=2, sort_keys=True))
        if not receipt["passed"]:
            raise SystemExit(5)
        return

    if args.release_evidence_report:
        from reports.release_evidence import write_release_evidence_package

        json_path, markdown_path = write_release_evidence_package(
            args.release_evidence_report,
            args.output,
            repo_root=Path(__file__).resolve().parent,
        )
        result = json.loads(json_path.read_text(encoding="utf-8"))
        print(json.dumps({
            "overall_status": result["overall_status"],
            "json": str(json_path),
            "markdown": str(markdown_path),
        }, indent=2))
        if result["overall_status"] != "passed":
            raise SystemExit(5)
        return

    operational_log(logger, logging.INFO, "cli.command.started", mode=mode)

    if args.refresh_datasets:
        from research.datasets import refresh_datasets
        selected = set(args.refresh_dataset_key) if args.refresh_dataset_key else None
        print(json.dumps(refresh_datasets(args.refresh_datasets, keys=selected), indent=2))
        return

    if args.verify_datasets:
        from research.datasets import verify_manifest
        print(json.dumps(verify_manifest(args.verify_datasets), indent=2))
        return

    if args.counterfactual:
        from research.scenarios import load_scenario
        pack = load_scenario(args.counterfactual)
        effective_config = pack.config()
        require_live_inference_approval(
            effective_config, approved=args.approve_live_inference)
        from research.counterfactual import run_counterfactual
        result = run_counterfactual(
            pack, seeds=args.seeds, ticks=args.scenario_ticks,
            effective_config=effective_config)
        print(json.dumps({"scenario": result["scenario"], "design": result["design"],
                          "artifacts": result["artifacts"]}, indent=2))
        return

    if args.experiment:
        from experiments.harness import load_spec, run_experiment
        spec = load_spec(args.experiment)
        require_live_inference_approval(
            spec["config"], approved=args.approve_live_inference)
        # Dispatch the exact resolved config that passed the authorization gate.
        spec.pop("overrides", None)
        run_experiment(spec)
        return

    if args.report:
        try:
            db = _contained_run_database(args.report, DATA_DIR)
        except ValueError as exc:
            ap.error(str(exc))
        if not db.exists():
            sys.exit(f"run database not found: {db}")
        store = Store(str(db))
        from reports.generate import generate_report
        print(generate_report(store))
        return

    if args.export_static:
        try:
            source = _contained_run_database(
                args.export_static, DATA_DIR, accept_explicit_path=True)
        except ValueError as exc:
            ap.error(str(exc))
        if not source.exists():
            sys.exit(f"run database not found: {source}")
        # A stored run is a scientific artifact: export from a read-only handle
        # so the exporter can neither migrate its schema nor flip journal mode.
        store = Store(str(source), read_only=True)
        from server.static_export import export_static_replay
        target = Path(args.output) if args.output else Path("static_exports") / f"{store.get_meta()['run_id']}.html"
        print(export_static_replay(store, target))
        store.close()
        return

    if args.acceptance_report:
        from reports.acceptance import resolve_run_db, write_acceptance_package
        receipt = write_acceptance_package(
            resolve_run_db(args.acceptance_report),
            experiment_json=args.experiment_evidence,
            phenomena_yaml=args.phenomena_evidence,
        )
        print(json.dumps(receipt, indent=2))
        if not receipt["passed"]:
            raise SystemExit(5)
        return

    if args.oracle_calibration_report:
        from reports.oracle_campaign import write_oracle_campaign_package
        receipt = write_oracle_campaign_package(args.oracle_calibration_report)
        print(json.dumps(receipt, indent=2))
        if not receipt["passed"]:
            raise SystemExit(5)
        return

    config = load_config(args.config)
    if args.storage_policy is not None:
        import yaml
        from engine.storage_policy import StoragePolicy
        with args.storage_policy.open(encoding="utf-8") as handle:
            raw_policy = yaml.safe_load(handle)
        policy = StoragePolicy.from_mapping(raw_policy)
        if policy is None:
            ap.error("storage policy file must contain a mapping")
        config["storage_policy"] = policy.as_dict()
    preflight_then_run = bool(
        args.preflight_live and (args.serve or args.ticks is not None))
    if args.oracle_campaign_run:
        from reports.oracle_campaign import validate_oracle_campaign_profile
        validate_oracle_campaign_profile(config, profile_path=args.config)
        campaign_horizon = int(config["acceptance"]["min_ticks"])
        if args.ticks is not None and args.ticks != campaign_horizon:
            ap.error(
                f"--oracle-campaign-run has a fixed {campaign_horizon}-tick horizon")
    operational_log(logger, logging.INFO, "config.loaded",
                    path=str(Path(args.config).resolve()), mode=mode,
                    seed=config.get("seed", 42))
    fresh_run = not args.resume and not args.fork
    if (fresh_run and not args.replay
            and bool(config.get("llm", {}).get("require_preflight_live", False))
            and not (args.preflight or args.preflight_live)):
        ap.error("this live profile requires --preflight-live before starting")
    if fresh_run and not (args.preflight or args.preflight_live or args.replay):
        require_live_inference_approval(
            config, approved=args.approve_live_inference)
    if args.preflight or args.preflight_live:
        report = asyncio.run(provider_preflight(config, live=args.preflight_live))
        print(json.dumps(report, indent=2))
        ready = report.get("ready", False)
        live_ready = report.get("live_ready", True) if args.preflight_live else True
        if not (ready and live_ready):
            operational_log(logger, logging.ERROR, "provider.preflight.failed",
                            live=args.preflight_live, ready=ready,
                            live_ready=live_ready, errors=report.get("errors", []))
            raise SystemExit(2)
        operational_log(logger, logging.INFO, "provider.preflight.completed",
                        live=args.preflight_live, ready=ready,
                        live_ready=live_ready)
        if not preflight_then_run:
            return
    if args.fork:
        args.resume = fork_run(args.fork, upgrade_semantics=args.upgrade_semantics)
    if args.oracle_campaign_run:
        _execute_oracle_campaign_run(config, args)
        return
    try:
        store, world, run_id = open_run(
            config,
            args.resume,
            args.replay,
            replay_source_dir=args.replay_source_dir,
            activate_entrepreneurship=args.activate_entrepreneurship,
            activate_numeric_grounding=args.activate_numeric_grounding,
            allow_compatibility_fallback=args.allow_fuzzy_replay,
        )
    except ValueError as exc:
        # Rejected run-id/path containment and replay-root checks are operator
        # input errors, not crashes.
        ap.error(str(exc))
    effective_config = world.config
    if args.activate_supply_recovery:
        try:
            firms_cfg = world.config.get("firms", {}) or {}
            if args.supply_recovery_target_headcount is not None:
                recovery_target = int(args.supply_recovery_target_headcount)
            elif firms_cfg.get("workforce_recovery_target_headcount") is not None:
                recovery_target = int(
                    firms_cfg["workforce_recovery_target_headcount"])
            else:
                # Genesis target_headcount is the pre-recovery staffing floor
                # (often 3). Recovery defaults to the flagship 80-worker target.
                recovery_target = 80
            recovery = activate_supply_recovery_for_run(
                world,
                target_headcount=recovery_target,
            )
        except BaseException:
            _close_run(world, store)
            raise
        print(
            "[agent-economy] supply recovery activates at tick "
            f"{recovery['activation_tick']} with target headcount "
            f"{recovery['target_headcount']}"
        )
    if args.activate_llm_output_budgets:
        try:
            output_budgets = activate_llm_output_budgets_for_run(world, config)
        except BaseException:
            _close_run(world, store)
            raise
        print(
            "[agent-economy] LLM output budgets activate at tick "
            f"{output_budgets['activation_tick']}"
        )
    if not args.replay:
        try:
            require_live_inference_approval(
                world.config, approved=args.approve_live_inference)
        except SystemExit:
            _close_run(world, store)
            raise
    operational_log(logger, logging.INFO, "run.opened",
                    run_id=run_id, tick=store.tick,
                    seed=store.get_meta()["seed"], replay=bool(args.replay),
                    resumed=bool(args.resume))
    print(f"[agent-economy] run {run_id} @ tick {store.tick} "
          f"(seed {store.get_meta()['seed']}, {'replay' if args.replay else 'live'})")

    if args.acceptance_run and not args.serve:
        from reports.acceptance import execute_acceptance_run, write_acceptance_package
        from reports.generate import generate_report_async
        target_tick = args.ticks or int(
            effective_config.get("acceptance", {}).get("min_ticks", 365))
        report_dir = str(effective_config.get("report_dir", "reports/out"))

        async def execute_and_report_acceptance() -> str:
            await execute_acceptance_run(world, target_tick=target_tick)
            return await generate_report_async(
                store, world, out_dir=report_dir)

        try:
            report_path = asyncio.run(execute_and_report_acceptance())
            receipt = write_acceptance_package(
                store.path,
                out_dir=report_dir,
                experiment_json=args.experiment_evidence,
                phenomena_yaml=args.phenomena_evidence,
            )
            print(json.dumps({"run_id": run_id, "report": report_path,
                              "acceptance": receipt["artifacts"],
                              "passed": receipt["passed"]}, indent=2))
            if not receipt["passed"]:
                raise SystemExit(5)
            return
        finally:
            _close_run(world, store)

    if args.acceptance_run and args.serve:
        world.acceptance_authorized = True
        world.acceptance_target_tick = (
            args.ticks or int(
                effective_config.get("acceptance", {}).get("min_ticks", 365)))
        world.acceptance_experiment_evidence = args.experiment_evidence
        world.acceptance_phenomena_evidence = args.phenomena_evidence

    replay_ticks = int(world.config.get("replay_source_tick", 0)) if args.replay else None
    ticks = args.ticks if args.ticks is not None else replay_ticks
    if ticks is not None and not args.serve:
        from reports.generate import ReportBoundaryError, generate_report_async

        async def execute_and_report() -> str:
            await (replay_headless(world, ticks) if args.replay else headless(world, ticks))
            try:
                return await generate_report_async(
                    store,
                    world,
                    out_dir=str(effective_config.get("report_dir", "reports/out")),
                )
            except ReportBoundaryError as exc:
                operational_log(
                    logger, logging.WARNING, "headless.report.deferred",
                    run_id=run_id, tick=store.tick, detail=str(exc))
                return ""

        try:
            path = asyncio.run(execute_and_report())
        except BaseException:
            _close_run(world, store)
            raise
        if args.replay:
            from world.replay_verify import verify_replay
            source = Path(str(world.config["replay_source_path"]))
            try:
                proof = verify_replay(
                    source, store.path,
                    allow_compatibility_fallback=args.allow_fuzzy_replay,
                )
            except BaseException:
                _close_run(world, store)
                raise
            print(json.dumps(proof, indent=2))
            if not proof["exact"]:
                operational_log(logger, logging.ERROR, "replay.verification.failed",
                                run_id=run_id, source_run_id=args.replay,
                                differences=proof.get("differences"))
                _close_run(world, store)
                raise SystemExit(3)
            operational_log(logger, logging.INFO, "replay.verification.completed",
                            run_id=run_id, source_run_id=args.replay,
                            tables=proof.get("tables"))
        gov = world.gateway.governor.status()
        if world.last_pause_reason:
            reason = world.last_pause_reason.get("reason", "unknown")
            detail = str(world.last_pause_reason.get("detail", ""))[:500]
            report_label = path or "deferred (partial tick)"
            print(f"[agent-economy] paused @ tick {store.tick} · {reason}: {detail} "
                  f"· report: {report_label}")
            operational_log(logger, logging.WARNING, "headless.run.paused",
                            run_id=run_id, tick=store.tick, reason=reason,
                            detail=detail, report_path=path)
            _close_run(world, store)
            raise SystemExit(4)
        print(f"[agent-economy] done @ tick {store.tick} · spend ${gov['total_spend_usd']:.2f} "
              f"· report: {path}")
        operational_log(logger, logging.INFO, "headless.run.completed",
                        run_id=run_id, tick=store.tick,
                        spend_usd=gov["total_spend_usd"], report_path=path)
        _close_run(world, store)
        return

    def _is_loopback_host(host: str) -> bool:
        normalized = str(host or "").strip().lower()
        if normalized == "localhost":
            return True
        try:
            return ipaddress.ip_address(normalized).is_loopback
        except ValueError:
            return False

    if not _is_loopback_host(args.host) and not args.allow_unauthenticated_non_loopback:
        _close_run(world, store)
        ap.error(
            f"refusing to bind unauthenticated local server to non-loopback host {args.host!r}; "
            "use 127.0.0.1/::1 or pass --allow-unauthenticated-non-loopback explicitly"
        )

    import uvicorn
    from server.app import create_app
    app = create_app(
        world, served_ticks=None if args.acceptance_run else ticks)
    operational_log(logger, logging.INFO, "server.starting",
                    run_id=run_id, host=args.host, port=args.port)
    startup = "acceptance orchestration starts automatically" if args.acceptance_run else "world starts paused - press Run"
    if ticks is not None and not args.acceptance_run:
        startup += f" (bounded to tick {store.tick + ticks})"
    print(f"[agent-economy] observatory: http://{args.host}:{args.port}  ({startup})")
    try:
        # Observer search is a GET projection; do not persist raw query text in access logs.
        uvicorn.run(
            app, host=args.host, port=args.port,
            log_level="warning", access_log=False)
    finally:
        _close_run(world, store)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        operational_log(logger, logging.CRITICAL, "cli.command.failed",
                        error_type=type(exc).__name__, error=str(exc))
        raise
