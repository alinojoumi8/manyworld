import { useQuery } from "@tanstack/react-query";
import { Link, useParams } from "react-router";
import { projectionApi } from "../app/api";
import { projectionScopeParams, useObserverViewState } from "../app/observerViewState";
import {
  accessBasisLabel,
  causalReceiptHref,
  formatLedgerTotalsByCurrency,
  receiptStepKindLabel,
  unsealingVaultSummary,
} from "./unsealingVaultModel.js";
import "./unsealing-vault.css";

type UnsealingRecipient = {
  agent_id: number;
  name: string;
  delivery_tick: number;
  read_tick: number | null;
  status: string;
};

type ReceiptStep = {
  kind: string;
  id: number;
  tick: number;
  label: string;
  summary: string;
  relation: string;
  authority: string;
  confidence: number;
  amount_cents?: number;
  currency_code?: string;
};

type UnsealingDossier = {
  id: number;
  thread_id: number;
  sender_agent_id: number;
  sender?: { id: number; name: string; role: string };
  created_tick: number;
  deliver_at_tick: number;
  unsealed_at_tick?: number;
  visibility: string;
  status: string;
  subject: string;
  body_text?: string;
  access_basis: string;
  untrusted_world_data?: boolean;
  recipients: UnsealingRecipient[];
  receipt: {
    root: { kind: string; id: number };
    chain_steps: ReceiptStep[];
    ledger_total_cents: number;
    ledger_totals_by_currency?: Record<string, number>;
    has_causal_chain: boolean;
    node_count: number;
    edge_count: number;
    truncated: boolean;
  };
};

type UnsealingFeedData = {
  total: number;
  published: number;
  private_total: number;
  unsealing_enabled: boolean;
  unseal_lag_ticks: number | null;
  unsealed_total: number;
  sealed_private_total: number;
  next_unseal_tick: number | null;
  items: UnsealingDossier[];
  next_before_id?: number | null;
  truncated: boolean;
};

export function UnsealingVault() {
  const { runId = "run" } = useParams();
  const [observerState] = useObserverViewState();
  const query = useQuery({
    queryKey: ["world-os", runId, observerState.fork, "communications-unsealing", observerState.tick],
    queryFn: ({ signal }) => {
      const params = projectionScopeParams(observerState);
      params.set("limit", "40");
      return projectionApi<UnsealingFeedData>(`/api/v2/communications/unsealing?${params}`, signal);
    },
    retry: false,
    staleTime: 10_000,
    refetchInterval: false,
  });

  const data = query.data?.data;
  const summary = unsealingVaultSummary(data);

  return (
    <section id="unsealing-vault" className="unsealing-vault" aria-label="Unsealing Vault">
      <header className="unsealing-vault__header">
        <div>
          <p className="world-os-kicker">Delayed disclosure · Pure observer projection</p>
          <h3>The Unsealing Vault</h3>
          <p className="unsealing-vault__lead">
            Private citizen backchannels stay sealed during live play and unlock once the configured lag
            has elapsed, paired with their recorded causal receipt chain. Agents inside the world never read unsealed archives.
          </p>
        </div>
        <div className="unsealing-vault__actions">
          {query.data && (
            <span className="unsealing-dossier__provenance">Day {query.data.tick}</span>
          )}
          <button
            type="button"
            className="unsealing-vault__refresh"
            aria-disabled={query.isFetching}
            onClick={() => { if (!query.isFetching) void query.refetch(); }}
          >
            {query.isFetching ? "Refreshing…" : "Refresh vault"}
          </button>
        </div>
      </header>

      {query.isPending && <p role="status" className="unsealing-vault__notice">Inspecting sealed and unsealed communications…</p>}
      {query.isError && <p role="alert" className="world-os-error">{query.error.message}</p>}

      {data && (
        <>
          <dl className="unsealing-vault__strip" aria-label="Unsealing Vault counts">
            <div className="unsealing-vault__metric unsealing-vault__metric--sealed">
              <dt>Sealed in vault</dt>
              <dd>{summary.sealedCount}</dd>
            </div>
            <div className="unsealing-vault__metric unsealing-vault__metric--unsealed">
              <dt>Unsealed dossiers</dt>
              <dd>{summary.unsealedCount}</dd>
            </div>
            <div className="unsealing-vault__metric">
              <dt>Unseal lag</dt>
              <dd>{summary.lagTicks !== null ? `${summary.lagTicks} days` : "Disabled"}</dd>
            </div>
            <div className="unsealing-vault__metric">
              <dt>Next unseal</dt>
              <dd>{summary.nextUnsealTick !== null ? `Day ${summary.nextUnsealTick}` : "—"}</dd>
            </div>
          </dl>

          {!summary.enabled ? (
            <div className="unsealing-vault__notice">
              <strong>Delayed unsealing is off for this run.</strong>{" "}
              Private messages remain strictly sealed to their sender, delivered recipients, and explicit legal disclosures.
              Run <code>runs/flagship-unsealing.yaml</code> or set <code>communications.unseal_lag_ticks</code> to observe delayed unsealing.
            </div>
          ) : data.items.length === 0 ? (
            <div className="unsealing-vault__notice">
              <strong>{summary.countdownText}.</strong>{" "}
              {summary.sealedCount > 0
                ? `${summary.sealedCount} private message${summary.sealedCount === 1 ? " is" : "s are"} currently sealed inside the ${summary.lagTicks}-day lag window. Advance the simulation to watch them unlock with causal receipts.`
                : "No private messages have been sent yet in this run."}
            </div>
          ) : (
            <>
              {data.truncated && (
                <p className="unsealing-vault__notice" role="status">
                  <strong>Bounded view:</strong> Showing the newest {data.items.length} of {summary.unsealedCount} unsealed dossiers.
                </p>
              )}
              <div className="unsealing-vault__list">
                {data.items.map(dossier => {
                  const senderName = dossier.sender?.name || `Agent ${dossier.sender_agent_id}`;
                  const senderRole = dossier.sender?.role || "citizen";
                  const unsealedTick = dossier.unsealed_at_tick ?? (dossier.created_tick + (summary.lagTicks || 0));
                  const recipientNames = dossier.recipients.length
                    ? dossier.recipients.map(r => `${r.name} (delivered Day ${r.delivery_tick}${r.read_tick !== null ? `, read Day ${r.read_tick}` : ""})`).join(", ")
                    : "Recorded delivery";
                  const graphHref = causalReceiptHref(runId, dossier.id, observerState);
                  const ledgerSummary = formatLedgerTotalsByCurrency(
                    dossier.receipt.ledger_totals_by_currency,
                    dossier.receipt.ledger_total_cents,
                  );
                  return (
                    <article key={dossier.id} className="unsealing-dossier">
                      <header className="unsealing-dossier__head">
                        <span className="unsealing-dossier__provenance">
                          MSG #{dossier.id} · Sent Day {dossier.created_tick} → Unsealed Day {unsealedTick}
                        </span>
                        <span className="unsealing-dossier__badge">
                          {accessBasisLabel(dossier.access_basis)}
                        </span>
                      </header>

                      <div className="unsealing-dossier__content">
                        <h4 className="unsealing-dossier__subject">{dossier.subject}</h4>
                        <div className="unsealing-dossier__parties">
                          <span><strong>From:</strong> {senderName} ({senderRole})</span>
                          <span><strong>To:</strong> {recipientNames}</span>
                        </div>

                        <div className="unsealing-dossier__quote">
                          <p className="unsealing-dossier__untrusted">Untrusted simulated communication</p>
                          <p className="unsealing-dossier__body">{dossier.body_text}</p>
                        </div>

                        <div className="unsealing-receipt">
                          <div className="unsealing-receipt__head">
                            <span className="unsealing-receipt__title">
                              Causal receipt · {dossier.receipt.node_count} record{dossier.receipt.node_count === 1 ? "" : "s"} · {dossier.receipt.edge_count} link{dossier.receipt.edge_count === 1 ? "" : "s"}
                            </span>
                            {ledgerSummary && (
                              <span className="unsealing-receipt__ledger">
                                Linked ledger flow: {ledgerSummary}
                              </span>
                            )}
                          </div>

                          <ol className="unsealing-receipt__chain">
                            {dossier.receipt.chain_steps.map(step => (
                              <li key={`${step.kind}:${step.id}`} className="unsealing-receipt__step">
                                <span className={`unsealing-receipt__kind unsealing-receipt__kind--${step.kind}`}>
                                  {receiptStepKindLabel(step.kind)}
                                </span>
                                <span className="unsealing-receipt__summary">{step.summary}</span>
                                <span className="unsealing-receipt__meta">
                                  Day {step.tick} · {step.relation} · {step.authority}
                                </span>
                              </li>
                            ))}
                          </ol>

                          <footer className="unsealing-receipt__foot">
                            <span className="unsealing-dossier__provenance">
                              {dossier.receipt.has_causal_chain
                                ? "Policy-filtered provenance chain (authority shown per link)"
                                : "Delivered record; no downstream causal edges yet"}
                            </span>
                            <Link
                              className="unsealing-receipt__link"
                              to={graphHref}
                              aria-label={`Open causal graph for message #${dossier.id}`}
                            >
                              Open causal graph →
                            </Link>
                          </footer>
                        </div>
                      </div>
                    </article>
                  );
                })}
              </div>
            </>
          )}
        </>
      )}
    </section>
  );
}
