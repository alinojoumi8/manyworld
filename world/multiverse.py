"""Local multiverse branch registry and non-destructive checkpoint forking.

"Git for Worlds": forks a deterministic counterfactual child SQLite run from a
committed tick boundary without mutating the parent database, applies declared
future shocks and allowlisted policy/model-route overrides, and optionally
advances the child branch for immediate side-by-side timeline diffing.
"""
from __future__ import annotations

import asyncio
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
from typing import Any, Mapping, Sequence

from engine.store import Store, load_json
from world.checkpoint_branch import open_checkpoint_branch, validate_checkpoint_interventions
from world.shocks import SHOCK_KINDS

SAFE_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
MAX_ADVANCE_TICKS = 60
MAX_INTERVENTIONS = 12
MAX_LABEL_LENGTH = 120

ALLOWED_POLICY_OVERRIDE_SECTIONS = frozenset({
    "central_bank",
    "government",
    "cognition",
    "banks",
    "firms",
    "llm",
})
_FORBIDDEN_KEY_FRAGMENTS = (
    "path",
    "dir",
    "file",
    "root",
    "url",
    "endpoint",
    "token",
    "secret",
    "api_key",
    "password",
    "credential",
    "cookie",
    "host",
    "port",
    "command",
    "exec",
)


class MultiverseError(ValueError):
    """Raised when a branch lookup or fork request is invalid."""


class MultiverseNotFoundError(MultiverseError):
    """Raised when a requested branch is absent from the active run family."""


def validate_run_id(run_id: str) -> str:
    value = str(run_id or "").strip()
    if not SAFE_RUN_ID_RE.fullmatch(value) or ".." in value:
        raise MultiverseError("run_id must be a safe identifier")
    return value


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(65536):
            digest.update(chunk)
    return digest.hexdigest()


def _is_unaliased_regular_db(path: Path, parent_dir: Path) -> bool:
    try:
        if path.suffix != ".db" or path.is_symlink():
            return False
        resolved = path.resolve()
        if resolved.parent != parent_dir.resolve() or resolved != path.absolute():
            return False
        stat = path.stat()
        return path.is_file() and stat.st_nlink == 1
    except OSError:
        return False


def _sanitize_override_value(key: str, value: Any, *, depth: int = 0) -> Any:
    if depth > 4:
        raise MultiverseError("policy_overrides nesting exceeds allowed depth")
    lower = str(key).lower()
    if any(frag in lower for frag in _FORBIDDEN_KEY_FRAGMENTS):
        raise MultiverseError(f"policy override key {key!r} is not permitted")
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        if len(value) > 200:
            raise MultiverseError(f"policy override string for {key!r} is too long")
        return value
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for sub_k, sub_v in value.items():
            sub_key = str(sub_k).strip()
            if not sub_key or len(sub_key) > 80:
                raise MultiverseError("invalid nested policy override key")
            out[sub_key] = _sanitize_override_value(sub_key, sub_v, depth=depth + 1)
        return out
    raise MultiverseError(f"unsupported policy override value type for {key!r}")


def sanitize_policy_overrides(overrides: Mapping[str, Any] | None) -> dict[str, Any]:
    if not overrides:
        return {}
    if not isinstance(overrides, Mapping):
        raise MultiverseError("policy_overrides must be an object")
    clean: dict[str, Any] = {}
    for section, value in overrides.items():
        section_name = str(section).strip()
        if section_name not in ALLOWED_POLICY_OVERRIDE_SECTIONS:
            allowed = ", ".join(sorted(ALLOWED_POLICY_OVERRIDE_SECTIONS))
            raise MultiverseError(
                f"policy override section {section_name!r} is not allowed (allowed: {allowed})"
            )
        if not isinstance(value, Mapping):
            raise MultiverseError(f"policy override section {section_name!r} must be an object")
        clean[section_name] = _sanitize_override_value(section_name, value, depth=1)
    return clean


def _deep_merge(base: dict[str, Any], patch: Mapping[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in patch.items():
        if isinstance(value, Mapping) and isinstance(merged.get(key), Mapping):
            merged[key] = _deep_merge(dict(merged[key]), value)
        else:
            merged[key] = json.loads(json.dumps(value))
    return merged


def _available_checkpoints_for_store(store: Store, meta: Mapping[str, Any]) -> list[int]:
    run_id = str(meta["run_id"])
    config = load_json(meta["config_json"], {}) or {}
    raw_dir = config.get("checkpoint_dir", "data/checkpoints")
    checkpoint_root = Path(str(raw_dir)).resolve()
    ticks: list[int] = []
    seen: set[int] = set()
    try:
        rows = store.query("SELECT tick, path FROM checkpoints ORDER BY tick ASC, id DESC")
    except sqlite3.Error:
        return []
    for row in rows:
        try:
            cp_tick = int(row["tick"])
        except (TypeError, ValueError):
            continue
        if cp_tick < 0 or cp_tick in seen:
            continue
        derived = checkpoint_root / f"{run_id}_t{cp_tick}.db"
        if str(row["path"]) == str(derived) and _is_unaliased_regular_db(derived, checkpoint_root):
            seen.add(cp_tick)
            ticks.append(cp_tick)
    return ticks


def _read_run_summary(db_path: Path, *, active_run_id: str) -> dict[str, Any] | None:
    store = None
    try:
        store = Store(str(db_path), read_only=True)
        meta = store.get_meta()
        if not meta or not meta["run_id"]:
            return None
        run_id = str(meta["run_id"])
        config = load_json(meta["config_json"], {}) or {}
        multiverse_meta = config.get("multiverse") if isinstance(config.get("multiverse"), dict) else {}
        parent_run_id = str(meta["parent_run_id"]) if meta["parent_run_id"] else None
        fork_tick = int(meta["fork_tick"]) if meta["fork_tick"] is not None else None
        default_label = "Base timeline" if parent_run_id is None else f"Fork @ Day {fork_tick}"
        label = str(multiverse_meta.get("label") or default_label).strip()[:MAX_LABEL_LENGTH]
        return {
            "run_id": run_id,
            "parent_run_id": parent_run_id,
            "fork_tick": fork_tick,
            "tick": int(meta["tick"]),
            "seed": int(meta["seed"]),
            "status": str(meta["status"] or "created"),
            "label": label,
            "interventions": list(multiverse_meta.get("interventions") or []),
            "policy_overrides": dict(multiverse_meta.get("policy_overrides") or {}),
            "created_at": str(meta["created_at"] or ""),
            "updated_at": str(meta["updated_at"] or ""),
            "is_active": run_id == active_run_id,
            "is_root": parent_run_id is None,
            "available_checkpoints": _available_checkpoints_for_store(store, meta),
            "_path": db_path,
        }
    except Exception:
        return None
    finally:
        if store is not None:
            store.close()


def _scan_family(source_store: Store) -> tuple[dict[str, dict[str, Any]], str, str]:
    active_meta = source_store.get_meta()
    active_run_id = str(active_meta["run_id"])
    source_path = Path(str(source_store.path))
    by_id: dict[str, dict[str, Any]] = {}

    if str(source_store.path) != ":memory:" and source_path.exists():
        data_dir = source_path.parent.resolve()
        for candidate in sorted(data_dir.glob("*.db")):
            if not _is_unaliased_regular_db(candidate, data_dir):
                continue
            summary = _read_run_summary(candidate, active_run_id=active_run_id)
            if summary is not None:
                by_id[summary["run_id"]] = summary

    if active_run_id not in by_id:
        config = load_json(active_meta["config_json"], {}) or {}
        multiverse_meta = config.get("multiverse") if isinstance(config.get("multiverse"), dict) else {}
        parent_run_id = str(active_meta["parent_run_id"]) if active_meta["parent_run_id"] else None
        fork_tick = int(active_meta["fork_tick"]) if active_meta["fork_tick"] is not None else None
        by_id[active_run_id] = {
            "run_id": active_run_id,
            "parent_run_id": parent_run_id,
            "fork_tick": fork_tick,
            "tick": int(active_meta["tick"]),
            "seed": int(active_meta["seed"]),
            "status": str(active_meta["status"] or "created"),
            "label": str(
                multiverse_meta.get("label")
                or ("Base timeline" if parent_run_id is None else f"Fork @ Day {fork_tick}")
            )[:MAX_LABEL_LENGTH],
            "interventions": list(multiverse_meta.get("interventions") or []),
            "policy_overrides": dict(multiverse_meta.get("policy_overrides") or {}),
            "created_at": str(active_meta["created_at"] or ""),
            "updated_at": str(active_meta["updated_at"] or ""),
            "is_active": True,
            "is_root": parent_run_id is None,
            "available_checkpoints": _available_checkpoints_for_store(source_store, active_meta),
            "_path": source_path if str(source_store.path) != ":memory:" else None,
        }

    # Walk ancestors to find the root of the active run's lineage family (cycle-safe).
    root_id = active_run_id
    visited: set[str] = {root_id}
    while True:
        parent = by_id[root_id].get("parent_run_id")
        if not parent or parent not in by_id or parent in visited:
            break
        visited.add(parent)
        root_id = parent

    # Collect every node connected as a descendant of root_id.
    children_of: dict[str, list[str]] = {}
    for rid, item in by_id.items():
        pid = item.get("parent_run_id")
        if pid:
            children_of.setdefault(pid, []).append(rid)
    family_ids: set[str] = set()
    queue = [root_id]
    while queue:
        cur = queue.pop(0)
        if cur in family_ids:
            continue
        family_ids.add(cur)
        for child in sorted(children_of.get(cur, ())):
            if child not in family_ids:
                queue.append(child)

    family = {rid: by_id[rid] for rid in family_ids if rid in by_id}
    return family, active_run_id, root_id


def list_run_family(source_store: Store) -> dict[str, Any]:
    """Return the active run's lineage family tree (safe public metadata only)."""
    family, active_run_id, root_id = _scan_family(source_store)
    branches = []
    for item in family.values():
        public_item = {k: v for k, v in item.items() if not k.startswith("_")}
        branches.append(public_item)
    branches.sort(key=lambda b: (
        0 if b["run_id"] == root_id else 1,
        b["fork_tick"] if b["fork_tick"] is not None else -1,
        b["created_at"],
        b["run_id"],
    ))
    return {
        "active_run_id": active_run_id,
        "root_run_id": root_id,
        "family_count": len(branches),
        "supported_shock_kinds": list(SHOCK_KINDS),
        "allowed_policy_sections": sorted(ALLOWED_POLICY_OVERRIDE_SECTIONS),
        "max_advance_ticks": MAX_ADVANCE_TICKS,
        "branches": branches,
    }


def resolve_family_store_path(source_store: Store, target_run_id: str) -> Path:
    """Resolve a run_id to its SQLite path ONLY if it belongs to the active lineage family."""
    clean_id = validate_run_id(target_run_id)
    family, _, _ = _scan_family(source_store)
    entry = family.get(clean_id)
    if entry is None:
        raise MultiverseNotFoundError(f"branch {clean_id!r} was not found in this run family")
    path = entry.get("_path")
    if not isinstance(path, Path) or not path.exists():
        raise MultiverseNotFoundError(f"branch database for {clean_id!r} is unavailable")
    return path


def _backup_sqlite_readonly(src_path: Path, dest_path: Path) -> None:
    """Atomically copy a live SQLite database without writing to the source file."""
    uri = f"file:{src_path.resolve()}?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=15.0)) as src_conn:
        with closing(sqlite3.connect(str(dest_path), timeout=15.0)) as dst_conn:
            src_conn.backup(dst_conn)
            dst_conn.commit()


def _resolve_fork_source_file(
    source_store: Store,
    fork_tick: int,
) -> tuple[Path, bool]:
    """Return `(source_db_path, use_sqlite_backup)` for the requested `fork_tick`."""
    raw_path = str(source_store.path)
    if raw_path == ":memory:":
        raise MultiverseError("in-memory runs cannot be forked on disk")
    live_path = Path(raw_path).resolve()
    if not live_path.is_file():
        raise MultiverseError("source run database does not exist on disk")

    meta = source_store.get_meta()
    current_tick = int(meta["tick"])
    if fork_tick < 0 or fork_tick > current_tick:
        raise MultiverseError(
            f"fork_tick must be between 0 and the current committed tick ({current_tick})"
        )
    if fork_tick == current_tick:
        if meta["active_tick"] is not None or meta["next_phase"] not in (None, "NIGHT_CLOSE"):
            raise MultiverseError(
                "run is mid-tick; pause at a committed tick boundary before forking"
            )
        return live_path, True

    run_id = str(meta["run_id"])
    config = load_json(meta["config_json"], {}) or {}
    checkpoint_root = Path(str(config.get("checkpoint_dir", "data/checkpoints"))).resolve()
    row = source_store.query_one(
        "SELECT tick, path FROM checkpoints WHERE tick=? ORDER BY id DESC LIMIT 1",
        (fork_tick,),
    )
    if row is None:
        avail = _available_checkpoints_for_store(source_store, meta)
        raise MultiverseError(
            f"no verified checkpoint recorded at tick {fork_tick}; "
            f"available historical checkpoints: {avail} (or fork at current tick {current_tick})"
        )
    derived = checkpoint_root / f"{run_id}_t{fork_tick}.db"
    if str(row["path"]) != str(derived) or not _is_unaliased_regular_db(derived, checkpoint_root):
        raise MultiverseError(f"checkpoint at tick {fork_tick} failed path containment verification")
    return derived, False


def _normalize_interventions(
    interventions: Sequence[Mapping[str, Any]] | None,
    *,
    fork_tick: int,
) -> list[dict[str, Any]]:
    if not interventions:
        return []
    if len(interventions) > MAX_INTERVENTIONS:
        raise MultiverseError(f"at most {MAX_INTERVENTIONS} interventions are allowed per fork")
    normalized: list[dict[str, Any]] = []
    for raw in interventions:
        if not isinstance(raw, Mapping):
            raise MultiverseError("each intervention must be an object")
        kind = str(raw.get("kind") or "").strip()
        if kind not in SHOCK_KINDS:
            raise MultiverseError(f"unknown shock kind {kind!r}")
        trigger_params = raw.get("trigger_params")
        if trigger_params is None:
            tick_val = raw.get("tick", fork_tick + 1)
            trigger_params = {"tick": tick_val}
        item = {
            "kind": kind,
            "trigger": "shock",
            "trigger_params": dict(trigger_params),
            "duration_ticks": int(raw.get("duration_ticks", 0)),
            "params": dict(raw.get("params") or {}),
            "label": str(raw.get("label") or kind)[:120],
        }
        normalized.append(item)
    return normalized


def _initial_state_sha256(store: Store, fallback_sha256: str) -> str:
    try:
        row = store.query_one(
            "SELECT payload_json FROM events WHERE kind='genesis_complete' ORDER BY id LIMIT 1"
        )
        if row:
            payload = load_json(row["payload_json"], {}) or {}
            if isinstance(payload, dict) and payload.get("state_hash"):
                return str(payload["state_hash"])
    except sqlite3.Error:
        pass
    return fallback_sha256


def fork_branch(
    source_store: Store,
    *,
    fork_tick: int | None = None,
    interventions: Sequence[Mapping[str, Any]] = (),
    policy_overrides: Mapping[str, Any] | None = None,
    advance_ticks: int = 0,
    label: str = "",
    run_id: str | None = None,
    source_run_id: str | None = None,
) -> dict[str, Any]:
    """Synchronously fork a counterfactual branch and optionally step it forward.

    The parent SQLite file is never modified. If `source_run_id` is supplied,
    the fork branches from that validated member of the active run family.
    """
    if isinstance(advance_ticks, bool) or not isinstance(advance_ticks, int) or advance_ticks < 0:
        raise MultiverseError("advance_ticks must be a non-negative integer")
    if advance_ticks > MAX_ADVANCE_TICKS:
        raise MultiverseError(f"advance_ticks cannot exceed {MAX_ADVANCE_TICKS}")

    clean_label = str(label or "").strip()[:MAX_LABEL_LENGTH]
    clean_overrides = sanitize_policy_overrides(policy_overrides)

    opened_source: Store | None = None
    target_source = source_store
    if source_run_id is not None:
        active_id = str(source_store.get_meta()["run_id"])
        clean_source_id = validate_run_id(source_run_id)
        if clean_source_id != active_id:
            source_path = resolve_family_store_path(source_store, clean_source_id)
            opened_source = Store(str(source_path), read_only=True)
            target_source = opened_source

    try:
        parent_meta = target_source.get_meta()
        resolved_fork_tick = int(parent_meta["tick"]) if fork_tick is None else int(fork_tick)
        src_file, use_backup = _resolve_fork_source_file(target_source, resolved_fork_tick)
        normalized_interventions = _normalize_interventions(interventions, fork_tick=resolved_fork_tick)

        data_dir = Path(str(source_store.path)).resolve().parent
        data_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        branch_id = (
            validate_run_id(run_id)
            if run_id is not None
            else f"fork-{stamp}-t{resolved_fork_tick}-{secrets.token_hex(4)}"
        )
        dest_path = (data_dir / f"{branch_id}.db").resolve()
        if dest_path.parent != data_dir:
            raise MultiverseError("branch destination escapes data directory")
        if dest_path.exists():
            raise MultiverseError(f"branch {branch_id!r} already exists")

        tmp_path = data_dir / f".{branch_id}.{secrets.token_hex(4)}.tmp.db"
        try:
            if use_backup:
                _backup_sqlite_readonly(src_file, tmp_path)
            else:
                shutil.copyfile(src_file, tmp_path)
            tmp_path.replace(dest_path)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            dest_path.unlink(missing_ok=True)
            raise

        child_world = None
        child_store = None
        try:
            origin_sha = _sha256_file(dest_path)
            child_store = Store(str(dest_path))
            child_meta = child_store.get_meta()
            if str(child_meta["status"] or "") == "created":
                child_store.set_meta(status="paused")
                child_store.commit()
                child_meta = child_store.get_meta()

            origin = {
                "run_id": str(child_meta["run_id"]),
                "tick": int(child_meta["tick"]),
                "seed": int(child_meta["seed"]),
                "database_sha256": origin_sha,
                "initial_state_sha256": _initial_state_sha256(child_store, origin_sha),
            }
            validate_checkpoint_interventions(origin, normalized_interventions)

            child_config = load_json(child_meta["config_json"], {}) or {}
            if clean_overrides:
                child_config = _deep_merge(child_config, clean_overrides)
            child_config["seed"] = origin["seed"]
            child_config["checkpoint_every"] = 0
            child_config["speed_delay_s"] = 0.0
            child_config["multiverse"] = {
                "label": clean_label or f"Fork @ Day {resolved_fork_tick}",
                "forked_from": origin["run_id"],
                "fork_tick": resolved_fork_tick,
                "interventions": normalized_interventions,
                "policy_overrides": clean_overrides,
                "origin_sha256": origin_sha,
            }

            child_world = open_checkpoint_branch(
                child_store,
                child_config,
                run_id=branch_id,
                origin=origin,
                interventions=normalized_interventions,
                policy_change=bool(clean_overrides),
            )
            child_store = None  # owned by child_world now

            if advance_ticks > 0:
                async def _step_many() -> None:
                    for _ in range(advance_ticks):
                        await child_world.step()
                        if child_world.status in {"finished", "halted"}:
                            break
                asyncio.run(_step_many())
                ok, diag = child_world.economy.ledger.reconcile()
                if not ok:
                    raise RuntimeError(f"forked branch failed ledger reconciliation: {diag}")
                if child_world.status not in {"finished", "halted"}:
                    child_world.status = "paused"
                    child_world.store.set_meta(status="paused")
                    child_world.store.commit()

            final_meta = child_world.store.get_meta()
            return {
                "run_id": branch_id,
                "parent_run_id": origin["run_id"],
                "fork_tick": resolved_fork_tick,
                "tick": int(final_meta["tick"]),
                "seed": int(final_meta["seed"]),
                "status": str(final_meta["status"] or "paused"),
                "label": child_config["multiverse"]["label"],
                "interventions": normalized_interventions,
                "policy_overrides": clean_overrides,
                "origin_sha256": origin_sha,
                "db_path": str(dest_path),
            }
        except BaseException:
            if child_world is not None:
                child_world.close()
                child_world = None
            elif child_store is not None:
                child_store.close()
                child_store = None
            dest_path.unlink(missing_ok=True)
            for suffix in ("-wal", "-shm"):
                Path(f"{dest_path}{suffix}").unlink(missing_ok=True)
            raise
        finally:
            if child_world is not None:
                child_world.close()
            elif child_store is not None:
                child_store.close()
    finally:
        if opened_source is not None:
            opened_source.close()
