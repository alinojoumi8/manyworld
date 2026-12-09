import {
  ActionSubmission,
  AgentEconomyError,
  JsonObject,
  TurnEnvelope,
} from "./client.js";

export const DEFAULT_MCP_PROTOCOL_VERSION = "2025-11-25";

export interface McpClientOptions {
  protocolVersion?: string;
  clientName?: string;
  clientVersion?: string;
  fetcher?: typeof fetch;
}

interface JsonRpcResponse {
  jsonrpc?: string;
  id?: number | string | null;
  result?: JsonObject;
  error?: {
    code?: number;
    message?: string;
    data?: JsonObject;
  };
}

export class McpAgentClient {
  private readonly endpointUrl: string;
  private readonly token: string;
  private readonly fetcher: typeof fetch;
  private readonly protocolVersion: string;
  private readonly clientName: string;
  private readonly clientVersion: string;
  private sessionId: string | null = null;
  private requestId = 0;
  private initialized = false;

  constructor(mcpUrl: string, token: string, options: McpClientOptions = {}) {
    if (!token.trim()) throw new Error("token is required");
    const fetcher = options.fetcher ?? globalThis.fetch;
    if (!fetcher) throw new Error("a Fetch implementation is required");
    const cleaned = mcpUrl.replace(/\/$/, "");
    this.endpointUrl = cleaned.endsWith("/mcp") ? cleaned : `${cleaned}/mcp`;
    this.token = token;
    this.fetcher = fetcher;
    this.protocolVersion = options.protocolVersion ?? DEFAULT_MCP_PROTOCOL_VERSION;
    this.clientName = options.clientName ?? "manyworld-ts-mcp";
    this.clientVersion = options.clientVersion ?? "0.5.0";
  }

  getSessionId(): string | null {
    return this.sessionId;
  }

  private async rpc(method: string, params: JsonObject = {}): Promise<JsonObject> {
    this.requestId += 1;
    const headers = new Headers({
      Authorization: `Bearer ${this.token}`,
      Accept: "application/json",
      "Content-Type": "application/json",
    });
    if (this.sessionId) {
      headers.set("Mcp-Session-Id", this.sessionId);
    }
    const response = await this.fetcher(this.endpointUrl, {
      method: "POST",
      headers,
      body: JSON.stringify({
        jsonrpc: "2.0",
        id: this.requestId,
        method,
        params,
      }),
    });
    const session = response.headers.get("Mcp-Session-Id") ?? response.headers.get("mcp-session-id");
    if (session) this.sessionId = session;

    const body = (await response.json().catch(() => ({}))) as JsonRpcResponse & JsonObject;
    if (!response.ok) {
      const rawDetail = body.detail ?? body.error;
      const detail = typeof rawDetail === "object" && rawDetail !== null ? (rawDetail as JsonObject) : {};
      throw new AgentEconomyError(
        response.status,
        String(detail.code ?? body.error ?? "gateway_error"),
        String(detail.message ?? body.error_description ?? rawDetail ?? response.statusText),
      );
    }
    if (body.error) {
      const data = body.error.data ?? {};
      throw new AgentEconomyError(
        Number(data.status ?? response.status ?? 400),
        String(data.code ?? body.error.code ?? "mcp_error"),
        String(body.error.message ?? "MCP JSON-RPC error"),
      );
    }
    if (!body.result || typeof body.result !== "object") {
      throw new AgentEconomyError(response.status, "invalid_response", "MCP result must be a JSON object");
    }
    return body.result;
  }

  async initialize(): Promise<JsonObject> {
    const result = await this.rpc("initialize", {
      protocolVersion: this.protocolVersion,
      capabilities: {},
      clientInfo: { name: this.clientName, version: this.clientVersion },
    });
    this.initialized = true;
    return result;
  }

  private async ensureInitialized(): Promise<void> {
    if (!this.initialized) await this.initialize();
  }

  async ping(): Promise<JsonObject> {
    await this.ensureInitialized();
    return this.rpc("ping");
  }

  async listTools(): Promise<JsonObject[]> {
    await this.ensureInitialized();
    const result = await this.rpc("tools/list");
    return Array.isArray(result.tools) ? (result.tools as JsonObject[]) : [];
  }

  async callTool<T extends JsonObject = JsonObject>(
    name: string,
    args: JsonObject = {},
  ): Promise<T> {
    await this.ensureInitialized();
    const result = await this.rpc("tools/call", { name, arguments: args });
    let parsed: JsonObject | null =
      result.structuredContent && typeof result.structuredContent === "object"
        ? (result.structuredContent as JsonObject)
        : null;
    if (!parsed && Array.isArray(result.content)) {
      for (const item of result.content) {
        if (item && typeof item === "object" && typeof (item as JsonObject).text === "string") {
          try {
            const candidate = JSON.parse((item as JsonObject).text as string) as unknown;
            if (candidate && typeof candidate === "object" && !Array.isArray(candidate)) {
              parsed = candidate as JsonObject;
              break;
            }
          } catch {
            // ignore non-JSON content block
          }
        }
      }
    }
    if (result.isError) {
      const errBody = parsed ?? {};
      throw new AgentEconomyError(
        Number(errBody.status ?? 400),
        String(errBody.code ?? "mcp_tool_error"),
        String(errBody.message ?? `MCP tool ${name} failed`),
      );
    }
    if (!parsed) {
      throw new AgentEconomyError(502, "invalid_response", `MCP tool ${name} returned no JSON object`);
    }
    return parsed as T;
  }

  identity(): Promise<JsonObject> {
    return this.callTool("ae_identity_get");
  }

  observe(): Promise<JsonObject> {
    return this.callTool("ae_world_observe");
  }

  turn(options: { afterTick?: number; waitSeconds?: number } = {}): Promise<TurnEnvelope> {
    const args: JsonObject = { wait_seconds: options.waitSeconds ?? 0 };
    if (options.afterTick !== undefined) args.after_tick = options.afterTick;
    return this.callTool<TurnEnvelope>("ae_turn_wait", args);
  }

  listActions(): Promise<JsonObject> {
    return this.callTool("ae_actions_list");
  }

  submitAction(submission: ActionSubmission): Promise<JsonObject> {
    return this.callTool("ae_action_submit", {
      target_tick: submission.target_tick,
      action: submission.action,
      observed_projection_hash: submission.observed_projection_hash,
      idempotency_key: submission.idempotency_key,
      rationale_summary: submission.rationale_summary ?? "",
    });
  }

  receipt(submissionId: string): Promise<JsonObject> {
    return this.callTool("ae_action_receipt_get", { submission_id: submissionId });
  }

  events(cursor = 0, limit = 100): Promise<JsonObject> {
    return this.callTool("ae_events_list", { cursor, limit });
  }

  inbox(options: { limit?: number; includeDirectory?: boolean } = {}): Promise<JsonObject> {
    const args: JsonObject = { include_directory: options.includeDirectory ?? true };
    if (options.limit !== undefined) args.limit = options.limit;
    return this.callTool("ae_inbox_read", args);
  }

  commonsRead(
    options: { kind?: "chronological" | "hot"; communityId?: number; limit?: number } = {},
  ): Promise<JsonObject> {
    const args: JsonObject = {
      kind: options.kind ?? "chronological",
      limit: options.limit ?? 30,
    };
    if (options.communityId !== undefined) args.community_id = options.communityId;
    return this.callTool("ae_commons_read", args);
  }

  commonsAct(action: JsonObject): Promise<JsonObject> {
    return this.callTool("ae_commons_act", { action });
  }
}
