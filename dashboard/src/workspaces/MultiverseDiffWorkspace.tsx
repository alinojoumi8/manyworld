import { useEffect, useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, useNavigate, useParams, useSearchParams } from "react-router";
import {
  CartesianGrid,
  Legend,
  Line,
  LineChart,
  ReferenceLine,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import { projectionApi, workspaceApi } from "../app/api";
import { useHostedSession } from "../app/hostedContext";
import { useObserverViewState } from "../app/observerViewState";
import { CausalGraph } from "../visualizations/CausalGraph";
import type { CausalEdge, CausalNode, StableReference } from "../generated/worldOs";
import {
  SHOCK_PRESETS,
  buildForkRequestPayload,
  buildTimelineChartSeries,
  filterEntityFates,
  formatMetricDelta,
  formatMetricValue,
  normalizeBranchFamily,
  normalizeDeltaOverlay,
} from "./multiverseDiffModel.js";
import { WorkspaceHeader, WorkspaceState, WorkspaceTable } from "./workspaceShared";
import "./multiverse-diff.css";

type BranchInfo = {
  run_id: string;
  parent_run_id: string | null;
  fork_tick: number | null;
  tick: number;
  seed: number;
  status: string;
  label: string;
  interventions: Array<Record<string, any>>;
  policy_overrides: Record<string, any>;
  is_active: boolean;
  is_root: boolean;
  available_checkpoints: number[];
};

type BranchFamilyData = {
  active_run_id: string;
  root_run_id: string;
  family_count: number;
  max_advance_ticks: number;
  branches: BranchInfo[];
};

type MacroCard = {
  metric: string;
  label: string;
  unit: string;
  base_value: number | null;
  branch_value: number | null;
  delta: number | null;
  pct_delta: number | null;
  direction: "improved" | "distressed" | "neutral";
};

type EntityFateRow = {
  key: string;
  entity_type: "bank" | "firm" | "agent";
  entity_id: number;
  name: string;
  fate: "improved" | "distressed" | "unchanged";
  severity: number;
  base_status: string;
  branch_status: string;
  base_metric: number | null;
  branch_metric: number | null;
  delta_metric: number | null;
  metric_unit: string;
  reason: string;
};

type EventSummary = {
  id: number;
  tick: number;
  phase: string;
  kind: string;
  subject_type: string | null;
  subject_id: number | null;
  details: Record<string, unknown>;
};

type BranchDiffData = {
  base: { run_id: string; label: string; tick: number; seed: number };
  branch: {
    run_id: string;
    label: string;
    tick: number;
    seed: number;
    interventions: Array<Record<string, any>>;
  };
  fork_tick: number;
  compare_tick: number;
  overlap_end_tick: number;
  branch_ahead_ticks?: number;
  comparison_mode: "aligned_tick" | "same_boundary_only";
  macro: {
    summary_cards: MacroCard[];
    series: Array<{
      tick: number;
      aligned?: boolean;
      base: Record<string, number | null>;
      branch: Record<string, number | null>;
      delta: Record<string, number | null>;
    }>;
  };
  entity_fates: {
    counts: { improved: number; distressed: number; unchanged: number };
    total: number;
    items: EntityFateRow[];
    truncated: boolean;
  };
  overlay_map: Record<string, "improved" | "distressed" | "unchanged">;
  first_divergence: {
    diverged: boolean;
    tick: number | null;
    base_event: EventSummary | null;
    branch_event: EventSummary | null;
    causal_source_run_id?: string | null;
    active_evidence_event_id?: number | null;
    causal_path: string | null;
    causal_trace: {
      root: StableReference | null;
      nodes: CausalNode[];
      edges: CausalEdge[];
      semantic_rows: Array<Record<string, any>>;
      truncated: boolean;
    } | null;
    downstream_events: EventSummary[];
    event_counts: {
      base_events_since_fork: number;
      branch_events_since_fork: number;
    };
  };
};

export function MultiverseDiffWorkspace() {
  const hosted = Boolean(useHostedSession());
  const { runId = "run" } = useParams();
  const [observerState] = useObserverViewState();
  const [searchParams, setSearchParams] = useSearchParams();
  const navigate = useNavigate();
  const queryClient = useQueryClient();

  const familyQuery = useQuery({
    queryKey: ["world-os", runId, observerState.fork, "multiverse-branches"],
    queryFn: ({ signal }) => {
      const q = new URLSearchParams();
      if (observerState.fork) q.set("fork_id", observerState.fork);
      return projectionApi<BranchFamilyData>(`/api/v2/branches?${q}`, signal);
    },
    retry: false,
    refetchOnWindowFocus: false,
  });

  const family = useMemo(
    () => normalizeBranchFamily(familyQuery.data?.data),
    [familyQuery.data?.data],
  );
  const branches = family.branches as BranchInfo[];
  const activeBranch =
    (observerState.fork ? branches.find(b => b.run_id === observerState.fork) : undefined)
    || branches.find(b => b.run_id === family.activeRunId)
    || branches[0];

  const baseRunId = searchParams.get("diffBase") || family.defaultBase;
  const branchRunId = searchParams.get("diffBranch") || family.defaultBranch;
  const compareTickParam = searchParams.get("diffTick") || "live";
  const canDiff = Boolean(baseRunId && branchRunId && baseRunId !== branchRunId);

  const [selectedMetric, setSelectedMetric] = useState<string>("policy_rate");
  const [entityTypeFilter, setEntityTypeFilter] = useState<string>("all");
  const [fateFilter, setFateFilter] = useState<string>("changed");
  const [selectedCausalNode, setSelectedCausalNode] = useState<string | null>(null);
  const [tickDraft, setTickDraft] = useState<string>(compareTickParam);

  useEffect(() => {
    setTickDraft(compareTickParam);
  }, [compareTickParam]);

  // Local operator CSRF token for creating counterfactual forks.
  const operatorSession = useQuery({
    queryKey: ["world-os", runId, "multiverse-operator-session"],
    queryFn: ({ signal }) =>
      workspaceApi<{ csrf_token: string }>("/api/v2/operator/session", { signal }),
    enabled: !hosted,
    retry: false,
    refetchOnWindowFocus: false,
  });

  // Fork form state.
  const [forkTick, setForkTick] = useState<string>("");
  const [forkTickTouched, setForkTickTouched] = useState<boolean>(false);
  const [label, setLabel] = useState<string>("");
  const [presetKind, setPresetKind] = useState<string>("policy_rate");
  const [advanceTicks, setAdvanceTicks] = useState<number>(5);
  const [rateBps, setRateBps] = useState<number>(950);
  const [bankId, setBankId] = useState<number>(1);
  const [rumorAgents, setRumorAgents] = useState<number>(12);
  const [oilMultiplier, setOilMultiplier] = useState<number>(1.8);
  const [firmId, setFirmId] = useState<number>(1);
  const [neutralRateBps, setNeutralRateBps] = useState<string>("");
  const [modelOverride, setModelOverride] = useState<string>("");
  const [createControl, setCreateControl] = useState<boolean>(false);

  const availableTicks = useMemo(() => {
    const set = new Set<number>();
    if (activeBranch) {
      set.add(activeBranch.tick);
      for (const cp of activeBranch.available_checkpoints || []) set.add(cp);
    }
    return [...set].sort((a, b) => b - a);
  }, [activeBranch]);

  useEffect(() => {
    if (!activeBranch) return;
    if (!forkTickTouched || !availableTicks.includes(Number(forkTick))) {
      setForkTick(String(activeBranch.tick));
    }
  }, [activeBranch, availableTicks, forkTick, forkTickTouched]);

  const diffQuery = useQuery({
    queryKey: ["world-os", runId, observerState.fork, "multiverse-diff", baseRunId, branchRunId, compareTickParam],
    queryFn: ({ signal }) => {
      const q = new URLSearchParams({
        base_run_id: baseRunId,
        branch_run_id: branchRunId,
        tick: compareTickParam,
      });
      if (observerState.fork) q.set("fork_id", observerState.fork);
      return projectionApi<BranchDiffData>(`/api/v2/branches/diff?${q}`, signal);
    },
    enabled: canDiff,
    retry: false,
    refetchOnWindowFocus: false,
  });

  const diffData = diffQuery.data?.data;
  const macroCards = diffData?.macro?.summary_cards || [];

  useEffect(() => {
    if (macroCards.length && !macroCards.some(c => c.metric === selectedMetric)) {
      const firstChanged = macroCards.find(c => c.delta !== null && Math.abs(c.delta) > 1e-6);
      setSelectedMetric((firstChanged || macroCards[0]).metric);
    }
  }, [macroCards, selectedMetric]);

  const chartSeries = useMemo(
    () => buildTimelineChartSeries(diffData, selectedMetric) as Array<{
      id?: number;
      tick: number;
      base: number | null;
      branch: number | null;
      delta: number | null;
    }>,
    [diffData, selectedMetric],
  );
  const activeCard = macroCards.find(c => c.metric === selectedMetric) || macroCards[0];
  const filteredFates = useMemo(
    () => filterEntityFates(diffData?.entity_fates?.items, { entityType: entityTypeFilter, fate: fateFilter }),
    [diffData?.entity_fates?.items, entityTypeFilter, fateFilter],
  );
  const overlaySummary = useMemo(() => normalizeDeltaOverlay(diffData), [diffData]);

  const forkMutation = useMutation({
    mutationFn: async () => {
      const token = operatorSession.data?.csrf_token;
      if (!token) throw new Error("Local operator session is unavailable.");
      const payload = buildForkRequestPayload(
        {
          forkTick,
          label,
          presetKind,
          advanceTicks,
          rateBps,
          bankId,
          rumorAgents,
          oilMultiplier,
          firmId,
          neutralRateBps,
          modelOverride,
          createControl,
          sourceRunId: activeBranch?.run_id || "",
        },
        activeBranch?.tick ?? 0,
      );
      return workspaceApi<{
        branch: BranchInfo;
        control_branch?: BranchInfo | null;
        family: BranchFamilyData;
      }>(
        "/api/v2/operator/branches/fork",
        {
          method: "POST",
          headers: { "X-CSRF-Token": token },
          body: JSON.stringify(payload),
        },
      );
    },
    onSuccess: result => {
      queryClient.invalidateQueries({ queryKey: ["world-os", runId, observerState.fork, "multiverse-branches"] });
      setSearchParams(current => {
        const next = new URLSearchParams(current);
        next.set(
          "diffBase",
          result.control_branch?.run_id || result.branch.parent_run_id || family.rootRunId || runId,
        );
        next.set("diffBranch", result.branch.run_id);
        next.delete("diffTick");
        return next;
      });
      setLabel("");
    },
  });

  const updateDiffSelection = (patch: { base?: string; branch?: string; tick?: string }) => {
    setSearchParams(current => {
      const next = new URLSearchParams(current);
      if (patch.base !== undefined) next.set("diffBase", patch.base);
      if (patch.branch !== undefined) next.set("diffBranch", patch.branch);
      if (patch.tick !== undefined) {
        if (patch.tick === "live") next.delete("diffTick");
        else next.set("diffTick", patch.tick);
      }
      return next;
    });
  };

  const open3dDeltaOverlay = () => {
    if (!canDiff) return;
    const next = new URLSearchParams();
    next.set("view", "3d");
    next.set("diffBase", baseRunId);
    next.set("diffBranch", branchRunId);
    if (compareTickParam !== "live") {
      next.set("diffTick", compareTickParam);
      if (diffData) next.set("tick", String(diffData.compare_tick));
    } else if (diffData && activeBranch && diffData.compare_tick < activeBranch.tick) {
      next.set("tick", String(diffData.compare_tick));
    }
    next.set("deltaOverlay", "1");
    if (observerState.fork) next.set("fork", observerState.fork);
    navigate(`/runs/${encodeURIComponent(runId)}/world?${next}`, { flushSync: true });
  };

  const entityCityUrl = (row: EntityFateRow): string | null => {
    const scopedBase = row.key.startsWith("base:");
    const scopedBranch = row.key.startsWith("branch:");
    if (scopedBase && baseRunId !== runId) return null;
    if (scopedBranch && branchRunId !== runId) return null;
    const q = new URLSearchParams();
    q.set("view", "3d");
    if (row.entity_type === "agent") q.set("agent", String(row.entity_id));
    else if (row.entity_type === "firm") q.set("firm", String(row.entity_id));
    else if (row.entity_type === "bank") q.set("institution", `bank:${row.entity_id}`);
    if (canDiff) {
      q.set("diffBase", baseRunId);
      q.set("diffBranch", branchRunId);
      if (compareTickParam !== "live") {
        q.set("diffTick", compareTickParam);
        if (diffData) q.set("tick", String(diffData.compare_tick));
      }
      q.set("deltaOverlay", "1");
    }
    if (observerState.fork) q.set("fork", observerState.fork);
    return `/runs/${encodeURIComponent(runId)}/world?${q}`;
  };

  const activeEvidenceId = diffData?.first_divergence?.active_evidence_event_id ?? null;
  const causalEvidenceUrl = activeEvidenceId !== null
    ? `/runs/${encodeURIComponent(runId)}/investigations?event=${encodeURIComponent(String(activeEvidenceId))}`
    : null;
  const overlayCompatible = canDiff && Boolean(
    activeBranch && (baseRunId === activeBranch.run_id || branchRunId === activeBranch.run_id),
  );

  return (
    <section className="multiverse-workspace" aria-label="Multiverse fork and timeline diff">
      <WorkspaceHeader
        title="Multiverse — Git for Worlds"
        kicker="Counterfactual checkpoint branching & split-timeline diff"
        sourceLabel="Multiverse lineage & branch diff projection"
        envelope={diffQuery.data || familyQuery.data}
      />

      <WorkspaceState
        loading={familyQuery.isLoading}
        error={familyQuery.error instanceof Error ? familyQuery.error : null}
      >
        {/* 1. Fork at Day T Creator */}
        <article className="multiverse-card" aria-label="Fork timeline">
          <header className="multiverse-card__head">
            <div>
              <p className="world-os-kicker">Non-destructive counterfactual branch</p>
              <h3>Fork at Day {forkTick || activeBranch?.tick || 0}</h3>
              <p className="multiverse-card__sub">
                Creates an isolated child SQLite timeline without modifying the parent run, schedules
                a declared shock or policy override, and steps the branch forward for immediate diffing.
              </p>
            </div>
            {canDiff && (
              <button
                type="button"
                className="multiverse-btn multiverse-btn--overlay"
                disabled={!overlayCompatible}
                title={overlayCompatible
                  ? "Overlay entity fates onto the 3D City viewport"
                  : "3D City Delta Overlay requires comparing against the currently active city run."}
                onClick={open3dDeltaOverlay}
              >
                Show 3D City Delta Overlay
                {diffData && (
                  <span className="multiverse-mono">
                    (+{overlaySummary.counts.improved} / −{overlaySummary.counts.distressed})
                  </span>
                )}
              </button>
            )}
          </header>

          {hosted ? (
            <p className="multiverse-notice" role="status">
              Hosted sessions are read-only for multiverse mutations. You can still inspect existing
              lineage branches and diffs below.
            </p>
          ) : (
            <form
              onSubmit={e => {
                e.preventDefault();
                forkMutation.mutate();
              }}
              aria-label="Create counterfactual fork"
            >
              <div className="multiverse-fork-grid">
                <label className="multiverse-field">
                  <span>Fork at tick</span>
                  <select
                    aria-label="Fork at tick"
                    value={forkTick}
                    onChange={e => {
                      setForkTickTouched(true);
                      setForkTick(e.target.value);
                    }}
                  >
                    {availableTicks.map(t => (
                      <option key={t} value={String(t)}>
                        Day {t}{activeBranch && t === activeBranch.tick ? " (current committed)" : " (checkpoint)"}
                      </option>
                    ))}
                  </select>
                </label>

                <label className="multiverse-field">
                  <span>Intervention preset</span>
                  <select
                    aria-label="Intervention preset"
                    value={presetKind}
                    onChange={e => setPresetKind(e.target.value)}
                  >
                    {SHOCK_PRESETS.map(p => (
                      <option key={p.key} value={p.key}>{p.label}</option>
                    ))}
                  </select>
                </label>

                {presetKind === "policy_rate" && (
                  <label className="multiverse-field">
                    <span>Policy rate (bps)</span>
                    <input
                      type="number"
                      min={0}
                      max={5000}
                      step={25}
                      value={rateBps}
                      onChange={e => setRateBps(Number(e.target.value))}
                    />
                  </label>
                )}

                {presetKind === "rumor" && (
                  <>
                    <label className="multiverse-field">
                      <span>Target bank ID</span>
                      <input
                        type="number"
                        min={1}
                        value={bankId}
                        onChange={e => setBankId(Number(e.target.value))}
                      />
                    </label>
                    <label className="multiverse-field">
                      <span>Initial rumor reach (citizens)</span>
                      <input
                        type="number"
                        min={1}
                        max={200}
                        value={rumorAgents}
                        onChange={e => setRumorAgents(Number(e.target.value))}
                      />
                    </label>
                  </>
                )}

                {presetKind === "oil" && (
                  <label className="multiverse-field">
                    <span>Commodity multiplier</span>
                    <input
                      type="number"
                      min={0.2}
                      max={10}
                      step={0.1}
                      value={oilMultiplier}
                      onChange={e => setOilMultiplier(Number(e.target.value))}
                    />
                  </label>
                )}

                {presetKind === "scandal" && (
                  <label className="multiverse-field">
                    <span>Target firm ID</span>
                    <input
                      type="number"
                      min={1}
                      value={firmId}
                      onChange={e => setFirmId(Number(e.target.value))}
                    />
                  </label>
                )}

                <label className="multiverse-field">
                  <span>Advance branch (days)</span>
                  <input
                    aria-label="Advance branch days"
                    type="number"
                    min={0}
                    max={family.maxAdvanceTicks}
                    value={advanceTicks}
                    onChange={e => setAdvanceTicks(Number(e.target.value))}
                  />
                </label>

                <label className="multiverse-field">
                  <span>Branch label</span>
                  <input
                    aria-label="Branch label"
                    type="text"
                    maxLength={120}
                    placeholder="e.g. Emergency +450bps hike"
                    value={label}
                    onChange={e => setLabel(e.target.value)}
                  />
                </label>

                <label className="multiverse-field">
                  <span>Neutral rate override (optional bps)</span>
                  <input
                    type="number"
                    min={0}
                    max={5000}
                    placeholder="Keep parent"
                    value={neutralRateBps}
                    onChange={e => setNeutralRateBps(e.target.value)}
                  />
                </label>

                <label className="multiverse-field">
                  <span>Model route override (optional)</span>
                  <input
                    type="text"
                    maxLength={120}
                    placeholder="Keep parent"
                    value={modelOverride}
                    onChange={e => setModelOverride(e.target.value)}
                  />
                </label>
              </div>

              <div className="multiverse-actions" style={{ marginTop: 14 }}>
                <button
                  type="submit"
                  className="multiverse-btn multiverse-btn--primary"
                  disabled={forkMutation.isPending || !operatorSession.data?.csrf_token}
                >
                  {forkMutation.isPending ? "Forking & stepping timeline…" : "Create & run fork"}
                </button>
                <label style={{ display: "inline-flex", alignItems: "center", gap: 6, fontSize: 12 }}>
                  <input
                    type="checkbox"
                    checked={createControl}
                    onChange={e => setCreateControl(e.target.checked)}
                  />
                  Also run matching no-shock baseline fork (recommended for live-tick forks)
                </label>
                <span className="multiverse-mono">
                  Parent DB stays bit-for-bit unmodified · max {family.maxAdvanceTicks} advance ticks
                </span>
              </div>

              {forkMutation.error instanceof Error && (
                <p className="multiverse-error" role="alert" style={{ marginTop: 10 }}>
                  {forkMutation.error.message}
                </p>
              )}
            </form>
          )}
        </article>

        {/* 2. Lineage Tree & Branch Pair Picker */}
        <article className="multiverse-card" aria-label="Branch lineage">
          <header className="multiverse-card__head">
            <div>
              <p className="world-os-kicker">Run lineage family · {family.familyCount} timeline{family.familyCount === 1 ? "" : "s"}</p>
              <h3>Compare timelines</h3>
            </div>
          </header>

          <div className="multiverse-branch-tree" role="list">
            {branches.map(branch => {
              const selected = branch.run_id === baseRunId || branch.run_id === branchRunId;
              return (
                <div
                  key={branch.run_id}
                  role="listitem"
                  className={`multiverse-branch-chip ${selected ? "multiverse-branch-chip--selected" : ""}`}
                >
                  <div className="multiverse-branch-chip__top">
                    <strong>{branch.label}</strong>
                    <span className="multiverse-mono">Day {branch.tick}</span>
                  </div>
                  <span className="multiverse-mono">{branch.run_id}</span>
                  <span>
                    {branch.is_root
                      ? `Root · Seed ${branch.seed}`
                      : `Forked from ${branch.parent_run_id} @ Day ${branch.fork_tick}`}
                  </span>
                  {branch.interventions.length > 0 && (
                    <span className="multiverse-mono">
                      Shocks: {branch.interventions.map(i => i.label || i.kind).join(", ")}
                    </span>
                  )}
                </div>
              );
            })}
          </div>

          <div className="multiverse-selectors">
            <label className="multiverse-field">
              <span>Base timeline</span>
              <select
                aria-label="Base timeline"
                value={baseRunId}
                onChange={e => updateDiffSelection({ base: e.target.value })}
              >
                {branches.map(b => (
                  <option key={b.run_id} value={b.run_id}>
                    {b.label} (Day {b.tick})
                  </option>
                ))}
              </select>
            </label>

            <label className="multiverse-field">
              <span>Counterfactual branch</span>
              <select
                aria-label="Counterfactual branch"
                value={branchRunId}
                onChange={e => updateDiffSelection({ branch: e.target.value })}
              >
                {branches.map(b => (
                  <option key={b.run_id} value={b.run_id}>
                    {b.label} (Day {b.tick})
                  </option>
                ))}
              </select>
            </label>

            <form
              className="multiverse-field"
              onSubmit={e => {
                e.preventDefault();
                updateDiffSelection({ tick: tickDraft.trim() || "live" });
              }}
            >
              <span>Compare at tick</span>
              <div style={{ display: "flex", gap: 6 }}>
                <input
                  aria-label="Compare at tick"
                  type="text"
                  value={tickDraft}
                  onChange={e => setTickDraft(e.target.value)}
                  placeholder="live"
                  style={{ flex: 1 }}
                />
                <button type="submit" className="multiverse-btn">Apply</button>
              </div>
            </form>
          </div>
        </article>

        {/* 3. Split-Timeline Macro Diff + Chart */}
        {!canDiff ? (
          <p className="multiverse-notice" role="status">
            Create a counterfactual fork above (or select two distinct branches in this lineage family)
            to compute macro deltas, entity fate diffs, the 3D City Delta Overlay, and the First-Divergence Causal Trace.
          </p>
        ) : (
          <WorkspaceState
            loading={diffQuery.isLoading}
            error={diffQuery.error instanceof Error ? diffQuery.error : null}
          >
            {diffData && (
              <>
                <article className="multiverse-card" aria-label="Split-timeline macro diff">
                  <header className="multiverse-card__head">
                    <div>
                      <p className="world-os-kicker">
                        Fork @ Day {diffData.fork_tick} · Comparing Day {diffData.compare_tick} ·{" "}
                        {diffData.comparison_mode === "aligned_tick"
                          ? "Aligned tick comparison"
                          : `Aligned through Day ${diffData.overlap_end_tick}; branch ran +${diffData.branch_ahead_ticks ?? 0} days ahead`}
                      </p>
                      <h3>Split-timeline macro diff</h3>
                      {diffData.comparison_mode === "same_boundary_only" && (
                        <p className="multiverse-card__sub">
                          Base is paused at Day {diffData.base.tick} while the branch ran to Day {diffData.branch.tick}.
                          Only aligned ticks (≤ Day {diffData.overlap_end_tick}) are diffed; enable “Also run matching
                          no-shock baseline fork” above or advance the base run to compare post-fork days.
                        </p>
                      )}
                    </div>
                    <button
                      type="button"
                      className="multiverse-btn multiverse-btn--overlay"
                      disabled={!overlayCompatible}
                      title={overlayCompatible
                        ? "Overlay entity fates onto the 3D City viewport"
                        : "3D City Delta Overlay requires comparing against the currently active city run."}
                      onClick={open3dDeltaOverlay}
                    >
                      Open 3D City Delta Overlay ↗
                    </button>
                  </header>

                  <div className="multiverse-macro-grid">
                    {macroCards.map(card => (
                      <button
                        key={card.metric}
                        type="button"
                        className={`multiverse-kpi ${selectedMetric === card.metric ? "multiverse-kpi--active" : ""}`}
                        aria-pressed={selectedMetric === card.metric}
                        onClick={() => setSelectedMetric(card.metric)}
                      >
                        <span className="multiverse-kpi__label">{card.label}</span>
                        <span className={`multiverse-kpi__delta multiverse-kpi__delta--${card.direction}`}>
                          {card.direction === "improved" ? "▲ " : card.direction === "distressed" ? "▼ " : ""}
                          {formatMetricDelta(card.delta, card.unit)}
                        </span>
                        <span className="multiverse-kpi__pair">
                          Base {formatMetricValue(card.base_value, card.unit)} → Fork{" "}
                          {formatMetricValue(card.branch_value, card.unit)}
                        </span>
                      </button>
                    ))}
                  </div>

                  {chartSeries.length > 0 && activeCard && (
                    <>
                      <div className="multiverse-chart-wrap" role="img" aria-label={`${activeCard.label} timeline comparison chart`}>
                        <ResponsiveContainer width="100%" height="100%">
                          <LineChart data={chartSeries} margin={{ top: 8, right: 20, bottom: 4, left: 6 }}>
                            <CartesianGrid strokeDasharray="3 3" stroke="rgba(128,144,160,0.22)" />
                            <XAxis dataKey="tick" tickFormatter={t => `D${t}`} fontSize={11} />
                            <YAxis fontSize={11} width={64} />
                            <Tooltip
                              labelFormatter={t => `Day ${t}`}
                              formatter={(val: unknown) => formatMetricValue(val, activeCard.unit)}
                            />
                            <Legend />
                            <ReferenceLine
                              x={diffData.fork_tick}
                              stroke="#48AEB0"
                              strokeDasharray="4 4"
                              label={{ value: `Fork D${diffData.fork_tick}`, position: "top", fill: "#48AEB0", fontSize: 11 }}
                            />
                            <Line
                              type="monotone"
                              dataKey="base"
                              name={diffData.base.label}
                              stroke="#2457D6"
                              strokeWidth={2}
                              dot={{ r: 2.5 }}
                              isAnimationActive={false}
                            />
                            <Line
                              type="monotone"
                              dataKey="branch"
                              name={diffData.branch.label}
                              stroke="#E44732"
                              strokeWidth={2}
                              strokeDasharray="5 3"
                              dot={{ r: 2.5 }}
                              isAnimationActive={false}
                            />
                          </LineChart>
                        </ResponsiveContainer>
                      </div>
                      <details className="multiverse-notice">
                        <summary>Accessible chart data table ({activeCard.label}, {chartSeries.length} ticks)</summary>
                        <WorkspaceTable
                          caption={`${activeCard.label} series`}
                          rows={chartSeries}
                          rowKey={row => row.tick}
                          columns={[
                            { key: "tick", label: "Day", render: row => `Day ${row.tick}` },
                            { key: "base", label: diffData.base.label, render: row => formatMetricValue(row.base, activeCard.unit) },
                            { key: "branch", label: diffData.branch.label, render: row => formatMetricValue(row.branch, activeCard.unit) },
                            { key: "delta", label: "Delta", render: row => formatMetricDelta(row.delta, activeCard.unit) },
                          ]}
                        />
                      </details>
                    </>
                  )}
                </article>

                {/* 4. First-Divergence Causal Trace */}
                <article className="multiverse-card" aria-label="First-divergence causal trace">
                  <header className="multiverse-card__head">
                    <div>
                      <p className="world-os-kicker">Policy-filtered provenance boundary</p>
                      <h3>
                        First-Divergence Causal Trace
                        {diffData.first_divergence.diverged && diffData.first_divergence.tick !== null
                          ? ` — Day ${diffData.first_divergence.tick}`
                          : " — Timelines identical so far"}
                      </h3>
                    </div>
                    {causalEvidenceUrl && (
                      <Link className="multiverse-btn" to={causalEvidenceUrl}>
                        Inspect in Evidence workspace →
                      </Link>
                    )}
                  </header>

                  {diffData.first_divergence.diverged ? (
                    <>
                      <div className="multiverse-divergence-grid">
                        <div className="multiverse-divergence-box">
                          <span className="multiverse-kpi__label">Base timeline event</span>
                          {diffData.first_divergence.base_event ? (
                            <>
                              <strong>
                                {diffData.first_divergence.base_event.kind.replaceAll("_", " ")} · #
                                {diffData.first_divergence.base_event.id}
                              </strong>
                              <span className="multiverse-mono">
                                Day {diffData.first_divergence.base_event.tick} ·{" "}
                                {diffData.first_divergence.base_event.phase}
                              </span>
                            </>
                          ) : (
                            <span>No corresponding base event at this point.</span>
                          )}
                        </div>

                        <div className="multiverse-divergence-box">
                          <span className="multiverse-kpi__label">Counterfactual branch event</span>
                          {diffData.first_divergence.branch_event ? (
                            <>
                              <strong>
                                {diffData.first_divergence.branch_event.kind.replaceAll("_", " ")} · #
                                {diffData.first_divergence.branch_event.id}
                              </strong>
                              <span className="multiverse-mono">
                                Day {diffData.first_divergence.branch_event.tick} ·{" "}
                                {diffData.first_divergence.branch_event.phase}
                              </span>
                            </>
                          ) : (
                            <span>No corresponding branch event at this point.</span>
                          )}
                        </div>
                      </div>

                      {diffData.first_divergence.causal_trace &&
                        diffData.first_divergence.causal_trace.nodes.length > 0 && (
                          <CausalGraph
                            nodes={diffData.first_divergence.causal_trace.nodes}
                            edges={diffData.first_divergence.causal_trace.edges}
                            selected={selectedCausalNode}
                            onSelect={ref => setSelectedCausalNode(`${ref.kind}:${ref.id}`)}
                          />
                        )}

                      {diffData.first_divergence.downstream_events.length > 0 && (
                        <WorkspaceTable
                          caption="Policy-filtered downstream events from divergence"
                          rows={diffData.first_divergence.downstream_events}
                          empty="No policy-authorized downstream events recorded."
                          columns={[
                            { key: "tick", label: "Day", render: row => `Day ${row.tick}` },
                            { key: "phase", label: "Phase", render: row => row.phase },
                            { key: "kind", label: "Event", render: row => row.kind.replaceAll("_", " ") },
                            {
                              key: "subject",
                              label: "Subject",
                              render: row =>
                                row.subject_type ? `${row.subject_type} #${row.subject_id ?? "—"}` : "World",
                            },
                          ]}
                        />
                      )}
                    </>
                  ) : (
                    <p className="multiverse-notice">
                      No canonical events have diverged between the base and branch timelines through Day{" "}
                      {diffData.compare_tick}. Advance the branch past its scheduled shock tick to observe divergence.
                    </p>
                  )}
                </article>

                {/* 5. Entity Fate Diff Table */}
                <article className="multiverse-card" aria-label="Entity fate diff">
                  <header className="multiverse-card__head">
                    <div>
                      <p className="world-os-kicker">
                        3D Delta Overlay source · {diffData.entity_fates.counts.improved} improved ·{" "}
                        {diffData.entity_fates.counts.distressed} distressed ·{" "}
                        {diffData.entity_fates.counts.unchanged} unchanged
                        {diffData.entity_fates.truncated
                          ? ` · Showing top ${diffData.entity_fates.items.length} of ${diffData.entity_fates.total}`
                          : ""}
                      </p>
                      <h3>Entity fate diff</h3>
                    </div>
                    <div className="multiverse-filter-bar">
                      <label className="multiverse-field">
                        <span>Entity type</span>
                        <select
                          aria-label="Filter entity type"
                          value={entityTypeFilter}
                          onChange={e => setEntityTypeFilter(e.target.value)}
                        >
                          <option value="all">All entities</option>
                          <option value="bank">Banks</option>
                          <option value="firm">Firms</option>
                          <option value="agent">Citizens</option>
                        </select>
                      </label>
                      <label className="multiverse-field">
                        <span>Outcome</span>
                        <select
                          aria-label="Filter entity fate"
                          value={fateFilter}
                          onChange={e => setFateFilter(e.target.value)}
                        >
                          <option value="changed">Diverged only</option>
                          <option value="improved">Improved / Survived</option>
                          <option value="distressed">Distressed / Failed</option>
                          <option value="all">All ({diffData.entity_fates.total})</option>
                        </select>
                      </label>
                    </div>
                  </header>

                  <WorkspaceTable
                    caption="Entity fate diff"
                    rows={filteredFates}
                    rowKey={row => row.key}
                    empty="No entities match this filter at the selected comparison tick."
                    columns={[
                      {
                        key: "entity",
                        label: "Entity",
                        render: row => {
                          const dest = entityCityUrl(row);
                          const text = `${row.name} (${row.entity_type} #${row.entity_id})`;
                          return dest ? <Link to={dest}>{text}</Link> : <span>{text}</span>;
                        },
                      },
                      {
                        key: "fate",
                        label: "Fate",
                        render: row => (
                          <span className={`multiverse-fate-pill multiverse-fate-pill--${row.fate}`}>
                            {row.fate}
                          </span>
                        ),
                      },
                      {
                        key: "status",
                        label: "Status (Base → Fork)",
                        render: row => `${row.base_status} → ${row.branch_status}`,
                      },
                      {
                        key: "delta",
                        label: "Delta",
                        render: row => formatMetricDelta(row.delta_metric, row.metric_unit),
                      },
                      { key: "reason", label: "Evidence summary", render: row => row.reason },
                    ]}
                  />
                </article>
              </>
            )}
          </WorkspaceState>
        )}
      </WorkspaceState>
    </section>
  );
}
