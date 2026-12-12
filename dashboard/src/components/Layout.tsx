import { NavLink, Outlet } from "react-router-dom";
import { useAuth } from "../auth";
import { SyntheticNotice } from "./States";

export function Layout() {
  const { session, signOut, selectMerchant } = useAuth();
  const memberships = session?.identity.memberships ?? [];
  return (
    <div className="app">
      <header className="topbar">
        <div className="brand">RiskLens <span className="brand-sub">analyst dashboard</span></div>
        <nav aria-label="Main">
          <NavLink to="/" end>Overview</NavLink>
          <NavLink to="/transactions">Transactions</NavLink>
          <NavLink to="/cases">Case queue</NavLink>
          <NavLink to="/health">API status</NavLink>
        </nav>
        <div className="who">
          <span title={session?.identity.issuer}>{session?.identity.email}</span>
          {memberships.length > 1 ? (
            <label className="inline">Merchant
              <select value={session?.merchantId} onChange={(e) => selectMerchant(e.target.value)}>
                {memberships.map((m) => <option key={m.merchant_id} value={m.merchant_id}>{m.merchant_id}</option>)}
              </select>
            </label>
          ) : <span>Merchant: <strong>{session?.merchantId}</strong></span>}
          <span className="badge" aria-label="Role">{session?.role}</span>
          <button type="button" className="link" onClick={() => { void signOut(); }}>Sign out</button>
        </div>
      </header>
      <SyntheticNotice />
      <main className="content">
        {/* keyed by merchant so switching merchants reloads every page's data */}
        <Outlet key={session?.merchantId} />
      </main>
    </div>
  );
}
