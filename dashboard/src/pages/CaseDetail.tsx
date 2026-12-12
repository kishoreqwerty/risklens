import { useEffect, useRef, useState, type FormEvent } from "react";
import { Link, useLocation, useParams } from "react-router-dom";
import { ApiError } from "../api/client";
import type { CaseEvidence, CaseView, DispositionAction, EvidenceItem, HistoryRecord, Job } from "../api/types";
import { useApi, useAuth } from "../auth";
import { Badge } from "../components/Badge";
import { EvidenceItemView } from "../components/EvidenceItemView";
import { JobResult } from "../components/JobResult";
import { ErrorView, Loading } from "../components/States";
import { config } from "../config";
import { useAsync } from "../hooks/useAsync";
import { usePolling } from "../hooks/usePolling";
import { formatDate, formatDatePrecise, formatMoney, formatScore, humanize, indicatorState, label, millisBetween,
  type IndicatorData } from "../format";

const TERMINAL = new Set(["completed", "incomplete", "failed"]);

function find(items: EvidenceItem[] | undefined, suffix: string) {
  return items?.find((item) => item.evidence_id.endsWith(suffix));
}

export function CaseDetail() {
  const { caseId = "" } = useParams();
  const api = useApi();
  const location = useLocation();
  const back = (location.state as { from?: string } | null)?.from ?? "/cases";
  const backLabel = back.startsWith("/transactions") ? "← Back to transactions" : "← Back to queue";
  const loaded = useAsync<{ item: CaseView; evidence: CaseEvidence; history: HistoryRecord[] }>(`case:${caseId}`,
    async (signal) => {
      const [item, evidence, history] = await Promise.all([api.case(caseId, signal), api.evidence(caseId, signal),
        api.history(caseId, signal)]);
      return { item, evidence, history };
    });
  const refresh = loaded.reload;

  if (loaded.error) return <div><Link to={back}>{backLabel}</Link><ErrorView error={loaded.error} onRetry={refresh} /></div>;
  // Only the first load replaces the page; a refresh after a disposition or finished job keeps it mounted.
  if (!loaded.data) return <Loading what="case" />;
  const { item, evidence, history } = loaded.data;

  const tx = evidence.transaction.evidence;
  const decision = find(tx, ":decision")?.data as Record<string, unknown> | undefined;
  const features = find(tx, ":decision_features");
  const assessment = item.model_assessment;
  const historyItems = evidence.history.evidence;

  return (
    <div className="case">
      <Link to={back} className="back">{backLabel}</Link>
      <div className="page-head">
        <h1>Case <code className="small">{item.case_id.slice(0, 8)}</code></h1>
        <div className="badges">
          <Badge value={item.decision} kind="decision" /><Badge value={item.simulated_action} kind="action" />
          <Badge value={item.case_status} kind="status" /><Badge value={item.analyst_disposition ?? "unlabeled"} kind="label" />
          <span className="muted small">version {item.version}</span>
        </div>
      </div>

      <div className="columns">
        <section className="card">
          <h2>Transaction <Badge value="decision_time" /></h2>
          <dl className="facts">
            <dt>Amount</dt><dd>{formatMoney(item)}</dd>
            <dt>Category</dt><dd>{item.merchant_category}</dd>
            <dt>Occurred</dt><dd>{formatDate(item.occurred_at)}</dd>
            <dt>Account</dt><dd><code>{item.account_id}</code></dd>
            <dt>External ID</dt><dd><code>{item.external_id}</code></dd>
            <dt>Decided</dt><dd>{formatDate(item.decision_created_at)}</dd>
          </dl>
          <h3>Original decision</h3>
          <p><Badge value={item.decision} /> <span className="muted">rules {item.rules_version}</span></p>
          <ul>
            {item.reason_codes.map((code) => (
              <li key={code}><code>{code}</code>
                {decision?.reason_meanings ? <span className="muted"> — {String((decision.reason_meanings as Record<string, string>)[code] ?? "")}</span> : null}
              </li>
            ))}
          </ul>
          {decision?.rule_thresholds && (decision.rule_thresholds as { available?: boolean }).available ? (
            <p className="muted small">Thresholds (this rules version): review at or above{" "}
              {String((decision.rule_thresholds as Record<string, string>).review_threshold_currency)}{" "}
              {String((decision.rule_thresholds as Record<string, string>).review_threshold_amount_major)}, block at or above{" "}
              {String((decision.rule_thresholds as Record<string, string>).block_threshold_currency)}{" "}
              {String((decision.rule_thresholds as Record<string, string>).block_threshold_amount_major)}</p>
          ) : null}
        </section>

        <section className="card">
          <h2>Model assessment <Badge value="decision_time" /></h2>
          {!assessment ? <p className="muted">No model assessment was stored with this decision.</p> : (
            <dl className="facts">
              <dt>Status</dt><dd><Badge value={assessment.status} /> {assessment.fallback_reason
                ? <span className="muted small" title={assessment.fallback_reason}>{humanize(assessment.fallback_reason.toLowerCase())}</span> : null}</dd>
              <dt>Fraud score</dt><dd>{formatScore(assessment.fraud_probability)}
                <span className="muted small"> (uncalibrated ranking score)</span></dd>
              <dt>Review threshold</dt><dd>{formatScore(assessment.fraud_review_threshold)}</dd>
              <dt>Anomaly score</dt><dd>{formatScore(assessment.anomaly_score)}<span className="muted small"> (shadow only; never affects decisions)</span></dd>
              <dt>Model</dt><dd>{assessment.model_version ?? "Unavailable"}</dd>
              <dt>Feature source</dt><dd>{assessment.feature_source ?? "Unavailable"}</dd>
              <dt>Features as of</dt><dd>{formatDate(assessment.feature_as_of)}</dd>
            </dl>
          )}
          <h3>Decision-time features</h3>
          {features?.data ? <EvidenceItemView id={features.evidence_id} item={features} />
            : <p className="muted">{features?.note ?? "Not recorded."}</p>}
        </section>
      </div>

      <section className="card">
        <h2>Account history <Badge value="retrieved_now" /></h2>
        <p className="muted small">
          Earlier transactions on this account, read now. Rows marked “arrived later” were stored after this decision,
          so the decision could not see them.
        </p>
        <details className="small">
          <summary>How this history is selected</summary>
          <p className="muted">{evidence.history.note} Every transaction that occurred strictly before the case
            transaction (to the microsecond) is included. Model features follow a different, documented rule: whole
            seconds, excluding transactions in the same second, so a row marked “Same second as case” was shown here but
            not counted in the model's features.</p>
        </details>
        <div className="table-wrap">
          <table className="table">
            <thead><tr><th>Occurred</th><th>Amount</th><th>Category</th><th>Decision</th>
              <th title="Whether this transaction was stored before the case decision was made">Visible at decision time?</th></tr></thead>
            <tbody>
              {historyItems.slice(1).map((h) => {
                const d = h.data as Record<string, string | number | boolean | null>;
                const occurred = String(d.occurred_at);
                const sameSecond = formatDate(occurred) === formatDate(item.occurred_at);
                const gap = sameSecond ? millisBetween(occurred, item.occurred_at) : null;
                return (
                  <tr key={h.evidence_id}>
                    <td>{sameSecond ? <>{formatDatePrecise(occurred)}{" "}
                      <Badge value="same_second" title={`Occurred ${gap !== null ? `${(gap / 1000).toFixed(3)} s` : "shortly"} before the case transaction (${formatDatePrecise(item.occurred_at)}). Included here because it is earlier; excluded from model features, which use whole seconds.`} /></>
                      : formatDate(occurred)}</td>
                    <td className="num">{formatMoney({ amount_minor: d.amount_minor as number, amount_major: d.amount_major as string, currency: d.currency as string })}</td>
                    <td>{String(d.merchant_category)}</td>
                    <td><Badge value={String(d.decision)} /></td>
                    <td>{d.arrived_after_decision ? <span title="Stored after the decision; not visible to it">No (arrived later)</span> : "Yes"}</td>
                  </tr>
                );
              })}
              {historyItems.length <= 1 ? <tr><td colSpan={5} className="muted">No prior transactions in the retrieved 30-day window.</td></tr> : null}
            </tbody>
          </table>
        </div>
        <h3>Pattern indicators <span className="muted small">(heuristics, demonstration thresholds)</span></h3>
        <ul className="indicators">
          {evidence.patterns.evidence.map((p) => {
            const d = p.data as unknown as IndicatorData;
            const { state, why } = indicatorState(d);
            return (
              <li key={p.evidence_id}>
                <Badge value={state} title={why ?? d.scope} /> <span title={d.indicator}>{humanize(d.indicator)}</span>
                {why ? <span className="muted small"> — {why}</span> : d.scope ? <span className="muted small"> — {d.scope}</span> : null}
              </li>
            );
          })}
        </ul>
      </section>

      <InvestigationPanel caseId={caseId} onFinished={refresh} />
      <QuestionsPanel caseId={caseId} />
      <DispositionPanel item={item} refreshing={loaded.loading} onChanged={refresh} onReload={refresh} />

      <section className="card">
        <h2>Audit history</h2>
        {!history?.length ? <p className="muted">No audit records.</p> : (
          <ol className="timeline">
            {history.map((h) => <AuditEntry key={h.audit_id} record={h} />)}
          </ol>
        )}
      </section>
    </div>
  );
}

function useJobs(caseId: string, kind: "investigation" | "question") {
  const api = useApi();
  const jobs = useAsync<Job[]>(`${kind}s:${caseId}`, (signal) =>
    kind === "investigation" ? api.investigations(caseId, signal) : api.questions(caseId, signal));
  const latest = jobs.data?.[0] ?? null;
  const pending = latest !== null && !TERMINAL.has(latest.status);
  const poll = usePolling(pending ? latest.job_id : null, (signal) => api.job(caseId, latest!, signal),
    (job) => TERMINAL.has(job.status),
    { initialMs: config.pollInitialMs, maxMs: config.pollMaxMs, timeoutMs: config.pollTimeoutMs });
  // The newest job as shown: the polled value while polling, otherwise the loaded one.
  const polled = poll.phase === "done" || poll.phase === "polling" || poll.phase === "timeout" || poll.phase === "error"
    ? poll.value : null;
  const newest = polled && latest && polled.job_id === latest.job_id ? polled : latest;
  const busy = newest !== null && !TERMINAL.has(newest.status);
  return { jobs, latest: newest, busy, poll };
}

export function InvestigationPanel({ caseId, onFinished }: { caseId: string; onFinished: () => void }) {
  const api = useApi();
  const canStart = useAuth().can("jobs:start");
  const { jobs, latest, busy, poll } = useJobs(caseId, "investigation");
  const [starting, setStarting] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const finished = poll.phase === "done";

  useEffect(() => {
    if (finished) onFinished();
  }, [finished, onFinished]);

  // A ref, not state: two clicks in the same tick both see the old state, but not the old ref.
  const inFlight = useRef(false);

  async function start() {
    if (inFlight.current) return;  // guard against double clicks; the backend is idempotent as well
    inFlight.current = true;
    setStarting(true);
    setError(null);
    try {
      const job = await api.startInvestigation(caseId);
      jobs.setData([job, ...(jobs.data ?? []).filter((j) => j.job_id !== job.job_id)]);
    } catch (e) {
      setError(e);
    } finally {
      inFlight.current = false;
      setStarting(false);
    }
  }

  return (
    <section className="card">
      <div className="section-head">
        <h2>Investigation</h2>
        {canStart ? (
          <button type="button" onClick={start} disabled={starting || busy || jobs.loading}>
            {starting ? "Starting…" : busy ? "Investigation in progress" : latest ? "Request investigation" : "Start investigation"}
          </button>
        ) : <span className="muted small">Read-only role: you cannot start investigations</span>}
      </div>
      <p className="muted small">Investigations run asynchronously in a separate worker, read stored evidence only, and never change the decision or the case.
        Repeating the request for the same case and agent version returns the same job.</p>
      {error ? <ErrorView error={error} /> : null}
      {jobs.error ? <ErrorView error={jobs.error} onRetry={jobs.reload} /> : jobs.loading ? <Loading what="investigations" />
        : !latest ? <p className="muted">No investigation yet.</p> : <JobResult job={latest} caseId={caseId} />}
      {poll.phase === "timeout" ? <p className="warning">Stopped checking after {Math.round(config.pollTimeoutMs / 1000)} s; the job is still {latest?.status}. Reload to check again.</p> : null}
      {poll.phase === "error" ? <p className="error">Lost contact while checking progress: {poll.error.message}</p> : null}
    </section>
  );
}

function QuestionsPanel({ caseId }: { caseId: string }) {
  const api = useApi();
  const canAsk = useAuth().can("jobs:start");
  const { jobs, latest, busy: pending } = useJobs(caseId, "question");
  const [intent, setIntent] = useState("explain_decision");
  const [question, setQuestion] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const idempotencyKey = useRef<string | null>(null);
  const inFlight = useRef(false);

  async function submit(event: FormEvent) {
    event.preventDefault();
    if (inFlight.current) return;
    inFlight.current = true;
    // One key per distinct question; a retry of the same question reuses it.
    idempotencyKey.current ??= crypto.randomUUID();
    setBusy(true);
    setError(null);
    try {
      const job = await api.ask(caseId, intent, question.trim(), idempotencyKey.current);
      jobs.setData([job, ...(jobs.data ?? []).filter((j) => j.job_id !== job.job_id)]);
      setQuestion("");
      idempotencyKey.current = null;
    } catch (e) {
      setError(e);
    } finally {
      inFlight.current = false;
      setBusy(false);
    }
  }

  const shown = jobs.data ? [latest!, ...jobs.data.slice(1)].filter(Boolean).slice(0, 5) : [];
  return (
    <section className="card">
      <h2>Case questions</h2>
      {!canAsk ? <p className="muted small">Read-only role: you can read answers but cannot ask questions.</p> : (
      <form className="question-form" onSubmit={submit}>
        <label className="inline">Intent
          <select value={intent} onChange={(e) => { setIntent(e.target.value); idempotencyKey.current = null; }}>
            <option value="explain_decision">Explain the decision</option>
            <option value="account_activity">Account activity</option>
            <option value="pattern_check">Pattern check</option>
            <option value="guidance">Guidance</option>
          </select>
        </label>
        <input aria-label="Question" value={question} maxLength={300} placeholder="Ask about this case (3–300 characters)"
               onChange={(e) => { setQuestion(e.target.value); idempotencyKey.current = null; }} />
        <button type="submit" disabled={busy || pending || question.trim().length < 3}>{busy ? "Sending…" : "Ask"}</button>
      </form>
      )}
      {error ? <ErrorView error={error} /> : null}
      {jobs.error ? <ErrorView error={jobs.error} onRetry={jobs.reload} /> : jobs.loading ? <Loading what="questions" />
        : shown.length === 0 ? <p className="muted">No questions yet.</p>
        : shown.map((job) => <JobResult key={job.job_id} caseId={caseId} job={job} />)}
    </section>
  );
}

const ACTION_HELP: Record<DispositionAction, string> = {
  confirm_fraud: "Label as fraud (does not close the case)",
  false_positive: "Label as legitimate (does not close the case)",
  escalate: "Mark for senior review (label unchanged)",
  close: "Close the case (label unchanged; may stay unlabeled)",
};

export function DispositionPanel({ item, refreshing = false, onChanged, onReload }: { item: CaseView; refreshing?: boolean;
  onChanged: () => void; onReload: () => void }) {
  const api = useApi();
  const canDispose = useAuth().can("cases:dispose");
  const [busy, setBusy] = useState<DispositionAction | null>(null);
  const [note, setNote] = useState("");
  const [problem, setProblem] = useState<{ kind: "conflict" | "transition" | "error"; message: string } | null>(null);

  const inFlight = useRef(false);

  async function act(action: DispositionAction) {
    // Also refused while the case is reloading: the shown version may already be out of date.
    if (inFlight.current || refreshing) return;
    inFlight.current = true;
    setBusy(action);
    setProblem(null);
    try {
      await api.dispose(item.case_id, action, item.version, note);
      onChanged();
      setNote("");
    } catch (e) {
      if (e instanceof ApiError && e.code === "VERSION_CONFLICT") {
        const current = (e.detail as { current_version?: number }).current_version;
        setProblem({ kind: "conflict", message: `This case was changed by another request (now version ${current}; you saw version ${item.version}). Your change was not applied. Load the latest version and review it before acting.` });
      } else if (e instanceof ApiError && e.code === "TRANSITION_NOT_ALLOWED") {
        setProblem({ kind: "transition", message: e.message });
      } else {
        setProblem({ kind: "error", message: (e as Error).message });
      }
    } finally {
      inFlight.current = false;
      setBusy(null);
    }
  }

  return (
    <section className="card">
      <h2>Analyst disposition</h2>
      <p>
        Status <Badge value={item.case_status} /> · Label <Badge value={item.analyst_disposition ?? "unlabeled"} /> · version {item.version}
        {item.disposition_by ? <span className="muted small"> · last changed by {describeLabeller(item.disposition_by)}</span> : null}
      </p>
      {item.allowed_actions.length === 0 ? <p className="muted">This case is closed; no further actions are allowed.</p>
        : !canDispose ? <p className="muted">Read-only role: you can review this case but cannot change its label or status.</p> : (
        <>
          <input aria-label="Note" className="note" maxLength={500} placeholder="Optional note (stored in the audit record)"
                 value={note} onChange={(e) => setNote(e.target.value)} />
          <div className="actions">
            {item.allowed_actions.map((action) => (
              <button key={action} type="button" className={`action action-${action}`} disabled={busy !== null || refreshing}
                      title={ACTION_HELP[action]} onClick={() => act(action)}>
                {busy === action ? "Saving…" : label(action)}
              </button>
            ))}
          </div>
          <p className="muted small">Labels and closure are separate. Each change is saved with an audit record and a feedback event; no payment action is taken.</p>
        </>
      )}
      {problem ? (
        <div className={problem.kind === "conflict" ? "warning" : "error"} role="alert">
          {problem.message} {problem.kind === "conflict" ? <button type="button" onClick={onReload}>Load latest</button> : null}
        </div>
      ) : null}
    </section>
  );
}

/** disposition_by is "analyst:<email>" since Phase 7 and "merchant:<id>" for earlier (merchant-key) changes. */
export function describeLabeller(value: string): string {
  if (value.startsWith("analyst:")) return value.slice("analyst:".length);
  if (value.startsWith("merchant:")) return `merchant API key ${value.slice("merchant:".length)} (no individual analyst recorded)`;
  return value;
}

const EVENT_NAMES: Record<string, string> = {
  "decision.created": "Decision recorded",
  "investigation.requested": "Investigation requested", "investigation.started": "Investigation started",
  "investigation.finished": "Investigation finished",
  "question.requested": "Question asked", "question.started": "Question started", "question.finished": "Question answered",
  "case.disposition_changed": "Case updated",
  "investigation.waiting": "Investigation not run by the current worker", "question.waiting": "Question not run by the current worker",
};

type Snapshot = { case_status?: string; analyst_disposition?: string | null; version?: number };

/** One audit record. Notes and other stored text are rendered as React text nodes, never as HTML. */
export function AuditEntry({ record }: { record: HistoryRecord }) {
  const p = record.payload;
  const name = EVENT_NAMES[record.event_type] ?? record.event_type;
  if (record.event_type !== "case.disposition_changed") {
    const status = typeof p.status === "string" ? p.status : null;
    const reason = typeof p.reason === "string" && (record.event_type.endsWith(".waiting") || p.reason === "OPERATOR_CANCELLED")
      ? p.reason : null;
    const operator = (p.cancelled_by as { name?: string } | undefined)?.name;
    return (
      <li>
        <span className="muted small">{formatDate(record.created_at)}</span>{" "}
        <span title={record.event_type}>{name}</span>
        {status ? <> <Badge value={status} /></> : null}
        {reason ? <span className="muted small"> · {reason}{operator ? ` by ${operator}` : ""}</span> : null}
      </li>
    );
  }
  const before = (p.previous ?? {}) as Snapshot;
  const after = (p.current ?? {}) as Snapshot;
  const actor = (p.actor ?? {}) as { type?: string; merchant_id?: string; individual_identity?: string | null; role?: string };
  const note = typeof p.note === "string" ? p.note.trim() : "";
  return (
    <li className="audit-change">
      <span className="muted small">{formatDate(record.created_at)}</span>{" "}
      <strong title={record.event_type}>{label(String(p.action))}</strong>
      <span className="muted small"> · version {before.version} → {after.version}</span>
      <div className="small">
        Status {label(before.case_status)} → {label(after.case_status)} · Label {label(before.analyst_disposition ?? "unlabeled")}{" "}
        → {label(after.analyst_disposition ?? "unlabeled")}
      </div>
      <div className="small">
        By: {actor.type === "analyst" ? `${actor.individual_identity ?? "analyst"} (${actor.role ?? "analyst"})`
          : actor.type === "merchant_api_key" ? `merchant API key (${actor.merchant_id ?? "merchant"}) · no individual analyst recorded`
          : (actor.type ?? "unknown")}
      </div>
      <div className="small">{note ? <>Note: <q className="note-text">{note}</q></> : <span className="muted">No note</span>}</div>
    </li>
  );
}
