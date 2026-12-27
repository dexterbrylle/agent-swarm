import { useState } from "react";
import type { DecisionEntry, EventEntry, GateStatus } from "../types";
import { LocalTime } from "./LocalTime";

interface ActivityFeedCardProps {
  readonly decisions: readonly DecisionEntry[];
  readonly gates: readonly GateStatus[];
  readonly events: readonly EventEntry[];
  readonly search: string;
}

const GATE_LABELS: Readonly<Record<string, string>> = {
  G1: "Liveness",
  G2: "Coverage",
  G3: "Integrity",
  G4: "Evidence",
};

function gateToneClass(status: string): string {
  const lower = status.toLowerCase();
  if (lower === "ok" || lower === "pass") {
    return "pill pill-lime";
  }
  if (lower === "block" || lower === "fail") {
    return "pill pill-red";
  }
  if (lower === "pending") {
    return "pill pill-amber";
  }
  return "pill";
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

export function ActivityFeedCard({ decisions, gates, events, search }: ActivityFeedCardProps) {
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
  ).slice().reverse();

  const passedCount = gates.filter((g) => g.status.toLowerCase() === "ok").length;

  return (
    <section className="panel" aria-labelledby="activity-feed-heading">
      <div className="panel-header">
        <div className="panel-title-group">
          <h2 id="activity-feed-heading" className="panel-title">
            Activity
          </h2>
          <span className="panel-meta">
            {passedCount}/{gates.length} gates
          </span>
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

      {gates.length > 0 && (
        <div aria-label="Gate summary" style={{ borderBottom: "1px solid var(--border-subtle)" }}>
          {gates.map((gate) => (
            <div key={gate.id} className="gate-row">
              <span>
                <span className="mono">{gate.id}</span>{" "}
                <span className="text-secondary">{GATE_LABELS[gate.id] ?? ""}</span>
              </span>
              <span className={gateToneClass(gate.status)}>{gate.status}</span>
            </div>
          ))}
        </div>
      )}

      {tab === "decisions" ? (
        <div className="feed-list">
          {filteredDecisions.length === 0 ? (
            <div className="feed-item text-muted">No decisions recorded yet.</div>
          ) : (
            filteredDecisions.map((entry, idx) => (
              <div key={`${entry.timestamp}-${entry.role}-${idx}`} className="feed-item">
                <div className="feed-item-head">
                  <span>
                    <strong>{entry.role || "lead"}</strong>{" "}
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
            ))
          )}
        </div>
      ) : (
        <div className="feed-list">
          {filteredEvents.length === 0 ? (
            <div className="feed-item text-muted">No events recorded yet.</div>
          ) : (
            filteredEvents.slice(0, 60).map((ev, idx) => (
              <div key={`${ev.timestamp}-${ev.role_name}-${ev.kind}-${idx}`} className="feed-item">
                <div className="feed-item-head">
                  <span>
                    <strong>{ev.role_name || "lead"}</strong>{" "}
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
            ))
          )}
        </div>
      )}
    </section>
  );
}
