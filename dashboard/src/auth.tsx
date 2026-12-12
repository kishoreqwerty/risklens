import { createContext, useCallback, useContext, useEffect, useMemo, useState, type ReactNode } from "react";
import { fetchIdentity, RiskLensApi, signInUrl, signOutSession } from "./api/client";
import type { AnalystIdentity, Role } from "./api/types";

/**
 * Analyst sessions (Phase 7). The analyst signs in with the organization's identity provider
 * (OpenID Connect); the API keeps the session server-side and sets an HttpOnly cookie that scripts
 * cannot read. The dashboard only learns who is signed in (GET /v1/whoami), the merchants they may
 * act for, their role there, and the CSRF token for state-changing requests. Nothing is written to
 * localStorage or sessionStorage. Every permission is enforced by the API; the UI only hides actions
 * the role cannot perform.
 */
export interface Session {
  identity: AnalystIdentity;
  merchantId: string;
  role: Role;
  api: RiskLensApi;
}

type Status = "loading" | "signed_out" | "signed_in";

interface AuthValue {
  status: Status;
  session: Session | null;
  /** why the analyst is signed out: SESSION_EXPIRED, NOT_SIGNED_IN or a sign-in error code */
  reason: string | null;
  signIn: () => void;
  signOut: () => Promise<void>;
  selectMerchant: (merchantId: string) => void;
  can: (permission: string) => boolean;
}

const AuthContext = createContext<AuthValue | null>(null);

function signInErrorFromUrl(): string | null {
  return new URLSearchParams(window.location.search).get("sign_in_error");
}

export function AuthProvider({ children, initial }: { children: ReactNode; initial?: { identity: AnalystIdentity; merchantId?: string; api?: RiskLensApi } }) {
  const [identity, setIdentity] = useState<AnalystIdentity | null>(initial?.identity ?? null);
  const [merchantId, setMerchantId] = useState<string | null>(initial?.merchantId ?? initial?.identity.memberships[0]?.merchant_id ?? null);
  const [status, setStatus] = useState<Status>(initial ? "signed_in" : "loading");
  const [reason, setReason] = useState<string | null>(initial ? null : signInErrorFromUrl());

  const expire = useCallback((code: string | null) => {
    setIdentity(null);
    setStatus("signed_out");
    setReason(code ?? "SESSION_EXPIRED");
  }, []);

  useEffect(() => {
    if (initial) return;
    let cancelled = false;
    fetchIdentity().then((found) => {
      if (cancelled) return;
      setIdentity(found);
      setMerchantId(found?.memberships[0]?.merchant_id ?? null);
      setStatus(found ? "signed_in" : "signed_out");
    }, () => {
      if (!cancelled) {
        setStatus("signed_out");
        setReason("API_UNREACHABLE");
      }
    });
    return () => { cancelled = true; };
  }, [initial]);

  const value = useMemo<AuthValue>(() => {
    const membership = identity?.memberships.find((m) => m.merchant_id === merchantId) ?? null;
    const session = identity && membership ? {
      identity, merchantId: membership.merchant_id, role: membership.role,
      api: initial?.api ?? new RiskLensApi({ merchantId: membership.merchant_id, csrfToken: identity.csrf_token, onUnauthorized: expire }),
    } : null;
    return {
      status, session, reason,
      signIn() {
        window.location.assign(signInUrl(`${window.location.pathname}${window.location.search.replace(/[?&]sign_in_error=[^&]*/, "")}` || "/"));
      },
      async signOut() {
        if (identity) await signOutSession(identity.csrf_token).catch(() => undefined);
        setIdentity(null);
        setStatus("signed_out");
        setReason("SIGNED_OUT");
      },
      selectMerchant(id: string) {
        setMerchantId(id);
      },
      can(permission: string) {
        return Boolean(session && identity?.permissions[session.role]?.includes(permission));
      },
    };
  }, [identity, merchantId, status, reason, expire, initial?.api]);
  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuth(): AuthValue {
  const value = useContext(AuthContext);
  if (!value) throw new Error("useAuth outside AuthProvider");
  return value;
}

export function useApi(): RiskLensApi {
  const { session } = useAuth();
  if (!session) throw new Error("Not signed in");
  return session.api;
}
