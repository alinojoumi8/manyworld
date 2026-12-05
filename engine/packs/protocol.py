"""Declarative Domain Pack protocol for the Manyworld microkernel.

A ``DomainPack`` bundles one self-contained domain extension:
  - additive SQLite migrations (``migrations``),
  - action specifications with optional validators and handlers (``actions``),
  - deterministic tick lifecycle hooks (``phase_hooks``),
  - prompt context and system/user rendering slices, and
  - read-only projection builders (``projections``).

Third-party packs implement ``DomainPack`` (or subclass ``BaseDomainPack``) and
register into ``Economy.packs`` without editing any core engine file.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Optional, Protocol, Sequence, runtime_checkable


@dataclass(frozen=True)
class PackMigration:
    """One idempotent DDL migration owned by a DomainPack."""

    version: str
    sql: str
    description: str = ""


@dataclass(frozen=True)
class PackActionSpec:
    """Declarative action registration contributed by a DomainPack.

    ``handler`` signature: ``(economy, tick, actor_id, action, phase) -> dict``
    returning ``{"ok": True, ...}`` or ``{"ok": False, "reason": "..."}``.
    ``validator`` (optional): ``(action_payload) -> normalized_payload`` raising
    ``ValueError`` or ``TypeError`` on invalid fields.
    """

    action_type: str
    handler: Callable[[Any, int, int, dict[str, Any], str], dict[str, Any]]
    validator: Optional[Callable[[dict[str, Any]], dict[str, Any]]] = None
    description: str = ""
    prompt_signature: str = ""


@dataclass(frozen=True)
class PackPhaseHooks:
    """Optional deterministic lifecycle callbacks invoked by the World loop."""

    on_initialize: Optional[Callable[[Any], None]] = None
    on_night_close: Optional[Callable[[Any, int], None]] = None
    on_market: Optional[Callable[[Any, int], None]] = None
    on_finalize: Optional[Callable[[Any, int], None]] = None
    on_reconcile: Optional[Callable[[Any, int, str], None]] = None


@dataclass(frozen=True)
class PackProjectionSpec:
    """Named read-only projection exposed by a DomainPack."""

    name: str
    builder: Callable[[Any, Optional[int]], dict[str, Any]]
    description: str = ""


@runtime_checkable
class DomainPack(Protocol):
    """Contract every built-in or third-party Domain Pack satisfies."""

    @property
    def name(self) -> str: ...

    @property
    def version(self) -> str: ...

    @property
    def depends_on(self) -> Sequence[str]: ...

    @property
    def enabled_by_default(self) -> bool: ...

    def is_enabled(self, config: Mapping[str, Any], semantics_version: int) -> bool:
        """Return whether this pack is active for the given run config."""
        ...

    def migrations(self) -> Sequence[PackMigration]:
        """Return ordered DDL migrations required by this pack."""
        ...

    def wire(self, economy: Any, config: Mapping[str, Any], *, enabled: bool) -> None:
        """Attach subsystems/hooks onto ``economy``."""
        ...

    def actions(self) -> Sequence[PackActionSpec]:
        """Return declarative action handlers owned by this pack."""
        ...

    def phase_hooks(self) -> PackPhaseHooks:
        """Return tick-phase lifecycle hooks for this pack."""
        ...

    def build_context_slice(
        self,
        economy: Any,
        agent_row: Any,
        tick: int,
        context: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Return additive per-agent decision context fields."""
        ...

    def render_prompt_slice(
        self,
        context: Mapping[str, Any],
    ) -> tuple[str, str]:
        """Return ``(system_suffix, user_section)`` for LLM prompts."""
        ...

    def projections(self) -> Sequence[PackProjectionSpec]:
        """Return named read projections exposed by this pack."""
        ...


class BaseDomainPack:
    """Convenient base class with safe no-op defaults for Domain Packs."""

    name: str = ""
    version: str = "1.0.0"
    depends_on: tuple[str, ...] = ()
    enabled_by_default: bool = True

    def is_enabled(self, config: Mapping[str, Any], semantics_version: int) -> bool:
        packs_cfg = (config or {}).get("packs")
        if isinstance(packs_cfg, Mapping):
            entry = packs_cfg.get(self.name)
            if isinstance(entry, bool):
                return entry
            if isinstance(entry, Mapping) and "enabled" in entry:
                return bool(entry["enabled"])
        return self.enabled_by_default

    def migrations(self) -> Sequence[PackMigration]:
        return ()

    def wire(self, economy: Any, config: Mapping[str, Any], *, enabled: bool) -> None:
        return None

    def actions(self) -> Sequence[PackActionSpec]:
        return ()

    def phase_hooks(self) -> PackPhaseHooks:
        return PackPhaseHooks()

    def build_context_slice(
        self,
        economy: Any,
        agent_row: Any,
        tick: int,
        context: Mapping[str, Any],
    ) -> dict[str, Any]:
        return {}

    def render_prompt_slice(
        self,
        context: Mapping[str, Any],
    ) -> tuple[str, str]:
        return ("", "")

    def projections(self) -> Sequence[PackProjectionSpec]:
        return ()


@dataclass
class PackMetadata:
    """Serializable summary of one registered pack."""

    name: str
    version: str
    enabled: bool
    depends_on: tuple[str, ...] = field(default_factory=tuple)
    action_types: tuple[str, ...] = field(default_factory=tuple)
    projections: tuple[str, ...] = field(default_factory=tuple)
    migration_versions: tuple[str, ...] = field(default_factory=tuple)
