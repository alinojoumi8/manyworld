"""Public Python SDK for Manyworld external agents (REST, MCP, and AgentRunner)."""

from .client import AgentEconomyClient, AgentEconomyError
from .mcp import DEFAULT_MCP_PROTOCOL_VERSION, McpAgentClient
from .runner import AgentDecision, AgentRunner, RunnerSummary, TurnResult

ManyworldClient = AgentEconomyClient
ManyworldRunner = AgentRunner

__all__ = [
    "AgentDecision",
    "AgentEconomyClient",
    "AgentEconomyError",
    "AgentRunner",
    "DEFAULT_MCP_PROTOCOL_VERSION",
    "ManyworldClient",
    "ManyworldRunner",
    "McpAgentClient",
    "RunnerSummary",
    "TurnResult",
]
