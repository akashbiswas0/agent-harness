from typing import Any, Literal, Optional

from pydantic import BaseModel

from harness.metrics import RunMetrics
from harness.scaffolds.base import current_name
from harness.store.models import iso_utc

"""
API-only request/response DTOs. (Config-level and run-level analytics types live in
`harness.aggregation` / `harness.metrics` and are reused here directly.)
"""


class HealthInfo(BaseModel):
    ok: bool
    db_path: str
    db_exists: bool
    sidecar_base_url: str
    configs_dir: str


class PreflightResult(BaseModel):
    """Launch-gate credential check for the active network (see harness.delphi.preflight)."""
    ok: bool                 # True only when status == "ok" (the dashboard may proceed)
    network: str             # the chain whose credentials were checked
    status: str              # "ok" | "invalid" | "not_configured" | "unreachable"
    detail: str


class SdkInfo(BaseModel):
    """Installed Delphi SDK against npm latest (#112)."""

    installed: Optional[str] = None
    latest: Optional[str] = None
    behind: bool = False
    detail: str


class RunSummary(BaseModel):
    run_id: str
    agent_name: str
    archetype: str
    model_identifier: str
    network: str
    mode: str
    status: str
    config_hash: str
    started_at: Optional[str]
    ended_at: Optional[str]
    final_pnl_usdc: Optional[float]
    error: Optional[str]
    tags: list[str]
    # Running model-call totals (#107). None on runs from before they were kept.
    spend_usd: Optional[float] = None
    model_calls: Optional[int] = None
    web_searches: Optional[int] = None
    prompt_tokens: Optional[int] = None
    cached_tokens: Optional[int] = None
    stop_reason: Optional[str] = None
    session_id: Optional[str] = None

    @classmethod
    def from_run(cls, run: Any) -> "RunSummary":
        d = run.model_dump(mode="json")
        return cls(
            run_id=d["run_id"],
            agent_name=d["agent_name"],
            archetype=current_name(d["archetype"]),
            model_identifier=d["model_identifier"],
            network=d["network"],
            mode=d["mode"],
            status=d["status"],
            config_hash=d["config_hash"],
            # From the raw datetime, not d[...] — SQLite drops tzinfo, so the
            # model_dump string would be offset-less and misread as local time.
            started_at=iso_utc(run.started_at),
            ended_at=iso_utc(run.ended_at),
            final_pnl_usdc=d.get("final_pnl_usdc"),
            error=d.get("error"),
            spend_usd=d.get("spend_usd"),
            model_calls=d.get("model_calls"),
            web_searches=d.get("web_searches"),
            prompt_tokens=d.get("prompt_tokens"),
            cached_tokens=d.get("cached_tokens"),
            stop_reason=d.get("stop_reason"),
            session_id=d.get("session_id"),
            tags=d.get("tags_json") or [],
        )


def _decision_market(
    step: Any, p: dict[str, Any]
) -> tuple[Optional[str], Optional[str], Optional[str]]:
    """Resolve the action target (question, outcome name, market link) from the exact
    observation the model saw."""
    address = str(p.get("market_address") or "").lower()
    idx = p.get("outcome_idx")
    if not address:
        return None, None, None
    for market in (step.observation_json or {}).get("markets") or []:
        if str(market.get("id") or "").lower() != address:
            continue
        question = market.get("question")
        outcomes = market.get("outcomes") or []
        outcome = outcomes[idx] if isinstance(idx, int) and 0 <= idx < len(outcomes) else None
        url = market.get("market_url")
        return (
            question if isinstance(question, str) else None,
            outcome if isinstance(outcome, str) else None,
            url if isinstance(url, str) else None,
        )
    return None, None, None


def _num(v: Any) -> Optional[float]:
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def _activity_summary(
    action_type: str,
    p: dict[str, Any],
    r: dict[str, Any],
    market_question: Optional[str] = None,
    outcome_label: Optional[str] = None,
) -> str:
    """One-line, human-readable gist of a step for the collective activity feed."""
    status = r.get("status")
    if status == "filled":
        bits: list[str] = []
        if market_question:
            bits.append(f'"{market_question}"')
        if outcome_label:
            bits.append(outcome_label)
        if r.get("shares") is not None:
            bits.append(f"{float(r['shares']):.4f} sh")
        if r.get("fill_usdc") is not None:
            bits.append(f"{float(r['fill_usdc']):.2f} USDC")
        if not outcome_label and p.get("outcome_idx") is not None:
            bits.append(f"outcome {p['outcome_idx']}")
        verb = "SELL" if action_type == "sell" else "BUY"
        return f"{verb} " + " · ".join(bits) if bits else f"{verb} filled"
    if status in ("rejected", "failed"):
        why = r.get("reason") or r.get("error") or ""
        head = f"{action_type} {status}"
        return f"{head} — {why}" if why else head
    if action_type == "hold" or status == "hold":
        return "hold"
    return action_type


class ActivityEvent(BaseModel):
    """One step across the fleet, flattened for the Live page's activity feed so you
    can watch what every agent is doing without opening each run."""
    step_id: int
    run_id: str
    agent_name: str
    archetype: str
    network: str
    mode: str
    timestamp: Optional[str]
    action_type: str          # buy | hold | ...
    status: str               # filled | hold | rejected | failed | ...
    summary: str              # one-line gist
    reasoning: Optional[str] = None  # trimmed model rationale — the "why"
    market_question: Optional[str] = None  # deterministic action target, not model prose
    outcome_label: Optional[str] = None
    tx_hash: Optional[str] = None
    # Structured trade fields so the UI can lay out what was bought without parsing `summary`.
    side: Optional[str] = None             # buy | sell when the step targeted a market
    market_address: Optional[str] = None
    outcome_idx: Optional[int] = None
    shares: Optional[float] = None         # filled shares
    fill_usdc: Optional[float] = None      # USDC spent (buy) or received (sell)
    avg_price: Optional[float] = None      # fill_usdc / shares — the price paid per share
    market_url: Optional[str] = None
    reason: Optional[str] = None           # why a rejected/failed action did not fill

    @classmethod
    def from_step(cls, step: Any, run: Any, trade: Any = None, trim: bool = True) -> "ActivityEvent":
        """`trade` (the step's stored Trade row, if any) backfills the market and outcome
        when the observation snapshot can't resolve them. `trim=False` keeps the full
        reasoning (the run page's decision log); the activity feed keeps it short."""
        p = step.action_params_json or {}
        r = step.action_result_json or {}
        reasoning = p.get("reasoning")
        market_question, outcome_label, market_url = _decision_market(step, p)
        if trade is not None:
            market_question = market_question or trade.market_question
            outcome_label = outcome_label or trade.outcome_label
            market_url = market_url or trade.market_url
        if trim and isinstance(reasoning, str) and len(reasoning) > 160:
            reasoning = reasoning[:159] + "…"
        idx = p.get("outcome_idx")
        if not isinstance(idx, int) and trade is not None:
            idx = trade.outcome_idx
        targets_market = step.action_type in ("buy", "sell") and bool(p.get("market_address"))
        status = str(r.get("status") or step.action_type)
        shares = _num(r.get("shares")) if status == "filled" else None
        fill = _num(r.get("fill_usdc")) if status == "filled" else None
        if status == "filled" and trade is not None:
            shares = shares if shares is not None else _num(getattr(trade, "shares", None))
            fill = fill if fill is not None else _num(getattr(trade, "fill_usdc", None))
        avg_price = round(fill / shares, 6) if shares and fill is not None else None
        reason = r.get("reason") or r.get("error") if status in ("rejected", "failed") else None
        return cls(
            step_id=step.step_id,
            run_id=step.run_id,
            agent_name=run.agent_name,
            archetype=current_name(run.archetype),
            network=run.network,
            mode=run.mode,
            timestamp=iso_utc(step.timestamp),
            action_type=step.action_type,
            status=str(r.get("status") or step.action_type),
            summary=_activity_summary(
                step.action_type,
                p,
                r,
                market_question=market_question,
                outcome_label=outcome_label,
            ),
            reasoning=reasoning if isinstance(reasoning, str) else None,
            market_question=market_question,
            outcome_label=outcome_label,
            tx_hash=step.tx_hash,
            side=step.action_type if targets_market else None,
            market_address=str(p["market_address"]) if targets_market else None,
            outcome_idx=idx if isinstance(idx, int) else None,
            shares=shares,
            fill_usdc=fill,
            avg_price=avg_price,
            market_url=market_url,
            reason=str(reason) if reason else None,
        )


class ConfigHistory(BaseModel):
    """One config across every wake: the metrics the newest run usually lacks,
    plus the most recent trades and decisions (not the full step dump)."""

    metrics: RunMetrics
    trades: list[dict[str, Any]]
    trade_count: int
    decisions: list[ActivityEvent]
    step_count: int


class AgentJournal(BaseModel):
    """The agent's curated lessons (what its next wake reads) and how far reflection
    has caught up with its resolved trades."""

    agent_name: str
    memory_enabled: bool
    text: str
    updated_at: Optional[str] = None
    max_chars: int
    reflected_trades: int
    waiting_trades: int  # resolved buys not yet folded in; drained one batch per wake
    batch_size: int


# live
class WalletPosition(BaseModel):
    market_address: str
    outcome_idx: int
    outcome_label: Optional[str] = None      # human outcome name (e.g. "Yes"/"No"); falls back to idx in UI
    shares: float
    value_usdc: Optional[float] = None        # mark-to-market value (settled: payout; else shares×spot)
    market_status: Optional[str] = None
    market_question: Optional[str] = None   # human label for the market (falls back to address in UI)
    market_url: Optional[str] = None         # full Delphi link (constructed as a fallback when lookup fails)
    market_available: bool = True            # current factory/API still recognizes this market
    redeemable: bool = False                 # settled + winning + not yet redeemed
    liquidatable: bool = False               # expired + not yet liquidated
    won: Optional[bool] = None               # settled markets: did this outcome win?


def position_action_flags(
    market_status: Optional[str],
    redeemed: bool,
    outcome_idx: int,
    winning_idx: Optional[int],
    market_available: bool = True,
) -> tuple[bool, bool, Optional[bool]]:
    """Pure classifier → (redeemable, liquidatable, won). `winning_idx` is the market's
    resolved winning outcome (None if unresolved/unknown). A settled market is redeemable
    unless we positively know this outcome lost; an expired one is liquidatable. Actions
    are suppressed when the current factory/API no longer recognizes the market."""
    status = (market_status or "").lower()
    if redeemed or not market_available:
        return False, False, None
    if status == "settled":
        won = None if winning_idx is None else (winning_idx == outcome_idx)
        return (won is not False), False, won
    if status == "expired":
        return False, True, None
    return False, False, None


class RedeemRequest(BaseModel):
    market_address: str


class LiquidateRequest(BaseModel):
    market_address: str
    outcome_indices: list[int]


class RedeemActionResult(BaseModel):
    transaction_hash: str
    market_address: str
    tokens_out_usdc: float


class LiquidateActionResult(BaseModel):
    transaction_hash: str
    market_address: str
    total_tokens_out_usdc: float


class SettleRequest(BaseModel):
    run_id: Optional[str] = None  # scope the sweep to one run; None = every unsettled trade


class SettleResult(BaseModel):
    """Outcome of a settlement pass — what the chain said about unsettled markets."""

    checked: int              # markets queried on the chain
    settled_markets: int
    settled_trades: int
    pending_markets: int      # queried; the chain hasn't named a winner yet
    errors: int               # markets the chain couldn't read
    still_unsettled: int      # filled trades still awaiting an outcome after this pass


class SettlementStatus(BaseModel):
    """What the standing poll is waiting on, for the dashboard's settlement panel."""

    polling: bool                       # background poller running in this process
    unsettled_trades: int
    unsettled_markets: int
    next_check_at: Optional[str] = None  # earliest scheduled chain query (ISO-8601 UTC)
    last_checked_at: Optional[str] = None


class WalletInfo(BaseModel):
    available: bool                       # False when the sidecar is unreachable
    error: Optional[str] = None
    network: Optional[str] = None
    wallet_address: Optional[str] = None
    eth: Optional[float] = None
    token: Optional[float] = None
    positions: list[WalletPosition] = []


class BookPosition(BaseModel):
    """One row in a Live/Paper position book (chain-backed or store-reconstructed)."""

    market_address: str
    outcome_idx: int
    outcome_label: Optional[str] = None
    shares: float
    value_usdc: Optional[float] = None
    cost_usdc: Optional[float] = None
    market_status: Optional[str] = None
    market_question: Optional[str] = None
    market_url: Optional[str] = None
    redeemable: bool = False
    liquidatable: bool = False
    won: Optional[bool] = None
    source: str  # chain | store
    mode: str  # live | paper
    agent_name: Optional[str] = None  # null = Unattributed / shared wallet
    run_ids: list[str] = []
    market_available: bool = True


class AgentBookSummary(BaseModel):
    name: str
    live_count: int = 0
    paper_count: int = 0
    live_value: float = 0.0
    paper_value: float = 0.0


class PositionBooks(BaseModel):
    network: str
    sidecar_network: Optional[str] = None
    sync_status: str  # on_chain | history_only
    fetched_at: str
    wallet_address: Optional[str] = None
    eth: Optional[float] = None
    token: Optional[float] = None
    live: list[BookPosition] = []
    paper: list[BookPosition] = []
    agents: list[AgentBookSummary] = []


# control
class ValidateRequest(BaseModel):
    config: dict[str, Any]


class FieldError(BaseModel):
    loc: str
    msg: str


class ValidateResponse(BaseModel):
    valid: bool
    config_hash: Optional[str] = None
    canonical: Optional[dict[str, Any]] = None
    errors: list[FieldError] = []


class SaveConfigRequest(BaseModel):
    name: str
    config: dict[str, Any]


class SaveConfigResponse(BaseModel):
    name: str
    path: str
    config_hash: str


class LaunchRunRequest(BaseModel):
    config: dict[str, Any]
    continuous: bool = False          # False = one-shot run; True = continuous watch
    max_cycles: Optional[int] = None  # continuous only: stop after N evaluations (None = until stopped)
    spend_ack: bool = False           # confirms a worst-case model spend above the threshold (#108)


class EstimateRequest(BaseModel):
    config: dict[str, Any]
    continuous: bool = False


class CostEstimate(BaseModel):
    model: str
    basis: str
    per_step_usd: float
    per_step_high_usd: float
    per_evaluation_usd: float
    evaluations: int
    expected_usd: float
    worst_case_usd: float
    uncapped_usd: float
    run_cap_usd: float
    session_cap_usd: Optional[float] = None
    needs_confirmation: bool
    confirm_threshold_usd: float
    warnings: list[str] = []
    advice: str


class SpendSummary(BaseModel):
    """Model spend across all agents on this database (#107)."""

    today_usd: float
    last_hour_usd: float
    daily_cap_usd: Optional[float] = None  # None = the server turned the daily cap off


class LaunchBatchRequest(BaseModel):
    configs_dir: Optional[str] = None   # defaults to the settings configs dir
    names: Optional[list[str]] = None   # subset to launch (filename stems); None = whole dir
    # Configs that trade live. A string remains accepted for older dashboard clients.
    live: Optional[str | list[str]] = None
    all_paper: bool = False             # ignored when `live` is set
    continuous: bool = False            # background launch only: True = watch daemon, False = one-shot


class LibraryConfig(BaseModel):
    name: str                            # filename stem — the id used to launch/edit/delete
    file: str
    path: str
    agent_name: Optional[str] = None
    archetype: Optional[str] = None
    network: Optional[str] = None        # "testnet" | "mainnet" — drives the mainnet warning
    mode: Optional[str] = None
    mainnet_ack: Optional[bool] = None   # whether a mainnet live config is launch-ready
    model_identifier: Optional[str] = None
    config_hash: Optional[str] = None
    # Start of the latest run with this exact config_hash; None = never run. An edited
    # config has a new hash, so it reads as never run until it runs again.
    last_run_at: Optional[str] = None
    valid: bool = True                   # False if the YAML no longer validates
    error: Optional[str] = None


class LibraryListResponse(BaseModel):
    dir: str
    configs: list[LibraryConfig]


class LibraryConfigDetail(BaseModel):
    name: str
    config: dict[str, Any]               # canonical dict, for loading back into the form


class DeleteResponse(BaseModel):
    deleted: str


class JobInfo(BaseModel):
    job_id: str
    kind: str               # "run" | "batch"
    label: str
    mode: Optional[str] = None
    status: str             # queued | running | idle | stopping | stopped | completed | failed | error
    run_id: Optional[str] = None        # latest wake's run (continuous jobs); the run for a one-shot
    run_ids: list[str] = []             # full ordered history of wake runs (continuous jobs only)
    agent_names: list[str] = []         # fleet members this job owns (batch), else [label]
    stopped_agents: list[str] = []      # fleet members stopped one by one (per-agent Stop)
    error: Optional[str] = None
    last_wake_error: Optional[str] = None
    started_at: Optional[str] = None
    finished_at: Optional[str] = None
    ends_at: Optional[str] = None       # when a continuous job's max_runtime_seconds runs out
    stop_reason: Optional[str] = None   # why a continuous session ended by itself (cap, idle)
    spend_usd: Optional[float] = None   # model spend of this job's runs so far
    spend_cap_usd: Optional[float] = None  # the cap that spend counts against


class StopRunResponse(BaseModel):
    """Stop one agent: signal a live job if present, else finalize an orphaned DB run."""

    ok: bool
    mode: str  # "signal" | "daemon" | "finalize"
    run_id: str
    job_id: Optional[str] = None
    message: str


class StopAllResponse(BaseModel):
    ok: bool
    signaled_jobs: int
    finalized_runs: int
    message: str


class SettleResponse(BaseModel):
    """Backfill won/lost on filled trades whose markets have resolved on-chain."""

    ok: bool
    settled_by_agent: dict[str, int]
    total_settled: int
    message: str


class WatchStatus(BaseModel):
    running: bool
    pid: Optional[int] = None


class ArchetypesResponse(BaseModel):
    archetypes: list[str]
    # name -> one/two-sentence plain-language description of the trading behaviour,
    # shown under the archetype selector so the names are not the only explanation.
    summaries: dict[str, str] = {}
    # Dashboard-saved personalities (editable). Built-ins are omitted.
    custom: list[str] = []
    # name -> default edge bar. The launch form copies this in when the user picks one.
    edge_defaults: dict[str, float] = {}


class PromptArchetypeRequest(BaseModel):
    """A dashboard-defined personality: prompt text plus the default edge bar."""

    name: str
    summary: str
    system_prompt: str
    edge_threshold: float = 0.08
    closing_line: str = ""


class PromptArchetypeResponse(BaseModel):
    name: str
    summary: str
    system_prompt: str
    edge_threshold: float
    closing_line: str = ""
    path: str


class SidecarStartRequest(BaseModel):
    allow_trades: bool = False           # true to permit real /trade; else read-only
    network: Optional[str] = None        # "testnet" | "mainnet"; None = the env default


class SidecarStatus(BaseModel):
    running: bool                 # a sidecar process is tracked + alive
    healthy: bool                 # it answers /health
    pid: Optional[int] = None
    base_url: Optional[str] = None
    message: Optional[str] = None


class NetworksInfo(BaseModel):
    """Booleans only — never secret values. Drives the UI's network selector."""
    testnet_configured: bool             # a testnet wallet key is present
    mainnet_configured: bool             # a mainnet wallet key is present
    mainnet_allowed: bool                # ALLOW_MAINNET=1 in the harness env
    current_network: Optional[str] = None  # the running sidecar's chain (from /health)


# credentials (in-dashboard wallet/API key setup — see harness.api.credentials)
class CredentialsRequest(BaseModel):
    """Set credentials from the dashboard. All fields optional so the form can save just one
    network (or only the LLM key). Empty/omitted fields are left unchanged; secrets are written
    to the dashboard-owned store + this process's env, never echoed back."""
    testnet_api_key: Optional[str] = None
    testnet_wallet_key: Optional[str] = None
    mainnet_api_key: Optional[str] = None
    mainnet_wallet_key: Optional[str] = None
    openrouter_api_key: Optional[str] = None
    allow_mainnet: Optional[bool] = None   # tri-state: True->arm, False->disarm, None->unchanged


class CredentialsStatus(BaseModel):
    """Booleans only — never secret values (mirrors NetworksInfo's posture)."""
    testnet_configured: bool
    mainnet_configured: bool
    openrouter_configured: bool
    mainnet_allowed: bool


class CredentialSetting(BaseModel):
    """One row of the Credentials page. For secrets `value` is masked (last 4 chars at most);
    the full secret is never sent to the browser."""
    name: str                            # the env var name, e.g. "OPENROUTER_API_KEY"
    group: str
    label: str
    kind: str                            # secret | wallet_key | address | url | network | flag | text
    secret: bool
    set: bool
    value: Optional[str] = None          # masked for secrets; None when unset
    env_override: bool = False           # comes from .env / the shell; nothing saved in the dashboard
    conflict: bool = False               # real-money setting where .env and the dashboard disagree


class CredentialSettingsRequest(BaseModel):
    """{ENV_NAME: new value}. Empty or omitted names are left unchanged, never wiped."""
    values: dict[str, Optional[str]]


class CredentialsSaveResult(BaseModel):
    status: CredentialsStatus            # booleans only — the save never echoes the secrets


class GenerateWalletResult(BaseModel):
    wallet_key: str                      # a fresh throwaway testnet key — NOT persisted until saved


class CredentialsTestRequest(BaseModel):
    """Read-only "do these creds work?" check for one network or LLM provider. `api_key` is the
    value to test (the one being typed, not yet saved); omit it to test whatever's already
    configured."""
    network: str                         # "testnet" | "mainnet" | "openrouter"
    api_key: Optional[str] = None


class CredentialsTestResult(BaseModel):
    network: str
    ok: bool                             # True only when status == "ok"
    status: str                          # "ok" | "invalid" | "not_configured" | "unreachable"
    detail: str


# guide
class GuideMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str


class GuideChatRequest(BaseModel):
    """One turn of the in-dashboard guide chat. `messages` is the full visible history
    including the latest user turn; `page` is the current route — light context only
    (no run/wallet/sidecar data is sent)."""
    messages: list[GuideMessage]
    page: Optional[str] = None


class GuideChatResponse(BaseModel):
    reply: str
