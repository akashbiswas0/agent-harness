# Delphi Agent Dashboard — User Guide

This is the reference the in-dashboard guide assistant uses to answer questions. It is
written for someone who is **new to the dashboard and to prediction-market trading**, in
plain language. Page names and on-screen labels below match exactly what is on screen.

## What this dashboard is

This dashboard runs small AI "agents" that look at **prediction markets** (markets where
you can bet on whether something will happen, e.g. "Will ETH be above $4k at resolution?")
and decide whether to **buy** a position, **sell**, or **hold** (do nothing). You launch
agents, watch them think and trade live, and review how well they did afterwards.

Two independent choices control how real an agent is:

- **Paper vs Live** — *Paper* means trades are simulated (no real order is placed); it's a
  safe dry-run. *Live* means the agent places a real order on the blockchain.
- **Testnet vs Mainnet** — *Testnet* is a practice blockchain with play money (free to get,
  worth nothing). *Mainnet* is the real blockchain with **real money**.

Combine them and there are four situations. The safe default is **testnet + paper**. Only
**mainnet + live** spends real money, and it is wrapped in several confirmations (see
"Mainnet & safety" below).

## The pages (top navigation)

The bar across the top has four links: **Home**, **Benchmark**, **Trade** and **Settings**.
The pages that belong to Trade (**Agents**, **New agent**, **Live**, **Saved setups**,
**All runs**) are in a second row of links that appears under the bar on those pages.
A coloured chip next to the title shows which blockchain you're connected to
(it turns **red** on mainnet). On the right, "**N running**" / "**N idle**" pills appear
when agents are active — click them to jump to Live.

### Home ("/")
Two cards. **Benchmark** compares models fairly; **Trade** runs one agent your way. Below
them are the most recent benchmarks and agents.

### Benchmark ("/benchmarks")
The only place where models are compared. A benchmark has a **snapshot** (a fixed list of
markets), one to six **contestants** (each a model and a strategy), and one set of **rules**
shared by all of them: trading budget, largest position per market, minimum edge, web
searches per call (off, or up to 1 to 5), re-check trigger, re-checks per market (1 to 3)
and a spend cap on model calls. **New benchmark** is four steps: network
and money (paper money only for now), markets (generate the snapshot), contestants, rules.
In the first round the harness goes through the markets one at a time, reads the price once
and asks every contestant at that same price. Afterwards, while the dashboard is running, a
market whose price moves by the chosen amount is put to every contestant again, up to the
chosen number of times per market, spread over the time the market has left. The search
limit is sent to the provider: Anthropic models cannot go over it, another provider's own
search may ignore it, and the results page then names the contestant. The results page shows a one-sentence **verdict**, the standings (forecast
accuracy as a Brier score where lower is better, profit, return, model cost, and a "Market
price" row that never bets) and every market side by side; click a market to read each
contestant's reasoning. Results are provisional until enough markets have resolved.

### Trade: Agents ("/trade")
One row per agent setup. For each it rolls up: how many runs it has had, its win rate on
settled bets, and its most recent profit/loss. These agents ran at different times under
different settings, so they are not ranked against each other. Click a row/run to open its
**Run detail**.

### Live ("/live")
The real-time view. It shows:
- A **collective activity feed** — every decision and trade across all running agents,
  newest first, so you can watch the whole fleet without opening each one.
- Which agents are **running** (thinking now) or **idle** (asleep between checks).
- Your **wallet** — balances and open positions — plus actions to **redeem** a settled
  position or **liquidate** one.
- The **sidecar / chain access** controls: start or stop the connection to the blockchain,
  pick the network, and toggle whether real trades are allowed.

### Trade: New agent ("/configure")
Build an agent from scratch: pick an **archetype** (its strategy style), set its risk and
trading knobs, **validate** the config, optionally **save** it to your Library, and
**launch** it — either as a one-shot **run** or as a **continuous** (watch) agent.

### Trade: Saved setups ("/library")
Your saved configurations. Open one to review it, relaunch it, or delete it. The list is
ordered by **Last run**, most recent first; configs that never ran come last, by name.
Editing a config makes it a new config, so it shows "never" until it runs again.

### Run detail ("/runs/:id")
Everything about a single run: the step-by-step **trajectory** (what the agent saw, what it
decided, and why), the trades it placed, the performance **metrics**, and the **equity** and
**calibration** charts. Open a trajectory step to see the market (its title links to the
Delphi market, its address to the block explorer) and **agent's odds**: the probability the
agent gave each outcome, next to the market's price at that moment and the gap between them.
Each step also shows the model cost the provider reported. Very small costs are shown in
full (for example $0.000012), "$0" means the provider reported no charge, and "cost not
reported" means the provider sent no cost for that step.

## Glossary (the words on screen)

- **Agent** — one AI trader defined by a configuration (a strategy + risk limits + a model).
- **Archetype** — the agent's strategy style. Five ship today:
  - *default* — neutral trader; starts from the market price, bets only on an edge it can
    explain, sizes each bet to its confidence, and otherwise holds (start here).
  - *active_trader* — trades readily; low edge bar; prefers a clear trade over endless holds
    (this was called *base*).
  - *single_market_analyst* — focuses on the best single opportunity; acts readily (greedy).
  - *research_value* — conservative; demands a bigger edge before betting; trades less often.
  - *plan_execute* — spreads bets across several markets (diversifying).
- **Market** — a question with possible outcomes (often Yes/No) you can buy shares in. A
  winning share pays out about 1 USDC; a losing share pays 0.
- **USDC** — the dollar-pegged stablecoin used to size trades (think "$1 ≈ 1 USDC").
- **Edge / edge threshold** — *edge* is the gap between the agent's own estimated probability
  and the market's implied price. **edge_threshold** is the minimum edge required before the
  agent will trade. Higher = pickier (holds more); lower = trades more often. If an agent
  "only ever holds," lowering its edge threshold makes it act.
- **Implied probability** — what the market price says the odds are (e.g. a 0.70 price ≈ a
  70% implied chance).
- **P&L (profit & loss)** — money made or lost. *Realized* P&L counts bets that have settled;
  on paper runs it's simulated, on live runs it's real.
- **Win rate** — wins over settled bets: of the trades whose market has resolved, the share
  that picked the winning outcome. Open bets don't count yet, and a position sold before the
  market resolved is neither a win nor a loss. Trade's list and the run page show it the same way,
  e.g. 78% (21/27 settled).
- **Max drawdown** — the largest peak-to-trough drop in value during a run; a measure of how
  rough the ride was. Smaller is steadier.
- **Sharpe-style return** — return divided by how bumpy it was (volatility). Higher means more
  reward per unit of risk. It's "-style" because it's a simplified version of the finance ratio.
- **Brier score** — measures how good the agent's stated probabilities were. It compares each
  predicted probability to what actually happened. **Lower is better** (0 is perfect, 0.25 is
  what you'd get by always guessing 50/50).
- **Calibration (plot)** — checks whether confidence matches reality: of all the times the
  agent said "70%," did about 70% actually happen? A well-calibrated agent's points sit near
  the diagonal line. The plot appears once enough bets have settled.
- **Paper vs Live** — simulated fills vs real on-chain orders (see top section).
- **Testnet vs Mainnet** — practice chain with play money vs the real chain with real money.
- **Fleet** — several agents running at once. Multiple agents may trade live through one
  wallet; the sidecar serializes state-changing transactions so signer/nonce sequences do
  not overlap.
- **One-shot run vs Continuous (watch) mode** — a *run* evaluates once and stops. A
  *continuous* agent stays awake and re-checks whenever a watched market's price moves enough
  or a timer elapses, so it reacts to changes over time.
- **Sidecar** — the helper service that actually talks to the blockchain. The dashboard needs
  it **up** (started) to read live wallet data or place trades. You start/stop it on the Live
  page; a status badge shows healthy / starting / offline.
- **Slippage** — how much worse than quoted a fill is allowed to be before the trade is
  abandoned.

## Risk & trading knobs (in a config)

- **edge_threshold** — minimum edge to act (see glossary).
- **max_trade_usdc** — the most USDC a single trade may use.
- **max_position_per_market_usdc** — the most total USDC held in one market.
- **max_buys** (on screen: "**Max buys / evaluation**") — turnover cap on filled
  buys in one `runner.run` evaluation. Continuous agents reset it on every wake. Sells do
  not consume or replenish it. Set **-1 for unlimited**. (`0` means no buys.)
- **max_sells** (on screen: "**Max sells / evaluation**") — cap on filled sells in
  one evaluation. Defaults to **-1 (unlimited)** so exiting a bad position is not blocked.
  Legacy YAML `max_trades` is accepted as an alias for `max_buys`.
- **max_open_markets** — how many distinct markets may have positive shares at once.
  Defaults to **-1 (unlimited)** for backward compatibility. Multiple outcomes in one
  market use one slot; fully exiting every outcome frees that slot. Adding to a market
  already held does not need a new slot.
- **slippage_pct** — allowed slippage on the fill price.
- **market_selection** — which markets the agent looks at: a *filter* (categories, keywords,
  sort order, markets shown per decision) or an *explicit* list of market IDs.
  - **categories** — leave empty for all Delphi categories, or pick among Crypto/Web3
    (`crypto`), Culture, Economics, Finance, Miscellaneous, Politics, Sports, Tech.
  - **keywords** — optional but strict; if set, ONLY markets whose question matches a keyword
    are shown (matches outside selected categories are still allowed).
  - **order_by** — prioritize by a mix of liquidity and closing soon (default: alternates the
    most liquid and the soonest-closing markets), high liquidity only, most recently created,
    or closing soon only. Markets that close within 15 minutes are never shown.
  - **limit** — prompt breadth: how many markets the agent sees each decision after
    filtering and ranking. It is not a position/open-market limit.
  - Agents only see markets with verifiable settlement. This isn't a dashboard setting; a
    hand-written YAML can still set `verifiable` (false = legacy only, null = both).

Size limits only **shrink** a trade to fit, never grow it. Transaction and
open-market limits reject actions that are not permitted.

## New agent steps

**New agent** is a numbered, seven-step form with a progress bar at the top; any step
can be clicked at any time, and Back / Next move between them. Rarely-changed knobs sit under
"**More options**" inside their step. Everything has sensible defaults.

1. **Agent** — agent name and archetype (with "New archetype").
2. **Network & money** — network (testnet / mainnet), mode (paper / live), paper starting cash,
   and the real-money acknowledgement on mainnet.
3. **Markets** — categories, keywords to prioritize, prioritize markets by, markets shown per
   decision (what it trades).
4. **Trading rules** — max trade, max position per market, max buys / sells per evaluation, max
   open markets, minimum edge to trade (edge threshold); slippage under More options.
5. **Schedule** — cadence (one-shot / run for X hours / continuous), max steps per evaluation
   (1-30, default 10), and for continuous agents max evaluations (default 6), stop after hours
   (default 4, at most 24), the re-evaluate timer and price-move trigger, the session spend
   cap (default $25, at most $500) and stop when idle (default 3 evaluations in a row without
   a trade). Continuous agents need a finite max open markets.
6. **Model & memory** — model, web search, memory, and the required max model spend per
   evaluation (default $5, at most $100); temperature, max tokens (at most 16,000) and the
   web-search limits (results per search 1-10, total results, searches per model call,
   search on position reviews) under More options. The memory comparison is disabled.
7. **Review & launch** — a cost estimate (about how much the launch will spend on model
   calls, the most it can spend, and warnings for costly settings), then a summary of every
   step with Edit links; Validate, Save to library, Launch. Steps with a problem are marked ⚠
   in the bar and the summary. A launch that can spend more than $25 asks you to type SPEND.

Model spend is capped per evaluation, per continuous session, and per day across all agents
(the daily cap is set on the server with `HARNESS_DAILY_SPEND_USD`, default $50, and cannot
be changed from the dashboard). Each cap is checked before every model call. The Live and
The Trade list shows spend against the caps, and a run that reached one shows `spend_cap_run`,
`spend_cap_session` or `spend_cap_day` as its stop reason. A run also stops before its first
model call with `markets_unpriced` when the SDK cannot price most of the listed markets.

- **Max steps** (on screen: "**Max steps / evaluation (−1 = unlimited)**") — how many times the agent repeats
  its think-and-act loop **in a single run** (default 20). Each step is one full cycle: look at the
  markets, ask the AI model for a decision, then buy, sell, or hold. So Max steps is the most "thinking
  turns" (and AI calls) one run is allowed — the agent may trade, hold, or re-examine across these
  steps, and the run ends once they're used up. It is **not** the number of trades (a step can
  decide to hold and trade nothing) — that's **max_buys** / **max_sells**. A non-retryable
  risk-policy rejection ends the evaluation rather than spending unbounded model calls on the
  same impossible action. For a one-shot run Max steps is otherwise the hard ceiling; for a
  continuous (watch) agent it caps the work done **each time it wakes**, and the agent then wakes
  again later. Raise it to let an agent reconsider more within one run; lower it to keep runs short
  and cheap.
- **Minimum edge to trade** (edge threshold) — minimum edge before the agent acts (see the glossary); lower it if an agent
  only ever holds.
- **Temperature** — how much randomness/creativity the AI model uses (lower = steadier and more
  repeatable, higher = more varied).
- **Max tokens** — the size budget for the model's reply; raising it allows longer reasoning.
- **Model identifier** — which model to use; left blank it falls back to the server default.
- **Re-evaluate every (seconds)** / **Price-move trigger** — *continuous (watch) agents only* — how
  often to wake on a timer, and how big a market price move wakes the agent early.

The **Markets** step (**Categories**, **Keywords to prioritize**, **Prioritize markets by**,
**Markets shown per decision**) controls which markets enter each decision.

## Mainnet & safety

Mainnet + live spends real money, so it's gated on purpose:
- You must explicitly acknowledge it (**mainnet_ack**) for a live mainnet run.
- The dashboard makes you **type `MAINNET`** before launching and shows mainnet in **red**.
- Real trades must be separately allowed before the chain will accept them.
- A "REAL MONEY" banner and balance warnings appear in checks.
Paper-on-mainnet is safe — it reads real market data but never places an order.

## Common how-tos

1. **Launch a quick, safe test agent.** Go to **New agent**, pick an archetype,
   leave the defaults (testnet + paper), click validate, then launch as a one-shot run.
   Watch it on **Live**, then open it from **Trade** to see metrics.
2. **Make an agent that "only holds" actually trade.** Lower its **edge_threshold** in
   **New agent** (it's being too picky), and check that your **market_selection**
   includes open markets.
3. **Keep an agent reacting over time.** Launch it as **continuous** (watch) instead of a
   one-shot run.
4. **See live wallet positions or place a real trade.** On **Live**, make sure the
   **sidecar** is started (status healthy) and the right network is selected.
5. **Redeem a settled position.** On **Live**, find the position in your wallet and use the
   Redeem button after the market resolves. While the dashboard API is running it also
   **periodically settles** filled trades whose markets have resolved on-chain (default ~60s).
   Clicking **Refresh settlement** on a run does the same on demand —
   markets that are still open stay pending until they resolve on-chain.
6. **Understand a red "mainnet" chip.** You're connected to the real-money chain. Switch to
   testnet on **Live** if you only meant to practice.
7. **Compare models or strategies.** Start a **Benchmark**: it gives every contestant the
   same markets, prices and rules, which separate Trade agents never have. Trade's list
   shows each agent's own win rate and last P&L, but those are not a fair comparison.
8. **"Launch was blocked because the sidecar isn't running."** An agent can't reach the
   markets without the **sidecar** (chain connection) up, so launching is blocked until it
   is. Click **Go to Start sidecar** in the error (or go to **Live** and find **Sidecar
   (chain access)**), click **Start sidecar** (wait for the status to read healthy), then
   return to **New agent** and launch again.

## What the assistant can and cannot do

The guide can **explain** anything on the dashboard and **walk you through** where to click.
It **cannot** act for you — it cannot launch runs, place or cancel trades, move funds, start
or stop the sidecar, or change any setting. When you ask it to "do" something, it will tell
you exactly where on the dashboard to do it yourself.
