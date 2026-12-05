"""Constitutional Sandbox: declarative Governable Parameter Registry & immutable rule revisions.

Enables endogenous institutional evolution across Phase 2C Domain Packs inside strict
mathematical and zero-sum ledger conservation guardrails:

1. Every governable parameter is declared with explicit pack ownership, strict type,
   min/max bounds, optional single-revision step delta, minimum ``effective_lag_ticks``,
   and conservation-safety invariants.
2. Out-of-bounds, unknown, wrong-type, under-lagged, or non-conservation-safe rule
   proposals fail closed before any state mutation.
3. Enacted bills persist immutable ``rule_revisions`` rows (stamped with ``revision_sha256``),
   activate deterministically at exact ``enacted_tick + effective_lag_ticks``, verify
   zero-sum ledger reconciliation, and record full ``causal_links`` chains from
   lobbying DMs -> bill -> vote -> enactment -> rule revision -> macro shift.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import math
from typing import Any, Callable, Iterable, Literal, Mapping, Sequence

from engine.ledger import Ledger
from engine.store import Store

ValueKind = Literal["int", "float", "bool"]

CONSTITUTIONAL_REGISTRY_SCHEMA = "manyworld-constitutional-registry-v1"

# Mirrors causal/references.py PHASE_RANK and KIND_RANK to avoid engine -> causal import cycle.
_PHASE_RANK: dict[str, int] = {
    "GENESIS": 0,
    "NIGHT_CLOSE": 10,
    "INBOX_DELIVERY": 20,
    "COMMONS": 25,
    "MORNING": 30,
    "EXECUTION": 40,
    "MARKET": 50,
    "NEWSROOM": 60,
    "EVENING": 70,
    "MEMORY": 80,
    "FINALIZE": 90,
    "LLM": 95,
}
_KIND_RANK: dict[str, int] = {
    "message": 10,
    "event": 60,
    "ledger_transaction": 100,
}


class ConstitutionalInvariantError(RuntimeError):
    """Raised when applying a rule revision would violate zero-sum conservation or invariants."""


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _sha256_json(value: Any) -> str:
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


def _order_key(tick: int, phase: str, kind: str, numeric_id: int) -> str:
    phase_rank = _PHASE_RANK.get(phase, 40)
    kind_rank = _KIND_RANK[kind]
    return f"{int(tick):012d}:{phase_rank:03d}:{kind_rank:03d}:{int(numeric_id):020d}:{kind}"


@dataclass(frozen=True)
class GovernableParameter:
    """Declarative specification and guardrails for one governable institutional rule."""

    rule_key: str
    pack_name: str
    value_type: ValueKind
    default_value: int | float | bool
    min_value: int | float | None = None
    max_value: int | float | None = None
    max_step_delta: int | float | None = None
    min_effective_lag_ticks: int = 1
    conservation_safe: bool = True
    conservation_invariant: str = "Changes future rate/threshold only; preserves existing ledger balances."
    unit: str = ""
    description: str = ""
    conservation_validator: Callable[[Any, Any], bool] | None = None

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "rule_key": self.rule_key,
            "pack_name": self.pack_name,
            "value_type": self.value_type,
            "default_value": self.default_value,
            "min_value": self.min_value,
            "max_value": self.max_value,
            "max_step_delta": self.max_step_delta,
            "min_effective_lag_ticks": self.min_effective_lag_ticks,
            "conservation_safe": self.conservation_safe,
            "conservation_invariant": self.conservation_invariant,
            "unit": self.unit,
            "description": self.description,
        }


def default_governable_parameters() -> tuple[GovernableParameter, ...]:
    """Return the built-in Governable Parameter Registry across Phase 2C Domain Packs."""
    return (
        # ── Banking Domain Pack ──────────────────────────────────────────────
        GovernableParameter(
            rule_key="banking.reserve_requirement_bps",
            pack_name="banking",
            value_type="int",
            default_value=1000,
            min_value=500,
            max_value=5000,
            max_step_delta=2000,
            min_effective_lag_ticks=2,
            conservation_safe=True,
            conservation_invariant=(
                "Governs prospective depository reserve floor ratio only; never alters "
                "existing depositor balances or central-bank reserves."
            ),
            unit="bps",
            description="Minimum fractional-reserve requirement ratio for open depository banks (5%–50%).",
        ),
        # ── Labor, Firms & Fiscal Domain Pack ────────────────────────────────
        GovernableParameter(
            rule_key="tax_rate_bps",
            pack_name="labor_firms",
            value_type="int",
            default_value=1500,
            min_value=0,
            max_value=4500,
            max_step_delta=2500,
            min_effective_lag_ticks=1,
            conservation_safe=True,
            conservation_invariant=(
                "Governs future payroll tax withholding routed via double-entry ledger to sys:gov."
            ),
            unit="bps",
            description="Flat labor income tax withholding rate (0%–45%).",
        ),
        GovernableParameter(
            rule_key="unemployment_benefit_cents",
            pack_name="labor_firms",
            value_type="int",
            default_value=120_000,
            min_value=0,
            max_value=500_000,
            max_step_delta=300_000,
            min_effective_lag_ticks=1,
            conservation_safe=True,
            conservation_invariant=(
                "Governs future periodic unemployment disbursements routed via double-entry ledger from sys:gov."
            ),
            unit="cents",
            description="Periodic unemployment safety-net transfer per eligible citizen ($0–$5,000).",
        ),
        GovernableParameter(
            rule_key="competition.hhi_threshold",
            pack_name="labor_firms",
            value_type="float",
            default_value=1800.0,
            min_value=500.0,
            max_value=5000.0,
            max_step_delta=None,
            min_effective_lag_ticks=1,
            conservation_safe=True,
            conservation_invariant="Threshold for prospective merger review screening; zero ledger side effect.",
            unit="HHI",
            description="Post-merger market concentration HHI threshold triggering antitrust scrutiny.",
        ),
        GovernableParameter(
            rule_key="competition.delta_threshold",
            pack_name="labor_firms",
            value_type="float",
            default_value=100.0,
            min_value=10.0,
            max_value=1000.0,
            max_step_delta=None,
            min_effective_lag_ticks=1,
            conservation_safe=True,
            conservation_invariant="Delta-HHI screen for prospective mergers; zero ledger side effect.",
            unit="delta_HHI",
            description="Minimum HHI delta triggering antitrust review on proposed mergers.",
        ),
        GovernableParameter(
            rule_key="competition.agency_capacity",
            pack_name="labor_firms",
            value_type="float",
            default_value=1.0,
            min_value=0.25,
            max_value=4.0,
            max_step_delta=None,
            min_effective_lag_ticks=1,
            conservation_safe=True,
            conservation_invariant="Regulatory throughput multiplier; zero ledger side effect.",
            unit="x",
            description="Northstar Competition Commission review capacity multiplier.",
        ),
        GovernableParameter(
            rule_key="ai.mandatory_acquisition_disclosure",
            pack_name="labor_firms",
            value_type="bool",
            default_value=False,
            min_effective_lag_ticks=1,
            conservation_safe=True,
            conservation_invariant="Disclosure rule toggle; zero ledger side effect.",
            unit="flag",
            description="Requires mandatory public filing for frontier AI firm acquisitions.",
        ),
        GovernableParameter(
            rule_key="ai.interoperability_remedy",
            pack_name="labor_firms",
            value_type="bool",
            default_value=False,
            min_effective_lag_ticks=1,
            conservation_safe=True,
            conservation_invariant="Antitrust remedy toggle; zero ledger side effect.",
            unit="flag",
            description="Mandates interoperability remedies for dominant frontier AI operators.",
        ),
        # ── Cognition Domain Pack ────────────────────────────────────────────
        GovernableParameter(
            rule_key="cognition.flash_cost_cents",
            pack_name="cognition",
            value_type="int",
            default_value=5_000,
            min_value=1_000,
            max_value=100_000,
            max_step_delta=50_000,
            min_effective_lag_ticks=1,
            conservation_safe=True,
            conservation_invariant=(
                "Governs prospective flash compute subscription pricing settled via double-entry ledger to sys:compute."
            ),
            unit="cents",
            description="Subscription price for the Flash cognitive tier ($10–$1,000).",
        ),
        GovernableParameter(
            rule_key="cognition.premium_cap_fraction",
            pack_name="cognition",
            value_type="float",
            default_value=0.20,
            min_value=0.05,
            max_value=0.80,
            max_step_delta=0.40,
            min_effective_lag_ticks=1,
            conservation_safe=True,
            conservation_invariant="Governs prospective premium compute seat allocation cap; preserves all settled balances.",
            unit="ratio",
            description="Maximum population fraction eligible for subsidized/capped Premium compute seats.",
        ),
        GovernableParameter(
            rule_key="cognition.study_cost_cents",
            pack_name="cognition",
            value_type="int",
            default_value=5_000,
            min_value=500,
            max_value=50_000,
            max_step_delta=25_000,
            min_effective_lag_ticks=1,
            conservation_safe=True,
            conservation_invariant=(
                "Governs prospective study_skill tuition settled via double-entry ledger to sys:education."
            ),
            unit="cents",
            description="Tuition fee for formal skill study actions ($5–$500).",
        ),
        # ── Civic City Domain Pack ───────────────────────────────────────────
        GovernableParameter(
            rule_key="civic_city.permit_decision_sla_ticks",
            pack_name="civic_city",
            value_type="int",
            default_value=3,
            min_value=1,
            max_value=30,
            max_step_delta=15,
            min_effective_lag_ticks=1,
            conservation_safe=True,
            conservation_invariant="Governs prospective business permit decision SLA window; zero ledger mutation.",
            unit="ticks",
            description="Statutory deadline (in ticks) for civic agencies to decide filed business permits.",
        ),
        GovernableParameter(
            rule_key="civic_city.permit_application_fee_cents",
            pack_name="civic_city",
            value_type="int",
            default_value=2_500,
            min_value=0,
            max_value=50_000,
            max_step_delta=25_000,
            min_effective_lag_ticks=1,
            conservation_safe=True,
            conservation_invariant=(
                "Governs prospective permit filing fee routed via double-entry ledger to civic treasury."
            ),
            unit="cents",
            description="Civic filing fee for new business permit applications ($0–$500).",
        ),
        GovernableParameter(
            rule_key="civic_city.permit_office_capacity",
            pack_name="civic_city",
            value_type="int",
            default_value=6,
            min_value=1,
            max_value=50,
            max_step_delta=20,
            min_effective_lag_ticks=1,
            conservation_safe=True,
            conservation_invariant="Governs prospective daily civic office appointment capacity; zero ledger side effect.",
            unit="slots",
            description="Daily permit appointment throughput capacity for civic offices.",
        ),
        # ── Communications Domain Pack ───────────────────────────────────────
        GovernableParameter(
            rule_key="communications.unseal_lag_ticks",
            pack_name="communications",
            value_type="int",
            default_value=3,
            min_value=1,
            max_value=90,
            max_step_delta=30,
            min_effective_lag_ticks=2,
            conservation_safe=True,
            conservation_invariant=(
                "Governs prospective public unsealing lag ticks; never alters financial ledgers."
            ),
            unit="ticks",
            description="Public disclosure lag (in ticks) for delayed unsealing of private backchannels.",
        ),
    )


class GovernableParameterRegistry:
    """Fail-closed registry validating constitutional parameter proposals across Domain Packs."""

    def __init__(self, parameters: Iterable[GovernableParameter] | None = None) -> None:
        self._params: dict[str, GovernableParameter] = {}
        for param in (
            default_governable_parameters() if parameters is None else parameters
        ):
            self.register(param)

    def register(self, param: GovernableParameter) -> None:
        key = str(param.rule_key).strip()
        if not key:
            raise ValueError("GovernableParameter.rule_key must be non-empty")
        if param.min_effective_lag_ticks < 1:
            raise ValueError(f"{key}: min_effective_lag_ticks must be >= 1")
        if key in self._params:
            raise ValueError(f"duplicate governable parameter registration: {key!r}")
        self._params[key] = param

    def get(self, rule_key: str) -> GovernableParameter | None:
        return self._params.get(rule_key)

    def keys(self) -> frozenset[str]:
        return frozenset(self._params.keys())

    def all_parameters(self) -> tuple[GovernableParameter, ...]:
        return tuple(self._params[k] for k in sorted(self._params))

    def by_pack(self, pack_name: str) -> tuple[GovernableParameter, ...]:
        return tuple(
            p for p in self.all_parameters() if p.pack_name == pack_name
        )

    def describe(self) -> dict[str, Any]:
        return {
            "schema": CONSTITUTIONAL_REGISTRY_SCHEMA,
            "parameter_count": len(self._params),
            "packs": sorted({p.pack_name for p in self._params.values()}),
            "parameters": [p.to_public_dict() for p in self.all_parameters()],
        }

    def validate_proposal(
        self,
        rule_key: str,
        proposed_value: Any,
        *,
        current_value: Any = None,
        effective_lag_ticks: int | None = None,
        enforce_step_delta: bool = True,
    ) -> tuple[bool, str | None, Any]:
        """Validate one proposed parameter shift. Fails closed on any invariant violation."""
        param = self._params.get(rule_key)
        if param is None:
            return False, f"ungovernable or unsupported policy rule: {rule_key}", None
        if not param.conservation_safe:
            return (
                False,
                f"rule {rule_key} is not conservation-safe and cannot be enacted endogenously",
                None,
            )

        # 1. Strict type validation (never accept bool as int/float or NaN/Inf).
        normalized: int | float | bool
        if param.value_type == "bool":
            if not isinstance(proposed_value, bool):
                return False, f"{rule_key} must be boolean", None
            normalized = bool(proposed_value)
        elif param.value_type == "int":
            if isinstance(proposed_value, bool) or not isinstance(proposed_value, (int, float)):
                return False, f"{rule_key} must be an integer", None
            if isinstance(proposed_value, float):
                if not math.isfinite(proposed_value) or not proposed_value.is_integer():
                    return False, f"{rule_key} must be a finite integer", None
            normalized = int(proposed_value)
        else:
            if isinstance(proposed_value, bool) or not isinstance(proposed_value, (int, float)):
                return False, f"{rule_key} must be numeric", None
            fval = float(proposed_value)
            if not math.isfinite(fval):
                return False, f"{rule_key} must be finite", None
            normalized = fval

        # 2. Constitutional min/max bounds.
        if param.value_type in {"int", "float"}:
            num_val = float(normalized)
            if param.min_value is not None and num_val < float(param.min_value):
                return (
                    False,
                    f"{rule_key}={normalized} is below constitutional minimum {param.min_value}",
                    None,
                )
            if param.max_value is not None and num_val > float(param.max_value):
                return (
                    False,
                    f"{rule_key}={normalized} exceeds constitutional maximum {param.max_value}",
                    None,
                )
            if (
                enforce_step_delta
                and param.max_step_delta is not None
                and current_value is not None
                and not isinstance(current_value, bool)
                and isinstance(current_value, (int, float))
                and math.isfinite(float(current_value))
            ):
                delta = abs(num_val - float(current_value))
                if delta > float(param.max_step_delta) + 1e-9:
                    return (
                        False,
                        f"{rule_key} step delta {delta:g} exceeds constitutional max_step_delta {param.max_step_delta}",
                        None,
                    )

        # 3. Minimum constitutional effective lag check.
        if effective_lag_ticks is not None:
            if isinstance(effective_lag_ticks, bool) or not isinstance(effective_lag_ticks, int):
                return False, "effective_lag_ticks must be an integer", None
            if effective_lag_ticks < param.min_effective_lag_ticks:
                return (
                    False,
                    f"{rule_key} requires effective_lag_ticks >= {param.min_effective_lag_ticks} "
                    f"(got {effective_lag_ticks})",
                    None,
                )

        # 4. Optional custom conservation-safety validator.
        if param.conservation_validator is not None:
            try:
                ok = bool(param.conservation_validator(normalized, current_value))
            except Exception:
                ok = False
            if not ok:
                return (
                    False,
                    f"{rule_key}={normalized} failed constitutional conservation check",
                    None,
                )

        return True, None, normalized

    def validate_changes(
        self,
        changes: Mapping[str, Any],
        *,
        current_values: Mapping[str, Any] | None = None,
        effective_lag_ticks: int | None = None,
        enforce_step_delta: bool = True,
    ) -> tuple[str | None, dict[str, Any]]:
        if not isinstance(changes, Mapping) or not changes:
            return "policy_changes must be a non-empty mapping", {}
        normalized: dict[str, Any] = {}
        cur_map = current_values or {}
        for key in sorted(changes):
            ok, err, value = self.validate_proposal(
                str(key),
                changes[key],
                current_value=cur_map.get(str(key)),
                effective_lag_ticks=effective_lag_ticks,
                enforce_step_delta=enforce_step_delta,
            )
            if not ok:
                return err, {}
            normalized[str(key)] = value
        return None, normalized

    def required_lag_for(self, rule_keys: Iterable[str], requested_lag: int = 1) -> int:
        min_lag = max(1, int(requested_lag))
        for key in rule_keys:
            param = self._params.get(key)
            if param is not None:
                min_lag = max(min_lag, int(param.min_effective_lag_ticks))
        return min_lag


class ConstitutionalSandbox:
    """Applies, audits, and traces bounded institutional rule revisions across Domain Packs."""

    def __init__(self, registry: GovernableParameterRegistry | None = None) -> None:
        self.registry = registry or GovernableParameterRegistry()

    @staticmethod
    def _has_table(store: Store, name: str) -> bool:
        return (
            store.query_one(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
            )
            is not None
        )

    def has_pending_revisions(self, store: Store) -> bool:
        if not self._has_table(store, "rule_revisions"):
            return False
        return (
            store.query_one(
                "SELECT 1 FROM rule_revisions WHERE status='pending' LIMIT 1"
            )
            is not None
        )

    def current_value(
        self, store: Store, rule_key: str, *, economy: Any = None
    ) -> Any:
        """Read the authoritative active value of a governable parameter."""
        if self._has_table(store, "rule_revisions"):
            row = store.query_one(
                "SELECT new_value_json FROM rule_revisions "
                "WHERE rule_key=? AND status='active' "
                "ORDER BY applied_tick DESC, effective_tick DESC, id DESC LIMIT 1",
                (rule_key,),
            )
            if row is not None:
                return json.loads(row["new_value_json"])

        if rule_key in {"tax_rate_bps", "unemployment_benefit_cents"}:
            val = store.scalar(
                "SELECT value FROM metrics WHERE name=? ORDER BY tick DESC, id DESC LIMIT 1",
                (rule_key,),
            )
            if val is not None:
                return int(round(float(val)))
        elif rule_key == "banking.reserve_requirement_bps":
            val = store.scalar(
                "SELECT reserve_requirement_bps FROM banks WHERE status='open' ORDER BY id LIMIT 1"
            )
            if val is not None:
                return int(val)
        elif rule_key == "competition.agency_capacity":
            val = store.scalar(
                "SELECT capacity FROM agencies WHERE name='Northstar Competition Commission' LIMIT 1"
            )
            if val is not None:
                return float(val)
        elif rule_key == "cognition.flash_cost_cents" and economy is not None and getattr(economy, "cognition", None):
            return int(economy.cognition.p.get("flash_cost_cents", 5_000))
        elif rule_key == "cognition.premium_cap_fraction" and economy is not None and getattr(economy, "cognition", None):
            return float(economy.cognition.p.get("premium_cap_fraction", 0.20))
        elif rule_key == "cognition.study_cost_cents" and economy is not None and getattr(economy, "cognition", None):
            return int(economy.cognition.p.get("study_cost_cents", 5_000))
        elif rule_key == "civic_city.permit_decision_sla_ticks" and economy is not None and getattr(economy, "city", None):
            return int(getattr(economy.city, "decision_sla_ticks", 3))
        elif rule_key == "civic_city.permit_application_fee_cents" and economy is not None and getattr(economy, "city", None):
            return int(getattr(economy.city, "application_fee_cents", 2_500))
        elif rule_key == "civic_city.permit_office_capacity" and economy is not None and getattr(economy, "city", None):
            return int(getattr(economy.city, "office_capacity", 6))
        elif rule_key == "communications.unseal_lag_ticks":
            meta = store.get_meta()
            if meta is not None:
                cfg = json.loads(meta["config_json"] or "{}")
                raw = (cfg.get("communications") or {}).get("unseal_lag_ticks")
                if raw is not None:
                    return int(raw)

        # Fallback to active policy_rules row or declared default.
        pr = store.query_one(
            "SELECT value_json FROM policy_rules WHERE rule_key=? AND status='active' "
            "ORDER BY effective_tick DESC, id DESC LIMIT 1",
            (rule_key,),
        )
        if pr is not None:
            return json.loads(pr["value_json"])
        param = self.registry.get(rule_key)
        return param.default_value if param is not None else None

    def projected_value_before(
        self,
        store: Store,
        rule_key: str,
        *,
        effective_tick: int,
        economy: Any = None,
    ) -> Any:
        """Return the value that will be active right before a new revision activates at ``effective_tick``."""
        if self._has_table(store, "rule_revisions"):
            pending_prev = store.query_one(
                "SELECT new_value_json FROM rule_revisions "
                "WHERE rule_key=? AND status='pending' AND effective_tick<=? "
                "ORDER BY effective_tick DESC, id DESC LIMIT 1",
                (rule_key, int(effective_tick)),
            )
            if pending_prev is not None:
                return json.loads(pending_prev["new_value_json"])
        return self.current_value(store, rule_key, economy=economy)

    def validate_scheduled_changes(
        self,
        store: Store,
        changes: Mapping[str, Any],
        *,
        effective_lag_ticks: int | None = None,
        effective_tick: int | None = None,
        enforce_step_delta: bool = True,
        economy: Any = None,
    ) -> tuple[str | None, dict[str, Any], dict[str, Any]]:
        """Validate proposed changes against both active/pending predecessors and scheduled successors."""
        if not isinstance(changes, Mapping) or not changes:
            return "policy_changes must be a non-empty mapping", {}, {}
        predecessors: dict[str, Any] = {}
        for key in sorted(changes):
            if effective_tick is not None:
                predecessors[str(key)] = self.projected_value_before(
                    store, str(key), effective_tick=int(effective_tick), economy=economy
                )
            else:
                predecessors[str(key)] = self.current_value(
                    store, str(key), economy=economy
                )
        err, normalized = self.registry.validate_changes(
            changes,
            current_values=predecessors,
            effective_lag_ticks=effective_lag_ticks,
            enforce_step_delta=enforce_step_delta,
        )
        if err:
            return err, {}, {}
        if (
            enforce_step_delta
            and effective_tick is not None
            and self._has_table(store, "rule_revisions")
        ):
            for key, new_val in sorted(normalized.items()):
                param = self.registry.get(key)
                if param is None or param.max_step_delta is None or param.value_type == "bool":
                    continue
                next_pending = store.query_one(
                    "SELECT id, effective_tick, new_value_json FROM rule_revisions "
                    "WHERE rule_key=? AND status='pending' AND effective_tick>? "
                    "ORDER BY effective_tick ASC, id ASC LIMIT 1",
                    (key, int(effective_tick)),
                )
                if next_pending is not None:
                    succ_val = json.loads(next_pending["new_value_json"])
                    if not isinstance(succ_val, bool) and isinstance(succ_val, (int, float)):
                        delta = abs(float(succ_val) - float(new_val))
                        if delta > float(param.max_step_delta) + 1e-9:
                            return (
                                f"{key}={new_val} at tick {int(effective_tick)} would cause scheduled "
                                f"revision #{int(next_pending['id'])} (tick {int(next_pending['effective_tick'])}, "
                                f"value {succ_val}) to exceed constitutional max_step_delta {param.max_step_delta}",
                                {},
                                {},
                            )
        return None, normalized, predecessors

    def _insert_causal_link(
        self,
        store: Store,
        *,
        source_kind: str,
        source_id: int,
        source_tick: int,
        source_phase: str,
        target_kind: str,
        target_id: int,
        target_tick: int,
        target_phase: str,
        relation: str,
        created_tick: int,
        provenance: dict[str, Any],
        evidence: dict[str, Any] | None = None,
    ) -> None:
        if not self._has_table(store, "causal_links"):
            return
        if source_kind == target_kind and int(source_id) == int(target_id):
            return
        src_ok = _order_key(source_tick, source_phase, source_kind, int(source_id))
        tgt_ok = _order_key(target_tick, target_phase, target_kind, int(target_id))
        if src_ok >= tgt_ok:
            return
        link_tick = max(int(created_tick), int(source_tick), int(target_tick))
        prov_json = _canonical_json(provenance)
        ev_json = _canonical_json(evidence or {})
        identity = {
            "source": {
                "kind": source_kind,
                "id": str(int(source_id)),
                "tick": int(source_tick),
                "order_key": src_ok,
            },
            "target": {
                "kind": target_kind,
                "id": str(int(target_id)),
                "tick": int(target_tick),
                "order_key": tgt_ok,
            },
            "relation": relation,
            "authority": "engine",
            "actor_agent_id": 0,
            "confidence": float(1.0).hex(),
            "method": "",
            "model_call_id": 0,
            "provenance": prov_json,
            "evidence": ev_json,
        }
        dedupe_key = hashlib.sha256(_canonical_json(identity).encode("utf-8")).hexdigest()
        store.execute(
            "INSERT OR IGNORE INTO causal_links ("
            "dedupe_key,created_tick,source_kind,source_id,source_tick,source_order_key,"
            "target_kind,target_id,target_tick,target_order_key,relation,authority,"
            "actor_agent_id,confidence,method,model_call_id,provenance_json,evidence_json"
            ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,NULL,1.0,NULL,NULL,?,?)",
            (
                dedupe_key,
                link_tick,
                source_kind,
                str(int(source_id)),
                int(source_tick),
                src_ok,
                target_kind,
                str(int(target_id)),
                int(target_tick),
                tgt_ok,
                relation,
                "engine",
                prov_json,
                ev_json,
            ),
        )

    def _event_meta(self, store: Store, event_id: int | None) -> tuple[int, str] | None:
        if event_id is None or int(event_id) <= 0:
            return None
        row = store.query_one(
            "SELECT tick, phase FROM events WHERE id=?", (int(event_id),)
        )
        if row is None:
            return None
        return int(row["tick"]), str(row["phase"] or "EXECUTION")

    def _message_meta(self, store: Store, message_id: int) -> tuple[int, str] | None:
        if not self._has_table(store, "comm_messages"):
            return None
        row = store.query_one(
            "SELECT created_tick, deliver_at_tick FROM comm_messages WHERE id=?",
            (int(message_id),),
        )
        if row is None:
            return None
        return int(row["created_tick"]), "INBOX_DELIVERY"

    def record_enacted_revisions(
        self,
        store: Store,
        *,
        tick: int,
        bill_id: int | None,
        policy_changes: Mapping[str, Any],
        policy_rule_ids: Mapping[str, int] | None = None,
        effective_lag_ticks: int,
        action_type: str,
        actor_id: int | None,
        introduced_event_id: int | None = None,
        vote_event_id: int | None = None,
        enacted_event_id: int | None = None,
        lobbying_message_ids: Sequence[int] = (),
        economy: Any = None,
    ) -> list[dict[str, Any]]:
        """Persist immutable pending rule_revisions rows + enactment causal spine."""
        if not self._has_table(store, "rule_revisions"):
            return []
        lag = int(effective_lag_ticks)
        if lag < 1:
            raise ConstitutionalInvariantError("effective_lag_ticks must be >= 1")
        effective_tick = int(tick) + lag
        err, normalized, cur_values = self.validate_scheduled_changes(
            store,
            policy_changes,
            effective_lag_ticks=lag,
            effective_tick=effective_tick,
            enforce_step_delta=True,
            economy=economy,
        )
        if err:
            raise ConstitutionalInvariantError(err)

        clean_msg_ids = sorted({int(m) for m in lobbying_message_ids if int(m) > 0})
        created: list[dict[str, Any]] = []

        # Link legislative causal spine up to enactment:
        # lobbying DM -> bill_introduced (or earliest causally subsequent stage)
        #             -> bill_vote_passed -> bill_enacted
        intro_meta = self._event_meta(store, introduced_event_id)
        vote_meta = self._event_meta(store, vote_event_id)
        enact_meta = self._event_meta(store, enacted_event_id)

        milestone_targets: list[tuple[int, int, str, str]] = []
        if intro_meta is not None and introduced_event_id is not None:
            milestone_targets.append((int(introduced_event_id), intro_meta[0], intro_meta[1], "lobby_to_bill"))
        if vote_meta is not None and vote_event_id is not None:
            milestone_targets.append((int(vote_event_id), vote_meta[0], vote_meta[1], "lobby_to_vote"))
        if enact_meta is not None and enacted_event_id is not None:
            milestone_targets.append((int(enacted_event_id), enact_meta[0], enact_meta[1], "lobby_to_enact"))

        for msg_id in clean_msg_ids:
            m_meta = self._message_meta(store, msg_id)
            if m_meta is None:
                continue
            msg_ok = _order_key(m_meta[0], m_meta[1], "message", msg_id)
            for tgt_id, tgt_tick, tgt_phase, step_name in milestone_targets:
                tgt_ok = _order_key(tgt_tick, tgt_phase, "event", tgt_id)
                if msg_ok < tgt_ok:
                    self._insert_causal_link(
                        store,
                        source_kind="message",
                        source_id=msg_id,
                        source_tick=m_meta[0],
                        source_phase=m_meta[1],
                        target_kind="event",
                        target_id=tgt_id,
                        target_tick=tgt_tick,
                        target_phase=tgt_phase,
                        relation="triggered",
                        created_tick=tick,
                        provenance={"module": "constitutional_sandbox", "step": step_name},
                        evidence={"bill_id": bill_id, "message_id": msg_id},
                    )
                    break
        if intro_meta is not None and vote_meta is not None:
            self._insert_causal_link(
                store,
                source_kind="event",
                source_id=int(introduced_event_id),  # type: ignore[arg-type]
                source_tick=intro_meta[0],
                source_phase=intro_meta[1],
                target_kind="event",
                target_id=int(vote_event_id),  # type: ignore[arg-type]
                target_tick=vote_meta[0],
                target_phase=vote_meta[1],
                relation="triggered",
                created_tick=tick,
                provenance={"module": "constitutional_sandbox", "step": "bill_to_vote"},
                evidence={"bill_id": bill_id},
            )
        if vote_meta is not None and enact_meta is not None:
            self._insert_causal_link(
                store,
                source_kind="event",
                source_id=int(vote_event_id),  # type: ignore[arg-type]
                source_tick=vote_meta[0],
                source_phase=vote_meta[1],
                target_kind="event",
                target_id=int(enacted_event_id),  # type: ignore[arg-type]
                target_tick=enact_meta[0],
                target_phase=enact_meta[1],
                relation="triggered",
                created_tick=tick,
                provenance={"module": "constitutional_sandbox", "step": "vote_to_enact"},
                evidence={"bill_id": bill_id, "action_type": action_type},
            )
        elif intro_meta is not None and enact_meta is not None:
            self._insert_causal_link(
                store,
                source_kind="event",
                source_id=int(introduced_event_id),  # type: ignore[arg-type]
                source_tick=intro_meta[0],
                source_phase=intro_meta[1],
                target_kind="event",
                target_id=int(enacted_event_id),  # type: ignore[arg-type]
                target_tick=enact_meta[0],
                target_phase=enact_meta[1],
                relation="triggered",
                created_tick=tick,
                provenance={"module": "constitutional_sandbox", "step": "bill_to_enact"},
                evidence={"bill_id": bill_id, "action_type": action_type},
            )

        for rule_key, new_val in sorted(normalized.items()):
            param = self.registry.get(rule_key)
            assert param is not None
            prev_val = cur_values.get(rule_key)
            raw_seq = store.scalar(
                "SELECT COALESCE(MAX(id), 0) + 1 FROM rule_revisions", default=1
            )
            next_seq = int(raw_seq if raw_seq is not None else 1)
            revision_key = f"rev-{next_seq:04d}-t{int(tick)}-{rule_key}"
            commitment = {
                "revision_key": revision_key,
                "pack_name": param.pack_name,
                "rule_key": rule_key,
                "bill_id": bill_id,
                "previous_value": prev_val,
                "new_value": new_val,
                "enacted_tick": int(tick),
                "effective_lag_ticks": lag,
                "effective_tick": effective_tick,
                "enacting_action_type": action_type,
                "enacted_by_agent_id": actor_id,
                "lobbying_message_ids": clean_msg_ids,
            }
            revision_sha = _sha256_json(commitment)
            pr_id = (policy_rule_ids or {}).get(rule_key)
            rev_id = store.insert(
                "rule_revisions",
                revision_key=revision_key,
                pack_name=param.pack_name,
                rule_key=rule_key,
                bill_id=bill_id,
                policy_rule_id=pr_id,
                previous_value_json=_canonical_json(prev_val) if prev_val is not None else None,
                new_value_json=_canonical_json(new_val),
                enacted_tick=int(tick),
                effective_lag_ticks=lag,
                effective_tick=effective_tick,
                applied_tick=None,
                status="pending",
                conservation_checked=1,
                bounds_checked=1,
                enacting_action_type=action_type,
                enacted_by_agent_id=actor_id,
                introduced_event_id=introduced_event_id,
                vote_event_id=vote_event_id,
                enacted_event_id=enacted_event_id,
                applied_event_id=None,
                lobbying_message_ids_json=_canonical_json(clean_msg_ids),
                revision_sha256=revision_sha,
                metadata_json=_canonical_json(
                    {
                        "unit": param.unit,
                        "conservation_invariant": param.conservation_invariant,
                    }
                ),
            )
            created.append({
                "id": rev_id,
                "revision_key": revision_key,
                "pack_name": param.pack_name,
                "rule_key": rule_key,
                "previous_value": prev_val,
                "new_value": new_val,
                "enacted_tick": int(tick),
                "effective_lag_ticks": lag,
                "effective_tick": effective_tick,
                "revision_sha256": revision_sha,
            })
        return created

    def _apply_parameter_effect(
        self,
        store: Store,
        tick: int,
        rule_key: str,
        value: Any,
        *,
        economy: Any = None,
        record_metrics: bool = True,
    ) -> dict[str, Any]:
        """Apply one validated constitutional parameter to its owning Domain Pack subsystem."""
        applied_detail: dict[str, Any] = {"rule_key": rule_key, "value": value}
        if rule_key == "banking.reserve_requirement_bps":
            bps = int(value)
            store.execute(
                "UPDATE banks SET reserve_requirement_bps=? WHERE status='open'",
                (bps,),
            )
            if record_metrics:
                store.record_metric(tick, "reserve_requirement_bps", float(bps))
            applied_detail["target"] = "banks.reserve_requirement_bps"
        elif rule_key in {"tax_rate_bps", "unemployment_benefit_cents"}:
            if record_metrics:
                fval = float(value)
                exists = store.query_one(
                    "SELECT 1 FROM metrics WHERE tick=? AND name=? AND value=? LIMIT 1",
                    (int(tick), rule_key, fval),
                )
                if exists is None:
                    store.record_metric(tick, rule_key, fval)
            applied_detail["target"] = f"metrics.{rule_key}"
        elif rule_key == "competition.agency_capacity":
            store.execute(
                "UPDATE agencies SET capacity=? WHERE name='Northstar Competition Commission'",
                (float(value),),
            )
            applied_detail["target"] = "agencies.capacity"
        elif rule_key == "cognition.flash_cost_cents":
            if economy is not None and getattr(economy, "cognition", None) is not None:
                economy.cognition.p["flash_cost_cents"] = int(value)
            applied_detail["target"] = "cognition.flash_cost_cents"
        elif rule_key == "cognition.premium_cap_fraction":
            if economy is not None and getattr(economy, "cognition", None) is not None:
                economy.cognition.p["premium_cap_fraction"] = float(value)
            applied_detail["target"] = "cognition.premium_cap_fraction"
        elif rule_key == "cognition.study_cost_cents":
            if economy is not None and getattr(economy, "cognition", None) is not None:
                economy.cognition.p["study_cost_cents"] = int(value)
            applied_detail["target"] = "cognition.study_cost_cents"
        elif rule_key == "civic_city.permit_decision_sla_ticks":
            if economy is not None and getattr(economy, "city", None) is not None:
                economy.city.decision_sla_ticks = int(value)
            applied_detail["target"] = "city.decision_sla_ticks"
        elif rule_key == "civic_city.permit_application_fee_cents":
            if economy is not None and getattr(economy, "city", None) is not None:
                economy.city.application_fee_cents = int(value)
            applied_detail["target"] = "city.application_fee_cents"
        elif rule_key == "civic_city.permit_office_capacity":
            if economy is not None and getattr(economy, "city", None) is not None:
                economy.city.office_capacity = int(value)
            if self._has_table(store, "places"):
                store.execute(
                    "UPDATE places SET capacity=? WHERE kind='licensing_office' AND active=1",
                    (int(value),),
                )
                if self._has_table(store, "agencies"):
                    store.execute(
                        "UPDATE agencies SET capacity=? WHERE id IN ("
                        "SELECT owner_id FROM places WHERE kind='licensing_office' "
                        "AND active=1 AND owner_type='agency' AND owner_id IS NOT NULL)",
                        (float(value),),
                    )
            applied_detail["target"] = "places.capacity"
        elif rule_key == "communications.unseal_lag_ticks":
            if economy is not None and isinstance(getattr(economy, "config", None), dict):
                economy.config.setdefault("communications", {})["unseal_lag_ticks"] = int(value)
            applied_detail["target"] = "communications.unseal_lag_ticks"

        if record_metrics and not isinstance(value, bool) and isinstance(value, (int, float)):
            store.record_metric(tick, f"rule_param:{rule_key}", float(value))
        elif record_metrics and isinstance(value, bool):
            store.record_metric(tick, f"rule_param:{rule_key}", 1.0 if value else 0.0)
        return applied_detail

    def apply_due_revisions(
        self,
        store: Store,
        tick: int,
        *,
        economy: Any = None,
        ledger: Ledger | None = None,
    ) -> list[dict[str, Any]]:
        """Activate all pending rule_revisions with effective_tick <= tick deterministically."""
        if not self._has_table(store, "rule_revisions"):
            return []
        due_rows = store.query(
            "SELECT * FROM rule_revisions "
            "WHERE status='pending' AND effective_tick<=? "
            "ORDER BY effective_tick ASC, id ASC",
            (int(tick),),
        )
        if not due_rows:
            return []

        activated: list[dict[str, Any]] = []
        active_ledger = ledger or (getattr(economy, "ledger", None) if economy is not None else None)
        for row in due_rows:
            rev_id = int(row["id"])
            rule_key = str(row["rule_key"])
            new_val = json.loads(row["new_value_json"])
            prev_val = (
                json.loads(row["previous_value_json"])
                if row["previous_value_json"] is not None
                else None
            )
            bill_id = int(row["bill_id"]) if row["bill_id"] is not None else None
            live_prev_val = self.current_value(store, rule_key, economy=economy)
            effective_prev_val = live_prev_val if live_prev_val is not None else prev_val

            # Re-verify bounds, step limits against live active value, and conservation invariants.
            ok, err, normalized = self.registry.validate_proposal(
                rule_key,
                new_val,
                current_value=effective_prev_val,
                effective_lag_ticks=int(row["effective_lag_ticks"]),
                enforce_step_delta=True,
            )
            if not ok:
                raise ConstitutionalInvariantError(
                    f"refused to activate invalid rule_revision #{rev_id} ({rule_key}): {err}"
                )

            store.execute(
                "UPDATE rule_revisions SET status='superseded' "
                "WHERE rule_key=? AND status='active' AND id<>?",
                (rule_key, rev_id),
            )
            subject_type = "bill" if bill_id is not None else "government"
            subject_id = bill_id if bill_id is not None else 1
            policy_rule_id = (
                int(row["policy_rule_id"]) if row["policy_rule_id"] is not None else None
            )
            if policy_rule_id is not None and self._has_table(store, "policy_rules"):
                pr_row = store.query_one(
                    "SELECT id, status, bill_id FROM policy_rules WHERE id=?",
                    (policy_rule_id,),
                )
                if pr_row is not None and str(pr_row["status"]) == "pending":
                    store.update("policy_rules", policy_rule_id, status="active")
                    store.log_event(
                        tick,
                        "policy_rule_effective",
                        {
                            "policy_rule_id": policy_rule_id,
                            "rule_key": rule_key,
                            "value": normalized,
                            "bill_id": pr_row["bill_id"],
                        },
                        phase="NIGHT_CLOSE",
                        subject_type=subject_type,
                        subject_id=subject_id,
                        importance=3.5,
                    )
            effect = self._apply_parameter_effect(
                store, tick, rule_key, normalized, economy=economy, record_metrics=True
            )

            # Verify zero-sum ledger conservation immediately after regime transition.
            if active_ledger is not None:
                reconciled, detail = active_ledger.reconcile()
                if not reconciled:
                    raise ConstitutionalInvariantError(
                        f"zero-sum ledger conservation failed after applying {rule_key}: {detail}"
                    )

            applied_event_id = store.log_event(
                tick,
                "rule_revision_effective",
                {
                    "revision_id": rev_id,
                    "revision_key": str(row["revision_key"]),
                    "pack_name": str(row["pack_name"]),
                    "rule_key": rule_key,
                    "bill_id": bill_id,
                    "previous_value": effective_prev_val,
                    "new_value": normalized,
                    "enacted_tick": int(row["enacted_tick"]),
                    "effective_lag_ticks": int(row["effective_lag_ticks"]),
                    "effective_tick": int(row["effective_tick"]),
                    "revision_sha256": str(row["revision_sha256"]),
                    **effect,
                },
                phase="NIGHT_CLOSE",
                subject_type=subject_type,
                subject_id=subject_id,
                importance=4.0,
            )
            store.update(
                "rule_revisions",
                rev_id,
                status="active",
                applied_tick=int(tick),
                applied_event_id=applied_event_id,
            )

            # Causal link: bill_enacted -> rule_revision_effective
            enacted_eid = int(row["enacted_event_id"]) if row["enacted_event_id"] is not None else None
            enact_meta = self._event_meta(store, enacted_eid)
            if enact_meta is not None:
                self._insert_causal_link(
                    store,
                    source_kind="event",
                    source_id=int(enacted_eid),  # type: ignore[arg-type]
                    source_tick=enact_meta[0],
                    source_phase=enact_meta[1],
                    target_kind="event",
                    target_id=applied_event_id,
                    target_tick=int(tick),
                    target_phase="NIGHT_CLOSE",
                    relation="triggered",
                    created_tick=int(tick),
                    provenance={"module": "constitutional_sandbox", "step": "enact_to_effective"},
                    evidence={"revision_id": rev_id, "rule_key": rule_key},
                )

            # Emit macro-shift observation event and link rule_revision_effective -> constitutional_macro_shift.
            macro_snapshot = {
                "revision_id": rev_id,
                "revision_key": str(row["revision_key"]),
                "pack_name": str(row["pack_name"]),
                "rule_key": rule_key,
                "previous_value": effective_prev_val,
                "new_value": normalized,
                "tax_rate_bps": store.metric_latest("tax_rate_bps", 0.0),
                "unemployment_benefit_cents": store.metric_latest("unemployment_benefit_cents", 0.0),
                "reserve_requirement_bps": store.metric_latest("reserve_requirement_bps", 1000.0),
                "gdp_proxy": store.metric_latest("gdp_proxy", 0.0),
                "gov_balance": store.metric_latest("gov_balance", 0.0),
            }
            macro_event_id = store.log_event(
                tick,
                "constitutional_macro_shift",
                macro_snapshot,
                phase="NIGHT_CLOSE",
                subject_type="government",
                subject_id=1,
                importance=3.2,
            )
            self._insert_causal_link(
                store,
                source_kind="event",
                source_id=applied_event_id,
                source_tick=int(tick),
                source_phase="NIGHT_CLOSE",
                target_kind="event",
                target_id=macro_event_id,
                target_tick=int(tick),
                target_phase="NIGHT_CLOSE",
                relation="triggered",
                created_tick=int(tick),
                provenance={"module": "constitutional_sandbox", "step": "effective_to_macro_shift"},
                evidence={"revision_id": rev_id, "rule_key": rule_key},
            )

            activated.append({
                "id": rev_id,
                "revision_key": str(row["revision_key"]),
                "pack_name": str(row["pack_name"]),
                "rule_key": rule_key,
                "new_value": normalized,
                "applied_tick": int(tick),
                "applied_event_id": applied_event_id,
                "macro_event_id": macro_event_id,
            })

        return activated

    @staticmethod
    def _multiverse_fork_overrides(store: Store, economy: Any) -> tuple[int | None, set[str]]:
        """Identify rule_keys overridden at a multiverse fork point so inherited revisions never clobber them."""
        cfg = getattr(economy, "config", None) if economy is not None else None
        if not isinstance(cfg, Mapping):
            meta = store.get_meta()
            cfg = json.loads(meta["config_json"] or "{}") if meta is not None else {}
        mv = cfg.get("multiverse") if isinstance(cfg, Mapping) else None
        if not isinstance(mv, Mapping):
            return None, set()
        raw_tick = mv.get("fork_tick")
        if raw_tick is None or isinstance(raw_tick, bool):
            return None, set()
        try:
            fork_tick = int(raw_tick)
        except (TypeError, ValueError):
            return None, set()
        overrides = mv.get("policy_overrides")
        if not isinstance(overrides, Mapping):
            return fork_tick, set()
        mapping = {
            ("banks", "reserve_requirement_bps"): "banking.reserve_requirement_bps",
            ("government", "tax_rate_bps"): "tax_rate_bps",
            ("government", "unemployment_benefit_cents"): "unemployment_benefit_cents",
            ("cognition", "flash_cost_cents"): "cognition.flash_cost_cents",
            ("cognition", "premium_cap_fraction"): "cognition.premium_cap_fraction",
            ("cognition", "study_cost_cents"): "cognition.study_cost_cents",
            ("communications", "unseal_lag_ticks"): "communications.unseal_lag_ticks",
        }
        overridden: set[str] = set()
        for (section, field), rule_key in mapping.items():
            sec = overrides.get(section)
            if isinstance(sec, Mapping) and field in sec:
                overridden.add(rule_key)
        return fork_tick, overridden

    def sync_active_revisions(self, store: Store, economy: Any) -> int:
        """Idempotently reapply active rule_revisions to live subsystems on resume/reload."""
        if not self._has_table(store, "rule_revisions"):
            return 0
        fork_tick, fork_overridden = self._multiverse_fork_overrides(store, economy)
        rows = store.query(
            "SELECT rule_key, new_value_json, applied_tick, effective_tick "
            "FROM rule_revisions WHERE status='active' "
            "ORDER BY applied_tick ASC, effective_tick ASC, id ASC"
        )
        applied_count = 0
        for row in rows:
            rule_key = str(row["rule_key"])
            tick = int(row["applied_tick"] if row["applied_tick"] is not None else row["effective_tick"])
            if (
                fork_tick is not None
                and rule_key in fork_overridden
                and tick <= fork_tick
            ):
                continue
            val = json.loads(row["new_value_json"])
            self._apply_parameter_effect(
                store, tick, rule_key, val, economy=economy, record_metrics=False
            )
            applied_count += 1
        return applied_count


def effective_unseal_lag_as_of(
    store: Any,
    config: Mapping[str, Any] | None,
    as_of_tick: int,
) -> int | None:
    """Resolve the active public unsealing lag at ``as_of_tick``, honoring constitutional revisions."""
    has_tbl = store.query_one(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='rule_revisions'"
    )
    if has_tbl is not None:
        row = store.query_one(
            "SELECT new_value_json FROM rule_revisions "
            "WHERE rule_key='communications.unseal_lag_ticks' "
            "AND applied_tick IS NOT NULL AND applied_tick<=? "
            "ORDER BY applied_tick DESC, effective_tick DESC, id DESC LIMIT 1",
            (int(as_of_tick),),
        )
        if row is not None:
            try:
                val = json.loads(row["new_value_json"])
            except (TypeError, ValueError):
                val = None
            if isinstance(val, int) and not isinstance(val, bool) and val >= 1:
                return int(val)
    if isinstance(config, Mapping):
        comm = config.get("communications")
        if isinstance(comm, Mapping):
            raw = comm.get("unseal_lag_ticks")
            if raw is not None and not isinstance(raw, bool):
                try:
                    lag = int(raw)
                except (TypeError, ValueError):
                    return None
                return lag if lag >= 1 else None
    return None


def list_rule_revisions(
    store: Any,
    *,
    as_of_tick: int | None = None,
) -> list[dict[str, Any]]:
    """Return strictly historical rule_revisions rows as of ``as_of_tick``."""
    has_tbl = store.query_one(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='rule_revisions'"
    )
    if has_tbl is None:
        return []
    if as_of_tick is None:
        meta = store.get_meta()
        tick = int(meta["tick"] or 0) if meta is not None else 0
    else:
        tick = int(as_of_tick)

    rows = store.query(
        "SELECT * FROM rule_revisions WHERE enacted_tick <= ? ORDER BY enacted_tick ASC, id ASC",
        (tick,),
    )
    # Reconstruct exact status AS OF `tick` using activation order (applied_tick, effective_tick, id).
    latest_active_by_key: dict[str, tuple[tuple[int, int, int], int]] = {}
    for row in rows:
        applied = row["applied_tick"]
        if applied is not None and int(applied) <= tick:
            rule_key = str(row["rule_key"])
            rev_id = int(row["id"])
            rank = (int(applied), int(row["effective_tick"]), rev_id)
            prev = latest_active_by_key.get(rule_key)
            if prev is None or rank > prev[0]:
                latest_active_by_key[rule_key] = (rank, rev_id)

    out: list[dict[str, Any]] = []
    for row in rows:
        rev_id = int(row["id"])
        rule_key = str(row["rule_key"])
        applied = int(row["applied_tick"]) if row["applied_tick"] is not None and int(row["applied_tick"]) <= tick else None
        active_entry = latest_active_by_key.get(rule_key)
        if applied is None:
            hist_status = "pending"
        elif active_entry is not None and active_entry[1] == rev_id:
            hist_status = "active"
        else:
            hist_status = "superseded"
        out.append({
            "id": rev_id,
            "revision_key": str(row["revision_key"]),
            "pack_name": str(row["pack_name"]),
            "rule_key": rule_key,
            "bill_id": int(row["bill_id"]) if row["bill_id"] is not None else None,
            "policy_rule_id": int(row["policy_rule_id"]) if row["policy_rule_id"] is not None else None,
            "previous_value": json.loads(row["previous_value_json"]) if row["previous_value_json"] is not None else None,
            "new_value": json.loads(row["new_value_json"]),
            "enacted_tick": int(row["enacted_tick"]),
            "effective_lag_ticks": int(row["effective_lag_ticks"]),
            "effective_tick": int(row["effective_tick"]),
            "applied_tick": applied,
            "status": hist_status,
            "conservation_checked": bool(row["conservation_checked"]),
            "bounds_checked": bool(row["bounds_checked"]),
            "enacting_action_type": str(row["enacting_action_type"]),
            "introduced_event_id": int(row["introduced_event_id"]) if row["introduced_event_id"] is not None else None,
            "vote_event_id": int(row["vote_event_id"]) if row["vote_event_id"] is not None else None,
            "enacted_event_id": int(row["enacted_event_id"]) if row["enacted_event_id"] is not None else None,
            "applied_event_id": (
                int(row["applied_event_id"])
                if applied is not None and row["applied_event_id"] is not None
                else None
            ),
            "lobbying_message_ids": json.loads(row["lobbying_message_ids_json"] or "[]"),
            "revision_sha256": str(row["revision_sha256"]),
        })
    return out


def build_rule_revision_markers(revisions: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Build compact timeline markers for enacted and activated constitutional rule revisions."""
    markers: list[dict[str, Any]] = []
    for rev in revisions:
        prev_s = "—" if rev.get("previous_value") is None else str(rev["previous_value"])
        new_s = str(rev["new_value"])
        markers.append({
            "id": f"{rev['revision_key']}:enacted",
            "tick": int(rev["enacted_tick"]),
            "kind": "enacted",
            "pack_name": str(rev["pack_name"]),
            "rule_key": str(rev["rule_key"]),
            "revision_key": str(rev["revision_key"]),
            "bill_id": rev.get("bill_id"),
            "effective_lag_ticks": int(rev["effective_lag_ticks"]),
            "effective_tick": int(rev["effective_tick"]),
            "summary": f"{rev['rule_key']}: {prev_s} -> {new_s} (enacted, +{rev['effective_lag_ticks']}t lag)",
            "causal_event_id": rev.get("enacted_event_id"),
            "revision_sha256": str(rev["revision_sha256"]),
        })
        if rev.get("applied_tick") is not None:
            markers.append({
                "id": f"{rev['revision_key']}:effective",
                "tick": int(rev["applied_tick"]),
                "kind": "effective",
                "pack_name": str(rev["pack_name"]),
                "rule_key": str(rev["rule_key"]),
                "revision_key": str(rev["revision_key"]),
                "bill_id": rev.get("bill_id"),
                "effective_lag_ticks": int(rev["effective_lag_ticks"]),
                "effective_tick": int(rev["effective_tick"]),
                "summary": f"{rev['rule_key']}: {prev_s} -> {new_s} (regime active)",
                "causal_event_id": rev.get("applied_event_id"),
                "revision_sha256": str(rev["revision_sha256"]),
            })
    markers.sort(key=lambda m: (int(m["tick"]), 0 if m["kind"] == "enacted" else 1, str(m["id"])))
    return markers
