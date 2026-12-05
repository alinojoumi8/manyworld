#!/usr/bin/env python3
"""Runnable Streamable HTTP MCP agent using Manyworld's McpAgentClient + AgentRunner.

Connects to `/mcp` over JSON-RPC 2.0, negotiates protocol version + session ID,
and executes turns with automatic projection-hash binding and idempotency keys.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
from typing import Any

_SDK_SRC = Path(__file__).resolve().parents[1] / "python" / "src"
if str(_SDK_SRC) not in sys.path:
    sys.path.insert(0, str(_SDK_SRC))

from agent_economy import AgentDecision, AgentRunner, McpAgentClient


def choose_mcp_action(turn: dict[str, Any]) -> AgentDecision:
    """Inspect turn catalog via MCP and preserve capital during bank stress."""
    catalog = turn.get("action_catalog") or []
    observations = turn.get("observations") or {}
    self_obs = observations.get("self") or observations.get("agent") or {}
    banks = observations.get("banks") or []

    move_spec = next((item for item in catalog if item.get("type") == "move_deposits"), None)
    my_bank_id = self_obs.get("bank_id")
    if move_spec and my_bank_id is not None and isinstance(banks, list):
        my_bank = next((b for b in banks if b.get("id") == my_bank_id), None)
        if my_bank and str(my_bank.get("confidence_signal", "")).lower() in {"strained", "distressed", "critical"}:
            safer = next(
                (
                    b
                    for b in banks
                    if b.get("id") != my_bank_id
                    and str(b.get("status", "open")) == "open"
                    and str(b.get("confidence_signal", "")).lower() not in {"strained", "distressed", "critical"}
                ),
                None,
            )
            if safer is not None:
                return AgentDecision(
                    action={"type": "move_deposits", "to_bank_id": int(safer["id"])},
                    rationale_summary=f"MCP agent moving deposits from bank {my_bank_id} to bank {safer['id']}.",
                )

    return AgentDecision(
        action={"type": "do_nothing"},
        rationale_summary="MCP agent holding steady this tick.",
    )


def main() -> int:
    mcp_url = os.environ.get("MANYWORLD_MCP_URL") or (
        os.environ["MANYWORLD_BASE_URL"].rstrip("/") + "/mcp"
    )
    token = os.environ["MANYWORLD_AGENT_TOKEN"]
    max_turns_raw = os.environ.get("MANYWORLD_TICKS")
    max_turns = int(max_turns_raw) if max_turns_raw else 30

    with McpAgentClient(mcp_url, token) as client:
        client.initialize()
        runner = AgentRunner(client, wait_seconds=15.0, key_prefix="py-mcp")
        summary = runner.run(choose_mcp_action, max_turns=max_turns)
        print(json.dumps(summary.connector_evidence(), sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
