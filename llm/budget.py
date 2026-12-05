"""LLM budget governor with atomic pre-flight cost reservations and priority gating.

Extracting budget accounting and concurrency gating out of ``llm.gateway`` gives
a single lock-protected authority for in-flight spend reservations, eliminating
concurrent overshoot past ``budget.cap_usd`` while preserving staged degradation
and exact replay accounting.
"""
from __future__ import annotations

import asyncio
import heapq
import threading
import time
from dataclasses import dataclass
from typing import Optional

from .completion_guard import BudgetExceeded

ADVISORY_SELECTION_PURPOSES = frozenset({"hermes_selection", "commons_selection"})
REPLAY_OPERATIONAL_PURPOSES = frozenset({"report_narrative"}) | ADVISORY_SELECTION_PURPOSES


@dataclass
class BudgetReservation:
    """One active pre-flight cost reservation held while an LLM call is in flight."""

    token_id: int
    amount_usd: float
    purpose: str
    settled: bool = False


class PriorityProviderGate:
    """A small priority-aware capacity gate for one live provider pool."""

    def __init__(self, capacity: int):
        self.capacity = max(1, int(capacity))
        self.active = 0
        self.queued = 0
        self.peak_active = 0
        self.peak_queued = 0
        self._sequence = 0
        self._waiters: list[tuple[int, int, float, asyncio.Future]] = []
        self._lock = asyncio.Lock()

    async def acquire(self, priority: int) -> tuple[float, int, int]:
        enqueued = time.perf_counter()
        async with self._lock:
            active_at_start = self.active
            queued_at_start = self.queued
            if self.active < self.capacity and not self._waiters:
                self.active += 1
                self.peak_active = max(self.peak_active, self.active)
                return 0.0, active_at_start, queued_at_start
            loop = asyncio.get_running_loop()
            future = loop.create_future()
            self._sequence += 1
            heapq.heappush(
                self._waiters,
                (int(priority), self._sequence, enqueued, future),
            )
            self.queued += 1
            self.peak_queued = max(self.peak_queued, self.queued)
        try:
            await future
        except BaseException:
            async with self._lock:
                if future.done() and not future.cancelled():
                    # The slot was granted between the wake-up and this
                    # cancellation; hand it back or the pool leaks capacity.
                    self.active = max(0, self.active - 1)
                else:
                    future.cancel()
                self._dispatch_locked()
            raise
        return ((time.perf_counter() - enqueued) * 1000.0,
                active_at_start, queued_at_start)

    async def release(self) -> None:
        async with self._lock:
            self.active = max(0, self.active - 1)
            self._dispatch_locked()

    def _dispatch_locked(self) -> None:
        while self.active < self.capacity and self._waiters:
            _priority, _sequence, _enqueued, future = heapq.heappop(self._waiters)
            self.queued = max(0, self.queued - 1)
            if future.cancelled() or future.done():
                continue
            self.active += 1
            self.peak_active = max(self.peak_active, self.active)
            future.set_result(True)


class Governor:
    """Real-time spend accounting with atomic pre-flight reservations (PRD R7).

    Thresholds bite against the *world budget* (cap minus the Oracle, report,
    and helper carve-outs) so interrogation never starves a capped world.
    An explicit ``cap_usd: null`` disables degradation and budget pauses while
    retaining spend accounting.
    """

    def __init__(self, store, budget_cfg: dict):
        self.store = store
        self._lock = threading.Lock()
        cap = budget_cfg.get("cap_usd", 200.0)
        self.cap_usd = None if cap is None else float(cap)
        self.oracle_reserve_usd = float(budget_cfg.get("oracle_reserve_usd", 10.0))
        self.report_reserve_usd = max(
            0.0, float(budget_cfg.get("report_reserve_usd", 0.0)))
        self.helper_reserve_usd = max(0.0, float(budget_cfg.get("helper_reserve_usd", 0.0)))
        from .decisions import finite_number
        if not finite_number(budget_cfg.get("helper_reserve_usd", 0.0), 0,
                             self.cap_usd if self.cap_usd is not None else 1_000_000):
            raise ValueError("helper reserve must be finite, nonnegative and within the run cap")
        self.oracle_plan_in_reserve = bool(
            budget_cfg.get("oracle_plan_in_reserve", False))
        self.thresholds = budget_cfg.get("thresholds", [0.60, 0.80, 0.95])
        self.base_conversation_pairs = int(budget_cfg.get("conversation_pairs", 15))
        self._last_call_id = 0
        self._total_spend_usd = 0.0
        self._oracle_spend_usd = 0.0
        self._report_spend_usd = 0.0
        self._helper_spend_usd = 0.0
        self._world_spend_usd = 0.0
        # In-flight pre-flight reservations prevent concurrent calls from
        # overshooting the cap before their actual costs are persisted.
        self._reservation_seq = 0
        self._reservations: dict[int, BudgetReservation] = {}
        self._reserved_total_usd = 0.0
        self._reserved_oracle_usd = 0.0
        self._reserved_report_usd = 0.0
        self._reserved_helper_usd = 0.0
        self._reserved_world_usd = 0.0
        self._refresh_spend()
        self._level = self._calculate_level()

    def _refresh_spend(self) -> None:
        oracle_clause = (
            "purpose IN ('oracle','oracle_plan')"
            if self.oracle_plan_in_reserve else "purpose='oracle'")
        row = self.store.query_one(
            "SELECT COALESCE(MAX(id),0) AS last_id, "
            "COALESCE(SUM(cost_usd),0) AS total, "
            f"COALESCE(SUM(CASE WHEN {oracle_clause} THEN cost_usd ELSE 0 END),0) AS oracle, "
            "COALESCE(SUM(CASE WHEN purpose='report_narrative' "
            "THEN cost_usd ELSE 0 END),0) AS report, "
            "COALESCE(SUM(CASE WHEN purpose IN ('hermes_selection','commons_selection') "
            "THEN cost_usd ELSE 0 END),0) AS helper "
            "FROM llm_calls")
        self._last_call_id = int(row["last_id"] if row else 0)
        self._total_spend_usd = float(row["total"] if row else 0.0)
        self._oracle_spend_usd = float(row["oracle"] if row else 0.0)
        self._report_spend_usd = float(row["report"] if row else 0.0)
        self._helper_spend_usd = float(row["helper"] if row else 0.0)
        self._world_spend_usd = (
            self._total_spend_usd - self._oracle_spend_usd - self._report_spend_usd - self._helper_spend_usd)

    def _ensure_current(self) -> None:
        last_id = int(self.store.scalar(
            "SELECT COALESCE(MAX(id),0) FROM llm_calls", default=0))
        if last_id != self._last_call_id:
            self._refresh_spend()

    def _bucket_name(self, purpose: str) -> str:
        if purpose in ADVISORY_SELECTION_PURPOSES:
            return "helper"
        if self._uses_report_reserve(purpose):
            return "report"
        if self._uses_oracle_reserve(purpose):
            return "oracle"
        return "world"

    def _recompute_reserved_locked(self) -> None:
        """Recompute reserved totals directly from active tokens (zero float drift)."""
        total = oracle = report = helper = world = 0.0
        for res in self._reservations.values():
            amt = res.amount_usd
            total += amt
            bucket = self._bucket_name(res.purpose)
            if bucket == "helper":
                helper += amt
            elif bucket == "report":
                report += amt
            elif bucket == "oracle":
                oracle += amt
            else:
                world += amt
        self._reserved_total_usd = total
        self._reserved_oracle_usd = oracle
        self._reserved_report_usd = report
        self._reserved_helper_usd = helper
        self._reserved_world_usd = world

    def _can_spend_locked(self, est_cost: float, purpose: str) -> bool:
        self._ensure_current()
        est = max(0.0, float(est_cost))
        total_proj = self._total_spend_usd + self._reserved_total_usd + est
        if purpose in ADVISORY_SELECTION_PURPOSES:
            return (
                self.helper_reserve_usd > 0
                and self._helper_spend_usd + self._reserved_helper_usd + est <= self.helper_reserve_usd + 1e-12
                and (self.cap_usd is None or total_proj <= self.cap_usd + 1e-12)
            )
        if self.cap_usd is None:
            return True
        if self._uses_report_reserve(purpose):
            return (
                self._report_spend_usd + self._reserved_report_usd + est <= self.report_reserve_usd + 1e-12
                and total_proj <= self.cap_usd + 1e-12
            )
        if self._uses_oracle_reserve(purpose):
            return (
                self._oracle_spend_usd + self._reserved_oracle_usd + est <= self.oracle_reserve_usd + 1e-12
                and total_proj <= self.cap_usd + 1e-12
            )
        return (
            self._world_spend_usd + self._reserved_world_usd + est <= self.world_budget + 1e-12
            and total_proj <= self.cap_usd + 1e-12
        )

    def reserve_cost(self, est_cost: float, purpose: str) -> Optional[BudgetReservation]:
        """Atomically reserve ``est_cost`` before dispatching a live provider call.

        Raises ``BudgetExceeded`` immediately if committed spend plus active
        in-flight reservations plus ``est_cost`` would breach the cap or bucket
        reserve (including zero-cost calls when the bucket reserve is disabled
        or already exhausted). Returns ``None`` when ``est_cost <= 0`` and
        allowed.
        """
        est = max(0.0, float(est_cost))
        with self._lock:
            if not self._can_spend_locked(est, purpose):
                raise BudgetExceeded(
                    f"call would breach cap (spend={self._total_spend_usd:.4f}, "
                    f"reserved={self._reserved_total_usd:.4f}, est={est:.4f}, cap={self.cap_usd})"
                )
            if est <= 0.0:
                return None
            self._reservation_seq += 1
            token = BudgetReservation(
                token_id=self._reservation_seq,
                amount_usd=est,
                purpose=purpose,
            )
            self._reservations[token.token_id] = token
            self._recompute_reserved_locked()
            return token

    def release_reservation(self, reservation: Optional[BudgetReservation]) -> None:
        """Idempotently release an active pre-flight reservation."""
        if reservation is None:
            return
        with self._lock:
            if reservation.settled:
                return
            stored = self._reservations.pop(reservation.token_id, None)
            reservation.settled = True
            if stored is not None:
                self._recompute_reserved_locked()

    def settle_reservations(
        self,
        reservations: list[BudgetReservation] | tuple[BudgetReservation, ...],
        call_id: int,
        actual_cost_usd: float,
        purpose: str,
    ) -> None:
        """Atomically release one or more reservations and commit actual cost."""
        with self._lock:
            removed = False
            for reservation in reservations:
                if reservation is not None and not reservation.settled:
                    stored = self._reservations.pop(reservation.token_id, None)
                    reservation.settled = True
                    if stored is not None:
                        removed = True
            if removed:
                self._recompute_reserved_locked()
            self._record_cost_locked(call_id, actual_cost_usd, purpose)

    def settle_reservation(
        self,
        reservation: Optional[BudgetReservation],
        call_id: int,
        actual_cost_usd: float,
        purpose: str,
    ) -> None:
        """Atomically release a reservation and commit the actual call cost."""
        self.settle_reservations(
            () if reservation is None else (reservation,),
            call_id,
            actual_cost_usd,
            purpose,
        )

    def _record_cost_locked(self, call_id: int, cost_usd: float, purpose: str) -> None:
        cid = int(call_id)
        if cid <= self._last_call_id:
            # Another thread's _ensure_current() already swept this call row
            # from SQLite; resync from DB to avoid double-counting.
            self._refresh_spend()
            return
        cost = float(cost_usd)
        self._last_call_id = cid
        self._total_spend_usd += cost
        if purpose in ADVISORY_SELECTION_PURPOSES:
            self._helper_spend_usd += cost
        elif self._uses_report_reserve(purpose):
            self._report_spend_usd += cost
        elif self._uses_oracle_reserve(purpose):
            self._oracle_spend_usd += cost
        else:
            self._world_spend_usd += cost

    def record_cost(self, call_id: int, cost_usd: float, purpose: str) -> None:
        """Advance cached totals after the gateway appends one durable call row."""
        with self._lock:
            self._record_cost_locked(call_id, cost_usd, purpose)

    def _uses_oracle_reserve(self, purpose: str) -> bool:
        return purpose == "oracle" or (
            self.oracle_plan_in_reserve and purpose == "oracle_plan")

    @staticmethod
    def _uses_report_reserve(purpose: str) -> bool:
        return purpose == "report_narrative"

    def total_spend(self) -> float:
        with self._lock:
            self._ensure_current()
            return self._total_spend_usd

    def oracle_spend(self) -> float:
        with self._lock:
            self._ensure_current()
            return self._oracle_spend_usd

    def world_spend(self) -> float:
        with self._lock:
            self._ensure_current()
            return self._world_spend_usd

    def report_spend(self) -> float:
        with self._lock:
            self._ensure_current()
            return self._report_spend_usd

    def reserved_spend(self) -> float:
        with self._lock:
            return self._reserved_total_usd

    @property
    def world_budget(self) -> float:
        if self.cap_usd is None:
            return float("inf")
        return max(
            0.01,
            self.cap_usd - self.oracle_reserve_usd - self.report_reserve_usd - self.helper_reserve_usd)

    def _calculate_level(self) -> int:
        if self.cap_usd is None:
            return 0
        frac = self._world_spend_usd / self.world_budget
        lvl = 0
        for i, t in enumerate(self.thresholds):
            if frac + 1e-12 >= t:
                lvl = i + 1
        if self._world_spend_usd + 1e-12 >= self.world_budget:
            lvl = len(self.thresholds) + 1  # pause level
        return lvl

    def level(self) -> int:
        with self._lock:
            self._ensure_current()
            self._level = self._calculate_level()
            return self._level

    def conversation_pairs(self) -> int:
        return {0: self.base_conversation_pairs, 1: 8, 2: 4, 3: 0}.get(min(self.level(), 3), 0)

    def cadence_multiplier(self) -> int:
        return {0: 1, 1: 1, 2: 2, 3: 4}.get(min(self.level(), 3), 4)

    def citizens_enabled(self) -> bool:
        return self.level() < 3

    def should_pause(self) -> bool:
        return self.level() >= len(self.thresholds) + 1

    def can_spend(self, est_cost: float, purpose: str) -> bool:
        with self._lock:
            return self._can_spend_locked(est_cost, purpose)

    def status(self) -> dict:
        with self._lock:
            self._ensure_current()
            lvl = self._calculate_level()
            self._level = lvl
            out = {
                "cap_usd": self.cap_usd, "oracle_reserve_usd": self.oracle_reserve_usd,
                "report_reserve_usd": self.report_reserve_usd,
                "total_spend_usd": round(self._total_spend_usd, 4),
                "world_spend_usd": round(self._world_spend_usd, 4),
                "oracle_spend_usd": round(self._oracle_spend_usd, 4),
                "report_spend_usd": round(self._report_spend_usd, 4),
                **({"helper_reserve_usd": self.helper_reserve_usd,
                    "helper_spend_usd": round(self._helper_spend_usd, 4)}
                   if self.helper_reserve_usd or self._helper_spend_usd else {}),
                **({"reserved_usd": round(self._reserved_total_usd, 4)}
                   if self._reserved_total_usd > 0 else {}),
                "level": lvl,
                "conversation_pairs": {0: self.base_conversation_pairs, 1: 8, 2: 4, 3: 0}.get(min(lvl, 3), 0),
                "cadence_multiplier": {0: 1, 1: 1, 2: 2, 3: 4}.get(min(lvl, 3), 4),
                "citizens_enabled": lvl < 3,
                "fraction": (round(self._total_spend_usd / self.cap_usd, 4)
                             if self.cap_usd else None),
            }
            return out


__all__ = [
    "ADVISORY_SELECTION_PURPOSES",
    "BudgetExceeded",
    "BudgetReservation",
    "Governor",
    "PriorityProviderGate",
    "REPLAY_OPERATIONAL_PURPOSES",
]
