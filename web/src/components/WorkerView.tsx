import { useEffect, useRef, useState } from "react";
import {
  fallbackCharacter,
  poseForState,
  type AssignedCharacter,
} from "../characters";
import {
  describeWorkerEndState,
  formatCost,
  formatDuration,
  formatRelativeTime,
  formatTokens,
  getDiffDisabledReason,
  isConfirmationTargetValid,
  isLeadStoppable,
  isTerminalWorkerDetail,
  isTerminalWorkerState,
  isWorkerReapable,
  resolveShownWorkerRole,
  type ReapLeadTarget,
  type ReapWorkerTarget,
} from "../format";
import type {
  LeadState,
  TaskRow,
  WorkerDetail,
  WorkerLegacyRow,
} from "../types";
import { Character } from "./Character";
import { ConfirmInline } from "./ConfirmInline";
import { ExpandableText } from "./ExpandableText";
import { LocalTime } from "./LocalTime";

interface WorkerViewProps {
  readonly missionId: string;
  readonly inspectorOpen: boolean;
  readonly isPhone: boolean;
  readonly escapeDisabled: boolean;
  readonly displayedRole: string | null;
  readonly outputRole: string | null;
  readonly tasks: readonly TaskRow[];
  readonly workers: readonly WorkerLegacyRow[];
  readonly lead: LeadState | null;
  readonly output: readonly string[];
  readonly nextAction: string;
  readonly missionActive: boolean;
  readonly stale: boolean;
  readonly reaping: boolean;
  readonly characters: ReadonlyMap<string, AssignedCharacter>;
  readonly detail: WorkerDetail | null;
  readonly detailLoading: boolean;
  readonly detailError: string | null;
  readonly onRetryDetail: () => void;
  readonly onOpenWorker: (role: string, opener: HTMLButtonElement | null) => void;
  readonly onCloseInspector: () => void;
  readonly onViewDiff: (role: string) => void;
  readonly onReapRole: (target: ReapWorkerTarget, reason: string) => Promise<boolean>;
  readonly onStopLead: (target: ReapLeadTarget, reason: string) => Promise<boolean>;
}

interface PausedLogSnapshot {
  readonly key: string;
  readonly lines: readonly string[];
}

function stepStatusClass(status: string): string {
  if (status === "ok") return "pill pill-lime";
  if (status === "failed") return "pill pill-red";
  if (status === "running") return "pill pill-lime";
  return "pill";
}

function replayPillClass(replay: string): string {
  if (replay === "verified") return "pill pill-lime";
  if (replay === "failed") return "pill pill-red";
  if (replay === "superseded") return "pill";
  return "pill pill-amber";
}

export function WorkerView({
  missionId,
  inspectorOpen,
  isPhone,
  escapeDisabled,
  displayedRole,
  outputRole,
  tasks,
  workers,
  lead,
  output,
  nextAction,
  missionActive,
  stale,
  reaping,
  characters,
  detail,
  detailLoading,
  detailError,
  onRetryDetail,
  onOpenWorker,
  onCloseInspector,
  onViewDiff,
  onReapRole,
  onStopLead,
}: WorkerViewProps) {
  const [pausedSnapshot, setPausedSnapshot] = useState<PausedLogSnapshot | null>(null);
  const [confirmTarget, setConfirmTarget] = useState<ReapWorkerTarget | ReapLeadTarget | null>(null);
  const [stopReason, setStopReason] = useState("");
  const [openStepIds, setOpenStepIds] = useState<Readonly<Record<string, true>>>({});

  const headingRef = useRef<HTMLHeadingElement | null>(null);
  const logRef = useRef<HTMLPreElement | null>(null);
  const stickToBottomRef = useRef(true);
  const reapTriggerRef = useRef<HTMLButtonElement | null>(null);
  const restoreReapFocusRef = useRef(false);
  const lastFocusedKeyRef = useRef<string | null>(null);

  const { role: resolvedRole, showingLead, workerNamedLead } = resolveShownWorkerRole(
    displayedRole,
    tasks,
    workers,
    lead,
  );

  const selectedTask = !showingLead
    ? tasks.find((t) => t.kind === "worker" && (t.role ?? t.id) === displayedRole) ??
      (inspectorOpen ? null : tasks.find((t) => t.kind === "worker") ?? null)
    : tasks.find((t) => t.kind === "lead") ?? null;

  const selectedWorker = !showingLead
    ? workers.find((w) => w.name === (selectedTask?.role ?? displayedRole)) ?? null
    : null;

  const targetKey = resolvedRole ? `${missionId}\0${resolvedRole}` : null;

  // Never show detail belonging to a different mission, role, or worker launch.
  const matchingDetail =
    detail !== null &&
    resolvedRole !== null &&
    detail.mission === missionId &&
    detail.role === resolvedRole &&
    (selectedTask === null ||
      selectedTask.kind === "lead" ||
      (detail.launch ?? null) === (selectedTask.launch ?? null))
      ? detail
      : null;

  const liveLines: readonly string[] | null = showingLead
    ? lead !== null
      ? outputRole === "lead" && output.length > 0
        ? output
        : lead.output
      : outputRole === "lead"
        ? output
        : null
    : resolvedRole === null
      ? []
      : outputRole === resolvedRole
        ? output
        : null;

  const isPaused = pausedSnapshot !== null && targetKey !== null && pausedSnapshot.key === targetKey;
  const displayedLines = isPaused ? pausedSnapshot.lines : liveLines;

  useEffect(() => {
    setPausedSnapshot((prev) => (prev && prev.key === targetKey ? prev : null));
    setOpenStepIds({});
    stickToBottomRef.current = true;
  }, [targetKey]);

  useEffect(() => {
    if (!inspectorOpen || !targetKey) {
      lastFocusedKeyRef.current = null;
      return;
    }
    if (lastFocusedKeyRef.current !== targetKey) {
      lastFocusedKeyRef.current = targetKey;
      headingRef.current?.focus({ preventScroll: true });
    }
  }, [inspectorOpen, targetKey]);

  useEffect(() => {
    if (!inspectorOpen || escapeDisabled) {
      return;
    }
    function handleKeyDown(e: KeyboardEvent) {
      if (e.key === "Escape") {
        e.preventDefault();
        onCloseInspector();
      }
    }
    document.addEventListener("keydown", handleKeyDown);
    return () => document.removeEventListener("keydown", handleKeyDown);
  }, [inspectorOpen, escapeDisabled, onCloseInspector]);

  useEffect(() => {
    const el = logRef.current;
    if (!el || isPaused || !stickToBottomRef.current) {
      return;
    }
    el.scrollTop = el.scrollHeight;
  }, [displayedLines, isPaused]);

  const confirmValid =
    confirmTarget !== null &&
    !stale &&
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
    if (!el) return;
    const distanceFromBottom = el.scrollHeight - el.scrollTop - el.clientHeight;
    stickToBottomRef.current = distanceFromBottom <= 24;
  }

  const taskIsTerminal =
    selectedTask !== null &&
    isTerminalWorkerState(selectedTask.state, selectedTask.kind === "lead" ? "lead" : "worker");
  const detailIsStaleNonTerminal =
    matchingDetail !== null && taskIsTerminal && !isTerminalWorkerDetail(matchingDetail);

  const isRunning =
    matchingDetail && !detailIsStaleNonTerminal
      ? matchingDetail.running
      : showingLead
        ? Boolean(lead?.running)
        : selectedTask?.lane === "in_progress" || Boolean(selectedWorker?.animating);

  const agentState =
    (matchingDetail && !detailIsStaleNonTerminal ? matchingDetail.state : "") ||
    (showingLead
      ? lead?.running
        ? "running"
        : "stopped"
      : selectedTask?.state || selectedWorker?.state || "idle");

  const harness =
    matchingDetail?.harness ||
    (showingLead ? lead?.harness || "lead" : selectedTask?.harness || selectedWorker?.harness || "");
  const model =
    matchingDetail?.model ||
    (showingLead ? lead?.model || "" : selectedTask?.model || selectedWorker?.model || "");
  const effort = matchingDetail?.effort || selectedTask?.effort || "";

  const agentTitle = showingLead
    ? "Autonomous lead"
    : resolvedRole ?? "No agent selected";

  const assignedChar: AssignedCharacter =
    (resolvedRole ? characters.get(resolvedRole) : undefined) ??
    fallbackCharacter(
      missionId,
      resolvedRole ?? "?",
      harness,
      showingLead ? "lead" : "worker",
    );

  const effectiveVerdict = selectedTask?.verdict || selectedWorker?.verdict || "";
  const pose = poseForState(agentState, {
    running: isRunning,
    approved: selectedTask?.approved ?? false,
    verdict: effectiveVerdict,
  });

  const canReapSelected =
    !stale &&
    (showingLead
      ? isLeadStoppable(missionActive, lead)
      : isWorkerReapable(missionActive, selectedTask));

  const isFinished =
    !isRunning &&
    (matchingDetail !== null
      ? matchingDetail.ended_at !== null ||
        isTerminalWorkerState(agentState, showingLead ? "lead" : "worker")
      : showingLead
        ? lead !== null && !lead.running
        : selectedTask !== null
          ? isTerminalWorkerState(selectedTask.state, selectedTask.kind === "lead" ? "lead" : "worker")
          : selectedWorker !== null && isTerminalWorkerState(selectedWorker.state, "worker"));

  const lastActivityAt = matchingDetail?.last_activity_at ?? selectedTask?.last_activity_at ?? null;
  const tokensUsed = matchingDetail?.tokens_used ?? selectedTask?.tokens_used ?? null;
  const costUsd = matchingDetail?.cost_usd ?? selectedTask?.cost_usd ?? null;
  const currentStepLabel =
    matchingDetail?.current?.label ||
    selectedTask?.current_step?.label ||
    (isRunning ? selectedTask?.summary || selectedWorker?.summary || "Working..." : "");

  const diffDisabledReason = getDiffDisabledReason(selectedTask);
  const canOpenDiff = !showingLead && resolvedRole !== null && diffDisabledReason === null;

  // All picker entries: lead (when present) + every worker, always (audit fix #3)
  const workerRoles = Array.from(
    new Set([
      ...tasks.filter((t) => t.kind === "worker" && t.role !== null).map((t) => t.role as string),
      ...workers.map((w) => w.name),
    ]),
  );

  const stepsNewestFirst = matchingDetail ? [...matchingDetail.steps].reverse() : [];

  const renderLogControl = () => (
    <div className="worker-log-section">
      <div className="worker-log-head">
        <span className="panel-meta">Raw log</span>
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
    </div>
  );

  const renderStopControl = () => (
    <>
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
            disabled={reaping || stale}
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
    </>
  );

  const renderPicker = () => {
    if ((!lead || workerNamedLead) && workerRoles.length === 0) {
      return null;
    }
    return (
      <div className="worker-picker" role="group" aria-label="Workers">
        {lead && !workerNamedLead && (
          <button
            type="button"
            aria-pressed={showingLead}
            onClick={(e) => onOpenWorker("lead", e.currentTarget)}
          >
            Lead ({lead.running ? "live" : "stopped"})
          </button>
        )}
        {workerRoles.map((role) => (
          <button
            key={role}
            type="button"
            aria-pressed={!showingLead && resolvedRole === role}
            onClick={(e) => onOpenWorker(role, e.currentTarget)}
          >
            {role}
          </button>
        ))}
      </div>
    );
  };

  if (!inspectorOpen) {
    const railSteps = stepsNewestFirst.slice(0, 5);
    return (
      <section className="panel" aria-labelledby="worker-rail-heading">
        <div className="panel-header">
          <div className="panel-title-group">
            <span
              className={`status-dot${isRunning ? " status-dot-live" : ""}`}
              aria-hidden="true"
            />
            <h2 id="worker-rail-heading" className="panel-title">
              {resolvedRole ? (
                <button
                  type="button"
                  className="worker-link-btn worker-link-heading"
                  onClick={(e) => onOpenWorker(resolvedRole, e.currentTarget)}
                >
                  {agentTitle}
                </button>
              ) : (
                agentTitle
              )}
            </h2>
            {resolvedRole && (
              <button
                type="button"
                className="btn-ghost"
                onClick={(e) => onOpenWorker(resolvedRole, e.currentTarget)}
              >
                Open worker
              </button>
            )}
          </div>
          <span className={isRunning ? "text-lime" : "text-secondary"} style={{ fontSize: "12px" }}>
            {agentState}
          </span>
        </div>

        <div className="rail-card-body">
          {renderPicker()}

          <div className="worker-rail-identity">
            {resolvedRole && (
              <button
                type="button"
                className="character-button"
                aria-label={`Inspect ${agentTitle}`}
                onClick={(e) => onOpenWorker(resolvedRole, e.currentTarget)}
              >
                <Character character={assignedChar} pose={pose} size={32} />
              </button>
            )}
            <div className="worker-rail-identity-text">
              <div className="text-secondary" style={{ fontSize: "12px" }}>
                {[harness, model, effort].filter(Boolean).join(" · ") || "—"}
              </div>
              <div className="worker-step-line" title={currentStepLabel || undefined}>
                {currentStepLabel || (isFinished ? `Ended: ${describeWorkerEndState(agentState, effectiveVerdict)}` : "No step yet")}
              </div>
            </div>
          </div>

          <div className="agent-meta-grid">
            <div className="agent-meta-item">
              <span className="agent-meta-label">
                {isFinished ? "Result" : "Current step"}
              </span>
              <ExpandableText
                text={
                  isFinished
                    ? selectedTask?.summary || selectedWorker?.summary || agentState
                    : currentStepLabel || agentState
                }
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
                    ? `${formatDuration(selectedTask.work_s)} work / ${formatDuration(selectedTask.wait_s)} wait`
                    : selectedWorker?.elapsed || "—"}
                </span>
              )}
            </div>
          </div>
          <div className="text-muted" style={{ fontSize: "12px" }}>
            {formatTokens(tokensUsed)} tok · {formatCost(costUsd)}
          </div>

          <div className="worker-section">
            <h3 className="review-section-label">Recent steps</h3>
            {detailError && (
              <div className="banner banner-error" role="alert">
                <span>{detailError}</span>
                <button type="button" onClick={onRetryDetail}>
                  Retry
                </button>
              </div>
            )}
            {matchingDetail?.notice && (
              <div className="banner banner-neutral" role="note">
                <span>{matchingDetail.notice}</span>
              </div>
            )}
            {detailLoading && !matchingDetail ? (
              <p className="text-muted" style={{ fontSize: "12px" }}>Loading steps...</p>
            ) : railSteps.length === 0 ? (
              <p className="text-muted" style={{ fontSize: "12px" }}>No steps recorded yet.</p>
            ) : (
              <ul className="worker-steps-list">
                {railSteps.map((step) => (
                  <li key={step.id} className="worker-step-item">
                    <div className="worker-step-head">
                      <span className="pill">{step.kind}</span>
                      <span className={stepStatusClass(step.status)}>{step.status}</span>
                      {step.duration_s !== null && (
                        <span className="text-muted mono" style={{ fontSize: "11px" }}>
                          {formatDuration(step.duration_s)}
                        </span>
                      )}
                    </div>
                    <div className="worker-step-label">{step.label}</div>
                  </li>
                ))}
              </ul>
            )}
          </div>

          <details className="worker-log-disclosure">
            <summary>Raw log</summary>
            {renderLogControl()}
          </details>

          <div style={{ fontSize: "12px" }}>
            <span className="text-muted">Next check: </span>
            <span>{nextAction || "Waiting for updates"}</span>
          </div>

          {renderStopControl()}
        </div>
      </section>
    );
  }

  return (
    <section
      className={`panel worker-view${isPhone ? " worker-view-phone" : ""}`}
      aria-labelledby="worker-view-heading"
      data-testid="worker-view"
    >
      <div className={`panel-header${isPhone ? " worker-view-sticky-bar" : ""}`}>
        <div className="panel-title-group">
          {isPhone && (
            <button type="button" onClick={onCloseInspector}>
              Back
            </button>
          )}
          <h2
            id="worker-view-heading"
            ref={headingRef}
            tabIndex={-1}
            className="panel-title"
          >
            {agentTitle}
          </h2>
          {assignedChar.profile && (
            <span className="panel-meta">{assignedChar.profile.name}</span>
          )}
        </div>
        {!isPhone && (
          <button type="button" className="btn-ghost" onClick={onCloseInspector}>
            Close
          </button>
        )}
      </div>

      <div className="worker-view-body">
        {renderPicker()}

        {/* 1. Character at 64px with name and line for current state */}
        <div className="worker-hero">
          <Character character={assignedChar} pose={pose} size={64} />
          <div className="worker-hero-text">
            {assignedChar.profile && (
              <>
                <div className="worker-char-name">{assignedChar.profile.name}</div>
                <p className="worker-char-line text-secondary">
                  {assignedChar.profile.lines[pose]}
                </p>
              </>
            )}
            {/* 2. Role, CLI, model and effort, state in words */}
            <div className="worker-meta-line">
              <span className="mono">{resolvedRole ?? "—"}</span>
              {harness && <span>{harness}</span>}
              {model && <span className="mono">{model}</span>}
              {effort && <span>effort: {effort}</span>}
              <span className={isRunning ? "pill pill-lime" : pose === "failed" ? "pill pill-red" : pose === "done" ? "pill pill-lime" : "pill"}>
                {agentState}
              </span>
            </div>
          </div>
        </div>

        {/* 3. Now (or how it ended and when) */}
        <div className="worker-now-block">
          {isFinished ? (
            <>
              <div className="agent-meta-label">Ended</div>
              <div className="worker-now-text">
                {describeWorkerEndState(agentState, effectiveVerdict)}
              </div>
              <div className="text-secondary" style={{ fontSize: "12px" }}>
                {matchingDetail?.ended_at ? (
                  <>
                    <LocalTime value={matchingDetail.ended_at} /> (
                    {formatRelativeTime(matchingDetail.ended_at)})
                  </>
                ) : lastActivityAt ? (
                  <>Last activity {formatRelativeTime(lastActivityAt)}</>
                ) : (
                  "End time not recorded"
                )}
              </div>
            </>
          ) : (
            <>
              <div className="agent-meta-label">Now</div>
              <div className="worker-now-text">
                {currentStepLabel || (detailLoading ? "Loading current step..." : "Waiting for next step")}
              </div>
              <div className="text-secondary" style={{ fontSize: "12px" }}>
                {lastActivityAt ? `Last activity ${formatRelativeTime(lastActivityAt)}` : "No activity time yet"}
              </div>
            </>
          )}
        </div>

        {detailError && (
          <div className="banner banner-error" role="alert">
            <span>{detailError}</span>
            <button type="button" onClick={onRetryDetail}>
              Retry
            </button>
          </div>
        )}

        {matchingDetail?.notice && (
          <div className="banner banner-neutral" role="note">
            <span>{matchingDetail.notice}</span>
          </div>
        )}

        {/* 4. Metrics: work time, wait time, tokens, cost */}
        <div className="worker-metrics-grid">
          <div className="agent-meta-item">
            <span className="agent-meta-label">Work time</span>
            <span className="text-lime">{selectedTask ? formatDuration(selectedTask.work_s) : "—"}</span>
          </div>
          <div className="agent-meta-item">
            <span className="agent-meta-label">Wait time</span>
            <span className={selectedTask && selectedTask.lane === "review" && selectedTask.wait_s > 0 ? "text-amber" : ""}>
              {selectedTask ? formatDuration(selectedTask.wait_s) : "—"}
            </span>
          </div>
          <div className="agent-meta-item">
            <span className="agent-meta-label">Tokens</span>
            <span>{formatTokens(tokensUsed)}</span>
          </div>
          <div className="agent-meta-item">
            <span className="agent-meta-label">Cost</span>
            <span>{formatCost(costUsd)}</span>
          </div>
        </div>

        {/* 5. Recent steps, newest first */}
        <div className="worker-section">
          <h3 className="review-section-label">Recent steps</h3>
          {detailLoading && !matchingDetail ? (
            <p className="text-muted" style={{ fontSize: "12px" }}>Loading steps...</p>
          ) : stepsNewestFirst.length === 0 ? (
            <p className="text-muted" style={{ fontSize: "12px" }}>No steps recorded yet.</p>
          ) : (
            <>
              {matchingDetail?.steps_truncated && (
                <p className="text-muted" style={{ fontSize: "11px", marginBottom: "6px" }}>
                  Older steps are not shown.
                </p>
              )}
              <ul className="worker-steps-list">
                {stepsNewestFirst.map((step) => {
                  const isOpen = Boolean(openStepIds[step.id]);
                  return (
                    <li key={step.id} className="worker-step-item">
                      <div className="worker-step-head">
                        <span className="pill">{step.kind}</span>
                        <span className={stepStatusClass(step.status)}>{step.status}</span>
                        {step.duration_s !== null && (
                          <span className="text-muted mono" style={{ fontSize: "11px" }}>
                            {formatDuration(step.duration_s)}
                          </span>
                        )}
                      </div>
                      <div className="worker-step-label">{step.label}</div>
                      {step.detail && (
                        <details
                          className="worker-step-detail"
                          open={isOpen}
                          onToggle={(e) => {
                            const nextOpen = e.currentTarget.open;
                            setOpenStepIds((prev) => {
                              if (nextOpen && prev[step.id]) return prev;
                              if (!nextOpen && !prev[step.id]) return prev;
                              const next = { ...prev };
                              if (nextOpen) next[step.id] = true;
                              else delete next[step.id];
                              return next;
                            });
                          }}
                        >
                          <summary>Details</summary>
                          <pre className="log-tail worker-step-pre">{step.detail}</pre>
                        </details>
                      )}
                    </li>
                  );
                })}
              </ul>
            </>
          )}
        </div>

        {/* 6. Task text */}
        <div className="worker-section">
          <h3 className="review-section-label">Task</h3>
          {matchingDetail?.task ? (
            <>
              <ExpandableText
                text={matchingDetail.task}
                lines={3}
                resetKey={targetKey ?? ""}
                className="text-secondary"
              />
              {matchingDetail.task_truncated && (
                <p className="text-muted" style={{ fontSize: "11px", marginTop: "4px" }}>
                  Task text truncated to 16 KiB.
                </p>
              )}
            </>
          ) : selectedTask?.title ? (
            <p className="text-secondary">{selectedTask.title}</p>
          ) : (
            <p className="text-muted" style={{ fontSize: "12px" }}>No task recorded.</p>
          )}
        </div>

        {/* 7. Changed files, linked to existing diff */}
        <div className="worker-section">
          <div className="worker-section-head">
            <h3 className="review-section-label">Changed files</h3>
            {!showingLead && resolvedRole && (
              <div className="diff-action-wrap">
                <button
                  type="button"
                  disabled={!canOpenDiff}
                  onClick={() => onViewDiff(resolvedRole)}
                >
                  View diff
                </button>
                {diffDisabledReason && (
                  <span className="text-muted" style={{ fontSize: "11px" }}>
                    {diffDisabledReason}
                  </span>
                )}
              </div>
            )}
          </div>
          {matchingDetail && matchingDetail.files.length > 0 ? (
            <ul className="worker-files-list">
              {matchingDetail.files.map((file) => (
                <li key={`${file.action}:${file.path}`} className="worker-file-row">
                  <span className={file.action === "edit" ? "pill pill-lime" : "pill"}>
                    {file.action}
                  </span>
                  {canOpenDiff && resolvedRole ? (
                    <button
                      type="button"
                      className="worker-link-btn mono"
                      onClick={() => onViewDiff(resolvedRole)}
                    >
                      {file.path}
                    </button>
                  ) : (
                    <span className="mono text-secondary">{file.path}</span>
                  )}
                  <span className="text-muted" style={{ fontSize: "11px" }}>
                    ×{file.count}
                  </span>
                </li>
              ))}
            </ul>
          ) : (
            <p className="text-muted" style={{ fontSize: "12px" }}>No files recorded yet.</p>
          )}
        </div>

        {/* 8. Claims with verdict and replay state */}
        {selectedTask && selectedTask.claims.length > 0 && (
          <div className="worker-section">
            <h3 className="review-section-label">Claims</h3>
            <ul className="claims-list">
              {selectedTask.claims.map((claim) => (
                <li key={claim.id} className="claim-item">
                  <div className="claim-item-head">
                    <span className="claim-id mono">{claim.id}</span>
                    <div style={{ display: "flex", gap: "5px", flexWrap: "wrap" }}>
                      {claim.verdict && <span className="pill">{claim.verdict}</span>}
                      <span className={replayPillClass(claim.replay)}>
                        replay: {claim.replay}
                      </span>
                    </div>
                  </div>
                  {claim.summary && <p className="text-secondary">{claim.summary}</p>}
                </li>
              ))}
            </ul>
          </div>
        )}

        {/* 9. Result summary and artifacts */}
        {(selectedTask?.summary || (selectedTask && selectedTask.artifacts.length > 0)) && (
          <div className="worker-section">
            <h3 className="review-section-label">Result</h3>
            {selectedTask?.summary && <p className="review-summary">{selectedTask.summary}</p>}
            {selectedTask && selectedTask.artifacts.length > 0 && (
              <p className="mono text-secondary">{selectedTask.artifacts.join(", ")}</p>
            )}
          </div>
        )}

        {/* 10. Raw log behind a disclosure */}
        <details className="worker-log-disclosure">
          <summary>Raw log</summary>
          {renderLogControl()}
        </details>

        <div style={{ fontSize: "12px" }}>
          <span className="text-muted">Next check: </span>
          <span>{nextAction || "Waiting for updates"}</span>
        </div>

        {/* 11. Stop control */}
        {renderStopControl()}
      </div>
    </section>
  );
}
