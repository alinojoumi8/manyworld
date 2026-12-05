"""Local multiverse branch registry and non-destructive checkpoint forking.

"Git for Worlds": forks a deterministic counterfactual child SQLite run from a
committed tick boundary without mutating the parent database, applies declared
future shocks and strictly allowlisted policy/route overrides, and optionally
advances the child branch for aligned side-by-side timeline diffing.
"""
from __future__ import annotations

import asyncio
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import math
import os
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
SAFE_ROUTE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,119}$")
MAX_ADVANCE_TICKS = 60
MAX_INTERVENTIONS = 12
MAX_LABEL_LENGTH = 120

# Strict per-section scalar allowlist so policy overrides can never tamper with
# provider settings, fee/budget limits, executable commands, or storage paths.
ALLOWED_POLICY_OVERRIDES: dict[str, dict[str, type | tuple[type, ...]]] = {
    "central_bank": {
        "neutral_rate_bps": int,
        "target_inflation_bps": int,
        "taylor_inflation_weight": (int, float),
        "taylor_unemployment_weight": (int, float),
    },
    "government": {
        "tax_rate_bps": int,
        "unemployment_benefit_cents": int,
    },
    "cognition": {
        "flash_cost_cents": int,
        "premium_cost_cents": int,
    },
    "banks": {
        "reserve_requirement_bps": int,
    },
    "llm": {
        "default_route": str,
    },
}
ALLOWED_POLICY_OVERRIDE_SECTIONS = frozenset(ALLOWED_POLICY_OVERRIDES.keys())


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
        if path.name.startswith(".") or path.suffix != ".db" or path.is_symlink():
            return False
        resolved = path.resolve()
        if resolved.parent != parent_dir.resolve() or resolved != path.absolute():
            return False
        stat = path.stat()
        return path.is_file() and stat.st_nlink == 1
    except OSError:
        return False


def _assert_finite_structure(value: Any, *, field_name: str, depth: int = 0) -> None:
    if depth > 6:
        raise MultiverseError(f"{field_name} nesting exceeds allowed depth")
    if isinstance(value, float):
        if not math.isfinite(value):
            raise MultiverseError(f"{field_name} must contain only finite numbers")
    elif isinstance(value, Mapping):
        for k, v in value.items():
            _assert_finite_structure(v, field_name=f"{field_name}.{k}", depth=depth + 1)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _assert_finite_structure(item, field_name=field_name, depth=depth + 1)


def sanitize_policy_overrides(overrides: Mapping[str, Any] | None) -> dict[str, Any]:
    if not overrides:
        return {}
    if not isinstance(overrides, Mapping):
        raise MultiverseError("policy_overrides must be an object")
    clean: dict[str, Any] = {}
    for section, raw_fields in overrides.items():
        section_name = str(section).strip()
        allowed_fields = ALLOWED_POLICY_OVERRIDES.get(section_name)
        if allowed_fields is None:
            allowed = ", ".join(sorted(ALLOWED_POLICY_OVERRIDE_SECTIONS))
            raise MultiverseError(
                f"policy override section {section_name!r} is not allowed (allowed: {allowed})"
            )
        if not isinstance(raw_fields, Mapping):
            raise MultiverseError(f"policy override section {section_name!r} must be an object")
        clean_section: dict[str, Any] = {}
        for field_key, raw_val in raw_fields.items():
            key = str(field_key).strip()
            expected = allowed_fields.get(key)
            if expected is None:
                permitted = ", ".join(sorted(allowed_fields.keys()))
                raise MultiverseError(
                    f"policy override key {section_name}.{key!r} is not permitted (allowed: {permitted})"
                )
            if isinstance(raw_val, bool):
                raise MultiverseError(f"policy override {section_name}.{key} cannot be a boolean")
            if expected is str:
                if not isinstance(raw_val, str) or not SAFE_ROUTE_RE.fullmatch(raw_val.strip()):
                    raise MultiverseError(f"policy override {section_name}.{key} must be a valid route identifier")
                clean_section[key] = raw_val.strip()
            elif expected is int:
                if not isinstance(raw_val, int) or raw_val < 0 or raw_val > 1_000_000:
                    raise MultiverseError(
                        f"policy override {section_name}.{key} must be an integer between 0 and 1000000"
                    )
                clean_section[key] = int(raw_val)
            else:
                if not isinstance(raw_val, (int, float)):
                    raise MultiverseError(f"policy override {section_name}.{key} must be a finite number")
                num = float(raw_val)
                if not math.isfinite(num) or num < 0.0 or num > 100.0:
                    raise MultiverseError(
                        f"policy override {section_name}.{key} must be a finite number between 0 and 100"
                    )
                clean_section[key] = num
        if clean_section:
            clean[section_name] = clean_section
    return clean


def _deep_merge(base: dict[str, Any], patch: Mapping[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in patch.items():
        if isinstance(value, Mapping) and isinstance(merged.get(key), Mapping):
            merged[key] = _deep_merge(dict(merged[key]), value)
        else:
            merged[key] = json.loads(json.dumps(value))
    return merged


def _sqlite_ro_uri(path: Path, *, immutable: bool = False) -> str:
    base_uri = path.resolve().as_uri()
    suffix = "mode=ro&immutable=1" if immutable else "mode=ro"
    return f"{base_uri}?{suffix}"


def _available_checkpoints_from_conn(conn: sqlite3.Connection, meta: Mapping[str, Any]) -> list[int]:
    run_id = str(meta["run_id"])
    config = load_json(meta["config_json"], {}) or {}
    raw_dir = config.get("checkpoint_dir", "data/checkpoints")
    checkpoint_root = Path(str(raw_dir)).resolve()
    ticks: list[int] = []
    seen: set[int] = set()
    try:
        rows = conn.execute("SELECT tick, path FROM checkpoints ORDER BY tick ASC, id DESC").fetchall()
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
        try:
            stored_resolved = Path(str(row["path"])).resolve()
        except OSError:
            continue
        if stored_resolved == derived and _is_unaliased_regular_db(derived, checkpoint_root):
            seen.add(cp_tick)
            ticks.append(cp_tick)
    return ticks


def _summary_from_meta(
    meta: Mapping[str, Any],
    *,
    conn: sqlite3.Connection,
    db_path: Path | None,
    active_run_id: str,
) -> dict[str, Any]:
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
        "available_checkpoints": _available_checkpoints_from_conn(conn, meta),
        "_path": db_path,
    }


def _read_run_summary_immutable(db_path: Path, *, active_run_id: str) -> dict[str, Any] | None:
    """Read run_meta using immutable=1 so closed DBs never gain -wal/-shm sidecars."""
    # If an active WAL exists next to a file (another live writer), fall back to normal mode=ro
    # only if the WAL already exists; for closed DBs (no -wal), immutable=1 creates zero sidecars.
    wal_exists = Path(f"{db_path}-wal").exists()
    uri = _sqlite_ro_uri(db_path, immutable=not wal_exists)
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=5.0)) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT * FROM run_meta WHERE id=1").fetchone()
            if row is None or not row["run_id"]:
                return None
            return _summary_from_meta(
                dict(row), conn=conn, db_path=db_path, active_run_id=active_run_id
            )
    except Exception:
        return None


def _scan_family(source_store: Store) -> tuple[dict[str, dict[str, Any]], str, str]:
    active_meta = dict(source_store.get_meta())
    active_run_id = str(active_meta["run_id"])
    raw_source = str(source_store.path)
    source_path = Path(raw_source).resolve() if raw_source != ":memory:" else None
    by_id: dict[str, dict[str, Any]] = {}

    if source_path is not None and source_path.exists():
        data_dir = source_path.parent
        for candidate in sorted(data_dir.glob("*.db")):
            if not _is_unaliased_regular_db(candidate, data_dir):
                continue
            if candidate.resolve() == source_path:
                continue
            summary = _read_run_summary_immutable(candidate, active_run_id=active_run_id)
            if summary is not None and summary["run_id"] != active_run_id:
                by_id.setdefault(summary["run_id"], summary)

    # Always pin the authoritative active run entry directly from source_store
    # so no duplicate file in data_dir can ever hijack the active run's identity.
    by_id[active_run_id] = _summary_from_meta(
        active_meta,
        conn=source_store.conn,
        db_path=source_path,
        active_run_id=active_run_id,
    )

    root_id = active_run_id
    visited: set[str] = {root_id}
    while True:
        parent = by_id[root_id].get("parent_run_id")
        if not parent or parent not in by_id or parent in visited:
            break
        visited.add(parent)
        root_id = parent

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


def common_fork_tick(
    family: Mapping[str, Mapping[str, Any]],
    base_run_id: str,
    branch_run_id: str,
) -> int:
    """Compute the exact lineage divergence tick between any two runs in a family.

    Walks both ancestor chains to their Lowest Common Ancestor (LCA):
    - If one run is an ancestor of the other (e.g. root -> child@5 -> grandchild@7),
      returns the `fork_tick` of the first step leaving the ancestor (5, not 7!).
    - If two runs are cousins/siblings below the LCA, returns the minimum `fork_tick`
      among the two branches departing the LCA.
    """
    def _chain(rid: str) -> list[str]:
        path: list[str] = []
        seen: set[str] = set()
        cur: str | None = rid
        while cur and cur in family and cur not in seen:
            path.append(cur)
            seen.add(cur)
            parent = family[cur].get("parent_run_id")
            cur = str(parent) if parent else None
        path.reverse()  # root -> ... -> rid
        return path

    base_chain = _chain(base_run_id)
    branch_chain = _chain(branch_run_id)
    if not base_chain or not branch_chain:
        return 0

    lca_idx = 0
    limit = min(len(base_chain), len(branch_chain))
    while lca_idx + 1 < limit and base_chain[lca_idx + 1] == branch_chain[lca_idx + 1]:
        lca_idx += 1

    departing_ticks: list[int] = []
    if lca_idx + 1 < len(base_chain):
        ft = family[base_chain[lca_idx + 1]].get("fork_tick")
        if ft is not None:
            departing_ticks.append(int(ft))
    if lca_idx + 1 < len(branch_chain):
        ft = family[branch_chain[lca_idx + 1]].get("fork_tick")
        if ft is not None:
            departing_ticks.append(int(ft))
    return min(departing_ticks) if departing_ticks else 0


def list_run_family(source_store: Store) -> dict[str, Any]:
    """Return the active run's lineage family tree (safe public metadata only)."""
    family, active_run_id, root_id = _scan_family(source_store)
    branches = [
        {k: v for k, v in item.items() if not k.startswith("_")}
        for item in family.values()
    ]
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


def resolve_family_pair(
    source_store: Store,
    base_run_id: str,
    branch_run_id: str,
) -> tuple[Path, Path, int, str]:
    """Scan family once and resolve `(base_path, branch_path, fork_tick, active_run_id)`."""
    clean_base = validate_run_id(base_run_id)
    clean_branch = validate_run_id(branch_run_id)
    family, active_run_id, _ = _scan_family(source_store)

    def _entry_path(rid: str) -> Path:
        entry = family.get(rid)
        if entry is None:
            raise MultiverseNotFoundError(f"branch {rid!r} was not found in this run family")
        path = entry.get("_path")
        if not isinstance(path, Path) or not path.exists():
            raise MultiverseNotFoundError(f"branch database for {rid!r} is unavailable")
        return path

    base_path = _entry_path(clean_base)
    branch_path = _entry_path(clean_branch)
    fork_tick = common_fork_tick(family, clean_base, clean_branch)
    return base_path, branch_path, fork_tick, active_run_id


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
    uri = _sqlite_ro_uri(src_path, immutable=False)
    with closing(sqlite3.connect(uri, uri=True, timeout=15.0)) as src_conn:
        with closing(sqlite3.connect(str(dest_path), timeout=15.0)) as dst_conn:
            src_conn.backup(dst_conn)
            dst_conn.commit()


def _quick_check_sqlite(path: Path) -> None:
    uri = _sqlite_ro_uri(path, immutable=not Path(f"{path}-wal").exists())
    with closing(sqlite3.connect(uri, uri=True, timeout=5.0)) as conn:
        row = conn.execute("PRAGMA quick_check").fetchone()
        if not row or str(row[0]).lower() != "ok":
            raise MultiverseError("checkpoint database failed SQLite integrity quick_check")


def _check_free_disk_space(src_file: Path, dest_dir: Path) -> None:
    needed = max(src_file.stat().st_size * 2, 16 * 1024 * 1024)
    free = shutil.disk_usage(dest_dir).free
    if free < needed:
        raise MultiverseError("insufficient free disk space to fork this run database")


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
        avail = _available_checkpoints_from_conn(source_store.conn, meta)
        raise MultiverseError(
            f"no verified checkpoint recorded at tick {fork_tick}; "
            f"available historical checkpoints: {avail} (or fork at current tick {current_tick})"
        )
    derived = checkpoint_root / f"{run_id}_t{fork_tick}.db"
    try:
        stored_resolved = Path(str(row["path"])).resolve()
    except OSError as exc:
        raise MultiverseError(f"checkpoint at tick {fork_tick} has an invalid path") from exc
    if stored_resolved != derived or not _is_unaliased_regular_db(derived, checkpoint_root):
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
        _assert_finite_structure(raw, field_name="interventions")
        kind = str(raw.get("kind") or "").strip()
        if kind not in SHOCK_KINDS:
            raise MultiverseError(f"unknown shock kind {kind!r}")
        raw_trigger = raw.get("trigger_params")
        if raw_trigger is None:
            tick_val = raw.get("tick", fork_tick + 1)
            if isinstance(tick_val, bool) or not isinstance(tick_val, int):
                raise MultiverseError("intervention tick must be an integer")
            trigger_params = {"tick": tick_val}
        elif isinstance(raw_trigger, Mapping):
            trigger_params = dict(raw_trigger)
        else:
            raise MultiverseError("intervention trigger_params must be an object")
        raw_duration = raw.get("duration_ticks", 0)
        if isinstance(raw_duration, bool) or not isinstance(raw_duration, int) or raw_duration < 0:
            raise MultiverseError("intervention duration_ticks must be a non-negative integer")
        raw_params = raw.get("params")
        if raw_params is None:
            params: dict[str, Any] = {}
        elif isinstance(raw_params, Mapping):
            params = dict(raw_params)
        else:
            raise MultiverseError("intervention params must be an object")
        normalized.append({
            "kind": kind,
            "trigger": "shock",
            "trigger_params": trigger_params,
            "duration_ticks": raw_duration,
            "params": params,
            "label": str(raw.get("label") or kind)[:120],
        })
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


def _cleanup_sqlite_files(path: Path) -> None:
    path.unlink(missing_ok=True)
    for suffix in ("-wal", "-shm"):
        Path(f"{path}{suffix}").unlink(missing_ok=True)


def prepare_fork_snapshot(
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
    """Validate inputs and atomically copy the source boundary to a hidden staging DB.

    Fast enough to execute under the controller mutation lock; the returned
    staging descriptor can then be executed off-lock by `execute_prepared_fork`.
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
        _check_free_disk_space(src_file, data_dir)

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
                _quick_check_sqlite(tmp_path)
        except BaseException:
            _cleanup_sqlite_files(tmp_path)
            raise

        return {
            "branch_id": branch_id,
            "tmp_path": tmp_path,
            "dest_path": dest_path,
            "resolved_fork_tick": resolved_fork_tick,
            "interventions": normalized_interventions,
            "policy_overrides": clean_overrides,
            "advance_ticks": advance_ticks,
            "label": clean_label,
        }
    finally:
        if opened_source is not None:
            opened_source.close()


def execute_prepared_fork(prepared: Mapping[str, Any]) -> dict[str, Any]:
    """Finalize and step an isolated hidden staging DB, publishing only when complete."""
    branch_id: str = prepared["branch_id"]
    tmp_path: Path = prepared["tmp_path"]
    dest_path: Path = prepared["dest_path"]
    resolved_fork_tick: int = int(prepared["resolved_fork_tick"])
    normalized_interventions: list[dict[str, Any]] = list(prepared["interventions"])
    clean_overrides: dict[str, Any] = dict(prepared["policy_overrides"])
    advance_ticks: int = int(prepared["advance_ticks"])
    clean_label: str = str(prepared["label"])

    child_world = None
    child_store = None
    try:
        origin_sha = _sha256_file(tmp_path)
        child_store = Store(str(tmp_path))
        child_meta = child_store.get_meta()
        if int(child_meta["tick"]) != resolved_fork_tick:
            raise MultiverseError(
                f"copied boundary tick ({child_meta['tick']}) disagrees with requested fork_tick ({resolved_fork_tick})"
            )
        # Checkpoints taken by World.run() at NIGHT_CLOSE carry status='running'
        # while still at a clean committed boundary (active_tick IS NULL).
        if (
            str(child_meta["status"] or "") in {"created", "running"}
            and child_meta["active_tick"] is None
            and child_meta["next_phase"] in (None, "NIGHT_CLOSE")
        ):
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
        effective_overrides = json.loads(json.dumps(clean_overrides)) if clean_overrides else {}
        if "llm" in effective_overrides and "default_route" in effective_overrides["llm"]:
            req_route = str(effective_overrides["llm"]["default_route"])
            configured_routes = (
                child_config.get("llm", {}).get("routes")
                if isinstance(child_config.get("llm"), dict) else None
            )
            route_spec = configured_routes.get(req_route) if isinstance(configured_routes, dict) else None
            if not isinstance(route_spec, Mapping):
                avail = sorted(configured_routes.keys()) if isinstance(configured_routes, dict) else []
                raise MultiverseError(
                    f"llm.default_route {req_route!r} is not defined as a route mapping in this run's configured routes ({avail})"
                )
            # LLMGateway / validate_llm_config requires llm.default_route to be a provider/model mapping.
            effective_overrides["llm"]["default_route"] = json.loads(json.dumps(dict(route_spec)))
        if (
            "central_bank" in effective_overrides
            and "target_inflation_bps" in effective_overrides["central_bank"]
        ):
            # Translate bps override to the fractional target_inflation field consumed by
            # agents/prompts.py and agents/policies.py while retaining clean_overrides for audit.
            bps = int(effective_overrides["central_bank"]["target_inflation_bps"])
            effective_overrides["central_bank"]["target_inflation"] = bps / 10_000.0
        if effective_overrides:
            child_config = _deep_merge(child_config, effective_overrides)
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
        child_store = None  # owned by child_world

        # Apply auditable child-only transitions for persisted fiscal & bank reserve overrides
        # (Government reads tax/benefit metrics and banks read banks.reserve_requirement_bps).
        applied_state_overrides: dict[str, Any] = {}
        gov_ov = clean_overrides.get("government") or {}
        if "tax_rate_bps" in gov_ov:
            child_world.store.record_metric(resolved_fork_tick, "tax_rate_bps", int(gov_ov["tax_rate_bps"]))
            applied_state_overrides["tax_rate_bps"] = int(gov_ov["tax_rate_bps"])
        if "unemployment_benefit_cents" in gov_ov:
            child_world.store.record_metric(
                resolved_fork_tick,
                "unemployment_benefit_cents",
                int(gov_ov["unemployment_benefit_cents"]),
            )
            applied_state_overrides["unemployment_benefit_cents"] = int(gov_ov["unemployment_benefit_cents"])
        banks_ov = clean_overrides.get("banks") or {}
        if "reserve_requirement_bps" in banks_ov:
            req_bps = int(banks_ov["reserve_requirement_bps"])
            child_world.store.execute("UPDATE banks SET reserve_requirement_bps=?", (req_bps,))
            applied_state_overrides["reserve_requirement_bps"] = req_bps
        if applied_state_overrides:
            child_world.store.log_event(
                resolved_fork_tick,
                "policy_rule_change",
                {"source": "multiverse_fork_override", "changes": applied_state_overrides},
                phase="NIGHT_CLOSE",
                importance=2.0,
            )
            child_world.store.commit()
        if clean_overrides and child_world.store.query_one(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='rule_revisions'"
        ):
            fork_rule_keys: list[str] = []
            for (sec, field), rkey in (
                (("banks", "reserve_requirement_bps"), "banking.reserve_requirement_bps"),
                (("government", "tax_rate_bps"), "tax_rate_bps"),
                (("government", "unemployment_benefit_cents"), "unemployment_benefit_cents"),
                (("cognition", "flash_cost_cents"), "cognition.flash_cost_cents"),
                (("cognition", "premium_cap_fraction"), "cognition.premium_cap_fraction"),
                (("cognition", "study_cost_cents"), "cognition.study_cost_cents"),
                (("communications", "unseal_lag_ticks"), "communications.unseal_lag_ticks"),
            ):
                sec_map = clean_overrides.get(sec)
                if isinstance(sec_map, Mapping) and field in sec_map:
                    fork_rule_keys.append(rkey)
            if fork_rule_keys:
                marks = ",".join("?" for _ in fork_rule_keys)
                child_world.store.execute(
                    f"UPDATE rule_revisions SET status='superseded' "
                    f"WHERE status='active' AND applied_tick<=? AND rule_key IN ({marks})",
                    (int(resolved_fork_tick), *fork_rule_keys),
                )
                child_world.store.commit()

        paused_reason: str | None = None
        if advance_ticks > 0:
            async def _step_many() -> None:
                nonlocal paused_reason
                for _ in range(advance_ticks):
                    summary = await child_world.step()
                    if isinstance(summary, dict) and summary.get("paused"):
                        paused_reason = str(summary.get("reason") or summary.get("paused") or "paused")
                        break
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

        final_meta = dict(child_world.store.get_meta())
        # Verify WAL is completely checkpointed and switched to DELETE mode before
        # publishing only the main DB file; fail closed if any frames remain unmerged.
        cp_row = child_world.store.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if cp_row is not None and (int(cp_row[0]) != 0 or int(cp_row[1]) != int(cp_row[2])):
            raise RuntimeError("forked branch WAL checkpoint did not complete cleanly")
        mode_row = child_world.store.conn.execute("PRAGMA journal_mode=DELETE").fetchone()
        if mode_row is not None and str(mode_row[0]).lower() != "delete":
            raise RuntimeError("forked branch failed to switch to standalone DELETE journal mode")
        child_world.close()
        child_world = None

        # Publish atomically without overwriting any existing destination file.
        # If staging unlink fails after linking, roll back dest_path so no orphan remains.
        linked = False
        try:
            os.link(tmp_path, dest_path)
            linked = True
            _cleanup_sqlite_files(tmp_path)
        except FileExistsError as exc:
            _cleanup_sqlite_files(tmp_path)
            raise MultiverseError(f"branch {branch_id!r} already exists") from exc
        except BaseException:
            if linked:
                dest_path.unlink(missing_ok=True)
            _cleanup_sqlite_files(tmp_path)
            raise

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
            "paused_reason": paused_reason,
            "origin_sha256": origin_sha,
            "db_path": str(dest_path),
        }
    except BaseException:
        try:
            if child_world is not None:
                child_world.close()
            elif child_store is not None:
                child_store.close()
        except Exception:
            pass
        _cleanup_sqlite_files(tmp_path)
        raise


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
    """Synchronously fork a counterfactual branch and optionally step it forward."""
    prepared = prepare_fork_snapshot(
        source_store,
        fork_tick=fork_tick,
        interventions=interventions,
        policy_overrides=policy_overrides,
        advance_ticks=advance_ticks,
        label=label,
        run_id=run_id,
        source_run_id=source_run_id,
    )
    return execute_prepared_fork(prepared)
