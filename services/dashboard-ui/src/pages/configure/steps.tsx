import type { ReactNode } from "react";
import { api } from "../../api";
import { Loading } from "../../components/common";
import { ModelPicker } from "../../components/ModelPicker";
import { useAsync } from "../../hooks";
import type { ArchetypesResponse } from "../../types";
import { CheckboxLabel, FieldHint, MoreOptions, NumberField } from "./fields";
import {
  DELPHI_CATEGORIES,
  ORDER_LABEL,
  STEPS,
  parseKeywords,
  type FormState,
  type OrderBy,
  FALLBACK_BOUNDS,
  type Bounds,
  type SetField,
  type StepId,
} from "./form";
import type { CostEstimate } from "../../types";

interface StepProps {
  f: FormState;
  set: SetField;
  /** Limits of the bounded settings, read from the API (harness/config.py owns them). */
  b?: Bounds;
}

function StepIntro({ children }: { children: ReactNode }) {
  return <p className="step-intro">{children}</p>;
}

// 1. Agent
export function AgentStep({
  f,
  set,
  archetypes,
  editor,
}: StepProps & {
  archetypes: ArchetypesResponse | null;
  editor: { actions: ReactNode; panel: ReactNode };
}) {
  return (
    <>
      <StepIntro>Who the agent is: a name to find it by, and the strategy style it trades with.</StepIntro>
      <div className="form-grid">
        <div className="field">
          <label>Agent name</label>
          <input value={f.name} onChange={(e) => set("name", e.target.value)} />
          <FieldHint>
            Shown on the Trade and Live pages. Runs with the same name share history, settled
            P&amp;L and (if memory is on) one journal.
          </FieldHint>
        </div>
        <div className="field">
          <label>Archetype</label>
          {archetypes ? (
            <>
              <select
                value={f.archetype}
                onChange={(e) => {
                  const name = e.target.value;
                  set("archetype", name);
                  const edge = archetypes.edge_defaults?.[name];
                  if (typeof edge === "number") set("edgeThreshold", edge);
                }}
                title={archetypes.summaries?.[f.archetype] ?? undefined}
              >
                {archetypes.archetypes.map((a) => (
                  <option key={a} value={a} title={archetypes.summaries?.[a]}>
                    {a}
                  </option>
                ))}
              </select>
              <FieldHint>
                {archetypes.summaries?.[f.archetype] ??
                  "Archetype = the agent's trading strategy style."}
              </FieldHint>
              {editor.actions}
            </>
          ) : (
            <Loading what="archetypes" />
          )}
        </div>
        {/* Editor / delete confirmation spans the full form width (null when closed). */}
        {editor.panel}
      </div>
    </>
  );
}

// 2. Network & money
export interface NetworkInfo {
  testnetConfigured: boolean;
  mainnetConfigured: boolean;
  testnetSelectable: boolean;
  mainnetSelectable: boolean;
  currentNetwork: string | null;
}

export function NetworkStep({ f, set, net }: StepProps & { net: NetworkInfo }) {
  return (
    <>
      <StepIntro>
        Which chain it trades on and whether money is real. Testnet uses virtual money; on
        mainnet, <b>paper</b> simulates fills against real prices while <b>live</b> spends real
        USDC.
      </StepIntro>
      <div className="form-grid">
        <div className="field">
          <label>Network</label>
          <select value={f.network} onChange={(e) => set("network", e.target.value)}>
            <option value="testnet" disabled={!net.testnetSelectable}>
              testnet (virtual money)
              {!net.testnetConfigured
                ? " — no creds"
                : net.currentNetwork === "mainnet"
                  ? " — sidecar on mainnet"
                  : ""}
            </option>
            <option value="mainnet" disabled={!net.mainnetSelectable}>
              mainnet (REAL money)
              {!net.mainnetConfigured
                ? " — no creds"
                : net.currentNetwork === "testnet"
                  ? " — sidecar on testnet"
                  : ""}
            </option>
          </select>
          {net.currentNetwork ? (
            <FieldHint>
              Locked to the running sidecar (<b>{net.currentNetwork}</b>). Switch chains from the
              Live page (Stop → pick network → Start).
            </FieldHint>
          ) : null}
        </div>
        <div className="field">
          <label>Mode</label>
          <select value={f.mode} onChange={(e) => set("mode", e.target.value)}>
            <option value="paper">paper (simulated)</option>
            <option value="live">live (real on-chain trade)</option>
          </select>
          <FieldHint>
            Paper simulates fills against live prices — no funds move. Live submits real on-chain
            trades from the shared wallet.
          </FieldHint>
        </div>
        {f.mode === "paper" ? (
          <div className="field">
            <label>Paper starting cash (USDC)</label>
            <NumberField value={f.startingCash} onChange={(n) => set("startingCash", n)} />
            <FieldHint>Simulated bankroll for this paper run.</FieldHint>
          </div>
        ) : null}
        {f.network === "mainnet" && f.mode === "live" ? (
          <div className="field">
            <label>Real-money acknowledgement</label>
            <CheckboxLabel
              checked={f.mainnetAck}
              onChange={(v) => set("mainnetAck", v)}
              title="Required to run a mainnet live config. Persisted as mainnet_ack in the config."
            >
              I understand mainnet trades use REAL money
            </CheckboxLabel>
            <FieldHint>Required before a live mainnet launch.</FieldHint>
          </div>
        ) : null}
      </div>
    </>
  );
}

// 3. Markets
export function MarketsStep({ f, set, b = FALLBACK_BOUNDS }: StepProps) {
  return (
    <>
      <StepIntro>
        Which markets the agent looks at, and which it looks at first. These shape what it
        trades, not how much.
      </StepIntro>
      <div className="form-grid">
        <div className="field" style={{ gridColumn: "1 / -1" }}>
          <label>Categories to trade in</label>
          <div
            className="muted"
            style={{ display: "flex", flexWrap: "wrap", gap: "10px 14px", marginTop: 6 }}
          >
            {DELPHI_CATEGORIES.map(({ slug, label }) => {
              const checked = f.categories.includes(slug);
              return (
                <CheckboxLabel
                  key={slug}
                  checked={checked}
                  onChange={() =>
                    set(
                      "categories",
                      checked ? f.categories.filter((c) => c !== slug) : [...f.categories, slug],
                    )
                  }
                >
                  {label}
                </CheckboxLabel>
              );
            })}
          </div>
          <FieldHint>Leave all unchecked to search every category.</FieldHint>
        </div>
        <div className="field" style={{ gridColumn: "1 / -1" }}>
          <label>Keywords to prioritize</label>
          <input
            value={f.keywordsText}
            placeholder="e.g. ETH, Ethereum, bitcoin, gold"
            title="When set, ONLY markets whose question matches a keyword are shown to the agent."
            onChange={(e) => set("keywordsText", e.target.value)}
          />
          <FieldHint>
            Optional but strict: if you enter keywords, the agent only sees matching markets
            (including matches outside your selected categories).
          </FieldHint>
        </div>
        <div className="field">
          <label>Prioritize markets by</label>
          <select value={f.orderBy} onChange={(e) => set("orderBy", e.target.value as OrderBy)}>
            {(Object.keys(ORDER_LABEL) as OrderBy[]).map((k) => (
              <option key={k} value={k}>
                {ORDER_LABEL[k]}
              </option>
            ))}
          </select>
          <FieldHint>
            How candidates are ranked before the list is cut to "markets shown per decision". An
            ordering, not a filter. The mix alternates the most liquid and the soonest-closing
            markets, so short-dated markets are not crowded out.
          </FieldHint>
        </div>
        <div className="field">
          <label>Max time to close</label>
          <select
            value={f.maxHoursToClose ?? ""}
            onChange={(e) => set("maxHoursToClose", e.target.value ? Number(e.target.value) : null)}
          >
            <option value="">None</option>
            <option value="24">24 hours</option>
            <option value="168">7 days</option>
            <option value="720">30 days</option>
            {f.maxHoursToClose != null && ![24, 168, 720].includes(f.maxHoursToClose) && (
              <option value={f.maxHoursToClose}>{f.maxHoursToClose} hours</option>
            )}
          </select>
          <FieldHint>Optional. Saved with the run; market filtering by this window is not active yet.</FieldHint>
        </div>
        <div className="field">
          <label>Markets shown per decision (1–{b.market_limit.max})</label>
          <NumberField
            min="1"
            value={f.limit}
            title="How many markets the agent sees each decision step (after filters & ranking)."
            onChange={(n) => set("limit", n)}
          />
          <FieldHint>
            Prompt breadth only, not a position limit. More markets broaden the scan but make each
            model request longer and costlier.
          </FieldHint>
        </div>
      </div>
    </>
  );
}

// 4. Trading rules
export function RulesStep({ f, set }: StepProps) {
  return (
    <>
      <StepIntro>
        Hard limits on how much it trades and when it's allowed to. The risk gate enforces these
        on every trade, whatever the model asks for.
      </StepIntro>
      <div className="form-grid">
        <div className="field">
          <label>Max trade (USDC)</label>
          <NumberField
            step="1"
            value={f.maxTradeUsdc}
            title="Hard cap on how much a single trade can spend."
            onChange={(n) => set("maxTradeUsdc", n)}
          />
          <FieldHint>
            Hard cap on what one trade may spend. Bigger asks are shrunk to this, never grown.
          </FieldHint>
        </div>
        <div className="field">
          <label>Max position / market (USDC)</label>
          <NumberField
            step="1"
            value={f.maxPosUsdc}
            title="Cap on the total cost basis the agent may accumulate in any single market."
            onChange={(n) => set("maxPosUsdc", n)}
          />
          <FieldHint>
            Total spend allowed in one market across all its trades. Stops it piling into one
            bet.
          </FieldHint>
        </div>
        <div className="field">
          <label>Max buys / evaluation (−1 = unlimited)</label>
          <NumberField
            min="-1"
            value={f.maxBuys}
            title="Filled buy transactions allowed in one evaluation."
            onChange={(n) => set("maxBuys", n)}
          />
          <FieldHint>
            Filled buys allowed in one evaluation. Continuous agents reset it on every wake;
            selling doesn't give buys back.
          </FieldHint>
        </div>
        <div className="field">
          <label>Max sells / evaluation (−1 = unlimited)</label>
          <NumberField
            min="-1"
            value={f.maxSells}
            title="Filled sell transactions allowed in one evaluation."
            onChange={(n) => set("maxSells", n)}
          />
          <FieldHint>Keep at −1 so the agent can always reduce risk.</FieldHint>
        </div>
        <div className="field">
          <label>Max open markets (−1 = unlimited)</label>
          <NumberField
            min="-1"
            value={f.maxOpenMarkets}
            title="Most distinct markets the agent may hold at once."
            onChange={(n) => set("maxOpenMarkets", n)}
          />
          <FieldHint>
            Distinct markets held at once. Adding to a held market is fine; fully exiting one
            frees its slot.
          </FieldHint>
        </div>
        <div className="field">
          <label>Minimum edge to trade</label>
          <NumberField
            step="0.01"
            value={f.edgeThreshold}
            title="Minimum |estimate − implied| before the agent acts."
            onChange={(n) => set("edgeThreshold", n)}
          />
          <FieldHint>
            Gap needed between the agent's estimate and the market price before it buys (0.03 = 3
            points). Set from the archetype; lower it if the agent only holds. Prompt guidance,
            not a risk-gate check.
          </FieldHint>
        </div>
      </div>
      <MoreOptions summary="slippage">
        <div className="field">
          <label>Slippage %</label>
          <NumberField
            step="0.1"
            value={f.slippage}
            title="How far the fill price may move from the quote before the trade is rejected."
            onChange={(n) => set("slippage", n)}
          />
          <FieldHint>
            How far the fill may move from the quoted price before the trade rejects instead of
            filling (2 = 2%).
          </FieldHint>
        </div>
      </MoreOptions>
    </>
  );
}

// 5. Schedule
export function ScheduleStep({ f, set, b = FALLBACK_BOUNDS }: StepProps) {
  return (
    <>
      <StepIntro>
        When it runs: once, for a set number of hours, or continuously, waking on a timer or
        when a price moves. Each run or wake is one <b>evaluation</b>.
      </StepIntro>
      <div className="form-grid">
        <div className="field">
          <label>Cadence</label>
          <select value={f.cadence} onChange={(e) => set("cadence", e.target.value)}>
            <option value="one-shot">one-shot (run once, end-to-end)</option>
            <option value="timed">run for X hours (re-run on price move / timer, then stop)</option>
            <option value="continuous">continuous (re-run on price move / timer)</option>
          </select>
          <FieldHint>
            One-shot decides once and exits. Run for X hours and continuous both re-evaluate
            until you stop them from Live, or until they reach the evaluation or hour limit
            below.
          </FieldHint>
        </div>
        <div className="field">
          <label>Max steps / evaluation (1–30)</label>
          <NumberField
            min="1"
            value={f.maxSteps}
            title="How many think-and-act cycles one evaluation may do."
            onChange={(n) => set("maxSteps", n)}
          />
          <FieldHint>
            Observe → decide → act loops per evaluation, from 1 to 30. It can also end earlier
            via the buy and sell limits or by holding.
          </FieldHint>
        </div>
        {f.cadence !== "one-shot" ? (
          <>
            <div className="field">
              <label>Max evaluations</label>
              <NumberField
                min="1"
                value={f.maxCycles}
                title="Stop the agent by itself after this many evaluations."
                onChange={(n) => set("maxCycles", n)}
              />
              <FieldHint>The agent stops after this many evaluations (default 6).</FieldHint>
            </div>
            <div className="field">
              <label>Stop after (hours, at most 24)</label>
              <NumberField
                step="any"
                min="0"
                value={f.runHours}
                title="Stop the agent by itself after this many hours."
                onChange={(n) => set("runHours", n)}
              />
              <FieldHint>
                Up to 24 hours, decimals allowed (1.5 = 90 minutes). Default 4.
              </FieldHint>
            </div>
          </>
        ) : null}
        {f.cadence !== "one-shot" ? (
          <>
            <div className="field">
              <label>Re-evaluate every (seconds)</label>
              <NumberField
                value={f.timerSeconds}
                title="Heartbeat: re-run at least this often even with no price move."
                onChange={(n) => set("timerSeconds", n)}
              />
              <FieldHint>Wakes at least this often even if nothing moved (3600 = hourly).</FieldHint>
            </div>
            <div className="field">
              <label>Price-move trigger (0–1)</label>
              <NumberField
                step="0.01"
                value={f.priceMovePoints}
                title="Re-evaluate when a watched market's probability moves at least this much."
                onChange={(n) => set("priceMovePoints", n)}
              />
              <FieldHint>
                Wakes early when a watched market moves at least this much (0.05 = 5 points).
              </FieldHint>
            </div>
            <div className="field">
              <label>Session spend cap (USD, at most {b.max_session_spend_usd.max})</label>
              <NumberField
                step="any"
                min="0"
                value={f.maxSessionSpendUsd}
                title="Model spend allowed across every evaluation of this agent's session."
                onChange={(n) => set("maxSessionSpendUsd", n)}
              />
              <FieldHint>
                The agent stops for good once its evaluations together have spent this much on
                model calls (default ${b.max_session_spend_usd.default}). Checked before every
                call.
              </FieldHint>
            </div>
            <div className="field">
              <label>Stop when idle (evaluations, 1–{b.max_idle_evaluations.max})</label>
              <NumberField
                min="1"
                value={f.maxIdleEvaluations}
                title="Stop the agent after this many evaluations in a row without a trade."
                onChange={(n) => set("maxIdleEvaluations", n)}
              />
              <FieldHint>
                Stops the agent after this many evaluations in a row without a trade (default{" "}
                {b.max_idle_evaluations.default}). After an evaluation with nothing to do, timer
                wakes are also skipped until a price moves or the market list changes.
              </FieldHint>
            </div>
          </>
        ) : null}
      </div>
    </>
  );
}

// 6. Model & memory
const SPEND_CAP_TIP =
  "Counts the cost OpenRouter reports, including the upstream charge on your own provider key. " +
  "Hard spending limits can also be set per API key in the OpenRouter dashboard: that limit holds " +
  "even if this app fails, and one key per agent or per fleet gives a hard ceiling.";

export function ModelStep({ f, set, b = FALLBACK_BOUNDS }: StepProps) {
  // Suggestions only: the input stays free text, so a failed fetch or an id missing from the
  // list (e.g. a saved config's model) still works.
  const models = useAsync(() => api.models(), [], undefined, "models");
  return (
    <>
      <StepIntro>
        How it thinks: which model, whether it researches on the web, and whether it learns
        from its resolved bets.
      </StepIntro>
      <div className="form-grid">
        <div className="field">
          <label>Model (blank → server default)</label>
          <ModelPicker
            models={models.data ?? []}
            value={f.model}
            placeholder="e.g. anthropic/claude-sonnet-5"
            onChange={(model) => set("model", model)}
          />
          <FieldHint>
            OpenRouter model id: pick from the list or type any id. Blank uses the server's
            OPENROUTER_MODEL.
          </FieldHint>
        </div>
        <div className="field">
          <label>Web search</label>
          <select
            value={f.webSearch ? "on" : "off"}
            onChange={(e) => set("webSearch", e.target.value === "on")}
          >
            <option value="on">on — search the web when recent news matters</option>
            <option value="off">off — decide from market data only</option>
          </select>
          <FieldHint>
            Looks up recent info via OpenRouter. Costs extra tokens when used.
          </FieldHint>
        </div>
        <div className="field">
          <label>
            Memory <span className="badge badge-muted">experimental</span>
          </label>
          <select
            value={f.memory ? "on" : "off"}
            onChange={(e) => set("memory", e.target.value === "on")}
          >
            <option value="off">off — no learning (default)</option>
            <option value="on">on — reflect on resolved bets + read the journal</option>
          </select>
          <FieldHint>
            Each resolved market is reviewed as a case file (its settlement rules and official
            sources vs the evidence the agent used); the lessons go into a short journal every
            later decision reads. <b>Costs more:</b> one extra model call per wake when markets
            have resolved, and longer decision prompts. Not yet proven to improve results.
          </FieldHint>
        </div>
        <div className="field">
          <label htmlFor="max-spend-usd" title={SPEND_CAP_TIP}>
            Max model spend per evaluation (USD, at most {b.max_spend_usd.max})
          </label>
          <NumberField
            step="any"
            min="0"
            value={f.maxSpendUsd}
            title={SPEND_CAP_TIP}
            onChange={(n) => set("maxSpendUsd", n)}
          />
          <FieldHint>
            Required (default ${b.max_spend_usd.default}). Checked before every model call: the
            evaluation stops when the next call would pass it. Counts the cost OpenRouter
            reports (with your own provider key, the provider's charge is counted too).
            {b.daily_spend_usd.cap != null
              ? ` The server also stops all agents at $${b.daily_spend_usd.cap} per day.`
              : ""}{" "}
            For a limit that holds even if this app fails, set a credit limit on the API key
            in the OpenRouter dashboard.
          </FieldHint>
        </div>
      </div>
      <MoreOptions summary="temperature, max tokens, web-search result limits">
        <div className="field">
          <label>Temperature</label>
          <NumberField
            step="0.05"
            value={f.temperature}
            onChange={(n) => set("temperature", n)}
          />
          <FieldHint>0 = deterministic, higher = more varied reasoning. 0.2 suits trading.</FieldHint>
        </div>
        <div className="field">
          <label>Max tokens</label>
          <NumberField value={f.maxTokens} onChange={(n) => set("maxTokens", n)} />
          <FieldHint>
            Cap on each model reply (reasoning + decision), at most{" "}
            {b.max_tokens.max.toLocaleString()}. Too low can cut off the decision.
          </FieldHint>
        </div>
        {f.webSearch ? (
          <>
            <div className="field">
              <label>Web search: results per search (1–{b.web_search_max_results.max})</label>
              <NumberField
                value={f.webSearchMaxResults}
                onChange={(n) => set("webSearchMaxResults", n)}
              />
              <FieldHint>Hits one search call may return (default 5).</FieldHint>
            </div>
            <div className="field">
              <label>
                Web search: total results / request (1–{b.web_search_max_total_results.max})
              </label>
              <NumberField
                value={f.webSearchMaxTotalResults}
                onChange={(n) => set("webSearchMaxTotalResults", n)}
              />
              <FieldHint>
                Hits across all searches in one model request (default 10). Cannot be below
                results per search. Every result is billed as input tokens.
              </FieldHint>
            </div>
            <div className="field">
              <label>
                Web search: searches per model call (1–{b.web_search_max_calls_per_step.max})
              </label>
              <NumberField
                value={f.webSearchMaxCalls}
                onChange={(n) => set("webSearchMaxCalls", n)}
              />
              <FieldHint>
                A call that searches more than this turns web search off for the rest of the
                evaluation (default 2).
              </FieldHint>
            </div>
            <div className="field">
              <label>Web search on position reviews</label>
              <select
                value={f.webSearchOnReview ? "on" : "off"}
                onChange={(e) => set("webSearchOnReview", e.target.value === "on")}
              >
                <option value="off">off (default): reviews reuse earlier research</option>
                <option value="on">on: a review may search again</option>
              </select>
              <FieldHint>
                A position review re-checks holdings the agent already researched. Earlier
                findings are shown to it again either way.
              </FieldHint>
            </div>
          </>
        ) : null}
      </MoreOptions>
    </>
  );
}

// 7. Review
const lim = (n: number) => (n < 0 ? "unlimited" : String(n));
const usdc = (n: number) => `$${n.toLocaleString()}`;

function duration(s: number): string {
  if (s % 3600 === 0) return `${s / 3600}h`;
  if (s % 60 === 0) return `${s / 60}m`;
  return `${s}s`;
}

function summaryFor(id: StepId, f: FormState, archetypeSummary?: string): ReactNode {
  switch (id) {
    case "agent":
      return (
        <>
          <b>{f.name || "(unnamed)"}</b> · {f.archetype}
          {archetypeSummary ? <div className="muted">{archetypeSummary}</div> : null}
        </>
      );
    case "network":
      return f.mode === "live" ? (
        <>
          {f.network} · <b className={f.network === "mainnet" ? "neg" : ""}>live</b>
          {f.network === "mainnet" ? " (real money)" : ""}
        </>
      ) : (
        <>
          {f.network} · paper (simulated) · {usdc(f.startingCash)} starting cash
        </>
      );
    case "markets": {
      const cats = f.categories.length
        ? f.categories
            .map((c) => DELPHI_CATEGORIES.find((d) => d.slug === c)?.label ?? c)
            .join(", ")
        : "All categories";
      const kws = parseKeywords(f.keywordsText);
      return (
        <>
          {cats}
          {kws.length ? ` · only: ${kws.join(", ")}` : ""} · {ORDER_LABEL[f.orderBy].toLowerCase()}{" "}
          first · {f.limit} per decision
        </>
      );
    }
    case "rules":
      return (
        <>
          Up to {usdc(f.maxTradeUsdc)} per trade, {usdc(f.maxPosUsdc)} per market ·{" "}
          {lim(f.maxBuys)} buys, {lim(f.maxSells)} sells per evaluation · {lim(f.maxOpenMarkets)}{" "}
          open markets · trades at ≥{Math.round(f.edgeThreshold * 100)}-point edge ·{" "}
          {f.slippage}% slippage
        </>
      );
    case "schedule":
      return f.cadence === "continuous" ? (
        <>
          Continuous: wakes every {duration(f.timerSeconds)} or on a{" "}
          {Math.round(f.priceMovePoints * 100)}-point move · stops after {f.maxCycles}{" "}
          evaluations or {f.runHours} hours · {lim(f.maxSteps)} steps per evaluation
        </>
      ) : f.cadence === "timed" ? (
        <>
          Runs for {f.runHours} {f.runHours === 1 ? "hour" : "hours"}, re-evaluating every{" "}
          {duration(f.timerSeconds)} or on a {Math.round(f.priceMovePoints * 100)}-point move ·
          at most {f.maxCycles} evaluations · {lim(f.maxSteps)} steps per evaluation
        </>
      ) : (
        <>One-shot: runs once · {lim(f.maxSteps)} steps</>
      );
    case "model":
      return (
        <>
          {f.model.trim() || "server default model"} · web search{" "}
          {f.webSearch ? `on (${f.webSearchMaxResults}/${f.webSearchMaxTotalResults})` : "off"} ·
          memory {f.memory ? "on" : "off"} · temperature {f.temperature},{" "}
          {f.maxTokens.toLocaleString()} tokens · spend cap ${f.maxSpendUsd} per evaluation
          {f.cadence !== "one-shot" ? `, $${f.maxSessionSpendUsd} per session` : ""}
        </>
      );
    default:
      return null;
  }
}

const money = (n: number) =>
  `$${n.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;

/** What this launch is likely to spend on model calls, and at most (#108). */
export function CostEstimatePanel({ estimate: e }: { estimate: CostEstimate }) {
  return (
    <div className={`cost-estimate${e.needs_confirmation ? " cost-estimate-high" : ""}`}>
      <div className="cost-estimate-head">
        <span>
          Model cost: about <b>{money(e.expected_usd)}</b>, at most{" "}
          <b>{money(e.worst_case_usd)}</b>
        </span>
        <span className="muted">
          {money(e.per_step_usd)} per step · {money(e.per_evaluation_usd)} per evaluation ·{" "}
          {e.evaluations} evaluation{e.evaluations === 1 ? "" : "s"}
        </span>
      </div>
      <div className="muted">
        Based on {e.basis}. The spend caps stop the agent at the higher figure.
      </div>
      {e.warnings.map((w, i) => (
        <div key={i} className="cost-estimate-warning">
          ⚠ {w}
        </div>
      ))}
      <div className="muted">{e.advice}</div>
    </div>
  );
}

export function ReviewStep({
  f,
  issues,
  archetypeSummary,
  onEdit,
  estimate,
}: {
  f: FormState;
  issues: Partial<Record<StepId, string[]>>;
  archetypeSummary?: string;
  onEdit: (id: StepId) => void;
  estimate?: CostEstimate | null;
}) {
  return (
    <>
      <StepIntro>Check everything in one place, then validate, save or launch.</StepIntro>
      {estimate ? <CostEstimatePanel estimate={estimate} /> : null}
      <dl className="review-list">
        {STEPS.filter((s) => s.id !== "review").map((s, i) => (
          <div key={s.id} className={`review-row${issues[s.id]?.length ? " has-issue" : ""}`}>
            <dt>
              <span className="review-num">{i + 1}</span> {s.label}
            </dt>
            <dd>
              {summaryFor(s.id, f, archetypeSummary)}
              {issues[s.id]?.map((m, j) => (
                <div key={j} className="neg review-issue">
                  ⚠ {m}
                </div>
              ))}
            </dd>
            <button type="button" className="review-edit" onClick={() => onEdit(s.id)}>
              Edit
            </button>
          </div>
        ))}
      </dl>
    </>
  );
}
