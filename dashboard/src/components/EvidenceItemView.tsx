import type { ReactNode } from "react";
import { evidenceLabel, formatDate, formatMoney, humanize } from "../format";
import { Badge } from "./Badge";

type Json = null | boolean | number | string | Json[] | { [key: string]: Json };

/** Money fields come in groups: <prefix>amount_minor, <prefix>amount_major, <prefix>currency. */
function moneyPrefixes(data: Record<string, Json>): string[] {
  return Object.keys(data).filter((k) => k.endsWith("amount_minor")).map((k) => k.slice(0, -"amount_minor".length));
}

function scalar(key: string, value: Json): ReactNode {
  if (value === null) return <span className="muted">Not available</span>;
  if (typeof value === "boolean") return value ? "Yes" : "No";
  if (typeof value === "string" && (key.endsWith("_at") || key === "decided_at") && !Number.isNaN(Date.parse(value))) {
    return formatDate(value);
  }
  // Text is rendered as a React text node, never as HTML.
  return String(value);
}

function Fields({ data, depth = 0 }: { data: Record<string, Json>; depth?: number }) {
  const prefixes = moneyPrefixes(data);
  const moneyKeys = new Set(prefixes.flatMap((p) => [`${p}amount_minor`, `${p}amount_major`, `${p}currency`, `${p}amount_major_note`]));
  const rows: Array<[string, ReactNode]> = prefixes.map((p) => [humanize(`${p}amount`), formatMoney({
    amount_minor: data[`${p}amount_minor`] as number | null, amount_major: (data[`${p}amount_major`] as string | null) ?? null,
    currency: (data[`${p}currency`] as string | null) ?? null })]);
  for (const [key, value] of Object.entries(data)) {
    if (moneyKeys.has(key)) continue;
    if (Array.isArray(value)) {
      rows.push([humanize(key), value.length === 0 ? <span className="muted">None</span>
        : value.every((v) => v === null || typeof v !== "object") ? value.map((v) => String(v)).join(", ")
          : depth < 2 ? <ul className="plain">{value.map((v, i) => <li key={i}>{v && typeof v === "object" && !Array.isArray(v)
            ? <Fields data={v} depth={depth + 1} /> : JSON.stringify(v)}</li>)}</ul> : `${value.length} items (see raw JSON)`]);
    } else if (value && typeof value === "object") {
      rows.push([humanize(key), depth < 2 ? <Fields data={value} depth={depth + 1} /> : "(see raw JSON)"]);
    } else {
      rows.push([humanize(key), scalar(key, value)]);
    }
  }
  return <dl className="facts evidence-fields">{rows.map(([k, v]) => <FieldRow key={k} name={k} value={v} />)}</dl>;
}

function FieldRow({ name, value }: { name: string; value: ReactNode }) {
  return <><dt>{name}</dt><dd>{value}</dd></>;
}

/**
 * One evidence item: a readable label (full ID kept in the tooltip and below), the snapshot kind
 * (decision-time snapshot vs retrieved now), common fields, and the exact saved JSON on demand.
 */
export function EvidenceItemView({ id, item }: { id: string; item: unknown }) {
  if (!item || typeof item !== "object") {
    return <div className="evidence-missing">Evidence <code>{id}</code> is not available in this snapshot.</div>;
  }
  const value = item as { snapshot?: string; data?: Json; note?: string | null };
  const data = value.data;
  return (
    <div className="evidence-item">
      <div className="evidence-head">
        <strong title={id}>{evidenceLabel(id)}</strong>
        {value.snapshot ? <Badge value={value.snapshot} title={value.snapshot === "decision_time"
          ? "Stored with the decision" : "Read when this evidence was retrieved; may include later arrivals"} /> : null}
      </div>
      <p className="muted small evidence-id">ID: <code>{id}</code></p>
      {value.note ? <p className="muted">{value.note}</p> : null}
      {data && typeof data === "object" && !Array.isArray(data) ? <Fields data={data} /> : null}
      <details className="raw">
        <summary>Raw JSON (exact saved evidence)</summary>
        <pre className="json">{JSON.stringify(value.data, null, 2)}</pre>
      </details>
    </div>
  );
}
