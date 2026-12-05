import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

import {
  buildFanChartModel,
  emergenceVerdictLabel,
  emergenceVerdictTone,
  formatConfidenceInterval,
  formatStudioNumber,
  pairedEffectTone,
  validateStudioLaunchForm,
} from "../src/workspaces/counterfactualStudioModel.js";

const studioSource = readFileSync(
  new URL("../src/workspaces/CounterfactualStudioWorkspace.tsx", import.meta.url),
  "utf8",
);

test("counterfactualStudioModel formats numbers, CIs, and emergence verdicts cleanly", () => {
  assert.equal(formatStudioNumber(0.1842, { digits: 4, signed: true }), "+0.1842");
  assert.equal(formatStudioNumber(-12500.4), "-12,500.4");
  assert.equal(formatStudioNumber(null), "—");
  assert.equal(formatConfidenceInterval([0.041, 0.215], { digits: 3 }), "[+0.041, +0.215]");
  assert.equal(formatConfidenceInterval(null), "—");

  assert.equal(emergenceVerdictTone("emergent_coupled_cascade"), "pos");
  assert.equal(emergenceVerdictTone("weak_coupling"), "caution");
  assert.equal(emergenceVerdictTone("uncoupled_null"), "neutral");
  assert.match(emergenceVerdictLabel("emergent_coupled_cascade"), /γ > 0/);
  assert.match(emergenceVerdictLabel("uncoupled_null"), /γ ≈ 0/);

  assert.equal(pairedEffectTone({ ci95_bootstrap: [0.2, 0.8] }), "pos");
  assert.equal(pairedEffectTone({ ci95_bootstrap: [-0.9, -0.1] }), "neg");
  assert.equal(pairedEffectTone({ ci95_bootstrap: [-0.2, 0.5] }), "neutral");
});

test("validateStudioLaunchForm enforces bounds, unique arm names, and single baseline", () => {
  const valid = validateStudioLaunchForm({
    presetId: "r21-fiscal-stimulus",
    studyId: "r21-20seed-study",
    seeds: 20,
    ticks: 8,
    maxWorkers: 4,
    populationSize: 24,
    arms: [
      { name: "control", is_baseline: true },
      { name: "relief", is_baseline: false },
    ],
  });
  assert.equal(valid.valid, true);
  assert.equal(valid.totalCells, 40);

  const invalid = validateStudioLaunchForm({
    presetId: "r21-fiscal-stimulus",
    studyId: "../escape",
    seeds: 50,
    ticks: 2,
    maxWorkers: 8,
    arms: [
      { name: "dup", is_baseline: true },
      { name: "dup", is_baseline: true },
    ],
  });
  assert.equal(invalid.valid, false);
  assert.ok(invalid.errors.length >= 4);
});

test("buildFanChartModel computes bounded ticks and padded value domain across arms", () => {
  const model = buildFanChartModel({
    control: [
      { tick: 0, mean: 100, p10: 95, p90: 105 },
      { tick: 4, mean: 110, p10: 100, p90: 120 },
    ],
    treatment: [
      { tick: 0, mean: 100, p10: 95, p90: 105 },
      { tick: 4, mean: 130, p10: 115, p90: 145 },
    ],
  });
  assert.equal(model.hasData, true);
  assert.equal(model.arms.length, 2);
  assert.equal(model.minTick, 0);
  assert.equal(model.maxTick, 4);
  assert.ok(model.minVal < 95);
  assert.ok(model.maxVal > 145);

  assert.equal(buildFanChartModel(null).hasData, false);
});

test("CounterfactualStudioWorkspace keeps CSRF header exports and hosted guard intact", () => {
  assert.match(studioSource, /X-CSRF-Token/);
  assert.match(studioSource, /\$0 Paid LLM Spend Guard/);
  assert.match(studioSource, /if \(hosted\)/);
  assert.doesNotMatch(studioSource, /csrf_token=/);
});
