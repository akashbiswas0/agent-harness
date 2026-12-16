import { useEffect, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { api, errCode, errStr } from "../api";
import { closesLabel, probLabel, TIPS } from "../benchmarkText";
import { ErrorBox, networkBadge } from "../components/common";
import { TypedConfirmModal } from "../components/LaunchModals";
import { ModelPicker } from "../components/ModelPicker";
import { Tip } from "../components/Tip";
import { useAsync } from "../hooks";
import type {
  BenchmarkEstimate,
  BenchmarkRules,
  ContestantInput,
  Snapshot,
} from "../types";
import { CheckboxLabel, FieldHint, NumberField } from "./configure/fields";

const STEPS = ["Network and money", "Markets", "Contestants", "Rules"] as const;

const CHOOSE_BY: Record<string, string> = {
  random: "A random mix, spread across categories",
  closes_soon: "The ones that close soonest",
  liquidity: "The most traded ones",
};

const WITHIN: Record<number, string> = { 24: "1 day", 72: "3 days", 168: "7 days" };

/** Markets shown at a time in the snapshot list. */
const PAGE_SIZE = 10;

/** How the time a market has left is cut up, by the number of re-checks allowed. */
const PARTS: Record<number, string> = { 2: "half", 3: "third" };

function range(from: number, to: number): number[] {
  return Array.from({ length: Math.max(0, to - from + 1) }, (_, i) => from + i);
}

/** Dollars, with a third decimal for amounts under ten cents (one call of a cheap model). */
function dollars(n: number): string {
  return `$${n.toFixed(n > 0 && n < 0.095 ? 3 : 2)}`;
}

type Err = { message: string; code: string | null };

function newContestant(): ContestantInput {
  return { label: "", model_identifier: "", archetype: "default" };
}

/** New benchmark: four short steps, then Start. Everything on the Rules step is shared by
 *  every contestant; only the model and the strategy can differ. */
export function BenchmarkSetup() {
  const navigate = useNavigate();
  const [step, setStep] = useState(0);
  const options = useAsync(() => api.benchmarkOptions(), [], undefined, "benchmark:options");
  const nets = useAsync(() => api.sidecarNetworks(), [], 8000, "sidecar:networks");
  const models = useAsync(() => api.models(), [], undefined, "models");
  const archetypes = useAsync(() => api.archetypes(), [], undefined, "archetypes");
  const network = nets.data?.current_network ?? null;

  // Step 2: markets
  const [count, setCount] = useState(20);
  const [categories, setCategories] = useState<string[]>([]); // empty = every category
  const [within, setWithin] = useState(72);
  const [chooseBy, setChooseBy] = useState("random");
  const [skipDecided, setSkipDecided] = useState(true);
  const [snapshot, setSnapshot] = useState<Snapshot | null>(null);
  const [page, setPage] = useState(0);
  const [generating, setGenerating] = useState(false);
  const [snapErr, setSnapErr] = useState<Err | null>(null);

  // Step 3: contestants
  const [contestants, setContestants] = useState<ContestantInput[]>([
    newContestant(),
    newContestant(),
  ]);

  // Step 4: rules
  const [rules, setRules] = useState<BenchmarkRules>({
    budget_usdc: null,
    max_position_usdc: 50,
    min_edge: 0.05,
    recheck_points: 0.1,
    max_rechecks_per_market: 2,
    web_search: true,
    max_searches_per_call: 5,
    spend_cap_usd: 5,
  });
  const [estimate, setEstimate] = useState<BenchmarkEstimate | null>(null);
  const [starting, setStarting] = useState(false);
  const [startErr, setStartErr] = useState<Err | null>(null);
  const [confirmSpend, setConfirmSpend] = useState(false);

  const limits = options.data;
  const minCount = limits?.market_count.min ?? 5;
  const maxCount = limits?.market_count.max ?? 100;
  const maxContestants = limits?.contestants.max ?? 6;
  const marketCount = snapshot?.markets?.length ?? 0;
  // The snapshot list, ten at a time. Removing the last market of a page steps back one.
  const pageCount = Math.max(1, Math.ceil(marketCount / PAGE_SIZE));
  const shownPage = Math.min(page, pageCount - 1);
  const pageMarkets = (snapshot?.markets ?? []).slice(shownPage * PAGE_SIZE, (shownPage + 1) * PAGE_SIZE);
  const rechecksOn = (estimate?.max_rechecks_per_market ?? 0) > 0;
  // `?.` on the two newer settings: a dashboard server that has not been restarted yet
  // does not send them.
  const searchDefault = limits?.rules.max_searches_per_call?.default ?? 5;
  const searchChoices = range(1, limits?.rules.max_searches_per_call?.max ?? 5);
  const recheckChoices = range(1, limits?.rules.max_rechecks_per_market?.max ?? 3);
  const lastClose = (snapshot?.markets ?? [])
    .map((m) => m.resolves_at)
    .filter((x): x is string => !!x)
    .sort()
    .pop();
  const defaultBudget = marketCount * rules.max_position_usdc;
  const ready = contestants.filter((c) => c.model_identifier.trim() !== "");
  const contestantsOk = ready.length === contestants.length && contestants.length >= 1;
  const differInBoth =
    new Set(contestants.map((c) => c.model_identifier.trim())).size > 1 &&
    new Set(contestants.map((c) => c.archetype)).size > 1;
  const canStart = !!snapshot && marketCount > 0 && contestantsOk && !!network;

  function setContestant(i: number, patch: Partial<ContestantInput>) {
    setContestants((cs) => cs.map((c, j) => (j === i ? { ...c, ...patch } : c)));
  }

  function toggleCategory(value: string) {
    setCategories((cs) => (cs.includes(value) ? cs.filter((c) => c !== value) : [...cs, value]));
  }

  async function generate() {
    setGenerating(true);
    setSnapErr(null);
    try {
      const clamped = Math.max(minCount, Math.min(maxCount, Math.round(count) || minCount));
      setCount(clamped);
      setPage(0);
      setSnapshot(
        await api.generateSnapshot({
          count: clamped,
          categories,
          closes_within_hours: within,
          choose_by: chooseBy,
          skip_decided: skipDecided,
        }),
      );
    } catch (e) {
      setSnapErr({ message: errStr(e), code: errCode(e) });
    } finally {
      setGenerating(false);
    }
  }

  async function removeMarket(address: string) {
    if (!snapshot) return;
    try {
      setSnapshot(await api.removeSnapshotMarket(snapshot.snapshot_id, address));
    } catch (e) {
      setSnapErr({ message: errStr(e), code: errCode(e) });
    }
  }

  // The estimate follows the form on the last step. A short delay keeps typing from
  // sending a request per keystroke.
  const estimateKey = JSON.stringify([snapshot?.snapshot_id, marketCount, contestants, rules]);
  useEffect(() => {
    if (step !== 3 || !snapshot || !contestantsOk) {
      setEstimate(null);
      return;
    }
    let active = true;
    const timer = setTimeout(() => {
      api
        .benchmarkEstimate({ snapshot_id: snapshot.snapshot_id, contestants, rules })
        .then((e) => {
          if (active) setEstimate(e);
        })
        .catch(() => {
          if (active) setEstimate(null);
        });
    }, 350);
    return () => {
      active = false;
      clearTimeout(timer);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [step, estimateKey]);

  async function start(spendAck: boolean) {
    if (!snapshot) return;
    setStarting(true);
    setStartErr(null);
    try {
      const b = await api.startBenchmark({
        snapshot_id: snapshot.snapshot_id,
        money: "paper",
        contestants,
        rules,
        spend_ack: spendAck,
      });
      navigate(`/benchmarks/${b.benchmark_id}`);
    } catch (e) {
      setStartErr({ message: errStr(e), code: errCode(e) });
      setConfirmSpend(false);
    } finally {
      setStarting(false);
    }
  }

  const fill = (step / (STEPS.length - 1)) * 100;

  return (
    <>
      <h1>New benchmark</h1>
      <p className="subtitle">
        Four short steps. Every contestant gets the same markets, the same prices and the same
        rules. Only the model and the strategy can differ.
      </p>

      <nav className="stepper stepper-4" aria-label="Benchmark setup steps">
        <div className="stepper-track" aria-hidden>
          <div className="stepper-fill" style={{ width: `${fill}%` }} />
        </div>
        <ol>
          {STEPS.map((label, i) => (
            <li
              key={label}
              className={`stepper-${i === step ? "current" : i < step ? "done" : "todo"}`}
            >
              <button
                type="button"
                onClick={() => setStep(i)}
                aria-current={i === step ? "step" : undefined}
              >
                <span className="stepper-num">{i + 1}</span>
                <span className="stepper-label">{label}</span>
              </button>
            </li>
          ))}
        </ol>
      </nav>

      <div className="card step-card">
        {step === 0 ? (
          <>
            <h2 className="step-title">
              <span className="step-title-num">Step 1 of 4</span> Network and money
            </h2>
            <p className="step-intro">
              Where the markets come from, and what the contestants trade with. Both are the
              same for every contestant.
            </p>
            <div className="form-grid">
              <div className="field">
                <label>Network</label>
                {network ? (
                  <div>
                    {networkBadge(network)}{" "}
                    <span className="muted">The sidecar is connected to {network}.</span>
                  </div>
                ) : (
                  <ErrorBox
                    code="sidecar_down"
                    message="The sidecar (chain connection) isn't running, so markets can't be read."
                  />
                )}
                <FieldHint>
                  Markets are read from the network the sidecar is connected to. To use the
                  other network, switch the sidecar on the <Link to="/live">Live page</Link>.
                </FieldHint>
              </div>
              <div className="field">
                <label>
                  <Tip text={TIPS.paper}>Money</Tip>
                </label>
                <label className="choice">
                  <input type="radio" checked readOnly /> Paper money (recommended)
                </label>
                <label className="choice choice-off">
                  <input type="radio" disabled /> Test tokens (testnet): not built yet
                </label>
                <label className="choice choice-off">
                  <input type="radio" disabled /> Real money (mainnet): not built yet
                </label>
                <FieldHint>
                  With paper money every contestant&apos;s trade fills at the same price, which is
                  what makes the comparison fair.
                </FieldHint>
              </div>
            </div>
          </>
        ) : null}

        {step === 1 ? (
          <>
            <h2 className="step-title">
              <span className="step-title-num">Step 2 of 4</span> Markets
            </h2>
            <p className="step-intro">
              Choose what kind of markets you want and how many, then generate a{" "}
              <Tip text={TIPS.snapshot}>snapshot</Tip>. You can remove single markets from the
              list afterwards.
            </p>
            <div className="form-grid">
              <div className="field">
                <label>How many markets</label>
                <NumberField value={count} onChange={setCount} step="1" min={String(minCount)} />
                <FieldHint>
                  Any number from {minCount} to {maxCount}. More markets give a more trustworthy
                  result and cost more: each contestant makes one model call per market, plus
                  re-checks.
                </FieldHint>
              </div>
              <div className="field">
                <label>Closing within</label>
                <select value={within} onChange={(e) => setWithin(Number(e.target.value))}>
                  {(limits?.closes_within_hours.choices ?? [24, 72, 168]).map((h) => (
                    <option key={h} value={h}>
                      {WITHIN[h] ?? `${h} hours`}
                    </option>
                  ))}
                </select>
                <FieldHint>
                  This sets how long the benchmark runs: it ends when its last market closes
                  and has a result.
                </FieldHint>
              </div>
              <div className="field">
                <label>Which ones, when more match than you asked for</label>
                <select value={chooseBy} onChange={(e) => setChooseBy(e.target.value)}>
                  {(limits?.choose_by.choices ?? Object.keys(CHOOSE_BY)).map((c) => (
                    <option key={c} value={c}>
                      {CHOOSE_BY[c] ?? c}
                    </option>
                  ))}
                </select>
              </div>
              <div className="field">
                <label>Categories</label>
                <div className="chip-row">
                  <button
                    type="button"
                    className={`chip${categories.length === 0 ? " chip-on" : ""}`}
                    onClick={() => setCategories([])}
                  >
                    All
                  </button>
                  {(limits?.categories ?? []).map((c) => (
                    <button
                      type="button"
                      key={c.value}
                      className={`chip${categories.includes(c.value) ? " chip-on" : ""}`}
                      onClick={() => toggleCategory(c.value)}
                    >
                      {c.label}
                    </button>
                  ))}
                </div>
              </div>
            </div>
            <CheckboxLabel
              checked={skipDecided}
              onChange={setSkipDecided}
              title="A market priced at 95% or more is as good as decided, so there is nothing left to forecast."
            >
              Leave out markets that are already decided (one outcome at 95% or more)
            </CheckboxLabel>
            <div className="toolbar" style={{ marginTop: 14 }}>
              <button className="btn btn-primary" onClick={generate} disabled={generating || !network}>
                {generating ? "Generating…" : snapshot ? "Generate again" : "Generate snapshot"}
              </button>
              {generating ? (
                <span className="muted">Reading markets and prices. This takes up to a minute.</span>
              ) : null}
            </div>
            {snapErr ? <ErrorBox message={snapErr.message} code={snapErr.code} /> : null}
            {snapshot?.markets ? (
              <>
                <h3>
                  {snapshot.markets.length} markets {networkBadge(snapshot.network)}
                </h3>
                {snapshot.note ? <div className="okbox">{snapshot.note}</div> : null}
                <p className="muted">
                  {snapshot.matched_count} markets matched your filters.
                  {snapshot.unpriced_count
                    ? ` ${snapshot.unpriced_count} had no readable price and were left out.`
                    : ""}
                </p>
                <table>
                  <thead>
                    <tr>
                      <th>Market</th>
                      <th>Category</th>
                      <th>Price now</th>
                      <th>Closes</th>
                      <th />
                    </tr>
                  </thead>
                  <tbody>
                    {pageMarkets.map((m) => (
                      <tr key={m.market_address}>
                        <td>
                          {m.market_url ? (
                            <a href={m.market_url} target="_blank" rel="noreferrer">
                              {m.question}
                            </a>
                          ) : (
                            m.question
                          )}
                        </td>
                        <td>{m.category}</td>
                        <td className="mono">{probLabel(m.outcomes, m.implied_probabilities)}</td>
                        <td className="muted">{closesLabel(m.resolves_at).replace(/^closes /, "") || "—"}</td>
                        <td className="right">
                          <button
                            className="linkbtn"
                            title="Take this market out of the snapshot"
                            onClick={() => removeMarket(m.market_address)}
                          >
                            remove
                          </button>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
                {pageCount > 1 ? (
                  <div className="pager">
                    <button
                      className="btn"
                      disabled={shownPage === 0}
                      onClick={() => setPage(shownPage - 1)}
                      aria-label="Previous markets"
                    >
                      ←
                    </button>
                    <span className="muted">
                      {shownPage * PAGE_SIZE + 1} to {shownPage * PAGE_SIZE + pageMarkets.length} of{" "}
                      {snapshot.markets.length}
                    </span>
                    <button
                      className="btn"
                      disabled={shownPage >= pageCount - 1}
                      onClick={() => setPage(shownPage + 1)}
                      aria-label="More markets"
                    >
                      →
                    </button>
                  </div>
                ) : null}
              </>
            ) : null}
          </>
        ) : null}

        {step === 2 ? (
          <>
            <h2 className="step-title">
              <span className="step-title-num">Step 3 of 4</span> Contestants
            </h2>
            <p className="step-intro">
              One to {maxContestants}. A contestant is a model and a{" "}
              <Tip text={TIPS.strategy}>strategy</Tip>. These are the only things that differ
              between contestants. One contestant alone is compared with the market price.
            </p>
            <table>
              <thead>
                <tr>
                  <th>Model</th>
                  <th>
                    <Tip text={TIPS.strategy}>Strategy</Tip>
                  </th>
                  <th>Name in the results (optional)</th>
                  <th />
                </tr>
              </thead>
              <tbody>
                {contestants.map((c, i) => (
                  <tr key={i}>
                    <td>
                      <ModelPicker
                        models={models.data ?? []}
                        placeholder="Pick a model, or type part of its name"
                        value={c.model_identifier}
                        onChange={(model) => setContestant(i, { model_identifier: model })}
                      />
                    </td>
                    <td>
                      <select
                        value={c.archetype}
                        onChange={(e) => setContestant(i, { archetype: e.target.value })}
                        title={archetypes.data?.summaries?.[c.archetype]}
                      >
                        {(archetypes.data?.archetypes ?? ["default"]).map((a) => (
                          <option key={a} value={a}>
                            {a}
                          </option>
                        ))}
                      </select>
                    </td>
                    <td>
                      <input
                        placeholder={c.model_identifier.split("/").pop() || "model name"}
                        value={c.label}
                        onChange={(e) => setContestant(i, { label: e.target.value })}
                      />
                    </td>
                    <td className="right">
                      {contestants.length > 1 ? (
                        <button
                          className="linkbtn"
                          onClick={() => setContestants((cs) => cs.filter((_, j) => j !== i))}
                        >
                          remove
                        </button>
                      ) : null}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
            <div className="toolbar" style={{ marginTop: 12 }}>
              <button
                className="btn"
                disabled={contestants.length >= maxContestants}
                onClick={() => setContestants((cs) => [...cs, newContestant()])}
              >
                Add a contestant
              </button>
            </div>
            {differInBoth ? (
              <div className="okbox">
                These contestants differ in model and strategy. The result shows which pair did
                better, not which of the two caused it.
              </div>
            ) : null}
            {!contestantsOk ? (
              <p className="warn-text">Every contestant needs a model.</p>
            ) : null}
          </>
        ) : null}

        {step === 3 ? (
          <>
            <h2 className="step-title">
              <span className="step-title-num">Step 4 of 4</span> Rules, the same for everyone
            </h2>
            <p className="step-intro">
              No contestant can have its own value for any of these. If you change nothing you
              get a sensible benchmark.
            </p>
            <h3>Paper trading</h3>
            <div className="form-grid">
              <div className="field">
                <label>
                  <Tip text={TIPS.budget}>Trading budget per model (paper USDC)</Tip>
                </label>
                <NumberField
                  value={rules.budget_usdc ?? defaultBudget}
                  onChange={(n) => setRules((r) => ({ ...r, budget_usdc: n }))}
                  step="1"
                  min="1"
                />
                <FieldHint>
                  {rules.budget_usdc === null ? (
                    <>Default: number of markets × largest position, so a model is never short.</>
                  ) : (
                    <>
                      A budget below {defaultBudget.toFixed(0)} makes models choose which markets
                      to bet on.{" "}
                      <button
                        className="linkbtn"
                        style={{ marginLeft: 0 }}
                        onClick={() => setRules((r) => ({ ...r, budget_usdc: null }))}
                      >
                        Use the default
                      </button>
                    </>
                  )}
                </FieldHint>
              </div>
              <div className="field">
                <label>
                  <Tip text={TIPS.position}>Largest position per market (paper USDC)</Tip>
                </label>
                <NumberField
                  value={rules.max_position_usdc}
                  onChange={(n) => setRules((r) => ({ ...r, max_position_usdc: n }))}
                  step="1"
                  min="1"
                />
              </div>
              <div className="field">
                <label>
                  <Tip text={TIPS.edge}>Minimum edge</Tip>
                </label>
                <NumberField
                  value={rules.min_edge}
                  onChange={(n) => setRules((r) => ({ ...r, min_edge: n }))}
                  step="0.01"
                  min="0"
                />
                <FieldHint>0.05 means the model&apos;s probability must beat the price by 5 points.</FieldHint>
              </div>
            </div>

            <h3>Research and cost</h3>
            <div className="form-grid">
              <div className="field">
                <label>
                  <Tip text={TIPS.webSearch}>Web searches per call</Tip>
                </label>
                <select
                  value={rules.web_search ? String(rules.max_searches_per_call ?? searchDefault) : "off"}
                  onChange={(e) =>
                    setRules((r) =>
                      e.target.value === "off"
                        ? { ...r, web_search: false }
                        : { ...r, web_search: true, max_searches_per_call: Number(e.target.value) },
                    )
                  }
                >
                  <option value="off">Off (no web search, cheapest)</option>
                  {searchChoices.map((n) => (
                    <option key={n} value={n}>
                      Up to {n}
                    </option>
                  ))}
                </select>
                <FieldHint>
                  Every model is told this limit. Anthropic models cannot go over it. Another
                  provider&apos;s own search may ignore it, and the results page says so if it does.
                </FieldHint>
              </div>
              <div className="field">
                <label>
                  <Tip text={TIPS.spendCap}>Spend cap per contestant (real USD)</Tip>
                </label>
                <NumberField
                  value={rules.spend_cap_usd}
                  onChange={(n) => setRules((r) => ({ ...r, spend_cap_usd: n }))}
                  step="1"
                  min="0"
                />
              </div>
              <div className="field">
                <label>
                  <Tip text={TIPS.recheck}>Re-check a market when its price moves by</Tip>
                </label>
                <select
                  value={rules.recheck_points === null ? "off" : String(rules.recheck_points)}
                  onChange={(e) =>
                    setRules((r) => ({
                      ...r,
                      recheck_points: e.target.value === "off" ? null : Number(e.target.value),
                    }))
                  }
                >
                  {(limits?.rules.recheck_points.choices ?? [null, 0.05, 0.1, 0.2]).map((c) => (
                    <option key={String(c)} value={c === null ? "off" : String(c)}>
                      {c === null ? "Off (first round only, cheapest)" : `${Math.round(c * 100)} points`}
                    </option>
                  ))}
                </select>
                <FieldHint>
                  Re-checks happen only while this dashboard is running. Every contestant is
                  re-asked at the same moment.
                </FieldHint>
              </div>
              <div className="field">
                <label>
                  <Tip text={TIPS.rechecksMax}>Re-checks per market, at most</Tip>
                </label>
                <select
                  value={String(rules.max_rechecks_per_market)}
                  disabled={rules.recheck_points === null}
                  onChange={(e) =>
                    setRules((r) => ({ ...r, max_rechecks_per_market: Number(e.target.value) }))
                  }
                >
                  {recheckChoices.map((n) => (
                    <option key={n} value={n}>
                      {n}
                    </option>
                  ))}
                </select>
                <FieldHint>
                  {rules.recheck_points === null
                    ? "Not used while re-checks are off."
                    : rules.max_rechecks_per_market === 1
                      ? "One re-check, at any time before the market closes."
                      : `One in each ${PARTS[rules.max_rechecks_per_market] ?? "part"} of the time the market has left.`}
                </FieldHint>
              </div>
            </div>

            <h3>How long it runs</h3>
            <p className="step-intro">
              There is no timer to set. Every contestant is asked about each market once, which
              takes about {Math.max(1, Math.round((marketCount * 20) / 60))} minutes for{" "}
              {marketCount || "…"} markets. After that the benchmark waits: a market is asked
              about again only if its price moves, and the benchmark ends when the last market
              has its result
              {lastClose ? `. The last one ${closesLabel(lastClose)}` : ""}. To make it shorter or
              longer, change "Closing within" in step 2.
            </p>

            <h3>Held constant for every contestant</h3>
            <ul className="held-list">
              <li>The same {marketCount || "…"} markets, asked one at a time in the same order.</li>
              <li>One price reading per market, shown to everyone at the same moment.</li>
              <li>Paper money. Each contestant has its own separate paper account.</li>
              <li>The same temperature and reply length. Memory is off.</li>
            </ul>

            {estimate ? (
              <div className={`cost-estimate${estimate.needs_confirmation ? " cost-estimate-high" : ""}`}>
                <div className="cost-estimate-head">
                  <span>
                    Model cost (real money): about <b>{dollars(estimate.opening_usd)}</b> for the
                    first round
                    {rechecksOn ? (
                      <>
                        , up to <b>{dollars(estimate.ceiling_usd)}</b> if every market is
                        re-checked {estimate.max_rechecks_per_market === 1 ? "once" : `${estimate.max_rechecks_per_market} times`}
                      </>
                    ) : null}
                    .
                  </span>
                  <span className="muted">
                    {estimate.markets} markets × {rechecksOn ? "up to " : ""}
                    {estimate.calls_per_market} {estimate.calls_per_market === 1 ? "call" : "calls"} each
                  </span>
                </div>
                <div>
                  These are estimates. The limit is exact: no contestant can spend more than its{" "}
                  {dollars(estimate.spend_cap_usd)} spend cap, so this benchmark cannot cost more
                  than <b>{dollars(estimate.hard_limit_usd)}</b>.
                </div>
                {estimate.contestants.map((c) => (
                  <div key={c.label} className="muted">
                    {c.label}: about {dollars(c.opening_usd)} for the first round
                    {rechecksOn
                      ? `, up to ${dollars(c.ceiling_usd)} with re-checks${c.capped ? " (its spend cap)" : ""}`
                      : ""}
                    . {dollars(c.per_call_usd)} a call: {c.basis}.
                  </div>
                ))}
                {estimate.warnings.map((w, i) => (
                  <div key={i} className="cost-estimate-warning">
                    ⚠ {w}
                  </div>
                ))}
              </div>
            ) : null}
            {!snapshot ? <p className="warn-text">Generate a snapshot in step 2 first.</p> : null}
            {!contestantsOk ? <p className="warn-text">Every contestant in step 3 needs a model.</p> : null}
            {startErr ? <ErrorBox message={startErr.message} code={startErr.code} /> : null}
          </>
        ) : null}

        <div className="toolbar form-actions">
          {step > 0 ? (
            <button className="btn" onClick={() => setStep(step - 1)}>
              ← Back
            </button>
          ) : null}
          <span className="spacer" />
          {step < STEPS.length - 1 ? (
            <button
              className="btn btn-primary"
              onClick={() => setStep(step + 1)}
              disabled={(step === 1 && !snapshot) || (step === 2 && !contestantsOk)}
              title={step === 1 && !snapshot ? "Generate a snapshot first" : undefined}
            >
              Next: {STEPS[step + 1]} →
            </button>
          ) : (
            <button
              className="btn btn-primary"
              disabled={!canStart || starting}
              onClick={() => (estimate?.needs_confirmation ? setConfirmSpend(true) : start(false))}
            >
              {starting ? "Starting…" : "Start benchmark"}
            </button>
          )}
        </div>
      </div>

      {confirmSpend && estimate ? (
        <TypedConfirmModal
          title="This benchmark can spend a lot on model calls"
          word="SPEND"
          confirmLabel="Start anyway"
          busy={starting}
          onCancel={() => setConfirmSpend(false)}
          onConfirm={() => start(true)}
        >
          <p>
            With these settings the contestants can spend up to{" "}
            <b>${estimate.ceiling_usd.toFixed(2)}</b> on model calls in total (about $
            {estimate.opening_usd.toFixed(2)} for the first round). Benchmarks above $
            {estimate.confirm_threshold_usd.toFixed(0)} need this confirmation.
          </p>
        </TypedConfirmModal>
      ) : null}
    </>
  );
}
