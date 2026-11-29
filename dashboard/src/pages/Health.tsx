import { useCallback, useEffect, useState } from "react";
import { useApi } from "../auth";

type Check = { state: "checking" } | { state: "ok"; body: string } | { state: "error"; message: string };

/** Only what the backend actually reports: /health/live and /health/ready. No invented metrics. */
export function Health() {
  const api = useApi();
  const [checks, setChecks] = useState<Record<"live" | "ready", Check>>({ live: { state: "checking" }, ready: { state: "checking" } });
  const check = useCallback(() => {
    for (const kind of ["live", "ready"] as const) {
      api.health(kind)
        .then((body) => setChecks((c) => ({ ...c, [kind]: { state: "ok", body: JSON.stringify(body) } })))
        .catch((e: Error) => setChecks((c) => ({ ...c, [kind]: { state: "error", message: e.message } })));
    }
  }, [api]);
  useEffect(check, [check]);
  const run = () => {
    setChecks({ live: { state: "checking" }, ready: { state: "checking" } });
    check();
  };
  return (
    <div>
      <div className="page-head"><h1>API status</h1><button type="button" onClick={run}>Check again</button></div>
      <p className="muted">These are the API's own health endpoints. The dashboard does not report other services or metrics.</p>
      <table className="table">
        <thead><tr><th>Endpoint</th><th>Meaning</th><th>Result</th></tr></thead>
        <tbody>
          <tr><td><code>/health/live</code></td><td>API process is running</td><td>{render(checks.live)}</td></tr>
          <tr><td><code>/health/ready</code></td><td>Database schema is reachable</td><td>{render(checks.ready)}</td></tr>
        </tbody>
      </table>
    </div>
  );
}

function render(check: Check) {
  if (check.state === "checking") return <span className="muted">Checking…</span>;
  if (check.state === "ok") return <span className="badge badge-ok">OK {check.body}</span>;
  return <span className="badge badge-danger">Failed: {check.message}</span>;
}
