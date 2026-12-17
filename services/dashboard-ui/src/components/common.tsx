import { useState, type ReactNode } from "react";
import { Link } from "react-router-dom";
import { ERROR_PREVIEW_CHARS, errorCollapses } from "../fmt";

export function Loading({ what }: { what?: string }) {
  return <div className="muted pad">Loading{what ? ` ${what}` : ""}…</div>;
}

// Human-readable buckets for raw error text. Order matters: first match wins, so the
// more specific transports (RPC provider, sidecar) come before generic HTTP-ish ones.
const ERROR_CATEGORIES: Array<[RegExp, string]> = [
  [/rpc|alchemy|provider|eth_[a-z]|nonce|gas|revert|json-rpc/i, "RPC / chain provider error"],
  [/sidecar|econnrefused|connection refused|fetch failed|unreachable|socket/i, "Sidecar connection error"],
  [/insufficient|underfunded|balance too low|funding/i, "Funding error"],
  [/unauthorized|forbidden|401|403|x-dashboard-token|api key|credential/i, "Auth / credentials error"],
  [/timeout|timed out|deadline/i, "Timeout"],
  [/not found|404|no such/i, "Not found"],
  [/validation|invalid|422|unprocessable/i, "Validation error"],
  [/slippage|tokensinexceedsmax|tokensoutbelowmin|quote/i, "Trade / quote error"],
];

/** Short label for an error: the sidecar's own `[CODE]` when present, else a pattern match. */
function categorize(message: string): string {
  for (const [re, label] of ERROR_CATEGORIES) {
    if (re.test(message)) return label;
  }
  const coded = message.match(/^\s*\[([A-Za-z0-9_.-]{2,40})\]/); // sidecar-style "[CODE] msg"
  if (coded) return coded[1];
  return "Error";
}

// Errors can be a sentence the server wrote for the user or a wall of provider JSON. A
// sentence is shown whole, because cutting it hides what to do next (#90). Raw output
// collapses to a category + snippet with a toggle (see `errorCollapses`), and the expanded
// text is scroll-capped so it never stretches the page.

/** A way out of an error the server named with a code, or nothing. */
function errorAction(code: string | null | undefined): ReactNode {
  if (code === "sidecar_down") {
    return (
      <Link className="btn" to="/live" state={{ focus: "sidecar" }}>
        Go to Start sidecar →
      </Link>
    );
  }
  return null;
}

export function ErrorBox({ message, code }: { message: string; code?: string | null }) {
  const [open, setOpen] = useState(false);
  const msg = (message ?? "").trim();
  const oneLine = msg.replace(/\s+/g, " ");
  const action = errorAction(code);
  const actionRow = action ? <div className="errorbox-action">{action}</div> : null;

  if (!errorCollapses(msg)) {
    return (
      <div className="errorbox">
        ⚠ {msg}
        {actionRow}
      </div>
    );
  }

  return (
    <div className="errorbox">
      <div className="errorbox-head">
        <span>
          ⚠ <b>{categorize(msg)}</b>
        </span>
        <span className="spacer" />
        <button
          type="button"
          className="linkbtn"
          aria-expanded={open}
          onClick={() => setOpen((o) => !o)}
        >
          {open ? "hide details ▾" : "show details ▸"}
        </button>
      </div>
      {open ? (
        <pre className="errorbox-preview errorbox-full">{msg}</pre>
      ) : (
        <div className="errorbox-preview">{oneLine.slice(0, ERROR_PREVIEW_CHARS)}…</div>
      )}
      {actionRow}
    </div>
  );
}

export function StatCard({
  label,
  value,
  hint,
  tone,
  small,
}: {
  label: ReactNode;
  value: ReactNode;
  hint?: string;
  tone?: "pos" | "neg" | "";
  small?: boolean;
}) {
  return (
    <div className="card stat">
      <div className="stat-label">{label}</div>
      <div className={`stat-value ${tone ?? ""} ${small ? "small" : ""}`}>{value}</div>
      {hint ? <div className="stat-hint">{hint}</div> : null}
    </div>
  );
}

export function Badge({
  kind,
  children,
  title,
}: {
  kind: string;
  children: ReactNode;
  title?: string;
}) {
  return (
    <span className={`badge badge-${kind}`} title={title}>
      {children}
    </span>
  );
}

// Execution *mode* (does it place real trades?) — deliberately NOT the literal
// word "live", which testers read as "the agent is on/running". "live trade"
// names the trading behaviour; the run *status* (running/idle) is separate.
export function modeBadge(mode: string) {
  if (mode === "live") {
    return (
      <Badge kind="live" title="Live trading — places real on-chain trades (not a simulation)">
        live trade
      </Badge>
    );
  }
  return (
    <Badge kind="paper" title="Paper — simulated fills only; never touches the chain">
      paper
    </Badge>
  );
}

// Network (chain) badge — mainnet is real money, so it gets a loud red treatment.
export function networkBadge(network?: string | null) {
  if (!network) return null;
  return <Badge kind={network === "mainnet" ? "mainnet" : "muted"}>{network}</Badge>;
}

// Run *status* (is it active right now?) — independent of whether it trades for
// real. "running" = evaluating; "idle" = a continuous agent up but between wakes;
// "ongoing" = a launched agent/job still alive (covers both running and idle, so
// the fleet view can show live agents whose per-wake runs have all finalized).
export function statusBadge(status: string) {
  if (status === "ongoing") {
    return (
      <Badge kind="ongoing" title="Agent is still alive (running or sleeping between wakes)">
        <span className="live-dot ongoing" /> ongoing
      </Badge>
    );
  }
  if (status === "running") {
    return (
      <Badge kind="running" title="Currently evaluating (this is activity, not the trading mode)">
        <span className="live-dot" /> running
      </Badge>
    );
  }
  if (status === "idle") {
    return (
      <Badge kind="idle" title="Up but sleeping between wakes (continuous agent)">
        <span className="live-dot idle" /> idle
      </Badge>
    );
  }
  if (status === "stopping") {
    return (
      <Badge kind="idle" title="Stop requested — finishing the current step, then exiting">
        stopping…
      </Badge>
    );
  }
  if (status === "stopped") {
    return (
      <Badge kind="muted" title="Stopped by user">
        stopped
      </Badge>
    );
  }
  const kind =
    status === "completed"
      ? "ok"
      : status === "failed" || status === "error"
        ? "fail"
        : "muted";
  return <Badge kind={kind}>{status}</Badge>;
}

/** Model spend against its cap, with a bar that changes colour near the cap. */
export function SpendMeter({
  spent,
  cap,
  label,
}: {
  spent: number | null | undefined;
  cap: number | null | undefined;
  label?: string;
}) {
  if (spent == null && cap == null) return null;
  const s = spent ?? 0;
  const pct = cap && cap > 0 ? Math.min(100, (s / cap) * 100) : 0;
  return (
    <div
      className="spend-meter"
      title="Model spend so far against its cap. Updated after every model call."
    >
      <span className="spend-meter-text">
        {label ? `${label} ` : ""}${s.toFixed(2)}
        {cap != null ? ` / $${cap.toFixed(2)}` : ""}
      </span>
      {cap != null ? (
        <span className="spend-meter-bar">
          <span
            className={`spend-meter-fill${pct >= 80 ? " spend-meter-near" : ""}`}
            style={{ width: `${pct}%` }}
          />
        </span>
      ) : null}
    </div>
  );
}
