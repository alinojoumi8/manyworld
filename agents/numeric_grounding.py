"""Deterministic guards for numeric claims in model-authored narrative."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from functools import lru_cache
import math
import re
from typing import Any


_NUMBER = re.compile(
    r"(?<![\w,.])(?P<currency>\$)?(?P<sign>[+-])?"
    r"(?P<number>\d+(?:,\d{3})*(?:\.\d+)?(?:[eE][+-]?\d+)?)"
    r"(?P<percent>%?)(?![\w])"
)


def model_grounding_active(config: dict, tick: int) -> bool:
    """Return whether the persisted forward-only grounding boundary is active."""
    boundary = (config or {}).get("beliefs", {}).get(
        "model_grounding_from_tick")
    if boundary is None:
        return False
    try:
        return int(tick) >= max(0, int(boundary))
    except (TypeError, ValueError, OverflowError):
        # A present but malformed safety boundary must fail closed.
        return True


def _canonical_number(match: re.Match[str]) -> str:
    raw = match.group("number")
    if "," in raw:
        raw = raw.replace(",", "")
    if len(raw) <= 28 and raw.isdigit():
        int_val = int(raw)
        canonical = str(int_val)
        is_nonzero = int_val != 0
    else:
        try:
            value = Decimal(raw)
        except InvalidOperation:
            return ""
        canonical = format(value.normalize(), "f")
        if "." in canonical:
            canonical = canonical.rstrip("0").rstrip(".")
        is_nonzero = bool(value)
    if match.group("sign") == "-" and is_nonzero:
        canonical = "-" + canonical
    if match.group("currency"):
        canonical = "$" + canonical
    if match.group("percent"):
        canonical += "%"
    return canonical


@lru_cache(maxsize=4096)
def _numeric_claims_cached(visible: str) -> frozenset[str]:
    if not any(ch.isdigit() for ch in visible):
        return frozenset()
    return frozenset(
        canonical
        for match in _NUMBER.finditer(visible)
        if not (
            match.end() + 1 < len(visible)
            and visible[match.end()] in {",", "."}
            and visible[match.end() + 1].isdigit()
        )
        if (canonical := _canonical_number(match))
    )


def numeric_claims(text: str) -> set[str]:
    """Extract canonical, literal money, percentage, and decimal tokens."""
    visible = str(text or "")
    if not visible:
        return set()
    return set(_numeric_claims_cached(visible))


def _source_claims(
    value: Any,
    *,
    claims_cache: dict[int, frozenset[str] | None] | None = None,
) -> set[str]:
    if isinstance(value, bool) or value is None:
        return set()
    if isinstance(value, Decimal):
        return numeric_claims(str(value)) if value.is_finite() else set()
    if isinstance(value, int):
        return numeric_claims(str(value))
    if isinstance(value, float):
        return numeric_claims(str(value)) if math.isfinite(value) else set()
    if isinstance(value, str):
        return numeric_claims(value)
    if isinstance(value, dict):
        obj_id = id(value)
        is_pinned = claims_cache is not None and obj_id in claims_cache
        if is_pinned:
            cached = claims_cache[obj_id]
            if cached is not None:
                return set(cached)
        claims: set[str] = set()
        for item in value.values():
            claims.update(_source_claims(item, claims_cache=claims_cache))
        if is_pinned:
            claims_cache[obj_id] = frozenset(claims)
        return claims
    if isinstance(value, (list, tuple, set)):
        obj_id = id(value)
        is_pinned = (
            claims_cache is not None
            and isinstance(value, (list, tuple))
            and obj_id in claims_cache
        )
        if is_pinned:
            cached = claims_cache[obj_id]
            if cached is not None:
                return set(cached)
        claims = set()
        for item in value:
            claims.update(_source_claims(item, claims_cache=claims_cache))
        if is_pinned:
            claims_cache[obj_id] = frozenset(claims)
        return claims
    return set()


def _drain_claims(
    value: Any,
    remaining: set[str],
    claims_cache: dict[int, frozenset[str] | None] | None,
) -> bool:
    """Remove claims supported by ``value`` from ``remaining``; return True once empty."""
    if not remaining:
        return True
    t = type(value)
    if t is int:
        remaining.discard(str(value))
        return not remaining
    if t is str:
        if value:
            remaining.difference_update(_numeric_claims_cached(value))
            return not remaining
        return False
    if t is bool or value is None:
        return False
    if t is float:
        if math.isfinite(value):
            remaining.difference_update(_numeric_claims_cached(str(value)))
            return not remaining
        return False
    if t is dict:
        if claims_cache is not None:
            obj_id = id(value)
            if obj_id in claims_cache:
                cached = claims_cache[obj_id]
                if cached is None:
                    built = frozenset(_source_claims(value, claims_cache=claims_cache))
                    claims_cache[obj_id] = built
                    cached = built
                remaining.difference_update(cached)
                return not remaining
        for item in value.values():
            if _drain_claims(item, remaining, claims_cache):
                return True
        return False
    if t is list or t is tuple or t is set:
        if claims_cache is not None and (t is list or t is tuple):
            obj_id = id(value)
            if obj_id in claims_cache:
                cached = claims_cache[obj_id]
                if cached is None:
                    built = frozenset(_source_claims(value, claims_cache=claims_cache))
                    claims_cache[obj_id] = built
                    cached = built
                remaining.difference_update(cached)
                return not remaining
        for item in value:
            if _drain_claims(item, remaining, claims_cache):
                return True
        return False
    if isinstance(value, bool):
        return False
    if isinstance(value, Decimal):
        if value.is_finite():
            remaining.difference_update(_numeric_claims_cached(str(value)))
            return not remaining
        return False
    if isinstance(value, int):
        remaining.discard(str(int(value)))
        return not remaining
    if isinstance(value, float):
        if math.isfinite(value):
            remaining.difference_update(_numeric_claims_cached(str(value)))
            return not remaining
        return False
    if isinstance(value, str):
        if value:
            remaining.difference_update(_numeric_claims_cached(value))
            return not remaining
        return False
    if isinstance(value, dict):
        for item in value.values():
            if _drain_claims(item, remaining, claims_cache):
                return True
        return False
    if isinstance(value, (list, tuple, set)):
        for item in value:
            if _drain_claims(item, remaining, claims_cache):
                return True
        return False
    return False


def narrative_numbers_are_grounded(
    text: str,
    sources: Any,
    *,
    claims_cache: dict[int, frozenset[str] | None] | None = None,
) -> bool:
    """Return true only when each literal number occurs in supplied facts."""
    claims = numeric_claims(text)
    if not claims:
        return True
    return _drain_claims(sources, claims, claims_cache)


def sanitize_model_numeric_narrative(
    text: str,
    *,
    grounding_enabled: bool,
    fallback: str,
    sources: Any = None,
    claims_cache: dict[int, frozenset[str] | None] | None = None,
) -> str:
    """Replace unsupported model numerics while leaving raw call audit intact."""
    visible = str(text or "").strip()
    if (
        grounding_enabled
        and not narrative_numbers_are_grounded(
            visible, sources, claims_cache=claims_cache
        )
    ):
        return str(fallback)
    return visible
