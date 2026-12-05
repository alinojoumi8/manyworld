"""High-level AgentRunner managing turn polling, projection signing, idempotency, and backoff."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
import hashlib
import time
from typing import Any, Protocol, Union
from uuid import uuid4

import httpx

from .client import AgentEconomyClient, AgentEconomyError
from .mcp import McpAgentClient


class GatewayClientProtocol(Protocol):
    """Minimal transport surface shared by REST and MCP external-agent clients."""

    def identity(self) -> dict[str, Any]: ...

    def turn(self, *, after_tick: int | None = None, wait_seconds: float = 0) -> dict[str, Any]: ...

    def submit_action(
        self,
        *,
        target_tick: int,
        action: Mapping[str, Any],
        observed_projection_hash: str,
        idempotency_key: str,
        rationale_summary: str = "",
    ) -> dict[str, Any]: ...

    def receipt(self, submission_id: str) -> dict[str, Any]: ...


@dataclass(frozen=True)
class AgentDecision:
    """One chosen world action plus an optional private rationale summary."""

    action: dict[str, Any]
    rationale_summary: str = ""


DecisionReturn = Union[AgentDecision, Mapping[str, Any], tuple[Mapping[str, Any], str]]
DecisionFn = Callable[[dict[str, Any]], DecisionReturn]


@dataclass
class TurnResult:
    """Outcome of a single polled turn and its submitted action receipt."""

    target_tick: int
    completed_tick: int
    projection_hash: str
    idempotency_key: str
    action: dict[str, Any]
    receipt: dict[str, Any]
    attempts: int = 1
    stale_retries: int = 0

    @property
    def submission_id(self) -> str:
        return str(self.receipt.get("submission_id", ""))

    @property
    def status(self) -> str:
        return str(self.receipt.get("status", "unknown"))


@dataclass
class RunnerSummary:
    """Aggregate summary of an ``AgentRunner.run()`` execution."""

    transport: str
    run_id: str
    actor_id: int | None
    connection_id: str
    turns: list[TurnResult] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def turns_completed(self) -> int:
        return len(self.turns)

    @property
    def ticks(self) -> list[int]:
        return [item.target_tick for item in self.turns]

    @property
    def executed_count(self) -> int:
        return sum(1 for item in self.turns if item.status == "executed")

    @property
    def queued_count(self) -> int:
        return sum(1 for item in self.turns if item.status == "queued")

    @property
    def stale_count(self) -> int:
        return sum(1 for item in self.turns if item.status == "stale")

    @property
    def rejected_count(self) -> int:
        return sum(1 for item in self.turns if item.status == "rejected")

    def connector_evidence(self) -> dict[str, Any]:
        """Return secret-free execution evidence aligned with MW-2 connector tracks."""
        return {
            "transport": self.transport,
            "run_id": self.run_id,
            "actor_id": self.actor_id,
            "connection_id": self.connection_id,
            "turns_completed": self.turns_completed,
            "executed_receipts": [
                {
                    "submission_id": item.submission_id,
                    "target_tick": item.target_tick,
                    "status": item.status,
                    "action_type": str(item.action.get("type", "do_nothing")),
                    "event_ids": list(item.receipt.get("event_ids") or []),
                    "resulting_state_hash": item.receipt.get("resulting_state_hash"),
                }
                for item in self.turns
            ],
            "stale_count": self.stale_count,
            "rejected_count": self.rejected_count,
        }


def _normalize_decision(raw: DecisionReturn) -> AgentDecision:
    if isinstance(raw, AgentDecision):
        return AgentDecision(action=dict(raw.action), rationale_summary=str(raw.rationale_summary or ""))
    if isinstance(raw, tuple) and len(raw) == 2 and isinstance(raw[0], Mapping):
        return AgentDecision(action=dict(raw[0]), rationale_summary=str(raw[1] or ""))
    if isinstance(raw, Mapping):
        if "action" in raw and isinstance(raw["action"], Mapping) and "type" not in raw:
            return AgentDecision(
                action=dict(raw["action"]),
                rationale_summary=str(raw.get("rationale_summary", "") or ""),
            )
        return AgentDecision(action=dict(raw), rationale_summary="")
    raise TypeError(
        "decision_fn must return an AgentDecision, an action dict, or (action_dict, rationale_summary)"
    )


def _is_retryable_error(exc: BaseException) -> bool:
    if isinstance(exc, (httpx.TransportError, httpx.TimeoutException)):
        return True
    if isinstance(exc, AgentEconomyError):
        return exc.status_code in {408, 429, 500, 502, 503, 504}
    return False


class AgentRunner:
    """Turn-loop runtime handling long-polling, projection signing, idempotency, and retries.

    Never moves a timed-out submission to a later tick: transport retries reuse
    the exact same ``idempotency_key`` and ``observed_projection_hash``.
    """

    def __init__(
        self,
        client: GatewayClientProtocol,
        *,
        wait_seconds: float = 30.0,
        key_prefix: str | None = None,
        max_retries: int = 3,
        max_stale_retries: int = 2,
        backoff_base_seconds: float = 0.25,
        backoff_max_seconds: float = 4.0,
        confirm_receipt: bool = False,
        receipt_poll_interval: float = 0.1,
        receipt_timeout_seconds: float = 5.0,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.client = client
        self.wait_seconds = float(wait_seconds)
        self.key_prefix = (key_prefix or f"runner-{uuid4().hex[:8]}").strip()[:48]
        self.max_retries = max(0, int(max_retries))
        self.max_stale_retries = max(0, int(max_stale_retries))
        self.backoff_base_seconds = max(0.0, float(backoff_base_seconds))
        self.backoff_max_seconds = max(self.backoff_base_seconds, float(backoff_max_seconds))
        self.confirm_receipt = bool(confirm_receipt)
        self.receipt_poll_interval = max(0.01, float(receipt_poll_interval))
        self.receipt_timeout_seconds = max(0.0, float(receipt_timeout_seconds))
        self._sleep = sleep_fn
        self._last_target_tick: int | None = None

    @property
    def transport_name(self) -> str:
        if isinstance(self.client, McpAgentClient):
            return "mcp"
        if isinstance(self.client, AgentEconomyClient):
            return "rest"
        return type(self.client).__name__.lower()

    def build_idempotency_key(
        self, target_tick: int, projection_hash: str, *, attempt_nonce: int = 0
    ) -> str:
        digest = hashlib.sha256(
            f"{self.key_prefix}:{int(target_tick)}:{projection_hash}:{attempt_nonce}".encode("utf-8")
        ).hexdigest()[:16]
        return f"{self.key_prefix}-t{int(target_tick)}-{digest}"[:128]

    def _call_with_retry(self, fn: Callable[[], dict[str, Any]]) -> tuple[dict[str, Any], int]:
        attempts = 0
        while True:
            attempts += 1
            try:
                return fn(), attempts
            except BaseException as exc:
                if attempts > self.max_retries or not _is_retryable_error(exc):
                    raise
                delay = min(self.backoff_max_seconds, self.backoff_base_seconds * (2 ** (attempts - 1)))
                if delay > 0:
                    self._sleep(delay)

    def _confirm_receipt(self, receipt: dict[str, Any]) -> dict[str, Any]:
        if not self.confirm_receipt or str(receipt.get("status")) != "queued":
            return receipt
        submission_id = str(receipt.get("submission_id", ""))
        if not submission_id:
            return receipt
        deadline = time.monotonic() + self.receipt_timeout_seconds
        current = receipt
        while str(current.get("status")) == "queued" and time.monotonic() < deadline:
            self._sleep(self.receipt_poll_interval)
            try:
                current, _ = self._call_with_retry(lambda: self.client.receipt(submission_id))
            except AgentEconomyError:
                break
        return current

    def step(
        self,
        decision_fn: DecisionFn,
        *,
        after_tick: int | None = None,
        wait_seconds: float | None = None,
    ) -> TurnResult:
        """Poll one open turn, bind its projection hash, submit with idempotency, and return the receipt."""
        effective_after = self._last_target_tick if after_tick is None else int(after_tick)
        effective_wait = self.wait_seconds if wait_seconds is None else float(wait_seconds)
        stale_retries = 0
        total_attempts = 0

        while True:
            turn, poll_attempts = self._call_with_retry(
                lambda: self.client.turn(after_tick=effective_after, wait_seconds=effective_wait)
            )
            total_attempts += poll_attempts
            target_tick = int(turn["target_tick"])
            if effective_after is not None and target_tick <= effective_after:
                # Long-poll timed out on an unchanged tick (e.g. paused/slow world):
                # repoll without invoking decision_fn, submitting duplicates, or
                # consuming a turn toward `max_turns`.
                if effective_wait <= 0 and self.backoff_base_seconds > 0:
                    self._sleep(self.backoff_base_seconds)
                continue
            completed_tick = int(turn.get("completed_tick", max(0, target_tick - 1)))
            projection_hash = str(turn["projection_hash"])
            decision = _normalize_decision(decision_fn(turn))
            idempotency_key = self.build_idempotency_key(
                target_tick, projection_hash, attempt_nonce=stale_retries
            )

            receipt, submit_attempts = self._call_with_retry(
                lambda: self.client.submit_action(
                    target_tick=target_tick,
                    action=decision.action,
                    observed_projection_hash=projection_hash,
                    idempotency_key=idempotency_key,
                    rationale_summary=decision.rationale_summary,
                )
            )
            total_attempts += submit_attempts

            if str(receipt.get("status")) == "stale" and stale_retries < self.max_stale_retries:
                stale_retries += 1
                failed_validators = {
                    str(v.get("validator", ""))
                    for v in (receipt.get("validator_results") or [])
                    if isinstance(v, Mapping) and not v.get("ok", True)
                }
                if failed_validators != {"projection_hash"}:
                    effective_after = target_tick
                continue

            receipt = self._confirm_receipt(receipt)
            self._last_target_tick = target_tick
            return TurnResult(
                target_tick=target_tick,
                completed_tick=completed_tick,
                projection_hash=projection_hash,
                idempotency_key=idempotency_key,
                action=dict(decision.action),
                receipt=receipt,
                attempts=total_attempts,
                stale_retries=stale_retries,
            )

    def run(
        self,
        decision_fn: DecisionFn,
        *,
        max_turns: int | None = None,
        stop_at_tick: int | None = None,
        stop_when: Callable[[TurnResult], bool] | None = None,
        on_turn: Callable[[TurnResult], None] | None = None,
    ) -> RunnerSummary:
        """Run a bounded or predicate-terminated external-agent turn loop."""
        ident, _ = self._call_with_retry(self.client.identity)
        summary = RunnerSummary(
            transport=self.transport_name,
            run_id=str(ident.get("run_id", "")),
            actor_id=int(ident["actor_id"]) if ident.get("actor_id") is not None else None,
            connection_id=str(ident.get("connection_id", ident.get("id", ""))),
        )
        while True:
            if max_turns is not None and len(summary.turns) >= int(max_turns):
                break
            try:
                result = self.step(decision_fn)
            except AgentEconomyError as exc:
                if exc.code in {"actor_unavailable", "actor_pending"}:
                    summary.errors.append(f"{exc.code}: {exc.message}")
                    break
                raise
            summary.turns.append(result)
            if on_turn is not None:
                on_turn(result)
            if stop_at_tick is not None and result.target_tick >= int(stop_at_tick):
                break
            if stop_when is not None and stop_when(result):
                break
        return summary
