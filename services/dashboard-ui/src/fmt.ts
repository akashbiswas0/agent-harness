// Small display formatters shared across pages.

export function usd(n: number | null | undefined, dp = 2): string {
  if (n === null || n === undefined) return "—";
  const sign = n < 0 ? "-" : "";
  return `${sign}$${Math.abs(n).toFixed(dp)}`;
}

// A model cost. Costs under a cent keep two significant digits ($0.000012), because a
// fixed four decimals shows a cheap call as $0.0000, which reads as free (#93). An exact
// zero is "$0": the provider reported no charge.
export function usdCost(n: number | null | undefined): string {
  if (n === null || n === undefined) return "—";
  const abs = Math.abs(n);
  if (abs === 0) return "$0";
  if (abs >= 0.01) return usd(n, 4);
  const dp = Math.min(12, 1 - Math.floor(Math.log10(abs)));
  return usd(n, dp);
}

export function pct(n: number | null | undefined, dp = 0): string {
  if (n === null || n === undefined) return "—";
  return `${(n * 100).toFixed(dp)}%`;
}

export function num(n: number | null | undefined, dp = 4): string {
  if (n === null || n === undefined) return "—";
  return n.toFixed(dp);
}

export function shortHash(h: string | null | undefined, n = 10): string {
  if (!h) return "—";
  return h.length > n ? `${h.slice(0, n)}…` : h;
}

export function shortAddr(a: string | null | undefined): string {
  if (!a) return "—";
  return a.length > 13 ? `${a.slice(0, 8)}…${a.slice(-5)}` : a;
}

// The server stores UTC. Older payloads may lack an offset, which `new Date` would
// read as local time, so treat an offset-less date-time as UTC.
export function parseTs(s: string): Date {
  return new Date(/T[^Z+-]*$/.test(s) ? `${s}Z` : s);
}

export function ts(s: string | null | undefined): string {
  if (!s) return "—";
  const d = parseTs(s);
  return Number.isNaN(d.getTime()) ? s : d.toLocaleString();
}

// "stopped: user requested stop" → "user requested stop". The prefix repeats the status
// badge the reason sits beside (#36). Null when the text is not a stop reason.
export function stopReason(text: string | null | undefined): string | null {
  return text?.match(/^stopped:\s*(\S.*)/s)?.[1] ?? null;
}

// A stop the user asked for is a note, not an error. Forced/abnormal stops stay red.
export function isUserStop(text: string | null | undefined): boolean {
  return /^stopped: user requested/.test(text ?? "");
}

/** What "Check results now" found. `checked` is the markets that have closed and had no
 *  result; the ones already resolved and the ones still trading are not asked about. */
export function resultsCheckNote(c: { checked: number; resolved_now: number; errors: number }): string {
  if (c.checked === 0)
    return "No market is waiting for a result. Every market that has closed already has one, and the rest are still trading.";
  const waiting = c.checked - c.resolved_now;
  const got =
    c.resolved_now === 0
      ? "No new results."
      : `${c.resolved_now} new result${c.resolved_now === 1 ? "" : "s"} recorded.`;
  const rest =
    waiting === 0
      ? "No closed market is waiting for a result now."
      : `${waiting} market${waiting === 1 ? " has" : "s have"} closed and Delphi has not settled ${
          waiting === 1 ? "it" : "them"
        } yet. The dashboard asks again by itself about every 30 minutes.`;
  const unread = c.errors ? ` ${c.errors} of them could not be read from the chain just now.` : "";
  return `${got} ${rest}${unread}`;
}

/** Why a run ended, in a sentence, from the note the harness stored. Null when there is none. */
export function whyItStopped(text: string | null | undefined): string | null {
  if (!text) return null;
  if (isUserStop(text)) return "You stopped this agent.";
  const plain = text
    .replace(/^(stopped|completed):\s*/, "")
    .replace(/max_buys \((\d+)\) and max_sells \((\d+)\) reached/, "it reached its limits of $1 buys and $2 sells")
    .replace(/max_session_buys \((\d+)\) reached/, "it reached its limit of $1 buys for the session")
    .replace(/max_buys \((\d+)\) reached( on a one-shot run)?/, "it reached its limit of $1 buys")
    .replace(/max_open_markets \(0\) permits no entries/, "it may not open any market")
    .replace(/ and book is flat/, " and holds nothing")
    .trim();
  return plain ? `It stopped by itself: ${plain}.` : null;
}

// "2h ago" for a past time; "—" when there is none.
export function agoLabel(iso: string | undefined | null, nowMs: number): string {
  if (!iso) return "—";
  const t = parseTs(iso).getTime();
  if (Number.isNaN(t)) return "—";
  const s = Math.max(0, Math.floor((nowMs - t) / 1000));
  if (s < 5) return "just now";
  if (s < 60) return `${s}s ago`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m ago`;
  const h = Math.floor(m / 60);
  if (h < 48) return `${h}h ago`;
  return `${Math.floor(h / 24)}d ago`;
}

// Compact wall-clock time (HH:MM:SS) for the live activity feed.
export function clock(s: string | null | undefined): string {
  if (!s) return "";
  const d = parseTs(s);
  return Number.isNaN(d.getTime()) ? "" : d.toLocaleTimeString();
}

// "ends 10/23/2026, 6:30:00 PM · 2h 5m left" for an agent with a deadline.
export function endsAt(s: string): string {
  const ms = parseTs(s).getTime() - Date.now();
  if (Number.isNaN(ms)) return "";
  if (ms <= 0) return "time's up, stopping";
  const m = Math.ceil(ms / 60000);
  return `ends ${ts(s)} · ${Math.floor(m / 60)}h ${m % 60}m left`;
}

export function pnlClass(n: number | null | undefined): string {
  if (n === null || n === undefined) return "";
  return n > 0 ? "pos" : n < 0 ? "neg" : "";
}

/** Highest P&L first; rows with no P&L yet (nothing settled) go last. */
export function byPnlDesc<T>(rows: T[], pnl: (r: T) => number | null | undefined): T[] {
  return [...rows].sort((a, b) => (pnl(b) ?? -Infinity) - (pnl(a) ?? -Infinity));
}

const EXPLORERS: Record<string, string> = {
  testnet: "https://gensyn-testnet.explorer.alchemy.com",
  mainnet: "https://explorer-gensyn-mainnet.t.conduit.xyz",
};

/** Block-explorer page for a contract or wallet address; null when either part is unknown. */
export function explorerAddressUrl(
  network: string | null | undefined,
  address: string | null | undefined,
): string | null {
  const base = EXPLORERS[network ?? ""];
  return base && /^0x[0-9a-fA-F]{40}$/.test(address ?? "") ? `${base}/address/${address}` : null;
}

/** The Delphi page for a market: the link the API gave, else the app's URL for the address. */
export function delphiMarketUrl(
  network: string | null | undefined,
  address: string | null | undefined,
  known?: string | null,
): string | null {
  if (known) return known;
  if (!address || (network !== "testnet" && network !== "mainnet")) return null;
  return `${network === "testnet" ? "https://testnet.delphi.fyi" : "https://delphi.fyi"}/markets/${address}`;
}

export interface EstimateRow {
  label: string;
  estimate: number;
  market: number | null; // the market's implied probability when the agent decided
}

/**
 * The agent's `estimates` ({"0": 0.7, "1": 0.3}: its own probability per outcome index) as
 * rows with the outcome's name and the market price beside it. Entries that are not a
 * number are dropped; an outcome with no known name is "outcome N".
 */
export function estimateRows(estimates: unknown, outcomes?: unknown, implied?: unknown): EstimateRow[] {
  if (!estimates || typeof estimates !== "object") return [];
  const names = Array.isArray(outcomes) ? outcomes : [];
  const prices = Array.isArray(implied) ? implied : [];
  return Object.entries(estimates as Record<string, unknown>)
    .map(([k, v]) => ({ idx: Number(k), v }))
    .filter((e): e is { idx: number; v: number } => Number.isInteger(e.idx) && typeof e.v === "number")
    .sort((a, b) => a.idx - b.idx)
    .map(({ idx, v }) => ({
      label: typeof names[idx] === "string" && names[idx] ? names[idx] : `outcome ${idx}`,
      estimate: v,
      market: typeof prices[idx] === "number" ? prices[idx] : null,
    }));
}

export const ERROR_PREVIEW_CHARS = 140; // raw output longer than this collapses to a preview
const ERROR_SENTENCE_LIMIT = 400; // nothing longer than this is shown whole
const RAW_ERROR = /[{}]|Traceback \(most recent|\bat \S.*:\d+:\d+/; // JSON, Python or JS stack trace

/**
 * Whether an error collapses behind "show details". A sentence written for the user is
 * shown whole; raw output (several lines, JSON, a stack trace) and very long text collapse.
 */
export function errorCollapses(message: string): boolean {
  const msg = message.trim();
  const oneLine = msg.replace(/\s+/g, " ");
  if (msg.includes("\n") || oneLine.length > ERROR_SENTENCE_LIMIT) return true;
  return oneLine.length > ERROR_PREVIEW_CHARS && RAW_ERROR.test(oneLine);
}
