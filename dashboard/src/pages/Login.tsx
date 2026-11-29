import { useState, type FormEvent } from "react";
import { ApiError } from "../api/client";
import { useAuth } from "../auth";

export function Login() {
  const { signIn } = useAuth();
  const [key, setKey] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  async function submit(event: FormEvent) {
    event.preventDefault();
    setBusy(true);
    setError(null);
    try {
      await signIn(key);
    } catch (caught) {
      setError(caught instanceof ApiError && caught.status === 401 ? "That API key was not accepted."
        : caught instanceof Error ? caught.message : "Sign-in failed");
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="login">
      <form onSubmit={submit} className="card login-card" aria-label="Sign in">
        <h1>RiskLens analyst dashboard</h1>
        <p className="muted">
          Local development sign-in. Paste a merchant API key from your local <code>.env</code>. The key stays in
          this tab's memory only: it is not saved, and reloading the page signs you out. It identifies a merchant,
          not an individual analyst.
        </p>
        <label htmlFor="api-key">Merchant API key</label>
        <input id="api-key" type="password" autoComplete="off" value={key} onChange={(e) => setKey(e.target.value)}
               required minLength={24} />
        {error ? <p className="error" role="alert">{error}</p> : null}
        <button type="submit" disabled={busy || key.trim().length < 24}>{busy ? "Signing in…" : "Sign in"}</button>
        <p className="muted small">All data is synthetic and all payment actions are simulated.</p>
      </form>
    </div>
  );
}
