import { useState, type ReactNode } from "react";
import { ApiError, api } from "../api";
import type { PromptArchetypeInput } from "../types";

/**
 * Create or edit a prompt archetype. Markets, size, and paper/live stay on the launch form.
 *
 * Returns two pieces so the launch page can place them separately: `actions` (the
 * New / Edit / Delete buttons, meant to sit inside the Archetype field under the
 * dropdown) and `panel` (the editor or delete confirmation, meant to span the full
 * form width so the prompt textarea has room).
 */
export function useArchetypeEditor({
  selected,
  custom,
  onSaved,
  onDeleted,
}: {
  selected: string;
  custom: boolean;
  onSaved: (name: string, edge: number) => void;
  onDeleted: (name: string) => void;
}): { actions: ReactNode; panel: ReactNode } {
  const [open, setOpen] = useState(false);
  const [editing, setEditing] = useState(false);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const [draft, setDraft] = useState<PromptArchetypeInput>(emptyDraft());

  function emptyDraft(): PromptArchetypeInput {
    return {
      name: "",
      summary: "",
      system_prompt: "",
      edge_threshold: 0.08,
      closing_line: "",
    };
  }

  async function openCreate() {
    setErr(null);
    setConfirmDelete(false);
    setEditing(false);
    setDraft(emptyDraft());
    setOpen(true);
  }

  async function openEdit() {
    setErr(null);
    setConfirmDelete(false);
    setBusy(true);
    try {
      const spec = await api.getArchetype(selected);
      setDraft({
        name: spec.name,
        summary: spec.summary,
        system_prompt: spec.system_prompt,
        edge_threshold: spec.edge_threshold,
        closing_line: spec.closing_line ?? "",
      });
      setEditing(true);
      setOpen(true);
    } catch (e) {
      setErr(errStr(e));
    } finally {
      setBusy(false);
    }
  }

  async function save() {
    setBusy(true);
    setErr(null);
    try {
      const saved = await api.saveArchetype({
        ...draft,
        name: draft.name.trim(),
        summary: draft.summary.trim(),
        system_prompt: draft.system_prompt.trim(),
        closing_line: draft.closing_line.trim(),
      });
      setOpen(false);
      onSaved(saved.name, saved.edge_threshold);
    } catch (e) {
      setErr(errStr(e));
    } finally {
      setBusy(false);
    }
  }

  async function remove() {
    setBusy(true);
    setErr(null);
    try {
      await api.deleteArchetype(selected);
      setConfirmDelete(false);
      setOpen(false);
      onDeleted(selected);
    } catch (e) {
      setErr(errStr(e));
    } finally {
      setBusy(false);
    }
  }

  const actions = (
    <>
      <div style={{ display: "flex", gap: 8, flexWrap: "wrap", marginTop: 8 }}>
        <button type="button" className="btn" disabled={busy} onClick={() => void openCreate()}>
          New archetype
        </button>
        {custom ? (
          <button type="button" className="btn" disabled={busy} onClick={() => void openEdit()}>
            Edit archetype
          </button>
        ) : null}
        {custom ? (
          <button
            type="button"
            className="btn"
            disabled={busy}
            onClick={() => {
              setOpen(false);
              setConfirmDelete(true);
              setErr(null);
            }}
          >
            Delete archetype
          </button>
        ) : null}
      </div>
      <p className="field-hint">
        A new archetype is a system prompt and a default edge bar. Markets, size, and paper versus
        live stay on this form. Built-in archetypes stay in code.
      </p>
      {err && !open && !confirmDelete ? <p style={{ color: "var(--neg)" }}>{err}</p> : null}
    </>
  );

  const panel = (
    <div style={{ gridColumn: "1 / -1" }}>
      {confirmDelete ? (
        <div className="card">
          <p style={{ marginTop: 0 }}>
            Delete <span className="mono">{selected}</span>? Agents already saved with this name
            will fail to launch until you pick another archetype.
          </p>
          <div style={{ display: "flex", gap: 8 }}>
            <button type="button" className="btn btn-danger" disabled={busy} onClick={() => void remove()}>
              {busy ? "Deleting…" : "Delete"}
            </button>
            <button type="button" className="btn" disabled={busy} onClick={() => setConfirmDelete(false)}>
              Cancel
            </button>
          </div>
        </div>
      ) : null}

      {open ? (
        <div className="card">
          <h3 style={{ marginTop: 0 }}>{editing ? `Edit ${draft.name}` : "New archetype"}</h3>
          <div className="field">
            <label>Name</label>
            <input
              value={draft.name}
              disabled={editing}
              placeholder="e.g. news_skeptic"
              onChange={(e) => setDraft({ ...draft, name: e.target.value })}
            />
            <p className="field-hint">Lowercase letters, digits, and underscores. Cannot replace a built-in.</p>
          </div>
          <div className="field">
            <label>Summary</label>
            <input
              value={draft.summary}
              placeholder="One or two sentences shown under the dropdown"
              onChange={(e) => setDraft({ ...draft, summary: e.target.value })}
            />
          </div>
          <div className="field">
            <label>System prompt</label>
            <textarea
              rows={8}
              value={draft.system_prompt}
              placeholder="How this agent should estimate and decide. The harness adds its fact-checking rules and the JSON decision format."
              onChange={(e) => setDraft({ ...draft, system_prompt: e.target.value })}
            />
          </div>
          <div className="field">
            <label>Default edge threshold</label>
            <input
              type="number"
              step="0.01"
              min="0"
              max="1"
              value={draft.edge_threshold}
              onChange={(e) =>
                setDraft({ ...draft, edge_threshold: Number(e.target.value) })
              }
            />
            <p className="field-hint">
              Copied into Edge threshold on this form when you select the archetype. 0.08 means an
              8-point gap.
            </p>
          </div>
          <div className="field">
            <label>Closing line (optional)</label>
            <input
              value={draft.closing_line}
              placeholder="Decide a single action now. Output ONLY the JSON object."
              onChange={(e) => setDraft({ ...draft, closing_line: e.target.value })}
            />
          </div>
          {err ? <p style={{ color: "var(--neg)" }}>{err}</p> : null}
          <div style={{ display: "flex", gap: 8 }}>
            <button type="button" className="btn btn-primary" disabled={busy} onClick={() => void save()}>
              {busy ? "Saving…" : "Save archetype"}
            </button>
            <button type="button" className="btn" disabled={busy} onClick={() => setOpen(false)}>
              Cancel
            </button>
          </div>
        </div>
      ) : null}
    </div>
  );

  return { actions, panel: open || confirmDelete ? panel : null };
}

function errStr(e: unknown): string {
  if (e instanceof ApiError) {
    return typeof e.detail === "string" ? e.detail : e.message;
  }
  return e instanceof Error ? e.message : String(e);
}
