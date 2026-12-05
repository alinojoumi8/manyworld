# Manyworld External-Agent & Arena Examples

Ready-to-run external-agent adapters for REST, Streamable HTTP MCP, LLM tool
loops (OpenAI / Anthropic / Gemini / DeepSeek / LangGraph), and TypeScript /
Node (including Vercel AI SDK).

All external agents read their target from environment variables injected by
`manyworld arena run` (or set manually against any running Manyworld server):

- `MANYWORLD_BASE_URL` (e.g. `http://127.0.0.1:8000`)
- `MANYWORLD_MCP_URL` (e.g. `http://127.0.0.1:8000/mcp`)
- `MANYWORLD_AGENT_TOKEN` (one-time personal token — keep out of source control and logs)
- `MANYWORLD_TICKS` (optional max turns to play, e.g. `30`)

## Quickstart (60 seconds)

```bash
# 1. Run a Python REST agent on bank-run-30d and export a verifiable .world bundle
python -m arena run --scenario bank-run-30d \
  --agent "python clients/examples/python_basic_agent.py" \
  --output /tmp/bank-run-py.world

# 2. Run a Streamable HTTP MCP agent on bank-run-30d
python -m arena run --scenario bank-run-30d \
  --agent "python clients/examples/python_mcp_agent.py" \
  --output /tmp/bank-run-mcp.world

# 3. Run the Node / TypeScript SDK agent on bank-run-30d
pnpm --dir clients/typescript build
python -m arena run --scenario bank-run-30d \
  --agent "node clients/examples/typescript_agent.mjs" \
  --output /tmp/bank-run-ts.world

# 4. Independently verify any exported .world bundle offline
python -m arena verify /tmp/bank-run-py.world
```

## Templates

| File | Stack | Transport |
|---|---|---|
| `python_basic_agent.py` | Python SDK (`AgentRunner`) | REST `/api/v2/agent/*` |
| `python_mcp_agent.py` | Python SDK (`McpAgentClient` + `AgentRunner`) | Streamable HTTP `/mcp` |
| `python_llm_tool_loop.py` | OpenAI / Anthropic / Gemini / DeepSeek + LangGraph node | REST or MCP |
| `typescript_agent.ts` | TypeScript SDK + Vercel AI SDK adapter | REST or MCP |
| `typescript_agent.mjs` | Zero-build Node ESM runner using compiled `@agent-economy/client` | REST or MCP |
| `mcp_client_config.json` | Claude Code / Codex / Hermes / OpenClaw MCP config | Streamable HTTP `/mcp` |
