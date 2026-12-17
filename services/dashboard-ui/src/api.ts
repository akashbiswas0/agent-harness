import type { Bounds } from "./pages/configure/form";
import type {
  ActivityEvent,
  CostEstimate,
  SdkInfo,
  SpendSummary,
  AgentJournal,
  LearningSummary,
  ArchetypesResponse,
  PromptArchetype,
  PromptArchetypeInput,
  ConfigHistory,
  ConfigSummary,
  CredentialSetting,
  CredentialsRequest,
  CredentialsSaveResult,
  CredentialsStatus,
  CredentialsTestResult,
  GenerateWalletResult,
  LiquidateActionResult,
  RedeemActionResult,
  GuideChatResponse,
  GuideMessage,
  HealthInfo,
  JobInfo,
  LibraryConfigDetail,
  LibraryListResponse,
  NetworksInfo,
  PreflightResult,
  PositionBooks,
  RunMetrics,
  RunSummary,
  SaveConfigResponse,
  SettlementStatus,
  SidecarStatus,
  Trajectory,
  ValidateResponse,
  WalletInfo,
  WatchStatus,
  Benchmark,
  BenchmarkEstimate,
  BenchmarkMarketDetail,
  BenchmarkOptions,
  BenchmarkRules,
  ContestantInput,
  Snapshot,
  SnapshotRequest,
} from "./types";

function qs(params: Record<string, string | undefined>): string {
  const parts = Object.entries(params)
    .filter(([, v]) => v !== undefined && v !== "")
    .map(([k, v]) => `${k}=${encodeURIComponent(v as string)}`);
  return parts.length ? `?${parts.join("&")}` : "";
}

const BASE = "/api";
const TOKEN_KEY = "dashboardToken";

export function getToken(): string {
  return localStorage.getItem(TOKEN_KEY) ?? "";
}

export function setToken(t: string): void {
  if (t) localStorage.setItem(TOKEN_KEY, t);
  else localStorage.removeItem(TOKEN_KEY);
}

export class ApiError extends Error {
  status: number;
  detail: unknown;
  /** The server's `X-Error-Code`, when it names the failure (e.g. "sidecar_down"). */
  code: string | null;
  constructor(status: number, detail: unknown, code: string | null = null) {
    super(typeof detail === "string" ? detail : `request failed (${status})`);
    this.status = status;
    this.detail = detail;
    this.code = code;
  }
}

/** The stable code of a failed call, for errors the UI can offer a way out of. */
export function errCode(e: unknown): string | null {
  return e instanceof ApiError ? e.code : null;
}

/** A readable message for a failed call, including FastAPI field errors. */
export function errStr(e: unknown): string {
  if (e instanceof ApiError) {
    const d = e.detail;
    if (Array.isArray(d)) {
      return d
        .map((x) =>
          x && typeof x === "object" && "msg" in x
            ? `${(x as { loc?: string }).loc ?? ""} ${(x as { msg?: string }).msg ?? ""}`.trim()
            : String(x),
        )
        .join("; ");
    }
    return typeof d === "string" ? d : e.message;
  }
  return e instanceof Error ? e.message : String(e);
}

async function http<T>(path: string, init?: RequestInit): Promise<T> {
  const headers: Record<string, string> = { "Content-Type": "application/json" };
  const token = getToken();
  if (token) headers["X-Dashboard-Token"] = token;
  const res = await fetch(BASE + path, {
    ...init,
    headers: { ...headers, ...((init?.headers as Record<string, string>) ?? {}) },
  });
  if (!res.ok) {
    let detail: unknown;
    try {
      const body = (await res.json()) as { detail?: unknown };
      detail = body && typeof body === "object" && "detail" in body ? body.detail : body;
    } catch {
      detail = res.statusText;
    }
    throw new ApiError(res.status, detail, res.headers.get("X-Error-Code"));
  }
  if (res.status === 204) return undefined as T;
  return (await res.json()) as T;
}

export const api = {
  health: () => http<HealthInfo>("/health"),
  guideChat: (messages: GuideMessage[], page?: string) =>
    http<GuideChatResponse>("/guide/chat", {
      method: "POST",
      body: JSON.stringify({ messages, page: page ?? null }),
    }),
  preflight: () => http<PreflightResult>("/preflight"),
  configs: () => http<ConfigSummary[]>("/configs"),
  configHistory: (configHash: string) =>
    http<ConfigHistory>(`/configs/${encodeURIComponent(configHash)}/history`),
  agentJournal: (agentName: string) =>
    http<AgentJournal>(`/agents/${encodeURIComponent(agentName)}/journal`),
  agentLearning: (agentName: string) =>
    http<LearningSummary>(`/agents/${encodeURIComponent(agentName)}/learning`),
  runs: () => http<RunSummary[]>("/runs"),
  activity: (limit = 80) => http<ActivityEvent[]>(`/activity?limit=${limit}`),
  run: (id: string) => http<Trajectory>(`/runs/${id}`),
  runMetrics: (id: string) => http<RunMetrics>(`/runs/${id}/metrics`),
  /** Backfill won/lost for trades whose markets have resolved on Delphi. */
  settleTrades: (agentName?: string) =>
    http<{ ok: boolean; settled_by_agent: Record<string, number>; total_settled: number; message: string }>(
      agentName ? `/settle?agent_name=${encodeURIComponent(agentName)}` : "/settle",
      { method: "POST" },
    ),
  wallet: () => http<WalletInfo>("/live/wallet"),
  liveBooks: (network: "mainnet" | "testnet") =>
    http<PositionBooks>(`/live/books${qs({ network })}`),
  liveRuns: () => http<RunSummary[]>("/live/runs"),
  settlementStatus: (runId?: string) =>
    http<SettlementStatus>(`/settlement${qs({ run_id: runId })}`),
  redeem: (marketAddress: string) =>
    http<RedeemActionResult>("/live/redeem", {
      method: "POST",
      body: JSON.stringify({ market_address: marketAddress }),
    }),
  liquidate: (marketAddress: string, outcomeIndices: number[]) =>
    http<LiquidateActionResult>("/live/liquidate", {
      method: "POST",
      body: JSON.stringify({ market_address: marketAddress, outcome_indices: outcomeIndices }),
    }),
  archetypes: () => http<ArchetypesResponse>("/archetypes"),
  models: () => http<string[]>("/models"),
  getArchetype: (name: string) =>
    http<PromptArchetype>(`/archetypes/${encodeURIComponent(name)}`),
  saveArchetype: (body: PromptArchetypeInput) =>
    http<PromptArchetype>("/archetypes", { method: "POST", body: JSON.stringify(body) }),
  deleteArchetype: (name: string) =>
    http<{ deleted: string }>(`/archetypes/${encodeURIComponent(name)}`, { method: "DELETE" }),
  validateConfig: (config: unknown) =>
    http<ValidateResponse>("/configs/validate", {
      method: "POST",
      body: JSON.stringify({ config }),
    }),
  saveConfig: (name: string, config: unknown) =>
    http<SaveConfigResponse>("/configs", {
      method: "POST",
      body: JSON.stringify({ name, config }),
    }),
  launchRun: (config: unknown, continuous = false, spendAck = false) =>
    http<JobInfo>("/runs/launch", {
      method: "POST",
      body: JSON.stringify({ config, continuous, spend_ack: spendAck }),
    }),
  /** What a launch of this config is likely to spend on model calls, and at most. */
  estimateRun: (config: unknown, continuous = false) =>
    http<CostEstimate>("/runs/estimate", {
      method: "POST",
      body: JSON.stringify({ config, continuous }),
    }),
  /** Limits and defaults of the bounded settings (owned by harness/config.py). */
  configBounds: () => http<Bounds>("/config/bounds"),
  /** Model spend today and in the last hour across all agents, with the daily cap. */
  spend: () => http<SpendSummary>("/spend"),
  sdk: () => http<SdkInfo>("/sdk"),
  launchBatch: (configs_dir: string | null, names?: string[], live?: string[] | null) =>
    http<JobInfo>("/batch/launch", {
      method: "POST",
      body: JSON.stringify({ configs_dir, names: names ?? null, live: live ?? null }),
    }),
  libraryList: (dir?: string) =>
    http<LibraryListResponse>(`/configs/library${qs({ dir })}`),
  libraryItem: (name: string, dir?: string) =>
    http<LibraryConfigDetail>(`/configs/library/item${qs({ name, dir })}`),
  libraryDelete: (name: string, dir?: string) =>
    http<{ deleted: string }>(`/configs/library/item${qs({ name, dir })}`, { method: "DELETE" }),
  jobs: () => http<JobInfo[]>("/jobs"),
  /** Stop a job; with `agent`, only that agent of a fleet job (the rest keep running). */
  jobStop: (id: string, agent?: string) =>
    http<JobInfo>(`/jobs/${id}/stop${qs({ agent })}`, { method: "POST" }),
  jobWake: (id: string) => http<JobInfo>(`/jobs/${id}/wake`, { method: "POST" }),
  /** Stop one agent by run id: signals its own switch in a live job, drops its stop file
   * for a background-fleet agent, else finalizes an orphaned DB run. */
  runStop: (runId: string) =>
    http<{ ok: boolean; mode: string; run_id: string; message: string }>(
      `/runs/${runId}/stop`,
      { method: "POST" },
    ),
  /** Stop every live job + finalize every DB run still marked running. */
  stopAllAgents: () =>
    http<{ ok: boolean; signaled_jobs: number; finalized_runs: number; message: string }>(
      "/jobs/stop-all",
      { method: "POST" },
    ),
  watchStatus: () => http<WatchStatus>("/watch/status"),
  // Launch the selected configs as a detached background daemon (survives a dashboard
  // restart). `continuous` picks watch mode (keeps re-evaluating) vs a one-shot run.
  launchBackground: (
    configs_dir: string | null,
    names: string[],
    live: string[] | null,
    continuous: boolean,
  ) =>
    http<WatchStatus>("/watch/start", {
      method: "POST",
      body: JSON.stringify({ configs_dir, names, live: live ?? null, continuous }),
    }),
  sidecarStatus: () => http<SidecarStatus>("/sidecar/status"),
  sidecarNetworks: () => http<NetworksInfo>("/sidecar/networks"),
  sidecarStart: (allow_trades = false, network?: string | null) =>
    http<SidecarStatus>("/sidecar/start", {
      method: "POST",
      body: JSON.stringify({ allow_trades, network: network ?? null }),
    }),
  sidecarStop: () => http<SidecarStatus>("/sidecar/stop", { method: "POST" }),
  // Credential setup (in-dashboard onboarding). Secrets are write-only: the server
  // persists + returns booleans, never echoes the keys back.
  credentialsStatus: () => http<CredentialsStatus>("/credentials/status"),
  saveCredentials: (body: CredentialsRequest) =>
    http<CredentialsSaveResult>("/credentials", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  // Credentials page: every env-level setting. Secrets come back masked (last 4 chars at most).
  credentialSettings: () => http<CredentialSetting[]>("/credentials/settings"),
  saveCredentialSettings: (values: Record<string, string>) =>
    http<CredentialSetting[]>("/credentials/settings", {
      method: "POST",
      body: JSON.stringify({ values }),
    }),
  generateTestnetWallet: () =>
    http<GenerateWalletResult>("/credentials/generate-testnet-wallet", { method: "POST" }),
  // Read-only "do these creds work?" probe. Pass the api_key being typed, or omit to test the
  // already-configured one.
  testCredentials: (network: string, apiKey?: string) =>
    http<CredentialsTestResult>("/credentials/test", {
      method: "POST",
      body: JSON.stringify({ network, api_key: apiKey ?? null }),
    }),

  // Benchmark mode
  benchmarkOptions: () => http<BenchmarkOptions>("/benchmarks/options"),
  generateSnapshot: (req: SnapshotRequest) =>
    http<Snapshot>("/benchmarks/snapshots", { method: "POST", body: JSON.stringify(req) }),
  removeSnapshotMarket: (snapshotId: string, marketAddress: string) =>
    http<Snapshot>(
      `/benchmarks/snapshots/${encodeURIComponent(snapshotId)}/markets/${encodeURIComponent(marketAddress)}`,
      { method: "DELETE" },
    ),
  benchmarkEstimate: (body: {
    snapshot_id?: string;
    market_count?: number;
    contestants: ContestantInput[];
    rules: BenchmarkRules;
  }) => http<BenchmarkEstimate>("/benchmarks/estimate", { method: "POST", body: JSON.stringify(body) }),
  startBenchmark: (body: {
    name?: string;
    snapshot_id: string;
    money: string;
    contestants: ContestantInput[];
    rules: BenchmarkRules;
    spend_ack: boolean;
  }) => http<Benchmark>("/benchmarks", { method: "POST", body: JSON.stringify(body) }),
  benchmarks: () => http<Benchmark[]>("/benchmarks"),
  benchmark: (id: string) => http<Benchmark>(`/benchmarks/${encodeURIComponent(id)}`),
  benchmarkMarket: (id: string, marketAddress: string) =>
    http<BenchmarkMarketDetail>(
      `/benchmarks/${encodeURIComponent(id)}/markets/${encodeURIComponent(marketAddress)}`,
    ),
  stopBenchmark: (id: string) =>
    http<Benchmark>(`/benchmarks/${encodeURIComponent(id)}/stop`, { method: "POST" }),
  checkBenchmarkResults: (id: string) =>
    http<{ checked: number; resolved_now: number; resolved: number; errors: number; benchmark: Benchmark }>(
      `/benchmarks/${encodeURIComponent(id)}/results/check`,
      { method: "POST" },
    ),
};

/** An unfinished job (from any tab or user) that is running an agent with this name. */
export function runningJobFor(jobs: JobInfo[], agentName: string): JobInfo | undefined {
  return jobs.find((j) => !j.finished_at && (j.agent_names ?? []).includes(agentName));
}
