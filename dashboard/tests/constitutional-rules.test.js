import assert from "node:assert/strict";
import test from "node:test";
import {
  formatRuleBounds,
  formatRuleValue,
  normalizePoliticsLawWorkspace,
} from "../src/workspaces/politicsLawWorkspaceModel.js";

test("normalizes constitutional rule revisions, timeline markers, and parameter registry in deterministic order", () => {
  const model = normalizePoliticsLawWorkspace({
    politics: { enabled: true, institutional_actions_enabled: true },
    legal: { enabled: false },
    constitutional_sandbox_enabled: true,
    rule_revisions: [
      {
        id: 2,
        revision_key: "rev-2",
        pack_name: "labor_firms",
        rule_key: "tax_rate_bps",
        bill_id: 2,
        previous_value: 1500,
        new_value: 2100,
        enacted_tick: 28,
        effective_lag_ticks: 2,
        effective_tick: 30,
        applied_tick: 30,
        status: "active",
        conservation_checked: true,
        bounds_checked: true,
        enacting_action_type: "signed",
        enacted_event_id: 400,
        applied_event_id: 420,
        lobbying_message_ids: [17],
        sealed_lobbying_count: 0,
        revision_sha256: "b".repeat(64),
      },
      {
        id: 1,
        revision_key: "rev-1",
        pack_name: "banking",
        rule_key: "banking.reserve_requirement_bps",
        bill_id: 1,
        previous_value: 1000,
        new_value: 1800,
        enacted_tick: 10,
        effective_lag_ticks: 3,
        effective_tick: 13,
        applied_tick: 13,
        status: "active",
        conservation_checked: true,
        bounds_checked: true,
        enacting_action_type: "signed",
        enacted_event_id: 100,
        applied_event_id: 130,
        lobbying_message_ids: [],
        sealed_lobbying_count: 1,
        revision_sha256: "a".repeat(64),
      },
    ],
    rule_revision_markers: [
      {
        id: "rev-1:effective",
        tick: 13,
        kind: "effective",
        pack_name: "banking",
        rule_key: "banking.reserve_requirement_bps",
        revision_key: "rev-1",
        effective_lag_ticks: 3,
        effective_tick: 13,
        summary: "banking.reserve_requirement_bps: 1000 -> 1800 (regime active)",
        causal_event_id: 130,
        revision_sha256: "a".repeat(64),
      },
      {
        id: "rev-1:enacted",
        tick: 10,
        kind: "enacted",
        pack_name: "banking",
        rule_key: "banking.reserve_requirement_bps",
        revision_key: "rev-1",
        effective_lag_ticks: 3,
        effective_tick: 13,
        summary: "banking.reserve_requirement_bps: 1000 -> 1800 (enacted, +3t lag)",
        causal_event_id: 100,
        revision_sha256: "a".repeat(64),
      },
    ],
    governable_parameters: [
      {
        rule_key: "tax_rate_bps",
        pack_name: "labor_firms",
        value_type: "int",
        default_value: 1500,
        min_value: 0,
        max_value: 4500,
        max_step_delta: 2500,
        min_effective_lag_ticks: 1,
        conservation_safe: true,
        conservation_invariant: "Prospective withholding only.",
        unit: "bps",
      },
      {
        rule_key: "banking.reserve_requirement_bps",
        pack_name: "banking",
        value_type: "int",
        default_value: 1000,
        min_value: 500,
        max_value: 5000,
        max_step_delta: 2000,
        min_effective_lag_ticks: 2,
        conservation_safe: true,
        conservation_invariant: "Prospective reserve floor only.",
        unit: "bps",
      },
    ],
  });

  assert.equal(model.constitutionalSandboxEnabled, true);
  assert.deepEqual(model.ruleRevisions.map(r => r.id), [1, 2]);
  assert.deepEqual(model.ruleRevisionMarkers.map(m => m.kind), ["enacted", "effective"]);
  assert.deepEqual(model.governableParameters.map(p => p.pack_name), ["banking", "labor_firms"]);
  assert.equal(model.ruleRevisions[0].sealed_lobbying_count, 1);
  assert.deepEqual(model.ruleRevisions[0].lobbying_message_ids, []);
  assert.deepEqual(model.ruleRevisions[1].lobbying_message_ids, [17]);
});

test("hides constitutional revisions and markers when politics and constitutional sandbox are both disabled", () => {
  const model = normalizePoliticsLawWorkspace({
    politics: { enabled: false },
    legal: { enabled: false },
    constitutional_sandbox_enabled: false,
    rule_revisions: [{ id: 1, rule_key: "tax_rate_bps", enacted_tick: 5 }],
    rule_revision_markers: [{ id: "m1", tick: 5, kind: "enacted" }],
  });
  assert.deepEqual(model.ruleRevisions, []);
  assert.deepEqual(model.ruleRevisionMarkers, []);
});

test("formats rule values and bounds cleanly without loss of precision", () => {
  assert.equal(formatRuleValue(null), "—");
  assert.equal(formatRuleValue(false), "false");
  assert.equal(formatRuleValue(true), "true");
  assert.equal(formatRuleValue(1800), "1800");
  assert.equal(
    formatRuleBounds({ value_type: "bool" }),
    "false / true",
  );
  assert.equal(
    formatRuleBounds({
      value_type: "int",
      min_value: 500,
      max_value: 5000,
      max_step_delta: 2000,
      unit: "bps",
    }),
    "500–5000 bps (max Δ 2000)",
  );
});
