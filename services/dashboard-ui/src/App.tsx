import { Route, Routes } from "react-router-dom";
import { Layout } from "./components/Layout";
import { BenchmarkResults } from "./pages/BenchmarkResults";
import { Benchmarks } from "./pages/Benchmarks";
import { BenchmarkSetup } from "./pages/BenchmarkSetup";
import { ConfigureLaunch } from "./pages/ConfigureLaunch";
import { Credentials } from "./pages/Credentials";
import { History } from "./pages/History";
import { Home } from "./pages/Home";
import { Library } from "./pages/Library";
import { LivePanel } from "./pages/LivePanel";
import { RunDetail } from "./pages/RunDetail";
import { Trade } from "./pages/Trade";

export default function App() {
  return (
    <Routes>
      <Route path="/" element={<Layout />}>
        <Route index element={<Home />} />
        <Route path="benchmarks" element={<Benchmarks />} />
        <Route path="benchmarks/new" element={<BenchmarkSetup />} />
        <Route path="benchmarks/:benchmarkId" element={<BenchmarkResults />} />
        <Route path="trade" element={<Trade />} />
        <Route path="runs/:runId" element={<RunDetail />} />
        <Route path="live" element={<LivePanel />} />
        <Route path="configure" element={<ConfigureLaunch />} />
        <Route path="library" element={<Library />} />
        <Route path="history" element={<History />} />
        <Route path="credentials" element={<Credentials />} />
      </Route>
    </Routes>
  );
}
