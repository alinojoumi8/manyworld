#!/usr/bin/env node
/**
 * Zero-build Node ESM external agent using the compiled `@agent-economy/client` TypeScript SDK.
 * Supports both REST (`MANYWORLD_TRANSPORT=rest`, default) and Streamable HTTP MCP (`MANYWORLD_TRANSPORT=mcp`).
 */
import { AgentEconomyClient, AgentRunner, McpAgentClient } from "../typescript/dist/index.js";

function choosePrudentAction(turn) {
  const catalog = Array.isArray(turn.action_catalog) ? turn.action_catalog : [];
  const observations = turn.observations ?? {};
  const selfObs = observations.self ?? observations.agent ?? {};
  const banks = Array.isArray(observations.banks) ? observations.banks : [];

  const canMove = catalog.some((item) => item.type === "move_deposits");
  const myBankId = selfObs.bank_id;
  if (canMove && myBankId !== undefined && myBankId !== null) {
    const myBank = banks.find((b) => b.id === myBankId);
    const signal = String(myBank?.confidence_signal ?? "").toLowerCase();
    if (signal === "strained" || signal === "distressed" || signal === "critical") {
      const safer = banks.find(
        (b) =>
          b.id !== myBankId &&
          String(b.status ?? "open") === "open" &&
          !["strained", "distressed", "critical"].includes(
            String(b.confidence_signal ?? "").toLowerCase(),
          ),
      );
      if (safer) {
        return {
          action: { type: "move_deposits", to_bank_id: Number(safer.id) },
          rationaleSummary: `TS agent moving deposits from bank ${myBankId} to bank ${safer.id}.`,
        };
      }
    }
  }

  return {
    action: { type: "do_nothing" },
    rationaleSummary: "TS agent holding liquid position.",
  };
}

const baseUrl = process.env.MANYWORLD_BASE_URL ?? "";
const mcpUrl = process.env.MANYWORLD_MCP_URL ?? "";
const token = process.env.MANYWORLD_AGENT_TOKEN ?? "";
const maxTurns = Number(process.env.MANYWORLD_TICKS ?? "30");
const transport = (process.env.MANYWORLD_TRANSPORT ?? "rest").toLowerCase();

if (!token) {
  console.error("MANYWORLD_AGENT_TOKEN is required");
  process.exit(2);
}

const client =
  transport === "mcp"
    ? new McpAgentClient(mcpUrl || `${baseUrl.replace(/\/$/, "")}/mcp`, token)
    : new AgentEconomyClient(baseUrl, token);

if (client instanceof McpAgentClient) {
  await client.initialize();
}

const runner = new AgentRunner(client, { waitSeconds: 15, keyPrefix: "ts-node" });
const summary = await runner.run(choosePrudentAction, { maxTurns });
console.log(JSON.stringify(summary.toConnectorEvidence()));
