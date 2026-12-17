import { useEffect, useMemo, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { ApiError, api, errCode } from "../api";
import { ErrorBox, Loading, modeBadge, networkBadge } from "../components/common";
import { agoLabel, shortHash, ts } from "../fmt";
import { useAsync } from "../hooks";
import type { LibraryListResponse, WatchStatus } from "../types";

function errStr(e: unknown): string {
  if (e instanceof ApiError) return typeof e.detail === "string" ? e.detail : e.message;
  return e instanceof Error ? e.message : String(e);
}

export function Library() {
  const navigate = useNavigate();
  const health = useAsync(() => api.health(), [], undefined, "health");
  const [dir, setDir] = useState<string>("");
  useEffect(() => {
    if (!dir && health.data?.configs_dir) setDir(health.data.configs_dir);
  }, [health.data, dir]);

  const list = useAsync<LibraryListResponse>(
    () => api.libraryList(dir || undefined),
    [dir],
    undefined,
    `library:${dir || ""}`,
  );
  const watch = useAsync<WatchStatus>(() => api.watchStatus(), [], 5000, "watch:status");

  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [live, setLive] = useState<Set<string>>(new Set()); // live traders, all within selection
  const [continuous, setContinuous] = useState(false); // background launch: watch vs one-shot
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState<string | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [errorCode, setErrorCode] = useState<string | null>(null); // of `err`, when the server names it
  // Typed-MAINNET confirmation before launching a real-money (mainnet) live fleet.
  const [confirm, setConfirm] = useState<{ label: string; go: () => void } | null>(null);
  const [confirmText, setConfirmText] = useState("");

  const configs = list.data?.configs ?? [];
  const resolvedDir = list.data?.dir ?? dir;
  const validNames = useMemo(() => configs.filter((c) => c.valid).map((c) => c.name), [configs]);
  const selNames = Array.from(selected);
  const liveNames = Array.from(live);
  const cfgOf = (name: string) => configs.find((c) => c.name === name);
  const isMainnet = (name: string) => !!name && cfgOf(name)?.network === "mainnet";
  // A mainnet live trader that hasn't acknowledged real money can't run (runner -> 422),
  // so block the launch up front rather than letting it error out.
  const blockedMainnet = (name: string) => isMainnet(name) && cfgOf(name)?.mainnet_ack !== true;
  const blockedMainnetNames = liveNames.filter(blockedMainnet);
  // Run `go` directly unless at least one selected live trader is on mainnet.
  function guardLive(liveNames: string[], go: () => void) {
    const mainnetNames = liveNames.filter(isMainnet);
    if (mainnetNames.length > 0) {
      setConfirmText("");
      setConfirm({ label: mainnetNames.join(", "), go });
    } else {
      go();
    }
  }

  // Live traders must stay within the current fleet selection.
  useEffect(() => {
    setLive((current) => {
      const next = new Set([...current].filter((name) => selected.has(name)));
      return next.size === current.size ? current : next;
    });
  }, [selected]);

  function toggleLive(name: string) {
    setLive((current) => {
      const next = new Set(current);
      if (next.has(name)) next.delete(name);
      else next.add(name);
      return next;
    });
  }

  function toggle(name: string) {
    setSelected((s) => {
      const n = new Set(s);
      if (n.has(name)) n.delete(name);
      else n.add(name);
      return n;
    });
  }
  function toggleAll() {
    setSelected((s) => (s.size === validNames.length ? new Set() : new Set(validNames)));
  }

  async function run<T>(fn: () => Promise<T>, after?: (r: T) => void) {
    setBusy(true);
    setErr(null);
    setMsg(null);
    try {
      after?.(await fn());
    } catch (e) {
      setErr(errStr(e));
      setErrorCode(errCode(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div>
      <h1>Library</h1>
      <p className="subtitle">
        Saved agent configs, most recently run first. Select some to launch as a fleet — once
        in-process (Launch Fleet) or as a detached background daemon (one-shot, or continuous with
        the checkbox). Edit them back in the builder, or delete them.
      </p>

      <div className="toolbar">
        <div className="field" style={{ marginBottom: 0, minWidth: 280 }}>
          <label>Configs directory</label>
          <input
            value={dir}
            onChange={(e) => {
              setDir(e.target.value);
              setSelected(new Set());
            }}
          />
        </div>
        <button className="btn" disabled={busy} onClick={() => list.reload()}>
          Refresh
        </button>
      </div>

      {list.error ? <ErrorBox message={list.error} /> : null}
      {list.loading && !list.data ? <Loading what="library" /> : null}

      {list.data && configs.length === 0 ? (
        <div className="card muted">
          No saved configs in <span className="mono">{resolvedDir}</span>. Save one from{" "}
          <Link to="/configure">New agent</Link>.
        </div>
      ) : null}

      {configs.length > 0 ? (
        <table>
          <thead>
            <tr>
              <th style={{ width: 28 }}>
                <input
                  type="checkbox"
                  style={{ width: "auto", boxShadow: "none" }}
                  checked={selected.size > 0 && selected.size === validNames.length}
                  onChange={toggleAll}
                  title="select all"
                />
              </th>
              <th>Name</th>
              <th>Agent</th>
              <th>Archetype</th>
              <th>Network</th>
              <th>Mode</th>
              <th title="When a run last started with exactly this config. Editing a config resets it.">
                Last run
              </th>
              <th>Config</th>
              <th />
            </tr>
          </thead>
          <tbody>
            {configs.map((c) => (
              <tr key={c.path}>
                <td>
                  {c.valid ? (
                    <input
                      type="checkbox"
                      style={{ width: "auto", boxShadow: "none" }}
                      checked={selected.has(c.name)}
                      onChange={() => toggle(c.name)}
                    />
                  ) : null}
                </td>
                <td className="mono">{c.name}</td>
                <td>
                  {c.valid ? (
                    c.agent_name
                  ) : (
                    <span className="neg" title={c.error ?? ""}>
                      invalid
                    </span>
                  )}
                </td>
                <td className="muted">{c.archetype ?? "—"}</td>
                <td>{c.network ? networkBadge(c.network) : "—"}</td>
                <td>{c.mode ? modeBadge(c.mode) : "—"}</td>
                <td className="muted" title={c.last_run_at ? ts(c.last_run_at) : undefined}>
                  {c.last_run_at ? agoLabel(c.last_run_at, Date.now()) : "never"}
                </td>
                <td className="muted mono">{shortHash(c.config_hash, 10)}</td>
                <td>
                  {c.valid ? (
                    <>
                      <Link
                        to={`/configure?load=${encodeURIComponent(c.name)}&dir=${encodeURIComponent(resolvedDir)}`}
                      >
                        edit
                      </Link>
                      {" · "}
                    </>
                  ) : null}
                  <a
                    href="#"
                    onClick={(e) => {
                      e.preventDefault();
                      if (window.confirm(`Delete config "${c.name}"?`)) {
                        run(
                          () => api.libraryDelete(c.name, resolvedDir),
                          (r) => {
                            setMsg(`Deleted ${r.deleted}`);
                            setSelected(new Set());
                            list.reload();
                          },
                        );
                      }
                    }}
                  >
                    delete
                  </a>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      ) : null}

      {configs.length > 0 ? (
        <div className="toolbar" style={{ marginTop: 12 }}>
          <div className="field" style={{ marginBottom: 0, minWidth: 280 }}>
            <label>Live traders (real funds)</label>
            {selNames.length === 0 ? (
              <span className="muted">Select fleet configs first.</span>
            ) : (
              <div
                className="card"
                style={{ padding: 10, display: "grid", gap: 7 }}
                title="Selected agents trade real funds. Wallet writes are queued to prevent nonce collisions."
              >
                {configs
                  .filter((c) => c.valid && selected.has(c.name))
                  .map((c) => (
                    <label
                      key={c.name}
                      style={{ display: "flex", alignItems: "center", gap: 7, fontSize: 13 }}
                    >
                      <input
                        type="checkbox"
                        style={{ width: "auto", boxShadow: "none" }}
                        checked={live.has(c.name)}
                        onChange={() => toggleLive(c.name)}
                      />
                      <span className="mono">{c.name}</span>
                      <span className="muted">
                        {c.network === "mainnet" ? "MAINNET · real money" : "live trade"}
                      </span>
                    </label>
                  ))}
              </div>
            )}
            <span className="field-hint">
              Choose any number. Unchecked agents run in paper mode. Live orders share the
              configured wallet and execute one at a time.
            </span>
          </div>
          <label
            className="muted"
            style={{ display: "flex", alignItems: "center", gap: 6, fontSize: 13 }}
            title="Applies to the whole selected fleet. On: the background daemon keeps re-evaluating (wakes on price move / timer) until stopped. Off: it runs each agent once, then exits."
          >
            <input
              type="checkbox"
              style={{ width: "auto", boxShadow: "none" }}
              checked={continuous}
              onChange={(e) => setContinuous(e.target.checked)}
            />
            Run continuously
          </label>
          <span className="spacer" />
          <button
            className={liveNames.some(isMainnet) ? "btn btn-danger" : "btn btn-primary"}
            disabled={busy || selNames.length === 0 || blockedMainnetNames.length > 0}
            title={
              blockedMainnetNames.length > 0
                ? "Every mainnet live config needs mainnet_ack: true — edit and acknowledge them."
                : "Run the checked configs in parallel. Selected live traders use real funds; unchecked agents run paper."
            }
            onClick={() =>
              guardLive(liveNames, () =>
                run(
                  () => api.launchBatch(resolvedDir, selNames, liveNames),
                  (j) =>
                    // The fleet reports on Live from here on — follow it there.
                    navigate("/live", {
                      state: {
                        flash: `Launched ${selNames.length} config(s) (job ${j.job_id.slice(0, 8)}…).`,
                      },
                    }),
                ),
              )
            }
          >
            {busy ? "Launching…" : `Launch Fleet (${selNames.length})`}
          </button>
          <button
            className={liveNames.some(isMainnet) ? "btn btn-danger" : "btn"}
            disabled={
              busy ||
              selNames.length === 0 ||
              blockedMainnetNames.length > 0 ||
              !!watch.data?.running
            }
            title={
              watch.data?.running
                ? "A background fleet is already running — stop it first."
                : blockedMainnetNames.length > 0
                  ? "Every mainnet live config needs mainnet_ack: true — edit and acknowledge them."
                  : continuous
                    ? "Run the checked configs continuously as a detached daemon (survives a dashboard restart) until stopped."
                    : "Run the checked configs once as a detached daemon (survives a dashboard restart), then exit."
            }
            onClick={() =>
              guardLive(liveNames, () =>
                run(
                  () => api.launchBackground(resolvedDir, selNames, liveNames, continuous),
                  () =>
                    navigate("/live", {
                      state: {
                        flash: `Background fleet started (${continuous ? "continuous" : "one-shot"}) with ${selNames.length} config(s).`,
                      },
                    }),
                ),
              )
            }
          >
            {busy ? "Launching…" : `Launch Fleet in Background (${selNames.length})`}
          </button>
          {blockedMainnetNames.length > 0 ? (
            <span className="neg" style={{ fontSize: 12 }}>
              {blockedMainnetNames.join(", ")} need <span className="mono">mainnet_ack</span> —
              edit &amp; acknowledge.
            </span>
          ) : null}
        </div>
      ) : null}

      {watch.data?.running ? (
        <div className="toolbar" style={{ marginTop: 8 }}>
          <span className="muted">
            Background fleet: running (pid {watch.data.pid}). Stop its agents on the Live page.
          </span>
        </div>
      ) : null}

      {msg ? <div className="okbox">{msg}</div> : null}
      {err ? <ErrorBox message={err} code={errorCode} /> : null}

      {confirm ? (
        <div className="modal-backdrop" onClick={() => setConfirm(null)}>
          <div className="card modal" onClick={(e) => e.stopPropagation()}>
            <h3 className="neg">⚠ Real-money mainnet trade</h3>
            <p>
              <span className="mono">{confirm.label}</span> includes <b>mainnet</b> live traders.
              Launching them trades <b>REAL money</b>. Every config must have{" "}
              <span className="mono">mainnet_ack: true</span>{" "}
              and the sidecar must run with <span className="mono">ALLOW_MAINNET=1</span>, or the run
              is blocked.
            </p>
            <p>
              Type <b>MAINNET</b> to confirm:
            </p>
            <input value={confirmText} onChange={(e) => setConfirmText(e.target.value)} autoFocus />
            <div className="toolbar" style={{ marginTop: 10 }}>
              <button className="btn" onClick={() => setConfirm(null)}>
                Cancel
              </button>
              <span className="spacer" />
              <button
                className="btn btn-danger"
                disabled={confirmText !== "MAINNET"}
                onClick={() => {
                  const go = confirm.go;
                  setConfirm(null);
                  go();
                }}
              >
                Launch REAL-MONEY fleet
              </button>
            </div>
          </div>
        </div>
      ) : null}
    </div>
  );
}
