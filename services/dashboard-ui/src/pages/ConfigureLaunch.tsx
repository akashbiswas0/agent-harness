import { useEffect, useState } from "react";
import { Link, useNavigate, useSearchParams } from "react-router-dom";
import { api, errCode, errStr, getToken, runningJobFor, setToken } from "../api";
import { ErrorBox } from "../components/common";
import {
  DuplicateLaunchModal,
  MainnetConfirmModal,
  SpendConfirmModal,
  launchFlash,
} from "../components/LaunchModals";
import { useArchetypeEditor } from "./ArchetypeForm";
import { useAsync } from "../hooks";
import type { CostEstimate, ValidateResponse } from "../types";
import {
  DEFAULTS,
  FALLBACK_BOUNDS,
  STEPS,
  buildConfig,
  formFromConfig,
  runIsContinuous,
  stepIssues,
  type FormState,
} from "./configure/form";
import { Stepper } from "./configure/Stepper";
import {
  AgentStep,
  MarketsStep,
  ModelStep,
  NetworkStep,
  ReviewStep,
  RulesStep,
  ScheduleStep,
} from "./configure/steps";

const REVIEW = STEPS.length - 1;

export function ConfigureLaunch() {
  const navigate = useNavigate();
  const archetypes = useAsync(() => api.archetypes(), [], undefined, "archetypes");
  const [f, setF] = useState<FormState>(DEFAULTS);
  const archetypeEditor = useArchetypeEditor({
    selected: f.archetype,
    custom: archetypes.data?.custom?.includes(f.archetype) ?? false,
    onSaved: (name, edge) => {
      set("archetype", name);
      set("edgeThreshold", edge);
      archetypes.reload();
    },
    onDeleted: () => {
      set("archetype", "default");
      set("edgeThreshold", archetypes.data?.edge_defaults?.default ?? 0.05);
      archetypes.reload();
    },
  });
  const [validation, setValidation] = useState<ValidateResponse | null>(null);
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState<string | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [errorCode, setErrorCode] = useState<string | null>(null); // of `err`, when the server names it
  const [token, setTok] = useState(getToken());
  const networks = useAsync(() => api.sidecarNetworks(), [], undefined, "sidecar:networks");
  const mainnetConfigured = networks.data?.mainnet_configured ?? false;
  const mainnetAllowed = networks.data?.mainnet_allowed ?? false;
  // Enabled until we positively learn it's unconfigured (don't disable the safe default on load).
  const testnetConfigured = networks.data?.testnet_configured ?? true;
  // The chain the sidecar is actually on (null when it's down). A run whose `network` disagrees
  // is rejected at launch (NetworkMismatchError) — one sidecar speaks one chain — so when the
  // sidecar is up we LOCK the selector to it rather than let the operator build a config that
  // can't run. With the sidecar down we fall back to creds-based enabling (build offline).
  const currentNetwork = networks.data?.current_network ?? null;
  const testnetSelectable = testnetConfigured && (!currentNetwork || currentNetwork === "testnet");
  const mainnetSelectable = mainnetConfigured && (!currentNetwork || currentNetwork === "mainnet");
  const isMainnetLive = f.network === "mainnet" && f.mode === "live";
  const [confirming, setConfirming] = useState(false);
  // The server owns the limits of the bounded settings; the fallback only covers the
  // moment before this answers.
  const boundsReq = useAsync(() => api.configBounds(), [], undefined, "config:bounds");
  const bounds = boundsReq.data ?? FALLBACK_BOUNDS;
  // Cost estimate for the review step, and the one a launch above the threshold confirms.
  const [estimate, setEstimate] = useState<CostEstimate | null>(null);
  const [confirmingSpend, setConfirmingSpend] = useState<CostEstimate | null>(null);
  const [spendAcked, setSpendAcked] = useState(false); // carried through the mainnet modal
  const [relaunching, setRelaunching] = useState(false);
  // Edit-from-library: ?load=<name>&dir=<dir> prefills the form. Edit & re-run from a run
  // page: ?run=<runId> prefills it from that run's config. ?step=<n> keeps the section.
  const [params, setParams] = useSearchParams();
  const loadRun = params.get("run");
  const loadName = params.get("load");
  const loadDir = params.get("dir") ?? undefined;
  const rawStep = Number(params.get("step") ?? 1) - 1;
  const step = Number.isInteger(rawStep) ? Math.min(Math.max(rawStep, 0), REVIEW) : 0;
  const [loaded, setLoaded] = useState(false);

  function goTo(i: number) {
    setParams(
      (prev) => {
        const next = new URLSearchParams(prev);
        next.set("step", String(i + 1));
        return next;
      },
      { replace: false },
    );
    window.scrollTo({ top: 0 });
  }

  useEffect(() => {
    if (!loadName) return;
    api.libraryItem(loadName, loadDir).then(
      (d) => {
        setF(formFromConfig(d.config));
        setLoaded(true);
        setMsg(`Loaded "${loadName}" for editing — change and Save to library to overwrite.`);
      },
      showError,
    );
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [loadName, loadDir]);

  useEffect(() => {
    if (!loadRun) return;
    api.run(loadRun).then(
      (t) => {
        const form = formFromConfig(t.run.config_json);
        const continuous = runIsContinuous(t.run);
        setF({
          ...form,
          cadence: continuous ? (form.cadence === "timed" ? "timed" : "continuous") : "one-shot",
          // the stored default limit means nothing for a one-shot run; keep it only for continuous
          maxCycles: continuous ? form.maxCycles : DEFAULTS.maxCycles,
        });
        setLoaded(true);
        setMsg(`Loaded the config of run ${loadRun.slice(0, 8)}… — change it and launch.`);
      },
      showError,
    );
  }, [loadRun]);

  // With only mainnet configured, default the picker to mainnet (testnet is disabled) so the
  // form isn't pre-set to a network the operator can't run. Skip when editing a saved config;
  // the functional update leaves a non-testnet selection (incl. a later manual one) untouched.
  useEffect(() => {
    if (loadName || loadRun || !networks.data) return;
    if (!networks.data.testnet_configured && networks.data.mainnet_configured) {
      setF((p) => (p.network === "testnet" ? { ...p, network: "mainnet" } : p));
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [loadName, loadRun, networks.data?.testnet_configured, networks.data?.mainnet_configured]);

  // When the sidecar is up, pin the network to the chain it's actually on — even a loaded saved
  // config must match the running sidecar to launch, so the selector shouldn't sit on the other
  // chain. (Takes precedence over the only-mainnet default above; both no-op once they agree.)
  useEffect(() => {
    if (!currentNetwork) return;
    setF((p) => (p.network === currentNetwork ? p : { ...p, network: currentNetwork }));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [currentNetwork]);

  function set<K extends keyof FormState>(k: K, v: FormState[K]) {
    setF((p) => ({ ...p, [k]: v }));
    setValidation(null);
  }

  const issues = stepIssues(f, validation, bounds);
  const blocking = Object.entries(issues).filter(([, v]) => v?.length);

  function flash(m: string) {
    setMsg(m);
    setErr(null);
  }
  function showError(e: unknown) {
    setErr(errStr(e));
    setErrorCode(errCode(e));
  }
  function fail(e: unknown) {
    showError(e);
    setMsg(null);
  }

  async function run<T>(fn: () => Promise<T>, after?: (r: T) => void) {
    setBusy(true);
    setErr(null);
    setMsg(null);
    try {
      const r = await fn();
      after?.(r);
    } catch (e) {
      fail(e);
    } finally {
      setBusy(false);
    }
  }

  function doLaunch(spendAck = false) {
    run(
      () => api.launchRun(buildConfig(f), f.cadence !== "one-shot", spendAck),
      (r) => {
        // Hand over to Live — that's where the agent now reports, and where it's stopped.
        navigate("/live", {
          state: { flash: launchFlash(f.name, f.cadence !== "one-shot", r.job_id) },
        });
      },
    );
  }

  // Mainnet live launches require the persisted acknowledgement AND a typed-MAINNET
  // confirmation. Everything else launches straight away.
  function launchOrConfirm(spendAck = false) {
    if (isMainnetLive) {
      setSpendAcked(spendAck);
      setConfirming(true);
      return;
    }
    doLaunch(spendAck);
  }

  // A launch whose worst-case model spend is above the server's threshold needs a typed
  // confirmation first (#108). The server enforces the same rule on the launch request.
  async function checkSpendThenLaunch() {
    setBusy(true);
    const est = await api
      .estimateRun(buildConfig(f), f.cadence !== "one-shot")
      .catch(() => null);
    setBusy(false);
    if (est) setEstimate(est);
    if (est?.needs_confirmation) {
      setConfirmingSpend(est);
      return;
    }
    launchOrConfirm(false);
  }

  // If an agent with this name is already running (from any tab or user), confirm the
  // duplicate first.
  async function onLaunchClick() {
    if (blocking.length) {
      fail(
        `Fix the marked step${blocking.length > 1 ? "s" : ""} first: ` +
          blocking.map(([id]) => STEPS.find((s) => s.id === id)?.label).join(", ") +
          ".",
      );
      return;
    }
    // A failed jobs fetch means the server is unreachable; the launch reports that itself.
    // Disable Launch during the fetch so a second click can't launch a duplicate.
    setBusy(true);
    const jobs = await api.jobs().catch(() => []);
    setBusy(false);
    if (runningJobFor(jobs, f.name)) {
      setRelaunching(true);
      return;
    }
    checkSpendThenLaunch();
  }

  const stepBody = (() => {
    switch (STEPS[step].id) {
      case "agent":
        return (
          <AgentStep
            f={f}
            set={set}
            archetypes={archetypes.data ?? null}
            editor={archetypeEditor}
          />
        );
      case "network":
        return (
          <NetworkStep
            f={f}
            set={set}
            net={{
              testnetConfigured,
              mainnetConfigured,
              testnetSelectable,
              mainnetSelectable,
              currentNetwork,
            }}
          />
        );
      case "markets":
        return <MarketsStep f={f} set={set} b={bounds} />;
      case "rules":
        return <RulesStep f={f} set={set} />;
      case "schedule":
        return <ScheduleStep f={f} set={set} b={bounds} />;
      case "model":
        return <ModelStep f={f} set={set} b={bounds} />;
      case "review":
        return (
          <>
            <ReviewStep
              f={f}
              issues={issues}
              archetypeSummary={archetypes.data?.summaries?.[f.archetype]}
              onEdit={(id) => goTo(STEPS.findIndex((s) => s.id === id))}
              estimate={estimate}
            />
            <details className="token-details">
              <summary>Server access token (only if the server requires one)</summary>
              <div className="field" style={{ maxWidth: 360 }}>
                <input
                  type="password"
                  value={token}
                  placeholder="X-Dashboard-Token"
                  onChange={(e) => {
                    setTok(e.target.value);
                    setToken(e.target.value);
                  }}
                />
              </div>
            </details>
          </>
        );
    }
  })();

  // Refresh the estimate whenever the review step is shown or the form changes under it.
  const configKey = JSON.stringify(buildConfig(f));
  useEffect(() => {
    if (step !== REVIEW) return;
    let stale = false;
    api
      .estimateRun(JSON.parse(configKey), f.cadence !== "one-shot")
      .then((e) => !stale && setEstimate(e))
      .catch(() => !stale && setEstimate(null));
    return () => {
      stale = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [step, configKey]);

  const stepIssuesHere = issues[STEPS[step].id] ?? [];

  return (
    <div>
      <h1>New agent</h1>
      <p className="subtitle">
        Build an agent step by step, then review and launch it, or save it to the library. Click
        any step to jump to it.
      </p>

      <Stepper current={step} issues={issues} onSelect={goTo} />

      <div className="card step-card">
        <h2 className="step-title">
          <span className="step-title-num">
            {step + 1}/{STEPS.length}
          </span>{" "}
          {STEPS[step].label}
        </h2>
        {stepBody}
        {stepIssuesHere.length ? (
          <div className="errorbox" style={{ marginTop: 12 }}>
            {stepIssuesHere.map((m, i) => (
              <div key={i}>⚠ {m}</div>
            ))}
          </div>
        ) : null}

        {/* Sticky so the step actions (and the feedback right under them) stay in view. */}
        <div className="toolbar form-actions">
          <button className="btn" disabled={step === 0} onClick={() => goTo(step - 1)}>
            ← Back
          </button>
          <span className="spacer" />
          {step === REVIEW ? (
            <>
              <button
                className="btn"
                disabled={busy}
                title="Check this config against the schema without running anything — shows the config hash if valid, or the exact field errors if not."
                onClick={() => run(() => api.validateConfig(buildConfig(f)), setValidation)}
              >
                Validate
              </button>
              <button
                className="btn"
                disabled={busy}
                title="Validate, then save this config as a reusable YAML file in the library (configs/ui) — usable later as a fleet or re-launched."
                onClick={() =>
                  run(
                    () => api.saveConfig(f.name, buildConfig(f)),
                    (r) => flash(`Saved to ${r.path}`),
                  )
                }
              >
                Save to library
              </button>
              <button
                className={isMainnetLive ? "btn btn-danger" : "btn btn-primary"}
                disabled={busy}
                title={
                  f.cadence === "continuous"
                    ? `Start this agent continuously: it re-evaluates on a price move or the timer until you stop it from the Live page, or after ${f.maxCycles} evaluations or ${f.runHours} hours.`
                    : f.cadence === "timed"
                      ? `Start this agent for ${f.runHours} hours: it re-evaluates on a price move or the timer, then stops by itself.`
                      : "Run this agent once, end-to-end, writing a retrievable trajectory."
                }
                onClick={onLaunchClick}
              >
                {busy
                  ? "Launching…"
                  : isMainnetLive
                    ? "Launch (MAINNET, real money)"
                    : f.cadence === "continuous"
                      ? "Launch (continuous)"
                      : f.cadence === "timed"
                        ? `Launch (${f.runHours}h)`
                        : "Launch run"}
              </button>
            </>
          ) : (
            <button className="btn btn-primary" onClick={() => goTo(step + 1)}>
              Next: {STEPS[step + 1].label} →
            </button>
          )}
        </div>
        {msg ? (
          <div className="okbox">
            {msg}
            {loaded && step !== REVIEW ? (
              <>
                {" "}
                <button type="button" className="review-edit" onClick={() => goTo(REVIEW)}>
                  Jump to review →
                </button>
              </>
            ) : null}
          </div>
        ) : null}
        {err ? <ErrorBox message={err} code={errorCode} /> : null}
        {isMainnetLive && !mainnetAllowed ? (
          <div className="errorbox" style={{ marginTop: 8 }}>
            ⚠ The sidecar must run with <span className="mono">ALLOW_MAINNET=1</span> or this run's
            trades will be rejected. Start it from the Live page with the network set to mainnet.
          </div>
        ) : null}
        {validation?.valid && !err ? (
          <div className="okbox">
            Valid. config_hash <span className="mono">{validation.config_hash?.slice(0, 16)}…</span>
          </div>
        ) : null}
      </div>

      <p className="subtitle" style={{ marginTop: 16 }}>
        Want to launch several configs at once? Save them, then use the{" "}
        <Link to="/library">Library</Link> to select &amp; launch a fleet.
      </p>

      {relaunching ? (
        <DuplicateLaunchModal
          name={f.name}
          busy={busy}
          onCancel={() => setRelaunching(false)}
          onConfirm={() => {
            setRelaunching(false);
            checkSpendThenLaunch();
          }}
        />
      ) : null}

      {confirming ? (
        <MainnetConfirmModal
          maxTradeUsdc={f.maxTradeUsdc}
          maxBuys={f.maxBuys}
          maxSells={f.maxSells}
          mainnetAllowed={mainnetAllowed}
          busy={busy}
          onCancel={() => setConfirming(false)}
          onConfirm={() => {
            setConfirming(false);
            doLaunch(spendAcked);
          }}
        />
      ) : null}

      {confirmingSpend ? (
        <SpendConfirmModal
          estimate={confirmingSpend}
          busy={busy}
          onCancel={() => setConfirmingSpend(null)}
          onConfirm={() => {
            setConfirmingSpend(null);
            launchOrConfirm(true);
          }}
        />
      ) : null}
    </div>
  );
}
