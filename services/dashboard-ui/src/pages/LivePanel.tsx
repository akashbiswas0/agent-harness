import { useEffect, useRef, useState } from "react";
import { Link, useLocation, useNavigate } from "react-router-dom";
import { api } from "../api";
import { CredentialSetup } from "../CredentialSetup";
import { ActionLine, ActivityFeed } from "../components/ActivityFeed";
import { TypedConfirmModal } from "../components/LaunchModals";
import {
  Badge,
  ErrorBox,
  Loading,
  SpendMeter,
  StatCard,
  modeBadge,
  networkBadge,
  statusBadge,
} from "../components/common";
import { agoLabel, endsAt, num, pnlClass, shortAddr, isUserStop, stopReason, ts, usd } from "../fmt";
import { useAsync, type AsyncState } from "../hooks";
import type {
  ActivityEvent,
  BookPosition,
  JobInfo,
  PositionBooks,
  RunSummary,
  SidecarStatus,
} from "../types";

const BOOKS_NET_KEY = "livePositionsNetwork";

function SidecarControl({ onChange }: { onChange: () => void }) {
  const status = useAsync<SidecarStatus>(() => api.sidecarStatus(), [], 4000, "sidecar:status");
  const nets = useAsync(() => api.sidecarNetworks(), [], 8000, "sidecar:networks");
  const [network, setNetwork] = useState<string>("testnet");
  const [allowTrades, setAllowTrades] = useState(false);
  const [msg, setMsg] = useState<string | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [showCreds, setShowCreds] = useState(false);

  // Default the selector to whatever chain the sidecar is already on; if it's down, fall
  // back to mainnet only when testnet has no creds (so the pre-selected option isn't a
  // disabled one the user can't start). Keyed on stable booleans so a poll refresh never
  // clobbers a manual choice.
  useEffect(() => {
    if (nets.data?.current_network) {
      setNetwork(nets.data.current_network);
    } else if (nets.data && !nets.data.testnet_configured && nets.data.mainnet_configured) {
      setNetwork("mainnet");
    }
  }, [nets.data?.current_network, nets.data?.testnet_configured, nets.data?.mainnet_configured]);

  async function act(fn: () => Promise<SidecarStatus>) {
    setBusy(true);
    setErr(null);
    setMsg(null);
    try {
      const r = await fn();
      setMsg(r.message ?? "done");
      status.reload();
      onChange();
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  }

  const s = status.data;
  const healthy = !!s?.healthy;
  const mainnetConfigured = nets.data?.mainnet_configured ?? false;
  const mainnetAllowed = nets.data?.mainnet_allowed ?? false;
  // Default testnet enabled until we positively learn it's unconfigured — never lock the
  // safe path out on a transient load/error (the launch gate is the authoritative guard).
  const testnetConfigured = nets.data?.testnet_configured ?? true;
  const startingMainnetTrades = network === "mainnet" && allowTrades;
  return (
    <div className="card">
      <div className="toolbar" style={{ marginBottom: msg || err ? 10 : 0 }}>
        <div>
          <div className="stat-label">Sidecar (chain access)</div>
          <div style={{ marginTop: 6 }}>
            {healthy ? (
              <Badge kind="ok">healthy</Badge>
            ) : s?.running ? (
              <Badge kind="running">starting…</Badge>
            ) : (
              <Badge kind="fail">offline</Badge>
            )}
            {nets.data?.current_network ? <> {networkBadge(nets.data.current_network)}</> : null}
            {s?.pid ? <span className="muted"> · pid {s.pid}</span> : null}
            {s?.base_url ? <span className="muted"> · {s.base_url}</span> : null}
          </div>
        </div>
        <span className="spacer" />
        <button className="btn" onClick={() => setShowCreds(true)} title="Set or update wallet / API keys">
          Credentials
        </button>
        {!healthy ? (
          <>
            <div className="field" style={{ marginBottom: 0, minWidth: 150 }}>
              <label>Network</label>
              <select value={network} onChange={(e) => setNetwork(e.target.value)}>
                <option value="testnet" disabled={!testnetConfigured}>
                  testnet{testnetConfigured ? "" : " — no creds"}
                </option>
                <option value="mainnet" disabled={!mainnetConfigured}>
                  mainnet{mainnetConfigured ? "" : " — no creds"}
                </option>
              </select>
            </div>
            <label
              className="muted"
              style={{ display: "flex", alignItems: "center", gap: 6 }}
              title="Permit real /trade. Required for live trading; leave off for read-only balances."
            >
              <input
                type="checkbox"
                style={{ width: "auto", boxShadow: "none" }}
                checked={allowTrades}
                onChange={(e) => setAllowTrades(e.target.checked)}
              />
              allow trades
            </label>
            <button
              className={startingMainnetTrades ? "btn btn-danger" : "btn btn-primary"}
              disabled={busy}
              onClick={() => {
                if (
                  startingMainnetTrades &&
                  !window.confirm(
                    "Start the sidecar on MAINNET with trading enabled? This arms the chain-access " +
                      "process for REAL-money trades.",
                  )
                ) {
                  return;
                }
                act(() => api.sidecarStart(allowTrades, network));
              }}
            >
              {startingMainnetTrades ? "Start (MAINNET, real money)" : "Start sidecar"}
            </button>
          </>
        ) : (
          <button className="btn" disabled={busy} onClick={() => act(() => api.sidecarStop())}>
            Stop sidecar
          </button>
        )}
      </div>
      {startingMainnetTrades && !mainnetAllowed ? (
        <div className="errorbox">
          ⚠ Mainnet trades need <span className="mono">ALLOW_MAINNET=1</span> in the server env —
          the sidecar will reject /trade otherwise.
        </div>
      ) : null}
      {msg ? <div className="muted">{msg}</div> : null}
      {err ? <ErrorBox message={err} /> : null}
      {showCreds ? (
        <div className="modal-backdrop scroll" onClick={() => setShowCreds(false)}>
          <div onClick={(e) => e.stopPropagation()}>
            <CredentialSetup
              initialNetwork={nets.data?.current_network ?? network}
              onClose={() => setShowCreds(false)}
              onSaved={() => {
                // Pick up newly-configured networks in the selector + the mainnet-allowed hint.
                nets.reload();
                status.reload();
              }}
            />
          </div>
        </div>
      ) : null}
    </div>
  );
}

function JobRow({
  job,
  runById,
  onWake,
}: {
  job: JobInfo;
  runById: Map<string, RunSummary>;
  onWake: (id: string) => Promise<void>;
}) {
  const [open, setOpen] = useState(false);
  const [waking, setWaking] = useState(false);
  const history = job.run_ids ?? [];
  const isWatch = job.kind === "watch";
  // A continuous agent makes one run per wake; >1 means there's a history to expand.
  const canExpand = isWatch && history.length > 1;
  // Alive job — one-shot or continuous — until finished_at is set.
  const isAlive = !job.finished_at;
  const canWake = isWatch && isAlive && job.status !== "stopping";

  return (
    <>
      <tr>
        <td className="muted">{ts(job.started_at)}</td>
        <td>{job.kind}</td>
        <td>{job.label}</td>
        <td>{job.mode ? modeBadge(job.mode) : "—"}</td>
        <td>
          {statusBadge(job.status)}
          {isAlive && job.ends_at ? <div className="muted">{endsAt(job.ends_at)}</div> : null}
          <SpendMeter spent={job.spend_usd} cap={job.spend_cap_usd} />
          {job.stop_reason ? <div className="warn-text">{job.stop_reason}</div> : null}
          {job.error ? (
            <div className={isUserStop(job.error) ? "muted" : "neg"}>
              {stopReason(job.error) ?? job.error}
            </div>
          ) : null}
          {!job.error && job.last_wake_error ? (
            <div className="warn-text" title="The agent is still running; its last wake failed and it will retry.">
              ⚠ last wake: {job.last_wake_error}
            </div>
          ) : null}
        </td>
        <td>
          {job.run_id ? (
            <Link to={`/runs/${job.run_id}`}>{isWatch ? "latest →" : "open →"}</Link>
          ) : (
            "—"
          )}
          {canExpand ? (
            <button
              className="linkbtn"
              onClick={() => setOpen((o) => !o)}
              title="Show every decision this continuous agent made across wakes"
            >
              {history.length} decisions {open ? "▾" : "▸"}
            </button>
          ) : null}
        </td>
        <td>
          {canWake ? (
            <div className="row-actions">
              {canWake ? (
                <button
                  className="btn"
                  disabled={waking}
                  title="Evaluate now instead of waiting for the next price-move/timer wake"
                  onClick={async () => {
                    setWaking(true);
                    try {
                      await onWake(job.job_id);
                    } finally {
                      setWaking(false);
                    }
                  }}
                >
                  {waking ? "Waking…" : "Wake"}
                </button>
              ) : null}
            </div>
          ) : null}
        </td>
      </tr>
      {open ? (
        <tr>
          <td colSpan={7}>
            <ol className="wake-list">
              {history
                .map((rid, i) => ({ rid, wake: i + 1 }))
                .reverse()
                .map(({ rid, wake }) => {
                  const r = runById.get(rid);
                  return (
                    <li key={rid}>
                      <span className="muted">wake {wake}</span>
                      {r ? <span className="muted"> · {ts(r.started_at)}</span> : null}
                      {r ? <> · {statusBadge(r.status)}</> : null}
                      {r && r.final_pnl_usdc != null ? (
                        <span className={pnlClass(r.final_pnl_usdc)}> · {usd(r.final_pnl_usdc)}</span>
                      ) : null}{" "}
                      <Link to={`/runs/${rid}`}>open →</Link>
                    </li>
                  );
                })}
            </ol>
          </td>
        </tr>
      ) : null}
    </>
  );
}

function positionState(p: BookPosition) {
  if (p.market_available === false) return <Badge kind="muted">market unavailable</Badge>;
  if (p.redeemable) return <Badge kind="ok">redeemable</Badge>;
  if (p.liquidatable) return <Badge kind="idle">liquidatable</Badge>;
  if (p.won === false) return <Badge kind="muted">resolved · lost</Badge>;
  if (p.source === "store") return <Badge kind="muted">from trade history</Badge>;
  return <Badge kind="muted">{p.market_status ?? "—"}</Badge>;
}

function PositionRow({
  pos,
  network,
  allPositions,
  showAgent,
  actionsEnabled,
  onDone,
}: {
  pos: BookPosition;
  network?: string | null;
  allPositions: BookPosition[];
  showAgent?: boolean;
  actionsEnabled: boolean;
  onDone: () => void;
}) {
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const isMainnet = network === "mainnet";
  const canAct = actionsEnabled && (pos.redeemable || pos.liquidatable);

  async function act(kind: "redeem" | "liquidate") {
    const label = kind === "redeem" ? "Redeem" : "Liquidate";
    const real = isMainnet ? " on MAINNET — this spends/moves REAL money" : "";
    if (!window.confirm(`${label} this position${real}? It submits an on-chain transaction.`)) {
      return;
    }
    setBusy(true);
    setErr(null);
    try {
      if (kind === "redeem") {
        await api.redeem(pos.market_address);
      } else {
        const outcomes = Array.from(
          new Set(
            allPositions
              .filter((p) => p.market_address === pos.market_address)
              .map((p) => p.outcome_idx),
          ),
        );
        await api.liquidate(pos.market_address, outcomes);
      }
      onDone();
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  }

  const label = pos.market_question ?? pos.market_address;
  const display = pos.market_question
    ? pos.market_question.length > 48
      ? pos.market_question.slice(0, 47) + "…"
      : pos.market_question
    : pos.market_address;
  return (
    <tr>
      {showAgent ? (
        <td className="muted">{pos.agent_name ?? "Unattributed"}</td>
      ) : null}
      <td className="mono" title={label}>
        {pos.market_url ? (
          <a href={pos.market_url} target="_blank" rel="noreferrer">
            {display}
          </a>
        ) : (
          display
        )}
        {pos.market_available === false ? (
          <div className="muted" style={{ fontFamily: "inherit", fontSize: 12, marginTop: 4 }}>
            Not found on the current factory; wallet shares may remain visible, but cannot be
            redeemed here.
          </div>
        ) : null}
      </td>
      <td>{pos.outcome_label ?? `#${pos.outcome_idx}`}</td>
      <td className="num">{num(pos.shares, 4)}</td>
      <td className="num">{usd(pos.value_usdc)}</td>
      <td>{positionState(pos)}</td>
      <td>
        {canAct && pos.redeemable ? (
          <button
            className={isMainnet ? "btn btn-danger" : "btn"}
            disabled={busy}
            onClick={() => act("redeem")}
          >
            {busy ? "…" : "Redeem"}
          </button>
        ) : canAct && pos.liquidatable ? (
          <button
            className={isMainnet ? "btn btn-danger" : "btn"}
            disabled={busy}
            onClick={() => act("liquidate")}
          >
            {busy ? "…" : "Liquidate"}
          </button>
        ) : null}
        {err ? <ErrorBox message={err} /> : null}
      </td>
    </tr>
  );
}

interface AgentRow {
  name: string;
  job?: JobInfo;
  run?: RunSummary;          // the in-flight run, when one is evaluating right now
  network?: string | null;
  mode?: string | null;
  archetype?: string | null;
  status: string;
  last?: ActivityEvent;
  openRunId?: string | null;
}

/** One row per alive agent: alive jobs (one-shot, continuous, or each member of a batch)
 *  plus any run still marked running with no worker (left over after a restart). */
function buildAgentRows(
  aliveJobs: JobInfo[],
  liveRuns: RunSummary[],
  runById: Map<string, RunSummary>,
  events: ActivityEvent[],
): AgentRow[] {
  const latest = new Map<string, ActivityEvent>();
  for (const ev of events) if (!latest.has(ev.agent_name)) latest.set(ev.agent_name, ev);

  const rows: AgentRow[] = [];
  const seen = new Set<string>();
  for (const job of aliveJobs) {
    const names = job.agent_names?.length ? job.agent_names : [job.label];
    for (const name of names) {
      if (seen.has(name)) continue;
      seen.add(name);
      const run = liveRuns.find((r) => r.agent_name === name);
      const agentStopped = job.stopped_agents?.includes(name) ?? false;
      if (agentStopped && !run) continue;
      const known = run ?? (names.length === 1 && job.run_id ? runById.get(job.run_id) : undefined);
      const last = latest.get(name);
      const status =
        job.status === "stopping" || agentStopped ? "stopping" : run ? "running" : job.status;
      rows.push({
        name,
        job,
        run,
        network: known?.network ?? last?.network,
        mode: known?.mode ?? job.mode ?? last?.mode,
        archetype: known?.archetype ?? last?.archetype,
        status,
        last,
        openRunId: run?.run_id ?? job.run_id ?? last?.run_id,
      });
    }
  }
  for (const run of liveRuns) {
    if (seen.has(run.agent_name)) continue;
    seen.add(run.agent_name);
    rows.push({
      name: run.agent_name,
      run,
      network: run.network,
      mode: run.mode,
      archetype: run.archetype,
      status: "running",
      last: latest.get(run.agent_name),
      openRunId: run.run_id,
    });
  }
  return rows;
}

function AgentsTable({
  rows,
  nowMs,
  stoppingIds,
  onStopRun,
  onStopJob,
  onWake,
}: {
  rows: AgentRow[];
  nowMs: number;
  stoppingIds: Set<string>;
  onStopRun: (runId: string) => void;
  onStopJob: (jobId: string, agent: string) => void;
  onWake: (jobId: string) => Promise<void>;
}) {
  const [waking, setWaking] = useState<string | null>(null);
  if (!rows.length) return <div className="muted pad">No agents are running.</div>;
  return (
    <table className="agents-table">
      <thead>
        <tr>
          <th>Agent</th>
          <th>Where</th>
          <th>Status</th>
          <th>Latest action</th>
          <th />
        </tr>
      </thead>
      <tbody>
        {rows.map((r) => {
          const stopping =
            r.status === "stopping" ||
            (r.run ? stoppingIds.has(r.run.run_id) : false) ||
            stoppingIds.has(r.name);
          const canWake = r.job?.kind === "watch" && r.status !== "stopping";
          return (
            <tr key={r.name}>
              <td>
                <div className="agent-name">{r.name}</div>
                <div className="muted small">
                  {r.archetype ?? "—"}
                  {!r.job ? (
                    <span title="Marked running in the database, but this dashboard has no worker for it — usually left over after a restart. Stop clears it.">
                      {" "}
                      · no worker
                    </span>
                  ) : null}
                </div>
              </td>
              <td className="where-cell">
                {networkBadge(r.network) ?? <span className="muted">—</span>}{" "}
                {r.mode ? modeBadge(r.mode) : null}
              </td>
              <td>
                {statusBadge(r.status)}
                {r.job ? <SpendMeter spent={r.job.spend_usd} cap={r.job.spend_cap_usd} /> : null}
                {r.job?.last_wake_error ? (
                  <div className="warn-text small" title={r.job.last_wake_error}>
                    ⚠ last wake failed
                  </div>
                ) : null}
              </td>
              <td className="latest-cell">
                {r.last ? (
                  <>
                    <ActionLine ev={r.last} compact />
                    <div className="muted small">{agoLabel(r.last.timestamp, nowMs)}</div>
                  </>
                ) : (
                  <span className="muted">no decision yet</span>
                )}
              </td>
              <td>
                <div className="row-actions">
                  {canWake && r.job ? (
                    <button
                      className="btn"
                      disabled={waking === r.job.job_id}
                      title="Evaluate now instead of waiting for the next price-move/timer wake"
                      onClick={async () => {
                        setWaking(r.job!.job_id);
                        try {
                          await onWake(r.job!.job_id);
                        } finally {
                          setWaking(null);
                        }
                      }}
                    >
                      {waking === r.job.job_id ? "Waking…" : "Wake"}
                    </button>
                  ) : null}
                  <button
                    className="btn btn-danger"
                    disabled={stopping}
                    title={
                      r.job
                        ? "Stop this agent after the current step finishes"
                        : "Clear this stale row (no worker in this dashboard process)"
                    }
                    onClick={() => (r.run ? onStopRun(r.run.run_id) : r.job && onStopJob(r.job.job_id, r.name))}
                  >
                    {stopping ? "Stopping…" : "Stop"}
                  </button>
                  {r.openRunId ? <Link to={`/runs/${r.openRunId}`}>open →</Link> : null}
                  {r.openRunId ? (
                    <Link
                      to={`/runs/${r.openRunId}#journal`}
                      title="What this agent has learned from its resolved bets"
                    >
                      journal
                    </Link>
                  ) : null}
                </div>
              </td>
            </tr>
          );
        })}
      </tbody>
    </table>
  );
}

function filterPositions(rows: BookPosition[], agentFilter: string): BookPosition[] {
  if (agentFilter === "all") return rows;
  if (agentFilter === "__unattributed__") return rows.filter((r) => !r.agent_name);
  return rows.filter((r) => r.agent_name === agentFilter);
}

function groupByAgent(rows: BookPosition[]): { agent: string; rows: BookPosition[] }[] {
  const order: string[] = [];
  const map = new Map<string, BookPosition[]>();
  for (const r of rows) {
    const key = r.agent_name ?? "Unattributed";
    if (!map.has(key)) {
      map.set(key, []);
      order.push(key);
    }
    map.get(key)!.push(r);
  }
  const scored = order.map((agent) => {
    const list = map.get(agent)!;
    const value = list.reduce((s, p) => s + (p.value_usdc ?? 0), 0);
    return { agent, rows: list, value };
  });
  scored.sort((a, b) => {
    if (a.agent === "Unattributed") return 1;
    if (b.agent === "Unattributed") return -1;
    return b.value - a.value || a.agent.localeCompare(b.agent);
  });
  return scored.map(({ agent, rows: r }) => ({ agent, rows: r }));
}

function PositionsBook({
  title,
  emptyHint,
  rows,
  network,
  showAgentCol,
  actionsEnabled,
  onDone,
}: {
  title: string;
  emptyHint: string;
  rows: BookPosition[];
  network: string;
  showAgentCol: boolean;
  actionsEnabled: boolean;
  onDone: () => void;
}) {
  const [collapsed, setCollapsed] = useState<Set<string>>(() => new Set());
  const groups = groupByAgent(rows);
  const total = rows.reduce((s, p) => s + (p.value_usdc ?? 0), 0);

  function toggle(agent: string) {
    setCollapsed((prev) => {
      const next = new Set(prev);
      if (next.has(agent)) next.delete(agent);
      else next.add(agent);
      return next;
    });
  }

  return (
    <div className="positions-book">
      <div className="toolbar" style={{ marginBottom: 8 }}>
        <h3 style={{ margin: 0 }}>
          {title}{" "}
          <span className="muted">
            ({rows.length}
            {rows.length ? ` · ${usd(total)}` : ""})
          </span>
        </h3>
      </div>
      {!rows.length ? (
        <div className="muted pad">{emptyHint}</div>
      ) : (
        groups.map(({ agent, rows: groupRows }) => {
          const open = !collapsed.has(agent);
          const gVal = groupRows.reduce((s, p) => s + (p.value_usdc ?? 0), 0);
          return (
            <div key={agent} className="agent-pos-group">
              <button
                type="button"
                className="agent-pos-head"
                onClick={() => toggle(agent)}
                aria-expanded={open}
              >
                <span className="mono">{open ? "▾" : "▸"}</span> {agent}
                <span className="muted">
                  {" "}
                  · {groupRows.length} · {usd(gVal)}
                </span>
              </button>
              {open ? (
                <table>
                  <thead>
                    <tr>
                      {showAgentCol ? <th>Agent</th> : null}
                      <th>Market</th>
                      <th>Outcome</th>
                      <th className="num">Shares</th>
                      <th className="num">Value</th>
                      <th>State</th>
                      <th />
                    </tr>
                  </thead>
                  <tbody>
                    {groupRows.map((p, i) => (
                      <PositionRow
                        key={`${p.mode}-${p.market_address}-${p.outcome_idx}-${p.agent_name ?? "_"}-${i}`}
                        pos={p}
                        network={network}
                        allPositions={groupRows}
                        showAgent={showAgentCol}
                        actionsEnabled={actionsEnabled}
                        onDone={onDone}
                      />
                    ))}
                  </tbody>
                </table>
              ) : null}
            </div>
          );
        })
      )}
    </div>
  );
}

function PositionsPanel({
  booksNet,
  setBooksNet,
  books,
  onReload,
}: {
  booksNet: "mainnet" | "testnet";
  setBooksNet: (n: "mainnet" | "testnet") => void;
  books: AsyncState<PositionBooks>;
  onReload: () => void;
}) {
  const [agentFilter, setAgentFilter] = useState("all");
  const [nowMs, setNowMs] = useState(() => Date.now());
  useEffect(() => {
    const id = setInterval(() => setNowMs(Date.now()), 1000);
    return () => clearInterval(id);
  }, []);

  const data = books.data;
  const sync = data?.sync_status;
  const mismatch =
    data?.sidecar_network && data.sidecar_network !== booksNet ? data.sidecar_network : null;

  useEffect(() => {
    // Reset agent filter when network tab changes (agent set differs).
    setAgentFilter("all");
  }, [booksNet]);

  const liveRows = filterPositions(data?.live ?? [], agentFilter);
  const paperRows = filterPositions(data?.paper ?? [], agentFilter);
  // Agent is shown in group headers; skip redundant per-row Agent column.
  const showAgentCol = false;
  const actionsEnabled = sync === "on_chain";

  return (
    <div className="card positions-panel">
      <div className="toolbar" style={{ marginBottom: 12 }}>
        <div className="net-tabs" role="tablist" aria-label="Network">
          {(["mainnet", "testnet"] as const).map((n) => (
            <button
              key={n}
              type="button"
              role="tab"
              aria-selected={booksNet === n}
              className={`net-tab${booksNet === n ? " active" : ""}${n === "mainnet" ? " mainnet" : ""}`}
              onClick={() => setBooksNet(n)}
            >
              {n === "mainnet" ? "Mainnet" : "Testnet"}
            </button>
          ))}
        </div>
        <span className="spacer" />
        <span className="muted" title={data?.fetched_at ?? ""}>
          Updated {agoLabel(data?.fetched_at, nowMs)}
        </span>
        <button className="btn" disabled={books.refreshing} onClick={() => onReload()}>
          {books.refreshing ? "Refreshing…" : "Refresh"}
        </button>
      </div>

      {books.error ? <ErrorBox message={books.error} /> : null}
      {books.loading && !data ? <Loading what="positions" /> : null}

      {data ? (
        <>
          {sync === "history_only" ? (
            <div className={`sync-banner${mismatch ? " warn" : ""}`}>
              {mismatch
                ? `Sidecar is on ${mismatch} — showing ${booksNet} live book from trade history. Switch the sidecar to ${booksNet} for on-chain sync and redeem.`
                : data.sidecar_network
                  ? `Sidecar is up on ${booksNet} but its on-chain positions read failed this refresh — showing the live book from trade history until the next refresh.`
                  : `Sidecar unreachable — showing ${booksNet} live book from trade history.`}
            </div>
          ) : (
            <div className="sync-banner ok">On-chain sync · {networkBadge(booksNet)}</div>
          )}

          <div className="grid-stats" style={{ marginTop: 12 }}>
            <StatCard
              label="Wallet"
              value={
                data.wallet_address ? (
                  <span className="mono" title={data.wallet_address}>
                    {shortAddr(data.wallet_address)}
                  </span>
                ) : (
                  <span className="muted">—</span>
                )
              }
              small
            />
            <StatCard
              label="ETH (gas)"
              value={data.eth != null ? num(data.eth, 4) : "—"}
              small
            />
            <StatCard
              label="USDC"
              value={data.token != null ? usd(data.token) : "—"}
              small
            />
            <StatCard
              label="Sync"
              value={sync === "on_chain" ? "on-chain" : "history only"}
              small
              tone={sync === "on_chain" ? "" : "neg"}
            />
          </div>

          <div className="field" style={{ maxWidth: 280, marginTop: 12 }}>
            <label>Agent</label>
            <select value={agentFilter} onChange={(e) => setAgentFilter(e.target.value)}>
              <option value="all">All agents</option>
              {(data.agents ?? []).map((a) => (
                <option
                  key={a.name}
                  value={a.name === "Unattributed" ? "__unattributed__" : a.name}
                >
                  {a.name}
                  {a.live_count || a.paper_count
                    ? ` (${a.live_count}L / ${a.paper_count}P)`
                    : ""}
                </option>
              ))}
            </select>
          </div>

          <PositionsBook
            title="Live positions"
            emptyHint={
              sync === "history_only"
                ? `No live positions on ${booksNet} in trade history.`
                : `No live positions on ${booksNet}.`
            }
            rows={liveRows}
            network={booksNet}
            showAgentCol={showAgentCol}
            actionsEnabled={actionsEnabled}
            onDone={onReload}
          />
          <PositionsBook
            title="Paper positions"
            emptyHint={`No paper positions on ${booksNet}.`}
            rows={paperRows}
            network={booksNet}
            showAgentCol={showAgentCol}
            actionsEnabled={false}
            onDone={onReload}
          />
        </>
      ) : null}
    </div>
  );
}

export function LivePanel() {
  const location = useLocation();
  const navigate = useNavigate();
  const [launchFlash, setLaunchFlash] = useState<string | null>(null);
  useEffect(() => {
    const flash = (location.state as { flash?: string } | null)?.flash;
    if (!flash) return;
    setLaunchFlash(flash);
    navigate("/live", { replace: true, state: null });
  }, [location.state, navigate]);

  // A blocked launch links here with `focus: "sidecar"`: land on the Start sidecar card.
  const sidecarRef = useRef<HTMLHeadingElement>(null);
  useEffect(() => {
    if ((location.state as { focus?: string } | null)?.focus !== "sidecar") return;
    sidecarRef.current?.scrollIntoView({ block: "start" });
    navigate("/live", { replace: true, state: null });
  }, [location.state, navigate]);

  const [booksNet, setBooksNet] = useState<"mainnet" | "testnet">(() => {
    try {
      const v = localStorage.getItem(BOOKS_NET_KEY);
      return v === "mainnet" || v === "testnet" ? v : "testnet";
    } catch {
      return "testnet";
    }
  });
  function chooseNet(n: "mainnet" | "testnet") {
    setBooksNet(n);
    try {
      localStorage.setItem(BOOKS_NET_KEY, n);
    } catch {
      /* ignore */
    }
  }

  // Books poll faster than balances alone — attribution + paper need freshness.
  const books = useAsync(
    () => api.liveBooks(booksNet),
    [booksNet],
    9000,
    `live:books:${booksNet}`,
  );
  const live = useAsync(() => api.liveRuns(), [], 5000, "live:runs");
  const jobs = useAsync(() => api.jobs(), [], 3000, "jobs");
  const runs = useAsync(() => api.runs(), [], 5000, "runs");
  // The detached background fleet daemon lives outside this process's job list, so it
  // needs its own status poll — otherwise an idle fleet is invisible (and unstoppable) here.
  const watch = useAsync(() => api.watchStatus(), [], 5000, "watch:status");
  const feed = useAsync<ActivityEvent[]>(() => api.activity(120), [], 2500, "activity");
  const runById = new Map((runs.data ?? []).map((r) => [r.run_id, r]));
  const [nowMs, setNowMs] = useState(() => Date.now());
  useEffect(() => {
    const id = setInterval(() => setNowMs(Date.now()), 5000);
    return () => clearInterval(id);
  }, []);

  const [stoppingIds, setStoppingIds] = useState<Set<string>>(new Set());
  const [stoppingAll, setStoppingAll] = useState(false);
  const [confirmStopAll, setConfirmStopAll] = useState(false);
  const [stopErr, setStopErr] = useState<string | null>(null);

  const aliveJobs = (jobs.data ?? []).filter((j) => !j.finished_at);
  const liveRuns = live.data ?? [];
  const stoppableCount = Math.max(aliveJobs.length, liveRuns.length);
  const agentRows = buildAgentRows(aliveJobs, liveRuns, runById, feed.data ?? []);

  function reloadBooks() {
    books.reload();
  }

  /** Per-agent Stop for a fleet member with no run row yet: stops only that agent. */
  async function stopJobAgent(id: string, agent: string) {
    setStopErr(null);
    setStoppingIds((prev) => new Set(prev).add(agent));
    try {
      await api.jobStop(id, agent);
    } catch (e) {
      setStopErr(e instanceof Error ? e.message : String(e));
    } finally {
      setStoppingIds((prev) => {
        const next = new Set(prev);
        next.delete(agent);
        return next;
      });
      jobs.reload();
      live.reload();
    }
  }

  /** Prefer run-id stop so orphaned DB rows (no live job after restart) clear too. */
  async function stopRun(runId: string) {
    setStopErr(null);
    setStoppingIds((prev) => new Set(prev).add(runId));
    try {
      const r = await api.runStop(runId);
      // A background-fleet agent or an orphan row: say what happened instead of letting
      // the row just blink out.
      if (r.mode !== "signal" && r.message) setStopErr(r.message);
    } catch (e) {
      setStopErr(e instanceof Error ? e.message : String(e));
    } finally {
      setStoppingIds((prev) => {
        const next = new Set(prev);
        next.delete(runId);
        return next;
      });
      jobs.reload();
      live.reload();
      watch.reload();
    }
  }

  async function stopAll() {
    setConfirmStopAll(false);
    setStopErr(null);
    setStoppingAll(true);
    try {
      const r = await api.stopAllAgents();
      // Surface the outcome — especially force-clears of jobs that had no stop Event.
      if (r.message) setStopErr(r.message);
    } catch (e) {
      setStopErr(e instanceof Error ? e.message : String(e));
    } finally {
      setStoppingAll(false);
      setStoppingIds(new Set());
      jobs.reload();
      live.reload();
      watch.reload();
    }
  }

  async function wakeJob(id: string) {
    try {
      await api.jobWake(id);
    } finally {
      jobs.reload();
    }
  }

  return (
    <div>
      <h1>Live</h1>
      <p className="subtitle">What your agents are doing right now, and the chain connection they use.</p>

      {launchFlash ? (
        <div className="okbox">
          {launchFlash}{" "}
          <a
            href="#"
            onClick={(e) => {
              e.preventDefault();
              setLaunchFlash(null);
            }}
          >
            dismiss
          </a>
        </div>
      ) : null}

      {stoppableCount > 0 || watch.data?.running ? (
        <div className="card stop-bar">
          <div className="toolbar" style={{ marginBottom: 0 }}>
            <div>
              <div className="stat-label">Agents</div>
              <div style={{ marginTop: 4 }}>
                <Badge kind="running">
                  <span className="live-dot" /> {stoppableCount} active
                </Badge>
                <span className="muted" style={{ marginLeft: 8 }}>
                  {aliveJobs.length === 0 && liveRuns.length > 0
                    ? "Orphaned after restart — Stop clears them from the DB."
                    : "Stop takes effect after the current decision step."}
                </span>
              </div>
            </div>
            <span className="spacer" />
            <button
              className="btn btn-danger"
              disabled={stoppingAll || stoppingIds.size > 0}
              title="Stop every agent and every fleet, including the background fleet"
              onClick={() => setConfirmStopAll(true)}
            >
              {stoppingAll || stoppingIds.size > 0 ? "Stopping…" : "Stop all"}
            </button>
          </div>
          {stopErr ? <ErrorBox message={stopErr} /> : null}
        </div>
      ) : null}

      {watch.data?.running ? (
        <div className="card stop-bar">
          <div className="toolbar" style={{ marginBottom: 0 }}>
            <div>
              <div className="stat-label">Background fleet</div>
              <div style={{ marginTop: 4 }}>
                <Badge kind="running">
                  <span className="live-dot" /> daemon running
                </Badge>
                <span className="muted" style={{ marginLeft: 8 }}>
                  pid {watch.data.pid} — detached process; its agents keep trading even if
                  this dashboard restarts. Stop on an agent row stops just that agent; Stop
                  all shuts down the whole fleet.
                </span>
              </div>
            </div>
          </div>
        </div>
      ) : null}

      <h2>Agents</h2>
      {live.error ? <ErrorBox message={live.error} /> : null}
      {jobs.loading && live.loading && !agentRows.length ? (
        <Loading what="agents" />
      ) : (
        <AgentsTable
          rows={agentRows}
          nowMs={nowMs}
          stoppingIds={stoppingIds}
          onStopRun={(id) => void stopRun(id)}
          onStopJob={(id, agent) => void stopJobAgent(id, agent)}
          onWake={wakeJob}
        />
      )}

      <h2>Activity</h2>
      <ActivityFeed
        feed={feed}
        jobs={jobs.data ?? []}
        liveRuns={liveRuns}
        agentsLoading={jobs.loading || live.loading}
      />

      <h2 ref={sidecarRef}>Sidecar</h2>
      <SidecarControl onChange={reloadBooks} />

      <h2>Positions</h2>
      <PositionsPanel
        booksNet={booksNet}
        setBooksNet={chooseNet}
        books={books}
        onReload={reloadBooks}
      />

      <h2>Recent launches</h2>
      {jobs.error ? <ErrorBox message={jobs.error} /> : null}
      {jobs.data && jobs.data.length ? (
        <table>
          <thead>
            <tr>
              <th>Started</th>
              <th>Kind</th>
              <th>Label</th>
              <th>Mode</th>
              <th>Status</th>
              <th>Run</th>
              <th />
            </tr>
          </thead>
          <tbody>
            {jobs.data.map((j) => (
              <JobRow
                key={j.job_id}
                job={j}
                runById={runById}
                onWake={wakeJob}
              />
            ))}
          </tbody>
        </table>
      ) : (
        <div className="muted pad">No launches this session.</div>
      )}

      {confirmStopAll ? (
        <TypedConfirmModal
          title="⚠ Stop every agent"
          word="STOPALL"
          confirmLabel="Stop all"
          busy={stoppingAll}
          onCancel={() => setConfirmStopAll(false)}
          onConfirm={() => void stopAll()}
        >
          <p>
            This stops <b>every</b> agent and every fleet, including the background fleet. Live
            agents finish their current step; rows with no worker are cleared at once.
          </p>
        </TypedConfirmModal>
      ) : null}
    </div>
  );
}

