import test from "node:test";
import assert from "node:assert/strict";
import {
  SHOCK_PRESETS,
  buildForkRequestPayload,
  buildTimelineChartSeries,
  filterEntityFates,
  formatMetricDelta,
  formatMetricValue,
  normalizeBranchFamily,
  normalizeDeltaOverlay,
} from "../src/workspaces/multiverseDiffModel.js";

test("normalizeBranchFamily picks root as base and newest fork as default branch", () => {
  const fam = normalizeBranchFamily({
    active_run_id: "base-1",
    root_run_id: "base-1",
    family_count: 3,
    branches: [
      { run_id: "base-1", is_root: true, tick: 10 },
      { run_id: "fork-a", parent_run_id: "base-1", fork_tick: 5, tick: 10 },
      { run_id: "fork-b", parent_run_id: "base-1", fork_tick: 6, tick: 12 },
    ],
  });
  assert.equal(fam.defaultBase, "base-1");
  assert.equal(fam.defaultBranch, "fork-b");
  assert.equal(fam.hasForks, true);
  assert.equal(fam.familyCount, 3);
});

test("buildForkRequestPayload produces valid shock interventions and policy overrides", () => {
  assert.ok(SHOCK_PRESETS.length >= 5);
  const hike = buildForkRequestPayload({
    forkTick: "4",
    advanceTicks: 6,
    presetKind: "policy_rate",
    rateBps: 1050,
    label: "Tightening branch",
    neutralRateBps: "600",
    modelOverride: "gemini-2.5-flash",
  }, 4);
  assert.equal(hike.fork_tick, 4);
  assert.equal(hike.advance_ticks, 6);
  assert.equal(hike.interventions.length, 1);
  assert.equal(hike.interventions[0].kind, "policy_rate");
  assert.equal(hike.interventions[0].tick, 5);
  assert.deepEqual(hike.interventions[0].params, { rate_bps: 1050 });
  assert.deepEqual(hike.policy_overrides, {
    central_bank: { neutral_rate_bps: 600 },
    llm: { default_route: "gemini-2.5-flash" },
  });
  assert.equal(hike.create_control, false);

  const rumor = buildForkRequestPayload({
    forkTick: "2",
    presetKind: "rumor",
    bankId: 1,
    rumorAgents: 15,
    advanceTicks: 99, // clamped to 60
  }, 2);
  assert.equal(rumor.advance_ticks, 60);
  assert.deepEqual(rumor.interventions[0].params, { bank_id: 1, n_agents: 15 });

  const clean = buildForkRequestPayload({ forkTick: "3", presetKind: "none", advanceTicks: 3 }, 3);
  assert.deepEqual(clean.interventions, []);
});

test("metric formatting, timeline series, entity filtering, and 3D delta overlay normalization", () => {
  assert.equal(formatMetricValue(0.125, "ratio"), "12.5%");
  assert.equal(formatMetricDelta(-0.042, "ratio"), "-4.2 pp");
  assert.equal(formatMetricDelta(450, "bps"), "+450 bps");
  assert.equal(formatMetricDelta(-2500, "cents"), "-$25.00");
  assert.equal(formatMetricValue(null, "currency"), "—");

  const diff = {
    compare_tick: 8,
    base: { run_id: "base", label: "Base timeline" },
    branch: { run_id: "fork-1", label: "Panic fork" },
    macro: {
      series: [
        { tick: 1, base: { policy_rate: 500 }, branch: { policy_rate: 500 }, delta: { policy_rate: 0 } },
        { tick: 4, base: { policy_rate: 500 }, branch: { policy_rate: 950 }, delta: { policy_rate: 450 } },
      ],
    },
    overlay_map: {
      "bank:1": "distressed",
      "firm:2": "improved",
      "agent:3": "unchanged",
      "bad:key": "invalid",
    },
  };
  const series = buildTimelineChartSeries(diff, "policy_rate");
  assert.equal(series.length, 2);
  assert.equal(series[1].delta, 450);

  const overlay = normalizeDeltaOverlay(diff);
  assert.deepEqual(overlay.counts, { improved: 1, distressed: 1, unchanged: 1 });
  assert.equal(overlay.map["bank:1"], "distressed");
  assert.equal(overlay.map["bad:key"], undefined);
  assert.match(overlay.label, /Base timeline vs Panic fork/);

  const items = [
    { key: "bank:1", entity_type: "bank", fate: "distressed" },
    { key: "firm:2", entity_type: "firm", fate: "improved" },
    { key: "agent:3", entity_type: "agent", fate: "unchanged" },
  ];
  assert.equal(filterEntityFates(items, { entityType: "all", fate: "changed" }).length, 2);
  assert.equal(filterEntityFates(items, { entityType: "bank", fate: "distressed" }).length, 1);
  assert.equal(filterEntityFates(items, { entityType: "all", fate: "all" }).length, 3);
});
