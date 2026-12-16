import type { components } from "./api-types";

// Friendly aliases backed by the schema generated from the live FastAPI OpenAPI
type S = components["schemas"];

export type HealthInfo = S["HealthInfo"];
export type PreflightResult = S["PreflightResult"];
export type RunSummary = S["RunSummary"];
export type ActivityEvent = S["ActivityEvent"];
export type AgentJournal = S["AgentJournal"];
export type LearningSummary = S["LearningSummary"];
export type ConfigSummary = S["ConfigSummary"];
export type RunMetrics = S["RunMetrics"];
export type EquityPoint = S["EquityPoint"];
export type CalibrationBin = S["CalibrationBin"];
export type WalletInfo = S["WalletInfo"];
export type WalletPosition = S["WalletPosition"];
export type RedeemActionResult = S["RedeemActionResult"];
export type SettlementStatus = S["SettlementStatus"];
export type LiquidateActionResult = S["LiquidateActionResult"];

/** Hand-typed until OpenAPI regen picks up GET /api/live/books. */
export interface BookPosition {
  market_address: string;
  outcome_idx: number;
  outcome_label?: string | null;
  shares: number;
  value_usdc?: number | null;
  cost_usdc?: number | null;
  market_status?: string | null;
  market_question?: string | null;
  market_url?: string | null;
  redeemable: boolean;
  liquidatable: boolean;
  won?: boolean | null;
  source: "chain" | "store" | string;
  mode: "live" | "paper" | string;
  agent_name?: string | null;
  run_ids: string[];
  market_available?: boolean;
}

export interface AgentBookSummary {
  name: string;
  live_count: number;
  paper_count: number;
  live_value: number;
  paper_value: number;
}

export interface PositionBooks {
  network: string;
  sidecar_network?: string | null;
  sync_status: "on_chain" | "history_only" | string;
  fetched_at: string;
  wallet_address?: string | null;
  eth?: number | null;
  token?: number | null;
  live: BookPosition[];
  paper: BookPosition[];
  agents: AgentBookSummary[];
}

export type JobInfo = S["JobInfo"];
export type CostEstimate = S["CostEstimate"];
export type SpendSummary = S["SpendSummary"];
export type SdkInfo = S["SdkInfo"];
export type ValidateResponse = S["ValidateResponse"];
export type ArchetypesResponse = S["ArchetypesResponse"];

/** A personality saved from Configure & Launch: system prompt + default edge bar. */
export interface PromptArchetype {
  name: string;
  summary: string;
  system_prompt: string;
  edge_threshold: number;
  closing_line: string;
  path: string;
}

export type PromptArchetypeInput = Omit<PromptArchetype, "path">;
export type WatchStatus = S["WatchStatus"];
export type SaveConfigResponse = S["SaveConfigResponse"];
export type SidecarStatus = S["SidecarStatus"];
export type NetworksInfo = S["NetworksInfo"];
export type CredentialsRequest = S["CredentialsRequest"];
export type CredentialSetting = S["CredentialSetting"];
export type CredentialsStatus = S["CredentialsStatus"];
export type CredentialsSaveResult = S["CredentialsSaveResult"];
export type GenerateWalletResult = S["GenerateWalletResult"];
export type CredentialsTestResult = S["CredentialsTestResult"];
export type LibraryConfig = S["LibraryConfig"];
export type LibraryListResponse = S["LibraryListResponse"];
export type LibraryConfigDetail = S["LibraryConfigDetail"];
export type GuideMessage = S["GuideMessage"];
export type GuideChatRequest = S["GuideChatRequest"];
export type GuideChatResponse = S["GuideChatResponse"];

// GET /api/runs/{run_id} returns a free-form trajectory (no response_model), so it
// is typed by hand here.
export interface TrajTrade {
  trade_id?: number | null;
  step_id?: number | null;
  market_address: string;
  market_question?: string | null;
  outcome_idx: number;
  outcome_label?: string | null;
  side: string;
  shares: number;
  fill_usdc?: number | null;
  quoted_usdc?: number | null;
  mode: string;
  status: string;
  tx_hash?: string | null;
  market_settled?: boolean | null;
  winning_outcome_idx?: number | null;
  won?: boolean | null;
  payout_usdc?: number | null;
  created_at?: string;
  error?: string | null;
  /** The rationale the agent wrote for the decision that placed this trade. */
  reasoning?: string | null;
}

export interface TrajStep {
  step_id?: number | null;
  step_idx: number;
  action_type: string;
  action_params_json?: Record<string, unknown> | null;
  action_result_json?: Record<string, unknown> | null;
  observation_json?: Record<string, unknown> | null;
  llm_response_raw?: string | null;
  /** Token usage + optional web_citations / web_search_unsupported from OpenRouter. */
  llm_usage_json?: Record<string, unknown> | null;
  latency_ms?: number | null;
  timestamp?: string;
}

export interface TrajRun {
  run_id: string;
  agent_name: string;
  archetype: string;
  mode: string;
  status: string;
  model_identifier: string;
  final_pnl_usdc?: number | null;
  started_at?: string;
  ended_at?: string | null;
  config_json?: Record<string, unknown> | null;
  config_hash: string;
  error?: string | null;
  /** Why the runner ended the run early, e.g. "stopped: spend cap reached (...)". */
  stop_reason?: string | null;
  /** Set on every wake of a continuous agent, null on a one-shot run. */
  session_id?: string | null;
}

export interface Trajectory {
  run: TrajRun;
  steps: TrajStep[];
  trades: TrajTrade[];
}

/** Every wake of one config. Metrics cover all of them; trades and decisions are the newest slice. */
export interface ConfigHistory {
  metrics: RunMetrics;
  trades: TrajTrade[];
  trade_count: number;
  decisions: ActivityEvent[];
  step_count: number;
}

// ------------------------------------------------------------------ benchmark #
// Hand-written: the benchmark endpoints return plain objects (no response model).

export interface BenchmarkOptions {
  categories: { value: string; label: string }[];
  closes_within_hours: { choices: number[]; default: number };
  market_count: { min: number; max: number; default: number };
  choose_by: { choices: string[]; default: string };
  decided_probability: number;
  contestants: { min: number; max: number };
  money: { choices: string[]; default: string; planned: string[] };
  rules: {
    max_position_usdc: { default: number };
    min_edge: { default: number };
    recheck_points: { choices: (number | null)[]; default: number | null };
    max_rechecks_per_market?: { min: number; max: number; default: number };
    web_search: { default: boolean };
    max_searches_per_call?: { min: number; max: number; default: number };
    spend_cap_usd: { default: number; max: number };
  };
}

export interface SnapshotRequest {
  categories: string[];
  closes_within_hours: number | null;
  count: number;
  choose_by: string;
  skip_decided: boolean;
}

export interface SnapshotMarket {
  market_address: string;
  position: number;
  question: string | null;
  category: string | null;
  outcomes: string[];
  resolves_at: string | null;
  market_url: string | null;
  implied_probabilities: number[];
  winning_outcome_idx: number | null;
}

export interface Snapshot {
  snapshot_id: string;
  name: string;
  network: string;
  created_at: string | null;
  filters: Record<string, unknown>;
  requested_count: number;
  matched_count: number;
  unpriced_count: number;
  locked: boolean;
  market_count?: number;
  markets?: SnapshotMarket[];
  note?: string;
}

export interface BenchmarkRules {
  budget_usdc: number | null;
  max_position_usdc: number;
  min_edge: number;
  recheck_points: number | null;
  max_rechecks_per_market: number;
  web_search: boolean;
  /** null on benchmarks started before the limit existed: no limit was sent. */
  max_searches_per_call: number | null;
  spend_cap_usd: number;
}

export interface ContestantInput {
  label: string;
  model_identifier: string;
  archetype: string;
}

export interface BenchmarkEstimate {
  markets: number;
  calls_per_market: number;
  max_rechecks_per_market: number;
  contestants: {
    label: string;
    model_identifier: string;
    per_call_usd: number;
    /** Where the cost of one call comes from. */
    source: "measured" | "priced" | "placeholder";
    basis: string;
    opening_usd: number;
    ceiling_usd: number;
    capped: boolean;
  }[];
  opening_usd: number;
  ceiling_usd: number;
  spend_cap_usd: number;
  hard_limit_usd: number;
  needs_confirmation: boolean;
  confirm_threshold_usd: number;
  warnings: string[];
}

export interface BenchmarkContestant {
  contestant_id: string;
  label: string;
  model_identifier: string;
  archetype: string;
  status: string;
  note: string | null;
  /** Its run page; null until it has given its first answer. */
  run_id?: string | null;
}

export interface BenchmarkStanding {
  contestant_id: string;
  label: string;
  model_identifier: string;
  archetype: string;
  status: string;
  note: string | null;
  baseline: boolean;
  profit_usdc: number;
  return_pct: number | null;
  open_stake_usdc: number;
  forecast_accuracy: number | null;
  opening_accuracy: number | null;
  closer_than_market: number | null;
  compared_with_market: number | null;
  forecasts_missing: number;
  markets_traded: number;
  won: number;
  lost: number;
  sold_early: number;
  still_open: number;
  model_cost_usd: number;
  model_calls: number;
  cost_per_market_usd: number | null;
}

export interface BenchmarkCell {
  probabilities: number[] | null;
  opening_probabilities: number[] | null;
  calls: number;
  bought_usdc: number;
  sold_usdc: number;
  shares: Record<string, number>;
  profit_usdc: number | null;
  result: "won" | "lost" | "sold" | "open" | null;
}

export interface BenchmarkMarketRow {
  market_address: string;
  question: string | null;
  outcomes: string[];
  winning_outcome_idx: number | null;
  opening_probabilities: number[] | null;
  latest_probabilities: number[] | null;
  rechecks: number;
  contestants: Record<string, BenchmarkCell | null>;
  category: string | null;
  resolves_at: string | null;
  market_url: string | null;
}

export interface BenchmarkResults {
  markets_total: number;
  markets_resolved: number;
  verdict: { kind: string; text: string; leader?: string; confidence?: number };
  standings: BenchmarkStanding[];
  markets: BenchmarkMarketRow[];
  limits: string[];
}

export interface Benchmark {
  benchmark_id: string;
  name: string;
  snapshot_id: string;
  network: string;
  money: string;
  status: "created" | "opening" | "watching" | "final" | "stopped" | "failed";
  error: string | null;
  created_at: string | null;
  started_at: string | null;
  opened_at: string | null;
  ended_at: string | null;
  rules: BenchmarkRules;
  budget_usdc: number;
  markets_total: number;
  markets_resolved: number;
  dropped: { market_address: string; question?: string | null; reason: string }[];
  contestants: BenchmarkContestant[];
  held_constant: {
    temperature: number;
    max_tokens: number;
    max_rechecks_per_market: number;
    memory: boolean;
    one_price_record: boolean;
  };
  results?: BenchmarkResults;
}

export interface BenchmarkAnswer {
  kind: "opening" | "recheck";
  at: string | null;
  reading_id: number | null;
  probabilities: number[] | null;
  action: string;
  outcome_idx: number | null;
  requested_usdc: number | null;
  status: string;
  reason: string | null;
  shares: number;
  fill_usdc: number;
  fill_price: number | null;
  reasoning: string | null;
  run_id: string | null;
  step_id: number | null;
}

export interface BenchmarkMarketDetail {
  market_address: string;
  question: string | null;
  outcomes: string[];
  resolves_at: string | null;
  market_url: string | null;
  rules: string | null;
  winning_outcome_idx: number | null;
  readings: { reading_id: number; kind: string; at: string | null; implied_probabilities: number[] }[];
  contestants: { contestant_id: string; label: string; answers: BenchmarkAnswer[] }[];
}
