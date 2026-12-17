# Leaderboard & local competition

A site showing **N agents** (your choice — everything scales with the count) racing on the same
Delphi markets: a portfolio-value-over-time hero chart (one line per agent, avatar at each live tip)
and clickable per-agent detail cards (run config, open positions, P&L/metrics, recent reasoning).
The board has a light/dark toggle.

`harness leaderboard-serve` is a **guided local competition host**: you can stand up a whole
competition — credentials, a roster of agents, the sidecar, the trading daemons — **from the
browser**, no hand-edited manifests or per-agent CLI steps. The same site renders the standings.

There are three ways to drive it:

- **[A] Guided setup (recommended)** — serve the site, open it, and a wizard walks you from
  credentials → a roster of agents → a live board. The agents trade in the background.
- **[B] Offline preview** — seed fake-but-realistic history and look at the board in a minute, no
  wallets or sidecar. Good for a demo or for working on the UI.
- **[C] Manual multi-wallet competition (advanced — dormant)** — drive everything from the CLI: a
  wallet manifest, a sidecar pool, and a continuous fleet for **several concurrent live traders**, each
  on its own wallet/sidecar. **Disabled by default** (`batch.ALLOW_MULTI_LIVE = False`, since Delphi has
  no sub-wallets); kept as an extension seam.

---

## [A] Guided setup (recommended)

```bash
# build the UI once (skip if services/leaderboard-ui/dist already exists)
cd services/leaderboard-ui && npm install && npm run build && cd ../..

# serve the guided competition host on http://127.0.0.1:8100
uv run --extra dashboard harness leaderboard-serve --db data/leaderboard.db
```

Open the URL. The page reads `GET /api/competition/status` and shows you exactly the step you're on:

1. **Credentials** — if none are set, a wizard collects your Delphi API key + wallet private key
   (testnet and/or mainnet) and your OpenRouter LLM key, with a **Test** button per network that
   probes the key before you save. You can mint a throwaway testnet wallet in-page. Secrets are
   write-only from the browser's side: they're POSTed, the server persists them to
   `data/credentials.json` (0600, git-ignored) and sets `os.environ`, and the fields render empty on
   reopen. A key saved here is used from then on, also after a restart; `.env` and the shell
   supply only the names nobody has saved here. The exceptions are `ALLOW_MAINNET` and the two
   wallet private keys: if `.env` and the dashboard disagree on one of them, mainnet trading is
   off (or that wallet is unset) until they match, and the Credentials page says so.
2. **Roster** — first pick the **fleet-wide settings** (one "Competition settings" card): the
   **network** (`testnet`/`mainnet`) and **starting capital** that apply to *every* agent, so the race
   is a fair, single-chain comparison. Then add agents and, per agent, pick a model, an archetype
   (`single_market_analyst` / `research_value` / `plan_execute`), mode (`paper`/`live`), and trade
   sizing (max-trade default **$100**, max-position-per-market default **$500**; **Advanced** has edge
   threshold + max trades). At most **one** agent may be `live`; the rest run paper.
3. **Board** — once you launch, the gate flips to the standings and stays there on reload.

Launching (`POST /api/competition/launch`) takes the fleet-level **network**, **mainnet_ack**, and
**starting_capital_usdc** and stamps them onto every agent (so a mixed-chain roster is impossible),
then validates the roster (distinct agent names; **≤1-live**; a mainnet live agent must carry
`mainnet_ack: true`), brings the single host-managed sidecar up on that network, and — if there's a
live agent — **refuses the launch (400) unless its wallet has ETH for gas and holds at least the fleet
starting capital** (a fair-start guard, checked up front instead of letting the daemon die at its first
wake). It then writes each agent's
config to `configs/leaderboard/` (git-ignored, so a serve restart **resumes** rather than orphans),
then starts **one detached `harness watch` daemon per agent** (PID/log under `data/agents/<name>.pid`)
plus the **settle/mark daemon** that keeps the lines moving between trades. Per-agent daemons mean the
board can **Stop all** and stop/start agents **individually** — a single `run-batch --watch` process
couldn't.

From the board you can stop everything (`POST /api/competition/stop`) or start/stop one agent
(`POST /api/competition/agents/{name}/start|stop`); the roster YAML is kept either way.

> **One live agent** needs nothing extra — it trades on the host-managed sidecar; every other agent
> runs paper. Running **several live agents at once** is intentionally disabled for now (Delphi has no
> sub-wallets), and the guided UI no longer exposes it. The machinery is preserved as a dormant seam —
> see **[C]**, which requires flipping `batch.ALLOW_MULTI_LIVE`.

---

## [B] Offline preview (no wallets, no sidecar)

```bash
# seed N agents with mark-to-market history (same schema a real run writes)
uv run python scripts/demo_leaderboard.py --agents 6 --db data/demo/leaderboard.db

# serve the board on http://127.0.0.1:8100
uv run --extra dashboard harness leaderboard-serve --db data/demo/leaderboard.db
```

A seeded DB already has runs, so the gate treats the roster as existing and takes you straight to the
board — setup is skipped. Fake and real data render identically (it's the same schema), so this is a
faithful preview of the live site.

---

## [C] Manual multi-wallet competition (advanced — dormant seam)

> ⚠️ **Disabled by default.** Concurrent live traders are gated off by `batch.ALLOW_MULTI_LIVE`
> (default **False**) because Delphi has no sub-wallets yet. With the flag off, `resolve_modes` rejects
> any roster with more than one live agent regardless of `wallet` labels. This whole section is the
> **dormant extension path**: it only applies once you set `batch.ALLOW_MULTI_LIVE = True` (and it's
> what to re-enable when sub-wallets land). The code — the `wallet` field, the manifest, per-wallet
> client routing, and the wallet-manifest-aware `harness watch` — is all still present and exercised by
> tests (with the flag flipped) so the seam doesn't rot.

The CLI path, for **several concurrent live traders**: **N agents = N wallets = N sidecars = N
configs**, all writing to **one shared leaderboard DB**. The walk-through uses **4** agents
(`agent-1`…`agent-4`); use any count. (The guided setup in **[A]** automates the single-sidecar case;
this is what you reach for when you need a pool.)

### 1. Declare the wallets (manifest)

Each agent trades its own wallet through its own sidecar (one process, one port). The manifest maps a
config's `wallet:` **label** to that sidecar's `base_url` + network. **Secrets never go here** — only
label → base_url/network.

```bash
cp configs/wallets.example.yaml configs/wallets.yaml   # configs/wallets.yaml is git-ignored
```

```yaml
# configs/wallets.yaml — one entry per competitor, each on its own port
agent-1: { base_url: http://127.0.0.1:8787, network: testnet }
agent-2: { base_url: http://127.0.0.1:8788, network: testnet }
agent-3: { base_url: http://127.0.0.1:8789, network: testnet }
agent-4: { base_url: http://127.0.0.1:8790, network: testnet }
```

### 2. Provide the per-wallet keys (env, never the manifest)

Each sidecar reads its own private key from its own process env. Naming convention: the label
upper-cased, non-alphanumerics → `_`, suffixed `_WALLET_PRIVATE_KEY` (and optional `_API_KEY`). So
`agent-1` → `AGENT_1_WALLET_PRIVATE_KEY`.

```bash
cp deploy/wallet-keys.example.env deploy/wallet-keys.env   # git-ignored; fill in real keys
# (generate a throwaway testnet key with:  openssl rand -hex 32  — prefix it 0x)
```

```bash
# deploy/wallet-keys.env
export AGENT_1_WALLET_PRIVATE_KEY=0x…
export AGENT_2_WALLET_PRIVATE_KEY=0x…
export AGENT_3_WALLET_PRIVATE_KEY=0x…
export AGENT_4_WALLET_PRIVATE_KEY=0x…
# optional, only if a wallet uses a different Delphi API key:
# export AGENT_1_API_KEY=…
```

### 3. Start the sidecar pool (one sidecar per wallet)

`deploy/leaderboard_pool.py` reads the manifest for ports + the sourced env for keys, and starts the
sidecar once per wallet. `--allow-trades` is required for real fills (testnet); add `--allow-mainnet`
for real mainnet money.

```bash
source deploy/wallet-keys.env
python deploy/leaderboard_pool.py start --allow-trades   # add --allow-mainnet for mainnet wallets
python deploy/leaderboard_pool.py status                 # which sidecars are alive
python deploy/leaderboard_pool.py stop                   # SIGTERM the whole pool
```

### 4. Write one config per agent

Each competitor is a normal harness config with three competition-specific things: a **distinct
`agent.name`** (the leaderboard groups by it), a **`wallet:` label** matching a manifest entry, and
**`mode: live`** so it actually trades. Set `risk.starting_capital_usdc` to make **% return
comparable** across agents (a live run snapshots the wallet's actual USDC at start; default 10000).
Put them all in one directory, e.g. `configs/leaderboard/`.

```yaml
# configs/leaderboard/agent-1.yaml  (and agent-2.yaml … agent-4.yaml, one per wallet)
agent: { name: "value-hunter" }     # MUST be unique per agent
wallet: "agent-1"                   # MUST match a configs/wallets.yaml label
network: "testnet"
mode: "live"                        # real on-chain trades (mainnet+live also needs mainnet_ack: true)
model:
  provider: "openrouter"
  model_identifier: null            # uses OPENROUTER_MODEL
scaffold:
  archetype: "research_value"       # vary archetype/params across agents for differentiated behaviour
  params: { edge_threshold: 0.08 }
risk:
  starting_capital_usdc: 1000       # comparable % return across the fleet
  max_trade_usdc: 2.0
  max_position_per_market_usdc: 5.0
memory: {}                          # optional: agents learn from settled bets
watch: { timer_seconds: 3600, price_move_points: 0.05 }   # continuous re-evaluation cadence
```

> With `batch.ALLOW_MULTI_LIVE = True`, per-wallet isolation lifts the global **≤1-live-trader** guard
> to **per-wallet**: every agent can be `mode: live` concurrently, as long as no two live agents share
> a `wallet` label. A live agent whose label is missing from the manifest is rejected. `harness watch`
> is wallet-manifest-aware, so each live agent's daemon routes to its own sidecar. (With the flag at its
> default **False**, the second live agent is rejected up front regardless of labels.)

### 5. Preflight every wallet

```bash
uv run --env-file .env harness doctor --fleet --configs-dir configs/leaderboard
```

Checks each wallet's sidecar health, funding, and (for mainnet) the real-money advisories — matched to
each agent's config by its `wallet` label.

### 6. Run the fleet continuously into the leaderboard DB

One daemon, one watcher per agent, each trading its own wallet and writing an equity snapshot per
step. **Point `--db` at the leaderboard DB** — that's the shared source the site reads.

```bash
uv run --env-file .env harness run-batch --watch \
    --configs-dir configs/leaderboard --db data/leaderboard.db

uv run --env-file .env harness run-batch --status     # running?
uv run --env-file .env harness run-batch --stop        # SIGTERM all watchers
```

### 7. Keep the lines moving between settlements

The runner only snapshots when an agent wakes. The leaderboard daemon settles newly-resolved markets
and re-marks every agent's open positions to fresh spot on a timer, so equity lines move even when no
one traded. Reads are wallet-agnostic — point it at any one pool sidecar.

```bash
uv run --env-file .env harness leaderboard-daemon --db data/leaderboard.db \
    --sidecar-url http://127.0.0.1:8787        # start (detached)
uv run --env-file .env harness leaderboard-daemon --status --db data/leaderboard.db
uv run --env-file .env harness leaderboard-daemon --stop   --db data/leaderboard.db
```

### 8. Serve the board

`leaderboard-serve` mounts the API plus the built `services/leaderboard-ui/dist`. Build the UI once
(if `dist/` is missing the command still runs, but serves API-only):

```bash
cd services/leaderboard-ui
npm install
npm run gen:types     # only needed if the public API changed (regenerates TS types from openapi.json)
npm run build         # -> services/leaderboard-ui/dist
cd ../..

uv run --extra dashboard harness leaderboard-serve --db data/leaderboard.db \
    --host 0.0.0.0 --port 8100
```

Because the roster already has runs, the served site goes straight to the board.

---

## Detachable bundle

The whole leaderboard is a **detachable bundle**: delete `harness/leaderboard/` +
`services/leaderboard-ui/` + the two `cli.py` registrations and the rest of the harness is
unaffected. The dependency rule is one-way — **leaderboard → core only; core never imports
`harness.leaderboard`.**

> Note on exposure: `leaderboard-serve` is a **local, writable** host (credentials wizard + roster
> builder + the trading control plane), intended to run on your machine — not a public deployment. If
> you ever need a public, read-only variant, mount only the read + leaderboard routers in a separate
> app factory.

## Help

If you need any help after launching the site, the bottom-right corner has a button that connects you
with an LLM that can answer questions based on its given context.
