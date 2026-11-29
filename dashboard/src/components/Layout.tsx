import { NavLink, Outlet } from "react-router-dom";
import { useAuth } from "../auth";
import { SyntheticNotice } from "./States";

export function Layout() {
  const { session, signOut } = useAuth();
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
          <span title={session?.identity.note}>Merchant: <strong>{session?.identity.merchant_id}</strong></span>
          <button type="button" className="link" onClick={signOut}>Sign out</button>
        </div>
      </header>
      <SyntheticNotice />
      <main className="content">
        <Outlet />
      </main>
    </div>
  );
}
