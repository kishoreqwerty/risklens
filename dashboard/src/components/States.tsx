import type { ReactNode } from "react";
import { ApiError } from "../api/client";

export function Loading({ what }: { what: string }) {
  return <div className="state state-loading" role="status" aria-live="polite">Loading {what}…</div>;
}

export function ErrorView({ error, onRetry }: { error: unknown; onRetry?: () => void }) {
  const status = error instanceof ApiError ? error.status : null;
  const message = error instanceof Error ? error.message : String(error);
  return (
    <div className="state state-error" role="alert">
      <strong>{status === 404 ? "Not found for this merchant" : status === 401 ? "Not authorized" : "Something went wrong"}</strong>
      <p>{message}</p>
      {onRetry ? <button type="button" onClick={onRetry}>Try again</button> : null}
    </div>
  );
}

export function Empty({ children }: { children: ReactNode }) {
  return <div className="state state-empty">{children}</div>;
}

export function SyntheticNotice() {
  return (
    <div className="notice" role="note">
      Synthetic data · payment actions are simulated · signed in with a merchant API key (no individual analyst identity)
    </div>
  );
}
