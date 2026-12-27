import { useEffect, useRef, useState } from "react";
import {
  detectReviewChanges,
  escapeHiddenCharsForDisplay,
  findConflictingClaimEdits,
  formatDuration,
  getDiffDisabledReason,
  inspectHiddenCommandChars,
  isBranchMergedForDisplay,
  isClaimMissingCommand,
  isClaimReplayEligible,
  isConfirmationTargetValid,
  isTaskReviewActionable,
  isUnmergedTargetMissing,
  isWorkerReapable,
  normalizeCarriageReturns,
  shortSha,
  type ClaimConflictResolution,
  type ReapWorkerTarget,
  type ReviewBaseline,
} from "../format";
import type {
  ChecklistResolutionDraft,
  FailedClaimDetail,
  TaskRow,
  WorkerOption,
} from "../types";
import { ConfirmInline } from "./ConfirmInline";

export interface ReviewDraft {
  readonly baseline: ReviewBaseline;
  readonly claimCommands: Readonly<Record<string, string>>;
  readonly conflictResolutions: Readonly<Record<string, ClaimConflictResolution>>;
  readonly confirmedHiddenCommands: Readonly<Record<string, string>>;
  readonly observedDiffHeadSha: string | null;
  readonly ignoredFiles: readonly string[];
  readonly acceptIgnored: boolean;
  readonly why: string;
  readonly feedbackOpen: boolean;
  readonly feedback: string;
  readonly provider: string;
  readonly profile: string;
  readonly error: {
    readonly message: string;
    readonly failedClaims: readonly FailedClaimDetail[];
    readonly conflicts: readonly string[];
    readonly ignoredFiles: readonly string[];
  } | null;
}

interface InlineReviewCardProps {
  readonly missionId: string;
  readonly task: TaskRow;
  readonly draft: ReviewDraft;
  readonly checklistDraft: ChecklistResolutionDraft;
  readonly missionActive: boolean;
  readonly stale?: boolean;
  readonly options: readonly WorkerOption[];
  readonly busyAction: "approve" | "request-changes" | "reap" | "resolve" | null;
  readonly onUpdateDraft: (updater: (prev: ReviewDraft) => ReviewDraft) => void;
  readonly onUpdateChecklistDraft: (patch: Partial<ChecklistResolutionDraft>) => void;
  readonly onAcknowledgeChanges: () => void;
  readonly onApprove: () => void;
  readonly onRequestChanges: () => void;
  readonly onViewDiff: (role: string) => void;
  readonly onReapRole: (target: ReapWorkerTarget, reason: string) => Promise<boolean>;
  readonly onResolveChecklist: (
    missionId: string,
    itemId: string,
    why: string,
    evidence: string,
  ) => Promise<boolean>;
}

function replayPillClass(replay: string): string {
  if (replay === "verified") {
    return "pill pill-lime";
  }
  if (replay === "failed") {
    return "pill pill-red";
  }
  if (replay === "superseded") {
    return "pill";
  }
  return "pill pill-amber";
}

export function InlineReviewCard({
  missionId,
  task,
  draft,
  checklistDraft,
  missionActive,
  stale = false,
  options,
  busyAction,
  onUpdateDraft,
  onUpdateChecklistDraft,
  onAcknowledgeChanges,
  onApprove,
  onRequestChanges,
  onViewDiff,
  onReapRole,
  onResolveChecklist,
}: InlineReviewCardProps) {
  const [confirmReapTarget, setConfirmReapTarget] = useState<ReapWorkerTarget | null>(null);
  const [reapReason, setReapReason] = useState("");
  const reapTriggerRef = useRef<HTMLButtonElement | null>(null);
  const restoreReapFocusRef = useRef(false);

  const liveChangeReasons = detectReviewChanges(draft.baseline, task, missionId);
  const hasDiffRevisionMismatch = Boolean(
    draft.observedDiffHeadSha && draft.observedDiffHeadSha !== draft.baseline.head_sha,
  );
  const snapshotMatchesObservedDiff =
    !hasDiffRevisionMismatch ||
    (task.branch_status?.head_sha ?? null) === draft.observedDiffHeadSha;
  const changeReasons =
    hasDiffRevisionMismatch && !snapshotMatchesObservedDiff
      ? [
          ...liveChangeReasons,
          `Diff returned commit ${shortSha(draft.observedDiffHeadSha)}, which differs from the reviewed commit ${shortSha(draft.baseline.head_sha)}. Refresh and review before approving.`,
        ]
      : liveChangeReasons;
  const hasChanges = changeReasons.length > 0;
  const conflicts = findConflictingClaimEdits(draft.baseline, draft.claimCommands, task);
  const hasUnresolvedConflicts = conflicts.some((conflict) => {
    const res = draft.conflictResolutions[conflict.id];
    return !res || res.recordedCommand !== conflict.recordedCommand;
  });

  const isCompletedWorker = isTaskReviewActionable(missionActive, task);
  const canApprove = isCompletedWorker;
  const canRequestChanges = isCompletedWorker;
  const canReap = isWorkerReapable(missionActive, task);
  const isChecklistTodo = task.kind === "checklist" && task.lane === "todo" && missionActive;
  const unmergedTargetMissing =
    isUnmergedTargetMissing(task) ||
    (task.branch_status !== null && !task.branch_status.merged && !draft.baseline.target_branch);

  const reapConfirmationValid = isConfirmationTargetValid(
    confirmReapTarget,
    missionId,
    missionActive,
    task,
    null,
  );

  useEffect(() => {
    if (confirmReapTarget !== null && !reapConfirmationValid) {
      setConfirmReapTarget(null);
      setReapReason("");
    }
  }, [confirmReapTarget, reapConfirmationValid]);

  useEffect(() => {
    if (confirmReapTarget === null && restoreReapFocusRef.current) {
      restoreReapFocusRef.current = false;
      reapTriggerRef.current?.focus();
    }
  }, [confirmReapTarget]);

  const pendingCommandClaims = task.claims.filter((c) => isClaimReplayEligible(c));
  const skippedCommandClaims = task.claims.filter((c) => isClaimMissingCommand(c));
  const stillSkippedClaims = skippedCommandClaims.filter(
    (c) => !(draft.claimCommands[c.id] ?? "").trim(),
  );
  const hasExecutableCommands =
    pendingCommandClaims.length > 0 ||
    skippedCommandClaims.some((c) => (draft.claimCommands[c.id] ?? "").trim().length > 0);

  const hasUnconfirmedHiddenChars = [
    ...pendingCommandClaims.map((c) => ({
      id: c.id,
      value: draft.claimCommands[c.id] ?? c.command ?? "",
    })),
    ...skippedCommandClaims
      .map((c) => ({
        id: c.id,
        value: draft.claimCommands[c.id] ?? "",
      }))
      .filter((entry) => entry.value.trim().length > 0),
  ].some(
    ({ id, value }) =>
      inspectHiddenCommandChars(value).length > 0 &&
      draft.confirmedHiddenCommands[id] !== value,
  );

  const anyBusy = busyAction !== null;
  const actionsDisabled = anyBusy || stale;
  const diffDisabledReason = getDiffDisabledReason(task);

  function renderHiddenCharsWarning(claimId: string, value: string) {
    const findings = inspectHiddenCommandChars(value);
    if (findings.length === 0) {
      return null;
    }
    const hasCr = findings.some((f) => f.kind === "cr");
    const confirmed = draft.confirmedHiddenCommands[claimId] === value;
    return (
      <div className="hidden-chars-warning" role="alert">
        <div>
          <strong>Hidden characters in claim {claimId}:</strong>{" "}
          {findings.map((f, idx) => (
            <span key={f.codePoint}>
              {idx > 0 ? ", " : ""}
              <span className="mono">
                {f.name} ×{f.count}
              </span>
            </span>
          ))}
          .
        </div>
        <pre className="log-tail hidden-chars-preview">
          {escapeHiddenCharsForDisplay(value)}
        </pre>
        <div className="hidden-chars-actions">
          {hasCr && (
            <button
              type="button"
              disabled={anyBusy}
              onClick={() => {
                const normalized = normalizeCarriageReturns(value);
                onUpdateDraft((prev) => ({
                  ...prev,
                  claimCommands: {
                    ...prev.claimCommands,
                    [claimId]: normalized,
                  },
                }));
              }}
            >
              Convert CR to LF ({claimId})
            </button>
          )}
          <label className="checkbox-row">
            <input
              type="checkbox"
              checked={confirmed}
              disabled={anyBusy}
              onChange={(e) => {
                const checked = e.target.checked;
                onUpdateDraft((prev) => {
                  const nextConfirmed = { ...prev.confirmedHiddenCommands };
                  if (checked) {
                    nextConfirmed[claimId] = value;
                  } else {
                    delete nextConfirmed[claimId];
                  }
                  return { ...prev, confirmedHiddenCommands: nextConfirmed };
                });
              }}
            />
            <span>
              I reviewed the hidden characters in claim {claimId} and want to run this exact command
            </span>
          </label>
        </div>
      </div>
    );
  }

  return (
    <div className="inline-review" data-testid={`review-card-${task.id}`}>
      {hasChanges && (
        <div className="banner banner-amber" role="alert">
          <div style={{ flex: "1 1 auto" }}>
            <strong>Worker updated while this review card was open.</strong>
            <p className="text-secondary" style={{ marginTop: "3px" }}>
              Review the updated details before approving or requesting changes:
            </p>
            <ul className="structured-error-list">
              {changeReasons.map((reason) => (
                <li key={reason}>{reason}</li>
              ))}
            </ul>

            {conflicts.length > 0 && (
              <div className="conflict-resolution-list">
                {conflicts.map((conflict) => {
                  const res = draft.conflictResolutions[conflict.id];
                  const activeChoice =
                    res && res.recordedCommand === conflict.recordedCommand ? res.choice : null;
                  return (
                    <div key={conflict.id} className="conflict-resolution-item">
                      <div>
                        Your edit for claim <span className="mono">{conflict.id}</span> conflicts
                        with the updated recorded command:
                      </div>
                      <pre className="log-tail" style={{ minHeight: "auto", maxHeight: "96px" }}>
                        {conflict.recordedCommand}
                      </pre>
                      <div className="conflict-resolution-actions">
                        <button
                          type="button"
                          aria-pressed={activeChoice === "keep-edit"}
                          disabled={anyBusy}
                          onClick={() =>
                            onUpdateDraft((prev) => ({
                              ...prev,
                              conflictResolutions: {
                                ...prev.conflictResolutions,
                                [conflict.id]: {
                                  choice: "keep-edit",
                                  recordedCommand: conflict.recordedCommand,
                                },
                              },
                            }))
                          }
                        >
                          Keep my edit ({conflict.id})
                        </button>
                        <button
                          type="button"
                          aria-pressed={activeChoice === "use-updated"}
                          disabled={anyBusy}
                          onClick={() =>
                            onUpdateDraft((prev) => ({
                              ...prev,
                              conflictResolutions: {
                                ...prev.conflictResolutions,
                                [conflict.id]: {
                                  choice: "use-updated",
                                  recordedCommand: conflict.recordedCommand,
                                },
                              },
                            }))
                          }
                        >
                          Use updated command ({conflict.id})
                        </button>
                      </div>
                    </div>
                  );
                })}
              </div>
            )}
          </div>
          <button
            type="button"
            onClick={onAcknowledgeChanges}
            disabled={anyBusy || hasUnresolvedConflicts}
          >
            {snapshotMatchesObservedDiff ? "Review updated details" : "Refresh review details"}
          </button>
        </div>
      )}

      {draft.error && (
        <div className="banner banner-error" role="alert">
          <div>
            <strong>{draft.error.message}</strong>
            {draft.error.failedClaims.length > 0 && (
              <ul className="structured-error-list">
                {draft.error.failedClaims.map((fc) => (
                  <li key={fc.id}>
                    <span className="mono">{fc.id}</span>: {fc.reason}
                  </li>
                ))}
              </ul>
            )}
            {draft.error.conflicts.length > 0 && (
              <div style={{ marginTop: "6px" }}>
                <span>Merge conflicts:</span>
                <ul className="structured-error-list mono">
                  {draft.error.conflicts.map((path) => (
                    <li key={path}>{path}</li>
                  ))}
                </ul>
              </div>
            )}
          </div>
        </div>
      )}

      {draft.ignoredFiles.length > 0 && (
        <div className="banner banner-amber" role="alert">
          <div style={{ width: "100%" }}>
            <strong>
              Untracked ignored files in worker worktree ({draft.ignoredFiles.length})
            </strong>
            <ul className="structured-error-list mono">
              {draft.ignoredFiles.map((path) => (
                <li key={path}>{path}</li>
              ))}
            </ul>
            <label className="checkbox-row" style={{ marginTop: "8px" }}>
              <input
                type="checkbox"
                checked={draft.acceptIgnored}
                disabled={anyBusy}
                onChange={(e) => {
                  const checked = e.target.checked;
                  onUpdateDraft((prev) => ({
                    ...prev,
                    acceptIgnored: checked,
                  }));
                }}
              />
              <span>Replay with these untracked files present</span>
            </label>
          </div>
        </div>
      )}

      <div className="inline-review-grid">
        <div>
          <h3 className="review-section-label">
            What {task.role ?? task.title} did
          </h3>
          <p className="review-summary">
            {task.summary || (task.kind === "checklist" ? task.title : "No summary reported.")}
          </p>

          {task.claims.length > 0 && (
            <ul className="claims-list" aria-label="Claims">
              {task.claims.map((claim) => (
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
                  {isClaimMissingCommand(claim) && (
                    <p className="text-muted" style={{ fontSize: "11px" }}>
                      No replay command recorded. Approve skips it and it will block the finish gate.
                    </p>
                  )}
                </li>
              ))}
            </ul>
          )}

          {task.artifacts.length > 0 && (
            <div style={{ marginTop: "8px" }}>
              <h4 className="review-section-label">Artifacts</h4>
              <p className="mono text-secondary">{task.artifacts.join(", ")}</p>
            </div>
          )}
        </div>

        <div style={{ display: "flex", flexDirection: "column", gap: "10px" }}>
          <div>
            <h3 className="review-section-label">Timing</h3>
            <p>
              Worked <span className="text-lime">{formatDuration(task.work_s)}</span>
              {task.wait_s > 0 && (
                <>
                  {" · "}
                  {task.lane === "review" ? "Waiting " : "Waited "}
                  <span className={task.lane === "review" ? "text-amber" : "text-secondary"}>
                    {formatDuration(task.wait_s)}
                  </span>
                  {task.lane === "review" ? " for you" : ""}
                </>
              )}
            </p>
            <p className="text-muted" style={{ fontSize: "12px", marginTop: "2px" }}>
              State: {task.state || task.lane}
              {task.verdict ? ` · Verdict: ${task.verdict}` : ""}
              {task.model ? ` · ${task.model}` : ""}
            </p>
          </div>

          {task.branch_status && (
            <div className="branch-merge-box">
              <div>
                {isBranchMergedForDisplay(task) ? (
                  <>
                    Branch <span className="mono">{task.branch_status.branch}</span> merged into{" "}
                    <span className="mono">{task.branch_status.target_branch || "HEAD"}</span>
                  </>
                ) : unmergedTargetMissing ? (
                  <>
                    Branch <span className="mono">{task.branch_status.branch}</span> has no named
                    target branch (project is at detached HEAD)
                  </>
                ) : (
                  <>
                    Merges <span className="mono">{task.branch_status.branch}</span> into{" "}
                    <span className="mono">{task.branch_status.target_branch}</span>
                  </>
                )}
              </div>
              <div className="text-secondary" style={{ fontSize: "11px" }}>
                HEAD <span className="mono">{shortSha(task.branch_status.head_sha)}</span> ·{" "}
                {task.branch_status.ahead_commits} ahead · {task.branch_status.changed_files} changed{" "}
                {task.branch_status.changed_files === 1 ? "file" : "files"}
              </div>
              {unmergedTargetMissing && (
                <div className="text-amber" role="status" style={{ fontSize: "11px" }}>
                  Approve is disabled until a target branch is checked out and shown on this card.
                </div>
              )}
              {task.branch_status.dirty && (
                <div className="text-amber" style={{ fontSize: "11px" }}>
                  Worktree has uncommitted changes. Commit or clean before approving.
                </div>
              )}
            </div>
          )}

          {canApprove && (
            <div>
              <h3 className="review-section-label">Commands Approve will run</h3>
              {pendingCommandClaims.length > 0 ? (
                <div className="command-editor-list">
                  {pendingCommandClaims.map((claim) => {
                    const value = draft.claimCommands[claim.id] ?? claim.command ?? "";
                    const inputId = `cmd-${task.id}-${claim.id}`;
                    const lineCount = value.split("\n").length;
                    return (
                      <div key={claim.id} className="command-editor-group">
                        <label htmlFor={inputId} className="command-editor-field">
                          <span>
                            Claim <span className="mono">{claim.id}</span>
                          </span>
                          <textarea
                            id={inputId}
                            rows={Math.min(8, Math.max(2, lineCount))}
                            spellCheck={false}
                            value={value}
                            disabled={anyBusy}
                            onChange={(e) => {
                              const nextVal = e.target.value;
                              onUpdateDraft((prev) => ({
                                ...prev,
                                claimCommands: {
                                  ...prev.claimCommands,
                                  [claim.id]: nextVal,
                                },
                              }));
                            }}
                          />
                        </label>
                        {renderHiddenCharsWarning(claim.id, value)}
                      </div>
                    );
                  })}
                </div>
              ) : (
                <p className="text-secondary" style={{ fontSize: "12px" }}>
                  No pending replay commands.
                </p>
              )}

              {skippedCommandClaims.length > 0 && (
                <div className="command-editor-list" style={{ marginTop: "8px" }}>
                  {stillSkippedClaims.length > 0 && (
                    <div className="banner banner-neutral" role="note">
                      <div>
                        <strong>
                          {stillSkippedClaims.length === 1
                            ? "1 verified claim has no replay command."
                            : `${stillSkippedClaims.length} verified claims have no replay command.`}
                        </strong>
                        <p className="text-secondary" style={{ marginTop: "3px" }}>
                          Approve will skip{" "}
                          {stillSkippedClaims.map((claim, idx) => (
                            <span key={claim.id}>
                              {idx > 0 ? ", " : ""}
                              <span className="mono">{claim.id}</span>
                            </span>
                          ))}
                          , which will block the finish gate until a command is provided, verified,
                          or superseded.
                        </p>
                      </div>
                    </div>
                  )}

                  {skippedCommandClaims.map((claim) => {
                    const value = draft.claimCommands[claim.id] ?? "";
                    const inputId = `cmd-${task.id}-${claim.id}`;
                    const lineCount = value ? value.split("\n").length : 2;
                    return (
                      <div key={claim.id} className="command-editor-group">
                        <label htmlFor={inputId} className="command-editor-field">
                          <span>
                            Optional command for claim <span className="mono">{claim.id}</span>
                          </span>
                          <textarea
                            id={inputId}
                            rows={Math.min(6, Math.max(2, lineCount))}
                            spellCheck={false}
                            value={value}
                            disabled={anyBusy}
                            placeholder="Add a command to replay this claim on Approve (optional)"
                            onChange={(e) => {
                              const nextVal = e.target.value;
                              onUpdateDraft((prev) => ({
                                ...prev,
                                claimCommands: {
                                  ...prev.claimCommands,
                                  [claim.id]: nextVal,
                                },
                              }));
                            }}
                          />
                        </label>
                        {value.trim().length > 0 && renderHiddenCharsWarning(claim.id, value)}
                      </div>
                    );
                  })}
                </div>
              )}

              {hasExecutableCommands && (
                <p className="unsandboxed-note">
                  Replay commands run unsandboxed on this computer. Review every command before approving.
                </p>
              )}
            </div>
          )}
        </div>
      </div>

      <div className="review-actions">
        {canApprove && (
          <button
            type="button"
            className="btn-approve"
            onClick={onApprove}
            disabled={actionsDisabled || hasChanges || unmergedTargetMissing || hasUnconfirmedHiddenChars}
          >
            {busyAction === "approve" ? "Approving..." : "Approve"}
          </button>
        )}

        {canRequestChanges && (
          <button
            type="button"
            onClick={() =>
              onUpdateDraft((prev) => ({
                ...prev,
                feedbackOpen: !prev.feedbackOpen,
              }))
            }
            disabled={actionsDisabled}
            aria-expanded={draft.feedbackOpen}
          >
            Request changes
          </button>
        )}

        {task.role !== null && (
          <span className="diff-action-wrap">
            <button
              type="button"
              onClick={() => onViewDiff(task.role as string)}
              disabled={anyBusy || diffDisabledReason !== null}
            >
              View diff
            </button>
            {diffDisabledReason && (
              <span className="text-muted" style={{ fontSize: "11px" }}>
                {diffDisabledReason}
              </span>
            )}
          </span>
        )}

        {canReap && !reapConfirmationValid && (
          <button
            ref={reapTriggerRef}
            type="button"
            className="btn-ghost"
            onClick={() => {
              if (!task.role) return;
              setConfirmReapTarget({
                kind: "worker",
                mission: missionId,
                role: task.role,
                launch: task.launch,
              });
            }}
            disabled={actionsDisabled}
          >
            Reap worker
          </button>
        )}
      </div>

      {canRequestChanges && draft.feedbackOpen && (
        <form
          className="review-feedback-box"
          onSubmit={(e) => {
            e.preventDefault();
            if (!draft.feedback.trim() || anyBusy || hasChanges) {
              return;
            }
            onRequestChanges();
          }}
        >
          <label className="form-field">
            <span className="form-field-label">Feedback for revision</span>
            <textarea
              value={draft.feedback}
              onChange={(e) => {
                const next = e.target.value;
                onUpdateDraft((prev) => ({ ...prev, feedback: next }));
              }}
              placeholder="Explain what needs to change in the follow-up revision..."
              required
              disabled={anyBusy}
            />
          </label>

          <div className="review-feedback-row">
            {options.length > 0 && (
              <label className="form-field" style={{ flex: "1 1 200px" }}>
                <span>Revision profile (optional)</span>
                <select
                  value={draft.profile && draft.provider ? `${draft.profile}::${draft.provider}` : ""}
                  disabled={anyBusy}
                  onChange={(e) => {
                    const val = e.target.value;
                    if (!val) {
                      onUpdateDraft((prev) => ({ ...prev, profile: "", provider: "" }));
                      return;
                    }
                    const [profile = "", provider = ""] = val.split("::");
                    onUpdateDraft((prev) => ({ ...prev, profile, provider }));
                  }}
                >
                  <option value="">Same as original worker</option>
                  {options
                    .filter((o) => o.installed)
                    .map((o) => (
                      <option
                        key={`${o.profile}::${o.provider}`}
                        value={`${o.profile}::${o.provider}`}
                      >
                        {o.profile} · {o.provider} ({o.model})
                      </option>
                    ))}
                </select>
              </label>
            )}

            <button
              type="submit"
              className="btn-neutral-light"
              disabled={actionsDisabled || hasChanges || !draft.feedback.trim()}
            >
              {busyAction === "request-changes" ? "Sending..." : "Send change request"}
            </button>
          </div>
        </form>
      )}

      {reapConfirmationValid && confirmReapTarget !== null && (
        <ConfirmInline
          message={`Stop and reap worker "${confirmReapTarget.role}"?`}
          confirmLabel="Confirm reap"
          busy={busyAction === "reap"}
          busyLabel="Reaping..."
          reason={reapReason}
          onReasonChange={setReapReason}
          onConfirm={async () => {
            const target = confirmReapTarget;
            const ok = await onReapRole(target, reapReason);
            if (ok) {
              setConfirmReapTarget(null);
              setReapReason("");
            }
          }}
          onCancel={() => {
            restoreReapFocusRef.current = true;
            setConfirmReapTarget(null);
            setReapReason("");
          }}
        />
      )}

      {isChecklistTodo && (
        <form
          className="checklist-resolve-form"
          onSubmit={async (e) => {
            e.preventDefault();
            if (!checklistDraft.why.trim() || anyBusy) {
              return;
            }
            await onResolveChecklist(
              missionId,
              task.id,
              checklistDraft.why.trim(),
              checklistDraft.evidence.trim(),
            );
          }}
        >
          <input
            type="text"
            aria-label={`Reason to resolve ${task.id}`}
            placeholder="Reason to resolve this checklist item"
            value={checklistDraft.why}
            onChange={(e) => onUpdateChecklistDraft({ why: e.target.value })}
            required
            disabled={anyBusy}
          />
          <input
            type="text"
            aria-label={`Evidence for ${task.id}`}
            placeholder="Evidence (optional)"
            value={checklistDraft.evidence}
            onChange={(e) => onUpdateChecklistDraft({ evidence: e.target.value })}
            disabled={anyBusy}
          />
          <button type="submit" disabled={actionsDisabled || !checklistDraft.why.trim()}>
            {busyAction === "resolve" ? "Resolving..." : "Resolve item"}
          </button>
        </form>
      )}
    </div>
  );
}
