import { useEffect, useState } from "react";
import { api } from "./api";
import { ErrorBox } from "./components/common";
import type { CredentialsRequest, CredentialsStatus } from "./types";

/**
 * In-dashboard credential setup. Lets a user enter their Delphi API key + wallet private key
 * (testnet and/or mainnet) and an LLM key (OpenRouter) without hand-editing
 * `.env`. Secrets are write-only from the UI's perspective: we POST them, the server persists +
 * returns booleans, and the fields render empty on reopen (never pre-filled with a stored secret).
 *
 * Each network has a "Test" button that probes the API key against the Delphi REST API (the
 * programmatic form of FUNDING.md's `curl -H X-API-Key .../markets`). Save refuses unless at
 * least one of testnet/mainnet has working credentials — verifying on the spot if you haven't.
 *
 * Used in two places: the LaunchGate (when preflight is not_configured/invalid) and a Settings
 * modal on the Live page. `onSaved` fires after a successful save so the caller can re-run
 * preflight / reload the network selector.
 */
// 64 hex chars, with an optional 0x prefix — the SDK accepts a private key either way
// (MetaMask exports it without 0x), so don't force the prefix.
const WALLET_RE = /^(?:0x)?[0-9a-f]{64}$/i;
const isWalletKey = (s: string) => WALLET_RE.test(s.trim());

const PORTAL = {
  testnetApi: "https://delphi-api-access.gensyn.ai/",
  mainnetApi: "https://api-access.delphi.fyi",
  sepoliaFaucet: "https://cloud.google.com/application/web3/faucet/ethereum/sepolia",
};

// Agents reason through OpenRouter, the only supported LLM key.
const provider = "openrouter";
const LLM = { label: "OpenRouter", portal: "https://openrouter.ai/", placeholder: "sk-or-…" };

type Net = "testnet" | "mainnet" | typeof provider;
type TestState = { ok: boolean; status: string; detail: string };

function TestOutcome({ t }: { t: TestState | null }) {
  if (!t) return null;
  return t.ok ? (
    <div className="okbox">✓ {t.detail}</div>
  ) : (
    <div className="errorbox">✗ {t.detail}</div>
  );
}

export function CredentialSetup({
  initialNetwork,
  onSaved,
  onClose,
}: {
  initialNetwork?: string;
  onSaved: () => void;
  onClose?: () => void;
}) {
  const [status, setStatus] = useState<CredentialsStatus | null>(null);
  const [llmKey, setLlmKey] = useState("");
  const [testnetApiKey, setTestnetApiKey] = useState("");
  const [testnetWalletKey, setTestnetWalletKey] = useState("");
  const [mainnetOpen, setMainnetOpen] = useState(initialNetwork === "mainnet");
  const [mainnetApiKey, setMainnetApiKey] = useState("");
  const [mainnetWalletKey, setMainnetWalletKey] = useState("");
  // null = not touched. The box then shows the current setting and a save leaves it alone;
  // it used to start unticked, so saving any other field switched real-money trading off.
  const [allowMainnet, setAllowMainnet] = useState<boolean | null>(null);
  const [fundingOpen, setFundingOpen] = useState(false);

  // Per-target credential-test verdicts (null = untested; cleared when the API key changes).
  const [llmTest, setLlmTest] = useState<TestState | null>(null);
  const [testnetTest, setTestnetTest] = useState<TestState | null>(null);
  const [mainnetTest, setMainnetTest] = useState<TestState | null>(null);
  const [testingNet, setTestingNet] = useState<Net | null>(null);
  const [verifying, setVerifying] = useState(false);

  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const [msg, setMsg] = useState<string | null>(null);
  const [confirming, setConfirming] = useState(false);
  const [confirmText, setConfirmText] = useState("");

  useEffect(() => {
    api
      .credentialsStatus()
      .then(setStatus)
      .catch(() => setStatus(null));
  }, []);

  const llmConfigured = !!status?.openrouter_configured;

  // Client-side format check for instant feedback (the server is authoritative).
  const testnetWalletBad = testnetWalletKey.length > 0 && !isWalletKey(testnetWalletKey);
  const mainnetWalletBad = mainnetWalletKey.length > 0 && !isWalletKey(mainnetWalletKey);
  const mainnetArmed = allowMainnet ?? !!status?.mainnet_allowed;
  // Turning ALLOW_MAINNET on (arming real money) requires the typed-MAINNET confirm.
  const armingMainnet = mainnetOpen && allowMainnet === true && !status?.mainnet_allowed;

  const anyBusy = busy || verifying || testingNet !== null;
  // A target can be tested when there's an API key to probe — the one being typed, or the one
  // already configured (the endpoint falls back to the stored key when none is sent).
  const llmTestable = !!llmKey.trim() || llmConfigured;
  const testnetTestable = !!testnetApiKey.trim() || !!status?.testnet_configured;
  const mainnetTestable =
    (mainnetOpen && !!mainnetApiKey.trim()) || !!status?.mainnet_configured;

  // The API key to send for a probe: the typed value, else undefined → test the stored one.
  function keyToSend(net: Net): string | undefined {
    if (net === "testnet") return testnetApiKey.trim() || undefined;
    if (net === "mainnet") return mainnetOpen && mainnetApiKey.trim() ? mainnetApiKey.trim() : undefined;
    return llmKey.trim() || undefined;
  }

  function setTest(net: Net, v: TestState | null) {
    if (net === "testnet") setTestnetTest(v);
    else if (net === "mainnet") setMainnetTest(v);
    else setLlmTest(v);
  }

  async function runTest(net: Net): Promise<TestState> {
    setTestingNet(net);
    setErr(null);
    try {
      const r = await api.testCredentials(net, keyToSend(net));
      const st: TestState = { ok: r.ok, status: r.status, detail: r.detail };
      setTest(net, st);
      return st;
    } catch (e) {
      const st: TestState = {
        ok: false,
        status: "error",
        detail: e instanceof Error ? e.message : String(e),
      };
      setTest(net, st);
      return st;
    } finally {
      setTestingNet(null);
    }
  }

  // Reason text for a failed probe set, given the kind of credential.
  function failReason(results: TestState[], kind: "llm" | "network"): string {
    const has = (s: string) => results.some((r) => r.status === s);
    if (kind === "llm") {
      const name = LLM.label;
      if (has("invalid")) return `${name} rejected your LLM key — double-check it.`;
      if (has("unreachable")) return `Couldn't reach ${name} to verify your LLM key — check your connection.`;
      return `Test your ${name} key before saving.`;
    }
    if (has("invalid")) return "The Delphi API rejected those credentials — double-check the API key.";
    if (has("unreachable")) return "Couldn't reach the Delphi API to verify — check your connection and try again.";
    return "Test at least one network's credentials successfully before saving.";
  }

  // Save requires BOTH: a working LLM key (the agent can't reason without it) AND at least one
  // working Delphi network. Reuse cached passes; otherwise probe what's available in parallel.
  async function ensureVerified(): Promise<{ ok: boolean; reason: string }> {
    const llmDone = !!llmTest?.ok || (!llmTestable && llmConfigured);
    const netCandidates: Net[] = [];
    if (testnetTestable) netCandidates.push("testnet");
    if (mainnetTestable) netCandidates.push("mainnet");

    if (!llmDone && !llmTestable) {
      return { ok: false, reason: `Enter your ${LLM.label} API key — the agent needs it to run.` };
    }
    if (!(testnetTest?.ok || mainnetTest?.ok) && netCandidates.length === 0) {
      return { ok: false, reason: "Enter at least one network's API key (testnet or mainnet)." };
    }

    setVerifying(true);
    try {
      let llmResults: TestState[] = [];
      let netResults: TestState[] = [];
      await Promise.all([
        llmDone ? Promise.resolve() : runTest(provider).then((r) => { llmResults = [r]; }),
        testnetTest?.ok || mainnetTest?.ok
          ? Promise.resolve()
          : Promise.all(netCandidates.map((n) => runTest(n))).then((rs) => { netResults = rs; }),
      ]);
      const llmOk = llmDone || llmResults.some((r) => r.ok);
      const netOk = !!(testnetTest?.ok || mainnetTest?.ok) || netResults.some((r) => r.ok);
      if (llmOk && netOk) return { ok: true, reason: "" };
      return { ok: false, reason: !llmOk ? failReason(llmResults, "llm") : failReason(netResults, "network") };
    } finally {
      setVerifying(false);
    }
  }

  function buildBody(): CredentialsRequest {
    const body: CredentialsRequest = {};
    if (llmKey.trim()) body.openrouter_api_key = llmKey.trim();
    if (testnetApiKey.trim()) body.testnet_api_key = testnetApiKey.trim();
    if (testnetWalletKey.trim()) body.testnet_wallet_key = testnetWalletKey.trim();
    if (mainnetOpen) {
      if (mainnetApiKey.trim()) body.mainnet_api_key = mainnetApiKey.trim();
      if (mainnetWalletKey.trim()) body.mainnet_wallet_key = mainnetWalletKey.trim();
      if (allowMainnet !== null) body.allow_mainnet = allowMainnet; // only when the box was changed
    }
    return body;
  }

  async function onSaveClick() {
    setErr(null);
    setMsg(null);
    if (testnetWalletBad || mainnetWalletBad) {
      setErr("A wallet private key must be 64 hex characters (a 0x prefix is optional).");
      return;
    }
    const verdict = await ensureVerified();
    if (!verdict.ok) {
      setErr(verdict.reason);
      return;
    }
    if (armingMainnet) {
      setConfirming(true);
      return;
    }
    void doSave();
  }

  async function doSave() {
    setBusy(true);
    setErr(null);
    setMsg(null);
    try {
      const r = await api.saveCredentials(buildBody());
      setStatus(r.status);
      setMsg("Credentials saved.");
      // Clear the secret fields — they're write-only and shouldn't linger in the DOM.
      setTestnetApiKey("");
      setTestnetWalletKey("");
      setMainnetApiKey("");
      setMainnetWalletKey("");
      setLlmKey("");
      setAllowMainnet(null);
      onSaved();
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  }

  async function generateWallet() {
    setErr(null);
    try {
      const r = await api.generateTestnetWallet();
      setTestnetWalletKey(r.wallet_key);
      setMsg("Generated a throwaway testnet wallet — Save, then start the sidecar to see its address.");
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    }
  }

  const check = (ok?: boolean) =>
    ok ? <span className="badge badge-ok">configured</span> : <span className="badge badge-muted">not set</span>;

  return (
    <div className="card" style={{ width: "min(560px, 100%)", textAlign: "left" }}>
      <div className="toolbar">
        <h3 style={{ margin: 0 }}>Set up credentials</h3>
        <span className="spacer" />
        {onClose ? (
          <button className="btn" onClick={onClose}>
            Close
          </button>
        ) : null}
      </div>
      <p className="subtitle">
        Enter your keys here instead of editing <span className="mono">.env</span>. They're stored
        locally (git-ignored, <span className="mono">data/credentials.json</span>, 0600) and never
        sent anywhere but this dashboard. Saving needs a working <b>LLM</b> key (OpenRouter)
        and at least one <b>network</b> — use the Test buttons.
      </p>

      {/* LLM — required: the agent can't reason without it */}
      <div className="field">
        <label>OpenRouter — the model your agents reason with, required</label>
        <p className="subtitle" style={{ marginTop: 4 }}>
          One OpenRouter key runs any model it lists (Anthropic, OpenAI and others), with web
          search and spend tracking.
        </p>
      </div>
      <div className="field">
        <label>
          {LLM.label} API key {status ? check(llmConfigured) : null} (
          <a href={LLM.portal} target="_blank" rel="noreferrer">get one</a>)
        </label>
        <input
          type="password"
          value={llmKey}
          placeholder={llmConfigured ? "•••••• (set — leave blank to keep)" : LLM.placeholder}
          onChange={(e) => {
            setLlmKey(e.target.value);
            setLlmTest(null); // a new key invalidates the last verdict
          }}
        />
        <div className="toolbar" style={{ marginTop: 6 }}>
          <span className="spacer" />
          <button
            type="button"
            className="btn"
            disabled={!llmTestable || anyBusy}
            onClick={() => void runTest(provider)}
            title={`Check the key works against ${LLM.label} (read-only — spends no tokens)`}
          >
            {testingNet === provider ? "Testing…" : "Test key"}
          </button>
        </div>
        <TestOutcome t={llmTest} />
      </div>

      {/* Testnet */}
      <div className="card" style={{ marginTop: 10 }}>
        <div className="stat-label">
          Testnet {status ? check(status.testnet_configured) : null}
        </div>
        <p className="subtitle" style={{ marginTop: 4 }}>
          A free practice chain — fake money, nothing at risk. Start here.
        </p>
        <div className="field" style={{ marginTop: 6 }}>
          <label>
            API key (<a href={PORTAL.testnetApi} target="_blank" rel="noreferrer">delphi-api-access.gensyn.ai</a>)
          </label>
          <input
            type="password"
            value={testnetApiKey}
            placeholder={status?.testnet_configured ? "•••••• (set — leave blank to keep)" : "testnet API key"}
            onChange={(e) => {
              setTestnetApiKey(e.target.value);
              setTestnetTest(null); // a new key invalidates the last verdict
            }}
          />
        </div>
        <div className="field">
          <label>Wallet private key (64 hex chars, 0x optional — a throwaway is fine on testnet)</label>
          <input
            type="password"
            value={testnetWalletKey}
            placeholder="0x…"
            onChange={(e) => setTestnetWalletKey(e.target.value)}
          />
          {testnetWalletBad ? <ErrorBox message="Must be 64 hex characters (0x prefix optional)." /> : null}
        </div>
        <div className="toolbar" style={{ gap: 8 }}>
          <button type="button" className="btn" disabled={anyBusy} onClick={() => void generateWallet()}>
            Generate throwaway testnet wallet
          </button>
          <span className="spacer" />
          <button
            type="button"
            className="btn"
            disabled={!testnetTestable || anyBusy}
            onClick={() => void runTest("testnet")}
            title="Check the API key works against the Delphi testnet API"
          >
            {testingNet === "testnet" ? "Testing…" : "Test credentials"}
          </button>
        </div>
        <TestOutcome t={testnetTest} />
      </div>

      {/* Mainnet (collapsed, red) */}
      <button
        type="button"
        className="advanced-toggle"
        aria-expanded={mainnetOpen}
        onClick={() => setMainnetOpen((o) => !o)}
        style={{ marginTop: 10 }}
      >
        {mainnetOpen ? "▾" : "▸"} Mainnet (real money)
      </button>
      {mainnetOpen ? (
        <div className="card" style={{ borderColor: "var(--neg)" }}>
          <div className="stat-label neg">
            Mainnet — REAL money {status ? check(status.mainnet_configured) : null}
          </div>
          <p className="subtitle neg">
            The live chain — trades spend <b>real USDC</b>. This key signs real-money trades, so
            use a dedicated, minimally-funded account.
          </p>
          <div className="field">
            <label>
              API key (<a href={PORTAL.mainnetApi} target="_blank" rel="noreferrer">api-access.delphi.fyi</a> — MetaMask sign-in)
            </label>
            <input
              type="password"
              value={mainnetApiKey}
              placeholder={status?.mainnet_configured ? "•••••• (set — leave blank to keep)" : "mainnet API key"}
              onChange={(e) => {
                setMainnetApiKey(e.target.value);
                setMainnetTest(null);
              }}
            />
          </div>
          <div className="field">
            <label>Wallet private key (export from MetaMask → Account details → Show private key)</label>
            <input
              type="password"
              value={mainnetWalletKey}
              placeholder="0x…"
              onChange={(e) => setMainnetWalletKey(e.target.value)}
            />
            {mainnetWalletBad ? <ErrorBox message="Must be 64 hex characters (0x prefix optional)." /> : null}
          </div>
          <div className="toolbar">
            <span className="spacer" />
            <button
              type="button"
              className="btn"
              disabled={!mainnetTestable || anyBusy}
              onClick={() => void runTest("mainnet")}
              title="Check the API key works against the Delphi mainnet API (read-only — does not trade)"
            >
              {testingNet === "mainnet" ? "Testing…" : "Test credentials"}
            </button>
          </div>
          <TestOutcome t={mainnetTest} />
          <label className="muted" style={{ display: "flex", alignItems: "center", gap: 6, marginTop: 8 }}>
            <input
              type="checkbox"
              style={{ width: "auto", boxShadow: "none" }}
              checked={mainnetArmed}
              onChange={(e) => setAllowMainnet(e.target.checked)}
            />
            Arm real-money trading (sets <span className="mono">ALLOW_MAINNET=1</span>)
          </label>
        </div>
      ) : null}

      {/* Funding help */}
      <button
        type="button"
        className="advanced-toggle"
        aria-expanded={fundingOpen}
        onClick={() => setFundingOpen((o) => !o)}
      >
        {fundingOpen ? "▾" : "▸"} How do I fund my wallet?
      </button>
      {fundingOpen ? (
        <div className="subtitle">
          <b>Testnet (free):</b> grab Sepolia ETH from the{" "}
          <a href={PORTAL.sepoliaFaucet} target="_blank" rel="noreferrer">faucet</a>, then bridge +
          mint mock USDC (see <span className="mono">FUNDING.md</span>). <b>Mainnet:</b> send real
          USDC + ETH for gas to your wallet — no faucet. After saving, start the sidecar on the{" "}
          <b>Live</b> page to see your wallet address and balances.
        </div>
      ) : null}

      {msg ? <div className="okbox">{msg}</div> : null}
      {err ? <ErrorBox message={err} /> : null}

      <div className="toolbar" style={{ marginTop: 12 }}>
        <span className="spacer" />
        <button className="btn btn-primary" disabled={anyBusy} onClick={() => void onSaveClick()}>
          {busy ? "Saving…" : verifying ? "Verifying…" : "Save credentials"}
        </button>
      </div>

      {confirming ? (
        <div className="modal-backdrop" onClick={() => setConfirming(false)}>
          <div className="card modal" onClick={(e) => e.stopPropagation()}>
            <h3 className="neg">⚠ Arm real-money mainnet trading</h3>
            <p>
              You're about to enable <b>real-money</b> trading on <b>mainnet</b>{" "}
              (<span className="mono">ALLOW_MAINNET=1</span>). A live mainnet run still also requires{" "}
              <span className="mono">mainnet_ack: true</span> in its config and a typed confirmation
              at launch.
            </p>
            <p>
              Type <b>MAINNET</b> to confirm:
            </p>
            <input value={confirmText} onChange={(e) => setConfirmText(e.target.value)} autoFocus />
            <div className="toolbar" style={{ marginTop: 10 }}>
              <button className="btn" onClick={() => setConfirming(false)}>
                Cancel
              </button>
              <span className="spacer" />
              <button
                className="btn btn-danger"
                disabled={confirmText !== "MAINNET" || busy}
                onClick={() => {
                  setConfirming(false);
                  setConfirmText("");
                  void doSave();
                }}
              >
                Arm &amp; save
              </button>
            </div>
          </div>
        </div>
      ) : null}
    </div>
  );
}
