import { useState } from "react";
import { api } from "../api";
import { ErrorBox, Loading } from "../components/common";
import { useAsync } from "../hooks";
import type { CredentialSetting } from "../types";

/**
 * Every env-level setting in one place (#45). The server never sends a secret back: secret rows
 * show only set / not set and the last 4 characters. Blank fields are left unchanged on save, so
 * saving one key can't wipe another.
 */
export function Credentials() {
  const settings = useAsync(() => api.credentialSettings(), [], undefined, "credential-settings");
  const [draft, setDraft] = useState<Record<string, string>>({});
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [saved, setSaved] = useState(false);

  const rows = settings.data ?? [];
  const groups = [...new Set(rows.map((r) => r.group))];
  const dirty = Object.values(draft).some((v) => v.trim());

  async function save() {
    // Same typed confirmation as the setup modal before arming real money.
    const armed = rows.find((r) => r.name === "ALLOW_MAINNET")?.value === "1";
    if (draft.ALLOW_MAINNET === "1" && !armed) {
      const typed = window.prompt("ALLOW_MAINNET arms real-money trading. Type MAINNET to confirm.");
      if (typed?.trim() !== "MAINNET") return;
    }
    setBusy(true);
    setError(null);
    setSaved(false);
    try {
      await api.saveCredentialSettings(draft);
      setDraft({});
      setSaved(true);
      settings.reload();
    } catch (e) {
      setError(String((e as Error).message ?? e));
    } finally {
      setBusy(false);
    }
  }

  const edit = (name: string, v: string) => {
    setSaved(false);
    setDraft((d) => ({ ...d, [name]: v }));
  };

  return (
    <div>
      <h1>Credentials</h1>
      <p className="subtitle">
        API keys, wallets and endpoints the dashboard and agents run with. Saved to{" "}
        <span className="mono">data/credentials.json</span> (git-ignored, owner-only) and applied
        right away. Secrets are never shown in full. Leave a field blank to keep its current value.
      </p>
      {settings.error ? <ErrorBox message={settings.error} /> : null}
      {settings.loading && !settings.data ? <Loading what="credentials" /> : null}
      {groups.map((g) => (
        <div className="card" key={g} style={{ marginBottom: 12 }}>
          <div className="stat-label">{g}</div>
          <div className="form-grid">
            {rows
              .filter((r) => r.group === g)
              .map((r) => (
                <SettingField key={r.name} r={r} value={draft[r.name] ?? ""} onChange={edit} />
              ))}
          </div>
        </div>
      ))}
      {error ? <ErrorBox message={error} /> : null}
      {saved ? <div className="okbox">✓ Saved</div> : null}
      {rows.length ? (
        <div className="toolbar">
          <span className="spacer" />
          <button className="btn btn-primary" disabled={!dirty || busy} onClick={() => void save()}>
            {busy ? "Saving…" : "Save changes"}
          </button>
        </div>
      ) : null}
    </div>
  );
}

function SettingField({
  r,
  value,
  onChange,
}: {
  r: CredentialSetting;
  value: string;
  onChange: (name: string, v: string) => void;
}) {
  const current = r.set ? r.value : null;
  const choices = r.kind === "flag" ? ["0", "1"] : r.kind === "network" ? ["testnet", "mainnet"] : null;
  return (
    <div className="field">
      <label>
        {r.label}{" "}
        {r.set ? (
          <span className="badge badge-ok">set</span>
        ) : (
          <span className="badge badge-muted">not set</span>
        )}{" "}
        {r.env_override ? (
          <span className="badge badge-idle" title="This value comes from .env or the shell. Save one here and the dashboard uses yours from then on.">
            from .env
          </span>
        ) : null}
      </label>
      {r.conflict ? (
        <div className="warn-text" role="alert">
          {r.name === "ALLOW_MAINNET"
            ? "Off: .env or the shell and this page disagree. Mainnet trading stays off until they match."
            : "Not in use: .env or the shell has a different key from the one saved here. Make them match."}
        </div>
      ) : null}
      {choices ? (
        <select value={value} onChange={(e) => onChange(r.name, e.target.value)}>
          <option value="">{current ? `unchanged (${current})` : "unchanged (not set)"}</option>
          {choices.map((c) => (
            <option key={c} value={c}>
              {r.kind === "flag" ? (c === "1" ? "1 (on)" : "0 (off)") : c}
            </option>
          ))}
        </select>
      ) : (
        <input
          type={r.secret ? "password" : "text"}
          autoComplete="off"
          value={value}
          placeholder={current ? `${current} (leave blank to keep)` : "not set"}
          onChange={(e) => onChange(r.name, e.target.value)}
        />
      )}
      <div className="muted mono" style={{ fontSize: 11, marginTop: 2 }}>
        {r.name}
      </div>
    </div>
  );
}
