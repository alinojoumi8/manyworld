#!/usr/bin/env node
/**
 * Zero-build Node ESM external agent using the compiled `@agent-economy/client` TypeScript SDK.
 * Supports both REST (`MANYWORLD_TRANSPORT=rest`, default) and Streamable HTTP MCP (`MANYWORLD_TRANSPORT=mcp`).
 */
import { AgentEconomyClient, AgentRunner, McpAgentClient } from "../typescript/dist/index.js";

function choosePrudentAction(turn) {
  const catalog = Array.isArray(turn.action_catalog) ? turn.action_catalog : [];
  const observations = turn.observations ?? {};
  const selfObs = observations.actor ?? observations.self ?? observations.agent ?? {};
  const banks = Array.isArray(observations.banks) ? observations.banks : [];

  const moveEntry = catalog.find((item) => item.type === "move_deposits" && item.enabled !== false);
  const myBankId = selfObs.bank_id;
  if (moveEntry && myBankId !== undefined && myBankId !== null && banks.length > 0) {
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
  if (moveEntry) {
    const metrics = observations.metrics ?? {};
    const fields = Array.isArray(moveEntry.fields) ? moveEntry.fields : [];
    const toField = fields.find((f) => f.name === "to_bank_id");
    const options = Array.isArray(toField?.options) ? toField.options : [];
    const reserveByBank = new Map();
    for (const [key, val] of Object.entries(metrics)) {
      if (key.startsWith("bank_reserve_ratio:")) {
        const bid = Number(key.slice("bank_reserve_ratio:".length));
        if (Number.isInteger(bid) && typeof val === "number") reserveByBank.set(bid, val);
      }
    }
    if (options.length > 0 && reserveByBank.size > 0) {
      const minReserve = Math.min(...reserveByBank.values());
      if (minReserve < 0.08) {
        let bestDest = null;
        let bestReserve = -1;
        for (const opt of options) {
          const destId = Number(opt.value);
          const ratio = reserveByBank.get(destId) ?? 0;
          if (Number.isInteger(destId) && ratio > bestReserve) {
            bestReserve = ratio;
            bestDest = destId;
          }
        }
        if (bestDest !== null && bestReserve >= 0.12) {
          return {
            action: { type: "move_deposits", to_bank_id: bestDest },
            rationaleSummary: `TS agent moving deposits to higher-reserve bank ${bestDest}.`,
          };
        }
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
