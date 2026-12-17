import { parseTs, ts } from "./fmt";
import type { Benchmark } from "./types";

/** Plain words for a benchmark's state, used by the list, the home page and the results page. */
export function benchmarkStatus(b: Benchmark): string {
  switch (b.status) {
    case "created":
      return "Starting";
    case "opening":
      return "Opening round is running";
    case "watching":
      return `Waiting on markets: ${b.markets_resolved} of ${b.markets_total} resolved`;
    case "final":
      return `Final: all ${b.markets_total} markets resolved`;
    case "stopped":
      return `Stopped (${b.markets_resolved} of ${b.markets_total} markets resolved)`;
    case "failed":
      return "Failed";
    default:
      return b.status;
  }
}

/** Badge colour class for a benchmark's state. */
export function benchmarkBadge(status: Benchmark["status"]): string {
  if (status === "opening" || status === "created") return "running";
  if (status === "watching") return "ongoing";
  if (status === "final") return "ok";
  if (status === "failed") return "fail";
  return "muted";
}

/** "Yes 62%" for a two-outcome market; the likeliest outcome otherwise. */
export function probLabel(outcomes: string[], probs: number[] | null | undefined): string {
  if (!probs || probs.length === 0) return "—";
  const i = outcomes.length === 2 ? 0 : probs.indexOf(Math.max(...probs));
  const name = outcomes[i] ?? `#${i}`;
  return `${name} ${Math.round(probs[i] * 100)}%`;
}

/** "closes 12/10/2026, 11:00 AM (in 3h 20m)", or "closed ..." once the time has passed. */
export function closesLabel(iso: string | null | undefined): string {
  if (!iso) return "";
  const ms = parseTs(iso).getTime() - Date.now();
  if (Number.isNaN(ms)) return "";
  if (ms <= 0) return `closed ${ts(iso)}`;
  const m = Math.ceil(ms / 60000);
  const left = m >= 2880 ? `${Math.round(m / 1440)} days` : `${Math.floor(m / 60)}h ${m % 60}m`;
  return `closes ${ts(iso)} (in ${left})`;
}

export const TIPS = {
  paper:
    "Paper money is pretend money. Trades are recorded and scored, but nothing is sent to the chain and nothing can be lost.",
  snapshot:
    "A snapshot is a fixed list of markets. Every model in the benchmark is asked about exactly these markets, so their results can be compared.",
  resolve: "A market resolves when its real-world result is known and the winning outcome is recorded.",
  samePrices:
    "For each market the harness reads the price once and shows that same reading to every model at the same moment.",
  strategy:
    "A strategy is the instruction text the model trades by (for example cautious or aggressive). \"default\" is the neutral one: it pushes neither buying nor holding.",
  budget:
    "How much paper money each model may put into markets in total. Selling returns money to it.",
  position: "The most a model may hold in one market.",
  edge:
    "Edge is how far the model's probability is above the market price. A bet is refused unless the edge is at least this big. 0.05 means 5 points.",
  recheck:
    "After the first round, the harness watches prices. When a market moves this many points, every model is asked about it again.",
  rechecksMax:
    "The most times one market is put to every model again. They are spread over the time the market has left, so they cannot all be used in its first hours. Each re-check is one more paid call per model.",
  webSearch:
    "How many times a model may search the web in one call before it answers. More searches give it more to go on and cost more: each one is billed, and so is the text it returns.",
  spendCap:
    "Real money. The most one model may spend on its own model calls in this benchmark. When it is reached the model keeps its last forecasts and is asked nothing more.",
  profit:
    "Paper money made: sells and winning shares, minus what was spent on buys. A winning share pays 1 USDC. Counts markets that have a result, and positions sold before it.",
  ret: "Profit divided by the trading budget.",
  accuracy:
    "Brier score of the model's last forecast on every resolved market. 0 is perfect, 0.5 is a coin flip on a yes/no market. Lower is better.",
  openingAccuracy:
    "The same score using only the first-round forecasts. If this is better than Forecast accuracy, reacting to price moves made the model worse.",
  vsMarket:
    "On how many resolved markets the model's forecast was closer to the result than the market price it was shown.",
  positions: "Markets it bet on: won, lost, sold before the result, and still open.",
  cost: "Real money spent on this model's calls.",
  baseline:
    "A pretend contestant whose forecast is always the market price and who never bets. A model that cannot beat this row has shown nothing.",
  // An agent's own page.
  runProfit:
    "Money made on trades whose market has a result: what winning shares and sells paid, minus what the buys cost. A winning share pays 1 USDC.",
  runTrades: "Buys and sells that were filled. A trade waits until its market has a real-world result.",
  runAccuracy:
    "Brier score of the probability the agent gave to each outcome it bet on, once the market has a result. 0 is perfect; always saying 50% scores 0.25. Lower is better. It covers bets only, so it means little until a few dozen have a result.",
  runCost: "Real money spent on this agent's model calls, as the provider reported it.",
  result:
    "A trade has a result when its market resolves, or when the shares were sold before that.",
  profitOverTime: "The running total of profit, one point for each trade that has a result.",
  officialSource:
    "How often the agent said it read one of the sources the market is settled from, rather than only news about it.",
  memory:
    "With memory on, the agent reviews its resolved bets and keeps a short journal of lessons, which it reads before each decision.",
} as const;
