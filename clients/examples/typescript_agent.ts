/**
 * TypeScript SDK + Vercel AI SDK adapter example for Manyworld Arena.
 *
 * Build the TypeScript client first: `pnpm --dir clients/typescript build`
 * For zero-build Node execution, see `clients/examples/typescript_agent.mjs`.
 */
import {
  AgentDecision,
  AgentEconomyClient,
  AgentRunner,
  JsonObject,
  McpAgentClient,
  TurnEnvelope,
} from "../typescript/dist/index.js";

export function choosePrudentAction(turn: TurnEnvelope): AgentDecision {
  const catalog = Array.isArray(turn.action_catalog) ? turn.action_catalog : [];
  const observations = (turn.observations ?? {}) as JsonObject;
  const selfObs = ((observations.actor ?? observations.self ?? observations.agent ?? {}) as JsonObject);
  const banks = Array.isArray(observations.banks) ? (observations.banks as JsonObject[]) : [];

  const moveEntry = catalog.find(
    (item) => item.type === "move_deposits" && item.enabled !== false,
  ) as JsonObject | undefined;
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
          rationaleSummary: `Moving deposits from strained bank ${myBankId} to bank ${safer.id}.`,
        };
      }
    }
  }
  if (moveEntry) {
    const metrics = (observations.metrics ?? {}) as Record<string, unknown>;
    const fields = Array.isArray(moveEntry.fields) ? (moveEntry.fields as JsonObject[]) : [];
    const toField = fields.find((f) => f.name === "to_bank_id");
    const options = Array.isArray(toField?.options) ? (toField.options as JsonObject[]) : [];
    const reserveByBank = new Map<number, number>();
    for (const [key, val] of Object.entries(metrics)) {
      if (key.startsWith("bank_reserve_ratio:")) {
        const bid = Number(key.slice("bank_reserve_ratio:".length));
        if (Number.isInteger(bid) && typeof val === "number") reserveByBank.set(bid, val);
      }
    }
    if (options.length > 0 && reserveByBank.size > 0) {
      const minReserve = Math.min(...reserveByBank.values());
      if (minReserve < 0.08) {
        let bestDest: number | null = null;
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
            rationaleSummary: `Moving deposits to higher-reserve bank ${bestDest}.`,
          };
        }
      }
    }
  }

  return {
    action: { type: "do_nothing" },
    rationaleSummary: "Holding liquid position.",
  };
}

/**
 * Minimal Vercel AI SDK (`generateText`) decision adapter.
 * Pass your own `generateText` + `model` without locking this package to one SDK version.
 */
export function makeVercelAiDecisionFn(
  generateJson: (prompt: string) => Promise<JsonObject>,
): (turn: TurnEnvelope) => Promise<AgentDecision> {
  return async (turn: TurnEnvelope): Promise<AgentDecision> => {
    const allowed = new Set(
      (turn.action_catalog ?? []).map((item) => String(item.type ?? "")),
    );
    const prompt = JSON.stringify({
      instruction: "Return {\"action\": <catalog action>, \"rationale_summary\": \"...\"}",
      target_tick: turn.target_tick,
      observations: turn.observations,
      action_catalog: turn.action_catalog,
    });
    const parsed = await generateJson(prompt);
    const candidate = (parsed.action ?? { type: "do_nothing" }) as JsonObject;
    const action = allowed.has(String(candidate.type ?? ""))
      ? candidate
      : { type: "do_nothing" };
    return {
      action,
      rationaleSummary: String(parsed.rationale_summary ?? "").slice(0, 500),
    };
  };
}

export async function runFromEnv(): Promise<void> {
  const baseUrl = process.env.MANYWORLD_BASE_URL ?? "";
  const mcpUrl = process.env.MANYWORLD_MCP_URL ?? "";
  const token = process.env.MANYWORLD_AGENT_TOKEN ?? "";
  const maxTurns = Number(process.env.MANYWORLD_TICKS ?? "30");
  const transport = (process.env.MANYWORLD_TRANSPORT ?? "rest").toLowerCase();

  const client =
    transport === "mcp"
      ? new McpAgentClient(mcpUrl || `${baseUrl.replace(/\/$/, "")}/mcp`, token)
      : new AgentEconomyClient(baseUrl, token);

  const runner = new AgentRunner(client, { waitSeconds: 15, keyPrefix: "ts-example" });
  const summary = await runner.run(choosePrudentAction, { maxTurns });
  console.log(JSON.stringify(summary.toConnectorEvidence()));
}
