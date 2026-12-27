import { useState } from "react";
import type { DecisionEntry, EventEntry, GateStatus } from "../types";
import { LocalTime } from "./LocalTime";

interface ActivityFeedCardProps {
  readonly decisions: readonly DecisionEntry[];
  readonly gates: readonly GateStatus[];
  readonly events: readonly EventEntry[];
  readonly search: string;
  readonly onOpenGates: () => void;
  readonly onOpenWorker: (role: string, opener: HTMLButtonElement | null) => void;
}

function decisionToneClass(result: string): string {
  const lower = result.toLowerCase();
  if (lower === "approved") {
    return "pill pill-lime";
  }
  if (lower === "changes_requested") {
    return "pill pill-amber";
  }
  if (lower === "aborted" || lower === "rejected") {
    return "pill pill-red";
  }
  return "pill";
}

export function ActivityFeedCard({
  decisions,
  gates,
  events,
  search,
  onOpenGates,
  onOpenWorker,
}: ActivityFeedCardProps) {
  const [tab, setTab] = useState<"decisions" | "events">("decisions");
  const query = search.trim().toLowerCase();

  const filteredDecisions = query
    ? decisions.filter((d) =>
        `${d.role} ${d.what} ${d.why} ${d.result}`.toLowerCase().includes(query),
      )
    : decisions;

  const filteredEvents = (query
    ? events.filter((e) =>
        `${e.role_name} ${e.kind} ${e.summary}`.toLowerCase().includes(query),
      )
    : events
  )
    .slice()
    .reverse();

  const passedCount = gates.filter((g) => g.status.toLowerCase() === "ok").length;

  return (
    <section className="panel" aria-labelledby="activity-feed-heading">
      <div className="panel-header">
        <div className="panel-title-group">
          <h2 id="activity-feed-heading" className="panel-title">
            Activity
          </h2>
          <button
            type="button"
            className="pill pill-button"
            onClick={onOpenGates}
          >
            {passedCount}/{gates.length} gates
          </button>
        </div>
        <div className="segmented" role="group" aria-label="Activity view">
          <button
            type="button"
            aria-pressed={tab === "decisions"}
            onClick={() => setTab("decisions")}
          >
            Decisions ({filteredDecisions.length})
          </button>
          <button
            type="button"
            aria-pressed={tab === "events"}
            onClick={() => setTab("events")}
          >
            Events ({filteredEvents.length})
          </button>
        </div>
      </div>

      {tab === "decisions" ? (
        <div className="feed-list">
          {filteredDecisions.length === 0 ? (
            <div className="feed-item text-muted">No decisions recorded yet.</div>
          ) : (
            filteredDecisions.map((entry, idx) => {
              const role = entry.role || "lead";
              return (
                <div key={`${entry.timestamp}-${entry.role}-${idx}`} className="feed-item">
                  <div className="feed-item-head">
                    <span>
                      <button
                        type="button"
                        className="worker-link-btn"
                        onClick={(e) => onOpenWorker(role, e.currentTarget)}
                      >
                        {role}
                      </button>{" "}
                      <span className="text-secondary">{entry.what}</span>
                    </span>
                    {entry.result && (
                      <span className={decisionToneClass(entry.result)}>{entry.result}</span>
                    )}
                  </div>
                  {entry.why && <p className="text-secondary">{entry.why}</p>}
                  <LocalTime
                    value={entry.timestamp}
                    className="text-muted mono"
                    style={{ fontSize: "11px" }}
                  />
                </div>
              );
            })
          )}
        </div>
      ) : (
        <div className="feed-list">
          {filteredEvents.length === 0 ? (
            <div className="feed-item text-muted">No events recorded yet.</div>
          ) : (
            filteredEvents.slice(0, 60).map((ev, idx) => {
              const role = ev.role_name || "lead";
              return (
                <div key={`${ev.timestamp}-${ev.role_name}-${ev.kind}-${idx}`} className="feed-item">
                  <div className="feed-item-head">
                    <span>
                      <button
                        type="button"
                        className="worker-link-btn"
                        onClick={(e) => onOpenWorker(role, e.currentTarget)}
                      >
                        {role}
                      </button>{" "}
                      <span className="mono text-muted">{ev.kind}</span>
                    </span>
                    <LocalTime
                      value={ev.timestamp}
                      className="text-muted mono"
                      style={{ fontSize: "11px" }}
                    />
                  </div>
                  {ev.summary && <p className="text-secondary">{ev.summary}</p>}
                </div>
              );
            })
          )}
        </div>
      )}
    </section>
  );
}
