"""Provider-agnostic LLM tool-calling & LangGraph adapter template for Manyworld.

Supports OpenAI, Anthropic, Gemini, DeepSeek, or any callable returning JSON
`{"action": {...}, "rationale_summary": "..."}`, validating every proposed
action against the turn's `action_catalog` before submission.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
import json
import os
from pathlib import Path
import sys
from typing import Any

import httpx

_SDK_SRC = Path(__file__).resolve().parents[1] / "python" / "src"
if str(_SDK_SRC) not in sys.path:
    sys.path.insert(0, str(_SDK_SRC))

from agent_economy import AgentDecision, AgentEconomyClient, AgentRunner

SYSTEM_PROMPT = (
    "You control one citizen inside a deterministic Manyworld economic simulation. "
    "Return ONLY valid JSON: {\"action\": {<catalog action>}, \"rationale_summary\": \"...\"}. "
    "Choose strictly from the supplied `action_catalog`; if unsure, emit {\"type\": \"do_nothing\"}."
)


def validate_catalog_action(action: Any, catalog: list[dict[str, Any]]) -> dict[str, Any]:
    """Ensure an LLM-chosen action type exists in the turn catalog; fail safe to do_nothing."""
    if not isinstance(action, Mapping):
        return {"type": "do_nothing"}
    action_type = str(action.get("type", "")).strip()
    allowed_types = {str(item.get("type", "")) for item in catalog if isinstance(item, Mapping)}
    if action_type not in allowed_types:
        return {"type": "do_nothing"}
    return dict(action)


def make_openai_compatible_completer(
    *,
    api_url: str = "https://api.openai.com/v1/chat/completions",
    api_key_env: str = "OPENAI_API_KEY",
    model: str = "gpt-4o-mini",
    timeout: float = 30.0,
) -> Callable[[dict[str, Any]], AgentDecision]:
    """Build a DecisionFn backed by any OpenAI-compatible Chat Completions endpoint
    (OpenAI, DeepSeek, OpenRouter, vLLM, etc.)."""

    def decide(turn: dict[str, Any]) -> AgentDecision:
        api_key = os.environ.get(api_key_env, "").strip()
        if not api_key:
            return AgentDecision(
                action={"type": "do_nothing"},
                rationale_summary=f"{api_key_env} not set; falling back to do_nothing.",
            )
        catalog = list(turn.get("action_catalog") or [])
        prompt_payload = {
            "target_tick": turn.get("target_tick"),
            "observations": turn.get("observations"),
            "action_catalog": catalog,
        }
        response = httpx.post(
            api_url,
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json={
                "model": model,
                "temperature": 0.2,
                "response_format": {"type": "json_object"},
                "messages": [
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": json.dumps(prompt_payload, sort_keys=True)},
                ],
            },
            timeout=timeout,
        )
        response.raise_for_status()
        content = response.json()["choices"][0]["message"]["content"]
        parsed = json.loads(content)
        action = validate_catalog_action(parsed.get("action"), catalog)
        rationale = str(parsed.get("rationale_summary", ""))[:500]
        return AgentDecision(action=action, rationale_summary=rationale)

    return decide


def build_langgraph_turn_node(
    runner: AgentRunner,
    decision_fn: Callable[[dict[str, Any]], AgentDecision],
) -> Callable[[dict[str, Any]], dict[str, Any]]:
    """Return a LangGraph-compatible state node function `(state) -> state_patch`.

    Example:
        graph.add_node("manyworld_turn", build_langgraph_turn_node(runner, decide))
    """

    def manyworld_turn_node(state: dict[str, Any]) -> dict[str, Any]:
        result = runner.step(decision_fn)
        history = list(state.get("receipts", []))
        history.append(
            {
                "target_tick": result.target_tick,
                "submission_id": result.submission_id,
                "status": result.status,
                "action": result.action,
            }
        )
        return {
            "last_tick": result.target_tick,
            "last_status": result.status,
            "receipts": history,
        }

    return manyworld_turn_node


def main() -> int:
    base_url = os.environ["MANYWORLD_BASE_URL"]
    token = os.environ["MANYWORLD_AGENT_TOKEN"]
    max_turns = int(os.environ.get("MANYWORLD_TICKS", "10"))
    decision_fn = make_openai_compatible_completer(
        api_url=os.environ.get("LLM_API_URL", "https://api.openai.com/v1/chat/completions"),
        api_key_env=os.environ.get("LLM_API_KEY_ENV", "OPENAI_API_KEY"),
        model=os.environ.get("LLM_MODEL", "gpt-4o-mini"),
    )
    with AgentEconomyClient(base_url, token) as client:
        runner = AgentRunner(client, wait_seconds=15.0, key_prefix="py-llm")
        summary = runner.run(decision_fn, max_turns=max_turns)
        print(json.dumps(summary.connector_evidence(), sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
