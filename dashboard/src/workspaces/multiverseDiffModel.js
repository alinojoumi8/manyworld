/** Pure data helpers for Multiverse Fork & Split-Timeline Diff (MW-45). */

export const SHOCK_PRESETS = Object.freeze([
  {
    key: "policy_rate",
    label: "Policy rate shock",
    description: "Override the central bank policy rate at the first tick after the fork.",
    defaultLabel: "Rate shock branch",
    defaultParams: { rate_bps: 950 },
  },
  {
    key: "rumor",
    label: "Bank solvency rumor",
    description: "Seed a targeted bank panic rumor among citizens on the forked timeline.",
    defaultLabel: "Bank 1 rumor branch",
    defaultParams: { bank_id: 1, n_agents: 12 },
  },
  {
    key: "oil",
    label: "Commodity / oil shock",
    description: "Multiply production commodity costs starting on the next tick.",
    defaultLabel: "Oil crunch branch",
    defaultParams: { multiplier: 1.8 },
  },
  {
    key: "scandal",
    label: "Corporate scandal",
    description: "Trigger a firm reputation scandal on the forked timeline.",
    defaultLabel: "Firm scandal branch",
    defaultParams: { firm_id: 1 },
  },
  {
    key: "epidemic",
    label: "Epidemic shock",
    description: "Introduce a temporary labor and health shock after the fork boundary.",
    defaultLabel: "Epidemic shock branch",
    defaultParams: { multiplier: 2.0 },
  },
  {
    key: "none",
    label: "No shock (policy / baseline fork)",
    description: "Branch cleanly with optional policy overrides or baseline continuation.",
    defaultLabel: "Baseline continuation",
    defaultParams: {},
  },
]);

export function normalizeBranchFamily(data) {
  const raw = data && typeof data === "object" ? data : {};
  const branches = Array.isArray(raw.branches) ? raw.branches : [];
  const activeRunId = typeof raw.active_run_id === "string" ? raw.active_run_id : "";
  const rootRunId = typeof raw.root_run_id === "string"
    ? raw.root_run_id
    : (branches[0]?.run_id || activeRunId);

  const nonRoot = branches.filter(b => b.run_id !== rootRunId);
  const defaultBase = rootRunId || activeRunId || (branches[0]?.run_id || "");
  const defaultBranch = nonRoot.length > 0
    ? nonRoot[nonRoot.length - 1].run_id
    : defaultBase;

  return {
    activeRunId,
    rootRunId,
    familyCount: Number(raw.family_count ?? branches.length) || 0,
    maxAdvanceTicks: Number(raw.max_advance_ticks ?? 60) || 60,
    branches,
    defaultBase,
    defaultBranch,
    hasForks: nonRoot.length > 0,
  };
}

export function buildForkRequestPayload(form, fallbackTick = 0) {
  const f = form && typeof form === "object" ? form : {};
  const parsedForkTick = f.forkTick === "" || f.forkTick === null || f.forkTick === undefined
    ? null
    : Math.max(0, Math.trunc(Number(f.forkTick)));
  const effectiveForkTick = parsedForkTick !== null && Number.isFinite(parsedForkTick)
    ? parsedForkTick
    : Math.max(0, Math.trunc(Number(fallbackTick) || 0));
  const advanceTicks = Math.max(
    0,
    Math.min(60, Math.trunc(Number(f.advanceTicks ?? 5) || 0)),
  );
  const presetKey = String(f.presetKind || "policy_rate");
  const shockTick = effectiveForkTick + 1;
  const interventions = [];

  if (presetKey === "policy_rate") {
    const rateBps = Math.max(0, Math.trunc(Number(f.rateBps ?? 950) || 0));
    interventions.push({
      kind: "policy_rate",
      tick: shockTick,
      params: { rate_bps: rateBps },
      label: `Policy rate ${rateBps} bps`,
    });
  } else if (presetKey === "rumor") {
    const bankId = Math.max(1, Math.trunc(Number(f.bankId ?? 1) || 1));
    const nAgents = Math.max(1, Math.trunc(Number(f.rumorAgents ?? 12) || 12));
    interventions.push({
      kind: "rumor",
      tick: shockTick,
      params: { bank_id: bankId, n_agents: nAgents },
      label: `Bank #${bankId} rumor (${nAgents} citizens)`,
    });
  } else if (presetKey === "oil") {
    const multiplier = Math.max(0.1, Number(f.oilMultiplier ?? 1.8) || 1.8);
    interventions.push({
      kind: "oil",
      tick: shockTick,
      params: { multiplier },
      label: `Commodity shock ${multiplier.toFixed(1)}×`,
    });
  } else if (presetKey === "scandal") {
    const firmId = Math.max(1, Math.trunc(Number(f.firmId ?? 1) || 1));
    interventions.push({
      kind: "scandal",
      tick: shockTick,
      params: { firm_id: firmId },
      label: `Firm #${firmId} scandal`,
    });
  } else if (presetKey === "epidemic") {
    const multiplier = Math.max(0.1, Number(f.epidemicMultiplier ?? 2.0) || 2.0);
    interventions.push({
      kind: "epidemic",
      tick: shockTick,
      duration_ticks: Math.max(1, Math.trunc(Number(f.durationTicks ?? 5) || 5)),
      params: { multiplier },
      label: `Epidemic ${multiplier.toFixed(1)}×`,
    });
  }

  const policyOverrides = {};
  if (f.neutralRateBps !== "" && f.neutralRateBps !== null && f.neutralRateBps !== undefined) {
    const neutral = Math.trunc(Number(f.neutralRateBps));
    if (Number.isFinite(neutral) && neutral >= 0) {
      policyOverrides.central_bank = { neutral_rate_bps: neutral };
    }
  }
  if (f.modelOverride && String(f.modelOverride).trim()) {
    policyOverrides.llm = { default_route: String(f.modelOverride).trim().slice(0, 120) };
  }

  const preset = SHOCK_PRESETS.find(p => p.key === presetKey);
  const label = String(f.label || "").trim()
    || `${preset ? preset.defaultLabel : "Counterfactual fork"} @ Day ${effectiveForkTick}`;

  const payload = {
    label: label.slice(0, 120),
    advance_ticks: advanceTicks,
    interventions,
    policy_overrides: policyOverrides,
    create_control: Boolean(f.createControl),
  };
  if (parsedForkTick !== null && Number.isFinite(parsedForkTick)) {
    payload.fork_tick = parsedForkTick;
  }
  if (f.sourceRunId && String(f.sourceRunId).trim()) {
    payload.source_run_id = String(f.sourceRunId).trim();
  }
  return payload;
}

export function formatMetricValue(value, unit = "number") {
  if (value === null || value === undefined || !Number.isFinite(Number(value))) return "—";
  const num = Number(value);
  const neg = num < 0 ? "-" : "";
  if (unit === "ratio") return `${(num * 100).toFixed(1)}%`;
  if (unit === "bps") return `${Math.round(num)} bps`;
  if (unit === "cents") {
    return `${neg}$${(Math.abs(num) / 100).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
  }
  if (unit === "currency") {
    return `${neg}$${Math.abs(num).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
  }
  if (unit === "score") return num.toFixed(3);
  return num.toLocaleString("en-US", { maximumFractionDigits: 2 });
}

export function formatMetricDelta(delta, unit = "number") {
  if (delta === null || delta === undefined || !Number.isFinite(Number(delta))) return "—";
  const num = Number(delta);
  const sign = num > 0 ? "+" : num < 0 ? "-" : "";
  const abs = Math.abs(num);
  if (unit === "ratio") return `${sign}${(abs * 100).toFixed(1)} pp`;
  if (unit === "bps") return `${sign}${Math.round(abs)} bps`;
  if (unit === "cents") {
    return `${sign}$${(abs / 100).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
  }
  if (unit === "currency") {
    return `${sign}$${abs.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
  }
  if (unit === "score") return `${sign}${abs.toFixed(3)}`;
  return `${sign}${abs.toLocaleString("en-US", { maximumFractionDigits: 2 })}`;
}

export function buildTimelineChartSeries(diffData, metricKey) {
  const rows = Array.isArray(diffData?.macro?.series) ? diffData.macro.series : [];
  if (!metricKey) return [];
  return rows
    .map(row => ({
      tick: Number(row.tick),
      base: row.base?.[metricKey] ?? null,
      branch: row.branch?.[metricKey] ?? null,
      delta: row.delta?.[metricKey] ?? null,
    }))
    .filter(pt => pt.base !== null || pt.branch !== null);
}

export function filterEntityFates(items, { entityType = "all", fate = "changed" } = {}) {
  const list = Array.isArray(items) ? items : [];
  return list.filter(item => {
    if (entityType !== "all" && item.entity_type !== entityType) return false;
    if (fate === "changed") return item.fate !== "unchanged";
    if (fate !== "all" && item.fate !== fate) return false;
    return true;
  });
}

export function normalizeDeltaOverlay(diffData) {
  const raw = diffData?.overlay_map;
  if (!raw || typeof raw !== "object") {
    return { map: null, counts: { improved: 0, distressed: 0, unchanged: 0 }, label: "" };
  }
  const counts = { improved: 0, distressed: 0, unchanged: 0 };
  const map = {};
  for (const [key, value] of Object.entries(raw)) {
    if (value === "improved" || value === "distressed" || value === "unchanged") {
      map[key] = value;
      counts[value] += 1;
    }
  }
  const baseLabel = diffData?.base?.label || diffData?.base?.run_id || "Base";
  const branchLabel = diffData?.branch?.label || diffData?.branch?.run_id || "Fork";
  return {
    map,
    counts,
    label: `${baseLabel} vs ${branchLabel} (Day ${diffData?.compare_tick ?? "—"})`,
  };
}
