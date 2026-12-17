import { useState } from "react";
import { Link } from "react-router-dom";
import { api } from "../api";
import { ErrorBox, Loading, SpendMeter, modeBadge, statusBadge } from "../components/common";
import { pct, pnlClass, shortHash, ts, usd } from "../fmt";
import { useAsync } from "../hooks";

/** Trade: every agent you have set up, with what is running now. */
export function Trade() {
  const configs = useAsync(() => api.configs(), [], 8000, "configs");
  const runs = useAsync(() => api.runs(), [], 8000, "runs");
  // Launched agents/jobs still alive — a continuous agent's per-wake runs all
  // finalize (completed/failed), so without this the fleet view never shows that
  // the agent itself is ongoing. A job is ongoing until it sets `finished_at`.
  const jobs = useAsync(() => api.jobs(), [], 8000, "jobs");
  // Model spend across all agents, against the server's daily cap (#107).
  const spend = useAsync(() => api.spend(), [], 8000, "spend");
  const sdk = useAsync(() => api.sdk(), [], undefined, "sdk");
  const ongoing = (jobs.data ?? []).filter((j) => !j.finished_at);
  // DB runs still marked running with no live job (orphaned after dashboard restart).
  const orphanRuns = (runs.data ?? []).filter(
    (r) =>
      r.status === "running" &&
      !ongoing.some(
        (j) =>
          j.run_id === r.run_id ||
          (j.run_ids ?? []).includes(r.run_id) ||
          j.label === r.agent_name ||
          (j.agent_names ?? []).includes(r.agent_name),
      ),
  );
  const [wakingId, setWakingId] = useState<string | null>(null);
  const [stoppingId, setStoppingId] = useState<string | null>(null);
  const [stopErr, setStopErr] = useState<string | null>(null);

  async function wakeJob(id: string) {
    setWakingId(id);
    try {
      await api.jobWake(id);
    } finally {
      setWakingId(null);
      jobs.reload();
    }
  }

  /** Per-agent Stop: a fleet job stops only this agent; the rest keep running. */
  async function stopAgent(id: string, agent: string) {
    setStopErr(null);
    setStoppingId(`${id}:${agent}`);
    try {
      await api.jobStop(id, agent);
    } catch (e) {
      setStopErr(e instanceof Error ? e.message : String(e));
    } finally {
      setStoppingId(null);
      jobs.reload();
      runs.reload();
    }
  }

  async function stopOrphan(runId: string) {
    setStopErr(null);
    setStoppingId(runId);
    try {
      await api.runStop(runId);
    } catch (e) {
      setStopErr(e instanceof Error ? e.message : String(e));
    } finally {
      setStoppingId(null);
      jobs.reload();
      runs.reload();
    }
  }

  return (
    <div>
      <div className="toolbar">
        <div>
          <h1>Trade</h1>
          <p className="subtitle">
            Your agents, one row per setup. Each result is that agent&apos;s own: agents here
            ran at different times under different settings, so they are not ranked against
            each other. To compare models, use <Link to="/benchmarks">Benchmark</Link>.
          </p>
        </div>
        <span className="spacer" />
        <Link className="btn btn-primary" to="/configure">
          New agent
        </Link>
      </div>

      {sdk.data?.behind ? <div className="errorbox">⚠ {sdk.data.detail}</div> : null}
      {spend.data ? (
        <div className="spend-banner">
          <SpendMeter
            label="Model spend today, all agents:"
            spent={spend.data.today_usd}
            cap={spend.data.daily_cap_usd}
          />
          <span className="muted">
            ${spend.data.last_hour_usd.toFixed(2)} in the last hour
            {spend.data.daily_cap_usd == null ? " · no daily cap set on the server" : ""}
          </span>
        </div>
      ) : null}
      {configs.error ? <ErrorBox message={configs.error} /> : null}
      {configs.loading && !configs.data ? <Loading what="configs" /> : null}
      {configs.data && configs.data.length === 0 ? (
        <div className="card muted">
          No agents yet. <Link to="/configure">Set one up →</Link>
        </div>
      ) : null}
      {configs.data && configs.data.length > 0 ? (
        <table>
          <thead>
            <tr>
              <th>Agent</th>
              <th>Archetype</th>
              <th>Mode</th>
              <th className="num">Runs</th>
              <th className="num">Trades</th>
              <th className="num">Win rate</th>
              <th className="num">Settled P&amp;L</th>
              <th>Config</th>
              <th />
            </tr>
          </thead>
          <tbody>
            {configs.data.map((c) => (
              <tr key={c.config_hash}>
                <td>{c.agent_name}</td>
                <td className="muted">{c.archetype}</td>
                <td>{modeBadge(c.mode)}</td>
                <td className="num">{c.runs}</td>
                <td className="num">{c.total_trades}</td>
                <td className="num">
                  {c.settled_trades
                    ? `${pct(c.win_rate)} (${c.won_trades}/${c.settled_trades} settled)`
                    : "—"}
                </td>
                <td className={`num ${pnlClass(c.last_pnl_usdc)}`}>{usd(c.last_pnl_usdc)}</td>
                <td className="muted mono">{shortHash(c.config_hash, 10)}</td>
                <td>
                  <Link to={`/runs/${c.last_run_id}`}>latest →</Link>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      ) : null}

      {ongoing.length > 0 || orphanRuns.length > 0 ? (
        <>
          <h2>Ongoing</h2>
          {stopErr ? <ErrorBox message={stopErr} /> : null}
          <table>
            <thead>
              <tr>
                <th>Started</th>
                <th>Agent</th>
                <th>Kind</th>
                <th>Mode</th>
                <th>Status</th>
                <th />
              </tr>
            </thead>
            <tbody>
              {ongoing.flatMap((j) =>
                (j.agent_names?.length ? j.agent_names : [j.label])
                  .filter((name) => !j.stopped_agents?.includes(name))
                  .map((name) => ({ j, name, key: `${j.job_id}:${name}` })),
              ).map(({ j, name, key }) => (
                <tr key={key}>
                  <td className="muted">{ts(j.started_at)}</td>
                  <td>{name}</td>
                  <td className="muted">{j.kind}</td>
                  <td>{j.mode ? modeBadge(j.mode) : "—"}</td>
                  <td>
                    {statusBadge(j.status === "idle" || j.status === "running" ? "ongoing" : j.status)}
                    {j.kind === "watch" ? (
                      <span className="muted">
                        {" "}
                        {j.status === "running"
                          ? "· evaluating"
                          : j.status === "stopping"
                            ? "· stopping"
                            : "· sleeping between wakes"}
                      </span>
                    ) : null}
                    <SpendMeter spent={j.spend_usd} cap={j.spend_cap_usd} />
                  </td>
                  <td>
                    <div className="row-actions">
                      {j.kind === "watch" && j.status !== "stopping" ? (
                        <button
                          className="btn"
                          disabled={wakingId === j.job_id}
                          title="Evaluate now instead of waiting for the next price-move/timer wake"
                          onClick={() => wakeJob(j.job_id)}
                        >
                          {wakingId === j.job_id ? "Waking…" : "Wake"}
                        </button>
                      ) : null}
                      <button
                        className="btn btn-danger"
                        disabled={stoppingId === key || j.status === "stopping"}
                        title="Stop this agent after the current step finishes"
                        onClick={() => void stopAgent(j.job_id, name)}
                      >
                        {stoppingId === key || j.status === "stopping" ? "Stopping…" : "Stop"}
                      </button>
                      {j.run_id ? (
                        <Link to={`/runs/${j.run_id}`}>latest →</Link>
                      ) : (
                        <span className="muted">queued</span>
                      )}
                    </div>
                  </td>
                </tr>
              ))}
              {orphanRuns.map((r) => (
                <tr key={r.run_id}>
                  <td className="muted">{ts(r.started_at)}</td>
                  <td>
                    {r.agent_name}{" "}
                    <span
                      className="muted"
                      title="This row is still marked running in the database, but this dashboard process has no worker for it — usually leftover after a restart."
                    >
                      (no worker)
                    </span>
                  </td>
                  <td className="muted">run</td>
                  <td>{modeBadge(r.mode)}</td>
                  <td>{statusBadge(r.status)}</td>
                  <td>
                    <div className="row-actions">
                      <button
                        className="btn btn-danger"
                        disabled={stoppingId === r.run_id}
                        title="Clear this stale row (no worker in this dashboard process)"
                        onClick={() => void stopOrphan(r.run_id)}
                      >
                        {stoppingId === r.run_id ? "Stopping…" : "Stop"}
                      </button>
                      <Link to={`/runs/${r.run_id}`}>open →</Link>
                    </div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </>
      ) : null}

      <h2>Recent runs</h2>
      {runs.error ? <ErrorBox message={runs.error} /> : null}
      {runs.loading && !runs.data ? <Loading what="runs" /> : null}
      {runs.data && runs.data.length > 0 ? (
        <table>
          <thead>
            <tr>
              <th>Started</th>
              <th>Agent</th>
              <th>Archetype</th>
              <th>Mode</th>
              <th>Status</th>
              <th className="num">P&amp;L</th>
              <th />
            </tr>
          </thead>
          <tbody>
            {runs.data.map((r) => (
              <tr key={r.run_id}>
                <td className="muted">{ts(r.started_at)}</td>
                <td>{r.agent_name}</td>
                <td className="muted">{r.archetype}</td>
                <td>{modeBadge(r.mode)}</td>
                <td>{statusBadge(r.status)}</td>
                <td className={`num ${pnlClass(r.final_pnl_usdc)}`}>{usd(r.final_pnl_usdc)}</td>
                <td>
                  <Link to={`/runs/${r.run_id}`}>open →</Link>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      ) : runs.data ? (
        <div className="muted pad">No runs.</div>
      ) : null}
    </div>
  );
}
