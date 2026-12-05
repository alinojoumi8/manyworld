/**
 * Pure normalization, validation, and formatting helpers for CounterfactualStudioWorkspace.
 */

const SAFE_STUDY_ID_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$/;

/**
 * @param {unknown} value
 * @param {{ digits?: number; signed?: boolean }} [options]
 */
export function formatStudioNumber(value, { digits = 3, signed = false } = {}) {
  if (value === null || value === undefined || value === "") return "—";
  const num = Number(value);
  if (!Number.isFinite(num)) return "—";
  const abs = Math.abs(num);
  let text;
  if (abs >= 10_000) {
    text = abs.toLocaleString("en-US", { maximumFractionDigits: 1 });
  } else {
    text = abs.toLocaleString("en-US", {
      minimumFractionDigits: digits,
      maximumFractionDigits: digits,
    });
  }
  if (num < 0) return `-${text}`;
  if (signed && num > 0) return `+${text}`;
  return text;
}

/**
 * @param {unknown} ci
 * @param {{ digits?: number; signed?: boolean }} [options]
 */
export function formatConfidenceInterval(ci, { digits = 3, signed = true } = {}) {
  if (!Array.isArray(ci) || ci.length !== 2) return "—";
  return `[${formatStudioNumber(ci[0], { digits, signed })}, ${formatStudioNumber(ci[1], { digits, signed })}]`;
}

/**
 * @param {unknown} verdict
 * @returns {"pos" | "caution" | "neg" | "neutral"}
 */
export function emergenceVerdictTone(verdict) {
  switch (String(verdict || "").toLowerCase()) {
    case "emergent_coupled_cascade":
    case "statistically_significant_coupling":
      return "pos";
    case "weak_coupling":
    case "weak_or_ambiguous_coupling":
      return "caution";
    case "uncoupled_null":
    case "no_excess_coupling":
      return "neutral";
    default:
      return "neutral";
  }
}

/**
 * @param {unknown} verdict
 */
export function emergenceVerdictLabel(verdict) {
  switch (String(verdict || "").toLowerCase()) {
    case "emergent_coupled_cascade":
      return "Emergent Coupled Cascade (γ > 0)";
    case "statistically_significant_coupling":
      return "Significant Coupling Gain (Δγ > 0)";
    case "weak_coupling":
      return "Weak Social Coupling";
    case "weak_or_ambiguous_coupling":
      return "Ambiguous Coupling Delta";
    case "uncoupled_null":
      return "Uncoupled Null (γ ≈ 0)";
    case "no_excess_coupling":
      return "No Excess Coupling";
    case "insufficient_pairs":
      return "Insufficient Paired Seeds";
    default:
      return "Insufficient Signal";
  }
}

/**
 * @param {unknown} effect
 * @returns {"pos" | "neg" | "neutral"}
 */
export function pairedEffectTone(effect) {
  if (!effect || typeof effect !== "object") return "neutral";
  const rec = /** @type {Record<string, any>} */ (effect);
  const ci = rec.ci95_bootstrap;
  if (!Array.isArray(ci) || ci.length !== 2) return "neutral";
  const lo = Number(ci[0]);
  const hi = Number(ci[1]);
  if (!Number.isFinite(lo) || !Number.isFinite(hi)) return "neutral";
  if (lo > 0) return "pos";
  if (hi < 0) return "neg";
  return "neutral";
}

/**
 * Validate designer form inputs before launching a Counterfactual Studio run.
 *
 * @param {{
 *   presetId?: string;
 *   studyId?: string;
 *   seeds?: number;
 *   ticks?: number;
 *   maxWorkers?: number;
 *   populationSize?: number;
 *   arms?: Array<{ name?: string; is_baseline?: boolean }>;
 * }} input
 * @param {{ max_seeds?: number; max_ticks?: number; max_arms?: number; max_workers?: number } | null} [limits]
 */
export function validateStudioLaunchForm(input, limits = null) {
  const maxSeeds = Number(limits?.max_seeds ?? 20);
  const maxTicks = Number(limits?.max_ticks ?? 30);
  const maxArms = Number(limits?.max_arms ?? 4);
  const maxWorkers = Number(limits?.max_workers ?? 4);
  /** @type {string[]} */
  const errors = [];

  if (!String(input?.presetId || "").trim()) {
    errors.push("Choose a study preset.");
  }
  const sid = String(input?.studyId || "").trim();
  if (sid && !SAFE_STUDY_ID_RE.test(sid)) {
    errors.push("Study ID must use letters, digits, dots, dashes, or underscores.");
  }
  const seeds = Number(input?.seeds);
  if (!Number.isInteger(seeds) || seeds < 2 || seeds > maxSeeds) {
    errors.push(`Seeds must be an integer between 2 and ${maxSeeds}.`);
  }
  const ticks = Number(input?.ticks);
  if (!Number.isInteger(ticks) || ticks < 3 || ticks > maxTicks) {
    errors.push(`Horizon ticks must be an integer between 3 and ${maxTicks}.`);
  }
  const workers = Number(input?.maxWorkers);
  if (!Number.isInteger(workers) || workers < 1 || workers > maxWorkers) {
    errors.push(`Parallel workers must be between 1 and ${maxWorkers}.`);
  }
  const pop = Number(input?.populationSize);
  if (Number.isFinite(pop) && input?.populationSize !== undefined && (pop < 8 || pop > 100)) {
    errors.push("Population size must be between 8 and 100 agents.");
  }
  const arms = Array.isArray(input?.arms) ? input.arms : [];
  if (arms.length < 1 || arms.length > maxArms) {
    errors.push(`Define between 1 and ${maxArms} arms.`);
  } else {
    const names = arms.map((a) => String(a?.name || "").trim());
    if (names.some((n) => !n)) errors.push("Every arm must have a non-empty name.");
    if (new Set(names).size !== names.length) errors.push("Arm names must be unique.");
    const baselineCount = arms.filter((a) => Boolean(a?.is_baseline)).length;
    if (baselineCount !== 1) errors.push("Select exactly one baseline arm.");
  }

  return {
    valid: errors.length === 0,
    errors,
    totalCells: Math.max(0, (Number.isInteger(seeds) ? seeds : 0) * arms.length),
  };
}

/**
 * Normalize per-metric fan-chart trajectories across arms into SVG-ready domain & series.
 *
 * @param {Record<string, Array<{ tick: number; mean?: number | null; p10?: number | null; p90?: number | null }>> | null | undefined} metricFanMap
 */
export function buildFanChartModel(metricFanMap) {
  if (!metricFanMap || typeof metricFanMap !== "object") {
    return { arms: [], minTick: 0, maxTick: 1, minVal: 0, maxVal: 1, hasData: false };
  }
  /** @type {Array<{ arm: string; points: Array<{ tick: number; mean: number; p10: number; p90: number }> }>} */
  const arms = [];
  let minTick = Infinity;
  let maxTick = -Infinity;
  let minVal = Infinity;
  let maxVal = -Infinity;

  for (const [arm, rawPoints] of Object.entries(metricFanMap)) {
    if (!Array.isArray(rawPoints)) continue;
    const points = [];
    for (const pt of rawPoints) {
      const tick = Number(pt?.tick);
      const mean = Number(pt?.mean);
      if (!Number.isFinite(tick) || !Number.isFinite(mean)) continue;
      const p10 = Number.isFinite(Number(pt?.p10)) ? Number(pt.p10) : mean;
      const p90 = Number.isFinite(Number(pt?.p90)) ? Number(pt.p90) : mean;
      minTick = Math.min(minTick, tick);
      maxTick = Math.max(maxTick, tick);
      minVal = Math.min(minVal, p10, mean);
      maxVal = Math.max(maxVal, p90, mean);
      points.push({ tick, mean, p10, p90 });
    }
    points.sort((a, b) => a.tick - b.tick);
    if (points.length > 0) arms.push({ arm, points });
  }

  if (arms.length === 0 || !Number.isFinite(minVal) || !Number.isFinite(maxVal)) {
    return { arms: [], minTick: 0, maxTick: 1, minVal: 0, maxVal: 1, hasData: false };
  }
  const span = maxVal - minVal;
  const pad = span > 1e-9 ? span * 0.1 : Math.max(1, Math.abs(maxVal) * 0.1);
  return {
    arms,
    minTick,
    maxTick: maxTick > minTick ? maxTick : minTick + 1,
    minVal: minVal - pad,
    maxVal: maxVal + pad,
    hasData: true,
  };
}
