const FIELDS = {
  bills: ["id", "bill_key", "title", "origin_chamber", "committee_id", "introduced_tick", "executive_action_tick", "effective_tick", "status", "current_version"],
  billVersions: ["id", "bill_id", "version", "tick", "summary"],
  votes: ["id", "bill_id", "version", "legislator_id", "stage", "vote", "tick"],
  rules: ["id", "bill_id", "rule_key", "value", "enacted_tick", "effective_tick", "status"],
  ruleRevisions: [
    "id", "revision_key", "pack_name", "rule_key", "bill_id", "policy_rule_id",
    "previous_value", "new_value", "enacted_tick", "effective_lag_ticks",
    "effective_tick", "applied_tick", "status", "conservation_checked",
    "bounds_checked", "enacting_action_type", "introduced_event_id",
    "vote_event_id", "enacted_event_id", "applied_event_id",
    "lobbying_message_ids", "sealed_lobbying_count", "revision_sha256",
  ],
  ruleRevisionMarkers: [
    "id", "tick", "kind", "pack_name", "rule_key", "revision_key", "bill_id",
    "effective_lag_ticks", "effective_tick", "summary", "causal_event_id",
    "revision_sha256",
  ],
  governableParameters: [
    "rule_key", "pack_name", "value_type", "default_value", "min_value",
    "max_value", "max_step_delta", "min_effective_lag_ticks",
    "conservation_safe", "conservation_invariant", "unit", "description",
  ],
  lobbying: ["id", "tick", "sponsor_type", "sponsor_id", "bill_id", "activity_type", "position", "amount_cents", "disclosure_tick", "disclosed"],
  contracts: ["id", "contract_type", "title", "jurisdiction", "ruleset_key", "offered_tick", "executed_tick", "expiry_tick", "terminated_tick", "status"],
  obligations: ["id", "contract_id", "obligation_type", "due_tick", "grace_ticks", "amount_cents", "currency_code", "performed_tick", "breached_tick", "status"],
  matters: ["id", "matter_type", "venue", "contract_id", "claim_type", "filed_tick", "response_due_tick", "resolved_tick", "status"],
  awards: ["id", "tick", "basis", "currency_code", "awarded_cents", "credited_cents", "credited_loss_cents", "paid_cents", "outstanding_cents", "payment_count", "last_paid_tick", "payment_basis", "tax_cents", "net_received_cents", "written_off_cents"],
  reserves: ["id", "registered_tick", "currency_code", "requested_cents", "reserve_limit_cents", "funded_cents", "held_cents", "released_cents", "resolved_tick", "status"],
  mergers: ["id", "proposed_tick", "acquirer_firm_id", "target_firm_id", "consideration_type", "price_cents", "currency_code", "target_approved_tick", "regulator_notified_tick", "closed_tick", "terminated_tick", "status"],
  mergerReviews: ["id", "merger_id", "tick", "pre_hhi", "post_hhi", "delta_hhi", "threshold_hhi", "threshold_delta", "outcome"],
};

function records(value) {
  return Array.isArray(value) ? value.filter(row => row && typeof row === "object") : [];
}

function normalize(value, fields, tickField) {
  return records(value).map(row => Object.fromEntries(
    fields.filter(field => row[field] !== undefined).map(field => [field, row[field]]),
  )).filter(row => row.id !== undefined && row.id !== null).sort((left, right) => (
    Number(left[tickField] ?? 0) - Number(right[tickField] ?? 0)
    || Number(left.id ?? 0) - Number(right.id ?? 0)
  ));
}

function normalizeMarkers(value) {
  return records(value).map(row => Object.fromEntries(
    FIELDS.ruleRevisionMarkers.filter(field => row[field] !== undefined).map(field => [field, row[field]]),
  )).filter(row => row.id !== undefined && row.id !== null && String(row.id) !== "").sort((left, right) => (
    Number(left.tick ?? 0) - Number(right.tick ?? 0)
    || (left.kind === "enacted" ? 0 : 1) - (right.kind === "enacted" ? 0 : 1)
    || String(left.id).localeCompare(String(right.id))
  ));
}

function normalizeGovernableParameters(value) {
  return records(value).map(row => Object.fromEntries(
    FIELDS.governableParameters.filter(field => row[field] !== undefined).map(field => [field, row[field]]),
  )).filter(row => typeof row.rule_key === "string" && row.rule_key.trim() !== "").sort((left, right) => (
    String(left.pack_name ?? "").localeCompare(String(right.pack_name ?? ""))
    || String(left.rule_key).localeCompare(String(right.rule_key))
  ));
}

export function formatRuleValue(value) {
  if (value === null || value === undefined) return "—";
  if (typeof value === "boolean") return value ? "true" : "false";
  return String(value);
}

export function formatRuleBounds(param) {
  if (!param || typeof param !== "object") return "—";
  if (param.value_type === "bool") return "false / true";
  const unit = param.unit ? ` ${param.unit}` : "";
  const minStr = param.min_value !== null && param.min_value !== undefined ? String(param.min_value) : "-∞";
  const maxStr = param.max_value !== null && param.max_value !== undefined ? String(param.max_value) : "+∞";
  const stepStr = param.max_step_delta !== null && param.max_step_delta !== undefined
    ? ` (max Δ ${param.max_step_delta})`
    : "";
  return `${minStr}–${maxStr}${unit}${stepStr}`;
}

export function normalizePoliticsLawWorkspace(data = {}) {
  const source = data && typeof data === "object" ? data : {};
  const politicsEnabled = source.politics?.enabled === true;
  const legalEnabled = source.legal?.enabled === true;
  const constitutionalSandboxEnabled = source.constitutional_sandbox_enabled === true;
  const showConstitutional = politicsEnabled || constitutionalSandboxEnabled;
  const monetaryRelief = (legalEnabled ? records(source.matters) : []).flatMap(row => {
    const relief = row.monetary_relief;
    if (row.id == null || !relief || !["public", "withheld"].includes(relief.visibility)) return [];
    if (relief.visibility === "withheld") return [{ id: row.id, visibility: "withheld", award: null, estate_reserve: null }];
    const award = normalize([relief.award], FIELDS.awards, "tick")[0] || null;
    const reserve = normalize([relief.estate_reserve], FIELDS.reserves, "registered_tick")[0] || null;
    return award || reserve ? [{ id: row.id, visibility: "public", award, estate_reserve: reserve }] : [];
  }).sort((left, right) => Number(left.id) - Number(right.id));
  const lobbying = (politicsEnabled ? normalize(source.lobbying, FIELDS.lobbying, "tick") : []).map(row => ({
    ...row,
    disclosure_state: row.disclosed === true || row.disclosed === 1 ? "disclosed" : "undisclosed",
  }));
  return {
    configuration: {
      politicsEnabled,
      institutionalActionsEnabled: source.politics?.institutional_actions_enabled === true,
      legalEnabled,
    },
    constitutionalSandboxEnabled,
    bills: politicsEnabled ? normalize(source.bills, FIELDS.bills, "introduced_tick") : [],
    billVersions: politicsEnabled ? normalize(source.bill_versions, FIELDS.billVersions, "tick") : [],
    votes: politicsEnabled ? normalize(source.votes, FIELDS.votes, "tick") : [],
    rules: politicsEnabled ? normalize(source.rules, FIELDS.rules, "enacted_tick") : [],
    ruleRevisions: showConstitutional ? normalize(source.rule_revisions, FIELDS.ruleRevisions, "enacted_tick") : [],
    ruleRevisionMarkers: showConstitutional ? normalizeMarkers(source.rule_revision_markers) : [],
    governableParameters: normalizeGovernableParameters(source.governable_parameters),
    lobbying,
    contracts: legalEnabled ? normalize(source.contracts, FIELDS.contracts, "offered_tick") : [],
    obligations: legalEnabled ? normalize(source.obligations, FIELDS.obligations, "due_tick") : [],
    matters: legalEnabled ? normalize(source.matters, FIELDS.matters, "filed_tick") : [],
    monetaryRelief,
    mergers: legalEnabled ? normalize(source.mergers, FIELDS.mergers, "proposed_tick") : [],
    mergerReviews: legalEnabled ? normalize(source.merger_reviews, FIELDS.mergerReviews, "tick") : [],
  };
}
