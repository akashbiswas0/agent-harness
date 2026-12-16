import { useEffect, useState } from "react";

type Kind = { title: string; meaning: string };

// First match wins. The spend cap comes first: its message holds dollar amounts that the
// status-code patterns below could mistake for a code.
const KINDS: [RegExp, Kind][] = [
  [
    /spend[ _]cap|spend limit|max_spend/i,
    {
      title: "Spend cap reached",
      meaning: "This contestant used up its spend cap, so it was asked nothing more.",
    },
  ],
  [
    /api key|\b401\b|unauthorized|authentication/i,
    {
      title: "API key rejected",
      meaning:
        "The model provider refused the API key, so this model could not be called at all. If the key named in the message is not your OpenRouter key, it is a provider key saved in your OpenRouter account: correct or remove it there.",
    },
  ],
  [
    /\b402\b|insufficient credit|payment required|quota|billing/i,
    {
      title: "Out of credit",
      meaning: "The account that pays for this model has no credit left.",
    },
  ],
  [
    /\b429\b|rate.?limit/i,
    {
      title: "Rate limited",
      meaning: "The provider refused the call because too many were sent in a short time.",
    },
  ],
  [
    /\b404\b|no endpoints found|not a valid model|model not found/i,
    {
      title: "Model not available",
      meaning:
        "OpenRouter has no model with this id, or no provider that can serve it with these settings.",
    },
  ],
  [/timed? ?out|timeout/i, { title: "Timed out", meaning: "The model did not answer in time." }],
  [
    /\b5\d\d\b|upstream|overloaded|bad gateway|non-JSON/i,
    {
      title: "Provider error",
      meaning: "The model provider had a problem of its own. This usually passes.",
    },
  ],
];

const UNKNOWN: Kind = { title: "Call failed", meaning: "The model call did not return an answer." };

/** A raw failure message in a few words, with a sentence on what it means. */
export function errorKind(message: string | null | undefined): Kind {
  const text = message ?? "";
  return KINDS.find(([pattern]) => pattern.test(text))?.[1] ?? UNKNOWN;
}

/** The message as the provider sent it, minus the long rows of asterisks that mask a key. */
function tidy(message: string): string {
  return message.replace(/\*{6,}/g, "*****");
}

/** A failure in a few words. Hovering says what it means; clicking opens the complete
 *  message in a window, so a long provider error never spills over the page. */
export function ErrorNote({
  message,
  title,
  className = "error-note",
}: {
  message: string | null | undefined;
  /** Use this label instead of the one worked out from the message. */
  title?: string;
  className?: string;
}) {
  const [open, setOpen] = useState(false);
  const kind = errorKind(message);
  const label = title ?? kind.title;

  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setOpen(false);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open]);

  return (
    <>
      <button
        type="button"
        className={className}
        title={`${kind.meaning} Click for the full message.`}
        onClick={(e) => {
          e.stopPropagation();
          setOpen(true);
        }}
      >
        {label}
      </button>
      {open ? (
        <div
          className="modal-backdrop"
          onClick={(e) => {
            e.stopPropagation();
            setOpen(false);
          }}
        >
          <div className="card modal modal-detail" role="dialog" aria-label={label} onClick={(e) => e.stopPropagation()}>
            <h3>{label}</h3>
            <p>{kind.meaning}</p>
            <div className="stat-label">Full message</div>
            <pre className="error-full">{message ? tidy(message) : "No message was recorded."}</pre>
            <div className="toolbar" style={{ marginTop: 12 }}>
              <span className="spacer" />
              <button className="btn" onClick={() => setOpen(false)} autoFocus>
                Close
              </button>
            </div>
          </div>
        </div>
      ) : null}
    </>
  );
}
