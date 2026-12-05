import { expect, test, type Page } from "@playwright/test";
import { activityFrame } from "./fixtures/activity";

const baseEnvelope = {
  run_id: "run-demo",
  fork_id: null,
  tick: 6,
  semantics_version: 8,
  projection_version: 2,
  policy_version: 1,
  view_key: "view-multiverse",
  snapshot_version: "s8-p2-t6-e10-mv",
  event_cursor: 10,
};

async function installSocket(page: Page) {
  await page.addInitScript(() => {
    class ScriptedSocket extends EventTarget {
      static OPEN = 1;
      static CLOSED = 3;
      readyState = ScriptedSocket.OPEN;
      constructor(_url: string) {
        super();
        queueMicrotask(() => {
          this.dispatchEvent(new Event("open"));
          this.dispatchEvent(new MessageEvent("message", {
            data: JSON.stringify({
              type: "hello",
              run_id: "run-demo",
              fork_id: null,
              tick: 6,
              semantics_version: 8,
              projection_version: 2,
              policy_version: 1,
              view_key: "view-multiverse",
              event_cursor: 10,
              status: "paused",
            }),
          }));
        });
      }
      send(_value: string) {}
      close() {
        this.readyState = ScriptedSocket.CLOSED;
        this.dispatchEvent(new CloseEvent("close", { wasClean: true }));
      }
    }
    Object.defineProperty(window, "WebSocket", { value: ScriptedSocket });
  });
}

async function mockMultiverseApis(page: Page, state: { forked: boolean; capturedForkBody: any; capturedCsrf: string | null }) {
  const baseBranch = {
    run_id: "run-demo",
    parent_run_id: null,
    fork_tick: null,
    tick: 6,
    seed: 42,
    status: "paused",
    label: "Base timeline",
    interventions: [],
    policy_overrides: {},
    created_at: "2026-12-01T00:00:00Z",
    updated_at: "2026-12-01T00:00:10Z",
    is_active: true,
    is_root: true,
    available_checkpoints: [2, 4],
  };
  const forkedBranch = {
    run_id: "fork-hike-t4",
    parent_run_id: "run-demo",
    fork_tick: 4,
    tick: 6,
    seed: 42,
    status: "paused",
    label: "Emergency +450bps hike",
    interventions: [{ kind: "policy_rate", tick: 5, params: { rate_bps: 950 }, label: "Policy rate 950 bps" }],
    policy_overrides: {},
    created_at: "2026-12-01T00:01:00Z",
    updated_at: "2026-12-01T00:01:05Z",
    is_active: false,
    is_root: false,
    available_checkpoints: [],
  };

  const diffPayload = {
    base: { run_id: "run-demo", label: "Base timeline", tick: 6, seed: 42 },
    branch: {
      run_id: "fork-hike-t4",
      label: "Emergency +450bps hike",
      tick: 6,
      seed: 42,
      interventions: forkedBranch.interventions,
    },
    fork_tick: 4,
    compare_tick: 6,
    overlap_end_tick: 6,
    comparison_mode: "aligned_tick",
    macro: {
      summary_cards: [
        { metric: "policy_rate", label: "Policy rate", unit: "bps", base_value: 500, branch_value: 950, delta: 450, pct_delta: 90, direction: "neutral" },
        { metric: "gdp_proxy", label: "GDP proxy", unit: "currency", base_value: 14200, branch_value: 13100, delta: -1100, pct_delta: -7.75, direction: "distressed" },
        { metric: "bank_reserve_ratio:1", label: "Bank #1 reserve ratio", unit: "ratio", base_value: 0.14, branch_value: 0.21, delta: 0.07, pct_delta: 50, direction: "improved" },
      ],
      series: [
        { tick: 4, base: { policy_rate: 500, gdp_proxy: 14000, "bank_reserve_ratio:1": 0.15 }, branch: { policy_rate: 500, gdp_proxy: 14000, "bank_reserve_ratio:1": 0.15 }, delta: { policy_rate: 0, gdp_proxy: 0, "bank_reserve_ratio:1": 0 } },
        { tick: 5, base: { policy_rate: 500, gdp_proxy: 14100, "bank_reserve_ratio:1": 0.145 }, branch: { policy_rate: 950, gdp_proxy: 13500, "bank_reserve_ratio:1": 0.18 }, delta: { policy_rate: 450, gdp_proxy: -600, "bank_reserve_ratio:1": 0.035 } },
        { tick: 6, base: { policy_rate: 500, gdp_proxy: 14200, "bank_reserve_ratio:1": 0.14 }, branch: { policy_rate: 950, gdp_proxy: 13100, "bank_reserve_ratio:1": 0.21 }, delta: { policy_rate: 450, gdp_proxy: -1100, "bank_reserve_ratio:1": 0.07 } },
      ],
    },
    entity_fates: {
      counts: { improved: 1, distressed: 1, unchanged: 1 },
      total: 3,
      truncated: false,
      items: [
        { key: "bank:1", entity_type: "bank", entity_id: 1, name: "First Civic Bank", fate: "improved", severity: 7.0, base_status: "open", branch_status: "open", base_metric: 0.14, branch_metric: 0.21, delta_metric: 0.07, metric_unit: "ratio", reason: "Reserve ratio +7.0 pp" },
        { key: "firm:1", entity_type: "firm", entity_id: 1, name: "Northside Mill", fate: "distressed", severity: 18.0, base_status: "private", branch_status: "private", base_metric: 50000, branch_metric: 41000, delta_metric: -9000, metric_unit: "cents", reason: "Operating cash -90.00 (-18.0%)" },
        { key: "agent:1", entity_type: "agent", entity_id: 1, name: "Alice Mercer", fate: "unchanged", severity: 0.0, base_status: "alive", branch_status: "alive", base_metric: 12000, branch_metric: 12000, delta_metric: 0, metric_unit: "cents", reason: "No material change" },
      ],
    },
    overlay_map: {
      "bank:1": "improved",
      "firm:1": "distressed",
      "agent:1": "unchanged",
    },
    first_divergence: {
      diverged: true,
      tick: 5,
      base_event: { id: 41, tick: 5, phase: "MORNING", kind: "macro_tick", subject_type: null, subject_id: null, details: {} },
      branch_event: { id: 42, tick: 5, phase: "MORNING", kind: "shock_fired", subject_type: "bank", subject_id: 1, details: { kind: "policy_rate", rate_bps: 950 } },
      causal_source_run_id: "fork-hike-t4",
      active_evidence_event_id: 41,
      causal_path: "/api/v2/causal/event/41",
      causal_trace: {
        root: { kind: "event", id: "42", tick: 5, order_key: "000000000005:001:001:00000000000000000042:event" },
        nodes: [
          { kind: "event", id: "42", tick: 5, order_key: "000000000005:001:001:00000000000000000042:event" },
          { kind: "event", id: "43", tick: 5, order_key: "000000000005:002:001:00000000000000000043:event" },
        ],
        edges: [
          {
            id: 1,
            source: { kind: "event", id: "42", tick: 5, order_key: "000000000005:001:001:00000000000000000042:event" },
            target: { kind: "event", id: "43", tick: 5, order_key: "000000000005:002:001:00000000000000000043:event" },
            relation: "triggered",
            authority: "engine",
            confidence: 1.0,
            method: null,
            provenance: {},
            evidence: {},
          },
        ],
        semantic_rows: [
          { kind: "event", id: "42", tick: 5, label: "shock_fired" },
          { kind: "event", id: "43", tick: 5, label: "policy_rate_updated" },
        ],
        truncated: false,
      },
      downstream_events: [
        { id: 42, tick: 5, phase: "MORNING", kind: "shock_fired", subject_type: "bank", subject_id: 1, details: { rate_bps: 950 } },
      ],
      event_counts: { base_events_since_fork: 12, branch_events_since_fork: 14 },
    },
  };

  await page.route("**/api/**", async route => {
    const req = route.request();
    const url = new URL(req.url());
    const path = url.pathname;

    if (path === "/api/v2/mode") {
      return route.fulfill({ json: { mode: "local" } });
    }
    if (path === "/api/run/status") {
      return route.fulfill({ json: { run_id: "run-demo", tick: 6, status: "paused", running: false } });
    }
    if (path === "/api/v2/operator/session") {
      return route.fulfill({ json: { csrf_token: "e2e-csrf-token" } });
    }
    if (path === "/api/v2/operator/branches/fork" && req.method() === "POST") {
      state.capturedCsrf = req.headers()["x-csrf-token"] || null;
      state.capturedForkBody = req.postDataJSON();
      state.forked = true;
      return route.fulfill({
        status: 201,
        json: {
          branch: forkedBranch,
          family: {
            active_run_id: "run-demo",
            root_run_id: "run-demo",
            family_count: 2,
            max_advance_ticks: 60,
            branches: [baseBranch, forkedBranch],
          },
        },
      });
    }
    if (path === "/api/v2/branches") {
      const branches = state.forked ? [baseBranch, forkedBranch] : [baseBranch];
      return route.fulfill({
        json: {
          ...baseEnvelope,
          projection: "multiverse.branches",
          data: {
            active_run_id: "run-demo",
            root_run_id: "run-demo",
            family_count: branches.length,
            max_advance_ticks: 60,
            branches,
          },
        },
      });
    }
    if (path === "/api/v2/branches/diff") {
      return route.fulfill({
        json: { ...baseEnvelope, projection: "branch.diff", data: diffPayload },
      });
    }
    if (path === "/api/v2/city/activity") {
      return route.fulfill({ json: activityFrame(baseEnvelope) });
    }
    if (path === "/api/v2/world-map") {
      return route.fulfill({
        json: {
          ...baseEnvelope,
          projection: "world.map",
          data: {
            regions: [{ id: 1, name: "Harbor District", x: 0.5, y: 0.5 }],
            places: [{ id: 1, name: "Northside Mill", kind: "workshop", region_id: 1, x: 0.52, y: 0.48 }],
            organizations: [{ id: 1, name: "Northside Mill", sector: "manufacturing", place_id: 1, region_id: 1, status: "private" }],
            banks: [{ id: 1, name: "First Civic Bank", region_id: 1, status: "open" }],
            agents: [{ id: 1, name: "Alice Mercer", place_id: 1, region_id: 1, status: "alive" }],
            presence: [],
            population_clusters: [],
          },
        },
      });
    }
    if (path === "/api/v2/snapshot") {
      return route.fulfill({
        json: {
          ...baseEnvelope,
          projection: "world.snapshot",
          data: {
            summary: { status: "paused", phase: "FINALIZE", active_tick: null, agents_alive: 1, active_firms: 1, ledger_balance: 0 },
            communications: { total: 0, published: 0, private_total: 0 },
            alerts: [],
            events: { items: [{ id: 42, tick: 5, phase: "MORNING", kind: "shock_fired" }] },
          },
        },
      });
    }
    if (path === "/api/v2/communications/summary") {
      return route.fulfill({
        json: { ...baseEnvelope, projection: "communications.summary", data: { total: 0, published: 0, private_total: 0, unsealing_enabled: false } },
      });
    }
    if (path === "/api/v2/workspaces/world") {
      return route.fulfill({
        json: { ...baseEnvelope, projection: "workspace.world", data: { summary: { status: "paused" }, agents: [], firms: [], banks: [], flows: [] } },
      });
    }
    if (path === "/api/v2/civic/summary") {
      return route.fulfill({
        json: { ...baseEnvelope, projection: "civic.summary", data: { households: [], institutions: [] } },
      });
    }
    if (path === "/api/v2/causal/event/41" || path === "/api/v2/causal/event/42") {
      return route.fulfill({
        json: { ...baseEnvelope, projection: "causal.graph", data: diffPayload.first_divergence.causal_trace },
      });
    }
    if (path === "/api/v2/operator/investigations") {
      return route.fulfill({ json: { items: [] } });
    }
    if (path === "/api/v2/events") {
      return route.fulfill({
        json: { ...baseEnvelope, projection: "world.events", data: { items: [{ id: 42, tick: 5, phase: "MORNING", kind: "shock_fired" }], next_before_id: null } },
      });
    }
    return route.fulfill({ json: { ...baseEnvelope, projection: "stub", data: {} } });
  });
}

test("fork at Day T, split-timeline diff, 3D City Delta Overlay, and causal trace click-through", async ({ page }) => {
  await installSocket(page);
  const state = { forked: false, capturedForkBody: null as any, capturedCsrf: null as string | null };
  await mockMultiverseApis(page, state);

  await page.goto("/runs/run-demo/multiverse");
  await expect(page.getByRole("heading", { name: "Multiverse — Git for Worlds" })).toBeVisible();

  // Fill fork form at checkpoint Day 4 and submit.
  await page.getByLabel("Fork at tick").selectOption("4");
  await page.getByLabel("Branch label").fill("Emergency +450bps hike");
  await page.getByRole("button", { name: "Create & run fork" }).click();

  await expect.poll(() => state.capturedCsrf).toBe("e2e-csrf-token");
  expect(state.capturedForkBody.fork_tick).toBe(4);
  expect(state.capturedForkBody.interventions[0].kind).toBe("policy_rate");

  // Split-timeline macro diff, entity fate diff, and first divergence appear.
  await expect(page.getByRole("heading", { name: "Split-timeline macro diff" })).toBeVisible();
  await expect(page.getByRole("button", { name: /Policy rate \+450 bps/ })).toBeVisible();
  await expect(page.getByText("First-Divergence Causal Trace — Day 5")).toBeVisible();
  await expect(page.getByRole("link", { name: /First Civic Bank/ })).toBeVisible();
  await expect(page.getByRole("link", { name: /Northside Mill/ })).toBeVisible();

  // Filter Entity Fate Diff to distressed only.
  await page.getByLabel("Filter entity fate").selectOption("distressed");
  await expect(page.getByRole("link", { name: /Northside Mill/ })).toBeVisible();
  await expect(page.getByRole("link", { name: /First Civic Bank/ })).toHaveCount(0);

  // Activate 3D City Delta Overlay and confirm banner + 3D legend appear.
  await page.getByRole("button", { name: /Show 3D City Delta Overlay/ }).click();
  await expect(page).toHaveURL(/view=3d.*deltaOverlay=1/);
  await expect(page.getByRole("status", { name: "3D City Delta Overlay" })).toBeVisible();
  await expect(page.getByText("Improved / survived")).toBeVisible();
  await expect(page.getByText("Distressed / failed")).toBeVisible();

  // Return to Multiverse Diff and click through First-Divergence active base event to Evidence workspace.
  await page.getByRole("link", { name: "Back to Multiverse Diff" }).click();
  await expect(page.getByRole("heading", { name: "Multiverse — Git for Worlds" })).toBeVisible();
  await page.getByRole("link", { name: /Inspect in Evidence workspace/ }).click();
  await expect(page).toHaveURL(/\/runs\/run-demo\/investigations\?event=41/);
});
