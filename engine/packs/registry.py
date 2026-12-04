"""Deterministic Domain Pack registry for the Manyworld microkernel.

Manages topological dependency ordering, idempotent additive migrations,
action routing, phase hook execution, prompt slice assembly, and read
projection lookup for both built-in and third-party ``DomainPack`` modules.
"""
from __future__ import annotations

import sqlite3
from collections import deque
from datetime import datetime, timezone
from typing import Any, Mapping, Optional, Sequence

from .protocol import (
    DomainPack,
    PackActionSpec,
    PackMetadata,
    PackProjectionSpec,
)


def _split_sql_statements(sql: str) -> list[str]:
    """Split a multi-statement SQL script without using executescript's implicit COMMIT."""
    statements: list[str] = []
    buf: list[str] = []
    i = 0
    n = len(sql)
    in_single = False
    in_double = False
    in_line_comment = False
    in_block_comment = False
    while i < n:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""
        if in_line_comment:
            buf.append(ch)
            if ch == "\n":
                in_line_comment = False
            i += 1
            continue
        if in_block_comment:
            buf.append(ch)
            if ch == "*" and nxt == "/":
                buf.append(nxt)
                in_block_comment = False
                i += 2
                continue
            i += 1
            continue
        if in_single:
            buf.append(ch)
            if ch == "'" and nxt == "'":
                buf.append(nxt)
                i += 2
                continue
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            buf.append(ch)
            if ch == '"' and nxt == '"':
                buf.append(nxt)
                i += 2
                continue
            if ch == '"':
                in_double = False
            i += 1
            continue
        if ch == "-" and nxt == "-":
            buf.append(ch)
            buf.append(nxt)
            in_line_comment = True
            i += 2
            continue
        if ch == "/" and nxt == "*":
            buf.append(ch)
            buf.append(nxt)
            in_block_comment = True
            i += 2
            continue
        if ch == "'":
            in_single = True
            buf.append(ch)
            i += 1
            continue
        if ch == '"':
            in_double = True
            buf.append(ch)
            i += 1
            continue
        buf.append(ch)
        if ch == ";":
            candidate = "".join(buf)
            if sqlite3.complete_statement(candidate):
                stripped = candidate.strip()
                if stripped:
                    statements.append(stripped)
                buf.clear()
        i += 1
    remainder = "".join(buf).strip()
    if remainder:
        statements.append(remainder)
    return statements


class PackRegistrationError(ValueError):
    """Raised when pack registration violates uniqueness, deps, or acyclicity."""


class PackRegistry:
    """Registry and execution router for composable Domain Packs."""

    def __init__(self, config: Mapping[str, Any], semantics_version: int) -> None:
        self.config = config
        self.semantics_version = int(semantics_version)
        self._packs: dict[str, DomainPack] = {}
        self._enabled: dict[str, bool] = {}
        self._ordered_names: list[str] = []
        self._actions: dict[str, tuple[str, PackActionSpec]] = {}
        self._projections: dict[str, tuple[str, PackProjectionSpec]] = {}
        self._wired = False

    def register(self, pack: DomainPack) -> None:
        """Register one pack prior to wiring."""
        if self._wired:
            raise PackRegistrationError("cannot register domain packs after wire_all()")
        name = str(getattr(pack, "name", "") or "").strip()
        if not name:
            raise PackRegistrationError("DomainPack must declare a non-empty name")
        if name in self._packs:
            raise PackRegistrationError(f"duplicate domain pack name: {name!r}")
        self._packs[name] = pack
        self._enabled[name] = bool(pack.is_enabled(self.config, self.semantics_version))
        self._ordered_names = []

    def register_many(self, packs: Sequence[DomainPack]) -> None:
        for pack in packs:
            self.register(pack)

    def _resolve_order(self) -> list[str]:
        if self._ordered_names:
            return self._ordered_names
        indegree: dict[str, int] = {name: 0 for name in self._packs}
        dependents: dict[str, list[str]] = {name: [] for name in self._packs}
        for name, pack in self._packs.items():
            for dep in tuple(getattr(pack, "depends_on", ()) or ()):
                if dep not in self._packs:
                    raise PackRegistrationError(
                        f"domain pack {name!r} depends on unknown pack {dep!r}"
                    )
                if self._enabled[name] and not self._enabled[dep]:
                    raise PackRegistrationError(
                        f"enabled domain pack {name!r} depends on disabled pack {dep!r}"
                    )
                indegree[name] += 1
                dependents[dep].append(name)

        # Deterministic alphabetical tie-breaking preserves exact replay order.
        ready = deque(sorted(name for name, deg in indegree.items() if deg == 0))
        order: list[str] = []
        while ready:
            current = ready.popleft()
            order.append(current)
            for nxt in sorted(dependents[current]):
                indegree[nxt] -= 1
                if indegree[nxt] == 0:
                    ready.append(nxt)
        if len(order) != len(self._packs):
            cycle = sorted(set(self._packs) - set(order))
            raise PackRegistrationError(
                f"cyclic domain pack dependencies detected among: {cycle}"
            )
        self._ordered_names = order
        return order

    def ordered_packs(self) -> list[DomainPack]:
        return [self._packs[name] for name in self._resolve_order()]

    def active_packs(self) -> list[DomainPack]:
        return [
            self._packs[name]
            for name in self._resolve_order()
            if self._enabled.get(name, False)
        ]

    def get(self, name: str) -> Optional[DomainPack]:
        return self._packs.get(name)

    def is_enabled(self, name: str) -> bool:
        return bool(self._enabled.get(name, False))

    def apply_migrations(self, store: Any) -> list[tuple[str, str]]:
        """Apply additive migrations declared by active packs idempotently.

        Built-in packs rely on the core schema and declare no migrations, so
        historical runs never acquire an unexpected ``pack_migrations`` table.
        """
        pending_packs = [
            (pack, tuple(pack.migrations()))
            for pack in self.active_packs()
        ]
        if not any(migs for _, migs in pending_packs):
            return []

        store.execute(
            "CREATE TABLE IF NOT EXISTS pack_migrations ("
            "pack_name TEXT NOT NULL, "
            "version TEXT NOT NULL, "
            "description TEXT NOT NULL DEFAULT '', "
            "applied_at TEXT NOT NULL, "
            "PRIMARY KEY (pack_name, version))"
        )
        applied_rows = store.query_tuples(
            "SELECT pack_name, version FROM pack_migrations"
        )
        already_applied = {(str(p), str(v)) for p, v in applied_rows}
        applied_now: list[tuple[str, str]] = []
        now = datetime.now(timezone.utc).isoformat()
        for pack, migrations in pending_packs:
            for mig in migrations:
                key = (pack.name, str(mig.version))
                if key in already_applied:
                    continue
                with store.savepoint(f"pack_mig_{pack.name}_{mig.version}"):
                    for stmt in _split_sql_statements(mig.sql):
                        store.execute(stmt)
                    store.execute(
                        "INSERT INTO pack_migrations (pack_name, version, description, applied_at) "
                        "VALUES (?, ?, ?, ?)",
                        (pack.name, str(mig.version), str(mig.description or ""), now),
                    )
                already_applied.add(key)
                applied_now.append(key)
        if applied_now:
            store.commit()
        return applied_now

    def wire_all(self, economy: Any) -> None:
        """Wire every registered pack and index active actions & projections."""
        if self._wired:
            return
        from ..actions import VALID_TYPES

        self._actions.clear()
        self._projections.clear()
        for pack in self.ordered_packs():
            enabled = self._enabled[pack.name]
            pack.wire(economy, self.config, enabled=enabled)
            if not enabled:
                continue
            for spec in pack.actions():
                atype = str(spec.action_type)
                if atype in VALID_TYPES:
                    raise PackRegistrationError(
                        f"pack {pack.name!r} cannot override core action type {atype!r}"
                    )
                if atype in self._actions:
                    owner = self._actions[atype][0]
                    raise PackRegistrationError(
                        f"action type {atype!r} claimed by both {owner!r} and {pack.name!r}"
                    )
                self._actions[atype] = (pack.name, spec)
            for proj in pack.projections():
                pname = str(proj.name)
                if pname in self._projections:
                    owner = self._projections[pname][0]
                    raise PackRegistrationError(
                        f"projection {pname!r} claimed by both {owner!r} and {pack.name!r}"
                    )
                self._projections[pname] = (pack.name, proj)
        self._wired = True

    def action_spec(self, action_type: str) -> Optional[PackActionSpec]:
        entry = self._actions.get(str(action_type))
        return entry[1] if entry is not None else None

    def action_types(self) -> frozenset[str]:
        return frozenset(self._actions)

    def dispatch_action(
        self,
        economy: Any,
        tick: int,
        actor_id: int,
        action: dict[str, Any],
        phase: str = "EXECUTION",
    ) -> dict[str, Any]:
        atype = str(action.get("type") or "")
        spec = self.action_spec(atype)
        if spec is None:
            return {"ok": False, "reason": f"unknown pack action type: {atype}"}
        payload = dict(action)
        if spec.validator is not None:
            raw_payload = {k: v for k, v in action.items() if k != "type"}
            validated = spec.validator(raw_payload)
            payload = {**validated, "type": atype}
        return spec.handler(economy, tick, actor_id, payload, phase)

    def run_phase_hook(self, hook_name: str, economy: Any, *args: Any) -> None:
        """Invoke ``hook_name`` across all active packs in dependency order."""
        for pack in self.active_packs():
            hooks = pack.phase_hooks()
            fn = getattr(hooks, hook_name, None)
            if fn is not None:
                fn(economy, *args)

    def collect_context_slices(
        self,
        economy: Any,
        agent_row: Any,
        tick: int,
        context: dict[str, Any],
    ) -> dict[str, Any]:
        """Merge additive context slices from all active packs into ``context``."""
        added: dict[str, Any] = {}
        for pack in self.active_packs():
            piece = pack.build_context_slice(economy, agent_row, tick, context)
            if piece:
                for key, value in piece.items():
                    context[key] = value
                    added[key] = value
        return added

    def collect_prompt_slices(
        self,
        context: Mapping[str, Any],
    ) -> tuple[list[str], list[str]]:
        """Collect ``(system_suffixes, user_sections)`` from all active packs."""
        system_parts: list[str] = []
        user_parts: list[str] = []
        for pack in self.active_packs():
            sys_s, usr_s = pack.render_prompt_slice(context)
            if sys_s:
                system_parts.append(sys_s)
            if usr_s:
                user_parts.append(usr_s)
        return system_parts, user_parts

    def list_projections(self) -> list[str]:
        return sorted(self._projections)

    def build_projection(
        self,
        name: str,
        economy: Any,
        tick: Optional[int] = None,
    ) -> dict[str, Any]:
        entry = self._projections.get(str(name))
        if entry is None:
            raise KeyError(f"unknown pack projection: {name!r}")
        _, spec = entry
        return spec.builder(economy, tick)

    def metadata(self) -> list[PackMetadata]:
        out: list[PackMetadata] = []
        for pack in self.ordered_packs():
            out.append(
                PackMetadata(
                    name=pack.name,
                    version=str(pack.version),
                    enabled=self._enabled[pack.name],
                    depends_on=tuple(getattr(pack, "depends_on", ()) or ()),
                    action_types=tuple(s.action_type for s in pack.actions()),
                    projections=tuple(p.name for p in pack.projections()),
                    migration_versions=tuple(m.version for m in pack.migrations()),
                )
            )
        return out
