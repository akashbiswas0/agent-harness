import type { ValidateResponse } from "../../types";

export const DELPHI_CATEGORIES = [
  { slug: "crypto", label: "Crypto/Web3" },
  { slug: "culture", label: "Culture" },
  { slug: "economics", label: "Economics" },
  { slug: "finance", label: "Finance" },
  { slug: "gaming", label: "Gaming" },
  { slug: "miscellaneous", label: "Miscellaneous" },
  { slug: "politics", label: "Politics" },
  { slug: "sports", label: "Sports" },
  { slug: "tech", label: "Tech" },
  { slug: "weather", label: "Weather" },
] as const;

export type OrderBy = "mixed" | "liquidity" | "created" | "closes_soon";

export const ORDER_LABEL: Record<OrderBy, string> = {
  mixed: "Mix of liquidity and closing soon",
  liquidity: "High liquidity",
  created: "Most recent",
  closes_soon: "Closing soon",
};

export interface FormState {
  name: string;
  archetype: string;
  model: string;
  network: string;       // "testnet" | "mainnet" (the chain)
  mode: string;          // "paper" (simulated) | "live" (real on-chain trade)
  mainnetAck: boolean;   // acknowledge REAL-money trading (required for mainnet live)
  cadence: string;       // "one-shot" | "timed" | "continuous"
  runHours: number;      // timed and continuous: stop after this many hours (at most 24)
  maxCycles: number;     // timed and continuous: stop after this many evaluations
  memory: boolean;       // learn from settled trades (reflection)
  webSearch: boolean;    // let the model use web search when recent news is relevant
  /** Results per OpenRouter web_search call. */
  webSearchMaxResults: number;
  /** Cumulative results across all searches in one LLM request. */
  webSearchMaxTotalResults: number;
  /** Searches one model call may make before search is turned off for the evaluation. */
  webSearchMaxCalls: number;
  /** Let a position-review wake search the web (off by default). */
  webSearchOnReview: boolean;
  /** Model spend cap per evaluation in USD. Required. Counts only provider-reported cost. */
  maxSpendUsd: number;
  /** Model spend cap for a whole continuous session in USD. Required. */
  maxSessionSpendUsd: number;
  /** Continuous: stop after this many evaluations in a row without a trade. */
  maxIdleEvaluations: number;
  timerSeconds: number;  // continuous: heartbeat re-evaluation
  priceMovePoints: number; // continuous: re-evaluate when a watched price moves this much
  temperature: number;
  maxTokens: number;
  maxSteps: number;
  edgeThreshold: number;
  categories: string[];  // empty = all categories
  keywordsText: string;  // comma/space-separated; parsed into keywords[]
  orderBy: OrderBy;
  maxHoursToClose: number | null; // null = no window
  limit: number;
  maxTradeUsdc: number;
  maxPosUsdc: number;
  maxBuys: number;
  maxSells: number;
  maxOpenMarkets: number;
  slippage: number;
  startingCash: number;
}

/** Limits and defaults of the bounded settings. The server owns them (`GET /config/bounds`,
 *  defined in harness/config.py); this copy is only used until that request answers. */
export interface Bounds {
  max_spend_usd: { default: number; max: number };
  max_session_spend_usd: { default: number; max: number };
  daily_spend_usd: { cap: number | null };
  max_steps: { default: number; min: number; max: number };
  max_cycles: { default: number; min: number; max: number };
  max_runtime_seconds: { default: number; min: number; max: number };
  max_idle_evaluations: { default: number; min: number; max: number };
  max_tokens: { default: number; min: number; max: number };
  web_search_max_results: { default: number; min: number; max: number };
  web_search_max_total_results: { default: number; min: number; max: number };
  web_search_max_calls_per_step: { default: number; min: number; max: number };
  market_limit: { default: number; min: number; max: number };
}

export const FALLBACK_BOUNDS: Bounds = {
  max_spend_usd: { default: 5, max: 100 },
  max_session_spend_usd: { default: 25, max: 500 },
  daily_spend_usd: { cap: 50 },
  max_steps: { default: 10, min: 1, max: 30 },
  max_cycles: { default: 6, min: 1, max: 48 },
  max_runtime_seconds: { default: 14400, min: 1, max: 86400 },
  max_idle_evaluations: { default: 3, min: 1, max: 10 },
  max_tokens: { default: 16000, min: 1, max: 16000 },
  web_search_max_results: { default: 5, min: 1, max: 10 },
  web_search_max_total_results: { default: 10, min: 1, max: 50 },
  web_search_max_calls_per_step: { default: 2, min: 1, max: 5 },
  market_limit: { default: 15, min: 1, max: 25 },
};

export type SetField = <K extends keyof FormState>(k: K, v: FormState[K]) => void;

export const DEFAULTS: FormState = {
  name: "baseline",
  archetype: "default",
  model: "",
  network: "testnet",
  mode: "paper",
  mainnetAck: false,
  cadence: "one-shot",
  runHours: 4,
  maxCycles: 6,
  memory: false,
  webSearch: true,
  webSearchMaxResults: 5,
  webSearchMaxTotalResults: 10,
  webSearchMaxCalls: 2,
  webSearchOnReview: false,
  maxSpendUsd: 5,
  maxSessionSpendUsd: 25,
  maxIdleEvaluations: 3,
  timerSeconds: 3600,
  priceMovePoints: 0.05,
  temperature: 0.2,
  maxTokens: 16000,
  maxSteps: 10,
  edgeThreshold: 0.05,
  categories: [],
  keywordsText: "",
  orderBy: "mixed",
  maxHoursToClose: null,
  limit: 15,
  maxTradeUsdc: 5,
  maxPosUsdc: 20,
  maxBuys: 10,
  maxSells: -1,
  maxOpenMarkets: -1,
  slippage: 2,
  startingCash: 10000,
};

/** Split "ETH, Ethereum bitcoin" into unique keyword tokens. */
export function parseKeywords(text: string): string[] {
  const seen = new Set<string>();
  const out: string[] = [];
  for (const part of text.split(/[\s,]+/)) {
    const kw = part.trim();
    if (!kw) continue;
    const key = kw.toLowerCase();
    if (seen.has(key)) continue;
    seen.add(key);
    out.push(kw);
  }
  return out;
}

export function buildConfig(f: FormState): Record<string, unknown> {
  return {
    agent: { name: f.name },
    network: f.network,
    mode: f.mode,
    // Clamp: the ack only means anything on mainnet, and the checkbox is hidden off-mainnet —
    // never let a stale tick leak onto a testnet config (or pre-satisfy a later mainnet switch).
    mainnet_ack: f.network === "mainnet" && f.mainnetAck,
    model: {
      model_identifier: f.model.trim() || null,
      temperature: f.temperature,
      max_tokens: f.maxTokens,
      api_key_env: "OPENROUTER_API_KEY",
      web_search: f.webSearch,
      web_search_max_results: f.webSearchMaxResults,
      web_search_max_total_results: f.webSearchMaxTotalResults,
      web_search_max_calls_per_step: f.webSearchMaxCalls,
      web_search_on_position_review: f.webSearchOnReview,
      max_spend_usd: f.maxSpendUsd,
    },
    scaffold: {
      archetype: f.archetype,
      params: { max_steps: f.maxSteps, edge_threshold: f.edgeThreshold },
    },
    // `verifiable` is omitted on purpose: the server default (verifiable settlement only) applies.
    market_selection: {
      mode: "filter",
      status: "open",
      categories: f.categories,
      keywords: parseKeywords(f.keywordsText),
      order_by: f.orderBy,
      max_hours_to_close: f.maxHoursToClose,
      limit: f.limit,
      market_ids: [],
    },
    risk: {
      max_trade_usdc: f.maxTradeUsdc,
      max_position_per_market_usdc: f.maxPosUsdc,
      max_buys: f.maxBuys,
      max_sells: f.maxSells,
      max_open_markets: f.maxOpenMarkets,
      slippage_pct: f.slippage,
      // The paper portfolio's baseline. (`paper.starting_cash_usdc` is not read by the
      // runner, so the form no longer writes it.)
      starting_capital_usdc: f.startingCash,
    },
    logging: { backend: "sqlite", sqlite_path: "./data/batch.db", export_jsonl: false, tags: [] },
    memory: { enabled: f.memory },
    // Watch cadence only matters for continuous and timed launches; omit it otherwise so
    // one-shot configs keep the defaults.
    ...(f.cadence !== "one-shot"
      ? {
          watch: {
            poll_interval_seconds: 60,
            price_move_points: f.priceMovePoints,
            timer_seconds: f.timerSeconds,
            evaluate_on_start: true,
            max_cycles: f.maxCycles,
            max_runtime_seconds: Math.round(f.runHours * 3600),
            cadence: f.cadence,
            max_session_spend_usd: f.maxSessionSpendUsd,
            max_idle_evaluations: f.maxIdleEvaluations,
          },
        }
      : {}),
  };
}

/** Was this saved config launched continuous (or timed)? `buildConfig` writes
 *  `watch.cadence`. Configs saved before that marked continuous with `max_cycles: null`. */
export function isContinuous(c: any): boolean {
  const cadence = c?.watch?.cadence;
  if (cadence) return cadence !== "one-shot";
  return c?.watch?.max_cycles === null;
}

/** Did this run come from a continuous agent? Every wake of one carries a session id, however
 *  it was launched; the config check covers runs stored before session ids existed. */
export function runIsContinuous(run: { session_id?: string | null; config_json?: unknown }): boolean {
  return !!run.session_id || isContinuous(run.config_json);
}

/** Hours a timed or continuous agent runs for, if this saved config is one. */
function runHours(c: any): number | undefined {
  const s = c?.watch?.max_runtime_seconds;
  return isContinuous(c) && typeof s === "number" ? s / 3600 : undefined;
}

/** The saved config's cadence. Older configs have no `watch.cadence`: there a runtime other
 *  than the server's 12h default marked a timed run. */
function cadenceOf(c: any): string {
  const cadence = c?.watch?.cadence;
  if (cadence) return cadence;
  if (!isContinuous(c)) return "one-shot";
  return runHours(c) !== 12 ? "timed" : "continuous";
}

function asNum(v: unknown, d: number): number {
  return typeof v === "number" ? v : d;
}

// Map a saved config (canonical dict) back into the form (best-effort; the form
// models the common fields — custom watch/market_ids blocks aren't editable here).
export function formFromConfig(c: any): FormState {
  const m = c?.model ?? {};
  const sc = c?.scaffold ?? {};
  const p = sc?.params ?? {};
  const ms = c?.market_selection ?? {};
  const r = c?.risk ?? {};
  const mem = c?.memory ?? {};
  const w = c?.watch ?? {};
  // Prefer categories[]; fall back to legacy single category.
  let categories: string[] = Array.isArray(ms?.categories)
    ? ms.categories.filter((x: unknown) => typeof x === "string")
    : [];
  if (!categories.length && typeof ms?.category === "string" && ms.category) {
    categories = [ms.category];
  }
  const keywordsArr: string[] = Array.isArray(ms?.keywords)
    ? ms.keywords.filter((x: unknown) => typeof x === "string")
    : [];
  const orderRaw = ms?.order_by;
  const orderBy: OrderBy =
    typeof orderRaw === "string" && Object.prototype.hasOwnProperty.call(ORDER_LABEL, orderRaw)
      ? (orderRaw as OrderBy)
      : DEFAULTS.orderBy;
  return {
    name: c?.agent?.name ?? DEFAULTS.name,
    archetype: sc?.archetype ?? DEFAULTS.archetype,
    model: m?.model_identifier ?? "",
    network: c?.network ?? "testnet",
    mode: c?.mode ?? "paper",
    mainnetAck: !!c?.mainnet_ack,
    cadence: cadenceOf(c),
    runHours: runHours(c) ?? DEFAULTS.runHours,
    maxCycles: typeof w?.max_cycles === "number" ? w.max_cycles : DEFAULTS.maxCycles,
    memory: mem?.enabled === true,
    webSearch: m?.web_search !== false,
    webSearchMaxResults: asNum(m?.web_search_max_results, DEFAULTS.webSearchMaxResults),
    webSearchMaxTotalResults: asNum(
      m?.web_search_max_total_results,
      DEFAULTS.webSearchMaxTotalResults,
    ),
    webSearchMaxCalls: asNum(m?.web_search_max_calls_per_step, DEFAULTS.webSearchMaxCalls),
    webSearchOnReview: m?.web_search_on_position_review === true,
    maxSpendUsd: asNum(m?.max_spend_usd, DEFAULTS.maxSpendUsd),
    maxSessionSpendUsd: asNum(w?.max_session_spend_usd, DEFAULTS.maxSessionSpendUsd),
    maxIdleEvaluations: asNum(w?.max_idle_evaluations, DEFAULTS.maxIdleEvaluations),
    timerSeconds: asNum(w?.timer_seconds, DEFAULTS.timerSeconds),
    priceMovePoints: asNum(w?.price_move_points, DEFAULTS.priceMovePoints),
    temperature: asNum(m?.temperature, DEFAULTS.temperature),
    maxTokens: asNum(m?.max_tokens, DEFAULTS.maxTokens),
    maxSteps: asNum(p?.max_steps, DEFAULTS.maxSteps),
    edgeThreshold: asNum(p?.edge_threshold, DEFAULTS.edgeThreshold),
    categories,
    keywordsText: keywordsArr.join(", "),
    orderBy,
    maxHoursToClose: typeof ms?.max_hours_to_close === "number" ? ms.max_hours_to_close : null,
    limit: asNum(ms?.limit, DEFAULTS.limit),
    maxTradeUsdc: asNum(r?.max_trade_usdc, DEFAULTS.maxTradeUsdc),
    maxPosUsdc: asNum(r?.max_position_per_market_usdc, DEFAULTS.maxPosUsdc),
    maxBuys: asNum(r?.max_buys ?? r?.max_trades, DEFAULTS.maxBuys),
    maxSells: asNum(r?.max_sells, DEFAULTS.maxSells),
    maxOpenMarkets: asNum(r?.max_open_markets, DEFAULTS.maxOpenMarkets),
    slippage: asNum(r?.slippage_pct, DEFAULTS.slippage),
    startingCash: asNum(r?.starting_capital_usdc, DEFAULTS.startingCash),
  };
}

export const STEPS = [
  { id: "agent", label: "Agent" },
  { id: "network", label: "Network & money" },
  { id: "markets", label: "Markets" },
  { id: "rules", label: "Trading rules" },
  { id: "schedule", label: "Schedule" },
  { id: "model", label: "Model & memory" },
  { id: "review", label: "Review & launch" },
] as const;

export type StepId = (typeof STEPS)[number]["id"];

/** Which step owns a server validation error, by its dotted `loc`. */
export function stepForLoc(loc: string): StepId {
  if (loc.startsWith("agent") || loc.startsWith("scaffold.archetype")) return "agent";
  if (/^(network|mode|mainnet_ack|paper|wallet)\b/.test(loc)) return "network";
  if (loc.startsWith("market_selection")) return "markets";
  if (loc.startsWith("risk") || loc.startsWith("scaffold.params.edge_threshold")) return "rules";
  if (loc.startsWith("watch") || loc.startsWith("scaffold.params.max_steps")) return "schedule";
  if (loc.startsWith("model") || loc.startsWith("memory")) return "model";
  return "review";
}

/** Problems that block a launch, per step: client checks plus any server validation errors. */
export function stepIssues(
  f: FormState,
  validation: ValidateResponse | null,
  b: Bounds = FALLBACK_BOUNDS,
): Partial<Record<StepId, string[]>> {
  const out: Partial<Record<StepId, string[]>> = {};
  const add = (s: StepId, m: string) => (out[s] ??= []).push(m);

  if (!f.name.trim()) add("agent", "Give the agent a name.");
  if (f.network === "mainnet" && f.mode === "live" && !f.mainnetAck)
    add("network", "Tick the real-money acknowledgement to trade live on mainnet.");
  if (f.mode === "paper" && f.startingCash <= 0)
    add("network", "Paper starting cash must be more than 0.");
  const whole = (n: number, lim: { min: number; max: number }) =>
    Number.isInteger(n) && n >= lim.min && n <= lim.max;
  if (!whole(f.limit, b.market_limit))
    add("markets", `Markets shown per decision must be 1–${b.market_limit.max}.`);
  if (!(f.maxSpendUsd > 0 && f.maxSpendUsd <= b.max_spend_usd.max))
    add("model", `Max model spend per evaluation must be more than 0 and at most $${b.max_spend_usd.max}.`);
  if (!whole(f.maxTokens, b.max_tokens)) add("model", `Max tokens must be 1–${b.max_tokens.max}.`);
  if (f.webSearch) {
    if (!whole(f.webSearchMaxResults, b.web_search_max_results))
      add("model", `Web search results per search must be 1–${b.web_search_max_results.max}.`);
    if (!whole(f.webSearchMaxTotalResults, b.web_search_max_total_results))
      add("model", `Web search total results must be 1–${b.web_search_max_total_results.max}.`);
    else if (f.webSearchMaxTotalResults < f.webSearchMaxResults)
      add("model", "Web search total results cannot be below results per search.");
    if (!whole(f.webSearchMaxCalls, b.web_search_max_calls_per_step))
      add("model", `Searches per model call must be 1–${b.web_search_max_calls_per_step.max}.`);
  }
  if (f.maxTradeUsdc <= 0) add("rules", "Max trade must be more than 0 USDC.");
  if (f.maxPosUsdc <= 0) add("rules", "Max position per market must be more than 0 USDC.");
  if (f.slippage < 0 || f.slippage > 100) add("rules", "Slippage must be 0–100%.");
  // Mirrors the server's guards (assert_max_steps_bounds, assert_continuous_session_bounds).
  if (!whole(f.maxSteps, b.max_steps))
    add("schedule", `Max steps per evaluation must be a whole number from 1 to ${b.max_steps.max}.`);
  if (f.cadence !== "one-shot") {
    const s = Math.round(f.runHours * 3600);
    if (!(s >= 1 && s <= b.max_runtime_seconds.max))
      add("schedule", `Stop after must be more than 0 and at most ${b.max_runtime_seconds.max / 3600} hours.`);
    if (!whole(f.maxCycles, b.max_cycles))
      add("schedule", `Max evaluations must be a whole number from 1 to ${b.max_cycles.max}.`);
    if (!(f.maxSessionSpendUsd > 0 && f.maxSessionSpendUsd <= b.max_session_spend_usd.max))
      add("schedule", `Session spend cap must be more than 0 and at most $${b.max_session_spend_usd.max}.`);
    if (f.maxSessionSpendUsd < f.maxSpendUsd)
      add("schedule", "Session spend cap cannot be below the spend cap per evaluation.");
    if (!whole(f.maxIdleEvaluations, b.max_idle_evaluations))
      add("schedule", `Stop when idle must be 1–${b.max_idle_evaluations.max} evaluations.`);
    if (f.maxOpenMarkets < 0)
      add("rules", "Continuous agents need a finite max open markets (not −1).");
  }
  if (validation && !validation.valid) {
    for (const e of validation.errors) add(stepForLoc(e.loc), `${e.loc}: ${e.msg}`);
  }
  return out;
}
