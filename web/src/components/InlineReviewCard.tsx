import { useState } from "react";
import {
  detectReviewChanges,
  formatDuration,
  shortSha,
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
  readonly onReapRole: (role: string, reason: string) => Promise<void>;
  readonly onResolveChecklist: (itemId: string, why: string, evidence: string) => Promise<void>;
}

function replayPillClass(replay: string): string {
  if (replay === "verified") {
    return "pill pill-lime";
  }
  if (replay === "failed") {
    return "pill pill-red";
  }
  return "pill pill-amber";
}

export function InlineReviewCard({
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
  const [confirmReap, setConfirmReap] = useState(false);
  const [reapReason, setReapReason] = useState("");
  const [resolveWhy, setResolveWhy] = useState("");
  const [resolveEvidence, setResolveEvidence] = useState("");

  const changeReasons = detectReviewChanges(draft.baseline, task);
  const hasChanges = changeReasons.length > 0;

  const isCompletedWorker =
    task.kind === "worker" &&
    task.role !== null &&
    task.launch !== null &&
    task.lane === "review" &&
    (task.state === "done" || task.state === "completed");

  const canApprove = missionActive && isCompletedWorker;
  const canRequestChanges = missionActive && isCompletedWorker;
  const canReap = missionActive && task.kind === "worker" && task.role !== null && task.lane !== "done";
  const isChecklistTodo = task.kind === "checklist" && task.lane === "todo" && missionActive;

  const pendingCommandClaims = task.claims.filter(
    (c) => c.verdict === "VERIFIED" && c.replay !== "verified" && c.command !== null,
  );
  const skippedCommandClaims = task.claims.filter(
    (c) => c.verdict === "VERIFIED" && c.replay !== "verified" && c.command === null,
  );

  const anyBusy = busyAction !== null;

  return (
    <div className="inline-review" data-testid={`review-card-${task.id}`}>
      {hasChanges && (
        <div className="banner banner-amber" role="alert">
          <div>
            <strong>Worker updated while this review card was open.</strong>
            <p className="text-secondary" style={{ marginTop: "3px" }}>
              Review the updated details before approving:
            </p>
            <ul className="structured-error-list">
              {changeReasons.map((reason) => (
                <li key={reason}>{reason}</li>
              ))}
            </ul>
          </div>
          <button type="button" onClick={onAcknowledgeChanges} disabled={anyBusy}>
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
                  {claim.command === null && claim.verdict === "VERIFIED" && claim.replay !== "verified" && (
                    <p className="text-muted" style={{ fontSize: "11px" }}>
                      No replay command recorded (will be skipped on approve).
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
                <div className="command-editor-list">
                  {pendingCommandClaims.map((claim) => {
                    const value = draft.claimCommands[claim.id] ?? claim.command ?? "";
                    const inputId = `cmd-${task.id}-${claim.id}`;
                    return (
                      <label key={claim.id} htmlFor={inputId} className="command-editor-field">
                        <span>
                          Claim <span className="mono">{claim.id}</span>
                        </span>
                        <input
                          id={inputId}
                          type="text"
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
              ) : (
                <p className="text-secondary" style={{ fontSize: "12px" }}>
                  No pending replay commands.
                  {skippedCommandClaims.length > 0
                    ? ` ${skippedCommandClaims.length} verified claim(s) have no command and will be skipped.`
                    : ""}
                </p>
              )}
              <p className="unsandboxed-note">
                Replay commands run unsandboxed on this computer. Review every command before approving.
              </p>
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

        {canReap && !confirmReap && (
          <button
            type="button"
            className="btn-ghost"
            onClick={() => setConfirmReap(true)}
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
            if (!draft.feedback.trim() || anyBusy) {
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
              disabled={anyBusy || !draft.feedback.trim()}
            >
              {busyAction === "request-changes" ? "Sending..." : "Send change request"}
            </button>
          </div>
        </form>
      )}

      {confirmReap && task.role !== null && (
        <ConfirmInline
          message={`Stop and reap worker "${task.role}"?`}
          confirmLabel="Confirm reap"
          busy={busyAction === "reap"}
          busyLabel="Reaping..."
          reason={reapReason}
          onReasonChange={setReapReason}
          onConfirm={async () => {
            await onReapRole(task.role as string, reapReason);
            setConfirmReap(false);
            setReapReason("");
          }}
          onCancel={() => {
            setConfirmReap(false);
            setReapReason("");
          }}
        />
      )}

      {isChecklistTodo && (
        <form
          className="checklist-resolve-form"
          onSubmit={(e) => {
            e.preventDefault();
            if (!resolveWhy.trim() || anyBusy) {
              return;
            }
            onResolveChecklist(task.id, resolveWhy.trim(), resolveEvidence.trim());
            setResolveWhy("");
            setResolveEvidence("");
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
