import { useState } from "react";
import type { Cited, Job } from "../api/types";
import { useApi } from "../auth";
import { evidenceLabel, formatDate, reasonExplanation } from "../format";
import { Badge } from "./Badge";
import { EvidenceItemView } from "./EvidenceItemView";

/** Banner text depends only on recorded job versions, so fake output is never shown as a model's. */
export function ProviderLabel({ job }: { job: Job }) {
  const provider = job.versions?.provider as string | undefined;
  const model = job.versions?.model as string | undefined;
  if (provider === "fake") {
    return (
      <div className="banner banner-fake" role="note">
        Fake provider output (deterministic, offline). This is <strong>not</strong> a model investigation.
      </div>
    );
  }
  if (job.versions?.live) {
    return <div className="banner banner-live" role="note">Live model run: <code>{model}</code> on synthetic data.</div>;
  }
  return null;
}

function Citations({ ids, onOpen }: { ids: string[]; onOpen: (id: string) => void }) {
  return (
    <span className="citations">
      {ids.map((id) => (
        <button key={id} type="button" className="cite" onClick={() => onOpen(id)} title={`Inspect cited evidence (${id})`}>
          {evidenceLabel(id)}
        </button>
      ))}
    </span>
  );
}

function CitedList({ title, items, field, onOpen }: { title: string; items?: Cited[];
  field: "signal" | "explanation" | "description"; onOpen: (id: string) => void }) {
  if (!items || items.length === 0) return null;
  return (
    <section>
      <h4>{title}</h4>
      <ul className="cited">
        {items.map((item, i) => (
          <li key={i}>{item[field]} {item.evidence_ids.length ? <Citations ids={item.evidence_ids} onOpen={onOpen} /> : null}</li>
        ))}
      </ul>
    </section>
  );
}

const VERSION_KEYS = ["agent_version", "prompt_version", "tool_schema_version"] as const;

/** Differences between the versions a job was requested for and the versions that actually ran it. */
export function versionMismatch(job: Job): string[] {
  const requested = job.requested_versions;
  if (!requested || !job.versions || Object.keys(job.versions).length === 0) return [];
  return VERSION_KEYS.filter((k) => requested[k] && job.versions[k] && requested[k] !== job.versions[k])
    .map((k) => `${requested[k]} requested, ${String(job.versions[k])} ran`);
}

function TextList({ title, items }: { title: string; items?: string[] }) {
  if (!items || items.length === 0) return null;
  return <section><h4>{title}</h4><ul>{items.map((t, i) => <li key={i}>{t}</li>)}</ul></section>;
}

export function JobResult({ job, caseId }: { job: Job; caseId: string }) {
  const api = useApi();
  const [inspecting, setInspecting] = useState<string | null>(null);
  const [snapshot, setSnapshot] = useState<{ recorded: boolean; items: Record<string, unknown>; note: string | null } | null>(null);
  const [snapshotError, setSnapshotError] = useState<string | null>(null);
  const body = job.result?.result;
  const validation = job.result?.validation;
  const explanation = reasonExplanation(job.status_reason);
  const mismatch = versionMismatch(job);

  async function open(id: string) {
    setInspecting(id);
    if (!snapshot) {
      try {
        setSnapshot(await api.jobEvidence(caseId, job.job_id));
      } catch (e) {
        setSnapshotError((e as Error).message);
      }
    }
  }

  return (
    <div className={`job job-${job.status}`}>
      <div className="job-head">
        <Badge value={job.status} kind={job.kind === "question" ? "question" : "investigation"} />
        {job.status_reason && job.status_reason !== "OK" ? <code className="reason">{job.status_reason}</code> : null}
        <span className="muted small">
          Created {new Date(job.created_at).toLocaleString()} · attempts {job.attempts}
          {job.versions?.agent_version ? ` · ${String(job.versions.agent_version)} / ${String(job.versions.prompt_version)}` : ""}
        </span>
      </div>
      {job.question ? <p className="question">“{job.question.question}” <span className="muted">({job.question.intent})</span></p> : null}
      <ProviderLabel job={job} />
      {mismatch.length ? (
        <p className="warning" role="alert">
          This run did not use the versions it was requested for ({mismatch.join("; ")}). An outdated worker ran it;
          treat the result as output of the older version.
        </p>
      ) : null}
      {(job.status === "queued" || job.status === "running") && job.waiting_reason ? (
        <p className="warning" role="status">
          {job.waiting_reason === "LEGACY_UNVERSIONED"
            ? "Not run automatically: this question was created before versions were recorded, so no worker can tell which version it was asked for."
            : `No running worker can run this job: it was requested for ${versionText(job.waiting_detail?.requested_versions)}, `
              + `but the worker runs ${versionText(job.waiting_detail?.worker_versions)}.`}
          {" "}An operator must deploy a matching worker or cancel the job
          {job.waiting_since ? <span className="small"> (waiting since {formatDate(job.waiting_since)})</span> : null}.
        </p>
      ) : job.status === "queued" || job.status === "running" ? (
        <p className="muted" role="status">
          Waiting for the investigation worker…
          {job.requested_versions?.agent_version ? <span className="small"> Only a worker running{" "}
            {job.requested_versions.agent_version} / {job.requested_versions.prompt_version} will run this job.</span> : null}
        </p>
      ) : null}
      {explanation ? <p className={job.status === "failed" ? "error" : "warning"}>{explanation}</p> : null}
      {job.status === "failed" && job.result?.detail ? <p className="muted">Detail: {job.result.detail}</p> : null}
      {job.status === "incomplete" && body ? (
        <p className="warning">A result was recorded but the run was <strong>not accepted as complete</strong>. Treat it as unverified.</p>
      ) : null}
      {body ? (
        <div className="result">
          <p className="summary">{body.summary ?? body.answer}</p>
          <CitedList title="Observed signals" items={body.observed_signals} field="signal" onOpen={open} />
          <CitedList title="Supporting evidence" items={body.supporting_evidence} field="signal" onOpen={open} />
          <CitedList title="Plausible legitimate explanations (possibilities)" items={body.plausible_legitimate_explanations}
                     field="explanation" onOpen={open} />
          <CitedList title="Conflicting evidence" items={body.conflicting_evidence} field="description" onOpen={open} />
          <TextList title="Recommended analyst checks" items={body.recommended_analyst_checks} />
          <TextList title="Missing information" items={body.missing_information} />
          <TextList title="Limitations" items={body.limitations} />
          {validation ? (
            <div className="validation">
              <span>Guidance retrieved: <strong>{validation.guidance_retrieved ? "yes" : "no"}</strong></span>
              {validation.required_evidence ? <span>Required evidence: {validation.required_evidence.join(", ")}
                {validation.required_evidence_missing?.length ? ` (missing: ${validation.required_evidence_missing.join(", ")})` : " (all retrieved)"}</span> : null}
              {validation.note ? (
                <details className="small">
                  <summary>What these checks cover</summary>
                  <p className="muted">{validation.note}</p>
                </details>
              ) : null}
            </div>
          ) : null}
        </div>
      ) : null}
      {inspecting ? (
        <div className="inspector" role="dialog" aria-label="Cited evidence">
          <div className="inspector-head">
            <strong>Cited evidence (as this run's tools returned it)</strong>
            <button type="button" className="link" onClick={() => setInspecting(null)}>Close</button>
          </div>
          {snapshotError ? <p className="error">{snapshotError}</p> : !snapshot ? <p className="muted">Loading…</p> :
            !snapshot.recorded ? <p className="muted">{snapshot.note}</p> :
              <EvidenceItemView id={inspecting} item={snapshot.items[inspecting]} />}
        </div>
      ) : null}
    </div>
  );
}

function versionText(versions: Record<string, string> | null | undefined): string {
  return versions?.agent_version ? `${versions.agent_version} / ${versions.prompt_version}` : "unknown versions";
}
