import { label } from "../format";

// Tone per value; each dimension (decision, action, status, label, investigation) is distinct.
const TONES: Record<string, string> = {
  allow: "ok", review: "warn", block: "danger",
  none: "muted", simulated_block: "danger",
  open: "info", in_review: "warn", escalated: "danger", closed: "muted",
  confirmed_fraud: "danger", legitimate: "ok", inconclusive: "muted", unlabeled: "muted",
  queued: "info", running: "info", completed: "ok", incomplete: "warn", failed: "danger",
  scored: "ok", unavailable: "muted", stale_features: "warn", invalid_features: "warn",
  decision_time: "info", retrieved_now: "muted", fake: "fake", triggered: "warn", not_triggered: "muted", not_evaluated: "muted", same_second: "info",
  fake_provider: "fake", live_model: "info", no_provider: "muted",
};

export function Badge({ value, kind, title }: { value: string | null | undefined; kind?: string; title?: string }) {
  const key = value ?? "unlabeled";
  return (
    <span className={`badge badge-${TONES[key] ?? "muted"}`} title={title} data-kind={kind}>
      {kind ? <span className="badge-kind">{kind}: </span> : null}
      {label(key)}
    </span>
  );
}
