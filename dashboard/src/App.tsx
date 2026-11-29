import { Navigate, Route, Routes } from "react-router-dom";
import { useAuth } from "./auth";
import { Layout } from "./components/Layout";
import { CaseDetail } from "./pages/CaseDetail";
import { Health } from "./pages/Health";
import { Login } from "./pages/Login";
import { Overview } from "./pages/Overview";
import { Queue } from "./pages/Queue";
import { Transactions } from "./pages/Transactions";

export function App() {
  const { session } = useAuth();
  if (!session) return <Login />;
  return (
    <Routes>
      <Route element={<Layout />}>
        <Route index element={<Overview />} />
        <Route path="transactions" element={<Transactions />} />
        <Route path="cases" element={<Queue />} />
        <Route path="cases/:caseId" element={<CaseDetail />} />
        <Route path="health" element={<Health />} />
        <Route path="*" element={<Navigate to="/" replace />} />
      </Route>
    </Routes>
  );
}
