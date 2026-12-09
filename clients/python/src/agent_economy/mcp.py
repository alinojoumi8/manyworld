"""Streamable HTTP MCP client for Manyworld's `/mcp` endpoint."""
from __future__ import annotations

from collections.abc import Mapping
import json
from typing import Any

import httpx

from .client import AgentEconomyError

DEFAULT_MCP_PROTOCOL_VERSION = "2025-11-25"


class McpAgentClient:
    """Synchronous JSON-RPC 2.0 Streamable HTTP client for Manyworld `/mcp`.

    Mirrors ``AgentEconomyClient``'s high-level gateway methods so
    ``AgentRunner`` can drive either REST or MCP identically.
    """

    def __init__(
        self,
        mcp_url: str,
        token: str,
        *,
        protocol_version: str = DEFAULT_MCP_PROTOCOL_VERSION,
        client_name: str = "manyworld-python-mcp",
        client_version: str = "0.5.0",
        timeout: float = 65.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        if not token.strip():
            raise ValueError("token is required")
        cleaned = mcp_url.rstrip("/")
        if cleaned.endswith("/mcp"):
            base_url, endpoint = cleaned[:-4], "/mcp"
        else:
            base_url, endpoint = cleaned, "/mcp"
        self._endpoint = endpoint
        self._protocol_version = protocol_version
        self._client_name = client_name
        self._client_version = client_version
        self._session_id: str | None = None
        self._request_id = 0
        self._initialized = False
        self._client = httpx.Client(
            base_url=base_url,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
            timeout=timeout,
            transport=transport,
        )

    def __enter__(self) -> "McpAgentClient":
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    def close(self) -> None:
        self._client.close()

    @property
    def session_id(self) -> str | None:
        return self._session_id

    def _rpc(self, method: str, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        self._request_id += 1
        req_id = self._request_id
        headers: dict[str, str] = {}
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        payload: dict[str, Any] = {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": method,
            "params": dict(params) if params is not None else {},
        }
        response = self._client.post(self._endpoint, json=payload, headers=headers)
        session = response.headers.get("Mcp-Session-Id") or response.headers.get("mcp-session-id")
        if session:
            self._session_id = session
        if not response.is_success:
            AgentEconomyClient_raise(response)
        try:
            body = response.json()
        except ValueError as exc:
            raise AgentEconomyError(
                response.status_code, "invalid_response", "MCP response was not valid JSON"
            ) from exc
        if not isinstance(body, dict):
            raise AgentEconomyError(
                response.status_code, "invalid_response", "MCP response must be a JSON object"
            )
        if "error" in body and body["error"] is not None:
            raw_err = body["error"]
            err: dict[str, Any] = raw_err if isinstance(raw_err, dict) else {"message": str(raw_err)}
            raw_data = err.get("data")
            data: dict[str, Any] = raw_data if isinstance(raw_data, dict) else {}
            code = str(data.get("code", err.get("code", "mcp_error")))
            message = str(err.get("message", "MCP JSON-RPC error"))
            status = int(data.get("status", response.status_code or 400))
            raise AgentEconomyError(status, code, message)
        result = body.get("result")
        if not isinstance(result, dict):
            raise AgentEconomyError(
                response.status_code, "invalid_response", "MCP result must be a JSON object"
            )
        return result

    def initialize(self) -> dict[str, Any]:
        result = self._rpc(
            "initialize",
            {
                "protocolVersion": self._protocol_version,
                "capabilities": {},
                "clientInfo": {"name": self._client_name, "version": self._client_version},
            },
        )
        self._initialized = True
        return result

    def _ensure_initialized(self) -> None:
        if not self._initialized:
            self.initialize()

    def ping(self) -> dict[str, Any]:
        self._ensure_initialized()
        return self._rpc("ping")

    def list_tools(self) -> list[dict[str, Any]]:
        self._ensure_initialized()
        result = self._rpc("tools/list")
        tools = result.get("tools", [])
        return list(tools) if isinstance(tools, list) else []

    def list_resources(self) -> list[dict[str, Any]]:
        self._ensure_initialized()
        result = self._rpc("resources/list")
        resources = result.get("resources", [])
        return list(resources) if isinstance(resources, list) else []

    def read_resource(self, uri: str) -> dict[str, Any]:
        self._ensure_initialized()
        result = self._rpc("resources/read", {"uri": uri})
        contents = result.get("contents")
        if isinstance(contents, list) and contents:
            first = contents[0]
            if isinstance(first, dict) and isinstance(first.get("text"), str):
                try:
                    parsed = json.loads(first["text"])
                    if isinstance(parsed, dict):
                        return parsed
                except ValueError:
                    pass
        return result

    def call_tool(self, name: str, arguments: Mapping[str, Any] | None = None) -> dict[str, Any]:
        self._ensure_initialized()
        result = self._rpc(
            "tools/call",
            {"name": name, "arguments": dict(arguments) if arguments is not None else {}},
        )
        structured = result.get("structuredContent")
        parsed: dict[str, Any] | None = structured if isinstance(structured, dict) else None
        if parsed is None:
            content = result.get("content")
            if isinstance(content, list):
                for item in content:
                    if isinstance(item, dict) and isinstance(item.get("text"), str):
                        try:
                            candidate = json.loads(item["text"])
                            if isinstance(candidate, dict):
                                parsed = candidate
                                break
                        except ValueError:
                            continue
        if result.get("isError"):
            err_body = parsed or {}
            raise AgentEconomyError(
                int(err_body.get("status", 400)),
                str(err_body.get("code", "mcp_tool_error")),
                str(err_body.get("message", f"MCP tool {name} failed")),
            )
        if parsed is None:
            raise AgentEconomyError(502, "invalid_response", f"MCP tool {name} returned no JSON object")
        return parsed

    # ── High-level gateway methods matching AgentEconomyClient ───────────────
    def identity(self) -> dict[str, Any]:
        return self.call_tool("ae_identity_get")

    def observe(self) -> dict[str, Any]:
        return self.call_tool("ae_world_observe")

    def turn(self, *, after_tick: int | None = None, wait_seconds: float = 0) -> dict[str, Any]:
        args: dict[str, Any] = {"wait_seconds": wait_seconds}
        if after_tick is not None:
            args["after_tick"] = int(after_tick)
        return self.call_tool("ae_turn_wait", args)

    def list_actions(self) -> dict[str, Any]:
        return self.call_tool("ae_actions_list")

    def submit_action(
        self,
        *,
        target_tick: int,
        action: Mapping[str, Any],
        observed_projection_hash: str,
        idempotency_key: str,
        rationale_summary: str = "",
    ) -> dict[str, Any]:
        return self.call_tool(
            "ae_action_submit",
            {
                "target_tick": int(target_tick),
                "action": dict(action),
                "observed_projection_hash": observed_projection_hash,
                "idempotency_key": idempotency_key,
                "rationale_summary": rationale_summary,
            },
        )

    def receipt(self, submission_id: str) -> dict[str, Any]:
        return self.call_tool("ae_action_receipt_get", {"submission_id": submission_id})

    def events(self, *, cursor: int = 0, limit: int = 100) -> dict[str, Any]:
        return self.call_tool("ae_events_list", {"cursor": int(cursor), "limit": int(limit)})

    def inbox(self, *, limit: int | None = None,
              include_directory: bool = True) -> dict[str, Any]:
        args: dict[str, Any] = {"include_directory": bool(include_directory)}
        if limit is not None:
            args["limit"] = int(limit)
        return self.call_tool("ae_inbox_read", args)

    def commons_read(
        self,
        *,
        kind: str = "chronological",
        community_id: int | None = None,
        limit: int = 30,
    ) -> dict[str, Any]:
        args: dict[str, Any] = {"kind": kind, "limit": int(limit)}
        if community_id is not None:
            args["community_id"] = int(community_id)
        return self.call_tool("ae_commons_read", args)

    def commons_act(self, action: Mapping[str, Any]) -> dict[str, Any]:
        return self.call_tool("ae_commons_act", {"action": dict(action)})


def AgentEconomyClient_raise(response: httpx.Response) -> None:
    """Delegate non-2xx HTTP responses to AgentEconomyClient._raise."""
    from .client import AgentEconomyClient

    AgentEconomyClient._raise(response)
