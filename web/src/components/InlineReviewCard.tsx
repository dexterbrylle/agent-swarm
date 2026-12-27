import { useEffect, useRef, useState } from "react";
import {
  detectReviewChanges,
  findConflictingClaimEdits,
  formatDuration,
  isClaimMissingCommand,
  isClaimReplayEligible,
  isConfirmationTargetValid,
  isTaskReviewActionable,
  isWorkerReapable,
  shortSha,
  type ClaimConflictResolution,
  type ReapWorkerTarget,
  type ReviewBaseline,
} from "../format";
import type {
  FailedClaimDetail,
  TaskRow,
  WorkerOption,
} from "../types";
import { ConfirmInline } from "./ConfirmInline";

export interface ReviewDraft {
  readonly baseline: ReviewBaseline;
  readonly claimCommands: Readonly<Record<string, string>>;
  readonly conflictResolutions: Readonly<Record<string, ClaimConflictResolution>>;
  readonly why: string;
  readonly feedbackOpen: boolean;
  readonly feedback: string;
  readonly provider: string;
  readonly profile: string;
  readonly error: {
    readonly message: string;
    readonly failedClaims: readonly FailedClaimDetail[];
    readonly conflicts: readonly string[];
  } | null;
}

interface InlineReviewCardProps {
  readonly missionId: string;
  readonly task: TaskRow;
  readonly draft: ReviewDraft;
  readonly missionActive: boolean;
  readonly options: readonly WorkerOption[];
  readonly busyAction: "approve" | "request-changes" | "reap" | "resolve" | null;
  readonly onUpdateDraft: (updater: (prev: ReviewDraft) => ReviewDraft) => void;
  readonly onAcknowledgeChanges: () => void;
  readonly onApprove: () => void;
  readonly onRequestChanges: () => void;
  readonly onViewDiff: (role: string) => void;
  readonly onReapRole: (target: ReapWorkerTarget, reason: string) => Promise<void>;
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
  missionActive,
  options,
  busyAction,
  onUpdateDraft,
  onAcknowledgeChanges,
  onApprove,
  onRequestChanges,
  onViewDiff,
  onReapRole,
  onResolveChecklist,
}: InlineReviewCardProps) {
  const [confirmReapTarget, setConfirmReapTarget] = useState<ReapWorkerTarget | null>(null);
  const [reapReason, setReapReason] = useState("");
  const [resolveWhy, setResolveWhy] = useState("");
  const [resolveEvidence, setResolveEvidence] = useState("");
  const reapTriggerRef = useRef<HTMLButtonElement | null>(null);
  const restoreReapFocusRef = useRef(false);

  const changeReasons = detectReviewChanges(draft.baseline, task, missionId);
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

  const anyBusy = busyAction !== null;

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
            Review updated details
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
                {task.branch_status.merged ? (
                  <>
                    Branch <span className="mono">{task.branch_status.branch}</span> merged into{" "}
                    <span className="mono">{task.branch_status.target_branch || "HEAD"}</span>
                  </>
                ) : (
                  <>
                    Merges <span className="mono">{task.branch_status.branch}</span> into{" "}
                    <span className="mono">{task.branch_status.target_branch || "current branch"}</span>
                  </>
                )}
              </div>
              <div className="text-secondary" style={{ fontSize: "11px" }}>
                HEAD <span className="mono">{shortSha(task.branch_status.head_sha)}</span> ·{" "}
                {task.branch_status.ahead_commits} ahead · {task.branch_status.changed_files} changed{" "}
                {task.branch_status.changed_files === 1 ? "file" : "files"}
              </div>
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
                <>
                  <div className="command-editor-list">
                    {pendingCommandClaims.map((claim) => {
                      const value = draft.claimCommands[claim.id] ?? claim.command ?? "";
                      const inputId = `cmd-${task.id}-${claim.id}`;
                      const lineCount = value.split("\n").length;
                      return (
                        <label key={claim.id} htmlFor={inputId} className="command-editor-field">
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
                      );
                    })}
                  </div>
                  <p className="unsandboxed-note">
                    Replay commands run unsandboxed on this computer. Review every command before approving.
                  </p>
                </>
              ) : (
                <p className="text-secondary" style={{ fontSize: "12px" }}>
                  No pending replay commands.
                </p>
              )}
              {skippedCommandClaims.length > 0 && (
                <div className="banner banner-neutral" role="note" style={{ marginTop: "8px" }}>
                  <div>
                    <strong>
                      {skippedCommandClaims.length === 1
                        ? "1 verified claim has no replay command."
                        : `${skippedCommandClaims.length} verified claims have no replay command.`}
                    </strong>
                    <p className="text-secondary" style={{ marginTop: "3px" }}>
                      Approve will skip{" "}
                      {skippedCommandClaims.map((claim, idx) => (
                        <span key={claim.id}>
                          {idx > 0 ? ", " : ""}
                          <span className="mono">{claim.id}</span>
                        </span>
                      ))}
                      , which will block the finish gate until verified or superseded.
                    </p>
                  </div>
                </div>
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
            disabled={anyBusy || hasChanges}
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
            disabled={anyBusy}
            aria-expanded={draft.feedbackOpen}
          >
            Request changes
          </button>
        )}

        {task.role !== null && (
          <button
            type="button"
            onClick={() => onViewDiff(task.role as string)}
            disabled={anyBusy}
          >
            View diff
          </button>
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
            disabled={anyBusy}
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
              disabled={anyBusy || hasChanges || !draft.feedback.trim()}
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
            await onReapRole(target, reapReason);
            setConfirmReapTarget(null);
            setReapReason("");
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
            if (!resolveWhy.trim() || anyBusy) {
              return;
            }
            const ok = await onResolveChecklist(
              missionId,
              task.id,
              resolveWhy.trim(),
              resolveEvidence.trim(),
            );
            if (ok) {
              setResolveWhy("");
              setResolveEvidence("");
            }
          }}
        >
          <input
            type="text"
            aria-label={`Reason to resolve ${task.id}`}
            placeholder="Reason to resolve this checklist item"
            value={resolveWhy}
            onChange={(e) => setResolveWhy(e.target.value)}
            required
            disabled={anyBusy}
          />
          <input
            type="text"
            aria-label={`Evidence for ${task.id}`}
            placeholder="Evidence (optional)"
            value={resolveEvidence}
            onChange={(e) => setResolveEvidence(e.target.value)}
            disabled={anyBusy}
          />
          <button type="submit" disabled={anyBusy || !resolveWhy.trim()}>
            {busyAction === "resolve" ? "Resolving..." : "Resolve item"}
          </button>
        </form>
      )}
    </div>
  );
}
