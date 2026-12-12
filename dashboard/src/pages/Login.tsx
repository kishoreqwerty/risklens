import { useAuth } from "../auth";

const REASONS: Record<string, string> = {
  SESSION_EXPIRED: "Your session ended (signed out elsewhere, idle too long, or expired). Sign in again.",
  NOT_SIGNED_IN: "Sign in to continue.",
  SIGNED_OUT: "You are signed out.",
  API_UNREACHABLE: "The API could not be reached. Check that the backend is running.",
  PROVIDER_REFUSED: "The identity provider did not complete the sign-in.",
  INVALID_STATE: "That sign-in link expired or was already used. Start again.",
  INVALID_ID_TOKEN: "The identity provider's response could not be verified.",
  EMAIL_NOT_VERIFIED: "Your account needs a verified email address.",
  TOKEN_EXCHANGE_FAILED: "Sign-in could not be completed with the identity provider.",
  PROVIDER_UNREACHABLE: "The identity provider could not be reached.",
  SIGN_IN_NOT_CONFIGURED: "Analyst sign-in is not configured on this server.",
};

export function Login() {
  const { status, reason, signIn, session } = useAuth();
  const noMembership = status === "signed_in" && !session;
  return (
    <div className="login">
      <div className="card login-card" role="region" aria-label="Sign in">
        <h1>RiskLens analyst dashboard</h1>
        <p className="muted">
          Sign in with your organization account. Your role (viewer or analyst) is set per merchant by an
          administrator; every action you take is recorded under your name.
        </p>
        {noMembership ? <p className="error" role="alert">You are signed in but have no merchant membership. Ask an administrator for access.</p> : null}
        {reason && REASONS[reason] ? <p className={reason === "SIGNED_OUT" ? "muted" : "error"} role="alert">{REASONS[reason]}</p>
          : reason ? <p className="error" role="alert">Sign-in failed ({reason}).</p> : null}
        <button type="button" onClick={signIn} disabled={status === "loading"}>
          {status === "loading" ? "Checking session…" : "Sign in"}
        </button>
        <p className="muted small">All data is synthetic and all payment actions are simulated.</p>
      </div>
    </div>
  );
}
