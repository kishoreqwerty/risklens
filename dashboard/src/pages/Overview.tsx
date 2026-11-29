import { useState } from "react";
import { Link } from "react-router-dom";
import type { Overview as OverviewData } from "../api/types";
import { useApi } from "../auth";
import { Badge } from "../components/Badge";
import { ErrorView, Loading } from "../components/States";
import { useAsync } from "../hooks/useAsync";
import { label } from "../format";

const RANGES = [
  { id: "all", text: "All time", hours: null },
  { id: "24h", text: "Last 24 hours", hours: 24 },
  { id: "7d", text: "Last 7 days", hours: 24 * 7 },
  { id: "30d", text: "Last 30 days", hours: 24 * 30 },
] as const;

function Counts({ title, counts, linkFor }: { title: string; counts: Record<string, number>; linkFor?: (k: string) => string }) {
  const entries = Object.entries(counts).sort((a, b) => b[1] - a[1]);
  return (
    <section className="card">
      <h3>{title}</h3>
      {entries.length === 0 ? <p className="muted">None in this range.</p> : (
        <ul className="counts">
          {entries.map(([key, count]) => (
            <li key={key}>
              {linkFor ? <Link to={linkFor(key)}><Badge value={key} /></Link> : <Badge value={key} />}
              <span className="count">{count.toLocaleString()}</span>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

const PROVIDER_ROWS = [
  { key: "fake", text: "Fake provider (deterministic, offline test output)" },
  { key: "live_model", text: "Live model" },
  { key: "no_provider", text: "No provider reached (for example disabled, or not started yet)" },
] as const;

/** Jobs by the provider that actually ran them, so fake completions are never read as live-model results. */
function ProviderBreakdown({ byProvider }: { byProvider: Record<string, Record<string, number>> }) {
  const known = new Set<string>(PROVIDER_ROWS.map((r) => r.key));
  const rows = [...PROVIDER_ROWS.map((r) => ({ key: r.key as string, text: r.text as string })),
    ...Object.keys(byProvider).filter((k) => !known.has(k)).map((k) => ({ key: k, text: k }))];
  return (
    <section className="card span-2">
      <h3>Investigation jobs by provider</h3>
      <div className="table-wrap"><table className="table compact">
        <thead><tr><th>Provider that ran the job</th><th>Completed</th><th>Incomplete</th><th>Failed</th><th>Waiting or running</th></tr></thead>
        <tbody>
          {rows.map(({ key, text }) => {
            const c = byProvider[key] ?? {};
            return (
              <tr key={key}>
                <td>{text}</td>
                <td className="num">{(c.completed ?? 0).toLocaleString()}</td>
                <td className="num">{(c.incomplete ?? 0).toLocaleString()}</td>
                <td className="num">{(c.failed ?? 0).toLocaleString()}</td>
                <td className="num">{((c.queued ?? 0) + (c.running ?? 0)).toLocaleString()}</td>
              </tr>
            );
          })}
        </tbody>
      </table></div>
      <p className="muted small">
        Fake-provider completions are deterministic test output. They do not show that a live-model investigation
        succeeded. Each job counts once; a case can have several jobs, while the case-queue filter uses each case's
        latest investigation, so the two totals can differ.
      </p>
    </section>
  );
}

export function Overview() {
  const api = useApi();
  const [range, setRange] = useState<(typeof RANGES)[number]["id"]>("all");
  const { data, error, loading, reload } = useAsync<OverviewData>(`overview:${range}`, (signal) => {
    const hours = RANGES.find((r) => r.id === range)?.hours ?? null;
    const from = hours ? new Date(Date.now() - hours * 3600 * 1000).toISOString() : undefined;
    return api.overview(from, signal);
  });

  return (
    <div>
      <div className="page-head">
        <h1>Overview</h1>
        <label className="inline">
          Time range
          <select value={range} onChange={(e) => setRange(e.target.value as typeof range)}>
            {RANGES.map((r) => <option key={r.id} value={r.id}>{r.text}</option>)}
          </select>
        </label>
      </div>
      <p className="muted">
        Showing <strong>{RANGES.find((r) => r.id === range)?.text}</strong>. {data?.range.basis ?? "Counts are filtered by when the transaction was decided."}{" "}
        Counts come directly from this merchant's stored records. No other filters are active.
      </p>
      {data ? (
        <details className="small">
          <summary>Technical detail</summary>
          <p className="muted">Filter column: {data.range.field}. Ranges are computed from this browser's clock and sent as a lower bound.</p>
        </details>
      ) : null}
      {error ? <ErrorView error={error} onRetry={reload} /> : loading || !data ? <Loading what="overview" /> : (
        <div className="grid">
          <section className="card stat"><h3>Transactions decided</h3><div className="big">{data.transactions.total.toLocaleString()}</div></section>
          <section className="card stat"><h3>Total cases</h3><div className="big">{data.cases.total.toLocaleString()}</div></section>
          <section className="card stat"><h3>Investigation jobs</h3><div className="big">{data.investigations.total.toLocaleString()}</div></section>
          <Counts title="Transaction decisions (engine output)" counts={data.transactions.by_decision} />
          <Counts title="Simulated actions on cases" counts={data.cases.by_simulated_action} />
          <Counts title="Case status" counts={data.cases.by_status} linkFor={(k) => `/cases?status=${k}`} />
          <Counts title="Analyst dispositions (fraud label)" counts={data.cases.by_disposition}
                  linkFor={(k) => `/cases?disposition=${k}`} />
          <Counts title="Investigation status (all providers)" counts={data.investigations.by_status}
                  linkFor={(k) => `/cases?investigation=${k}`} />
          {data.investigations.by_provider ? <ProviderBreakdown byProvider={data.investigations.by_provider} /> : null}
          <p className="muted small span-all">{data.data_note} “{label("block")}” means the decision engine would block; no real payment action occurs.</p>
        </div>
      )}
    </div>
  );
}
