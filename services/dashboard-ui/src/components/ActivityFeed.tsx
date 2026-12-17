import type { ReactNode } from "react";
import { Link } from "react-router-dom";
import { clock, shortAddr, usd } from "../fmt";
import type { AsyncState } from "../hooks";
import type { ActivityEvent, JobInfo, RunSummary } from "../types";
import { ErrorBox, modeBadge, networkBadge } from "./common";

// Map a step's status to a terminal "glyph" colour, so trades/holds/rejects are
// scannable at a glance without opening the run.
function toneFor(status: string): string {
  if (status === "filled") return "pos";
  if (status === "failed" || status === "rejected") return "neg";
  if (status === "hold") return "muted";
  return "";
}

function trimQuestion(q: string, max: number): string {
  return q.length > max ? q.slice(0, max - 1) + "…" : q;
}

/**
 * What the agent did on one step, laid out as: action · outcome · market · fill.
 * `compact` trims the question for table cells.
 */
export function ActionLine({ ev, compact = false }: { ev: ActivityEvent; compact?: boolean }) {
  const tone = toneFor(ev.status);
  if (ev.side) {
    const verb = ev.side.toUpperCase();
    const pill = ev.status === "filled" ? verb : `${verb} ${ev.status.toUpperCase()}`;
    const outcome =
      ev.outcome_label ?? (ev.outcome_idx != null ? `outcome #${ev.outcome_idx}` : null);
    const question = ev.market_question
      ? compact
        ? trimQuestion(ev.market_question, 70)
        : ev.market_question
      : null;
    const market = question ?? `market ${shortAddr(ev.market_address)}`;
    return (
      <span className="action-line">
        <span className={`act-pill ${ev.side} ${tone}`}>{pill}</span>
        {outcome ? <span className="outcome-chip">{outcome}</span> : null}
        {ev.market_url ? (
          <a
            className="act-market"
            href={ev.market_url}
            target="_blank"
            rel="noreferrer"
            title={ev.market_question ?? undefined}
          >
            {market}
          </a>
        ) : (
          <span className="act-market" title={ev.market_question ?? undefined}>
            {market}
          </span>
        )}
        {ev.status === "filled" && ev.shares != null ? (
          <span className="act-fill">
            {ev.shares.toFixed(2)} sh
            {ev.avg_price != null ? <> @ {usd(ev.avg_price, 3)}</> : null}
            {ev.fill_usdc != null ? <> = {usd(ev.fill_usdc)}</> : null}
          </span>
        ) : null}
        {ev.reason ? <span className="act-reason neg">— {ev.reason}</span> : null}
      </span>
    );
  }
  if (ev.action_type === "hold" || ev.status === "hold") {
    return (
      <span className="action-line">
        <span className="act-pill hold">HOLD</span>
        <span className="muted">no trade this step</span>
      </span>
    );
  }
  return <span className={`ev-summary ${tone}`}>{ev.summary}</span>;
}

function EventLine({ ev }: { ev: ActivityEvent }) {
  return (
    <li className="ev">
      <div className="ev-row">
        <span className="ev-ts">{clock(ev.timestamp)}</span>
        <span className={`ev-dot ${toneFor(ev.status)}`} />
        <span className="ev-agent" title={ev.archetype}>
          {ev.agent_name}
        </span>
        {networkBadge(ev.network)}
        {modeBadge(ev.mode)}
        <span className="spacer" />
        <Link className="ev-open" to={`/runs/${ev.run_id}`}>
          open →
        </Link>
      </div>
      <div className="ev-action">
        <ActionLine ev={ev} />
      </div>
      {ev.reasoning ? (
        <div className="ev-why">
          <span className="muted">Rationale: </span>
          {ev.reasoning}
        </div>
      ) : null}
    </li>
  );
}

// Collective, auto-refreshing console of what every agent is doing across the
// fleet — newest first. The feed is fetched by the page so the agents table can
// show each agent's latest action from the same data.
export function ActivityFeed({
  feed,
  jobs,
  liveRuns,
  agentsLoading,
}: {
  feed: AsyncState<ActivityEvent[]>;
  jobs: JobInfo[];
  liveRuns: RunSummary[];
  agentsLoading: boolean;
}) {
  const events = feed.data ?? [];
  const aliveJobs = jobs.filter((j) => !j.finished_at);
  const activeNames = Array.from(
    new Set([
      ...aliveJobs.map((j) => j.label),
      ...liveRuns.map((r) => r.agent_name),
    ]),
  );
  const activeCount = activeNames.length;

  let emptyState: ReactNode;
  if (feed.loading || agentsLoading) {
    emptyState = "Loading agent activity…";
  } else if (activeCount > 0) {
    const agents =
      activeCount === 1
        ? `"${activeNames[0]}" is running`
        : `${activeCount} agents are running`;
    emptyState = (
      <>
        {agents}, but {activeCount === 1 ? "it has" : "they have"} not recorded a decision yet.
        Activity appears after a decision step finishes; LLM reasoning and web search can take
        several minutes.
      </>
    );
  } else {
    emptyState = (
      <>
        No agents are running. Set one up under New agent — its completed decisions
        and trades will stream here.
      </>
    );
  }

  return (
    <div className="card terminal">
      <div className="terminal-head">
        {activeCount > 0 ? <span className="live-dot" /> : null} live activity
        <span className="spacer" />
        <span className="muted">
          {events.length
            ? `${events.length} recent steps`
            : activeCount
              ? `${activeCount} active · waiting for first step`
              : ""}
        </span>
      </div>
      {feed.error ? <ErrorBox message={feed.error} /> : null}
      {events.length ? (
        <ol className="ev-list">
          {events.map((ev) => (
            <EventLine key={ev.step_id} ev={ev} />
          ))}
        </ol>
      ) : (
        <div className="muted pad">{emptyState}</div>
      )}
    </div>
  );
}
