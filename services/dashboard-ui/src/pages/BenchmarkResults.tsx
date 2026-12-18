import { Fragment, useLayoutEffect, useRef, useState } from "react";
import { Link, useParams } from "react-router-dom";
import { api, errStr } from "../api";
import { benchmarkBadge, benchmarkStatus, closesLabel, probLabel, TIPS } from "../benchmarkText";
import { Badge, ErrorBox, Loading, networkBadge } from "../components/common";
import { ErrorNote } from "../components/ErrorNote";
import { Tip } from "../components/Tip";
import { parseTs, pnlClass, resultsCheckNote, ts, usd } from "../fmt";
import { useAsync } from "../hooks";
import type {
  Benchmark,
  BenchmarkAnswer,
  BenchmarkCell,
  BenchmarkMarketRow,
  BenchmarkStanding,
} from "../types";

function score(n: number | null): string {
  return n === null ? "—" : n.toFixed(3);
}

function positions(s: BenchmarkStanding): string {
  if (s.baseline) return "never bets";
  if (!s.markets_traded) return "no bets";
  const parts = [
    s.won ? `${s.won} won` : "",
    s.lost ? `${s.lost} lost` : "",
    s.sold_early ? `${s.sold_early} sold early` : "",
    s.still_open ? `${s.still_open} open` : "",
  ].filter(Boolean);
  return `${s.markets_traded} bet on: ${parts.join(", ")}`;
}

/** What one contestant did in one market, in a few words. */
function answerText(a: BenchmarkAnswer, outcomes: string[]): string {
  const name = a.outcome_idx !== null ? (outcomes[a.outcome_idx] ?? `#${a.outcome_idx}`) : "";
  switch (a.status) {
    case "filled":
      return `${a.action === "buy" ? "Bought" : "Sold"} ${name} for ${usd(a.fill_usdc)} at ${
        a.fill_price !== null ? a.fill_price.toFixed(3) : "?"
      }`;
    case "rejected":
      return `Wanted to ${a.action} ${name}. Refused: ${a.reason ?? "no reason recorded"}`;
    case "hold":
      return a.probabilities ? "No bet" : "No usable answer";
    default:
      return a.status;
  }
}

/** The line under a forecast. A failure is named in a few words; the full message opens
 *  in a window, because provider errors are long. */
function AnswerLine({ a, outcomes }: { a: BenchmarkAnswer; outcomes: string[] }) {
  if (a.status === "failed")
    return (
      <div>
        The call failed: <ErrorNote message={a.reason} />
      </div>
    );
  if (a.status === "skipped")
    return (
      <div>
        Not asked, because an earlier call ended this contestant's run:{" "}
        <ErrorNote message={a.reason} />
      </div>
    );
  return <div>{answerText(a, outcomes)}</div>;
}

/** Where one contestant's money on one market went, as a sentence. "" when it never traded. */
function moneyTrail(cell: BenchmarkCell | null | undefined): string {
  if (!cell || !cell.result) return "";
  const bought = `Bought for ${usd(cell.bought_usdc)}`;
  if (cell.result === "open")
    return cell.sold_usdc > 0
      ? `${bought}, sold part for ${usd(cell.sold_usdc)}. The rest is still held, so there is no profit or loss yet.`
      : `${bought}. Still held, so there is no profit or loss yet.`;
  const profit = cell.profit_usdc ?? 0;
  const total = `${profit >= 0 ? "+" : ""}${usd(profit)}`;
  // What the shares it still held paid when the market resolved.
  const paidOut = profit + cell.bought_usdc - cell.sold_usdc;
  if (cell.result === "sold")
    return `${bought}, sold for ${usd(cell.sold_usdc)} before the result${
      paidOut >= 0.005 ? `, and a leftover paid out ${usd(paidOut)}` : ""
    }: ${total}.`;
  const part = cell.sold_usdc > 0 ? `, sold part for ${usd(cell.sold_usdc)}` : "";
  return cell.result === "won"
    ? `${bought}${part}. The shares it held paid out ${usd(paidOut)}: ${total}.`
    : `${bought}${part}. The shares it held paid out nothing: ${total}.`;
}

function CellView({ cell, row }: { cell: BenchmarkCell | null | undefined; row: BenchmarkMarketRow }) {
  if (!cell || cell.calls === 0) return <span className="muted">not asked yet</span>;
  const winner = row.winning_outcome_idx;
  const probs = cell.probabilities;
  const pick = probs ? probs.indexOf(Math.max(...probs)) : null;
  const mark =
    winner === null || pick === null ? null : pick === winner ? (
      <span className="pos" title="Its likeliest outcome was the result">
        {" "}
        ✓
      </span>
    ) : (
      <span className="neg" title="Its likeliest outcome was not the result">
        {" "}
        ✗
      </span>
    );
  const last = probs ? probLabel(row.outcomes, probs) : null;
  // Its first-round forecast, shown only when it has since changed its mind about the
  // likeliest outcome: that is when the mark and the money can point different ways.
  const opening = cell.opening_probabilities;
  const changedMind = !!opening && pick !== null && opening.indexOf(Math.max(...opening)) !== pick;
  return (
    <>
      <div className="mono">
        {last ?? <span className="muted">no forecast</span>}
        {mark}
      </div>
      {changedMind ? <div className="cell-sub">at first {probLabel(row.outcomes, opening)}</div> : null}
      {cell.result ? (
        <div className="cell-sub" title={moneyTrail(cell)}>
          {cell.result === "open"
            ? `bet ${usd(Math.max(0, cell.bought_usdc - cell.sold_usdc))}, open`
            : null}
          {cell.result === "sold" ? "sold early" : null}
          {cell.result === "won" ? "bet won" : null}
          {cell.result === "lost" ? "bet lost" : null}
          {cell.profit_usdc !== null ? (
            <span className={pnlClass(cell.profit_usdc)}>
              {" "}
              {cell.profit_usdc >= 0 ? "+" : ""}
              {usd(cell.profit_usdc)}
            </span>
          ) : null}
        </div>
      ) : null}
    </>
  );
}

/** A model's reasoning: the first lines, whole, with a link to open the rest in place. */
function Reasoning({ text }: { text: string }) {
  const [open, setOpen] = useState(false);
  const [cut, setCut] = useState(false);
  const ref = useRef<HTMLParagraphElement>(null);
  // Measured again whenever the box changes size: a reasoning that fit in 8 lines can
  // overflow after the window narrows, and the link must then appear.
  useLayoutEffect(() => {
    const el = ref.current;
    if (!el || open) return;
    const measure = () => setCut(el.scrollHeight > el.clientHeight + 1);
    measure();
    const ro = new ResizeObserver(measure);
    ro.observe(el);
    return () => ro.disconnect();
  }, [text, open]);
  return (
    <>
      <p ref={ref} className={`answer-why${open ? "" : " clamped"}`}>
        {text}
      </p>
      {cut ? (
        <button className="journal-toggle" onClick={() => setOpen((v) => !v)}>
          {open ? "▴ Show less" : "▾ Show full reasoning"}
        </button>
      ) : null}
    </>
  );
}

/** Everything said about one market: each contestant's answers with reasoning, in order. */
function MarketDetail({
  benchmarkId,
  address,
  row,
}: {
  benchmarkId: string;
  address: string;
  row: BenchmarkMarketRow;
}) {
  const d = useAsync(
    () => api.benchmarkMarket(benchmarkId, address),
    [benchmarkId, address],
    undefined,
    `benchmark-market:${benchmarkId}:${address}`,
  );
  if (d.error) return <ErrorBox message={d.error} />;
  if (!d.data) return <Loading what="answers" />;
  const m = d.data;
  const readings = new Map(m.readings.map((r) => [r.reading_id, r]));
  return (
    <div className="market-detail">
      <div className="muted">
        Price readings:{" "}
        {m.readings
          .map(
            (r) =>
              `${r.kind === "opening" ? "first round" : "re-check"} ${ts(r.at)}: ${probLabel(m.outcomes, r.implied_probabilities)}`,
          )
          .join("  →  ")}
      </div>
      <div className="detail-grid">
        {m.contestants.map((c) => (
          <div key={c.contestant_id} className="card">
            <div className="stat-label">{c.label}</div>
            {c.answers.length === 0 ? <div className="muted">Not asked yet.</div> : null}
            {c.answers.map((a, i) => {
              const shown = a.reading_id !== null ? readings.get(a.reading_id) : undefined;
              return (
                <div key={i} className="answer">
                  <div>
                    <b>{a.kind === "opening" ? "First round" : "Re-check"}</b>{" "}
                    <span className="muted">
                      {ts(a.at)}
                      {shown ? `, shown ${probLabel(m.outcomes, shown.implied_probabilities)}` : ""}
                    </span>
                  </div>
                  <div className="mono">
                    Forecast: {a.probabilities ? probLabel(m.outcomes, a.probabilities) : "none"}
                  </div>
                  <AnswerLine a={a} outcomes={m.outcomes} />
                  {a.reasoning ? <Reasoning text={a.reasoning} /> : null}
                  {a.run_id ? (
                    <Link to={`/runs/${a.run_id}`} className="muted">
                      Full record of this contestant →
                    </Link>
                  ) : null}
                </div>
              );
            })}
            {moneyTrail(row.contestants[c.contestant_id]) ? (
              <div className="answer">
                <b>Its money on this market</b>
                <div>{moneyTrail(row.contestants[c.contestant_id])}</div>
              </div>
            ) : null}
          </div>
        ))}
      </div>
    </div>
  );
}

/** Trading on this market has ended. It may still be waiting for its result. */
function hasClosed(m: BenchmarkMarketRow): boolean {
  return !!m.resolves_at && parseTs(m.resolves_at).getTime() <= Date.now();
}

/** Column widths of the market table, in percent. They are fixed, so opening a row cannot
 *  move the columns. Contestants get 13% each until the market column reaches its floor. */
function marketColumns(contestants: number): { market: number; price: number; result: number; each: number } {
  const crowded = contestants > 4;
  const price = crowded ? 10 : 13;
  const result = crowded ? 8 : 9;
  const market = Math.max(crowded ? 26 : 30, 100 - price - result - 13 * contestants);
  return { market, price, result, each: (100 - market - price - result) / Math.max(1, contestants) };
}

function Standings({ b, rows }: { b: Benchmark; rows: BenchmarkStanding[] }) {
  const resolved = b.results?.markets_resolved ?? 0;
  // A contestant's name opens its run page: every answer it gave in this benchmark.
  const runOf = new Map(b.contestants.map((c) => [c.contestant_id, c.run_id ?? null]));
  return (
    <table>
      <thead>
        <tr>
          <th>Contestant</th>
          <th>
            <Tip text={TIPS.accuracy}>Forecast accuracy</Tip>
          </th>
          <th>
            <Tip text={TIPS.openingAccuracy}>First round only</Tip>
          </th>
          <th>
            <Tip text={TIPS.vsMarket}>Closer than the market</Tip>
          </th>
          <th>
            <Tip text={TIPS.profit}>Profit</Tip>
          </th>
          <th>
            <Tip text={TIPS.ret}>Return</Tip>
          </th>
          <th>
            <Tip text={TIPS.positions} align="right">
              Bets
            </Tip>
          </th>
          <th>
            <Tip text={TIPS.cost} align="right">
              Model cost
            </Tip>
          </th>
        </tr>
      </thead>
      <tbody>
        {rows.map((s) => (
          <tr key={s.contestant_id} className={s.baseline ? "baseline-row" : undefined}>
            <td>
              {s.baseline ? (
                <Tip text={TIPS.baseline}>{s.label}</Tip>
              ) : (
                <>
                  {runOf.get(s.contestant_id) ? (
                    <Link
                      to={`/runs/${runOf.get(s.contestant_id)}`}
                      title="Open every answer this contestant gave"
                    >
                      <b>{s.label}</b>
                    </Link>
                  ) : (
                    <b>{s.label}</b>
                  )}{" "}
                  {s.status !== "ok" ? (
                    <ErrorNote
                      message={s.note}
                      title={s.status === "capped" ? "Spend cap reached" : undefined}
                      className="badge badge-fail"
                    />
                  ) : null}
                  <div className="cell-sub">
                    {s.model_identifier} · {s.archetype}
                  </div>
                </>
              )}
            </td>
            <td className="mono">{score(s.forecast_accuracy)}</td>
            <td className="mono">{score(s.opening_accuracy)}</td>
            <td className="mono">
              {s.baseline || !s.compared_with_market
                ? "—"
                : `${s.closer_than_market} of ${s.compared_with_market}`}
            </td>
            <td className={`mono ${s.baseline ? "" : pnlClass(s.profit_usdc)}`}>
              {s.baseline ? "—" : resolved || s.sold_early ? usd(s.profit_usdc) : "—"}
            </td>
            <td className="mono">
              {s.baseline || !(resolved || s.sold_early) || s.return_pct === null
                ? "—"
                : `${s.return_pct.toFixed(1)}%`}
            </td>
            <td>{positions(s)}</td>
            <td className="mono">
              {s.baseline ? "—" : `${usd(s.model_cost_usd)} (${s.model_calls} calls)`}
            </td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

/** One benchmark: the verdict, the standings, and every market side by side. */
export function BenchmarkResults() {
  const { benchmarkId = "" } = useParams();
  const data = useAsync(
    () => api.benchmark(benchmarkId),
    [benchmarkId],
    6000,
    `benchmark:${benchmarkId}`,
  );
  const [open, setOpen] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [actionErr, setActionErr] = useState<string | null>(null);
  const [note, setNote] = useState<string | null>(null);

  if (data.error && !data.data) return <ErrorBox message={data.error} />;
  if (!data.data) return <Loading what="benchmark" />;
  const b = data.data;
  const r = b.results;
  const contestants = b.contestants;
  const cols = marketColumns(contestants.length);
  const running = b.status === "opening" || b.status === "created";
  const asked = r ? r.markets.filter((m) => Object.values(m.contestants).some((c) => c && c.calls > 0)).length : 0;
  const rechecks = r ? r.markets.reduce((n, m) => n + m.rechecks, 0) : 0;
  // Markets with no result yet: trading has closed and Delphi has not settled them, or still trading.
  const unresolved = r ? r.markets.filter((m) => m.winning_outcome_idx === null) : [];
  const waiting = unresolved.filter(hasClosed).length;
  const trading = unresolved.length - waiting;
  // The verdict says what happened; the provider's own message, when there is one, follows
  // "Reason:" in the stored error and opens in a window.
  const failReason = b.error?.split(" Reason: ")[1];
  const lastClose = r
    ? r.markets
        .map((m) => m.resolves_at)
        .filter((x): x is string => !!x)
        .sort()
        .pop()
    : undefined;

  async function act(fn: () => Promise<unknown>, done?: (v: unknown) => string | null) {
    setBusy(true);
    setActionErr(null);
    setNote(null);
    try {
      const v = await fn();
      setNote(done ? done(v) : null);
    } catch (e) {
      setActionErr(errStr(e));
    } finally {
      setBusy(false);
      data.reload();
    }
  }

  return (
    <>
      <div className="toolbar">
        <div>
          <h1>{b.name}</h1>
          <p className="subtitle">
            <Badge kind={benchmarkBadge(b.status)}>{benchmarkStatus(b)}</Badge>{" "}
            {networkBadge(b.network)} <Badge kind="paper">paper money</Badge>{" "}
            {lastClose && b.status === "watching" ? `The last market ${closesLabel(lastClose)}.` : ""}
          </p>
        </div>
        <span className="spacer" />
        {b.status === "watching" ? (
          <button
            className="btn"
            disabled={busy}
            title="Ask the chain now how the closed markets came out"
            onClick={() =>
              act(
                () => api.checkBenchmarkResults(b.benchmark_id),
                (v) => resultsCheckNote(v as { checked: number; resolved_now: number; errors: number }),
              )
            }
          >
            Check results now
          </button>
        ) : null}
        {running || b.status === "watching" ? (
          <button
            className="btn btn-danger"
            disabled={busy}
            title={
              running
                ? "Stops before the next market. Answers already given are kept."
                : "Stops re-checks and stops waiting for results. Answers already given are kept."
            }
            onClick={() => act(() => api.stopBenchmark(b.benchmark_id))}
          >
            Stop
          </button>
        ) : null}
      </div>

      {actionErr ? <ErrorBox message={actionErr} /> : null}
      {note ? <div className="okbox">{note}</div> : null}

      {r ? (
        <div className={`card verdict verdict-${r.verdict.kind}`}>
          <div className="stat-label">Verdict</div>
          <div className="verdict-text">{r.verdict.text}</div>
          {b.status === "failed" && failReason ? (
            <div>
              Reason: <ErrorNote message={failReason} />
            </div>
          ) : null}
          <div className="muted">
            {running
              ? `Asked about ${asked} of ${r.markets_total + b.dropped.length} markets so far. Markets go one after another, about a minute each.`
              : [
                  `${r.markets_resolved} of ${r.markets_total} markets resolved.`,
                  waiting ? `${waiting} closed, waiting for Delphi to settle.` : "",
                  trading ? `${trading} still trading.` : "",
                  `${rechecks} re-check${rechecks === 1 ? "" : "s"} so far.`,
                ]
                  .filter(Boolean)
                  .join(" ")}
          </div>
        </div>
      ) : null}

      {b.dropped.length ? (
        <div className="okbox">
          {b.dropped.length} market{b.dropped.length === 1 ? " was" : "s were"} left out for every
          contestant: {b.dropped.map((d) => `${d.question ?? d.market_address} (${d.reason})`).join("; ")}
        </div>
      ) : null}

      {r ? (
        <>
          <h2>Standings</h2>
          <Standings b={b} rows={r.standings} />

          <h2>Market by market</h2>
          <p className="muted">
            Click a market to read each contestant&apos;s reasoning. ✓ and ✗ judge a
            contestant&apos;s last forecast, not its bet. The line under it is the money its bets
            made, so a contestant can end on the wrong forecast and still have made money by
            selling earlier.
          </p>
          <table className="markets-table">
            <colgroup>
              <col style={{ width: `${cols.market}%` }} />
              <col style={{ width: `${cols.price}%` }} />
              <col style={{ width: `${cols.result}%` }} />
              {contestants.map((c) => (
                <col key={c.contestant_id} style={{ width: `${cols.each}%` }} />
              ))}
            </colgroup>
            <thead>
              <tr>
                <th>Market</th>
                <th>
                  <Tip text="The market's own probability at the first round, and at the latest re-check if there was one.">
                    Market price
                  </Tip>
                </th>
                <th>Result</th>
                {contestants.map((c) => (
                  <th key={c.contestant_id}>{c.label}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {r.markets.map((m) => (
                <Fragment key={m.market_address}>
                  <tr
                    className="clickable"
                    onClick={() => setOpen(open === m.market_address ? null : m.market_address)}
                  >
                    <td className="with-arrow">
                      <span className="row-arrow" aria-hidden="true">
                        {open === m.market_address ? "▾" : "▸"}
                      </span>
                      {m.question}
                      <div className="cell-sub">
                        {m.category}
                        {m.resolves_at ? ` · ${closesLabel(m.resolves_at)}` : ""}
                        {m.market_url ? (
                          <>
                            {" · "}
                            <a
                              href={m.market_url}
                              target="_blank"
                              rel="noreferrer"
                              onClick={(e) => e.stopPropagation()}
                            >
                              open on Delphi
                            </a>
                          </>
                        ) : null}
                      </div>
                    </td>
                    <td className="mono">
                      {probLabel(m.outcomes, m.opening_probabilities)}
                      {m.rechecks ? (
                        <div className="cell-sub">
                          now {probLabel(m.outcomes, m.latest_probabilities)}{" "}
                          <span className="nowrap">
                            ({m.rechecks} re-check{m.rechecks === 1 ? "" : "s"})
                          </span>
                        </div>
                      ) : null}
                    </td>
                    <td>
                      {m.winning_outcome_idx === null ? (
                        hasClosed(m) ? (
                          <span
                            className="muted"
                            title="Trading has closed. Delphi has not recorded the result yet."
                          >
                            awaiting result
                          </span>
                        ) : (
                          <span className="muted">open</span>
                        )
                      ) : (
                        <b>{m.outcomes[m.winning_outcome_idx] ?? `#${m.winning_outcome_idx}`}</b>
                      )}
                    </td>
                    {contestants.map((c) => (
                      <td key={c.contestant_id}>
                        <CellView cell={m.contestants[c.contestant_id]} row={m} />
                      </td>
                    ))}
                  </tr>
                  {open === m.market_address ? (
                    <tr className="detail-row">
                      <td colSpan={3 + contestants.length}>
                        <MarketDetail benchmarkId={b.benchmark_id} address={m.market_address} row={m} />
                      </td>
                    </tr>
                  ) : null}
                </Fragment>
              ))}
            </tbody>
          </table>

          <h2>The rules of this benchmark</h2>
          <div className="grid-2">
            <div className="card">
              <div className="stat-label">Same for every contestant</div>
              <ul className="held-list">
                <li>
                  <Tip text={TIPS.budget}>Trading budget</Tip>: {usd(b.budget_usdc)} paper USDC
                </li>
                <li>
                  <Tip text={TIPS.position}>Largest position per market</Tip>:{" "}
                  {usd(b.rules.max_position_usdc)}
                </li>
                <li>
                  <Tip text={TIPS.edge}>Minimum edge</Tip>: {b.rules.min_edge}
                </li>
                <li>
                  <Tip text={TIPS.recheck}>Re-check</Tip>:{" "}
                  {b.rules.recheck_points === null
                    ? "off"
                    : `when a price moves ${Math.round(b.rules.recheck_points * 100)} points, at most ${b.held_constant.max_rechecks_per_market} per market`}
                </li>
                <li>
                  <Tip text={TIPS.webSearch}>Web search</Tip>:{" "}
                  {!b.rules.web_search
                    ? "off"
                    : b.rules.max_searches_per_call === null
                      ? "on, with no limit on searches per call"
                      : `up to ${b.rules.max_searches_per_call} search${b.rules.max_searches_per_call === 1 ? "" : "es"} per call`}
                </li>
                <li>
                  <Tip text={TIPS.spendCap}>Spend cap per contestant</Tip>: {usd(b.rules.spend_cap_usd)}
                </li>
                <li>
                  Temperature {b.held_constant.temperature}, replies up to{" "}
                  {b.held_constant.max_tokens.toLocaleString()} tokens, memory off
                </li>
                <li>One price reading per market, shown to everyone at the same moment</li>
              </ul>
            </div>
            <div className="card">
              <div className="stat-label">What these results cannot tell you</div>
              <ul className="held-list">
                {r.limits.map((l, i) => (
                  <li key={i}>{l}</li>
                ))}
              </ul>
              <a href={`/api/benchmarks/${b.benchmark_id}`} target="_blank" rel="noreferrer">
                Download everything as JSON →
              </a>
            </div>
          </div>
        </>
      ) : null}
    </>
  );
}
