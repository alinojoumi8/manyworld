"""LLM transport error hierarchy and unified provider-failure epilogues.

Consolidates exception types, transient-retry classification, and the shared
``finalize_provider_failure`` epilogue that logs both the operational metric
and (for non-operational purposes) the ``provider_failure`` world event.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from observability import get_logger, log_event as operational_log
from .adapters import AdapterTimeoutError
from .budget import REPLAY_OPERATIONAL_PURPOSES
from .readiness import ProviderConfigurationError
from .router import LLMRequest, sanitize_provider_error

logger = get_logger("llm")


def _transient_provider_error(exc: BaseException) -> bool:
    """Whether a legacy-route failure may heal on retry."""
    if isinstance(exc, (PermissionError, ProviderConfigurationError)):
        return False
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError, AdapterTimeoutError, OSError)):
        return True
    if isinstance(exc, (KeyError, TypeError, ValueError, AttributeError)):
        return False
    return True


class ProviderUnavailable(Exception):
    """A routed provider failed after retry; the world must pause visibly."""

    def __init__(self, provider: str, model: str, purpose: str, message: str, *,
                 latency_ms: int = 0, attempts: int = 1):
        self.provider = provider
        self.model = model
        self.purpose = purpose
        self.message = sanitize_provider_error(message)
        self.latency_ms = latency_ms
        self.attempts = attempts
        super().__init__(f"{provider}/{model} failed for {purpose}: {self.message}")

    def as_dict(self) -> dict:
        return {
            "provider": self.provider, "model": self.model, "purpose": self.purpose,
            "error": self.message, "latency_ms": self.latency_ms, "attempts": self.attempts,
        }


class GatewayInterrupted(Exception):
    """The operator interrupted an in-flight provider cooldown."""


class _RouteAttemptFailed(Exception):
    def __init__(self, error: BaseException, attempt_id: int | None):
        self.error = error
        self.attempt_id = attempt_id
        super().__init__(str(error))


class _RoutePlanExhausted(Exception):
    def __init__(self, error: BaseException, attempt_ids: list[int]):
        self.error = error
        self.attempt_ids = attempt_ids
        super().__init__(str(error))


class ReplayReferenceError(ProviderUnavailable):
    """Recorded replay provenance cannot be bound to one local event."""

    def __init__(self, message: str):
        super().__init__(
            "replay", "recorded-provenance", "event_reference", message,
            attempts=0)


def finalize_provider_failure(
    store: Any,
    run_id: str,
    req: LLMRequest,
    *,
    provider: str,
    model: str,
    message: str,
    latency_ms: int,
    attempts: int,
    log_event_name: str | None = "llm.request.failed",
    error_type: str | None = None,
) -> ProviderUnavailable:
    """Build ``ProviderUnavailable``, persist the world event, and emit ops logs."""
    failure = ProviderUnavailable(
        provider,
        model,
        req.purpose,
        message,
        latency_ms=latency_ms,
        attempts=attempts,
    )
    if req.purpose not in REPLAY_OPERATIONAL_PURPOSES:
        store.log_event(
            req.tick,
            "provider_failure",
            failure.as_dict(),
            phase="LLM",
            importance=5.0,
        )
    if log_event_name:
        extra: dict[str, Any] = {}
        if error_type is not None:
            extra["error_type"] = error_type
        operational_log(
            logger,
            logging.ERROR,
            log_event_name,
            run_id=run_id,
            provider=provider,
            model=model,
            role=req.role,
            purpose=req.purpose,
            agent_id=req.agent_id,
            tick=req.tick,
            latency_ms=latency_ms,
            attempts=failure.attempts,
            error=failure.message,
            **extra,
        )
    return failure


__all__ = [
    "GatewayInterrupted",
    "ProviderUnavailable",
    "ReplayReferenceError",
    "_RouteAttemptFailed",
    "_RoutePlanExhausted",
    "_transient_provider_error",
    "finalize_provider_failure",
]
