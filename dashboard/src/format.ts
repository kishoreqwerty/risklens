import type { Money } from "./api/types";

/** Money from the API's exact amount_major string; never recomputed with floating point. */
export function formatMoney(value: Money): string {
  if (value.amount_major && value.currency) {
    const [whole, fraction] = value.amount_major.split(".");
    const grouped = whole.replace(/\B(?=(\d{3})+(?!\d))/g, ",");
    return `${value.currency} ${fraction !== undefined ? `${grouped}.${fraction}` : grouped}`;
  }
  if (value.amount_minor !== null && value.amount_minor !== undefined) {
    return `${value.amount_minor} minor units (${value.currency ?? "unknown currency"}; precision not configured)`;
  }
  return "Amount unavailable";
}

/** Scores that were not computed are "Unavailable", never 0. */
export function formatScore(value: number | null | undefined, digits = 4): string {
  return value === null || value === undefined ? "Unavailable" : value.toFixed(digits);
}

/** Millisecond precision, for telling apart events in the same second. */
export function formatDatePrecise(value: string | null | undefined): string {
  if (!value) return "—";
  const date = new Date(value.replace(/(\.\d{3})\d+/, "$1"));
  return Number.isNaN(date.getTime()) ? value : date.toISOString().replace("T", " ").replace(/Z$/, " UTC");
}

/** Milliseconds between two timestamps (microseconds are truncated), or null if either is invalid. */
export function millisBetween(earlier: string | null | undefined, later: string | null | undefined): number | null {
  if (!earlier || !later) return null;
  const a = new Date(earlier.replace(/(\.\d{3})\d+/, "$1")).getTime();
  const b = new Date(later.replace(/(\.\d{3})\d+/, "$1")).getTime();
  return Number.isNaN(a) || Number.isNaN(b) ? null : b - a;
}

export function formatDate(value: string | null | undefined): string {
  if (!value) return "—";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? value : date.toISOString().replace("T", " ").replace(/\.\d+Z$/, " UTC").replace(/Z$/, " UTC");
}

export const LABELS: Record<string, string> = {
  allow: "Allow", review: "Review", block: "Block (simulated)",
  none: "No action", simulated_block: "Simulated block", triggered: "Triggered", not_triggered: "Not triggered",
  not_evaluated: "Not evaluated", same_second: "Same second as case",
  fake_provider: "Fake provider", live_model: "Live model", no_provider: "No provider reached",
  open: "Open", in_review: "In review", escalated: "Escalated", closed: "Closed",
  confirmed_fraud: "Confirmed fraud", legitimate: "False positive", inconclusive: "Inconclusive", unlabeled: "Unlabeled",
  queued: "Queued", running: "Running", completed: "Completed", incomplete: "Incomplete", failed: "Failed",
  confirm_fraud: "Confirm fraud", false_positive: "False positive", escalate: "Escalate", close: "Close case",
  decision_time: "Decision-time snapshot", retrieved_now: "Retrieved now", fake: "Fake provider",
  scored: "Scored", unavailable: "Unavailable", stale_features: "Stale features", invalid_features: "Invalid features",
};

export function label(value: string | null | undefined): string {
  if (value === null || value === undefined) return "—";
  return LABELS[value] ?? value;
}

/** Human explanations for investigation outcomes the analyst must understand. */
export function reasonExplanation(reason: string | null | undefined): string | null {
  switch (reason) {
    case "PROVIDER_DISABLED":
      return "No investigation provider is configured (the default). Start the worker with INVESTIGATION_PROVIDER=fake for an offline demo; live calls stay disabled.";
    case "LIVE_LEDGER_UNAVAILABLE":
      return "The live-call ledger could not be reached, so no paid request was made. Check LIVE_LEDGER_DATABASE_URL and the ledger database.";
    case "LIVE_TOKEN_BUDGET_EXHAUSTED":
      return "The live-call token budget is used up. Raising it is a deliberate operator decision.";
    case "REQUIRED_EVIDENCE_MISSING":
      return "The model claimed completion without the evidence this request requires.";
    case "INSUFFICIENT_EVIDENCE":
      return "Required evidence was unavailable, so the investigation could not complete.";
    case "MODEL_REPORTED_INSUFFICIENT_EVIDENCE":
      return "The model reported insufficient evidence although the required evidence was retrieved.";
    case "OUTPUT_TRUNCATED":
      return "The model's final output hit the output-token limit repeatedly.";
    case "OPERATOR_CANCELLED":
      return "An operator cancelled this job before it ran (see the audit history). You can request it again; a new job uses the current versions.";
    default:
      return null;
  }
}

/** "prior_30d_median_amount" -> "Prior 30d median amount". */
export function humanize(key: string): string {
  if (/^[A-Z0-9_]+$/.test(key)) return key;  // codes such as AMOUNT_REVIEW_THRESHOLD stay exact
  const text = key.replace(/_/g, " ").trim();
  return text.charAt(0).toUpperCase() + text.slice(1);
}

function shortId(value: string): string {
  return value.replace(/-/g, "").slice(0, 8);
}

/**
 * Readable, distinguishable label for an evidence ID. The full ID stays available (title, inspector).
 * ID formats come from investigation/tools.py.
 */
export function evidenceLabel(id: string): string {
  const parts = id.replace(/^ev:/, "").split(":");
  const [kind, ref, detail] = parts;
  if (kind === "txn") {
    switch (detail) {
      case "request": return "Transaction request";
      case "decision": return "Original decision";
      case "model_assessment": return "Model assessment";
      case "decision_features": return "Decision-time features";
      case "summary": return `History: transaction ${shortId(ref)}`;
      default: return `Transaction ${shortId(ref)}: ${humanize(detail ?? "")}`;
    }
  }
  if (kind === "hist") return `Account history (${(detail ?? "").replace(/d$/, "")}-day window)`;
  if (kind === "pattern") return `Indicator: ${humanize(detail ?? "")}`;
  if (kind === "case") return `Case ${humanize(detail ?? "")}`.trim();
  if (kind === "doc") return `Playbook ${parts.slice(1).join(":")}`;
  return id.replace(/^ev:/, "");
}

export interface IndicatorData {
  indicator: string;
  triggered: boolean;
  scope?: string;
  status?: string | null;
  fraud_probability?: number | null;
  available?: boolean;
  prior_30d_median_amount_minor?: number | null;
  prior_30d_rows_checked?: number;
}

/**
 * An indicator whose input is missing was not evaluated; "Not triggered" would claim it was checked.
 * A model score of 0 is a real score and is evaluated normally.
 */
export function indicatorState(d: IndicatorData): { state: "triggered" | "not_triggered" | "not_evaluated"; why?: string } {
  if (d.indicator === "model_score_above_threshold" && (d.status !== "scored" || d.fraud_probability === null || d.fraud_probability === undefined)) {
    return { state: "not_evaluated", why: `No model score was computed for this decision${d.status ? ` (status: ${label(d.status)})` : ""}.` };
  }
  if (d.indicator === "high_short_term_velocity" && d.available === false) {
    return { state: "not_evaluated", why: "Decision-time features were not recorded for this decision." };
  }
  if (d.indicator === "amount_far_above_window_median" && (d.prior_30d_median_amount_minor === null || d.prior_30d_median_amount_minor === undefined)) {
    return { state: "not_evaluated", why: "No prior same-currency transactions in the retrieved window." };
  }
  if (d.indicator === "category_not_seen_in_window" && d.prior_30d_rows_checked === 0) {
    return { state: "not_evaluated", why: "No prior transactions in the retrieved window." };
  }
  return { state: d.triggered ? "triggered" : "not_triggered" };
}
