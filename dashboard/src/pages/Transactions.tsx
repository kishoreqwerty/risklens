import { Link, useLocation, useSearchParams } from "react-router-dom";
import type { TransactionSummary } from "../api/types";
import { useApi } from "../auth";
import { Badge } from "../components/Badge";
import { Empty, ErrorView, Loading } from "../components/States";
import { config } from "../config";
import { useAsync } from "../hooks/useAsync";
import { formatDate, formatMoney, formatScore, label } from "../format";

const DECISIONS = ["allow", "review", "block"] as const;

/** Recent decisions for this merchant, newest first. Read-only; filters and page live in the URL. */
export function Transactions() {
  const api = useApi();
  const location = useLocation();
  const [params, setParams] = useSearchParams();
  const page = Math.max(0, Number.parseInt(params.get("page") ?? "0", 10) || 0);
  const decision = params.get("decision") ?? "";
  const { data, error, loading, reload } = useAsync<{ rows: TransactionSummary[]; total: number }>(
    `transactions:${decision}:${page}`,
    (signal) => api.transactions({ decision: decision || undefined, limit: config.pageSize, offset: page * config.pageSize }, signal));

  function update(key: string, value: string) {
    const next = new URLSearchParams(params);
    if (value) next.set(key, value); else next.delete(key);
    if (key !== "page") next.delete("page");
    setParams(next);
  }

  const pages = data ? Math.max(1, Math.ceil(data.total / config.pageSize)) : 1;
  return (
    <div>
      <div className="page-head"><h1>Transactions</h1></div>
      <div className="filters" role="group" aria-label="Filters">
        <label className="inline">Decision
          <select aria-label="decision" value={decision} onChange={(e) => update("decision", e.target.value)}>
            <option value="">Any</option>
            {DECISIONS.map((d) => <option key={d} value={d}>{label(d)}</option>)}
          </select>
        </label>
      </div>
      <p className="muted small">
        {decision ? `Active filter: decision = ${label(decision)}` : "No filters active"} · newest decision first
        {data ? ` · ${data.total.toLocaleString()} transaction${data.total === 1 ? "" : "s"}` : ""}.
        Review and simulated-block decisions get a case asynchronously; allowed transactions have none.
      </p>
      {error ? <ErrorView error={error} onRetry={reload} /> : loading || !data ? <Loading what="transactions" /> :
        data.rows.length === 0 ? <Empty>No transactions match.</Empty> : (
          <>
            <div className="table-wrap">
              <table className="table">
                <thead><tr>
                  <th>Decided</th><th>Amount</th><th>Account</th><th>Category</th><th>Decision</th>
                  <th>Reasons</th><th>Fraud score</th><th>Case</th>
                </tr></thead>
                <tbody>
                  {data.rows.map((t) => (
                    <tr key={t.transaction_id}>
                      {/* Linked when a case exists, so it opens on narrow screens without scrolling sideways. */}
                      <td>{t.case_id
                        ? <Link to={`/cases/${t.case_id}`} state={{ from: `${location.pathname}${location.search}` }}
                                aria-label={`Case for transaction decided ${formatDate(t.decided_at)}`}>{formatDate(t.decided_at)}</Link>
                        : formatDate(t.decided_at)}</td>
                      <td className="num">{formatMoney(t)}</td>
                      <td><code>{t.account_id}</code></td>
                      <td>{t.merchant_category ?? "—"}</td>
                      <td><Badge value={t.decision} /></td>
                      <td className="small">{t.reason_codes.length ? t.reason_codes.join(", ") : <span className="muted">none</span>}</td>
                      <td className="num" title={t.model_status ?? "No model assessment recorded"}>{formatScore(t.fraud_probability)}</td>
                      <td>{t.case_id
                        ? <><Link to={`/cases/${t.case_id}`} state={{ from: `${location.pathname}${location.search}` }}>
                            View case</Link> <Badge value={t.case_status} /></>
                        : <span className="muted">{t.decision === "allow" ? "No case" : "Not created yet"}</span>}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            <div className="pager">
              <button type="button" disabled={page === 0} onClick={() => update("page", String(page - 1))}>Previous</button>
              <span>Page {page + 1} of {pages}</span>
              <button type="button" disabled={page + 1 >= pages} onClick={() => update("page", String(page + 1))}>Next</button>
            </div>
          </>
        )}
    </div>
  );
}
