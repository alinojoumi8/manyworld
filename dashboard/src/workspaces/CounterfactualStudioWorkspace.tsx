import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useMemo, useState } from "react";
import { useParams, useSearchParams } from "react-router";
import { workspaceApi } from "../app/api";
import { useHostedSession } from "../app/hostedContext";
import { useObserverViewState } from "../app/observerViewState";
import {
  buildFanChartModel,
  emergenceVerdictLabel,
  emergenceVerdictTone,
  formatConfidenceInterval,
  formatStudioNumber,
  pairedEffectTone,
  validateStudioLaunchForm,
} from "./counterfactualStudioModel.js";
import "./counterfactual-studio.css";

const STUDIO_BASE = "/api/v2/operator/research/studio";
const ARM_PALETTE = ["#2f7cf6", "#e06c2b", "#1ca57c", "#9b5de5"];

type StudioArm = {
  name: string;
  label: string;
  description: string;
  config_overrides: Record<string, unknown>;
  shocks: Array<Record<string, unknown>>;
  treatment_variables: Record<string, unknown>;
  is_baseline: boolean;
};

type StudioPreset = {
  preset_id: string;
  title: string;
  description: string;
  base_config_path: string;
  default_seeds: number;
  default_ticks: number;
  common_overrides?: { population?: { size?: number } };
  metrics: string[];
  arms: StudioArm[];
};

type StudioJob = {
  job_id: string;
  study_id: string;
  title: string;
  status: "running" | "completed" | "failed";
  completed_cells: number;
  total_cells: number;
  error: string | null;
};

type StudioCatalogEntry = {
  study_id: string;
  title: string;
  description: string;
  created_at: string;
  design_commitment_sha256: string;
  bundle_sha256: string;
  counts?: {
    seeds?: number;
    arms?: number;
    total_cells?: number;
    replay_verified_cells?: number;
    reconciled_cells?: number;
  };
  r21_calibration?: { enabled?: boolean; seeds_calibrated?: number };
};

type VerificationReport = {
  ok: boolean;
  study_id?: string;
  design_commitment_sha256?: string;
  bundle_sha256?: string;
  parquet_tables_checked?: number;
  total_cells?: number;
  replay_verified_cells?: number;
  reconciled_cells?: number;
  sqlite_rollups_checked?: boolean;
  errors?: string[];
};

function MultiSeedFanChart({
  metric,
  fanMap,
}: {
  metric: string;
  fanMap: Record<string, Array<{ tick: number; mean?: number | null; p10?: number | null; p90?: number | null }>> | undefined;
}) {
  const model = useMemo(() => buildFanChartModel(fanMap), [fanMap]);
  if (!model.hasData) {
    return (
      <p className="cf-studio__notice">
        No multi-seed Parquet trajectory points recorded for <code>{metric}</code>.
      </p>
    );
  }

  const W = 640;
  const H = 230;
  const padL = 62;
  const padR = 18;
  const padT = 16;
  const padB = 34;
  const plotW = W - padL - padR;
  const plotH = H - padT - padB;

  const xOf = (tick: number) =>
    padL + ((tick - model.minTick) / Math.max(1, model.maxTick - model.minTick)) * plotW;
  const yOf = (val: number) =>
    padT + (1 - (val - model.minVal) / Math.max(1e-9, model.maxVal - model.minVal)) * plotH;

  const yTicks = [0, 0.25, 0.5, 0.75, 1].map((frac) => ({
    y: padT + frac * plotH,
    val: model.maxVal - frac * (model.maxVal - model.minVal),
  }));
  const xStep = Math.max(1, Math.ceil((model.maxTick - model.minTick) / 6));
  const xTicks: number[] = [];
  for (let t = model.minTick; t <= model.maxTick; t += xStep) xTicks.push(t);
  if (xTicks[xTicks.length - 1] !== model.maxTick) xTicks.push(model.maxTick);

  return (
    <div style={{ display: "grid", gap: "8px" }}>
      <svg
        className="cf-studio__fan-svg"
        viewBox={`0 0 ${W} ${H}`}
        role="img"
        aria-label={`Multi-seed fan chart for ${metric} showing p10 to p90 intervals and mean per arm`}
      >
        {yTicks.map((yt, idx) => (
          <g key={idx}>
            <line
              x1={padL}
              x2={W - padR}
              y1={yt.y}
              y2={yt.y}
              stroke="currentColor"
              strokeOpacity="0.14"
              strokeDasharray="3 3"
            />
            <text
              x={padL - 8}
              y={yt.y + 3.5}
              textAnchor="end"
              fontSize="10"
              fill="currentColor"
              opacity="0.72"
            >
              {formatStudioNumber(yt.val, { digits: 2 })}
            </text>
          </g>
        ))}

        {xTicks.map((tick) => (
          <text
            key={tick}
            x={xOf(tick)}
            y={H - 12}
            textAnchor="middle"
            fontSize="10"
            fill="currentColor"
            opacity="0.72"
          >
            Day {tick}
          </text>
        ))}

        {model.arms.map((series, idx) => {
          const color = ARM_PALETTE[idx % ARM_PALETTE.length];
          const upper = series.points.map((p) => `${xOf(p.tick).toFixed(1)},${yOf(p.p90).toFixed(1)}`);
          const lower = [...series.points]
            .reverse()
            .map((p) => `${xOf(p.tick).toFixed(1)},${yOf(p.p10).toFixed(1)}`);
          const bandPath = `M ${upper.join(" L ")} L ${lower.join(" L ")} Z`;
          const meanPath = series.points
            .map((p, i) => `${i === 0 ? "M" : "L"} ${xOf(p.tick).toFixed(1)},${yOf(p.mean).toFixed(1)}`)
            .join(" ");
          return (
            <g key={series.arm}>
              <path d={bandPath} fill={color} fillOpacity="0.16" />
              <path d={meanPath} fill="none" stroke={color} strokeWidth="2.4" />
              {series.points.map((p) => (
                <circle key={p.tick} cx={xOf(p.tick)} cy={yOf(p.mean)} r="2.6" fill={color} />
              ))}
            </g>
          );
        })}
      </svg>
      <div className="cf-studio__legend" aria-label="Fan chart arm legend">
        {model.arms.map((series, idx) => (
          <span key={series.arm} className="cf-studio__legend-item">
            <span
              className="cf-studio__swatch"
              style={{ background: ARM_PALETTE[idx % ARM_PALETTE.length] }}
            />
            <strong>{series.arm}</strong> (mean line · shaded p10–p90)
          </span>
        ))}
      </div>
    </div>
  );
}

export function CounterfactualStudioWorkspace() {
  const hosted = Boolean(useHostedSession());
  const { runId = "run" } = useParams();
  const [observer] = useObserverViewState();
  const [searchParams, setSearchParams] = useSearchParams();
  const queryClient = useQueryClient();

  const live = observer.tick === "live";
  const selectedStudyId = searchParams.get("studio_study") || "";
  const activeJobParam = searchParams.get("studio_job") || "";

  const [presetId, setPresetId] = useState("r21-fiscal-stimulus");
  const [studyIdInput, setStudyIdInput] = useState("");
  const [titleInput, setTitleInput] = useState("");
  const [seedsInput, setSeedsInput] = useState(6);
  const [ticksInput, setTicksInput] = useState(8);
  const [workersInput, setWorkersInput] = useState(2);
  const [popInput, setPopInput] = useState(20);
  const [armsDraft, setArmsDraft] = useState<StudioArm[]>([]);
  const [selectedMetric, setSelectedMetric] = useState("");
  const [launchError, setLaunchError] = useState<string | null>(null);
  const [launching, setLaunching] = useState(false);
  const [verifying, setVerifying] = useState(false);
  const [verification, setVerification] = useState<VerificationReport | null>(null);
  const [exportError, setExportError] = useState<string | null>(null);

  const scopeQs = useMemo(() => {
    const q = new URLSearchParams({ run_id: runId, tick: "live" });
    if (observer.fork) q.set("fork_id", observer.fork);
    return q.toString();
  }, [runId, observer.fork]);

  const sessionQuery = useQuery({
    queryKey: ["world-os", runId, "studio-operator-session"],
    queryFn: ({ signal }) => workspaceApi<{ csrf_token: string }>("/api/v2/operator/session", { signal }),
    enabled: live && !hosted,
    retry: false,
    refetchOnWindowFocus: false,
  });
  const csrfToken = sessionQuery.data?.csrf_token || "";

  const studioHeaders = useMemo(
    () => ({ "X-CSRF-Token": csrfToken, "Content-Type": "application/json" }),
    [csrfToken],
  );

  const presetsQuery = useQuery({
    queryKey: ["counterfactual-studio", "presets", runId, observer.fork],
    queryFn: ({ signal }) =>
      workspaceApi<{
        presets: StudioPreset[];
        default_metrics: string[];
        limits: {
          min_seeds: number;
          max_seeds: number;
          min_ticks: number;
          max_ticks: number;
          max_arms: number;
          max_workers: number;
          paid_providers_allowed: boolean;
        };
      }>(`${STUDIO_BASE}/presets?${scopeQs}`, { headers: studioHeaders, signal }),
    enabled: live && !hosted && Boolean(csrfToken),
    retry: false,
  });

  const catalogQuery = useQuery({
    queryKey: ["counterfactual-studio", "studies", runId, observer.fork],
    queryFn: ({ signal }) =>
      workspaceApi<{
        studies: StudioCatalogEntry[];
        active_job: StudioJob | null;
      }>(`${STUDIO_BASE}/studies?${scopeQs}`, { headers: studioHeaders, signal }),
    enabled: live && !hosted && Boolean(csrfToken),
    retry: false,
  });

  const trackedJobId = activeJobParam || catalogQuery.data?.active_job?.job_id || "";
  const jobQuery = useQuery({
    queryKey: ["counterfactual-studio", "job", runId, trackedJobId],
    queryFn: ({ signal }) =>
      workspaceApi<{ job: StudioJob }>(
        `${STUDIO_BASE}/jobs/${encodeURIComponent(trackedJobId)}?${scopeQs}`,
        { headers: studioHeaders, signal },
      ),
    enabled: live && !hosted && Boolean(csrfToken && trackedJobId),
    retry: false,
    refetchInterval: (q) => (q.state.data?.job?.status === "running" ? 1200 : false),
  });

  const activeJob = jobQuery.data?.job || catalogQuery.data?.active_job || null;

  useEffect(() => {
    if (activeJob?.status === "completed") {
      void queryClient.invalidateQueries({ queryKey: ["counterfactual-studio", "studies"] });
      if (activeJob.study_id && selectedStudyId !== activeJob.study_id) {
        setSearchParams((prev) => {
          const next = new URLSearchParams(prev);
          next.set("studio_study", activeJob.study_id);
          next.delete("studio_job");
          return next;
        });
      }
    }
  }, [activeJob?.status, activeJob?.study_id, queryClient, selectedStudyId, setSearchParams]);

  // Hydrate form when preset list arrives or user switches preset.
  const presets = presetsQuery.data?.presets || [];
  const activePreset = presets.find((p) => p.preset_id === presetId) || presets[0];

  useEffect(() => {
    if (!activePreset) return;
    setPresetId(activePreset.preset_id);
    setTitleInput(activePreset.title);
    setSeedsInput(Math.min(activePreset.default_seeds || 6, 20));
    setTicksInput(Math.min(activePreset.default_ticks || 8, 30));
    setPopInput(Number(activePreset.common_overrides?.population?.size || 20));
    setArmsDraft(activePreset.arms.map((a) => ({ ...a })));
  }, [activePreset?.preset_id]);

  const studies = catalogQuery.data?.studies || [];
  const effectiveStudyId = selectedStudyId || studies[0]?.study_id || "";

  const detailQuery = useQuery({
    queryKey: ["counterfactual-studio", "detail", runId, effectiveStudyId],
    queryFn: ({ signal }) =>
      workspaceApi<{
        manifest: any;
        summary: any;
        replay_proofs: any;
      }>(`${STUDIO_BASE}/studies/${encodeURIComponent(effectiveStudyId)}?${scopeQs}`, {
        headers: studioHeaders,
        signal,
      }),
    enabled: live && !hosted && Boolean(csrfToken && effectiveStudyId),
    retry: false,
  });

  useEffect(() => {
    setVerification(null);
    setExportError(null);
  }, [effectiveStudyId]);

  const summary = detailQuery.data?.summary;
  const manifest = detailQuery.data?.manifest;
  const availableMetrics: string[] = summary?.study?.metrics || [];
  const activeMetric = availableMetrics.includes(selectedMetric)
    ? selectedMetric
    : availableMetrics[0] || "";

  const formCheck = validateStudioLaunchForm(
    {
      presetId,
      studyId: studyIdInput,
      seeds: seedsInput,
      ticks: ticksInput,
      maxWorkers: workersInput,
      populationSize: popInput,
      arms: armsDraft,
    },
    presetsQuery.data?.limits || null,
  );

  const handleSelectStudy = (sid: string) => {
    setSearchParams((prev) => {
      const next = new URLSearchParams(prev);
      next.set("studio_study", sid);
      return next;
    });
  };

  const handleLaunch = async () => {
    setLaunchError(null);
    if (!formCheck.valid || !csrfToken) return;
    setLaunching(true);
    try {
      const resp = await workspaceApi<{ job: StudioJob }>(`${STUDIO_BASE}/run?${scopeQs}`, {
        method: "POST",
        headers: studioHeaders,
        body: JSON.stringify({
          preset_id: presetId,
          study_id: studyIdInput.trim() || null,
          title: titleInput.trim() || null,
          seeds: Number(seedsInput),
          ticks: Number(ticksInput),
          max_workers: Number(workersInput),
          population_size: Number(popInput),
          arms: armsDraft,
          metrics: activePreset?.metrics || undefined,
        }),
      });
      setSearchParams((prev) => {
        const next = new URLSearchParams(prev);
        next.set("studio_job", resp.job.job_id);
        return next;
      });
      void queryClient.invalidateQueries({ queryKey: ["counterfactual-studio", "studies"] });
    } catch (err) {
      setLaunchError(err instanceof Error ? err.message : "Failed to launch Counterfactual Studio run.");
    } finally {
      setLaunching(false);
    }
  };

  const handleVerify = async () => {
    if (!effectiveStudyId || !csrfToken) return;
    setVerifying(true);
    setVerification(null);
    try {
      const resp = await workspaceApi<{ verification: VerificationReport }>(
        `${STUDIO_BASE}/studies/${encodeURIComponent(effectiveStudyId)}/verify?${scopeQs}`,
        { method: "POST", headers: studioHeaders },
      );
      setVerification(resp.verification);
    } catch (err) {
      setVerification({
        ok: false,
        errors: [err instanceof Error ? err.message : "Verification request failed."],
      });
    } finally {
      setVerifying(false);
    }
  };

  const handleExportDownload = async (artifact: string) => {
    if (!effectiveStudyId || !csrfToken) return;
    setExportError(null);
    try {
      const url = `${STUDIO_BASE}/studies/${encodeURIComponent(effectiveStudyId)}/export/${encodeURIComponent(artifact)}?${scopeQs}`;
      const res = await fetch(url, {
        credentials: "same-origin",
        headers: { "X-CSRF-Token": csrfToken },
      });
      if (!res.ok) throw new Error(`Export failed (${res.status})`);
      const blob = await res.blob();
      const objUrl = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = objUrl;
      a.download = `${effectiveStudyId}-${artifact}`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(objUrl);
    } catch (err) {
      setExportError(err instanceof Error ? err.message : "Failed to download artifact.");
    }
  };

  if (hosted) {
    return (
      <section className="cf-studio" aria-label="Parallel Counterfactual Studio">
        <header className="cf-studio__header">
          <div>
            <p className="world-os-kicker">Phase 3B · Counterfactual Studio</p>
            <h2 className="cf-studio__title">Parallel Counterfactual Studio</h2>
          </div>
        </header>
        <p className="cf-studio__notice">
          Counterfactual Studio executes local parallel multi-seed worlds and DuckDB/Parquet
          rollups. It is restricted to the local operator workstation and is disabled in hosted
          multi-tenant mode to enforce the zero-unauthorized-spend boundary.
        </p>
      </section>
    );
  }

  if (!live) {
    return (
      <section className="cf-studio" aria-label="Parallel Counterfactual Studio">
        <header className="cf-studio__header">
          <div>
            <p className="world-os-kicker">Phase 3B · Counterfactual Studio</p>
            <h2 className="cf-studio__title">Parallel Counterfactual Studio</h2>
          </div>
        </header>
        <p className="cf-studio__notice">
          Return to the <strong>live</strong> run boundary to design, launch, or cryptographically
          verify multi-seed Counterfactual Studio bundles.
        </p>
      </section>
    );
  }

  const pairedMetrics = summary?.paired_effects?.metrics || {};
  const baselineArm = summary?.paired_effects?.baseline_arm || "";
  const emergence = summary?.emergence;
  const r21 = summary?.r21_calibration;
  const progressPct =
    activeJob && activeJob.total_cells > 0
      ? Math.round((activeJob.completed_cells / activeJob.total_cells) * 100)
      : 0;

  return (
    <section
      id="counterfactual-studio"
      className="cf-studio"
      aria-label="Parallel Counterfactual Studio"
    >
      <header className="cf-studio__header">
        <div>
          <p className="world-os-kicker">
            Phase 3B · DuckDB / Parquet Monte Carlo & Coupling-Gain (γ) Diagnostics
          </p>
          <h2 className="cf-studio__title">Parallel Counterfactual Studio</h2>
          <p className="cf-studio__lead">
            Design and execute N-seed × M-arm paired counterfactual studies in parallel across
            isolated SQLite worlds, stream read-only to ZSTD Parquet, separate socially coupled
            cascades (γ &gt; 0) from independent priors (γ ≈ 0), and export offline-verifiable
            publication bundles.
          </p>
        </div>
        <div className="cf-studio__pills">
          <span className="cf-studio__pill cf-studio__pill--pos">$0 Paid LLM Spend Guard</span>
          <span className="cf-studio__pill">DuckDB + ZSTD Parquet</span>
          <span className="cf-studio__pill">Offline Replay Proofs</span>
        </div>
      </header>

      <div className="cf-studio__layout">
        {/* LEFT COLUMN: Experiment Designer + Saved Studies Rail */}
        <div style={{ display: "grid", gap: "16px" }}>
          <article className="cf-studio__card" aria-label="Experiment Designer">
            <div className="cf-studio__card-head">
              <h3>Experiment Designer</h3>
              <span className="cf-studio__mono">
                {formCheck.totalCells} isolated world{formCheck.totalCells === 1 ? "" : "s"}
              </span>
            </div>

            <label className="cf-studio__field">
              <span>Study Preset</span>
              <select
                className="cf-studio__select"
                value={presetId}
                onChange={(e) => setPresetId(e.target.value)}
                aria-label="Study Preset"
              >
                {presets.map((p) => (
                  <option key={p.preset_id} value={p.preset_id}>
                    {p.title}
                  </option>
                ))}
              </select>
            </label>

            {activePreset && <p className="cf-studio__mono">{activePreset.description}</p>}

            <div className="cf-studio__field-grid">
              <label className="cf-studio__field">
                <span>Paired Seeds (2–20)</span>
                <input
                  type="number"
                  className="cf-studio__input"
                  min={2}
                  max={20}
                  value={seedsInput}
                  onChange={(e) => setSeedsInput(Number(e.target.value))}
                />
              </label>
              <label className="cf-studio__field">
                <span>Horizon Ticks (3–30)</span>
                <input
                  type="number"
                  className="cf-studio__input"
                  min={3}
                  max={30}
                  value={ticksInput}
                  onChange={(e) => setTicksInput(Number(e.target.value))}
                />
              </label>
              <label className="cf-studio__field">
                <span>Parallel Workers (1–4)</span>
                <input
                  type="number"
                  className="cf-studio__input"
                  min={1}
                  max={4}
                  value={workersInput}
                  onChange={(e) => setWorkersInput(Number(e.target.value))}
                />
              </label>
              <label className="cf-studio__field">
                <span>Citizens / World (8–100)</span>
                <input
                  type="number"
                  className="cf-studio__input"
                  min={8}
                  max={100}
                  value={popInput}
                  onChange={(e) => setPopInput(Number(e.target.value))}
                />
              </label>
            </div>

            <label className="cf-studio__field">
              <span>Custom Study ID (optional)</span>
              <input
                type="text"
                className="cf-studio__input"
                placeholder="e.g. r21-fiscal-20seed"
                value={studyIdInput}
                onChange={(e) => setStudyIdInput(e.target.value)}
              />
            </label>

            <div className="cf-studio__arm-list" aria-label="Configured Arms">
              {armsDraft.map((arm, idx) => (
                <div key={`${arm.name}-${idx}`} className="cf-studio__arm-row">
                  <div className="cf-studio__arm-top">
                    <strong>{arm.label || arm.name}</strong>
                    <span
                      className={`cf-studio__pill ${arm.is_baseline ? "cf-studio__pill--pos" : ""}`}
                    >
                      {arm.is_baseline ? "Baseline" : "Treatment"}
                    </span>
                  </div>
                  <span className="cf-studio__mono">
                    key: {arm.name} · {arm.shocks.length} shock{arm.shocks.length === 1 ? "" : "s"}
                  </span>
                  {arm.description && <span className="cf-studio__mono">{arm.description}</span>}
                </div>
              ))}
            </div>

            {!formCheck.valid && (
              <div role="alert" className="cf-studio__notice cf-studio__notice--error">
                {formCheck.errors.join(" ")}
              </div>
            )}
            {launchError && (
              <div role="alert" className="cf-studio__notice cf-studio__notice--error">
                {launchError}
              </div>
            )}

            {activeJob && activeJob.status === "running" && (
              <div className="cf-studio__notice" role="status">
                <strong>Running {activeJob.study_id}…</strong> {activeJob.completed_cells}/
                {activeJob.total_cells} worlds ({progressPct}%)
                <div className="cf-studio__progress" style={{ marginTop: "6px" }}>
                  <div
                    className="cf-studio__progress-bar"
                    style={{ width: `${Math.max(4, progressPct)}%` }}
                  />
                </div>
              </div>
            )}
            {activeJob && activeJob.status === "failed" && (
              <div role="alert" className="cf-studio__notice cf-studio__notice--error">
                Job {activeJob.study_id} failed: {activeJob.error}
              </div>
            )}

            <button
              type="button"
              className="cf-studio__button cf-studio__button--primary"
              disabled={!formCheck.valid || launching || activeJob?.status === "running" || !csrfToken}
              onClick={() => void handleLaunch()}
            >
              {launching || activeJob?.status === "running"
                ? "Running Parallel Worlds…"
                : `Launch Study (${formCheck.totalCells} Worlds)`}
            </button>
          </article>

          <article className="cf-studio__card" aria-label="Saved Studio Bundles">
            <div className="cf-studio__card-head">
              <h3>Saved Study Bundles</h3>
              <span className="cf-studio__mono">{studies.length} saved</span>
            </div>
            {studies.length === 0 ? (
              <p className="cf-studio__notice">
                No Counterfactual Studio bundles saved yet. Launch a preset above to generate a
                verified DuckDB/Parquet study bundle.
              </p>
            ) : (
              <div className="cf-studio__study-list">
                {studies.map((item) => (
                  <button
                    key={item.study_id}
                    type="button"
                    className="cf-studio__study-item"
                    aria-current={item.study_id === effectiveStudyId ? "true" : undefined}
                    onClick={() => handleSelectStudy(item.study_id)}
                  >
                    <strong>{item.title}</strong>
                    <span className="cf-studio__mono">
                      {item.study_id} · {item.counts?.seeds || 0} seeds × {item.counts?.arms || 0}{" "}
                      arms
                    </span>
                    <span className="cf-studio__mono">
                      Replay {item.counts?.replay_verified_cells || 0}/
                      {item.counts?.total_cells || 0}
                      {item.r21_calibration?.enabled ? " · R21 Real-US" : ""}
                    </span>
                  </button>
                ))}
              </div>
            )}
          </article>
        </div>

        {/* RIGHT COLUMN: Study Evidence, Fan Chart, Paired Effects, Emergence γ, Proofs */}
        <div className="cf-studio__results">
          {!effectiveStudyId ? (
            <article className="cf-studio__card">
              <h3>Select or launch a Counterfactual Study</h3>
              <p className="cf-studio__notice">
                Results will display DuckDB/Parquet multi-seed fan charts, paired bootstrap
                treatment-effect tables, social coupling-gain (γ) diagnostics, R21 SCF/SUSB
                calibration provenance, and offline SHA-256 replay proof verification.
              </p>
            </article>
          ) : detailQuery.isPending ? (
            <article className="cf-studio__card">
              <p role="status" className="cf-studio__notice">
                Loading study bundle {effectiveStudyId}…
              </p>
            </article>
          ) : detailQuery.isError ? (
            <article className="cf-studio__card">
              <p role="alert" className="cf-studio__notice cf-studio__notice--error">
                {detailQuery.error instanceof Error
                  ? detailQuery.error.message
                  : "Could not load study bundle."}
              </p>
            </article>
          ) : (
            summary &&
            manifest && (
              <>
                <article className="cf-studio__card" aria-label="Study Provenance and Proofs">
                  <div className="cf-studio__card-head">
                    <div>
                      <h3>{summary.study.title}</h3>
                      <span className="cf-studio__mono">
                        Study ID: {summary.study.study_id} · Commitment SHA{" "}
                        {String(manifest.design_commitment_sha256 || "").slice(0, 14)} · Bundle SHA{" "}
                        {String(manifest.bundle_sha256 || "").slice(0, 14)}
                      </span>
                    </div>
                    <div className="cf-studio__actions-row">
                      <button
                        type="button"
                        className="cf-studio__button"
                        disabled={verifying}
                        onClick={() => void handleVerify()}
                      >
                        {verifying ? "Verifying Proofs…" : "Verify Bundle Proofs"}
                      </button>
                      <button
                        type="button"
                        className="cf-studio__button"
                        onClick={() => void handleExportDownload("report.md")}
                      >
                        Export MD
                      </button>
                      <button
                        type="button"
                        className="cf-studio__button"
                        onClick={() => void handleExportDownload("report.csv")}
                      >
                        Export CSV
                      </button>
                      <button
                        type="button"
                        className="cf-studio__button"
                        onClick={() => void handleExportDownload("study-manifest.json")}
                      >
                        Manifest JSON
                      </button>
                    </div>
                  </div>

                  <dl className="cf-studio__stat-strip" aria-label="Study Verification Summary">
                    <div className="cf-studio__stat">
                      <dt>Paired Seeds × Arms</dt>
                      <dd>
                        {manifest.counts.seeds} × {manifest.counts.arms}
                      </dd>
                    </div>
                    <div className="cf-studio__stat">
                      <dt>Offline Replay Exact</dt>
                      <dd>
                        {manifest.counts.replay_verified_cells}/{manifest.counts.total_cells}
                      </dd>
                    </div>
                    <div className="cf-studio__stat">
                      <dt>Ledger Reconciled</dt>
                      <dd>
                        {manifest.counts.reconciled_cells}/{manifest.counts.total_cells}
                      </dd>
                    </div>
                    <div className="cf-studio__stat">
                      <dt>External Spend</dt>
                      <dd>${Number(manifest.execution_boundary?.total_spend_usd || 0).toFixed(2)}</dd>
                    </div>
                  </dl>

                  {verification && (
                    <div
                      role="status"
                      className={`cf-studio__notice ${verification.ok ? "cf-studio__notice--ok" : "cf-studio__notice--error"}`}
                    >
                      {verification.ok
                        ? `Verified OK — ${verification.parquet_tables_checked} Parquet tables matched raw SQLite rollups with zero drift; ${verification.replay_verified_cells}/${verification.total_cells} replay proofs exact.`
                        : `Verification failed: ${(verification.errors || []).join("; ")}`}
                    </div>
                  )}
                  {exportError && (
                    <div role="alert" className="cf-studio__notice cf-studio__notice--error">
                      {exportError}
                    </div>
                  )}
                </article>

                {/* Emergence & Coupling-Gain (γ) Diagnostics */}
                {emergence && (
                  <article
                    className="cf-studio__card"
                    aria-label="Emergence and Coupling Gain Diagnostics"
                  >
                    <div className="cf-studio__card-head">
                      <h3>Emergence & Coupling-Gain (γ) Diagnostics</h3>
                      <span className="cf-studio__mono">
                        Null γ ≈ 0 (uncoupled) · Coupled cascades γ &gt; 0
                      </span>
                    </div>
                    <div className="cf-studio__gamma-grid">
                      {Object.entries(emergence.by_arm || {}).map(([arm, diag]: [string, any]) => {
                        const tone = emergenceVerdictTone(diag?.verdict);
                        return (
                          <div key={arm} className="cf-studio__gamma-card">
                            <div className="cf-studio__arm-top">
                              <strong>{arm}</strong>
                              <span className={`cf-studio__pill cf-studio__pill--${tone}`}>
                                {emergenceVerdictLabel(diag?.verdict)}
                              </span>
                            </div>
                            <div className="cf-studio__gamma-val">
                              γ = {formatStudioNumber(diag?.mean_gamma, { digits: 4, signed: true })}
                            </div>
                            <span className="cf-studio__mono">
                              95% CI: {formatConfidenceInterval(diag?.ci95_bootstrap, { digits: 4 })}
                            </span>
                            <span className="cf-studio__mono">
                              Bank withdrawal γ:{" "}
                              {formatStudioNumber(diag?.mean_bank_withdrawal_gamma, {
                                digits: 4,
                                signed: true,
                              })}{" "}
                              · Branching:{" "}
                              {formatStudioNumber(diag?.mean_cascade_branching_ratio, { digits: 2 })}
                            </span>
                          </div>
                        );
                      })}
                    </div>

                    {Object.entries(emergence.pairwise_vs_baseline || {}).map(
                      ([arm, comp]: [string, any]) => (
                        <div key={arm} className="cf-studio__notice">
                          <strong>
                            Paired Coupling Delta ({arm} vs {emergence.baseline_arm}):
                          </strong>{" "}
                          Δγ ={" "}
                          <code>
                            {formatStudioNumber(comp?.mean_gamma_delta, { digits: 4, signed: true })}
                          </code>{" "}
                          · 95% CI{" "}
                          <code>{formatConfidenceInterval(comp?.ci95_bootstrap, { digits: 4 })}</code>{" "}
                          · permutation p ={" "}
                          <code>{formatStudioNumber(comp?.permutation_p_value, { digits: 4 })}</code>{" "}
                          ({emergenceVerdictLabel(comp?.verdict)})
                        </div>
                      ),
                    )}
                  </article>
                )}

                {/* Multi-Seed DuckDB/Parquet Fan Chart */}
                <article className="cf-studio__card" aria-label="Multi-Seed Trajectory Fan Chart">
                  <div className="cf-studio__card-head">
                    <h3>Multi-Seed Trajectory Fan Chart (Parquet Rollup)</h3>
                    <label style={{ display: "inline-flex", alignItems: "center", gap: "8px" }}>
                      <span className="cf-studio__mono">Metric</span>
                      <select
                        className="cf-studio__select"
                        style={{ width: "auto" }}
                        value={activeMetric}
                        onChange={(e) => setSelectedMetric(e.target.value)}
                        aria-label="Fan chart metric"
                      >
                        {availableMetrics.map((m) => (
                          <option key={m} value={m}>
                            {m}
                          </option>
                        ))}
                      </select>
                    </label>
                  </div>
                  <MultiSeedFanChart
                    metric={activeMetric}
                    fanMap={summary.fan_series?.[activeMetric]}
                  />
                </article>

                {/* Paired Bootstrap Treatment-Effect Table */}
                <article className="cf-studio__card" aria-label="Paired Treatment Effects">
                  <div className="cf-studio__card-head">
                    <h3>Paired Bootstrap Treatment Effects</h3>
                    <span className="cf-studio__mono">Baseline arm: {baselineArm}</span>
                  </div>
                  <div className="cf-studio__table-wrap">
                    <table className="cf-studio__table">
                      <thead>
                        <tr>
                          <th>Metric</th>
                          <th>Arm</th>
                          <th>Mean</th>
                          <th>Paired Δ</th>
                          <th>95% Bootstrap CI</th>
                          <th>Std. Effect</th>
                          <th>Pairs</th>
                          <th>Status</th>
                        </tr>
                      </thead>
                      <tbody>
                        {Object.entries(pairedMetrics).flatMap(([metric, armMap]: [string, any]) =>
                          Object.entries(armMap || {}).map(([arm, stats]: [string, any]) => {
                            const eff = stats?.paired_effect;
                            const isBase = arm === baselineArm;
                            const tone = pairedEffectTone(eff);
                            return (
                              <tr key={`${metric}:${arm}`}>
                                <td>
                                  <code>{metric}</code>
                                </td>
                                <td>{arm}</td>
                                <td>{formatStudioNumber(stats?.mean, { digits: 4 })}</td>
                                <td>
                                  {isBase ? (
                                    "baseline"
                                  ) : (
                                    <span
                                      className={
                                        tone === "pos"
                                          ? "cf-studio__pill cf-studio__pill--pos"
                                          : tone === "neg"
                                            ? "cf-studio__pill cf-studio__pill--neg"
                                            : "cf-studio__mono"
                                      }
                                    >
                                      {formatStudioNumber(eff?.mean_difference, {
                                        digits: 4,
                                        signed: true,
                                      })}
                                    </span>
                                  )}
                                </td>
                                <td>
                                  {isBase
                                    ? "—"
                                    : formatConfidenceInterval(eff?.ci95_bootstrap, { digits: 4 })}
                                </td>
                                <td>
                                  {isBase
                                    ? "—"
                                    : formatStudioNumber(eff?.standardized_effect, {
                                        digits: 3,
                                        signed: true,
                                      })}
                                </td>
                                <td>{isBase ? stats?.n : eff?.n_pairs}</td>
                                <td>{isBase ? "baseline" : eff?.status || "—"}</td>
                              </tr>
                            );
                          }),
                        )}
                      </tbody>
                    </table>
                  </div>
                </article>

                {/* R21 Real-U.S. Calibration Provenance */}
                {r21?.enabled && (
                  <article className="cf-studio__card" aria-label="R21 Real-US Calibration Provenance">
                    <div className="cf-studio__card-head">
                      <h3>R21 Real-U.S. SCF / SUSB Calibration Provenance</h3>
                      <span className="cf-studio__pill cf-studio__pill--pos">
                        {r21.seeds_beating_synthetic}/{r21.seeds_calibrated} seeds beat synthetic
                      </span>
                    </div>
                    <dl className="cf-studio__stat-strip">
                      <div className="cf-studio__stat">
                        <dt>Real-U.S. Composite Dist.</dt>
                        <dd>{formatStudioNumber(r21.mean_real_us_composite, { digits: 4 })}</dd>
                      </div>
                      <div className="cf-studio__stat">
                        <dt>Synthetic Baseline Dist.</dt>
                        <dd>{formatStudioNumber(r21.mean_synthetic_composite, { digits: 4 })}</dd>
                      </div>
                      <div className="cf-studio__stat">
                        <dt>Calibration Gain</dt>
                        <dd>
                          {formatStudioNumber(r21.improvement_pct, { digits: 2, signed: true })}%
                        </dd>
                      </div>
                      <div className="cf-studio__stat">
                        <dt>Households / Firms</dt>
                        <dd>
                          {r21.households_per_seed ?? "—"} / {r21.firms_per_seed ?? "—"}
                        </dd>
                      </div>
                    </dl>
                  </article>
                )}
              </>
            )
          )}
        </div>
      </div>
    </section>
  );
}
