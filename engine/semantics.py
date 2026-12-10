"""Compatibility guard for persisted engine behavior contracts.

Kernel v2 (``config["kernel_version"] == 2``) fails closed whenever
``engine_semantics_version`` is omitted, eliminating silent ``default=1|2``
fallbacks. Historical Semantics 1-20 runs continue to resolve through the
explicit compatibility boundary in ``engine.legacy_replay``.
"""
from __future__ import annotations

from typing import Any, Mapping


MIN_ENGINE_SEMANTICS_VERSION = 1
LEGACY_ENGINE_SEMANTICS_VERSION = 20
# Semantics 21 belongs to the unregistered open-population research draft.
# Never reinterpret that draft's recordings as a different mechanism.
EDUCATION_SEMANTICS_VERSION = 22
PRODUCTION_SEMANTICS_VERSION = 23
HOUSING_SEMANTICS_VERSION = 24
BANK_FUNDING_SEMANTICS_VERSION = 25
FIRM_FINANCE_SEMANTICS_VERSION = 26
AGENT_HARNESS_SEMANTICS_VERSION = 27
CURRENT_ENGINE_SEMANTICS_VERSION = AGENT_HARNESS_SEMANTICS_VERSION
SUPPORTED_ENGINE_SEMANTICS = (
    *range(1, LEGACY_ENGINE_SEMANTICS_VERSION + 1),
    EDUCATION_SEMANTICS_VERSION,
    PRODUCTION_SEMANTICS_VERSION,
    HOUSING_SEMANTICS_VERSION,
    BANK_FUNDING_SEMANTICS_VERSION,
    FIRM_FINANCE_SEMANTICS_VERSION,
    AGENT_HARNESS_SEMANTICS_VERSION,
)
KERNEL_V2_VERSION = 2


class UnsupportedEngineSemantics(ValueError):
    """Raised when a run asks this binary to interpret unknown semantics."""


def is_kernel_v2(config: Mapping[str, Any] | None) -> bool:
    """Return True when ``config`` opts into the Kernel v2 strict contract."""
    if not isinstance(config, Mapping):
        return False
    raw = config.get("kernel_version")
    if raw is None:
        return False
    if isinstance(raw, bool):
        raise UnsupportedEngineSemantics("kernel_version must be an integer, not a boolean")
    try:
        version = int(raw)
    except (TypeError, ValueError, OverflowError) as exc:
        raise UnsupportedEngineSemantics(f"invalid kernel_version {raw!r}") from exc
    if isinstance(raw, float) and raw != version:
        raise UnsupportedEngineSemantics(f"invalid kernel_version {raw!r}")
    if version not in (1, KERNEL_V2_VERSION):
        raise UnsupportedEngineSemantics(
            f"unsupported kernel_version {version}; supported versions are 1 and {KERNEL_V2_VERSION}"
        )
    return version == KERNEL_V2_VERSION


def validate_engine_semantics_version(value: Any) -> int:
    """Return one supported integer semantics version, failing closed otherwise.

    Numeric strings remain accepted because historical persisted configuration
    was parsed with ``int(...)``. Booleans and fractional values are rejected
    instead of being silently coerced to a different behavior contract.
    """
    if isinstance(value, bool):
        raise UnsupportedEngineSemantics(
            "engine_semantics_version must be an integer, not a boolean")
    try:
        version = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise UnsupportedEngineSemantics(
            f"invalid engine_semantics_version {value!r}") from exc
    if isinstance(value, float) and value != version:
        raise UnsupportedEngineSemantics(
            f"invalid engine_semantics_version {value!r}")
    if version not in SUPPORTED_ENGINE_SEMANTICS:
        raise UnsupportedEngineSemantics(
            "unsupported engine_semantics_version "
            f"{version}; this binary supports "
            f"{MIN_ENGINE_SEMANTICS_VERSION}-{LEGACY_ENGINE_SEMANTICS_VERSION} and {EDUCATION_SEMANTICS_VERSION}-{CURRENT_ENGINE_SEMANTICS_VERSION}")
    return version


def require_semantics_version(config: Mapping[str, Any]) -> int:
    """Resolve ``engine_semantics_version`` with zero silent default fallback."""
    if not isinstance(config, Mapping) or "engine_semantics_version" not in config:
        raise UnsupportedEngineSemantics(
            "missing required engine_semantics_version; silent default fallbacks "
            "are forbidden in Kernel v2"
        )
    raw = config["engine_semantics_version"]
    if raw is None:
        raise UnsupportedEngineSemantics(
            "engine_semantics_version cannot be null; silent default fallbacks "
            "are forbidden in Kernel v2"
        )
    return validate_engine_semantics_version(raw)


def semantics_version(
    config: Mapping[str, Any],
    *,
    default: int | None = None,
) -> int:
    """Resolve and validate the behavior contract selected by ``config``.

    Under Kernel v2 (``kernel_version == 2``), omitting
    ``engine_semantics_version`` always fails closed even if a caller passes a
    legacy ``default``.
    """
    if is_kernel_v2(config):
        return require_semantics_version(config)
    if not isinstance(config, Mapping):
        if default is None:
            raise UnsupportedEngineSemantics("missing engine_semantics_version")
        return validate_engine_semantics_version(default)
    if "engine_semantics_version" not in config or config["engine_semantics_version"] is None:
        if default is None:
            return require_semantics_version(config)
        return validate_engine_semantics_version(default)
    return validate_engine_semantics_version(config["engine_semantics_version"])
