import { Fragment, useEffect, useState } from "react";
import type { ReactNode } from "react";
import { Link, useLocation, useNavigate, useParams } from "react-router-dom";
import { api, errCode, errStr, runningJobFor } from "../api";
import { TIPS } from "../benchmarkText";
import { EquityChart } from "../components/EquityChart";
import { ErrorNote } from "../components/ErrorNote";
import { Markdown } from "../components/Markdown";
import { Tip } from "../components/Tip";
import { Badge, ErrorBox, Loading, StatCard, modeBadge, networkBadge, statusBadge } from "../components/common";
import { DuplicateLaunchModal, MainnetConfirmModal, launchFlash } from "../components/LaunchModals";
import { DELPHI_CATEGORIES, STEPS, runIsContinuous } from "./configure/form";
import {
  delphiMarketUrl,
  endsAt,
  estimateRows,
  explorerAddressUrl,
  isUserStop,
  num,
  pct,
  pnlClass,
  shortAddr,
  ts,
  usd,
  usdCost,
  whyItStopped,
} from "../fmt";
import { useAsync } from "../hooks";
import type {
  ActivityEvent,
  AgentJournal,
  Benchmark,
  BenchmarkCell,
  BenchmarkStanding,
  ConfigHistory,
  LearningSummary,
  RunMetrics,
  SettlementStatus,
  TrajRun,
  TrajStep,
  TrajTrade,
  Trajectory,
} from "../types";

const PAGE_SIZE = 10;

/**
 * One agent's record: what it did, how that turned out, and what it was told.
 *
 * Top to bottom: a sentence that says how it is going, four numbers, every decision with
 * its reasoning, then the setup. A benchmark contestant's page takes its numbers and
 * results from the benchmark, so the two pages never disagree. History embeds this page
 * inline by passing `runId`.
 */
export function RunDetail({ runId: embeddedId }: { runId?: string } = {}) {
  const { runId } = useParams();
  const id = embeddedId ?? runId ?? "";
  // Poll while running so the numbers move as the run goes. Held in state because the
  // run fetch itself polls on it; it flips off when the run ends.
  const [live, setLive] = useState(false);
  const poll = live ? 5000 : undefined;
  const traj = useAsync<Trajectory>(() => api.run(id), [id], poll, `run:${id}`);
  const status = traj.data?.run.status;
  useEffect(() => setLive(status === "running"), [status]);
  const metrics = useAsync<RunMetrics>(() => api.runMetrics(id), [id], poll, `run-metrics:${id}`);
  const jobs = useAsync(() => api.jobs(), [], 3000, "jobs");
  // A continuous agent stores every wake as its own run. Its numbers cover all of them.
  const configs = useAsync(() => api.configs(), [id], undefined, "configs");
  const configHash = traj.data?.run.config_hash ?? "";
  const history = useAsync<ConfigHistory | null>(
    () => (configHash ? api.configHistory(configHash) : Promise.resolve(null)),
    [configHash],
    poll,
    configHash ? `config-history:${configHash}` : undefined,
  );
  const benchId = traj.data ? benchmarkIdOf(traj.data.run) : null;
  const bench = useAsync<Benchmark | null>(
    () => (benchId ? api.benchmark(benchId) : Promise.resolve(null)),
    [benchId],
    poll,
    benchId ? `benchmark:${benchId}` : undefined,
  );
  const tradeAgent = traj.data && !benchId ? traj.data.run.agent_name : "";
  const journal = useAsync<AgentJournal | null>(
    () => (tradeAgent ? api.agentJournal(tradeAgent) : Promise.resolve(null)),
    [tradeAgent],
    30000,
    tradeAgent ? `journal:${tradeAgent}` : undefined,
  );
  const settlement = useAsync<SettlementStatus>(
    () => api.settlementStatus(id),
    [id],
    undefined,
    `settlement:${id}`,
  );
  const [stopping, setStopping] = useState(false);
  const [stopErr, setStopErr] = useState<string | null>(null);
  const [settling, setSettling] = useState(false);
  const [settleMsg, setSettleMsg] = useState<string | null>(null);
  const [settleErr, setSettleErr] = useState<string | null>(null);
  const navigate = useNavigate();
  const networks = useAsync(() => api.sidecarNetworks(), [], undefined, "sidecar:networks");
  const [rerunAsk, setRerunAsk] = useState<"duplicate" | "mainnet" | null>(null);
  const [rerunning, setRerunning] = useState(false);
  const [rerunErr, setRerunErr] = useState<string | null>(null);
  const [rerunErrCode, setRerunErrCode] = useState<string | null>(null);

  if (!id) return <ErrorBox message="missing run id" />;
  if (traj.error) return <ErrorBox message={traj.error} />;
  if (!traj.data) return <Loading what="run" />;

  const run = traj.data.run;
  const cfg = run.config_json;
  const network = typeof cfg?.network === "string" ? cfg.network : null;
  const m = metrics.data;
  const record = (configs.data ?? []).find(
    (c) => c.config_hash === run.config_hash || c.run_ids.includes(run.run_id),
  );
  const manyRuns = (record?.runs ?? 0) > 1;
  const allRuns = manyRuns ? (history.data ?? undefined) : undefined;
  const shown = allRuns?.metrics ?? m;
  const trades = allRuns ? allRuns.trades : traj.data.trades;

  // Benchmark contestant: its label, its row in the standings, and the benchmark's results.
  const b = benchId ? bench.data : null;
  const contestant = b?.contestants.find((c) => c.contestant_id === run.session_id);
  const standing = b?.results?.standings.find((s) => s.contestant_id === run.session_id);
  const baseline = b?.results?.standings.find((s) => s.baseline);
  const cells = new Map<string, BenchmarkCell | null>();
  for (const row of b?.results?.markets ?? []) {
    cells.set(row.market_address.toLowerCase(), row.contestants[run.session_id ?? ""] ?? null);
  }

  const decisions: Decision[] = allRuns
    ? allRuns.decisions.map(decisionFromEvent)
    : traj.data.steps.map((s) => decisionFromStep(s, run.run_id));
  const tradeByStep = new Map<number, TrajTrade>();
  for (const t of trades) if (t.step_id != null) tradeByStep.set(t.step_id, t);
  const results = benchId
    ? benchmarkResults(decisions, cells)
    : new Map(
        decisions.map((d) => [d.key, d.stepId != null ? tradeResult(tradeByStep.get(d.stepId)) : null]),
      );

  const job = (jobs.data ?? []).find(
    (j) =>
      !j.finished_at &&
      (j.run_id === run.run_id ||
        (j.run_ids ?? []).includes(run.run_id) ||
        (run.status === "running" && j.label === run.agent_name)),
  );
  const canStop = !benchId && (run.status === "running" || Boolean(job));
  // A per-agent stop leaves a fleet job running, so its status alone never says "stopping".
  const agentStopping =
    job?.status === "stopping" ||
    (run.status === "running" && Boolean(job?.stopped_agents?.includes(run.agent_name)));
  const userStop = isUserStop(run.error);
  const stopNote = whyItStopped(userStop ? run.error : run.stop_reason) ?? "";
  const waiting = benchId ? 0 : (settlement.data?.unsettled_trades ?? 0);

  async function stopAgent() {
    setStopErr(null);
    setStopping(true);
    try {
      await api.runStop(run.run_id);
      jobs.reload();
      traj.reload();
    } catch (e) {
      setStopErr(e instanceof Error ? e.message : String(e));
    } finally {
      setStopping(false);
    }
  }

  // Run again sends this run's exact saved config, so the agent name (and with it the
  // history, the profit and the journal) carries over.
  const continuous = runIsContinuous(run);
  const risk = (cfg?.risk ?? {}) as Record<string, number | undefined>;

  async function onRerunClick() {
    setRerunErr(null);
    setRerunning(true);
    const running = await api.jobs().catch(() => []);
    setRerunning(false);
    if (runningJobFor(running, run.agent_name)) setRerunAsk("duplicate");
    else rerunOrConfirm();
  }

  function rerunOrConfirm() {
    if (cfg?.network === "mainnet" && cfg?.mode === "live") setRerunAsk("mainnet");
    else void rerun();
  }

  async function rerun() {
    setRerunAsk(null);
    setRerunning(true);
    try {
      const r = await api.launchRun(cfg, continuous);
      navigate("/live", { state: { flash: launchFlash(run.agent_name, continuous, r.job_id) } });
    } catch (e) {
      setRerunErr(errStr(e));
      setRerunErrCode(errCode(e));
    } finally {
      setRerunning(false);
    }
  }

  async function checkResults() {
    setSettleErr(null);
    setSettleMsg(null);
    setSettling(true);
    try {
      const res = await api.settleTrades(run.agent_name);
      setSettleMsg(
        res.total_settled > 0 ? res.message : res.message || "Checked: no new results yet.",
      );
      traj.reload();
      metrics.reload();
      history.reload();
      settlement.reload();
    } catch (e) {
      setSettleErr(e instanceof Error ? e.message : String(e));
    } finally {
      setSettling(false);
    }
  }

  return (
    <div>
      <div className="toolbar" style={{ alignItems: "flex-start", marginBottom: 8 }}>
        <div style={{ flex: 1 }}>
          {benchId ? (
            <p className="run-context">
              Contestant in the benchmark{" "}
              <Link to={`/benchmarks/${benchId}`}>{b?.name ?? "…"}</Link>
            </p>
          ) : null}
          <h1 style={{ marginBottom: 4 }}>{contestant?.label ?? run.agent_name}</h1>
          <p className="subtitle" style={{ marginBottom: 0 }}>
            {standing && standing.status !== "ok" ? (
              <Badge kind="fail">stopped early</Badge>
            ) : (
              statusBadge(run.status)
            )}{" "}
            {networkBadge(network)} {modeBadge(run.mode)}{" "}
            {run.model_identifier} · started {ts(run.started_at)}
            {job?.ends_at ? <> · {endsAt(job.ends_at)}</> : null}
          </p>
        </div>
        <div style={{ display: "flex", gap: 8, flexShrink: 0 }}>
          {benchId ? (
            <Link className="btn" to={`/benchmarks/${benchId}`}>
              ← Back to the benchmark
            </Link>
          ) : null}
          {cfg && !benchId ? (
            <>
              <button
                className="btn"
                disabled={rerunning}
                title={`Start this exact setup again, under the same agent name, as a ${continuous ? "continuous agent" : "single run"}.`}
                onClick={() => void onRerunClick()}
              >
                {rerunning ? "Starting…" : "Run again"}
              </button>
              <button
                className="btn"
                title="Open New agent with this setup filled in, so you can change it first"
                onClick={() =>
                  navigate(`/configure?run=${encodeURIComponent(run.run_id)}&step=${STEPS.length}`)
                }
              >
                Change and run again
              </button>
            </>
          ) : null}
          {waiting > 0 ? (
            <button
              className="btn"
              disabled={settling}
              title="Ask the chain now whether this agent's markets have a result. Reads only: no money moves."
              onClick={() => void checkResults()}
            >
              {settling ? "Checking…" : "Check results now"}
            </button>
          ) : null}
          {canStop ? (
            <button
              className="btn btn-danger"
              disabled={stopping || agentStopping}
              title={
                job
                  ? "Stop this agent after its current answer"
                  : "Clear this stale row (no worker in this dashboard process)"
              }
              onClick={() => void stopAgent()}
            >
              {stopping || agentStopping ? "Stopping…" : "Stop agent"}
            </button>
          ) : null}
        </div>
      </div>
      {stopErr ? <ErrorBox message={stopErr} /> : null}
      {settleErr ? <ErrorBox message={settleErr} /> : null}
      {rerunErr ? <ErrorBox message={rerunErr} code={rerunErrCode} /> : null}
      {rerunAsk === "duplicate" ? (
        <DuplicateLaunchModal
          name={run.agent_name}
          busy={rerunning}
          hint="Use Change and run again to change the name first."
          onCancel={() => setRerunAsk(null)}
          onConfirm={rerunOrConfirm}
        />
      ) : null}
      {rerunAsk === "mainnet" ? (
        <MainnetConfirmModal
          maxTradeUsdc={risk.max_trade_usdc ?? 0}
          maxBuys={risk.max_buys ?? -1}
          maxSells={risk.max_sells ?? -1}
          mainnetAllowed={networks.data?.mainnet_allowed ?? false}
          busy={rerunning}
          onCancel={() => setRerunAsk(null)}
          onConfirm={() => void rerun()}
        />
      ) : null}
      {settleMsg ? <div className="okbox">{settleMsg}</div> : null}
      {metrics.error && !allRuns ? <ErrorBox message={metrics.error} /> : null}
      {history.error && manyRuns ? <ErrorBox message={history.error} /> : null}
      {bench.error && benchId ? <ErrorBox message={bench.error} /> : null}

      <Summary
        run={run}
        metrics={shown}
        standing={standing}
        isBenchmark={Boolean(benchId)}
        decisions={decisions}
        answers={allRuns ? allRuns.step_count : traj.data.steps.length}
        runs={manyRuns ? (record?.runs ?? 1) : 1}
        steps={allRuns ? null : traj.data.steps}
        waiting={waiting}
        settlement={settlement.data}
        stopNote={stopNote}
        userStop={userStop}
      />

      {standing && b ? (
        <BenchmarkNumbers s={standing} baseline={baseline} b={b} />
      ) : shown && !benchId ? (
        <TradeNumbers m={shown} answers={allRuns ? allRuns.step_count : traj.data.steps.length} />
      ) : benchId ? null : (
        <Loading what="numbers" />
      )}

      {!benchId && shown && shown.equity_curve.length >= 2 ? (
        <>
          <h2>
            <Tip text={TIPS.profitOverTime}>Profit over time</Tip>
          </h2>
          <EquityChart points={shown.equity_curve} />
        </>
      ) : null}

      <Decisions
        decisions={decisions}
        results={results}
        network={network}
        total={allRuns ? allRuns.step_count : traj.data.steps.length}
        note={allRuns ? "These are the newest, across every run of this agent." : null}
      />

      <Setup
        run={run}
        benchmark={b ?? null}
        benchmarkId={benchId}
        memoryOn={journal.data?.memory_enabled ?? null}
      />

      {journal.data && (journal.data.memory_enabled || journal.data.text.trim()) ? (
        <Memory journal={journal.data} agentName={run.agent_name} />
      ) : null}
      {journal.error && tradeAgent ? <ErrorBox message={journal.error} /> : null}
    </div>
  );
}

// ------------------------------------------------------------------ summary #

/** The id of the benchmark a run belongs to, or null for a Trade agent's run. */
function benchmarkIdOf(run: TrajRun): string | null {
  const tags = asRecord(asRecord(run.config_json)?.logging)?.tags;
  return Array.isArray(tags) &&
    tags[0] === "benchmark" &&
    typeof tags[1] === "string" &&
    run.agent_name.startsWith("bench-")
    ? tags[1]
    : null;
}

function plural(n: number, one: string, many = `${one}s`): string {
  return `${n} ${n === 1 ? one : many}`;
}

/** How it is going, in one sentence, with what it did underneath. */
function Summary({
  run,
  metrics,
  standing,
  isBenchmark,
  decisions,
  answers,
  runs,
  steps,
  waiting,
  settlement,
  stopNote,
  userStop,
}: {
  run: TrajRun;
  metrics: RunMetrics | null | undefined;
  standing: BenchmarkStanding | undefined;
  isBenchmark: boolean;
  decisions: Decision[];
  answers: number;
  runs: number;
  /** This run's steps, or null when the page covers several runs. */
  steps: TrajStep[] | null;
  waiting: number;
  settlement: SettlementStatus | null;
  stopNote: string;
  userStop: boolean;
}) {
  const failed = Boolean(run.error) && !userStop;
  // A contestant the benchmark stopped asking: its calls failed, or it reached its spend cap.
  const cut = isBenchmark && standing && standing.status !== "ok" ? standing : null;
  let headline: string;
  if (run.status === "running") {
    headline = `Running now. ${plural(answers, "answer")} so far.`;
  } else if (isBenchmark) {
    if (!standing) headline = "Loading this contestant's results.";
    else if (cut && answers === 0) headline = "It gave no answers, because its model could not be called.";
    else if (!standing.markets_traded)
      headline = `No bets. It was asked ${plural(answers, "time")} and did not bet.`;
    else if (standing.won + standing.lost + standing.sold_early === 0)
      headline = `It bet on ${plural(standing.markets_traded, "market")}, with ${usd(standing.open_stake_usdc)} at stake. None has a result yet, so there is no profit or loss to show.`;
    else
      headline = `${[
        standing.won ? `${standing.won} won` : "",
        standing.lost ? `${standing.lost} lost` : "",
        standing.sold_early ? `${standing.sold_early} sold early` : "",
        standing.still_open ? `${standing.still_open} still open` : "",
      ]
        .filter(Boolean)
        .join(", ")}. Profit so far: ${usd(standing.profit_usdc)}.`;
  } else if (!metrics) {
    headline = "Loading this agent's results.";
  } else if (!metrics.trades) {
    headline = `No trades. It answered ${plural(answers, "time")} and did not bet.`;
  } else if (!metrics.settled_trades) {
    headline = `${plural(metrics.trades, "trade")} filled. None of those markets has a result yet, so there is no profit or loss to show.`;
  } else {
    headline = `${metrics.settled_trades} of ${plural(metrics.trades, "trade")} ${metrics.settled_trades === 1 ? "has" : "have"} a result, ${metrics.won_trades} won. Profit so far: ${usd(metrics.realized_pnl_usdc)}.`;
  }

  // What it did, counted from the answers on this page.
  const count = (f: (d: Decision) => boolean) => decisions.filter(f).length;
  const did = [
    plural(count((d) => d.status === "filled" && d.action === "buy"), "buy"),
    plural(count((d) => d.status === "filled" && d.action === "sell"), "sell"),
    `${count((d) => d.action === "hold")} with no bet`,
  ];
  const refused = count((d) => d.status === "rejected");
  const broke = count((d) => d.status === "failed");
  if (refused) did.push(`${refused} refused`);
  if (broke) did.push(`${broke} failed`);
  const sourced = (steps ?? []).filter(
    (s) => typeof s.action_params_json?.official_source_checked === "boolean",
  );
  const read = sourced.filter((s) => s.action_params_json?.official_source_checked === true).length;

  return (
    <div className={`card verdict${failed || (cut && answers === 0) ? " verdict-failed" : ""}`}>
      <div className="stat-label">So far</div>
      <div className="verdict-text">{headline}</div>
      {failed ? (
        <div>
          It stopped on an error: <ErrorNote message={run.error} />
        </div>
      ) : null}
      {cut ? (
        <div>
          {cut.status === "capped" ? "It was asked nothing more after this: " : "Why it stopped: "}
          <ErrorNote
            message={cut.note}
            title={cut.status === "capped" ? "Spend cap reached" : undefined}
          />
        </div>
      ) : null}
      {stopNote ? <div>{stopNote}</div> : null}
      <div className="muted">
        {runs > 1
          ? `This agent has run ${runs} times. The numbers cover all of them. `
          : answers > 0
            ? `${plural(answers, "answer")}: ${did.join(", ")}. `
            : null}
        {sourced.length ? (
          <>
            <Tip text={TIPS.officialSource}>Read the settling source</Tip> on {read} of{" "}
            {sourced.length}.{" "}
          </>
        ) : null}
        {waiting > 0 && settlement ? (
          <>
            {plural(waiting, "trade")} {waiting === 1 ? "is" : "are"} waiting for a result.{" "}
            {settlement.polling
              ? settlement.next_check_at
                ? `Next automatic check ${ts(settlement.next_check_at)}.`
                : "The next automatic check is due."
              : "Automatic checks are off in this dashboard."}
          </>
        ) : null}
      </div>
    </div>
  );
}

function score(n: number | null | undefined): string {
  return n == null ? "—" : n.toFixed(3);
}

/** Model cost: cents from a dollar up, four decimals below, where cents would hide it. */
function cost(n: number): string {
  return n >= 1 ? usd(n) : usdCost(n);
}

/** A Trade agent's four numbers. */
function TradeNumbers({ m, answers }: { m: RunMetrics; answers: number }) {
  const spend = m.model_spend_usd;
  const waiting = m.trades - m.settled_trades;
  return (
    <div className="grid-stats four">
      <StatCard
        label={<Tip text={TIPS.runProfit}>Profit</Tip>}
        value={m.settled_trades ? usd(m.realized_pnl_usdc) : "—"}
        tone={
          m.settled_trades ? (m.realized_pnl_usdc > 0 ? "pos" : m.realized_pnl_usdc < 0 ? "neg" : "") : ""
        }
        hint={
          !m.settled_trades
            ? "no trade has a result yet"
            : spend != null
              ? `${usd(m.realized_pnl_usdc - spend)} after model cost`
              : `on ${plural(m.settled_trades, "trade")} with a result`
        }
      />
      <StatCard
        label={<Tip text={TIPS.runTrades}>Trades</Tip>}
        value={String(m.trades)}
        hint={
          [
            m.settled_trades ? `${m.won_trades} won of ${m.settled_trades} with a result` : "",
            waiting > 0 ? `${waiting} waiting` : "",
          ]
            .filter(Boolean)
            .join(" · ") || "none filled"
        }
      />
      <StatCard
        label={<Tip text={TIPS.runAccuracy}>Forecast accuracy</Tip>}
        value={m.brier === null ? "—" : num(m.brier, 3)}
        hint={
          m.n_scored
            ? `on ${plural(m.n_scored, "bet")} with a result · 0 is perfect`
            : "needs bets with a result"
        }
      />
      <StatCard
        label={<Tip text={TIPS.runCost}>Model cost</Tip>}
        value={spend == null ? "not reported" : cost(spend)}
        small={spend == null}
        hint={
          spend == null
            ? "the provider reported no cost"
            : m.model_calls_unreported
              ? `${m.model_calls_unreported} call(s) with no reported cost not counted`
              : answers > 0
                ? `${usdCost(spend / answers)} per answer`
                : undefined
        }
      />
    </div>
  );
}

/** A benchmark contestant's four numbers: its row of the benchmark's standings. */
function BenchmarkNumbers({
  s,
  baseline,
  b,
}: {
  s: BenchmarkStanding;
  baseline: BenchmarkStanding | undefined;
  b: Benchmark;
}) {
  const decided = s.won + s.lost + s.sold_early;
  return (
    <div className="grid-stats four">
      <StatCard
        label={<Tip text={TIPS.profit}>Profit</Tip>}
        value={decided ? usd(s.profit_usdc) : "—"}
        tone={decided ? (s.profit_usdc > 0 ? "pos" : s.profit_usdc < 0 ? "neg" : "") : ""}
        hint={
          !decided
            ? "no market has a result yet"
            : s.return_pct !== null
              ? `${s.return_pct.toFixed(1)}% of the ${usd(b.budget_usdc)} budget`
              : undefined
        }
      />
      <StatCard
        label={<Tip text={TIPS.positions}>Bets</Tip>}
        value={String(s.markets_traded)}
        hint={
          [
            s.won ? `${s.won} won` : "",
            s.lost ? `${s.lost} lost` : "",
            s.sold_early ? `${s.sold_early} sold early` : "",
            s.still_open ? `${s.still_open} open` : "",
          ]
            .filter(Boolean)
            .join(" · ") || "it did not bet"
        }
      />
      <StatCard
        label={<Tip text={TIPS.accuracy}>Forecast accuracy</Tip>}
        value={score(s.forecast_accuracy)}
        hint={
          s.forecast_accuracy === null
            ? "needs markets with a result"
            : `market price scored ${score(baseline?.forecast_accuracy)} · closer than the market on ${s.closer_than_market ?? 0} of ${s.compared_with_market ?? 0}`
        }
      />
      <StatCard
        label={<Tip text={TIPS.cost}>Model cost</Tip>}
        value={cost(s.model_cost_usd)}
        hint={`${plural(s.model_calls, "call")} · cap ${usd(b.rules.spend_cap_usd)}`}
      />
    </div>
  );
}

// ---------------------------------------------------------------- decisions #

/** One answer in the list, whichever run of the agent it came from. */
interface Decision {
  key: string;
  runId: string;
  stepId: number | null;
  at?: string | null;
  /** buy | sell | hold */
  action: string;
  /** filled | rejected | failed | hold */
  status: string;
  question?: string | null;
  address: string;
  marketUrl?: string | null;
  outcome?: string | null;
  fillUsdc?: number | null;
  price?: number | null;
  wantedUsdc?: number | null;
  reason?: string | null;
  reasoning?: string | null;
  /** Its own probability and the market's, for the outcome it acted on. */
  odds?: { label: string; own: number; market: number | null } | null;
  /** How many markets it was shown, when it chose none of them. */
  shown?: number;
  /** The full step, when it belongs to the run this page opened on. */
  step?: TrajStep;
}

interface ResultView {
  text: string;
  tone: "pos" | "neg" | "muted";
  profit: number | null;
  title?: string;
}

function asNumber(v: unknown): number | null {
  return typeof v === "number" && Number.isFinite(v) ? v : null;
}

/** Its probability for one outcome next to the market's. With no outcome picked, the one
 *  the benchmark page shows too: "Yes" of a yes/no market, else its likeliest. */
function oddsFor(estimates: unknown, view: MarketView | undefined, picked: number | null) {
  const e = asRecord(estimates);
  if (!e) return null;
  let idx = picked;
  if (idx === null) {
    if (view?.outcomes?.length === 2) idx = 0;
    else {
      let best = -1;
      for (const [k, v] of Object.entries(e)) {
        if (typeof v === "number" && v > best) [best, idx] = [v, Number(k)];
      }
    }
  }
  const own = idx === null ? null : asNumber(e[String(idx)]);
  if (idx === null || own === null) return null;
  return {
    label: view?.outcomes?.[idx] ?? `outcome ${idx}`,
    own,
    market: asNumber(view?.implied_probabilities?.[idx]),
  };
}

function decisionFromStep(step: TrajStep, runId: string): Decision {
  const p: Record<string, unknown> = step.action_params_json ?? {};
  const r: Record<string, unknown> = step.action_result_json ?? {};
  const view = stepMarket(step, p.market_address);
  const idx = typeof p.outcome_idx === "number" ? p.outcome_idx : null;
  const fill = asNumber(r.fill_usdc);
  const shares = asNumber(r.shares);
  const spot = idx === null ? null : asNumber((p.spot_prices as unknown[] | undefined)?.[idx]);
  return {
    key: `s${step.step_id ?? step.step_idx}`,
    runId,
    stepId: step.step_id ?? null,
    at: step.timestamp,
    action: step.action_type,
    status: typeof r.status === "string" ? r.status : step.action_type,
    question: view?.question,
    address: p.market_address ? String(p.market_address) : "",
    marketUrl: view?.market_url,
    outcome: idx === null ? null : (view?.outcomes?.[idx] ?? `outcome ${idx}`),
    fillUsdc: fill,
    price: fill && shares ? fill / shares : spot,
    wantedUsdc: asNumber(p.size_usdc),
    reason: typeof r.reason === "string" ? r.reason : typeof r.error === "string" ? r.error : null,
    reasoning: typeof p.reasoning === "string" ? p.reasoning : null,
    odds: oddsFor(p.estimates, view, idx),
    shown: Array.isArray(step.observation_json?.markets) ? step.observation_json.markets.length : undefined,
    step,
  };
}

function decisionFromEvent(ev: ActivityEvent): Decision {
  return {
    key: `e${ev.step_id}`,
    runId: ev.run_id,
    stepId: ev.step_id,
    at: ev.timestamp,
    action: ev.action_type,
    status: ev.status,
    question: ev.market_question,
    address: ev.market_address ?? "",
    marketUrl: ev.market_url,
    outcome: ev.outcome_label ?? (ev.outcome_idx != null ? `outcome ${ev.outcome_idx}` : null),
    fillUsdc: ev.fill_usdc,
    price: ev.avg_price,
    reason: ev.reason,
    reasoning: ev.reasoning,
  };
}

/** How a Trade agent's trade came out. */
function tradeResult(t: TrajTrade | undefined): ResultView | null {
  if (!t || t.status !== "filled") return null;
  if (!t.market_settled) return { text: "waiting for the result", tone: "muted", profit: null };
  const fill = t.fill_usdc ?? 0;
  const payout = t.payout_usdc ?? 0;
  // Buys: payout minus cost. Sells: what the sale paid minus what those shares cost.
  const profit = t.side === "sell" ? fill - payout : payout - fill;
  if (t.winning_outcome_idx != null)
    return t.won ? { text: "won", tone: "pos", profit } : { text: "lost", tone: "neg", profit };
  if (t.side === "sell")
    return {
      text: "sold early",
      tone: "muted",
      profit,
      title: "Sold before the market had a result. The profit is what the sale paid minus what those shares cost.",
    };
  return {
    text: "sold later",
    tone: "muted",
    profit: null,
    title: "Every share from this buy was sold before the market had a result. The profit is on the sell.",
  };
}

/** A benchmark scores each market once, however many times it was traded. That result is
 *  shown on the contestant's last filled answer in the market. */
function benchmarkResults(
  decisions: Decision[],
  cells: Map<string, BenchmarkCell | null>,
): Map<string, ResultView | null> {
  const last = new Map<string, string>();
  for (const d of decisions) if (d.status === "filled" && d.address) last.set(d.address.toLowerCase(), d.key);
  const out = new Map<string, ResultView | null>();
  for (const d of decisions) {
    if (d.status !== "filled") {
      out.set(d.key, null);
      continue;
    }
    if (last.get(d.address.toLowerCase()) !== d.key) {
      out.set(d.key, {
        text: "traded again later",
        tone: "muted",
        profit: null,
        title: "This market's result is on the contestant's last trade in it.",
      });
      continue;
    }
    const cell = cells.get(d.address.toLowerCase());
    const profit = cell?.profit_usdc ?? null;
    out.set(
      d.key,
      cell?.result === "won"
        ? { text: "won", tone: "pos", profit }
        : cell?.result === "lost"
          ? { text: "lost", tone: "neg", profit }
          : cell?.result === "sold"
            ? { text: "sold early", tone: "muted", profit }
            : { text: "waiting for the result", tone: "muted", profit: null },
    );
  }
  return out;
}

/** A probability gap in percentage points: 0.08 -> "+8 pts". */
function signedPoints(gap: number): string {
  const pts = Math.round(gap * 100);
  return `${pts > 0 ? "+" : ""}${pts} pts`;
}

/** What the agent did with one answer, in a few words. */
function whatItDid(d: Decision): ReactNode {
  const name = d.outcome ?? "";
  if (d.status === "filled") {
    const verb = d.action === "sell" ? "Sold" : "Bought";
    return `${verb} ${name} for ${usd(d.fillUsdc)}${d.price ? ` at ${d.price.toFixed(3)}` : ""}`;
  }
  if (d.status === "rejected")
    return `Wanted to ${d.action} ${name}${d.wantedUsdc ? ` for ${usd(d.wantedUsdc)}` : ""}. Refused: ${d.reason ?? "no reason recorded"}`;
  if (d.status === "failed")
    return (
      <>
        The {d.action} failed: <ErrorNote message={d.reason} />
      </>
    );
  if (d.action === "hold") return "No bet";
  return d.status || d.action;
}

type Filter = "all" | "trades" | "none";

/** Every answer the agent gave: the market, what it did, how that came out, and why. */
function Decisions({
  decisions,
  results,
  network,
  note,
  total,
}: {
  decisions: Decision[];
  results: Map<string, ResultView | null>;
  network: string | null;
  note: string | null;
  /** How many answers there are in all, when only the newest are listed. */
  total: number;
}) {
  const [filter, setFilter] = useState<Filter>("all");
  const [page, setPage] = useState(0);
  const [open, setOpen] = useState<string | null>(null);

  const traded = decisions.filter((d) => d.status === "filled");
  const rows = filter === "trades" ? traded : filter === "none" ? decisions.filter((d) => d.status !== "filled") : decisions;
  const pageCount = Math.max(1, Math.ceil(rows.length / PAGE_SIZE));
  const shownPage = Math.min(page, pageCount - 1);
  const pageRows = rows.slice(shownPage * PAGE_SIZE, (shownPage + 1) * PAGE_SIZE);
  const mixed = traded.length > 0 && traded.length < decisions.length;
  const pick = (f: Filter) => {
    setFilter(f);
    setPage(0);
  };

  return (
    <>
      <h2>
        Decisions ({total > decisions.length ? `${decisions.length} of ${total}` : decisions.length})
      </h2>
      <p className="muted">
        One row for each answer the agent gave. Click a row for its reasoning, its evidence and
        the model&apos;s raw reply. {note}
      </p>
      {mixed ? (
        <div className="filter-row">
          <span className="muted">Show:</span>
          {(
            [
              ["all", `All (${decisions.length})`],
              ["trades", `Trades (${traded.length})`],
              ["none", `No trade (${decisions.length - traded.length})`],
            ] as [Filter, string][]
          ).map(([f, label]) => (
            <button
              key={f}
              type="button"
              className={`linkbtn${filter === f ? " active" : ""}`}
              onClick={() => pick(f)}
            >
              {label}
            </button>
          ))}
        </div>
      ) : null}
      {decisions.length === 0 ? (
        <div className="muted pad">No answers yet.</div>
      ) : (
        <table className="decisions">
          <thead>
            <tr>
              <th>Market</th>
              <th>What it did</th>
              <th>
                <Tip text={TIPS.result} align="right">
                  Result
                </Tip>
              </th>
            </tr>
          </thead>
          <tbody>
            {pageRows.map((d) => {
              const isOpen = open === d.key;
              const res = results.get(d.key) ?? null;
              return (
                <Fragment key={d.key}>
                  <tr
                    className={`clickable${isOpen ? " is-open" : ""}`}
                    onClick={() => setOpen(isOpen ? null : d.key)}
                  >
                    <td className="with-arrow">
                      <span className="row-arrow" aria-hidden="true">
                        {isOpen ? "▾" : "▸"}
                      </span>
                      {d.question ||
                        (d.address
                          ? shortAddr(d.address)
                          : d.shown
                            ? `No market chosen (${plural(d.shown, "market")} shown)`
                            : "No market chosen")}
                      <div className="cell-sub">{ts(d.at)}</div>
                    </td>
                    <td>
                      {whatItDid(d)}
                      {d.odds ? (
                        <div className="cell-sub">
                          It said {d.odds.label} {pct(d.odds.own)}
                          {d.odds.market !== null
                            ? `, the market ${pct(d.odds.market)} (${signedPoints(d.odds.own - d.odds.market)})`
                            : ""}
                        </div>
                      ) : null}
                    </td>
                    <td>
                      {res ? (
                        <>
                          <span className={res.tone} title={res.title}>
                            {res.text}
                          </span>
                          {res.profit !== null ? (
                            <span className={pnlClass(res.profit)}>
                              {" "}
                              {res.profit >= 0 ? "+" : ""}
                              {usd(res.profit)}
                            </span>
                          ) : null}
                        </>
                      ) : (
                        <span className="muted">—</span>
                      )}
                    </td>
                  </tr>
                  {isOpen ? (
                    <tr className="detail-row">
                      <td colSpan={3}>
                        {d.step ? (
                          <DecisionDetail step={d.step} network={network} />
                        ) : (
                          <LoadedDetail runId={d.runId} stepId={d.stepId} network={network} />
                        )}
                      </td>
                    </tr>
                  ) : null}
                </Fragment>
              );
            })}
          </tbody>
        </table>
      )}
      {pageCount > 1 ? (
        <div className="pager">
          <button
            className="btn"
            disabled={shownPage === 0}
            onClick={() => setPage(shownPage - 1)}
            aria-label="Previous decisions"
          >
            ←
          </button>
          <span className="muted">
            {shownPage * PAGE_SIZE + 1} to {shownPage * PAGE_SIZE + pageRows.length} of {rows.length}
          </span>
          <button
            className="btn"
            disabled={shownPage >= pageCount - 1}
            onClick={() => setPage(shownPage + 1)}
            aria-label="More decisions"
          >
            →
          </button>
        </div>
      ) : null}
    </>
  );
}

interface EvidenceItem {
  claim: string;
  value?: string | null;
  source_url?: string | null;
  as_of?: string | null;
}

function hostOf(url: string | null | undefined): string {
  if (!url) return "";
  try {
    return new URL(url).hostname.replace(/^www\./, "");
  } catch {
    return "";
  }
}

interface MarketView {
  id?: string;
  question?: string;
  market_url?: string | null;
  outcomes?: string[];
  implied_probabilities?: number[];
  data_sources?: string[];
}

/** The decided market as the agent saw it, from the step's own snapshot. */
function stepMarket(step: TrajStep, market: unknown): MarketView | undefined {
  const markets = (step.observation_json?.markets ?? []) as MarketView[];
  return markets.find((x) => String(x.id ?? "").toLowerCase() === String(market ?? "").toLowerCase());
}

/** A date the model or the harness wrote: a machine timestamp is shown as a local time,
 *  anything else ("early Dec 2026") as it was written. */
function asOf(text: string): string {
  return /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}/.test(text) ? ts(text) : text;
}

/** A list of facts: the statement on one line, then its figure, source and date under it. */
function EvidenceList({ items, officialHosts }: { items: EvidenceItem[]; officialHosts: Set<string> }) {
  return (
    <ul className="fact-list">
      {items.map((e, i) => {
        const host = hostOf(e.source_url);
        const isLink = /^https?:\/\//.test(e.source_url ?? "");
        return (
          <li key={i}>
            {e.claim}
            <div className="cell-sub">
              {e.value ? <span>{e.value}</span> : null}
              {e.source_url ? (
                isLink ? (
                  <a href={e.source_url} target="_blank" rel="noreferrer">
                    {host || e.source_url}
                  </a>
                ) : (
                  <span>{e.source_url}</span>
                )
              ) : null}
              {e.as_of ? <span>as of {asOf(e.as_of)}</span> : null}
              {host && officialHosts.has(host) ? (
                <span>one of the sources this market is settled from</span>
              ) : null}
            </div>
          </li>
        );
      })}
    </ul>
  );
}

/** The detail of an answer from another run of the same agent, fetched when opened. */
function LoadedDetail({
  runId,
  stepId,
  network,
}: {
  runId: string;
  stepId: number | null;
  network: string | null;
}) {
  const t = useAsync<Trajectory>(() => api.run(runId), [runId], undefined, `run:${runId}`);
  if (t.error) return <ErrorBox message={t.error} />;
  if (!t.data) return <Loading what="answer" />;
  const step = t.data.steps.find((s) => s.step_id === stepId);
  return step ? (
    <DecisionDetail step={step} network={network} />
  ) : (
    <div className="muted">The details of this answer are not stored.</div>
  );
}

/** Everything behind one answer: its odds, its evidence, its sources and the raw reply. */
function DecisionDetail({ step, network }: { step: TrajStep; network: string | null }) {
  const params: Record<string, unknown> = step.action_params_json ?? {};
  const usage = step.llm_usage_json ?? {};
  // BYOK keys report OpenRouter's fee in `cost` and the provider's charge separately.
  // Keep in step with usage_cost() in harness/metrics.py.
  const details = usage.cost_details as { upstream_inference_cost?: unknown } | undefined;
  const upstream = details?.upstream_inference_cost;
  const cost = typeof usage.cost === "number" ? usage.cost : undefined;
  const stepCost =
    typeof upstream === "number" && (usage.is_byok === true || !cost) ? (cost ?? 0) + upstream : cost;
  const citations = Array.isArray(usage.web_citations)
    ? (usage.web_citations as { url?: string; title?: string; snippet?: string }[])
    : [];
  const searchUnsupported = usage.web_search_unsupported === true;
  const evidence = Array.isArray(params.evidence) ? (params.evidence as EvidenceItem[]) : [];
  const dataUsed = Array.isArray(params.data_used) ? (params.data_used as EvidenceItem[]) : [];
  const view = stepMarket(step, params.market_address);
  const officialHosts = new Set((view?.data_sources ?? []).map(hostOf).filter(Boolean));
  const estimates = estimateRows(params.estimates, view?.outcomes, view?.implied_probabilities);
  const address = params.market_address ? String(params.market_address) : "";
  const explorerUrl = explorerAddressUrl(network, address);
  const outcomeIdx = typeof params.outcome_idx === "number" ? params.outcome_idx : null;
  const outcomeName = outcomeIdx === null ? undefined : view?.outcomes?.[outcomeIdx];
  const checked = params.official_source_checked;
  const searches = Number(
    (usage.server_tool_use_details as Record<string, unknown> | undefined)?.web_search_requests ?? 0,
  );
  const reasoning = typeof params.reasoning === "string" ? params.reasoning.trim() : "";
  const delphiUrl = delphiMarketUrl(network, address, view?.market_url);
  const asked = Number(params.size_usdc ?? 0);
  // The settling sources it actually cited, so "it read one" names which.
  const settlingCited = [
    ...new Set(evidence.map((e) => hostOf(e.source_url)).filter((h) => h && officialHosts.has(h))),
  ];
  const thisAnswer = [
    typeof stepCost === "number" ? `cost ${usdCost(stepCost)}` : "cost not reported",
    step.latency_ms != null ? `took ${(step.latency_ms / 1000).toFixed(1)} s` : "",
    searches > 0 ? plural(searches, "web search", "web searches") : "",
  ].filter(Boolean);

  return (
    <div className="decision-detail">
      <dl className="kv">
        {reasoning ? (
          <>
            <dt>Why</dt>
            <dd className="detail-why">{reasoning}</dd>
          </>
        ) : null}
        {estimates.length > 0 ? (
          <>
            <dt>
              <Tip text="The probability the agent gave each outcome when it decided. The gap is how far that is from the market's price.">
                Its odds
              </Tip>
            </dt>
            <dd>
              <table className="estimates">
                <thead>
                  <tr>
                    <th>outcome</th>
                    <th className="num">agent</th>
                    <th className="num">market</th>
                    <th className="num">gap</th>
                  </tr>
                </thead>
                <tbody>
                  {estimates.map((e) => (
                    <tr key={e.label} className={e.label === outcomeName ? "picked" : undefined}>
                      <td>{e.label}</td>
                      <td className="num">{pct(e.estimate)}</td>
                      <td className="num">{pct(e.market)}</td>
                      <td className={`num ${e.market === null ? "" : pnlClass(e.estimate - e.market)}`}>
                        {e.market === null ? "—" : signedPoints(e.estimate - e.market)}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </dd>
          </>
        ) : null}
        {asked > 0 ? (
          <>
            <dt>Size asked for</dt>
            <dd>{usd(asked)}</dd>
          </>
        ) : null}
        {evidence.length > 0 ? (
          <>
            <dt>Evidence</dt>
            <dd>
              <EvidenceList items={evidence} officialHosts={officialHosts} />
            </dd>
          </>
        ) : null}
        {typeof checked === "boolean" ? (
          <>
            <dt>
              <Tip text={TIPS.officialSource}>Settling source</Tip>
            </dt>
            <dd>
              {checked
                ? `The agent says it read one of the sources this market is settled from${
                    settlingCited.length ? ` (${settlingCited.join(", ")})` : ""
                  }.`
                : "The agent says it did not read any of the sources this market is settled from."}
            </dd>
          </>
        ) : null}
        {citations.length > 0 ? (
          <>
            <dt>Web pages read</dt>
            <dd>
              <ul className="fact-list">
                {citations.map((c, i) => (
                  <li key={c.url ?? i} title={c.snippet}>
                    {c.url ? (
                      <a href={c.url} target="_blank" rel="noreferrer">
                        {c.title || c.url}
                      </a>
                    ) : (
                      c.title || "—"
                    )}
                  </li>
                ))}
              </ul>
            </dd>
          </>
        ) : null}
        {dataUsed.length > 0 ? (
          <>
            <dt>
              <Tip text="The prices the harness read from Delphi and put in front of the model for this market.">
                Prices shown
              </Tip>
            </dt>
            <dd>
              <EvidenceList items={dataUsed} officialHosts={new Set()} />
            </dd>
          </>
        ) : null}
        {searchUnsupported ? (
          <>
            <dt>Web search</dt>
            <dd>This model cannot use tools, so the call was repeated without search.</dd>
          </>
        ) : null}
        {params.retried_parse ? (
          <>
            <dt>Reply</dt>
            <dd>The first reply could not be read, so the model was asked once more.</dd>
          </>
        ) : null}
        {address ? (
          <>
            <dt>Market</dt>
            <dd className="detail-links">
              {delphiUrl ? (
                <a href={delphiUrl} target="_blank" rel="noreferrer">
                  Open on Delphi
                </a>
              ) : null}
              {explorerUrl ? (
                <a href={explorerUrl} target="_blank" rel="noreferrer" title={address}>
                  Contract {shortAddr(address)}
                </a>
              ) : (
                <span title={address}>Contract {shortAddr(address)}</span>
              )}
            </dd>
          </>
        ) : null}
        <dt>This answer</dt>
        <dd>{thisAnswer.join(" · ")}</dd>
      </dl>
      {step.llm_response_raw ? (
        <details className="raw-reply">
          <summary>The model&apos;s raw reply</summary>
          <pre className="code">{step.llm_response_raw}</pre>
        </details>
      ) : null}
    </div>
  );
}

// -------------------------------------------------------------------- setup #

function asRecord(v: unknown): Record<string, unknown> | null {
  return v && typeof v === "object" && !Array.isArray(v) ? (v as Record<string, unknown>) : null;
}

function strList(v: unknown): string[] {
  if (!Array.isArray(v)) return [];
  return v.filter((x): x is string => typeof x === "string" && x.trim().length > 0);
}

function orderText(v: unknown): string {
  if (v === "mixed") return "a mix of the most liquid and those closing soonest";
  if (v === "created") return "the newest";
  if (v === "closes_soon") return "those closing soonest";
  return "the most liquid";
}

/** What the agent was told: only the settings that are set. A limit that is off is left out. */
function Setup({
  run,
  benchmark,
  benchmarkId,
  memoryOn,
}: {
  run: TrajRun;
  benchmark: Benchmark | null;
  benchmarkId: string | null;
  memoryOn: boolean | null;
}) {
  const cfg = asRecord(run.config_json);
  const ms = asRecord(cfg?.market_selection) ?? {};
  const params = asRecord(asRecord(cfg?.scaffold)?.params) ?? {};
  const risk = asRecord(cfg?.risk) ?? {};
  const model = asRecord(cfg?.model) ?? {};

  const strategy = (
    <li>
      <Tip text={TIPS.strategy}>Strategy</Tip>: <span className="mono">{run.archetype || "—"}</span>
    </li>
  );
  const modelLine = (
    <li>
      Model: <span className="mono">{run.model_identifier || "—"}</span>, web search{" "}
      {model.web_search !== false ? "on" : "off"}
    </li>
  );
  const download = (
    <a href={`/api/runs/${run.run_id}`} target="_blank" rel="noreferrer">
      Download everything as JSON →
    </a>
  );

  if (benchmarkId) {
    const rules = benchmark?.rules;
    return (
      <>
        <h2>What it was told</h2>
        <div className="grid-2">
          <div className="card">
            <div className="stat-label">This contestant</div>
            <ul className="held-list">
              {strategy}
              {modelLine}
              <li>
                Markets: the {benchmark?.markets_total ?? "…"} markets of the benchmark, one at a
                time
              </li>
            </ul>
            {download}
          </div>
          <div className="card">
            <div className="stat-label">Same for every contestant</div>
            {rules && benchmark ? (
              <ul className="held-list">
                <li>
                  <Tip text={TIPS.budget}>Trading budget</Tip>: {usd(benchmark.budget_usdc)} paper
                  USDC
                </li>
                <li>
                  <Tip text={TIPS.position}>Largest position per market</Tip>:{" "}
                  {usd(rules.max_position_usdc)}
                </li>
                <li>
                  <Tip text={TIPS.edge}>Minimum edge</Tip>: {rules.min_edge}
                </li>
                <li>
                  <Tip text={TIPS.spendCap}>Spend cap</Tip>: {usd(rules.spend_cap_usd)}
                </li>
              </ul>
            ) : (
              <Loading what="rules" />
            )}
            <Link to={`/benchmarks/${benchmarkId}`}>All the rules of this benchmark →</Link>
          </div>
        </div>
      </>
    );
  }

  const categories = strList(ms.categories);
  if (!categories.length && typeof ms.category === "string" && ms.category) categories.push(ms.category);
  const keywords = strList(ms.keywords);
  const picked = [
    categories.length
      ? categories.map((c) => DELPHI_CATEGORIES.find((d) => d.slug === c)?.label ?? c).join(", ")
      : "all categories",
    keywords.length ? `matching ${keywords.join(", ")}` : "",
    typeof ms.max_hours_to_close === "number" ? `closing within ${ms.max_hours_to_close} hours` : "",
  ].filter(Boolean);
  const explicit = strList(ms.market_ids);
  const edge = asNumber(params.edge_threshold);
  const maxTrade = asNumber(risk.max_trade_usdc);
  const maxPosition = asNumber(risk.max_position_per_market_usdc);
  const limits = [
    (asNumber(risk.max_buys) ?? asNumber(risk.max_trades) ?? -1) >= 0
      ? `at most ${plural(asNumber(risk.max_buys) ?? asNumber(risk.max_trades) ?? 0, "buy")} per run`
      : "",
    (asNumber(risk.max_sells) ?? -1) >= 0 ? `at most ${plural(asNumber(risk.max_sells) ?? 0, "sell")} per run` : "",
    (asNumber(risk.max_open_markets) ?? -1) >= 0
      ? `at most ${plural(asNumber(risk.max_open_markets) ?? 0, "open market")}`
      : "",
  ].filter(Boolean);

  return (
    <>
      <h2>What it was told</h2>
      <div className="card">
        <ul className="held-list">
          {strategy}
          {modelLine}
          <li>
            Markets:{" "}
            {ms.mode === "explicit" && explicit.length
              ? `${plural(explicit.length, "market")} chosen by hand`
              : `${picked.join(", ")}; up to ${asNumber(ms.limit) ?? "—"} shown per decision, ${orderText(ms.order_by)} first`}
          </li>
          {edge !== null ? (
            <li>
              <Tip text={TIPS.edge}>Minimum edge</Tip>: {edge}
            </li>
          ) : null}
          {maxTrade !== null ? (
            <li>
              Largest trade: {usd(maxTrade)}
              {maxPosition !== null ? `, largest position in one market: ${usd(maxPosition)}` : ""}
            </li>
          ) : null}
          {limits.length ? <li>Limits: {limits.join(", ")}</li> : null}
          <li>
            Money:{" "}
            {run.mode === "live" ? (
              `real trades on ${typeof cfg?.network === "string" ? cfg.network : "the chain"}`
            ) : (
              <Tip text={TIPS.paper}>paper money</Tip>
            )}
            {runIsContinuous(run) ? ", running continuously" : ", a single run"}
          </li>
          {memoryOn !== null ? (
            <li>
              <Tip text={TIPS.memory}>Memory</Tip>: {memoryOn ? "on" : "off"}
            </li>
          ) : null}
        </ul>
        {download}
      </div>
    </>
  );
}

// ------------------------------------------------------------------- memory #

/** The journal a Trade agent keeps, and what its case reviews found. Shown only when the
 *  agent has memory on or has a journal. */
function Memory({ journal: d, agentName }: { journal: AgentJournal; agentName: string }) {
  const [expanded, setExpanded] = useState(false);
  const text = d.text.trim();
  const { hash } = useLocation();
  useEffect(() => {
    if (hash === "#journal") document.getElementById("journal")?.scrollIntoView({ block: "start" });
  }, [hash]);

  const status = !d.memory_enabled
    ? "Memory is off now, so the journal is no longer read or updated."
    : d.waiting_trades
      ? `${d.waiting_trades} resolved trade(s) waiting. The next run reviews up to ${d.batch_size} resolved markets.`
      : d.reflected_trades
        ? "Caught up with every resolved trade."
        : "Nothing has resolved for this agent yet.";

  return (
    <>
      <h2 id="journal">
        <Tip text={TIPS.memory}>Memory</Tip>
      </h2>
      <div className="card journal-card">
        <div className="journal-meta">
          <span className="muted">
            {[
              status,
              d.reflected_trades ? `${d.reflected_trades} trade(s) learned from` : null,
              d.updated_at ? `updated ${ts(d.updated_at)}` : null,
            ]
              .filter(Boolean)
              .join(" · ")}
          </span>
        </div>
        {text ? (
          <>
            <div className={`journal-text${text.length > 1200 && !expanded ? " collapsed" : ""}`}>
              <Markdown text={text} className="md journal-md" highlightOutcomes />
            </div>
            {text.length > 1200 ? (
              <button className="journal-toggle" onClick={() => setExpanded((v) => !v)}>
                {expanded ? "▴ Collapse" : "▾ Show full journal"}
              </button>
            ) : null}
          </>
        ) : (
          <div className="muted">No journal written yet.</div>
        )}
      </div>
      <CaseReviews agentName={agentName} />
    </>
  );
}

const CATEGORY_LABEL: Record<string, string> = {
  wrong_source: "wrong source",
  stale_data: "stale data",
  misread_rules: "misread rules",
  miscalibrated: "miscalibrated",
  sizing: "sizing",
  timing: "timing",
  sound_unlucky: "sound, unlucky",
  sound_correct: "sound, correct",
  lucky_win: "lucky win",
};
const GOOD_PROCESS = new Set(["sound_unlucky", "sound_correct"]);

/** What the agent's reviews of its resolved bets found. Nothing until one is reviewed. */
function CaseReviews({ agentName }: { agentName: string }) {
  const s = useAsync<LearningSummary>(
    () => api.agentLearning(agentName),
    [agentName],
    30000,
    `learning:${agentName}`,
  );
  const d = s.data;
  if (s.error) return <ErrorBox message={s.error} />;
  const recent = d?.recent ?? [];
  if (!d || (d.diagnosed === 0 && recent.length === 0)) return null;
  const kinds = Object.entries(d.categories ?? {})
    .sort((a, b) => b[1] - a[1])
    .map(([k, v]) => `${CATEGORY_LABEL[k] ?? k} ${v}`)
    .join(" · ");

  return (
    <div className="card" style={{ marginTop: 12 }}>
      <div className="stat-label">Reviews of resolved bets</div>
      <p className="muted" style={{ margin: "6px 0" }}>
        {plural(d.diagnosed, "bet")} reviewed{kinds ? `: ${kinds}` : ""}.
        {d.mistakes
          ? ` ${d.repeat_mistakes} of ${plural(d.mistakes, "mistake")} repeated one it had already written down.`
          : ""}
      </p>
      {recent.length ? (
        <ul className="diagnoses">
          {recent.map((r, i) => (
            <li key={i}>
              <span className={`badge ${GOOD_PROCESS.has(r.category) ? "badge-ok" : "badge-fail"}`}>
                {CATEGORY_LABEL[r.category] ?? r.category}
              </span>{" "}
              <b>{r.question ?? "market"}</b>
              {r.pnl_usdc != null ? <span className={pnlClass(r.pnl_usdc)}> {usd(r.pnl_usdc)}</span> : null}
              <div className="muted">{r.note}</div>
            </li>
          ))}
        </ul>
      ) : null}
    </div>
  );
}
