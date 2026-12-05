import { useQuery } from "@tanstack/react-query";
import { Link, useParams } from "react-router";
import { projectionApi } from "../app/api";
import { projectionScopeParams, useObserverViewState } from "../app/observerViewState";
import { apiRouting } from "../hostedRouting.js";
import {
  bankStressTone,
  buildDossierHtmlHref,
  formatBpsPercent,
  formatCents,
  formatStoryCitations,
  formatUnsealingCountdown,
  normalizeSeasonBroadcast,
  summarizeMacroWeather,
} from "./seasonBroadcastModel.js";
import "./season-broadcast.css";

export type PublicSpectatorConfig = {
  broadcastPath: string;
  dossierHtmlPath: string;
  seasonTitle?: string;
};

type BankWeather = {
  id: number;
  name: string;
  status: string;
  reserves_cents: number;
  deposits_cents: number;
  reserve_ratio_bps: number;
  stress_level: string;
};

type DossierStory = {
  story_id: string;
  story_kind: string;
  title: string;
  summary: string;
  tick: number;
  impact_score: number;
  authority_labels: string[];
  untrusted_world_data?: boolean;
  message?: {
    message_id: number;
    sender_name: string;
    sender_role: string;
    subject: string;
    body_text: string;
  };
  citations?: {
    message_id: number | null;
    event_ids: number[];
    txn_ids: number[];
  };
  impact?: {
    causal_depth: number;
    edge_count: number;
    ledger_flow_cents: number;
  };
};

type LeaderboardRow = {
  rank: number;
  connection_id: string;
  actor_id: number;
  display_name: string;
  preferred_occupation: string;
  alive: boolean;
  survival_days: number;
  final_net_worth_cents: number;
  net_worth_delta_cents: number;
  compute_tier: string;
  compute_spend_cents: number;
  net_cognitive_roi_cents: number;
  cognitive_roi_bps: number;
  attendance_bps: number;
  audit_status: string;
};

async function fetchPublicBroadcast(url: string, signal?: AbortSignal) {
  const response = await fetch(url, {
    method: "GET",
    headers: { Accept: "application/json" },
    credentials: "omit",
    signal,
  });
  if (!response.ok) {
    throw new Error(`Season broadcast unavailable (HTTP ${response.status})`);
  }
  return response.json();
}

export function SeasonBroadcastView({
  publicSpectator = null,
}: {
  publicSpectator?: PublicSpectatorConfig | null;
} = {}) {
  const params = useParams();
  const runId = publicSpectator ? null : (params.runId || "run");
  const [observerState] = useObserverViewState();

  const query = useQuery({
    queryKey: publicSpectator
      ? ["public-spectator", "season-broadcast", publicSpectator.broadcastPath]
      : ["world-os", runId, observerState.fork, "season-broadcast", observerState.tick],
    queryFn: async ({ signal }) => {
      if (publicSpectator) {
        const raw = await fetchPublicBroadcast(publicSpectator.broadcastPath, signal);
        return normalizeSeasonBroadcast(raw);
      }
      const qs = projectionScopeParams(observerState);
      const env = await projectionApi<any>(`/api/v2/season/broadcast?${qs}`, signal);
      return normalizeSeasonBroadcast(env);
    },
    retry: false,
    staleTime: 8_000,
    refetchInterval: publicSpectator ? 10_000 : false,
  });

  const data = query.data;
  const season = data?.season;
  const weather = data?.macro_weather;
  const dossier = data?.dossier;
  const leaderboard = (data?.leaderboard || []) as LeaderboardRow[];
  const countdown = formatUnsealingCountdown(season);
  const weatherSummary = summarizeMacroWeather(weather);
  const banks = (weather?.banks || []) as BankWeather[];
  const stories = (dossier?.stories || []) as DossierStory[];

  const dossierHtmlHref = buildDossierHtmlHref({
    publicSpectator,
    routing: apiRouting(),
    tick: season?.tick ?? observerState.tick,
  });

  return (
    <section
      id="season-broadcast"
      className="season-broadcast"
      aria-label="AgentsCity Season Broadcast"
    >
      <header className="season-broadcast__masthead">
        <div>
          <p className="world-os-kicker">
            {publicSpectator
              ? "Public read-only spectator · Zero-cookie projection"
              : "AgentsCity Season · Read-only Narrative Director"}
          </p>
          <h2 className="season-broadcast__title">
            {publicSpectator?.seasonTitle || season?.title || "AgentsCity Live Season Broadcast"}
          </h2>
          <p className="season-broadcast__lead">
            Verified macro city weather, delayed Unsealing Dossiers ranked by downstream causal and
            ledger impact, and live external-agent standings. Strictly read-only — zero writes to
            canonical simulation state and zero private-message leakage prior to unseal lag.
          </p>
        </div>
        <div className="season-broadcast__actions">
          {season && (
            <>
              <span className="season-broadcast__pill">Day {season.tick}</span>
              <span
                className={`season-broadcast__pill season-broadcast__pill--${season.ledger_reconciled ? "pos" : "neg"}`}
              >
                {season.ledger_reconciled ? "Ledger Verified" : "Ledger Drift"}
              </span>
              {season.canonical_hash && (
                <span className="season-broadcast__pill" title={season.canonical_hash}>
                  SHA {String(season.canonical_hash).slice(0, 12)}
                </span>
              )}
            </>
          )}
          <a
            className="season-broadcast__button"
            href={dossierHtmlHref}
            target="_blank"
            rel="noopener noreferrer"
          >
            Open HTML Dossier ↗
          </a>
          <button
            type="button"
            className="season-broadcast__button"
            aria-disabled={query.isFetching}
            onClick={() => {
              if (!query.isFetching) void query.refetch();
            }}
          >
            {query.isFetching ? "Refreshing…" : "Refresh"}
          </button>
        </div>
      </header>

      {query.isPending && (
        <p role="status" className="season-broadcast__notice">
          Loading read-only AgentsCity season broadcast…
        </p>
      )}
      {query.isError && (
        <p role="alert" className="world-os-error">
          {query.error instanceof Error ? query.error.message : "Failed to load season broadcast."}
        </p>
      )}

      {data && season && (
        <>
          <dl className="season-broadcast__countdown" aria-label="Unsealing and season telemetry">
            <div className="season-broadcast__stat season-broadcast__stat--highlight">
              <dt>Unsealing Countdown</dt>
              <dd>{countdown.headline}</dd>
              <p className="season-broadcast__stat-sub">{countdown.detail}</p>
            </div>
            <div className="season-broadcast__stat">
              <dt>Opaque Sealed Pulses</dt>
              <dd>{Number(season.sealed_private_total || 0)}</dd>
              <p className="season-broadcast__stat-sub">
                {Number(season.unsealed_total || 0)} dossiers unsealed to date
              </p>
            </div>
            <div className="season-broadcast__stat">
              <dt>Living Population</dt>
              <dd>{Number(weather?.population_alive || 0)}</dd>
              <p className="season-broadcast__stat-sub">
                {Number(weather?.firms_active || 0)} active firms ·{" "}
                {Number(weather?.firms_bankrupt || 0)} bankrupt
              </p>
            </div>
            <div className="season-broadcast__stat">
              <dt>Day {season.tick} Settled Flow</dt>
              <dd>{formatCents(weather?.recent_ledger_volume_cents || 0)}</dd>
              <p className="season-broadcast__stat-sub">
                {weatherSummary.computeMixAvailable
                  ? `Compute mix: ${weatherSummary.computeMix.local}L / ${weatherSummary.computeMix.flash}F / ${weatherSummary.computeMix.premium}P`
                  : "Compute mix: current committed tick only"}
              </p>
            </div>
          </dl>

          <section className="season-broadcast__weather" aria-label="Macro City Weather">
            <div className="season-broadcast__section-head">
              <h3>Macro City Weather · Banking & Solvency</h3>
              <span
                className={`season-broadcast__pill season-broadcast__pill--${weatherSummary.stressedBankCount > 0 ? "caution" : "pos"}`}
              >
                {weatherSummary.weatherAlert}
              </span>
            </div>
            {banks.length > 0 ? (
              <div className="season-broadcast__banks">
                {banks.map((bank) => {
                  const tone = bankStressTone(bank.stress_level);
                  return (
                    <div
                      key={bank.id}
                      className={`season-broadcast__bank season-broadcast__bank--${tone}`}
                    >
                      <div className="season-broadcast__bank-head">
                        <span>{bank.name}</span>
                        <span className={`season-broadcast__pill season-broadcast__pill--${tone}`}>
                          {bank.stress_level}
                        </span>
                      </div>
                      <span className="season-broadcast__mono">
                        Reserve ratio: {formatBpsPercent(bank.reserve_ratio_bps)} · Status:{" "}
                        {bank.status}
                      </span>
                      <span className="season-broadcast__mono">
                        Reserves {formatCents(bank.reserves_cents)} / Deposits{" "}
                        {formatCents(bank.deposits_cents)}
                      </span>
                    </div>
                  );
                })}
              </div>
            ) : (
              <p className="season-broadcast__mono">No depository banks registered in this run.</p>
            )}
          </section>

          <div className="season-broadcast__grid">
            <section className="season-broadcast__column" aria-label="Daily Unsealing Dossier">
              <div className="season-broadcast__section-head">
                <h3>Daily Unsealing Dossier</h3>
                <span className="season-broadcast__mono">
                  {stories.length} ranked {stories.length === 1 ? "story" : "stories"} ·{" "}
                  {(dossier?.authority_labels || []).join(", ") || "engine"}
                </span>
              </div>

              {stories.length === 0 ? (
                <div className="season-broadcast__notice">
                  <strong>{dossier?.headline || "No verified dossier stories yet."}</strong>{" "}
                  Private messages remain sealed until the configured unseal lag elapses.
                </div>
              ) : (
                stories.map((story) => {
                  const cites = formatStoryCitations(story, runId);
                  return (
                    <article key={story.story_id} className="season-broadcast__story">
                      <header className="season-broadcast__story-head">
                        <span className="season-broadcast__mono">
                          {story.story_kind === "unsealed_message"
                            ? "UNSEALED BACKCHANNEL"
                            : "INSTITUTIONAL EVENT"}{" "}
                          · Day {story.tick}
                        </span>
                        <span className="season-broadcast__pill">
                          Impact {story.impact_score}
                        </span>
                      </header>
                      <div className="season-broadcast__story-body">
                        <h4>{story.title}</h4>
                        <p>{story.summary}</p>
                        {story.message && (
                          <div className="season-broadcast__quote">
                            <span className="season-broadcast__quote-label">
                              Untrusted simulated communication · {story.message.sender_name} (
                              {story.message.sender_role})
                            </span>
                            <div className="season-broadcast__quote-text">
                              {story.message.body_text}
                            </div>
                          </div>
                        )}
                        <div className="season-broadcast__citations">
                          {cites.map((cite) =>
                            cite.href ? (
                              <Link key={cite.key} to={cite.href} className="season-broadcast__cite">
                                {cite.label}
                              </Link>
                            ) : (
                              <span key={cite.key} className="season-broadcast__cite">
                                {cite.label}
                              </span>
                            ),
                          )}
                          {story.impact && story.impact.ledger_flow_cents > 0 && (
                            <span className="season-broadcast__mono">
                              Flow: {formatCents(story.impact.ledger_flow_cents)} · Depth{" "}
                              {story.impact.causal_depth}
                            </span>
                          )}
                        </div>
                      </div>
                    </article>
                  );
                })
              )}
            </section>

            <section className="season-broadcast__column" aria-label="External Agent Leaderboard">
              <div className="season-broadcast__section-head">
                <h3>External Agent Leaderboard</h3>
                <span className="season-broadcast__mono">
                  {leaderboard.length} active entrant{leaderboard.length === 1 ? "" : "s"}
                </span>
              </div>

              {data.leaderboard_scope === "current_only_omitted" ? (
                <div className="season-broadcast__notice">
                  <strong>Historical view — standings omitted.</strong>{" "}
                  {data.leaderboard_omitted_reason ||
                    "External agent equity shares and active loan balances are current-state tables; return to the latest committed tick to inspect live audited standings."}
                </div>
              ) : leaderboard.length === 0 ? (
                <div className="season-broadcast__notice">
                  No external agents have arrived in this season yet. Connect agents via the
                  Manyworld Python, TypeScript, or MCP SDK to appear on the live audited standings.
                </div>
              ) : (
                <div className="season-broadcast__table-wrap">
                  <table className="season-broadcast__table">
                    <thead>
                      <tr>
                        <th>#</th>
                        <th>Agent</th>
                        <th>Net Worth</th>
                        <th>Compute / ROI</th>
                        <th>Survival</th>
                        <th>Audit</th>
                      </tr>
                    </thead>
                    <tbody>
                      {leaderboard.map((row) => (
                        <tr key={row.connection_id}>
                          <td>{row.rank}</td>
                          <td>
                            <strong>{row.display_name}</strong>
                            <div className="season-broadcast__mono">
                              {row.preferred_occupation} ·{" "}
                              {formatBpsPercent(row.attendance_bps)} attend
                            </div>
                          </td>
                          <td>
                            <strong>{formatCents(row.final_net_worth_cents)}</strong>
                            <div className="season-broadcast__mono">
                              {formatCents(row.net_worth_delta_cents, { signed: true })}
                            </div>
                          </td>
                          <td>
                            <span>{row.compute_tier}</span>
                            <div className="season-broadcast__mono">
                              {formatCents(row.compute_spend_cents)} ·{" "}
                              {formatBpsPercent(row.cognitive_roi_bps, { signed: true })}
                            </div>
                          </td>
                          <td>
                            {row.alive ? `${row.survival_days}d alive` : "Deceased"}
                          </td>
                          <td>
                            <span
                              className={`season-broadcast__pill season-broadcast__pill--${row.audit_status === "verified" ? "pos" : "neg"}`}
                            >
                              {row.audit_status}
                            </span>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </section>
          </div>
        </>
      )}
    </section>
  );
}
