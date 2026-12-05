import {
  ActionSubmission,
  AgentEconomyClient,
  AgentEconomyError,
  JsonObject,
  TurnEnvelope,
} from "./client.js";
import { McpAgentClient } from "./mcp.js";

export interface GatewayClient {
  identity(): Promise<JsonObject>;
  turn(options?: { afterTick?: number; waitSeconds?: number }): Promise<TurnEnvelope>;
  submitAction(submission: ActionSubmission): Promise<JsonObject>;
  receipt(submissionId: string): Promise<JsonObject>;
}

export interface AgentDecision {
  action: JsonObject;
  rationaleSummary?: string;
}

export type DecisionReturn = AgentDecision | JsonObject;
export type DecisionFn = (turn: TurnEnvelope) => DecisionReturn | Promise<DecisionReturn>;

export interface TurnResult {
  targetTick: number;
  completedTick: number;
  projectionHash: string;
  idempotencyKey: string;
  action: JsonObject;
  receipt: JsonObject;
  submissionId: string;
  status: string;
  attempts: number;
  staleRetries: number;
}

export interface ConnectorEvidence {
  transport: string;
  run_id: string;
  actor_id: number | null;
  connection_id: string;
  turns_completed: number;
  executed_receipts: Array<{
    submission_id: string;
    target_tick: number;
    status: string;
    action_type: string;
    event_ids: number[];
    resulting_state_hash: string | null;
  }>;
  stale_count: number;
  rejected_count: number;
}

export interface RunnerSummary {
  transport: string;
  runId: string;
  actorId: number | null;
  connectionId: string;
  turns: TurnResult[];
  errors: string[];
  toConnectorEvidence(): ConnectorEvidence;
}

export interface AgentRunnerOptions {
  waitSeconds?: number;
  keyPrefix?: string;
  maxRetries?: number;
  maxStaleRetries?: number;
  backoffBaseMs?: number;
  backoffMaxMs?: number;
  confirmReceipt?: boolean;
  receiptPollIntervalMs?: number;
  receiptTimeoutMs?: number;
  sleepFn?: (ms: number) => Promise<void>;
}

export interface RunOptions {
  maxTurns?: number;
  stopAtTick?: number;
  stopWhen?: (result: TurnResult) => boolean;
  onTurn?: (result: TurnResult) => void | Promise<void>;
}

const RETRYABLE_STATUSES = new Set([408, 429, 500, 502, 503, 504]);

function defaultSleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function normalizeDecision(raw: DecisionReturn): AgentDecision {
  if ("action" in raw && typeof raw.action === "object" && raw.action !== null && !("type" in raw)) {
    const decision = raw as AgentDecision;
    return {
      action: { ...decision.action },
      rationaleSummary: decision.rationaleSummary ?? "",
    };
  }
  return { action: { ...(raw as JsonObject) }, rationaleSummary: "" };
}

function isRetryable(err: unknown): boolean {
  if (err instanceof AgentEconomyError) {
    return RETRYABLE_STATUSES.has(err.statusCode);
  }
  return err instanceof TypeError || (err instanceof Error && err.name === "AbortError");
}

export class AgentRunner {
  private readonly client: GatewayClient;
  private readonly waitSeconds: number;
  private readonly keyPrefix: string;
  private readonly maxRetries: number;
  private readonly maxStaleRetries: number;
  private readonly backoffBaseMs: number;
  private readonly backoffMaxMs: number;
  private readonly confirmReceipt: boolean;
  private readonly receiptPollIntervalMs: number;
  private readonly receiptTimeoutMs: number;
  private readonly sleepFn: (ms: number) => Promise<void>;
  private lastTargetTick: number | undefined;

  constructor(client: GatewayClient, options: AgentRunnerOptions = {}) {
    this.client = client;
    this.waitSeconds = options.waitSeconds ?? 30;
    this.keyPrefix = (options.keyPrefix ?? `ts-runner-${Math.random().toString(36).slice(2, 10)}`)
      .trim()
      .slice(0, 48);
    this.maxRetries = Math.max(0, options.maxRetries ?? 3);
    this.maxStaleRetries = Math.max(0, options.maxStaleRetries ?? 2);
    this.backoffBaseMs = Math.max(0, options.backoffBaseMs ?? 250);
    this.backoffMaxMs = Math.max(this.backoffBaseMs, options.backoffMaxMs ?? 4000);
    this.confirmReceipt = Boolean(options.confirmReceipt ?? false);
    this.receiptPollIntervalMs = Math.max(10, options.receiptPollIntervalMs ?? 100);
    this.receiptTimeoutMs = Math.max(0, options.receiptTimeoutMs ?? 5000);
    this.sleepFn = options.sleepFn ?? defaultSleep;
  }

  get transportName(): string {
    if (this.client instanceof McpAgentClient) return "mcp";
    if (this.client instanceof AgentEconomyClient) return "rest";
    return "custom";
  }

  buildIdempotencyKey(targetTick: number, projectionHash: string, attemptNonce = 0): string {
    const hashSlice = String(projectionHash || "0000000000000000").slice(0, 16);
    return `${this.keyPrefix}-t${targetTick}-${hashSlice}-a${attemptNonce}`.slice(0, 128);
  }

  private async callWithRetry<T>(fn: () => Promise<T>): Promise<{ value: T; attempts: number }> {
    let attempts = 0;
    while (true) {
      attempts += 1;
      try {
        const value = await fn();
        return { value, attempts };
      } catch (err) {
        if (attempts > this.maxRetries || !isRetryable(err)) {
          throw err;
        }
        const delay = Math.min(this.backoffMaxMs, this.backoffBaseMs * 2 ** (attempts - 1));
        if (delay > 0) await this.sleepFn(delay);
      }
    }
  }

  private async maybeConfirmReceipt(receipt: JsonObject): Promise<JsonObject> {
    if (!this.confirmReceipt || String(receipt.status) !== "queued") return receipt;
    const submissionId = String(receipt.submission_id ?? "");
    if (!submissionId) return receipt;
    const deadline = Date.now() + this.receiptTimeoutMs;
    let current = receipt;
    while (String(current.status) === "queued" && Date.now() < deadline) {
      await this.sleepFn(this.receiptPollIntervalMs);
      try {
        const polled = await this.callWithRetry(() => this.client.receipt(submissionId));
        current = polled.value;
      } catch {
        break;
      }
    }
    return current;
  }

  async step(
    decisionFn: DecisionFn,
    options: { afterTick?: number; waitSeconds?: number } = {},
  ): Promise<TurnResult> {
    let effectiveAfter = options.afterTick ?? this.lastTargetTick;
    const effectiveWait = options.waitSeconds ?? this.waitSeconds;
    let staleRetries = 0;
    let totalAttempts = 0;

    while (true) {
      const polled = await this.callWithRetry(() =>
        this.client.turn({ afterTick: effectiveAfter, waitSeconds: effectiveWait }),
      );
      totalAttempts += polled.attempts;
      const turn = polled.value;
      const targetTick = Number(turn.target_tick);
      if (effectiveAfter !== undefined && targetTick <= effectiveAfter) {
        // Long-poll timed out on an unchanged tick: repoll without invoking
        // decisionFn, submitting duplicates, or counting toward maxTurns.
        if (effectiveWait <= 0 && this.backoffBaseMs > 0) {
          await this.sleepFn(this.backoffBaseMs);
        }
        continue;
      }
      const completedTick = Number(turn.completed_tick ?? Math.max(0, targetTick - 1));
      const projectionHash = String(turn.projection_hash);
      const decision = normalizeDecision(await decisionFn(turn));
      const idempotencyKey = this.buildIdempotencyKey(targetTick, projectionHash, staleRetries);

      const submitted = await this.callWithRetry(() =>
        this.client.submitAction({
          target_tick: targetTick,
          action: decision.action,
          observed_projection_hash: projectionHash,
          idempotency_key: idempotencyKey,
          rationale_summary: decision.rationaleSummary ?? "",
        }),
      );
      totalAttempts += submitted.attempts;
      let receipt = submitted.value;

      if (String(receipt.status) === "stale" && staleRetries < this.maxStaleRetries) {
        staleRetries += 1;
        const validators = Array.isArray(receipt.validator_results)
          ? (receipt.validator_results as JsonObject[])
          : [];
        const failed = new Set(
          validators.filter((v) => v.ok === false).map((v) => String(v.validator ?? "")),
        );
        if (!(failed.size === 1 && failed.has("projection_hash"))) {
          effectiveAfter = targetTick;
        }
        continue;
      }

      receipt = await this.maybeConfirmReceipt(receipt);
      this.lastTargetTick = targetTick;
      return {
        targetTick,
        completedTick,
        projectionHash,
        idempotencyKey,
        action: decision.action,
        receipt,
        submissionId: String(receipt.submission_id ?? ""),
        status: String(receipt.status ?? "unknown"),
        attempts: totalAttempts,
        staleRetries,
      };
    }
  }

  async run(decisionFn: DecisionFn, options: RunOptions = {}): Promise<RunnerSummary> {
    const ident = (await this.callWithRetry(() => this.client.identity())).value;
    const turns: TurnResult[] = [];
    const errors: string[] = [];
    const runId = String(ident.run_id ?? "");
    const actorId = ident.actor_id !== undefined && ident.actor_id !== null ? Number(ident.actor_id) : null;
    const connectionId = String(ident.connection_id ?? ident.id ?? "");

    while (true) {
      if (options.maxTurns !== undefined && turns.length >= options.maxTurns) break;
      let result: TurnResult;
      try {
        result = await this.step(decisionFn);
      } catch (err) {
        if (
          err instanceof AgentEconomyError &&
          (err.code === "actor_unavailable" || err.code === "actor_pending")
        ) {
          errors.push(`${err.code}: ${err.message}`);
          break;
        }
        throw err;
      }
      turns.push(result);
      if (options.onTurn) await options.onTurn(result);
      if (options.stopAtTick !== undefined && result.targetTick >= options.stopAtTick) break;
      if (options.stopWhen && options.stopWhen(result)) break;
    }

    const transport = this.transportName;
    return {
      transport,
      runId,
      actorId,
      connectionId,
      turns,
      errors,
      toConnectorEvidence(): ConnectorEvidence {
        return {
          transport,
          run_id: runId,
          actor_id: actorId,
          connection_id: connectionId,
          turns_completed: turns.length,
          executed_receipts: turns.map((item) => ({
            submission_id: item.submissionId,
            target_tick: item.targetTick,
            status: item.status,
            action_type: String(item.action.type ?? "do_nothing"),
            event_ids: Array.isArray(item.receipt.event_ids)
              ? (item.receipt.event_ids as number[])
              : [],
            resulting_state_hash:
              typeof item.receipt.resulting_state_hash === "string"
                ? item.receipt.resulting_state_hash
                : null,
          })),
          stale_count: turns.filter((item) => item.status === "stale").length,
          rejected_count: turns.filter((item) => item.status === "rejected").length,
        };
      },
    };
  }
}
