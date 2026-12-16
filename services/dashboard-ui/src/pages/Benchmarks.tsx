import { Link } from "react-router-dom";
import { api } from "../api";
import { benchmarkBadge, benchmarkStatus, TIPS } from "../benchmarkText";
import { Badge, ErrorBox, Loading, networkBadge } from "../components/common";
import { Tip } from "../components/Tip";
import { ts } from "../fmt";
import { useAsync } from "../hooks";

/** Every benchmark, newest first. */
export function Benchmarks() {
  const list = useAsync(() => api.benchmarks(), [], 8000, "benchmarks");
  return (
    <>
      <div className="toolbar">
        <div>
          <h1>Benchmark</h1>
          <p className="subtitle">
            Models compared on the <Tip text={TIPS.snapshot}>same markets</Tip> at the{" "}
            <Tip text={TIPS.samePrices}>same prices</Tip>, under one set of rules.
          </p>
        </div>
        <span className="spacer" />
        <Link className="btn btn-primary" to="/benchmarks/new">
          New benchmark
        </Link>
      </div>
      {list.error ? <ErrorBox message={list.error} /> : null}
      {list.loading && !list.data ? <Loading what="benchmarks" /> : null}
      {list.data && list.data.length === 0 ? (
        <div className="card muted">
          No benchmarks yet. <Link to="/benchmarks/new">Start the first one →</Link>
        </div>
      ) : null}
      {list.data && list.data.length > 0 ? (
        <table>
          <thead>
            <tr>
              <th>Benchmark</th>
              <th>Status</th>
              <th>Contestants</th>
              <th>Markets</th>
              <th>Started</th>
            </tr>
          </thead>
          <tbody>
            {list.data.map((b) => (
              <tr key={b.benchmark_id}>
                <td>
                  <Link to={`/benchmarks/${b.benchmark_id}`}>{b.name}</Link>
                </td>
                <td>
                  <Badge kind={benchmarkBadge(b.status)}>{benchmarkStatus(b)}</Badge>
                </td>
                <td>{b.contestants.map((c) => c.label).join(", ")}</td>
                <td>
                  {b.markets_total} {networkBadge(b.network)}
                </td>
                <td className="muted">{ts(b.started_at ?? b.created_at)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      ) : null}
    </>
  );
}
