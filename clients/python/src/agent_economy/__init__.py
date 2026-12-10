"""Public Python SDK for Manyworld external agents (REST, MCP, AgentRunner, and StrategicCohortRunner)."""

from .client import AgentEconomyClient, AgentEconomyError
from .cohort import (
    BackendResponse,
    CallableBackend,
    CitizenMemory,
    CitizenSpec,
    CitizenTurnReceipt,
    CohortBudget,
    CohortDaySummary,
    CohortRunSummary,
    DirectApiBackend,
    ModelRoute,
    SCRUBBED_ENV_ALLOWLIST,
    ScrubbedCliBackend,
    STATIC_COHORT_SYSTEM_PROMPT,
    StrategicCohortRunner,
    TurnDecision,
    build_scrubbed_env,
    fence_untrusted,
    parse_turn_decision,
    validate_action_against_catalog,
)
from .mcp import DEFAULT_MCP_PROTOCOL_VERSION, McpAgentClient
from .runner import AgentDecision, AgentRunner, RunnerSummary, TurnResult

ManyworldClient = AgentEconomyClient
ManyworldRunner = AgentRunner

__all__ = [
    "AgentDecision",
    "AgentEconomyClient",
    "AgentEconomyError",
    "AgentRunner",
    "BackendResponse",
    "CallableBackend",
    "CitizenMemory",
    "CitizenSpec",
    "CitizenTurnReceipt",
    "CohortBudget",
    "CohortDaySummary",
    "CohortRunSummary",
    "DEFAULT_MCP_PROTOCOL_VERSION",
    "DirectApiBackend",
    "ManyworldClient",
    "ManyworldRunner",
    "McpAgentClient",
    "ModelRoute",
    "RunnerSummary",
    "SCRUBBED_ENV_ALLOWLIST",
    "STATIC_COHORT_SYSTEM_PROMPT",
    "ScrubbedCliBackend",
    "StrategicCohortRunner",
    "TurnDecision",
    "TurnResult",
    "build_scrubbed_env",
    "fence_untrusted",
    "parse_turn_decision",
    "validate_action_against_catalog",
]
