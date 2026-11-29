import { Link, useLocation, useSearchParams } from "react-router-dom";
import type { CaseView } from "../api/types";
import { useApi } from "../auth";
import { Badge } from "../components/Badge";
import { Empty, ErrorView, Loading } from "../components/States";
import { config } from "../config";
import { useAsync } from "../hooks/useAsync";
import { formatDate, formatMoney, label } from "../format";

const FILTERS = {
  status: ["open", "in_review", "escalated", "closed"],
  decision: ["review", "block"],
  disposition: ["unlabeled", "confirmed_fraud", "legitimate", "inconclusive"],
  investigation: ["none", "queued", "running", "completed", "incomplete", "failed"],
} as const;
const SORTS = { created_desc: "Newest first", created_asc: "Oldest first", amount_desc: "Amount: high to low",
  amount_asc: "Amount: low to high" } as const;

/** Queue filters, sort and page live in the URL, so opening a case and coming back keeps them. */
export function Queue() {
  const api = useApi();
  const location = useLocation();
  const [params, setParams] = useSearchParams();
  const page = Math.max(0, Number.parseInt(params.get("page") ?? "0", 10) || 0);
  const sort = (params.get("sort") ?? "created_desc") as keyof typeof SORTS;
  const query = params.toString();
  const { data, error, loading, reload } = useAsync<{ rows: CaseView[]; total: number }>(`cases:${query}`, (signal) => {
    const current = new URLSearchParams(query);
    return api.cases({
      status: current.get("status") ?? undefined, decision: current.get("decision") ?? undefined,
      disposition: current.get("disposition") ?? undefined, investigation: current.get("investigation") ?? undefined,
      sort: current.get("sort") ?? undefined, limit: config.pageSize,
      offset: Math.max(0, Number.parseInt(current.get("page") ?? "0", 10) || 0) * config.pageSize,
    }, signal);
  });

  function update(key: string, value: string) {
    const next = new URLSearchParams(params);
    if (value) next.set(key, value); else next.delete(key);
    if (key !== "page") next.delete("page");
    setParams(next);
  }

  const active = Object.keys(FILTERS).filter((k) => params.get(k));
  const pages = data ? Math.max(1, Math.ceil(data.total / config.pageSize)) : 1;

  return (
    <div>
      <div className="page-head"><h1>Case queue</h1></div>
      <div className="filters" role="group" aria-label="Filters">
        {(Object.keys(FILTERS) as Array<keyof typeof FILTERS>).map((key) => (
          <label key={key} className="inline">
            {key === "disposition" ? "Analyst label" : key === "investigation" ? "Investigation" : key === "status" ? "Case status" : "Decision"}
            <select aria-label={key} value={params.get(key) ?? ""} onChange={(e) => update(key, e.target.value)}>
              <option value="">Any</option>
              {FILTERS[key].map((v) => <option key={v} value={v}>{v === "none" ? "Not started" : label(v)}</option>)}
            </select>
          </label>
        ))}
        <label className="inline">Sort
          <select aria-label="sort" value={sort} onChange={(e) => update("sort", e.target.value)}>
            {Object.entries(SORTS).map(([k, v]) => <option key={k} value={k}>{v}</option>)}
          </select>
        </label>
        {active.length ? <button type="button" className="link" onClick={() => setParams(new URLSearchParams())}>Clear filters</button> : null}
      </div>
      <p className="muted small">
        {active.length ? `Active filters: ${active.map((k) => `${k} = ${label(params.get(k))}`).join(", ")}` : "No filters active"} ·
        {" "}{SORTS[sort]}{data ? ` · ${data.total.toLocaleString()} case${data.total === 1 ? "" : "s"}` : ""}
      </p>
      {error ? <ErrorView error={error} onRetry={reload} /> : loading || !data ? <Loading what="cases" /> :
        data.rows.length === 0 ? <Empty>No cases match these filters.</Empty> : (
          <>
            <div className="table-wrap">
              <table className="table">
                <thead><tr>
                  <th>Case created</th><th>Amount</th><th>Decision</th><th>Simulated action</th>
                  <th>Case status</th><th>Analyst label</th><th>Investigation</th><th></th>
                </tr></thead>
                <tbody>
                  {data.rows.map((c) => (
                    <tr key={c.case_id}>
                      {/* Also a link, so the case opens on narrow screens without scrolling to the last column. */}
                      <td><Link to={`/cases/${c.case_id}`} state={{ from: `${location.pathname}${location.search}` }}
                                aria-label={`View case created ${formatDate(c.created_at)}`}>{formatDate(c.created_at)}</Link></td>
                      <td className="num">{formatMoney(c)}</td>
                      <td><Badge value={c.decision} /></td>
                      <td><Badge value={c.simulated_action} /></td>
                      <td><Badge value={c.case_status} /></td>
                      <td><Badge value={c.analyst_disposition ?? "unlabeled"} /></td>
                      <td>
                        {c.latest_investigation ? <Badge value={c.latest_investigation.status} /> : <span className="muted">Not started</span>}
                        {c.latest_investigation?.provider === "fake" ? <> <Badge value="fake" title="Deterministic fake provider" /></> : null}
                      </td>
                      <td><Link to={`/cases/${c.case_id}`} state={{ from: `${location.pathname}${location.search}` }}>View case</Link></td>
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
