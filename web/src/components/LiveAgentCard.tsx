import { useEffect, useRef, useState } from "react";
import { formatDuration } from "../format";
import type { LeadState, TaskRow, WorkerLegacyRow } from "../types";
import { ConfirmInline } from "./ConfirmInline";

interface LiveAgentCardProps {
  readonly selectedRole: string | null;
  readonly tasks: readonly TaskRow[];
  readonly workers: readonly WorkerLegacyRow[];
  readonly lead: LeadState | null;
  readonly output: readonly string[];
  readonly nextAction: string;
  readonly missionActive: boolean;
  readonly reaping: boolean;
  readonly onSelectRole: (role: string) => void;
  readonly onReapRole: (role: string, reason: string) => Promise<void>;
  readonly onStopLead: (reason: string) => Promise<void>;
}

export function LiveAgentCard({
  selectedRole,
  tasks,
  workers,
  lead,
  output,
  nextAction,
  missionActive,
  reaping,
  onSelectRole,
  onReapRole,
  onStopLead,
}: LiveAgentCardProps) {
  const [paused, setPaused] = useState(false);
  const [confirmStop, setConfirmStop] = useState(false);
  const [stopReason, setStopReason] = useState("");
  const [frozenOutput, setFrozenOutput] = useState<readonly string[]>(output);

  const logRef = useRef<HTMLPreElement | null>(null);
  const stickToBottomRef = useRef(true);
  const prevRoleRef = useRef<string | null>(selectedRole);

  if (prevRoleRef.current !== selectedRole) {
    prevRoleRef.current = selectedRole;
  }

  const showingLead = selectedRole === "lead" || (selectedRole === null && lead !== null && workers.length === 0);
  const selectedTask = !showingLead
    ? tasks.find((t) => t.role !== null && t.role === selectedRole) ??
      tasks.find((t) => t.kind === "worker") ??
      null
    : null;
  const selectedWorker = !showingLead
    ? workers.find((w) => w.name === (selectedTask?.role ?? selectedRole)) ?? null
    : null;

  const liveLines = showingLead && lead && output.length === 0 ? lead.output : output;
  const displayedLines = paused ? frozenOutput : liveLines;

  useEffect(() => {
    if (!paused) {
      setFrozenOutput(liveLines);
    }
  }, [paused, liveLines]);

  useEffect(() => {
    const el = logRef.current;
    if (!el || paused || !stickToBottomRef.current) {
      return;
    }
    el.scrollTop = el.scrollHeight;
  }, [displayedLines, paused]);

  function handleLogScroll() {
    const el = logRef.current;
    if (!el) {
      return;
    }
    const distanceFromBottom = el.scrollHeight - el.scrollTop - el.clientHeight;
    stickToBottomRef.current = distanceFromBottom <= 24;
  }

  const isRunning = showingLead
    ? Boolean(lead?.running)
    : selectedTask?.lane === "in_progress" || Boolean(selectedWorker?.animating);

  const agentTitle = showingLead
    ? "Autonomous lead"
    : selectedTask?.role ?? selectedWorker?.name ?? "No agent selected";

  const agentSubtitle = showingLead
    ? [lead?.harness, lead?.model].filter(Boolean).join(" · ")
    : [selectedTask?.provider || selectedTask?.harness || selectedWorker?.harness, selectedTask?.model || selectedWorker?.model]
        .filter(Boolean)
        .join(" · ");

  const agentState = showingLead
    ? lead?.running
      ? "Running"
      : "Stopped"
    : selectedTask?.state || selectedWorker?.state || "Idle";

  const canReapSelected =
    missionActive &&
    (showingLead
      ? Boolean(lead?.running)
      : selectedTask?.role !== null && selectedTask !== null && selectedTask.lane !== "done");

  return (
    <section className="panel" aria-labelledby="live-agent-heading">
      <div className="panel-header">
        <div className="panel-title-group">
          <span
            className={`status-dot${isRunning ? " status-dot-live" : ""}`}
            aria-hidden="true"
          />
          <h2 id="live-agent-heading" className="panel-title">
            {agentTitle}
          </h2>
        </div>
        <span className={isRunning ? "text-lime" : "text-secondary"} style={{ fontSize: "12px" }}>
          {agentState}
        </span>
      </div>

      <div className="rail-card-body">
        {lead && (
          <div style={{ display: "flex", gap: "6px", flexWrap: "wrap" }}>
            <button
              type="button"
              onClick={() => onSelectRole("lead")}
              aria-pressed={showingLead}
            >
              Lead ({lead.running ? "live" : "stopped"})
            </button>
            {workers.slice(0, 4).map((w) => (
              <button
                key={w.name}
                type="button"
                onClick={() => onSelectRole(w.name)}
                aria-pressed={!showingLead && (selectedTask?.role ?? selectedRole) === w.name}
              >
                {w.name}
              </button>
            ))}
          </div>
        )}

        {agentSubtitle && <p className="text-secondary" style={{ fontSize: "12px" }}>{agentSubtitle}</p>}

        <div className="agent-meta-grid">
          <div className="agent-meta-item">
            <span className="agent-meta-label">Current step</span>
            <span>{selectedTask?.summary || (showingLead ? "Coordinating mission" : agentState)}</span>
          </div>
          <div className="agent-meta-item">
            <span className="agent-meta-label">
              {showingLead ? "Started" : "Work / wait"}
            </span>
            <span className={showingLead ? "mono" : ""}>
              {showingLead
                ? lead?.started_at || "—"
                : selectedTask
                  ? `${formatDuration(selectedTask.work_s)} / ${formatDuration(selectedTask.wait_s)}`
                  : selectedWorker?.elapsed || "—"}
            </span>
          </div>
        </div>

        <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: "8px" }}>
          <span className="panel-meta">Live log tail</span>
          <div style={{ display: "flex", gap: "6px" }}>
            <button
              type="button"
              onClick={() => {
                if (!paused) {
                  setFrozenOutput(liveLines);
                  setPaused(true);
                } else {
                  setPaused(false);
                }
              }}
            >
              {paused ? "Resume log" : "Pause log"}
            </button>
          </div>
        </div>

        <pre
          ref={logRef}
          className="log-tail"
          tabIndex={0}
          aria-label={`${agentTitle} output`}
          onScroll={handleLogScroll}
        >
          {displayedLines.length > 0 ? displayedLines.join("\n") : "No output recorded yet."}
        </pre>

        <div style={{ fontSize: "12px" }}>
          <span className="text-muted">Next check: </span>
          <span>{nextAction || "Waiting for updates"}</span>
        </div>

        {canReapSelected && !confirmStop && (
          <div>
            <button
              type="button"
              className="btn-danger"
              onClick={() => setConfirmStop(true)}
              disabled={reaping}
            >
              {showingLead ? "Stop lead" : "Reap worker"}
            </button>
          </div>
        )}

        {confirmStop && (
          <ConfirmInline
            message={
              showingLead
                ? "Stop the autonomous lead process?"
                : `Stop and reap worker "${selectedTask?.role ?? ""}"?`
            }
            confirmLabel={showingLead ? "Confirm stop lead" : "Confirm reap"}
            busy={reaping}
            busyLabel="Stopping..."
            reason={stopReason}
            onReasonChange={setStopReason}
            onConfirm={async () => {
              if (showingLead) {
                await onStopLead(stopReason);
              } else if (selectedTask?.role) {
                await onReapRole(selectedTask.role, stopReason);
              }
              setConfirmStop(false);
              setStopReason("");
            }}
            onCancel={() => {
              setConfirmStop(false);
              setStopReason("");
            }}
          />
        )}
      </div>
    </section>
  );
}
