import { cityEvidenceParams } from "../app/cityNavigation.js";

/**
 * Normalize the Unsealing Vault summary returned by
 * GET /api/v2/communications/unsealing or /summary.
 */
export function unsealingVaultSummary(data) {
  const enabled = Boolean(data?.unsealing_enabled);
  const lagTicks = Number.isInteger(data?.unseal_lag_ticks) && data.unseal_lag_ticks >= 1
    ? data.unseal_lag_ticks : null;
  const sealedCount = Math.max(0, Number(data?.sealed_private_total ?? data?.private_total ?? 0) || 0);
  const unsealedCount = Math.max(0, Number(data?.unsealed_total ?? 0) || 0);
  const nextUnsealTick = Number.isInteger(data?.next_unseal_tick) ? data.next_unseal_tick : null;
  const statusText = !enabled
    ? "Delayed unsealing disabled"
    : `${sealedCount} sealed · ${unsealedCount} unsealed`;
  const countdownText = !enabled
    ? "Private messages stay sealed unless individually disclosed."
    : nextUnsealTick !== null
      ? `Next unseal on Day ${nextUnsealTick}`
      : sealedCount === 0
        ? "No sealed messages pending"
        : "Waiting for message delivery";
  return {
    enabled,
    lagTicks,
    sealedCount,
    unsealedCount,
    nextUnsealTick,
    statusText,
    countdownText,
  };
}

/** Format balanced integer cents into a clear unsigned currency string. */
export function formatLedgerCents(amountCents, currencyCode = "USD") {
  const cents = Math.abs(Math.trunc(Number(amountCents) || 0));
  const amount = (cents / 100).toLocaleString("en-US", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  });
  const code = String(currencyCode || "USD").toUpperCase();
  return code === "USD" ? `$${amount}` : `${code} ${amount}`;
}

/** Format per-currency ledger totals without mixing distinct currencies. */
export function formatLedgerTotalsByCurrency(totalsByCurrency, fallbackCents = 0) {
  if (totalsByCurrency && typeof totalsByCurrency === "object") {
    const entries = Object.entries(totalsByCurrency)
      .filter(([, value]) => Math.abs(Math.trunc(Number(value) || 0)) > 0)
      .sort(([a], [b]) => a.localeCompare(b));
    if (entries.length > 0) {
      return entries.map(([code, cents]) => formatLedgerCents(cents, code)).join(" · ");
    }
  }
  return Math.abs(Math.trunc(Number(fallbackCents) || 0)) > 0
    ? formatLedgerCents(fallbackCents, "USD")
    : "";
}

/** Build a deep link into InvestigationsWorkspace rooted at `message:<id>`. */
export function causalReceiptHref(runId, messageId, observerState) {
  const params = new URLSearchParams(cityEvidenceParams(observerState));
  params.set("kind", "message");
  params.set("id", String(messageId));
  params.delete("event");
  return `/runs/${encodeURIComponent(runId)}/investigations?${params}`;
}

/** Map backend access_basis tokens to concise user-facing labels. */
export function accessBasisLabel(basis) {
  switch (String(basis || "")) {
    case "public_unsealing":
      return "Unsealed after lag";
    case "public_release":
      return "Public release";
    case "direct_delivery":
      return "Direct delivery";
    case "organization_at_delivery":
      return "Organization delivery";
    case "legal_disclosure":
      return "Legal disclosure";
    case "operator_truth":
      return "Operator truth";
    case "sender":
      return "Sender";
    default:
      return String(basis || "Authorized");
  }
}

/** Human-readable step kind tag for Causal Receipt chains. */
export function receiptStepKindLabel(kind) {
  switch (String(kind || "")) {
    case "message":
      return "Secret";
    case "memory":
      return "Observed";
    case "belief":
      return "Belief";
    case "action_proposal":
      return "Action";
    case "event":
      return "Event";
    case "ledger_transaction":
      return "Ledger";
    default:
      return String(kind || "Record").replaceAll("_", " ");
  }
}
