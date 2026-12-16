import { Link } from "react-router-dom";
import { api } from "../api";
import { benchmarkBadge, benchmarkStatus, TIPS } from "../benchmarkText";
import { Badge, modeBadge, statusBadge } from "../components/common";
import { Tip } from "../components/Tip";
import { agoLabel, ts } from "../fmt";
import { useAsync } from "../hooks";

/** The first screen: the two things the product does, and what was done most recently. */
export function Home() {
  const benchmarks = useAsync(() => api.benchmarks(), [], 8000, "benchmarks");
  const configs = useAsync(() => api.configs(), [], 8000, "configs");
  const creds = useAsync(() => api.credentialsStatus(), [], undefined, "credentials:status");
  const noModelKey = creds.data ? !creds.data.openrouter_configured : false;
  const keyNote = noModelKey ? (
    <p className="warn-text">
      Needs an OpenRouter key to call models. <Link to="/credentials">Add it in Settings →</Link>
    </p>
  ) : null;
  const recentBenchmarks = (benchmarks.data ?? []).slice(0, 5);
  const recentAgents = (configs.data ?? []).slice(0, 5);

  return (
    <>
      <div className="grid-2 home-cards">
        <section className="card home-card">
          <h2>Benchmark</h2>
          <p>
            Find out which model trades better. Pick one or more models. They all get the{" "}
            <Tip text={TIPS.snapshot}>same set of markets</Tip> at the{" "}
            <Tip text={TIPS.samePrices}>same prices</Tip>, with{" "}
            <Tip text={TIPS.paper}>paper money</Tip>, and are scored when those markets{" "}
            <Tip text={TIPS.resolve}>resolve</Tip>. Use this whenever you want to compare.
          </p>
          {keyNote}
          <Link className="btn btn-primary" to="/benchmarks/new">
            Start a benchmark
          </Link>
        </section>
        <section className="card home-card">
          <h2>Trade</h2>
          <p>
            Run one agent your way. Choose a model, set its limits, and let it trade live
            markets with <Tip text={TIPS.paper}>paper money</Tip> or real money. Results are
            that agent&apos;s own and are not ranked against others.
          </p>
          {keyNote}
          <Link className="btn btn-primary" to="/configure">
            Set up an agent
          </Link>
        </section>
      </div>

      <div className="grid-2">
        <section>
          <h2>Recent benchmarks</h2>
          {recentBenchmarks.length === 0 ? (
            <div className="muted">None yet.</div>
          ) : (
            <table>
              <tbody>
                {recentBenchmarks.map((b) => (
                  <tr key={b.benchmark_id}>
                    <td>
                      <Link to={`/benchmarks/${b.benchmark_id}`}>{b.name}</Link>
                    </td>
                    <td>
                      <Badge kind={benchmarkBadge(b.status)}>{benchmarkStatus(b)}</Badge>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
          <p>
            <Link to="/benchmarks">All benchmarks →</Link>
          </p>
        </section>
        <section>
          <h2>Recent agents</h2>
          {recentAgents.length === 0 ? (
            <div className="muted">None yet.</div>
          ) : (
            <table>
              <tbody>
                {recentAgents.map((c) => (
                  <tr key={c.config_hash}>
                    <td>
                      <Link to={`/runs/${c.last_run_id}`}>{c.agent_name}</Link>
                    </td>
                    <td>
                      <span className="badge-group">
                        {modeBadge(c.mode)}
                        {statusBadge(c.last_status)}
                      </span>
                    </td>
                    <td className="muted" title={ts(c.last_started_at)}>
                      {agoLabel(c.last_started_at, Date.now())}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
          <p>
            <Link to="/trade">All agents →</Link>
          </p>
        </section>
      </div>
    </>
  );
}
