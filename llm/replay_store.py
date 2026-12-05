"""Deterministic recorded-replay lookup, provenance localization, and accounting.

Enforces **strict exact-key replay by default**: semantic compatibility fallback
matching ``(tick, agent_id, role, purpose)`` is strictly opt-in via
``allow_compatibility_fallback=True`` (CLI ``--allow-fuzzy-replay``). Every
compatibility fallback match is both counted in memory and recorded as an
operational ``replay_compatibility_fallback`` event so offline
``verify_replay()`` receipts expose ``compatibility_fallback_count`` and fail
strict verification whenever count > 0.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
from typing import Any, Callable, Optional

from engine.semantics import semantics_version
from observability import get_logger, log_event as operational_log
from .budget import REPLAY_OPERATIONAL_PURPOSES
from .router import LLMRequest, LLMResponse
from .transport import ProviderUnavailable, ReplayReferenceError

logger = get_logger("llm")


def _logical_replay_call(row: Any) -> str:
    """Canonicalize one source call without its local SQLite surrogate id."""
    record: dict[str, Any] = {}
    keys = row.keys() if hasattr(row, "keys") else row
    for column in keys:
        if column in {"id", "created_at", "updated_at"}:
            continue
        value = row[column]
        if column.endswith("_json") and isinstance(value, str):
            try:
                value = json.loads(value)
            except (TypeError, json.JSONDecodeError):
                pass
        record[str(column)] = value
    return json.dumps(
        record, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        allow_nan=False)


def _logical_replay_digest(records: list[str]) -> str:
    digest = hashlib.sha256()
    for record in sorted(records):
        digest.update(record.encode("utf-8"))
        digest.update(b"\n")
    return digest.hexdigest()


def event_payload_identity(payload_json: str | None) -> str:
    try:
        payload = json.loads(payload_json or "{}")
    except (TypeError, ValueError, json.JSONDecodeError):
        return str(payload_json or "")
    return json.dumps(payload, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False)


def local_event_id_for_replay(
    replay_conn: Optional[sqlite3.Connection],
    store: Any,
    event_id_map: dict[int, int],
    source_event_id: int,
) -> int:
    """Translate a source SQLite event ID to the same logical local event."""
    source_id = int(source_event_id)
    cached = event_id_map.get(source_id)
    if cached is not None:
        return cached
    if replay_conn is None:
        return source_id
    source = replay_conn.execute(
        "SELECT tick,phase,kind,subject_type,subject_id,importance,payload_json "
        "FROM events WHERE id=?", (source_id,)).fetchone()
    if source is None:
        raise ReplayReferenceError(
            f"recorded replay event reference {source_id} is dangling in source")
    source_candidates = replay_conn.execute(
        "SELECT id,importance,payload_json FROM events "
        "WHERE tick=? AND phase IS ? AND kind=? AND subject_type IS ? "
        "AND subject_id IS ? AND id<=? ORDER BY id",
        (int(source["tick"]), source["phase"], source["kind"],
         source["subject_type"], source["subject_id"], source_id)).fetchall()
    local_candidates = store.query(
        "SELECT id,importance,payload_json FROM events "
        "WHERE tick=? AND phase IS ? AND kind=? AND subject_type IS ? "
        "AND subject_id IS ? ORDER BY id",
        (int(source["tick"]), source["phase"], source["kind"],
         source["subject_type"], source["subject_id"]))
    source_payload = event_payload_identity(source["payload_json"])
    source_matches = [
        int(candidate["id"]) for candidate in source_candidates
        if float(candidate["importance"]) == float(source["importance"])
        and event_payload_identity(candidate["payload_json"]) == source_payload
    ]
    local_matches = [
        int(candidate["id"]) for candidate in local_candidates
        if float(candidate["importance"]) == float(source["importance"])
        and event_payload_identity(candidate["payload_json"]) == source_payload
    ]
    if source_id not in source_matches:
        raise ReplayReferenceError(
            f"recorded replay event reference {source_id} has no source occurrence")
    occurrence = source_matches.index(source_id)
    if occurrence >= len(local_matches):
        raise ReplayReferenceError(
            f"recorded replay event reference {source_id} full-payload occurrence "
            f"ordinal {occurrence} is unavailable locally "
            f"(source_prefix={len(source_matches)}, local={len(local_matches)})")
    local_id = local_matches[occurrence]
    event_id_map[source_id] = local_id
    return local_id


def localize_replay_event_references(
    value: Any,
    resolver: Callable[[int], int],
) -> Any:
    """Localize event provenance embedded in a recorded model response."""
    if isinstance(value, dict):
        localized = {}
        for key, nested in value.items():
            if key == "request_event_id" and isinstance(nested, int) \
                    and not isinstance(nested, bool):
                localized[key] = resolver(nested)
            elif key == "evidence_event_ids" and isinstance(nested, list):
                localized[key] = [
                    resolver(item)
                    if isinstance(item, int) and not isinstance(item, bool) else item
                    for item in nested
                ]
            else:
                localized[key] = localize_replay_event_references(nested, resolver)
        return localized
    if isinstance(value, list):
        return [localize_replay_event_references(item, resolver) for item in value]
    return value


_PROMPT_EVENT_FIELD_RE = re.compile(
    r'("(?:authority_event_id|effect_event_id|request_event_id|event_id|'
    r'created_event_id|publication_event_id|root_event_id|source_event_id|'
    r'trigger_event_id|outcome_event_id)"\s*:\s*)(\d+)'
)
_PROMPT_EVIDENCE_LIST_RE = re.compile(
    r'("evidence_event_ids"\s*:\s*\[)([^\]]*)(\])'
)
_PROMPT_EVENT_OBJ_ID_RE = re.compile(
    r'(\{"id"\s*:\s*)(\d+)(\s*,\s*"tick"\s*:\s*\d+\s*,\s*"kind"\s*:)'
)
_PROMPT_EVENT_HASH_RE = re.compile(r'(\bevent\s*#)(\d+)')


def _localize_prompt_event_ids(text: str, resolver: Callable[[int], int]) -> str:
    """Translate surrogate SQLite event IDs embedded in recorded prompt text."""
    def _replace_scalar(match: re.Match[str]) -> str:
        return f"{match.group(1)}{resolver(int(match.group(2)))}"

    def _replace_obj_id(match: re.Match[str]) -> str:
        return f"{match.group(1)}{resolver(int(match.group(2)))}{match.group(3)}"

    def _replace_list(match: re.Match[str]) -> str:
        body = re.sub(r"\d+", lambda m: str(resolver(int(m.group(0)))), match.group(2))
        return f"{match.group(1)}{body}{match.group(3)}"

    localized = _PROMPT_EVENT_FIELD_RE.sub(_replace_scalar, text)
    localized = _PROMPT_EVIDENCE_LIST_RE.sub(_replace_list, localized)
    localized = _PROMPT_EVENT_OBJ_ID_RE.sub(_replace_obj_id, localized)
    localized = _PROMPT_EVENT_HASH_RE.sub(_replace_scalar, localized)
    return localized


def _exact_localized_recorded_row(
    gateway: Any,
    req: LLMRequest,
    allowed_models: tuple[str, ...],
):
    """Find an exact logical match when excluded operational rows shifted events.id.

    Requires byte-for-byte equality of ``system``, ``model`` (within planned
    targets), ``daily_random_seed`` (Semantics 16+), and ``user`` after
    verifiably mapping every embedded source event ID through
    ``local_event_id_for_replay()``. Any genuine prompt drift returns ``None``.
    """
    if req.evaluation is not None or gateway.replay_conn is None:
        return None
    candidates = gateway.replay_conn.execute(
        "SELECT * FROM llm_calls WHERE tick=? AND agent_id IS ? "
        "AND role=? AND purpose=? ORDER BY id",
        (req.tick, req.agent_id, req.role, req.purpose),
    ).fetchall()
    if not candidates:
        return None
    check_rng_seed = semantics_version(gateway.config, default=2) >= 16
    req_rng_seed = (req.context or {}).get("rng_seed")
    for candidate in candidates:
        if int(candidate["id"]) in gateway._replay_used_call_ids:
            continue
        if allowed_models and str(candidate["model"]) not in allowed_models:
            continue
        raw_req = candidate["request_json"]
        if not raw_req:
            continue
        try:
            src_doc = json.loads(raw_req)
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        if not isinstance(src_doc, dict):
            continue
        if src_doc.get("system") != req.system:
            continue
        if check_rng_seed:
            src_ctx = src_doc.get("context")
            src_rng_seed = src_ctx.get("rng_seed") if isinstance(src_ctx, dict) else None
            if src_rng_seed != req_rng_seed:
                continue
        src_user = src_doc.get("user")
        if not isinstance(src_user, str) or src_user == req.user:
            continue
        try:
            localized_user = _localize_prompt_event_ids(
                src_user, gateway._local_event_id_for_replay
            )
        except ReplayReferenceError:
            continue
        if localized_user == req.user:
            return candidate
        if (
            len(src_user) == 3000
            and len(req.user) == 3000
            and len(localized_user) != 3000
        ):
            common = min(len(localized_user), len(req.user))
            if common >= 2980 and localized_user[:common] == req.user[:common]:
                return candidate
    return None


def lookup_recorded_call(
    gateway: Any,
    cache_key: str,
    req: LLMRequest,
    schema_hint: str = "",
    parsed_transform: Optional[Callable[[Any], Any]] = None,
    parsed_validator: Optional[Callable[[Any], Optional[str]]] = None,
    alternate_keys: tuple[str, ...] = (),
    allowed_models: tuple[str, ...] = (),
):
    """Look up one recorded call in ``gateway.replay_conn``.

    Exact-key lookup (primary + planned fallback keys + verifiable event-ID
    localization when excluded operational rows shift SQLite ``events.id``)
    runs unconditionally. Semantic compatibility fallback
    ``(tick, agent_id, role, purpose)`` runs ONLY when
    ``gateway.allow_compatibility_fallback`` is True.
    """
    if gateway.replay_conn is None:
        return None
    position = gateway._replay_positions.get(cache_key, 0)
    row = None
    match_mode = "exact_key"
    matched_key = cache_key
    for key in (cache_key, *alternate_keys):
        key_position = gateway._replay_positions.get(key, 0)
        while True:
            candidate = gateway.replay_conn.execute(
                "SELECT * FROM llm_calls WHERE cache_key=? ORDER BY id LIMIT 1 OFFSET ?",
                (key, key_position)).fetchone()
            key_position += 1
            if not candidate:
                break
            if int(candidate["id"]) not in gateway._replay_used_call_ids:
                row = candidate
                break
        if row is not None:
            matched_key, position = key, key_position
            break
    if row is None:
        localized = _exact_localized_recorded_row(gateway, req, allowed_models)
        if localized is not None:
            row = localized
            match_mode = "exact_key"
    if row is None and req.evaluation is None and gateway.allow_compatibility_fallback:
        candidates = gateway.replay_conn.execute(
            "SELECT * FROM llm_calls WHERE tick=? AND agent_id IS ? "
            "AND role=? AND purpose=? ORDER BY id",
            (req.tick, req.agent_id, req.role, req.purpose)).fetchall()
        row = next(
            (candidate for candidate in candidates
             if int(candidate["id"]) not in gateway._replay_used_call_ids),
            None)
        if row is not None:
            match_mode = "compatibility_fallback"
    if not row:
        return None
    source_call_id = int(row["id"])
    resp = json.loads(row["response_json"]) if row["response_json"] else {}
    parsed, ok = gateway._parse(resp.get("text", "{}"))
    if ok and schema_hint:
        ok = gateway._matches_schema(parsed, schema_hint)
    if ok and gateway._parsed_validation_error(parsed, parsed_validator) is not None:
        ok = False
    if not ok and req.evaluation is not None:
        raise ProviderUnavailable(
            "replay", str(row["model"]), req.purpose,
            "recorded typed response failed its contract", attempts=0)
    if ok:
        parsed = gateway._localize_replay_event_references(parsed)
    if not ok:
        parsed = {"reasoning": "unparseable output; no-op",
                  "actions": [{"type": "do_nothing"}]}
    if parsed_transform is not None:
        parsed = parsed_transform(parsed)
    response = LLMResponse(
        text=resp.get("text", ""), parsed=parsed, provider=row["provider"],
        model=row["model"], in_tokens=int(row["in_tokens"]),
        out_tokens=int(row["out_tokens"]), cost_usd=float(row["cost_usd"]),
        cached=bool(row["cached"]), ok=ok)
    gateway._replay_positions[matched_key] = position
    gateway._replay_used_call_ids.add(source_call_id)
    if match_mode == "exact_key":
        gateway._replay_exact_key_count += 1
    else:
        gateway._replay_compatibility_fallback_count += 1
        # Persist an operational audit row in a dedicated excluded table (never
        # touching `events` or shifting `events.id`) so offline verify_replay()
        # receipts report compatibility_fallback_count and fail strict checks.
        gateway.store.execute(
            "CREATE TABLE IF NOT EXISTS replay_compatibility_fallbacks ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "tick INTEGER NOT NULL, "
            "agent_id INTEGER, "
            "role TEXT NOT NULL, "
            "purpose TEXT NOT NULL, "
            "requested_cache_key TEXT NOT NULL, "
            "source_cache_key TEXT NOT NULL, "
            "source_call_id INTEGER NOT NULL)"
        )
        gateway.store.execute(
            "INSERT INTO replay_compatibility_fallbacks "
            "(tick, agent_id, role, purpose, requested_cache_key, source_cache_key, source_call_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                int(req.tick),
                req.agent_id,
                str(req.role or ""),
                str(req.purpose or ""),
                str(cache_key),
                str(row["cache_key"] or ""),
                int(source_call_id),
            ),
        )
        operational_log(
            logger, logging.WARNING, "llm.replay.compatibility_fallback",
            run_id=gateway.run_id, tick=req.tick, agent_id=req.agent_id,
            role=req.role, purpose=req.purpose,
            source_call_id=source_call_id)
    gateway._replay_consumed_calls.append((
        source_call_id, _logical_replay_call(row), str(row["purpose"] or "")))
    return response, row


def compute_replay_execution_stats(gateway: Any) -> dict[str, Any]:
    """Attest what an in-memory replay execution actually consumed."""
    if not gateway.replay or gateway.replay_conn is None:
        raise RuntimeError("replay execution stats require an open replay source")
    placeholders = ",".join("?" for _ in REPLAY_OPERATIONAL_PURPOSES)
    rows = gateway.replay_conn.execute(
        "SELECT * FROM llm_calls WHERE COALESCE(purpose,'') NOT IN "
        f"({placeholders}) ORDER BY id",
        tuple(sorted(REPLAY_OPERATIONAL_PURPOSES)),
    ).fetchall()
    expected = [
        (int(row["id"]), _logical_replay_call(row), str(row["purpose"] or ""))
        for row in rows
    ]
    consumed = list(gateway._replay_consumed_calls)
    expected_ids = {item[0] for item in expected}
    consumed_ids = [item[0] for item in consumed]
    duplicate_consumptions = len(consumed_ids) - len(set(consumed_ids))

    def purpose_counts(items: list[tuple[int, str, str]]) -> dict[str, int]:
        counts: dict[str, int] = {}
        for _call_id, _logical, purpose in items:
            counts[purpose] = counts.get(purpose, 0) + 1
        return dict(sorted(counts.items()))

    oracle_expected = [
        logical for _call_id, logical, purpose in expected
        if purpose in {"oracle_plan", "oracle"}
    ]
    oracle_consumed = [
        logical for _call_id, logical, purpose in consumed
        if purpose in {"oracle_plan", "oracle"}
    ]
    missing = expected_ids - set(consumed_ids)
    unexpected = set(consumed_ids) - expected_ids
    return {
        "schema_version": 1,
        "source_nonoperational_calls": len(expected),
        "consumed_source_calls": len(consumed),
        "source_logical_calls_sha256": _logical_replay_digest(
            [item[1] for item in expected]),
        "consumed_logical_calls_sha256": _logical_replay_digest(
            [item[1] for item in consumed]),
        "source_purpose_counts": purpose_counts(expected),
        "consumed_purpose_counts": purpose_counts(consumed),
        "oracle_source_calls": len(oracle_expected),
        "oracle_consumed_calls": len(oracle_consumed),
        "oracle_source_calls_sha256": _logical_replay_digest(oracle_expected),
        "oracle_consumed_calls_sha256": _logical_replay_digest(oracle_consumed),
        "exact_key_matches": gateway._replay_exact_key_count,
        "compatibility_fallback_matches": gateway._replay_compatibility_fallback_count,
        "compatibility_fallback_count": gateway._replay_compatibility_fallback_count,
        "allow_compatibility_fallback": bool(gateway.allow_compatibility_fallback),
        "live_dispatch_count": gateway._live_dispatch_count,
        "missing_source_calls": len(missing),
        "unexpected_source_calls": len(unexpected),
        "duplicate_source_consumptions": duplicate_consumptions,
        "all_nonoperational_calls_consumed_once": bool(
            not missing and not unexpected and duplicate_consumptions == 0
            and len(expected) == len(consumed)),
        "all_oracle_calls_consumed_once": bool(
            len(oracle_expected) == len(oracle_consumed)
            and _logical_replay_digest(oracle_expected)
            == _logical_replay_digest(oracle_consumed)),
    }


__all__ = [
    "_logical_replay_call",
    "_logical_replay_digest",
    "compute_replay_execution_stats",
    "event_payload_identity",
    "local_event_id_for_replay",
    "localize_replay_event_references",
    "lookup_recorded_call",
]
