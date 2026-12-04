"""Portable, SHA-256 content-addressed `.world` Arena bundles and offline verifier."""
from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
from typing import Any

from benchmarks.external_connector_acceptance import (
    CONNECTOR_GATE_IDS,
    CONNECTOR_IMPLEMENTATIONS,
    _sensitive_path,
)
from engine.store import Store
from research.export_bundle import export_bundle, validate_bundle
from world.loop import World
from world.replay_verify import verify_replay

from .scenarios import ScenarioSpec
from .scoring import canonical_scorecard_json, score_run

ARENA_BUNDLE_FORMAT = "manyworld-arena-world-v1"


class ArenaBundleError(ValueError):
    """Raised when an Arena `.world` bundle is malformed, unsafe, or tampered."""


@dataclass(frozen=True)
class ArenaVerificationResult:
    """Structured result of offline `.world` bundle verification."""

    ok: bool
    bundle_path: Path
    bundle_sha256: str
    scenario_slug: str
    authoritative_sha256: str
    research_bundle_sha256: str
    replay_verified: bool
    replay_exact: bool | None
    scorecard: dict[str, Any]
    errors: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "bundle_path": str(self.bundle_path),
            "bundle_sha256": self.bundle_sha256,
            "scenario_slug": self.scenario_slug,
            "authoritative_sha256": self.authoritative_sha256,
            "research_bundle_sha256": self.research_bundle_sha256,
            "replay_verified": self.replay_verified,
            "replay_exact": self.replay_exact,
            "scorecard": self.scorecard,
            "errors": list(self.errors),
        }


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sqlite_backup(source_db: Path, dest_db: Path) -> None:
    src = sqlite3.connect(f"file:{source_db.resolve()}?mode=ro", uri=True)
    try:
        dst = sqlite3.connect(str(dest_db))
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()


def _connector_track_metadata(connector: str) -> dict[str, str]:
    normalized = str(connector or "python").strip().lower()
    mapped = {
        "rest": "python",
        "python": "python",
        "mcp": "independent_mcp",
        "independent_mcp": "independent_mcp",
        "typescript": "typescript",
        "ts": "typescript",
        "hermes": "hermes",
        "openclaw": "openclaw",
    }.get(normalized, "python")
    return {
        "connector": mapped,
        "mw2_gate_id": CONNECTOR_GATE_IDS.get(mapped, "python_connector"),
        "mw2_implementation": CONNECTOR_IMPLEMENTATIONS.get(mapped, "agent_economy_python_client"),
    }


def export_world_bundle(
    source_db_path: str | Path,
    output_path: str | Path,
    *,
    scenario: ScenarioSpec,
    actor_id: int,
    connection_id: str,
    connector: str = "python",
    agent_label: str = "external-agent",
    connector_evidence: dict[str, Any] | None = None,
) -> tuple[Path, dict[str, Any]]:
    """Export a self-contained, SHA-256 verified `.world` replay and scorecard bundle."""
    source_db = Path(source_db_path).resolve()
    if not source_db.is_file():
        raise ArenaBundleError(f"source database does not exist: {source_db}")

    target = Path(output_path).resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=".manyworld-arena-bundle-", dir=str(target.parent)))
    try:
        bundled_db = stage / "source.db"
        _sqlite_backup(source_db, bundled_db)

        conn = sqlite3.connect(f"file:{bundled_db}?mode=ro", uri=True)
        try:
            scorecard = score_run(
                conn,
                scenario_slug=scenario.slug,
                actor_id=int(actor_id),
                connection_id=str(connection_id),
                ticks_requested=scenario.ticks,
            )
            research_root = stage / "research"
            research_root.mkdir()
            published_research = export_bundle(conn, research_root)
            research_manifest = json.loads(
                (published_research / "manifest.json").read_text(encoding="utf-8")
            )
        finally:
            conn.close()

        research_dir_name = "research-bundle"
        shutil.move(str(published_research), str(stage / research_dir_name))
        shutil.rmtree(research_root, ignore_errors=True)

        scorecard_text = canonical_scorecard_json(scorecard) + "\n"
        scorecard_path = stage / "scorecard.json"
        scorecard_path.write_text(scorecard_text, encoding="utf-8")

        safe_evidence = dict(connector_evidence or {})
        sensitive = _sensitive_path(safe_evidence)
        if sensitive is not None:
            raise ArenaBundleError(f"refusing to bundle sensitive connector field: {sensitive}")

        manifest_core: dict[str, Any] = {
            "format": ARENA_BUNDLE_FORMAT,
            "scenario_slug": scenario.slug,
            "scenario_version": scenario.version,
            "scenario_title": scenario.title,
            "scenario_sha256": scenario.scenario_sha256,
            "ticks_requested": int(scenario.ticks),
            "seed": int(scenario.seed),
            "actor_id": int(actor_id),
            "connection_id": str(connection_id),
            "agent_label": str(agent_label).strip()[:120] or "external-agent",
            "connector_track": _connector_track_metadata(connector),
            "connector_evidence": safe_evidence,
            "files": {
                "source.db": {
                    "sha256": _sha256_file(bundled_db),
                    "bytes": bundled_db.stat().st_size,
                },
                "scorecard.json": {
                    "sha256": _sha256_file(scorecard_path),
                    "bytes": scorecard_path.stat().st_size,
                },
                f"{research_dir_name}/manifest.json": {
                    "sha256": _sha256_file(stage / research_dir_name / "manifest.json"),
                    "bytes": (stage / research_dir_name / "manifest.json").stat().st_size,
                },
            },
            "research_bundle_dir": research_dir_name,
            "research_bundle_sha256": str(research_manifest["bundle_sha256"]),
            "scorecard_sha256": _sha256_text(canonical_scorecard_json(scorecard)),
            "scorecard": scorecard,
        }
        sensitive_manifest = _sensitive_path(manifest_core)
        if sensitive_manifest is not None:
            raise ArenaBundleError(f"manifest failed safety check: {sensitive_manifest}")

        bundle_sha256 = _sha256_text(_canonical_json(manifest_core))
        manifest = {**manifest_core, "bundle_sha256": bundle_sha256}
        (stage / "arena-manifest.json").write_text(_canonical_json(manifest) + "\n", encoding="utf-8")

        if target.exists():
            shutil.rmtree(target)
        os.replace(stage, target)
        return target, manifest
    finally:
        if stage.exists():
            shutil.rmtree(stage, ignore_errors=True)


def _replay_and_verify(source_db: Path, *, scenario_slug: str, actor_id: int, connection_id: str, ticks_requested: int) -> tuple[bool, dict[str, Any], list[str]]:
    errors: list[str] = []
    src_conn = sqlite3.connect(f"file:{source_db}?mode=ro", uri=True)
    try:
        row = src_conn.execute(
            "SELECT run_id, seed, tick, config_json FROM run_meta WHERE id=1"
        ).fetchone()
        if row is None:
            return False, {}, ["source.db is missing run_meta row"]
        seed = int(row[1])
        total_ticks = int(row[2])
        config = json.loads(str(row[3]))
    finally:
        src_conn.close()

    with tempfile.TemporaryDirectory(prefix="manyworld-arena-verify-") as tmp_dir:
        replay_db = Path(tmp_dir) / "replay.db"
        replay_config = deepcopy(config)
        replay_config["replay_source_path"] = str(source_db.resolve())
        replay_config["checkpoint_every"] = 0
        replay_store = Store(str(replay_db))
        replay_world = None
        try:
            replay_store.init_run_meta("arena-offline-replay", seed, replay_config)
            replay_world = World(replay_store, replay_config, replay=True)
            replay_world.initialize()

            async def _advance() -> None:
                for _ in range(total_ticks):
                    await replay_world.step()

            asyncio.run(_advance())
            replay_world.store.commit()
            reconciled, diag = getattr(replay_world.economy, "ledger").reconcile()
            if not reconciled:
                errors.append(f"replayed ledger failed reconciliation: {diag}")
        finally:
            if replay_world is not None:
                replay_world.close()
            else:
                replay_store.close()

        proof = verify_replay(source_db, replay_db, allow_compatibility_fallback=False)
        if not proof.get("exact"):
            errors.append(f"exact replay mismatch: {proof.get('differences')}")
        if int(proof.get("compatibility_fallback_count", 0)) > 0:
            errors.append("strict replay verification rejected non-zero compatibility_fallback_count")

        rep_conn = sqlite3.connect(f"file:{replay_db}?mode=ro", uri=True)
        try:
            replayed_scorecard = score_run(
                rep_conn,
                scenario_slug=scenario_slug,
                actor_id=actor_id,
                connection_id=connection_id,
                ticks_requested=ticks_requested,
            )
        finally:
            rep_conn.close()

    return (not errors), replayed_scorecard, errors


def verify_world_bundle(
    bundle_path: str | Path,
    *,
    verify_replay_execution: bool = True,
) -> ArenaVerificationResult:
    """Independently verify an exported `.world` bundle offline.

    Checks:
      1. `arena-manifest.json` integrity (`bundle_sha256`) and secret-leakage absence.
      2. SHA-256 and byte-length of `source.db`, `scorecard.json`, and `research-bundle/manifest.json`.
      3. Full Parquet table + canonical-hash verification via `research.export_bundle.validate_bundle`.
      4. Independent recomputation of the ordinal scorecard directly from `source.db`.
      5. When `verify_replay_execution=True`, independent deterministic replay of `source.db`
         proving `verify_replay(..., allow_compatibility_fallback=False)["exact"] == True`
         and identical recomputed scorecards.
    """
    root = Path(bundle_path).resolve()
    errors: list[str] = []
    manifest_path = root / "arena-manifest.json"
    if not manifest_path.is_file():
        return ArenaVerificationResult(
            ok=False,
            bundle_path=root,
            bundle_sha256="",
            scenario_slug="",
            authoritative_sha256="",
            research_bundle_sha256="",
            replay_verified=False,
            replay_exact=None,
            scorecard={},
            errors=("arena-manifest.json is missing",),
        )

    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return ArenaVerificationResult(
            ok=False,
            bundle_path=root,
            bundle_sha256="",
            scenario_slug="",
            authoritative_sha256="",
            research_bundle_sha256="",
            replay_verified=False,
            replay_exact=None,
            scorecard={},
            errors=(f"arena-manifest.json is invalid JSON: {exc}",),
        )

    if not isinstance(manifest, dict) or manifest.get("format") != ARENA_BUNDLE_FORMAT:
        errors.append("unsupported or malformed arena-manifest format")

    recorded_hash = str(manifest.get("bundle_sha256") or "")
    core = dict(manifest)
    core.pop("bundle_sha256", None)
    expected_hash = _sha256_text(_canonical_json(core))
    if recorded_hash != expected_hash:
        errors.append("arena-manifest bundle_sha256 mismatch (manifest was tampered)")

    sensitive = _sensitive_path(manifest)
    if sensitive is not None:
        errors.append(f"sensitive field leaked in arena-manifest: {sensitive}")

    raw_files = manifest.get("files")
    files: dict[str, Any] = raw_files if isinstance(raw_files, dict) else {}
    for rel_name, meta in files.items():
        file_path = (root / rel_name).resolve()
        try:
            file_path.relative_to(root)
        except ValueError:
            errors.append(f"bundle file escapes bundle directory: {rel_name}")
            continue
        if not file_path.is_file():
            errors.append(f"bundle file is missing: {rel_name}")
            continue
        if _sha256_file(file_path) != str(meta.get("sha256")):
            errors.append(f"SHA-256 mismatch for {rel_name}")
        if file_path.stat().st_size != int(meta.get("bytes", -1)):
            errors.append(f"byte length mismatch for {rel_name}")

    raw_scorecard = manifest.get("scorecard")
    scorecard_recorded: dict[str, Any] = raw_scorecard if isinstance(raw_scorecard, dict) else {}
    scorecard_path = root / "scorecard.json"
    if scorecard_path.is_file():
        try:
            scorecard_file = json.loads(scorecard_path.read_text(encoding="utf-8"))
            if scorecard_file != scorecard_recorded:
                errors.append("scorecard.json disagrees with arena-manifest scorecard")
            if _sha256_text(canonical_scorecard_json(scorecard_file)) != str(manifest.get("scorecard_sha256")):
                errors.append("scorecard_sha256 mismatch")
        except (OSError, json.JSONDecodeError) as exc:
            errors.append(f"scorecard.json is invalid JSON: {exc}")

    source_db = root / "source.db"
    research_dir = root / str(manifest.get("research_bundle_dir") or "research-bundle")
    research_sha = str(manifest.get("research_bundle_sha256") or "")
    scenario_slug = str(manifest.get("scenario_slug") or "")
    actor_id = int(manifest.get("actor_id") or 0)
    connection_id = str(manifest.get("connection_id") or "")
    ticks_requested = int(manifest.get("ticks_requested") or 0)
    recomputed_scorecard: dict[str, Any] = {}
    authoritative_sha = ""

    if source_db.is_file() and research_dir.is_dir():
        conn = sqlite3.connect(f"file:{source_db}?mode=ro", uri=True)
        try:
            try:
                validated_research = validate_bundle(research_dir, database=conn)
                if str(validated_research.get("bundle_sha256")) != research_sha:
                    errors.append("research-bundle bundle_sha256 disagrees with arena-manifest")
            except Exception as exc:
                errors.append(f"research bundle validation failed: {exc}")

            try:
                recomputed_scorecard = score_run(
                    conn,
                    scenario_slug=scenario_slug,
                    actor_id=actor_id,
                    connection_id=connection_id,
                    ticks_requested=ticks_requested,
                )
                authoritative_sha = str(recomputed_scorecard.get("authoritative_sha256", ""))
                if not recomputed_scorecard.get("reconciled"):
                    errors.append("source.db ledger failed reconciliation")
                if recomputed_scorecard != scorecard_recorded:
                    errors.append("independently recomputed scorecard disagrees with recorded scorecard")
            except Exception as exc:
                errors.append(f"scorecard recomputation failed: {exc}")
        finally:
            conn.close()
    else:
        errors.append("source.db or research-bundle directory is missing")

    replay_verified = False
    replay_exact: bool | None = None
    if verify_replay_execution and not errors and source_db.is_file():
        replay_verified = True
        ok_replay, replayed_sc, replay_errors = _replay_and_verify(
            source_db,
            scenario_slug=scenario_slug,
            actor_id=actor_id,
            connection_id=connection_id,
            ticks_requested=ticks_requested,
        )
        replay_exact = ok_replay
        errors.extend(replay_errors)
        if ok_replay:
            # `verify_replay` already proves table-by-table deterministic equality
            # (ignoring wall-clock `created_at`/`completed_at` timestamps which
            # legitimately differ in `canonical_hashes`'s `authoritative_sha256`).
            rec_det = {k: v for k, v in scorecard_recorded.items() if k != "authoritative_sha256"}
            rep_det = {k: v for k, v in replayed_sc.items() if k != "authoritative_sha256"}
            if rep_det != rec_det:
                replay_exact = False
                errors.append("replayed scorecard disagrees with recorded scorecard")

    return ArenaVerificationResult(
        ok=len(errors) == 0,
        bundle_path=root,
        bundle_sha256=recorded_hash,
        scenario_slug=scenario_slug,
        authoritative_sha256=authoritative_sha,
        research_bundle_sha256=research_sha,
        replay_verified=replay_verified,
        replay_exact=replay_exact,
        scorecard=recomputed_scorecard or scorecard_recorded,
        errors=tuple(errors),
    )
