import { Link, useSearchParams } from "react-router";
import {
  formatRuleBounds,
  formatRuleValue,
  normalizePoliticsLawWorkspace,
} from "./politicsLawWorkspaceModel.js";
import { organizationWorkspaceUrl, workspaceUrl } from "./workspaceRouteState.js";
import {
  WorkspaceHeader,
  WorkspaceState,
  WorkspaceTable,
  useWorkspaceProjection,
} from "./workspaceShared";

type EvidenceRow = { id: number; [key: string]: unknown };
type RuleRevisionMarker = {
  id: string;
  tick: number;
  kind: "enacted" | "effective" | string;
  pack_name: string;
  rule_key: string;
  revision_key: string;
  bill_id?: number | null;
  effective_lag_ticks: number;
  effective_tick: number;
  summary: string;
  causal_event_id?: number | null;
  revision_sha256?: string;
};
type GovernableParameterRow = {
  id?: number;
  rule_key: string;
  pack_name: string;
  value_type: string;
  default_value: unknown;
  min_value?: number | null;
  max_value?: number | null;
  max_step_delta?: number | null;
  min_effective_lag_ticks: number;
  conservation_safe: boolean;
  conservation_invariant: string;
  unit?: string;
  description?: string;
};
type PoliticsLawProjection = {
  politics?: { enabled?: boolean; institutional_actions_enabled?: boolean };
  legal?: { enabled?: boolean };
  constitutional_sandbox_enabled?: boolean;
  bills?: EvidenceRow[]; bill_versions?: EvidenceRow[]; votes?: EvidenceRow[];
  rules?: EvidenceRow[]; rule_revisions?: EvidenceRow[];
  rule_revision_markers?: RuleRevisionMarker[];
  governable_parameters?: GovernableParameterRow[];
  lobbying?: EvidenceRow[]; contracts?: EvidenceRow[];
  obligations?: EvidenceRow[]; matters?: EvidenceRow[]; mergers?: EvidenceRow[];
  merger_reviews?: EvidenceRow[];
};
type View = "legislation" | "constitutional" | "lobbying" | "legal" | "mergers";
type ReliefRow = EvidenceRow & { visibility: string; award: EvidenceRow | null; estate_reserve: EvidenceRow | null };

function text(value: unknown, fallback = "—") {
  return value === null || value === undefined || value === "" ? fallback : String(value).replaceAll("_", " ");
}

function tick(value: unknown) {
  return Number.isFinite(value) ? `Tick ${value}` : "—";
}

function amount(cents: unknown, currency: unknown) {
  return Number.isFinite(cents) ? `${(Number(cents) / 100).toFixed(2)} ${text(currency, "currency not exposed")}` : "—";
}

function shortSha(value: unknown) {
  const s = typeof value === "string" ? value.trim() : "";
  return s ? s.slice(0, 10) : "—";
}

export function PoliticsLawWorkspace() {
  const projection = useWorkspaceProjection<PoliticsLawProjection>("workspace.politics-law", "/api/v2/workspaces/politics-law");
  const [searchParams, setSearchParams] = useSearchParams();
  const model = normalizePoliticsLawWorkspace(projection.data || {});
  const requested = searchParams.get("view");
  const fallback: View = model.configuration.politicsEnabled
    ? "legislation"
    : model.constitutionalSandboxEnabled
      ? "constitutional"
      : model.configuration.legalEnabled
        ? "legal"
        : "legislation";
  const view: View = ["legislation", "constitutional", "lobbying", "legal", "mergers"].includes(String(requested))
    ? requested as View
    : fallback;
  const choose = (nextView: View) => {
    setSearchParams(current => {
      const next = new URLSearchParams(current);
      if (nextView === fallback) next.delete("view");
      else next.set("view", nextView);
      return next;
    });
  };
  const organizationUrl = (id: unknown) => organizationWorkspaceUrl(
    projection.runId, "firm", id, projection.observerState,
  );
  const eventInvestigationUrl = (eventId: unknown) => (
    Number.isFinite(Number(eventId)) && Number(eventId) > 0
      ? workspaceUrl(projection.runId, "investigations", projection.observerState, { event: Number(eventId) })
      : null
  );

  const markers = model.ruleRevisionMarkers as RuleRevisionMarker[];
  const registryRows = (model.governableParameters as GovernableParameterRow[]).map((param, idx) => ({
    ...param,
    id: idx + 1,
  }));

  const timelineSection = (
    <section
      className="world-os-workspace-card world-os-constitutional-timeline"
      aria-label="Rule revision timeline markers"
    >
      <header>
        <div>
          <p className="world-os-kicker">Constitutional Sandbox</p>
          <h3>Rule revision timeline</h3>
        </div>
        <span className="world-os-pack-pill">
          {markers.length} {markers.length === 1 ? "marker" : "markers"}
        </span>
      </header>
      {markers.length === 0 ? (
        <p className="world-os-timeline-empty">
          No constitutional rule revisions have been enacted at this tick. Enacted bills and
          bounded regime shifts appear here with their exact effective lag and causal trace.
        </p>
      ) : (
        <ol className="world-os-timeline-track">
          {markers.map(marker => {
            const traceHref = eventInvestigationUrl(marker.causal_event_id);
            const isEffective = marker.kind === "effective";
            return (
              <li
                key={marker.id}
                className="world-os-timeline-marker"
                data-kind={isEffective ? "effective" : "enacted"}
              >
                <div className="world-os-timeline-marker-head">
                  <span className="world-os-timeline-tick">{tick(marker.tick)}</span>
                  <span className="world-os-timeline-kind">
                    {isEffective ? "Regime active" : "Enacted"}
                  </span>
                  <span className="world-os-pack-pill">{text(marker.pack_name)}</span>
                </div>
                <p className="world-os-timeline-summary">{marker.summary}</p>
                <div className="world-os-timeline-meta">
                  <span>
                    +{marker.effective_lag_ticks}t lag · Effective {tick(marker.effective_tick)}
                  </span>
                  <code className="world-os-sha-code">sha256:{shortSha(marker.revision_sha256)}</code>
                  {traceHref && (
                    <Link to={traceHref} className="world-os-timeline-trace">
                      Trace causal chain ↗
                    </Link>
                  )}
                </div>
              </li>
            );
          })}
        </ol>
      )}
    </section>
  );

  return <section className="world-os-politics-law-workspace">
    <WorkspaceHeader title="Politics & Law" kicker="Institutional record spine"
      sourceLabel="Politics and law committed projection" envelope={projection.envelope} />
    <WorkspaceState loading={projection.loading} error={projection.error}>
      <dl className="world-os-summary-strip" aria-label="Politics and law summary">
        <div><dt>Bills</dt><dd>{model.bills.length}</dd></div>
        <div><dt>Rules</dt><dd>{model.rules.length}</dd></div>
        <div><dt>Rule revisions</dt><dd>{model.ruleRevisions.length}</dd></div>
        <div><dt>Contracts</dt><dd>{model.contracts.length}</dd></div>
        <div><dt>Legal matters</dt><dd>{model.matters.length}</dd></div>
        <div><dt>Mergers</dt><dd>{model.mergers.length}</dd></div>
      </dl>
      <div className="world-os-institution-state">
        {!model.configuration.politicsEnabled && !model.constitutionalSandboxEnabled && (
          <p className="world-os-disabled-callout">Politics is configured disabled; retained political rows are not shown.</p>
        )}
        {model.configuration.politicsEnabled && !model.configuration.institutionalActionsEnabled && (
          <p className="world-os-disabled-callout">Institutional political actions are configured disabled.</p>
        )}
        {!model.configuration.legalEnabled && (
          <p className="world-os-disabled-callout">Legal systems are configured disabled; retained legal rows are not shown.</p>
        )}
      </div>
      <div className="world-os-view-switch world-os-politics-tabs" role="group" aria-label="Institutional evidence view">
        {(["legislation", "constitutional", "lobbying", "legal", "mergers"] as View[]).map(item => (
          <button
            type="button"
            key={item}
            aria-pressed={view === item}
            onClick={() => choose(item)}
          >
            {item === "mergers"
              ? "M&A"
              : item === "constitutional"
                ? `Constitutional${model.ruleRevisions.length ? ` (${model.ruleRevisions.length})` : ""}`
                : text(item)}
          </button>
        ))}
      </div>

      {view === "legislation" && <div className="world-os-politics-stack">
        {markers.length > 0 && timelineSection}
        <article className="world-os-workspace-card"><header><div><p className="world-os-kicker">Legislative lifecycle</p><h3>Bills</h3></div></header>
          <WorkspaceTable caption="Bills" rows={model.bills as EvidenceRow[]} empty={model.configuration.politicsEnabled ? "No bills are committed at this tick." : "Politics is disabled for this run."} columns={[
            { key: "title", label: "Bill", render: row => text(row.title, `Bill ${row.id}`) },
            { key: "chamber", label: "Origin", render: row => text(row.origin_chamber) },
            { key: "version", label: "Version", render: row => text(row.current_version) },
            { key: "status", label: "Status", render: row => text(row.status) },
            { key: "tick", label: "Introduced", render: row => tick(row.introduced_tick) },
          ]} />
        </article>
        <div className="world-os-politics-grid">
          <article className="world-os-workspace-card"><header><div><p className="world-os-kicker">Recorded choices</p><h3>Votes</h3></div></header>
            <WorkspaceTable caption="Legislative votes" rows={model.votes as EvidenceRow[]} empty="No votes are committed at this tick." columns={[
              { key: "tick", label: "Tick", render: row => text(row.tick) }, { key: "bill", label: "Bill", render: row => text(row.bill_id) },
              { key: "stage", label: "Stage", render: row => text(row.stage) }, { key: "vote", label: "Vote", render: row => text(row.vote) },
            ]} />
          </article>
          <article className="world-os-workspace-card"><header><div><p className="world-os-kicker">Effective policy</p><h3>Rules</h3></div></header>
            <WorkspaceTable caption="Policy rules" rows={model.rules as EvidenceRow[]} empty="No rules are enacted at this tick." columns={[
              { key: "rule", label: "Rule", render: row => text(row.rule_key) }, { key: "status", label: "Status", render: row => text(row.status) },
              { key: "enacted", label: "Enacted", render: row => tick(row.enacted_tick) }, { key: "effective", label: "Effective", render: row => tick(row.effective_tick) },
            ]} />
          </article>
        </div>
      </div>}

      {view === "constitutional" && <div className="world-os-politics-stack">
        {timelineSection}
        <article className="world-os-workspace-card">
          <header>
            <div>
              <p className="world-os-kicker">Immutable provenance ledger</p>
              <h3>Constitutional rule revisions</h3>
            </div>
          </header>
          <WorkspaceTable
            caption="Constitutional rule revisions"
            rows={model.ruleRevisions as EvidenceRow[]}
            empty="No constitutional rule revisions are enacted at this tick."
            columns={[
              {
                key: "revision",
                label: "Revision",
                render: row => (
                  <span className="world-os-revision-cell" title={String(row.revision_key ?? `rev-${row.id}`)}>
                    <code>#{String(row.id)}</code>
                    <code className="world-os-sha-code">{shortSha(row.revision_sha256)}</code>
                  </span>
                ),
              },
              { key: "pack", label: "Domain Pack", render: row => <span className="world-os-pack-pill">{text(row.pack_name)}</span> },
              { key: "rule", label: "Parameter", render: row => <code>{String(row.rule_key ?? "—")}</code> },
              {
                key: "shift",
                label: "Shift",
                render: row => `${formatRuleValue(row.previous_value)} → ${formatRuleValue(row.new_value)}`,
              },
              {
                key: "lag",
                label: "Enacted / Effective",
                render: row => `${tick(row.enacted_tick)} (+${row.effective_lag_ticks ?? "?"}t) → ${tick(row.effective_tick)}`,
              },
              { key: "status", label: "Status", render: row => text(row.status) },
              {
                key: "guardrails",
                label: "Guardrails",
                render: row => (row.conservation_checked && row.bounds_checked ? "Bounds & zero-sum OK" : "Pending"),
              },
              {
                key: "provenance",
                label: "Causal provenance",
                render: row => {
                  const targetEvent = row.applied_event_id ?? row.enacted_event_id ?? row.vote_event_id ?? row.introduced_event_id;
                  const href = eventInvestigationUrl(targetEvent);
                  const unsealedIds = Array.isArray(row.lobbying_message_ids) ? row.lobbying_message_ids : [];
                  const sealedCount = Number(row.sealed_lobbying_count ?? 0);
                  return (
                    <span className="world-os-provenance-links">
                      {href ? <Link to={href}>Event #{String(targetEvent)} ↗</Link> : <span>—</span>}
                      {unsealedIds.length > 0 && (
                        <span className="world-os-pack-pill">{unsealedIds.length} unsealed DM</span>
                      )}
                      {sealedCount > 0 && (
                        <span className="world-os-pack-pill">{sealedCount} sealed DM</span>
                      )}
                    </span>
                  );
                },
              },
            ]}
          />
        </article>
        <article className="world-os-workspace-card">
          <header>
            <div>
              <p className="world-os-kicker">Declarative fail-closed guardrails</p>
              <h3>Governable parameter registry</h3>
            </div>
            <span className="world-os-pack-pill">{registryRows.length} parameters</span>
          </header>
          <WorkspaceTable
            caption="Governable parameter registry"
            rows={registryRows as unknown as EvidenceRow[]}
            empty="Governable parameter registry metadata is unavailable for this run."
            columns={[
              { key: "pack", label: "Domain Pack", render: row => <span className="world-os-pack-pill">{text(row.pack_name)}</span> },
              { key: "key", label: "Rule key", render: row => <code>{String(row.rule_key ?? "—")}</code> },
              { key: "type", label: "Type", render: row => String(row.value_type ?? "—") },
              { key: "default", label: "Default", render: row => formatRuleValue(row.default_value) },
              { key: "bounds", label: "Constitutional bounds", render: row => formatRuleBounds(row) },
              { key: "lag", label: "Min lag", render: row => `+${row.min_effective_lag_ticks ?? 1}t` },
              {
                key: "invariant",
                label: "Conservation invariant",
                render: row => <span className="world-os-invariant-text">{String(row.conservation_invariant ?? "—")}</span>,
              },
            ]}
          />
        </article>
      </div>}

      {view === "lobbying" && <article className="world-os-workspace-card">
        <header><div><p className="world-os-kicker">Influence disclosures</p><h3>Lobbying</h3></div></header>
        <WorkspaceTable caption="Lobbying records" rows={model.lobbying as unknown as EvidenceRow[]} empty={model.configuration.politicsEnabled ? "No lobbying is committed at this tick." : "Politics is disabled for this run."} columns={[
          { key: "tick", label: "Tick", render: row => text(row.tick) }, { key: "bill", label: "Bill", render: row => text(row.bill_id) },
          { key: "sponsor", label: "Sponsor", render: row => `${text(row.sponsor_type)} ${text(row.sponsor_id)}` },
          { key: "position", label: "Position", render: row => text(row.position) },
          { key: "amount", label: "Amount (cents)", render: row => Number.isFinite(row.amount_cents) ? `${row.amount_cents} cents` : "—" },
          { key: "disclosure", label: "Disclosure", render: row => text(row.disclosure_state) },
        ]} />
      </article>}

      {view === "legal" && <div className="world-os-politics-stack">
        <article className="world-os-workspace-card"><header><div><p className="world-os-kicker">Public agreements</p><h3>Contracts</h3></div></header>
          <WorkspaceTable caption="Contracts" rows={model.contracts as EvidenceRow[]} empty={model.configuration.legalEnabled ? "No contracts are offered at this tick." : "Legal systems are disabled for this run."} columns={[
            { key: "title", label: "Contract", render: row => text(row.title, `Contract ${row.id}`) }, { key: "type", label: "Type", render: row => text(row.contract_type) },
            { key: "jurisdiction", label: "Jurisdiction", render: row => text(row.jurisdiction) }, { key: "status", label: "Status", render: row => text(row.status) },
          ]} />
        </article>
        <div className="world-os-politics-grid">
          <article className="world-os-workspace-card"><header><div><p className="world-os-kicker">Duties</p><h3>Obligations</h3></div></header>
            <WorkspaceTable caption="Obligations" rows={model.obligations as EvidenceRow[]} empty="No obligations are present at this tick." columns={[
              { key: "contract", label: "Contract", render: row => text(row.contract_id) }, { key: "type", label: "Type", render: row => text(row.obligation_type) },
              { key: "due", label: "Due", render: row => tick(row.due_tick) }, { key: "amount", label: "Amount", render: row => amount(row.amount_cents, row.currency_code) },
              { key: "status", label: "Status", render: row => text(row.status) },
            ]} />
          </article>
          <article className="world-os-workspace-card"><header><div><p className="world-os-kicker">Cases</p><h3>Legal matters</h3></div></header>
            <WorkspaceTable caption="Legal matters" rows={model.matters as EvidenceRow[]} empty="No matters are filed at this tick." columns={[
              { key: "type", label: "Matter", render: row => text(row.matter_type) }, { key: "claim", label: "Claim", render: row => text(row.claim_type) },
              { key: "venue", label: "Venue", render: row => text(row.venue) }, { key: "status", label: "Status", render: row => text(row.status) },
              { key: "filed", label: "Filed", render: row => tick(row.filed_tick) },
            ]} />
          </article>
        </div>
      </div>}

      {view === "legal" && <section className="world-os-workspace-card world-os-legal-money" aria-label="Payments and estate reserves">
        <header><div><p className="world-os-kicker">Cash at the selected day</p><h3>Payments and estate reserves</h3></div></header>
        <p>Earlier payments count toward the award. Tax and net cash describe collections on the award. Cash held for a dispute remains in the estate until a recorded decision or settlement.</p>
        {!model.monetaryRelief.length && <p>No public monetary settlement records are available at this tick.</p>}
        {(model.monetaryRelief as ReliefRow[]).map(row => <article className="world-os-legal-money-record" key={row.id} aria-label={`Matter ${row.id} financial details`}>
          <h4>Matter {row.id}</h4>
          {row.visibility === "withheld" ? <p>Financial details withheld</p> : <dl>
            <div><dt>Award{row.award?.payment_basis === "gross_wages" ? " (gross)" : ""}</dt><dd>{row.award ? amount(row.award.awarded_cents, row.award.currency_code) : "Awaiting decision"}</dd></div>
            <div><dt>Earlier payments{row.award?.payment_basis === "gross_wages" ? " (gross)" : ""}</dt><dd>{amount(row.award?.credited_cents, row.award?.currency_code)}</dd></div>
            <div><dt>{row.award?.payment_basis === "gross_wages" ? "Paid on award (gross)" : "Collected on award"}</dt><dd>{amount(row.award?.paid_cents, row.award?.currency_code)}</dd></div>
            <div><dt>Still unpaid{row.award?.payment_basis === "gross_wages" ? " (gross)" : ""}</dt><dd>{amount(row.award?.outstanding_cents, row.award?.currency_code)}</dd></div>
            {row.award?.payment_basis === "gross_wages" && <>
              <div><dt>Tax withheld</dt><dd>{amount(row.award.tax_cents, row.award.currency_code)}</dd></div>
              <div><dt>Net received</dt><dd>{amount(row.award.net_received_cents, row.award.currency_code)}</dd></div>
            </>}
            {Number(row.award?.written_off_cents ?? 0) > 0 && <div><dt>Written off</dt><dd>{amount(row.award?.written_off_cents, row.award?.currency_code)}</dd></div>}
            {Number(row.award?.credited_loss_cents ?? 0) > 0 && <div><dt>Previously discharged</dt><dd>{amount(row.award?.credited_loss_cents, row.award?.currency_code)}</dd></div>}
            <div><dt>Disputed cash held</dt><dd>{row.estate_reserve ? `${amount(row.estate_reserve.held_cents, row.estate_reserve.currency_code)} · ${text(row.estate_reserve.status)}` : "—"}</dd></div>
          </dl>}
        </article>)}
      </section>}

      {view === "mergers" && <div className="world-os-politics-grid">
        <article className="world-os-workspace-card"><header><div><p className="world-os-kicker">Transactions</p><h3>Mergers & acquisitions</h3></div></header>
          <WorkspaceTable caption="Mergers" rows={model.mergers as EvidenceRow[]} empty={model.configuration.legalEnabled ? "No mergers are proposed at this tick." : "Legal systems are disabled for this run."} columns={[
            { key: "acquirer", label: "Acquirer", render: row => { const href = organizationUrl(row.acquirer_firm_id); return href ? <Link to={href}>Organization {text(row.acquirer_firm_id)}</Link> : "—"; } },
            { key: "target", label: "Target", render: row => { const href = organizationUrl(row.target_firm_id); return href ? <Link to={href}>Organization {text(row.target_firm_id)}</Link> : "—"; } },
            { key: "price", label: "Consideration", render: row => amount(row.price_cents, row.currency_code) },
            { key: "status", label: "Status", render: row => text(row.status) }, { key: "tick", label: "Proposed", render: row => tick(row.proposed_tick) },
          ]} />
        </article>
        <article className="world-os-workspace-card"><header><div><p className="world-os-kicker">Competition review</p><h3>M&A reviews</h3></div></header>
          <WorkspaceTable caption="Merger reviews" rows={model.mergerReviews as EvidenceRow[]} empty="No competition reviews are committed at this tick." columns={[
            { key: "tick", label: "Tick", render: row => text(row.tick) }, { key: "merger", label: "Merger", render: row => text(row.merger_id) },
            { key: "pre", label: "Pre HHI", render: row => text(row.pre_hhi) }, { key: "post", label: "Post HHI", render: row => text(row.post_hhi) },
            { key: "outcome", label: "Outcome", render: row => text(row.outcome) },
          ]} />
        </article>
      </div>}
    </WorkspaceState>
  </section>;
}
