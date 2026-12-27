import { useEffect, useRef, useState } from "react";
import {
  formatDuration,
  isConfirmationTargetValid,
  isLeadStoppable,
  isWorkerReapable,
  type ReapLeadTarget,
  type ReapWorkerTarget,
} from "../format";
import type { LeadState, TaskRow, WorkerLegacyRow } from "../types";
import { ConfirmInline } from "./ConfirmInline";
import { ExpandableText } from "./ExpandableText";
import { LocalTime } from "./LocalTime";

interface LiveAgentCardProps {
  readonly missionId: string;
  readonly selectedRole: string | null;
  readonly outputRole: string | null;
  readonly tasks: readonly TaskRow[];
  readonly workers: readonly WorkerLegacyRow[];
  readonly lead: LeadState | null;
  readonly output: readonly string[];
  readonly nextAction: string;
  readonly missionActive: boolean;
  readonly reaping: boolean;
  readonly onSelectRole: (role: string) => void;
  readonly onReapRole: (target: ReapWorkerTarget, reason: string) => Promise<boolean>;
  readonly onStopLead: (target: ReapLeadTarget, reason: string) => Promise<boolean>;
}

interface PausedLogSnapshot {
  readonly key: string;
  readonly lines: readonly string[];
}

export function LiveAgentCard({
  missionId,
  selectedRole,
  outputRole,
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
  const [pausedSnapshot, setPausedSnapshot] = useState<PausedLogSnapshot | null>(null);
  const [confirmTarget, setConfirmTarget] = useState<ReapWorkerTarget | ReapLeadTarget | null>(null);
  const [stopReason, setStopReason] = useState("");

  const logRef = useRef<HTMLPreElement | null>(null);
  const stickToBottomRef = useRef(true);
  const reapTriggerRef = useRef<HTMLButtonElement | null>(null);
  const restoreReapFocusRef = useRef(false);

  const showingLead =
    selectedRole === "lead" || (selectedRole === null && lead !== null && workers.length === 0);
  const selectedTask = !showingLead
    ? tasks.find((t) => t.role !== null && t.role === selectedRole) ??
      tasks.find((t) => t.kind === "worker") ??
      null
    : null;
  const selectedWorker = !showingLead
    ? workers.find((w) => w.name === (selectedTask?.role ?? selectedRole)) ?? null
    : null;

  const displayedRole = showingLead
    ? "lead"
    : selectedTask?.role ?? selectedWorker?.name ?? selectedRole;
  const targetKey = displayedRole ? `${missionId}\0${displayedRole}` : null;

  const liveLines: readonly string[] | null = showingLead
    ? lead !== null
      ? outputRole === "lead" && output.length > 0
        ? output
        : lead.output
      : outputRole === "lead"
        ? output
        : null
    : displayedRole === null
      ? []
      : outputRole === displayedRole
        ? output
        : null;

  const isPaused = pausedSnapshot !== null && targetKey !== null && pausedSnapshot.key === targetKey;
  const displayedLines = isPaused ? pausedSnapshot.lines : liveLines;

  useEffect(() => {
    setPausedSnapshot((prev) => (prev && prev.key === targetKey ? prev : null));
    stickToBottomRef.current = true;
  }, [targetKey]);

  useEffect(() => {
    const el = logRef.current;
    if (!el || isPaused || !stickToBottomRef.current) {
      return;
    }
    el.scrollTop = el.scrollHeight;
  }, [displayedLines, isPaused]);

  const confirmValid =
    confirmTarget !== null &&
    (showingLead ? confirmTarget.kind === "lead" : confirmTarget.kind === "worker") &&
    isConfirmationTargetValid(confirmTarget, missionId, missionActive, selectedTask, lead);

  useEffect(() => {
    if (confirmTarget !== null && !confirmValid) {
      setConfirmTarget(null);
      setStopReason("");
    }
  }, [confirmTarget, confirmValid]);

  useEffect(() => {
    if (confirmTarget === null && restoreReapFocusRef.current) {
      restoreReapFocusRef.current = false;
      reapTriggerRef.current?.focus();
    }
  }, [confirmTarget]);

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
    : [
        selectedTask?.provider || selectedTask?.harness || selectedWorker?.harness,
        selectedTask?.model || selectedWorker?.model,
      ]
        .filter(Boolean)
        .join(" · ");

  const agentState = showingLead
    ? lead?.running
      ? "Running"
      : "Stopped"
    : selectedTask?.state || selectedWorker?.state || "Idle";

  const canReapSelected = showingLead
    ? isLeadStoppable(missionActive, lead)
    : isWorkerReapable(missionActive, selectedTask);

  const isFinishedWorker =
    !showingLead &&
    !isRunning &&
    (selectedTask !== null
      ? selectedTask.lane === "review" || selectedTask.lane === "done"
      : selectedWorker !== null);

  const stepSummary =
    selectedTask?.summary ||
    (!showingLead && selectedWorker?.summary
      ? selectedWorker.summary
      : showingLead
        ? "Coordinating mission"
        : agentState);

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

        {agentSubtitle && (
          <p className="text-secondary" style={{ fontSize: "12px" }}>
            {agentSubtitle}
          </p>
        )}

        <div className="agent-meta-grid">
          <div className="agent-meta-item">
            <span className="agent-meta-label">
              {isFinishedWorker ? "Result" : "Current step"}
            </span>
            <ExpandableText
              text={stepSummary}
              lines={3}
              resetKey={targetKey ?? ""}
            />
          </div>
          <div className="agent-meta-item">
            <span className="agent-meta-label">
              {showingLead ? "Started" : "Work / wait"}
            </span>
            {showingLead ? (
              <LocalTime value={lead?.started_at} className="mono" />
            ) : (
              <span>
                {selectedTask
                  ? `${formatDuration(selectedTask.work_s)} / ${formatDuration(selectedTask.wait_s)}`
                  : selectedWorker?.elapsed || "—"}
              </span>
            )}
          </div>
        </div>

        <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: "8px" }}>
          <span className="panel-meta">Live log tail</span>
          <div style={{ display: "flex", gap: "6px" }}>
            <button
              type="button"
              disabled={!isPaused && (liveLines === null || targetKey === null)}
              onClick={() => {
                if (!isPaused && liveLines !== null && targetKey !== null) {
                  setPausedSnapshot({ key: targetKey, lines: [...liveLines] });
                } else {
                  setPausedSnapshot(null);
                }
              }}
            >
              {isPaused ? "Resume log" : "Pause log"}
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
          {displayedLines === null
            ? `Loading output for ${agentTitle}...`
            : displayedLines.length > 0
              ? displayedLines.join("\n")
              : "No output recorded yet."}
        </pre>

        <div style={{ fontSize: "12px" }}>
          <span className="text-muted">Next check: </span>
          <span>{nextAction || "Waiting for updates"}</span>
        </div>

        {canReapSelected && !confirmValid && (
          <div>
            <button
              ref={reapTriggerRef}
              type="button"
              className="btn-danger"
              onClick={() => {
                if (showingLead) {
                  setConfirmTarget({ kind: "lead", mission: missionId });
                } else if (selectedTask?.role) {
                  setConfirmTarget({
                    kind: "worker",
                    mission: missionId,
                    role: selectedTask.role,
                    launch: selectedTask.launch,
                  });
                }
              }}
              disabled={reaping}
            >
              {showingLead ? "Stop lead" : "Reap worker"}
            </button>
          </div>
        )}

        {confirmValid && confirmTarget !== null && (
          <ConfirmInline
            message={
              confirmTarget.kind === "lead"
                ? "Stop the autonomous lead process?"
                : `Stop and reap worker "${confirmTarget.role}"?`
            }
            confirmLabel={confirmTarget.kind === "lead" ? "Confirm stop lead" : "Confirm reap"}
            busy={reaping}
            busyLabel="Stopping..."
            reason={stopReason}
            onReasonChange={setStopReason}
            onConfirm={async () => {
              const target = confirmTarget;
              const ok =
                target.kind === "lead"
                  ? await onStopLead(target, stopReason)
                  : await onReapRole(target, stopReason);
              if (ok) {
                setConfirmTarget(null);
                setStopReason("");
              }
            }}
            onCancel={() => {
              restoreReapFocusRef.current = true;
              setConfirmTarget(null);
              setStopReason("");
            }}
          />
        )}
      </div>
    </section>
  );
}
