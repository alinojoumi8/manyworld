"""Shock library (PRD R9): policy-rate override, oil/commodity shock, false rumor,
slanted-news directive, firm scandal — each wrappable in three trigger types
(taxonomy borrowed from Doxa's design, no code): shock (instant at tick N),
trend (gradual over a duration), conditional (fires when a metric predicate holds).

Scheduled in config or fired live from the dashboard. Every firing is a logged
event with observable downstream effects.
"""
from __future__ import annotations

import json
import math
from typing import Optional

from engine.core import Economy
from engine.keyed_random import daily_seed, person_key, stable_key
from engine.local_participation import is_local
from engine.store import load_json

SHOCK_KINDS = ("policy_rate", "policy_rule_change", "oil", "rumor", "slant", "scandal", "epidemic")
TRIGGER_TYPES = ("shock", "trend", "conditional")
_CONDITIONAL_OPS = ("<", ">", "<=", ">=")
_RUMOR_SELECTORS = ("explicit", "largest_by_deposits")
_RUMOR_AUDIENCES = ("all_citizens", "current_depositors")


def _shock_int(value, name: str, *, minimum: Optional[int] = None) -> int:
    if isinstance(value, bool):
        raise ValueError(f"shock {name} must be an integer")
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            raise ValueError(f"shock {name} must be an integer")
        value = int(value)
    elif isinstance(value, str):
        try:
            value = int(value.strip())
        except ValueError:
            raise ValueError(f"shock {name} must be an integer") from None
    elif not isinstance(value, int):
        raise ValueError(f"shock {name} must be an integer")
    if minimum is not None and value < minimum:
        raise ValueError(f"shock {name} must be at least {minimum}")
    return value


def _shock_float(value, name: str, *, minimum: Optional[float] = None,
                 exclusive: bool = False) -> float:
    if isinstance(value, bool):
        raise ValueError(f"shock {name} must be a number")
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"shock {name} must be a number") from None
    if not math.isfinite(number):
        raise ValueError(f"shock {name} must be finite")
    if minimum is not None and (number <= minimum if exclusive else number < minimum):
        raise ValueError(f"shock {name} must be greater than {minimum}")
    return number


def _shock_text(value, name: str, limit: int = 500) -> str:
    if not isinstance(value, str):
        raise ValueError(f"shock {name} must be text")
    return value[:limit]


def _shock_choice(value, name: str, choices: tuple[str, ...]) -> str:
    if value not in choices:
        raise ValueError(f"shock {name} must be one of {', '.join(choices)}")
    return str(value)


def validate_shock_trigger(trigger_type: str, trigger) -> dict:
    """Return a type-checked copy of ``trigger`` or raise ``ValueError``.

    Evaluation coerces these fields inside the NIGHT_CLOSE savepoint, where a
    malformed value would roll the phase back on every attempt and wedge the
    run; the request must be rejected when it is scheduled instead.
    """
    if trigger is None:
        trigger = {}
    if not isinstance(trigger, dict):
        raise ValueError("shock trigger must be an object")
    out = dict(trigger)
    if trigger_type == "shock":
        out["tick"] = _shock_int(out.get("tick", 0), "trigger.tick", minimum=0)
    elif trigger_type == "trend":
        key = "start" if "start" in out else "tick"
        out[key] = _shock_int(out.get(key, 0), f"trigger.{key}", minimum=0)
    elif trigger_type == "conditional":
        metric = out.get("metric")
        if not isinstance(metric, str) or not metric.strip():
            raise ValueError("conditional shock trigger requires a metric name")
        out["metric"] = metric.strip()[:120]
        out["op"] = _shock_choice(out.get("op", ">"), "trigger.op", _CONDITIONAL_OPS)
        out["threshold"] = _shock_float(out.get("threshold", 0.0), "trigger.threshold")
    return out


def validate_shock_params(kind: str, params) -> dict:
    """Return a type-checked copy of ``params`` for ``kind`` or raise ``ValueError``."""
    if params is None:
        params = {}
    if not isinstance(params, dict):
        raise ValueError("shock params must be an object")
    out = dict(params)
    if kind == "policy_rate":
        out["rate_bps"] = _shock_int(out.get("rate_bps", 500), "rate_bps", minimum=0)
    elif kind == "policy_rule_change":
        if not isinstance(out.get("changes", {}), dict):
            raise ValueError("policy_rule_change shock requires a changes object")
        if "effective_lag_ticks" in out and out["effective_lag_ticks"] is not None:
            out["effective_lag_ticks"] = _shock_int(
                out["effective_lag_ticks"], "effective_lag_ticks", minimum=1
            )
    elif kind == "oil":
        out["multiplier"] = _shock_float(
            out.get("multiplier", 1.5), "multiplier", minimum=0.0, exclusive=True)
    elif kind == "rumor":
        if "bank_id" in out:
            out["bank_id"] = _shock_int(out["bank_id"], "bank_id", minimum=1)
        out["n_agents"] = _shock_int(out.get("n_agents", 12), "n_agents", minimum=0)
        if "text" in out:
            out["text"] = _shock_text(out["text"], "text")
        if "bank_selector" in out:
            out["bank_selector"] = _shock_choice(
                out["bank_selector"], "bank_selector", _RUMOR_SELECTORS)
        if "audience" in out:
            out["audience"] = _shock_choice(out["audience"], "audience", _RUMOR_AUDIENCES)
    elif kind == "slant":
        out["outlet_id"] = _shock_int(out.get("outlet_id", 1), "outlet_id", minimum=1)
        if "directive" in out:
            out["directive"] = _shock_text(out["directive"], "directive")
        if "ticks" in out:
            out["ticks"] = _shock_int(out["ticks"], "ticks", minimum=0)
    elif kind == "scandal":
        out["firm_id"] = _shock_int(out.get("firm_id", 1), "firm_id", minimum=1)
        if "description" in out:
            out["description"] = _shock_text(out["description"], "description")
    elif kind == "epidemic":
        out["multiplier"] = _shock_float(out.get("multiplier", 4.0), "multiplier", minimum=0.0)
    return out


class Shocks:
    def __init__(self, economy: Economy, config: dict):
        self.e = economy
        self.store = economy.store
        self.config = config

    # ── scheduling ───────────────────────────────────────────────────────────
    def load_from_config(self) -> None:
        for s in self.config.get("shocks", []) or []:
            self.schedule(
                kind=s["kind"], trigger_type=s.get("trigger", "shock"),
                trigger=s.get("trigger_params", {"tick": s.get("tick", 1)}),
                duration_ticks=int(s.get("duration_ticks", 0)),
                params=s.get("params", {}), label=s.get("label", s["kind"]))

    def schedule(self, kind: str, trigger_type: str, trigger: dict, *,
                 duration_ticks: int = 0, params: Optional[dict] = None,
                 label: str = "") -> int:
        if kind not in SHOCK_KINDS:
            raise ValueError(f"unknown shock kind {kind}")
        if trigger_type not in TRIGGER_TYPES:
            raise ValueError(f"unknown trigger type {trigger_type}")
        if duration_ticks < 0:
            raise ValueError("shock duration_ticks must be non-negative")
        # Validate now, but persist the caller's values verbatim: stored runs
        # and their replays must keep byte-identical ``shock_fired`` payloads.
        validate_shock_trigger(trigger_type, trigger)
        self._validate_params(kind, params or {})
        return self.store.insert(
            "shocks", kind=kind, trigger_type=trigger_type, trigger_json=json.dumps(trigger),
            duration_ticks=duration_ticks, params_json=json.dumps(params or {}),
            label=label or kind, fired=0)

    def _validate_params(self, kind: str, params: dict) -> None:
        normalized = validate_shock_params(kind, params)
        if kind == "policy_rule_change":
            politics = getattr(self.e, "politics", None)
            validator = getattr(politics, "_validate_policy_changes", None)
            if callable(validator):
                lag = normalized.get("effective_lag_ticks")
                error = validator(
                    dict(normalized.get("changes", {})),
                    effective_lag_ticks=lag,
                    enforce_step_delta=False,
                )
                if error:
                    raise ValueError(str(error))

    # ── evaluation (each tick, NIGHT_CLOSE before metrics) ───────────────────
    def evaluate(self, tick: int) -> list[dict]:
        fired = []
        for s in self.store.query("SELECT * FROM shocks"):
            trigger = load_json(s["trigger_json"], {}) or {}
            params = load_json(s["params_json"], {}) or {}
            sid = int(s["id"])
            if not s["fired"]:
                if self._should_fire(s, trigger, tick):
                    self._fire(tick, s, params)
                    fired.append({"id": sid, "kind": s["kind"], "label": s["label"]})
            elif s["active_until_tick"]:
                until = int(s["active_until_tick"])
                if s["trigger_type"] == "trend" and tick <= until:
                    self._apply_trend_step(tick, s, params)
                if tick == until + 1:
                    # Episode shocks (e.g. epidemic) get an end hook when defined.
                    ender = getattr(self, f"_end_{s['kind']}", None)
                    if ender:
                        ender(tick, s, params)
        return fired

    def _should_fire(self, s, trigger: dict, tick: int) -> bool:
        ttype = s["trigger_type"]
        if ttype == "shock":
            return tick >= int(trigger.get("tick", 0))
        if ttype == "trend":
            return tick >= int(trigger.get("start", trigger.get("tick", 0)))
        if ttype == "conditional":
            metric = trigger.get("metric")
            op = trigger.get("op", ">")
            threshold = float(trigger.get("threshold", 0.0))
            if not metric:
                return False
            val = self.store.metric_latest(metric, default=float("nan"))
            if val != val:  # NaN → metric not yet recorded
                return False
            return {"<": val < threshold, ">": val > threshold,
                    "<=": val <= threshold, ">=": val >= threshold}.get(op, False)
        return False

    # ── firing ───────────────────────────────────────────────────────────────
    def _fire(self, tick: int, s, params: dict) -> None:
        sid = int(s["id"])
        kind = s["kind"]
        duration = int(s["duration_ticks"] or 0)
        until = tick + duration if duration else None
        self.store.update("shocks", sid, fired=1, fired_tick=tick, active_until_tick=until)
        handler = getattr(self, f"_apply_{kind}")
        handler(tick, s, params, initial=True)
        self.store.log_event(tick, "shock_fired", {
            "shock_id": sid, "kind": kind, "label": s["label"], "params": params,
            "trigger_type": s["trigger_type"], "duration_ticks": duration},
            phase="NIGHT_CLOSE", importance=4.0)

    def _apply_trend_step(self, tick: int, s, params: dict) -> None:
        handler = getattr(self, f"_apply_{s['kind']}")
        handler(tick, s, params, initial=False)

    # ── the five shock hooks (TECH-SPEC §9) ──────────────────────────────────
    def _apply_policy_rate(self, tick: int, s, params: dict, initial: bool) -> None:
        """Override the policy rate directly (bypasses the banker, still logged)."""
        target = int(params.get("rate_bps", 500))
        old = self.e.policy_rate_bps()
        self.store.record_metric(tick, "policy_rate", target)
        self.store.log_event(tick, "policy_rate_set", {
            "old_bps": old, "requested_bps": target, "new_bps": target,
            "via": "shock"}, phase="NIGHT_CLOSE", importance=3.0)

    def _apply_policy_rule_change(self, tick: int, s, params: dict, initial: bool) -> None:
        """Apply validated typed rules; used by paired policy scenarios and multi-regime tests."""
        changes = dict(params.get("changes", {}))
        explicit_lag = (
            _shock_int(params["effective_lag_ticks"], "effective_lag_ticks", minimum=1)
            if params.get("effective_lag_ticks") is not None
            else None
        )
        use_sandbox = bool(changes) and self.e.politics._uses_constitutional_sandbox(
            changes, effective_lag_ticks=explicit_lag
        )
        lag = (
            explicit_lag
            if explicit_lag is not None
            else (
                self.e.politics.constitutional_sandbox.registry.required_lag_for(
                    changes.keys(), requested_lag=1
                )
                if use_sandbox
                else None
            )
        )
        error = self.e.politics._validate_policy_changes(
            changes,
            effective_lag_ticks=explicit_lag,
            effective_tick=(tick + lag) if (use_sandbox and lag is not None) else None,
        )
        if error:
            raise ValueError(error)
        if use_sandbox:
            assert lag is not None
            effective_tick = tick + lag
            policy_rule_ids: dict[str, int] = {}
            for key, value in sorted(changes.items()):
                pr_id = self.store.insert(
                    "policy_rules", bill_id=None, rule_key=key,
                    value_json=json.dumps(value, sort_keys=True), enacted_tick=tick,
                    effective_tick=effective_tick, status="pending")
                policy_rule_ids[key] = pr_id
            enacted_event_id = self.store.log_event(
                tick, "policy_rule_change",
                {
                    "changes": changes,
                    "via": "scenario_shock",
                    "effective_lag_ticks": lag,
                    "effective_tick": effective_tick,
                },
                phase="NIGHT_CLOSE", subject_type="government", subject_id=1, importance=4.0,
            )
            self.e.politics.constitutional_sandbox.record_enacted_revisions(
                self.store,
                tick=tick,
                bill_id=None,
                policy_changes=changes,
                policy_rule_ids=policy_rule_ids,
                effective_lag_ticks=lag,
                action_type="constitutional_shock",
                actor_id=None,
                enacted_event_id=enacted_event_id,
                economy=self.e,
            )
            return
        for key, value in sorted(changes.items()):
            self.store.execute(
                "UPDATE policy_rules SET status='superseded' WHERE rule_key=? AND status='active'",
                (key,))
            self.store.insert(
                "policy_rules", bill_id=None, rule_key=key,
                value_json=json.dumps(value, sort_keys=True), enacted_tick=tick,
                effective_tick=tick, status="active")
            if key in {"tax_rate_bps", "unemployment_benefit_cents"}:
                self.store.record_metric(tick, key, float(value))
        self.store.log_event(tick, "policy_rule_change", {
            "changes": changes, "via": "scenario_shock"}, phase="NIGHT_CLOSE",
            subject_type="government", subject_id=1, importance=4.0)

    def _apply_oil(self, tick: int, s, params: dict, initial: bool) -> None:
        """Scale the global commodity index every firm's input costs read."""
        cur = self.store.metric_latest("commodity_index", 1.0)
        if s["trigger_type"] == "trend" and int(s["duration_ticks"] or 0) > 0:
            total = float(params.get("multiplier", 1.5))
            steps = max(1, int(s["duration_ticks"]))
            step_mult = total ** (1.0 / steps)
            new = cur * step_mult
        else:
            new = cur * float(params.get("multiplier", 1.5))
        self.store.record_metric(tick, "commodity_index", new)
        if initial:
            self.store.log_event(tick, "commodity_shock", {
                "old": round(cur, 4), "new": round(new, 4)}, phase="NIGHT_CLOSE", importance=3.0)

    def _apply_rumor(self, tick: int, s, params: dict, initial: bool) -> None:
        """Inject a synthetic 'heard' observation about a bank into targeted agents'
        memories. Purely informational — the engine touches no balance."""
        research_targeting = "bank_selector" in params or "audience" in params
        selector = str(params.get("bank_selector", "explicit"))
        if selector == "largest_by_deposits":
            candidates = [
                (self.e.bank.deposits(int(row["id"])), int(row["id"]))
                for row in self.store.query(
                    "SELECT id FROM banks WHERE status='open' ORDER BY id")
            ]
            if not candidates:
                raise RuntimeError("rumor shock requires an open bank")
            bank_id = max(candidates, key=lambda item: (item[0], -item[1]))[1]
        elif selector == "explicit":
            bank_id = int(params.get("bank_id", 1))
        else:
            raise ValueError(
                "rumor bank_selector must be explicit or largest_by_deposits")

        n = int(params.get("n_agents", 12))
        audience = str(params.get("audience", "all_citizens"))
        text = params.get("text",
            f"A friend of a friend says bank {bank_id} is about to go under — people are quietly pulling out.")
        if audience == "current_depositors":
            agents = self.store.query(
                "SELECT a.id FROM agents a JOIN accounts ac ON ac.id=a.checking_account_id "
                "WHERE a.alive=1 AND a.kind='citizen' AND ac.bank_id=? "
                "AND ac.balance_cents>0 ORDER BY a.id", (bank_id,))
        elif audience == "all_citizens":
            agents = self.store.query(
                "SELECT id FROM agents WHERE alive=1 AND kind='citizen' ORDER BY id")
        else:
            raise ValueError(
                "rumor audience must be all_citizens or current_depositors")
        # New semantics rank each eligible person by the unchanged declaration;
        # inserting an unrelated shock or consuming another draw cannot shift it.
        ids = [int(r["id"]) for r in agents if is_local(self.e, int(r["id"]))]
        if self.e.engine_semantics_version >= 16:
            shock_key = self._random_key(s)
            keys = {aid: person_key(self.store, aid) for aid in ids}
            ids.sort(key=lambda aid: (daily_seed(int(self.config.get("seed", 42)),
                "rumor.audience", tick, shock_key, keys[aid]), keys[aid]))
        else:
            self.e.prng.shuffle(ids)
        targets = ids[:n]
        if research_targeting:
            params["resolved_bank_id"] = bank_id
            params["bank_id"] = bank_id
            params["audience"] = audience
            params["target_agent_ids"] = targets
        for aid in targets:
            self.store.insert(
                "memories", agent_id=aid, tick=tick, kind="observation",
                text=text, importance=4.0,
                entities_json=json.dumps([f"bank:{bank_id}", f"rumor_bank:{bank_id}"]),
                last_accessed_tick=tick, demoted=0)
        event_payload = {
            "bank_id": bank_id, "n_agents": len(targets), "target_agent_ids": targets,
            "text": text, "truthful": False,
        }
        if research_targeting:
            event_payload.update({"bank_selector": selector, "audience": audience})
        self.store.log_event(tick, "rumor", event_payload,
            phase="NIGHT_CLOSE", subject_type="bank", subject_id=bank_id, importance=3.5)

    def _random_key(self, shock) -> str:
        """Immutable definition plus occurrence among identical declarations.

        Runtime-resolved audiences never enter the key. A changed declaration is
        a different random event; equal draws are promised for common events.
        """
        def definition(row):
            return stable_key("shock_definition", row["kind"], row["trigger_type"],
                validate_shock_trigger(row["trigger_type"], load_json(row["trigger_json"], {})),
                int(row["duration_ticks"] or 0), row["label"],
                validate_shock_params(row["kind"], load_json(row["params_json"], {})))
        key = definition(shock)
        ordinal = sum(definition(row) == key for row in self.store.query(
            "SELECT * FROM shocks WHERE id<? ORDER BY id", (int(shock["id"]),)))
        return stable_key("shock", key, ordinal)

    def _apply_slant(self, tick: int, s, params: dict, initial: bool) -> None:
        """Give one outlet a framing directive for N ticks (read by the newsroom)."""
        outlet_id = int(params.get("outlet_id", 1))
        directive = params.get("directive", "Frame today's coverage as alarming for financial stability.")
        until = tick + int(s["duration_ticks"] or params.get("ticks", 5))
        self.store.log_event(tick, "slant_directive", {
            "outlet_id": outlet_id, "directive": directive, "until_tick": until},
            phase="NIGHT_CLOSE", importance=2.0)

    def _apply_scandal(self, tick: int, s, params: dict, initial: bool) -> None:
        """Inject a TRUE negative event about a firm; the newsroom picks it up naturally."""
        firm_id = int(params.get("firm_id", 1))
        firm = self.store.query_one("SELECT name FROM firms WHERE id=?", (firm_id,))
        desc = params.get("description", "Regulators opened an investigation into accounting irregularities.")
        self.store.log_event(tick, "firm_scandal", {
            "firm_id": firm_id, "firm_name": firm["name"] if firm else f"firm {firm_id}",
            "description": desc}, phase="NIGHT_CLOSE", subject_type="firm",
            subject_id=firm_id, importance=4.0)

    def _apply_epidemic(self, tick: int, s, params: dict, initial: bool) -> None:
        """Scale the illness-onset hazard (a trend-type health shock, PRD R17).
        Ends when duration_ticks expire (the `_end_epidemic` hook resets to 1.0);
        without a duration it persists as a chronic-disease environment."""
        mult = float(params.get("multiplier", 4.0))
        self.store.record_metric(tick, "epidemic_multiplier", mult)
        if initial:
            self.store.log_event(tick, "epidemic_started", {
                "multiplier": mult, "duration_ticks": int(s["duration_ticks"] or 0)},
                phase="NIGHT_CLOSE", importance=4.5)

    def _end_epidemic(self, tick: int, s, params: dict) -> None:
        self.store.record_metric(tick, "epidemic_multiplier", 1.0)
        self.store.log_event(tick, "epidemic_ended", {"shock_id": int(s["id"])},
                             phase="NIGHT_CLOSE", importance=3.0)

    # ── active slant directives (newsroom queries this) ──────────────────────
    def active_slant_directives(self, tick: int) -> dict[int, str]:
        rows = self.store.query(
            "SELECT payload_json FROM events WHERE kind='slant_directive' ORDER BY id DESC LIMIT 10")
        out: dict[int, str] = {}
        for r in rows:
            p = load_json(r["payload_json"], {}) or {}
            if int(p.get("until_tick", 0)) >= tick and int(p.get("outlet_id", 0)) not in out:
                out[int(p["outlet_id"])] = p.get("directive", "")
        return out
