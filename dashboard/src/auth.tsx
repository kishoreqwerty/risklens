import { createContext, useContext, useMemo, useState, type ReactNode } from "react";
import { RiskLensApi } from "./api/client";
import type { Whoami } from "./api/types";

/**
 * Local-development authentication: the analyst pastes a merchant API key. It is kept only in
 * React state (memory): reloading the page or signing out forgets it. Nothing is written to
 * localStorage, sessionStorage or cookies. The key identifies a merchant, not a person.
 */
interface Session {
  api: RiskLensApi;
  identity: Whoami;
}

interface AuthValue {
  session: Session | null;
  signIn: (apiKey: string) => Promise<void>;
  signOut: () => void;
}

const AuthContext = createContext<AuthValue | null>(null);

export function AuthProvider({ children, initial = null }: { children: ReactNode; initial?: Session | null }) {
  const [session, setSession] = useState<Session | null>(initial);
  const value = useMemo<AuthValue>(() => ({
    session,
    async signIn(apiKey: string) {
      const api = new RiskLensApi(apiKey.trim());
      const identity = await api.whoami();
      setSession({ api, identity });
    },
    signOut() {
      setSession(null);
    },
  }), [session]);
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
