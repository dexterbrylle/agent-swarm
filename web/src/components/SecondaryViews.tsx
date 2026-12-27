import { useEffect, useRef, useState } from "react";
import {
  formatDuration,
  formatMissionLabel,
  isConfirmationTargetValid,
  isLeadStoppable,
  isWorkerReapable,
  shortSha,
  type AbortMissionTarget,
  type ReapLeadTarget,
  type ReapWorkerTarget,
} from "../format";
import type { SetupInfo, WatchMission } from "../types";
import { ConfirmInline } from "./ConfirmInline";
import { ExpandableText } from "./ExpandableText";

export function NoTokenScreen({ expired = false }: { readonly expired?: boolean }) {
  return (
    <main className="page-body">
      <section className="state-screen" aria-labelledby="no-token-title">
        <img src="/scout.svg" alt="" className="state-screen-logo" />
        <h1 id="no-token-title">
          {expired
            ? "Session expired — open your private session link"
            : "Open your private session link"}
        </h1>
        <p>
          {expired ? (
            <>
              The dashboard rejected the saved session token (for example, after{" "}
              <span className="mono">asw watch --web</span> restarted). Polling and actions have
              been stopped.
            </>
          ) : (
            <>
              This cockpit requires the bearer token from the private URL printed by{" "}
              <span className="mono">asw watch --web</span>.
            </>
          )}
        </p>
        <p className="text-muted">
          Copy the full URL (including the <span className="mono">#token</span> fragment) from your
          terminal and open it in this browser tab.
        </p>
      </section>
    </main>
  );
}

export function EmptyMissionScreen({ onOpenNewSwarm }: { readonly onOpenNewSwarm: () => void }) {
  return (
    <section className="state-screen" aria-labelledby="empty-mission-title">
      <img src="/scout.svg" alt="" className="state-screen-logo" />
      <h1 id="empty-mission-title">Start your first swarm</h1>
      <p>
        Launch an autonomous lead or dispatch a custom wave of workers. Missions started from the
        terminal appear here automatically.
      </p>
      <div className="state-screen-actions">
        <button type="button" className="btn-neutral-light" onClick={onOpenNewSwarm}>
          New swarm
        </button>
      </div>
    </section>
  );
}

export function WaitingMissionScreen({
  requestedMission,
  reason,
  history,
  onSelectMission,
  onOpenNewSwarm,
}: {
  readonly requestedMission: string;
  readonly reason: string;
  readonly history: readonly string[];
  readonly onSelectMission: (missionId: string) => void;
  readonly onOpenNewSwarm: () => void;
}) {
  return (
    <section className="state-screen" aria-labelledby="waiting-mission-title">
      <img src="/scout.svg" alt="" className="state-screen-logo" />
      <h1 id="waiting-mission-title">Waiting for mission</h1>
      <p>
        {requestedMission ? (
          <>
            Mission <span className="mono">{requestedMission}</span> does not exist in this ledger yet.
          </>
        ) : (
          "Waiting for a mission to start in this workspace."
        )}
      </p>
      {reason && <p className="text-muted">{reason}</p>}
      <div className="state-screen-actions">
        <button type="button" className="btn-neutral-light" onClick={onOpenNewSwarm}>
          New swarm
        </button>
        {history.length > 0 && (
          <button type="button" onClick={() => onSelectMission("")}>
            Open current mission
          </button>
        )}
      </div>
      {history.length > 0 && (
        <div>
          <p className="text-muted" style={{ fontSize: "12px", marginBottom: "6px" }}>
            Recent missions
          </p>
          <div style={{ display: "flex", flexWrap: "wrap", gap: "6px" }}>
            {history.slice(0, 6).map((id) => (
              <button key={id} type="button" onClick={() => onSelectMission(id)}>
                {formatMissionLabel(id)}
              </button>
            ))}
          </div>
        </div>
      )}
    </section>
  );
}

export function ErrorStateScreen({
  title,
  message,
  onRetry,
}: {
  readonly title: string;
  readonly message: string;
  readonly onRetry: () => void;
}) {
  return (
    <section className="state-screen" role="alert" aria-labelledby="error-state-title">
      <h1 id="error-state-title" className="text-red">
        {title}
      </h1>
      <p>{message}</p>
      <div className="state-screen-actions">
        <button type="button" onClick={onRetry}>
          Retry connection
        </button>
      </div>
    </section>
  );
}

export function AgentsView({
  mission,
  missionActive,
  reapingRole,
  onInspectAgent,
  onViewDiff,
  onReapRole,
  onStopLead,
}: {
  readonly mission: WatchMission;
  readonly missionActive: boolean;
  readonly reapingRole: string | null;
  readonly onInspectAgent: (role: string) => void;
  readonly onViewDiff: (role: string) => void;
  readonly onReapRole: (target: ReapWorkerTarget, reason: string) => Promise<void>;
  readonly onStopLead: (target: ReapLeadTarget, reason: string) => Promise<void>;
}) {
  const [confirmTarget, setConfirmTarget] = useState<ReapWorkerTarget | ReapLeadTarget | null>(null);
  const [reason, setReason] = useState("");
  const lastTriggerRef = useRef<HTMLButtonElement | null>(null);
  const restoreFocusRef = useRef(false);

  const workerTasks = mission.tasks.filter((t) => t.kind === "worker");
  const matchedTask =
    confirmTarget?.kind === "worker"
      ? workerTasks.find((t) => t.role === confirmTarget.role) ?? null
      : null;

  const confirmValid = isConfirmationTargetValid(
    confirmTarget,
    mission.mission_id,
    missionActive,
    matchedTask,
    mission.lead,
  );

  useEffect(() => {
    if (confirmTarget !== null && !confirmValid) {
      setConfirmTarget(null);
      setReason("");
    }
  }, [confirmTarget, confirmValid]);

  useEffect(() => {
    if (confirmTarget === null && restoreFocusRef.current) {
      restoreFocusRef.current = false;
      lastTriggerRef.current?.focus();
    }
  }, [confirmTarget]);

  return (
    <section className="panel" aria-labelledby="agents-view-heading">
      <div className="panel-header">
        <h2 id="agents-view-heading" className="panel-title">
          Agents
        </h2>
        <span className="panel-meta">
          {workerTasks.length} workers{mission.lead ? " · 1 lead" : ""}
        </span>
      </div>

      {mission.lead && (
        <div
          className="panel-body"
          style={{
            borderBottom: "1px solid var(--border-subtle)",
            display: "flex",
            flexDirection: "column",
            gap: "8px",
          }}
        >
          <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: "8px", flexWrap: "wrap" }}>
            <div>
              <strong>Autonomous lead</strong>{" "}
              <span className="mono text-secondary">
                {mission.lead.harness} · {mission.lead.model}
              </span>
              <span
                className={mission.lead.running ? "pill pill-lime" : "pill"}
                style={{ marginLeft: "8px" }}
              >
                {mission.lead.running ? "running" : "stopped"}
              </span>
            </div>
            <div style={{ display: "flex", gap: "8px" }}>
              <button type="button" onClick={() => onInspectAgent("lead")}>
                Inspect log
              </button>
              {isLeadStoppable(missionActive, mission.lead) && (
                <button
                  type="button"
                  className="btn-danger"
                  disabled={reapingRole !== null}
                  onClick={(e) => {
                    lastTriggerRef.current = e.currentTarget;
                    setConfirmTarget({ kind: "lead", mission: mission.mission_id });
                  }}
                >
                  Stop lead
                </button>
              )}
            </div>
          </div>

          {confirmValid && confirmTarget?.kind === "lead" && (
            <ConfirmInline
              message="Stop the autonomous lead process?"
              confirmLabel="Confirm stop lead"
              busy={reapingRole === "__lead__"}
              busyLabel="Stopping..."
              reason={reason}
              onReasonChange={setReason}
              onConfirm={async () => {
                const target = confirmTarget;
                await onStopLead(target, reason);
                setConfirmTarget(null);
                setReason("");
              }}
              onCancel={() => {
                restoreFocusRef.current = true;
                setConfirmTarget(null);
                setReason("");
              }}
            />
          )}
        </div>
      )}

      <div className="table-scroll">
        <table className="data-table">
          <thead>
            <tr>
              <th>Role</th>
              <th>State</th>
              <th>Provider / model</th>
              <th>Work</th>
              <th>Wait</th>
              <th>Verdict</th>
              <th>Actions</th>
            </tr>
          </thead>
          <tbody>
            {workerTasks.length === 0 ? (
              <tr>
                <td colSpan={7} className="text-muted">
                  No workers spawned yet.
                </td>
              </tr>
            ) : (
              workerTasks.map((task) => {
                const role = task.role ?? task.id;
                const canReap = isWorkerReapable(missionActive, task);
                const confirmingThis =
                  confirmValid &&
                  confirmTarget?.kind === "worker" &&
                  confirmTarget.role === role;
                return (
                  <tr key={task.id}>
                    <td>
                      <strong>{role}</strong>
                      {task.summary && (
                        <ExpandableText
                          text={task.summary}
                          lines={2}
                          resetKey={`${mission.mission_id}\0${task.id}`}
                          className="text-secondary agent-table-summary"
                        />
                      )}
                    </td>
                    <td>{task.state || task.lane}</td>
                    <td className="mono">
                      {[task.provider, task.model].filter(Boolean).join(" / ") || "—"}
                    </td>
                    <td className="text-lime">{formatDuration(task.work_s)}</td>
                    <td className={task.lane === "review" && task.wait_s > 0 ? "text-amber" : "text-secondary"}>
                      {formatDuration(task.wait_s)}
                    </td>
                    <td>{task.verdict || "—"}</td>
                    <td>
                      <div style={{ display: "flex", gap: "6px", flexWrap: "wrap" }}>
                        <button type="button" onClick={() => onInspectAgent(role)}>
                          Log
                        </button>
                        <button type="button" onClick={() => onViewDiff(role)}>
                          Diff
                        </button>
                        {canReap && (
                          <button
                            type="button"
                            className="btn-danger"
                            disabled={reapingRole !== null}
                            onClick={(e) => {
                              if (!task.role) return;
                              lastTriggerRef.current = e.currentTarget;
                              setConfirmTarget({
                                kind: "worker",
                                mission: mission.mission_id,
                                role: task.role,
                                launch: task.launch,
                              });
                            }}
                          >
                            Reap
                          </button>
                        )}
                      </div>
                      {confirmingThis && confirmTarget?.kind === "worker" && (
                        <div style={{ marginTop: "8px" }}>
                          <ConfirmInline
                            message={`Stop and reap worker "${confirmTarget.role}"?`}
                            confirmLabel="Confirm reap"
                            busy={reapingRole === confirmTarget.role}
                            busyLabel="Reaping..."
                            reason={reason}
                            onReasonChange={setReason}
                            onConfirm={async () => {
                              const target = confirmTarget;
                              await onReapRole(target, reason);
                              setConfirmTarget(null);
                              setReason("");
                            }}
                            onCancel={() => {
                              restoreFocusRef.current = true;
                              setConfirmTarget(null);
                              setReason("");
                            }}
                          />
                        </div>
                      )}
                    </td>
                  </tr>
                );
              })
            )}
          </tbody>
        </table>
      </div>
    </section>
  );
}

export function CodebaseView({
  setup,
  mission,
  onViewDiff,
}: {
  readonly setup: SetupInfo | null;
  readonly mission: WatchMission;
  readonly onViewDiff: (role: string) => void;
}) {
  const branches = mission.tasks.filter((t) => t.branch_status !== null);

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: "14px" }}>
      <section className="panel" aria-labelledby="repo-status-heading">
        <div className="panel-header">
          <h2 id="repo-status-heading" className="panel-title">
            Repository
          </h2>
          <span className="pill">
            {!setup?.is_git_repo ? "not a git repo" : setup.dirty ? "dirty working tree" : "clean working tree"}
          </span>
        </div>
        <div className="panel-body" style={{ display: "flex", gap: "20px", flexWrap: "wrap" }}>
          <div>
            <div className="agent-meta-label">Project</div>
            <div>{setup?.project || "Workspace"}</div>
          </div>
          <div>
            <div className="agent-meta-label">Current branch</div>
            <div className="mono">{setup?.branch ?? "detached HEAD"}</div>
          </div>
          <div>
            <div className="agent-meta-label">Worker branches</div>
            <div>{branches.length}</div>
          </div>
        </div>
      </section>

      <section className="panel" aria-labelledby="worker-branches-heading">
        <div className="panel-header">
          <h2 id="worker-branches-heading" className="panel-title">
            Worker branches and diffs
          </h2>
          <span className="panel-meta">{branches.length} branches</span>
        </div>
        <div className="table-scroll">
          <table className="data-table">
            <thead>
              <tr>
                <th>Worker</th>
                <th>Branch</th>
                <th>Target</th>
                <th>HEAD</th>
                <th>Status</th>
                <th>Changes</th>
                <th>Diff</th>
              </tr>
            </thead>
            <tbody>
              {branches.length === 0 ? (
                <tr>
                  <td colSpan={7} className="text-muted">
                    No worker branches in this mission.
                  </td>
                </tr>
              ) : (
                branches.map((task) => {
                  const bs = task.branch_status;
                  if (!bs) return null;
                  const role = task.role ?? task.id;
                  return (
                    <tr key={task.id}>
                      <td><strong>{role}</strong></td>
                      <td className="mono">{bs.branch}</td>
                      <td className="mono">{bs.target_branch || "HEAD"}</td>
                      <td className="mono">{shortSha(bs.head_sha)}</td>
                      <td>
                        <span className="pill">
                          {bs.merged ? "merged" : bs.dirty ? "dirty" : "unmerged"}
                        </span>
                      </td>
                      <td>
                        {bs.ahead_commits} ahead · {bs.changed_files} files
                      </td>
                      <td>
                        <button type="button" onClick={() => onViewDiff(role)}>
                          View diff
                        </button>
                      </td>
                    </tr>
                  );
                })
              )}
            </tbody>
          </table>
        </div>
      </section>
    </div>
  );
}

const GATE_DESCRIPTIONS: Readonly<Record<string, string>> = {
  G1: "Liveness: no running workers or live mission process groups.",
  G2: "Coverage: all required checklist items resolved and no inconclusive claims.",
  G3: "Integrity: held-out or test suite passes on clean base plus allowed paths.",
  G4: "Evidence: every verified claim has replay or artifact verification.",
};

export function GatesView({
  mission,
  missionActive,
  finishing,
  aborting,
  resolvingId,
  finishError,
  onFinish,
  onAbort,
  onResolveItem,
}: {
  readonly mission: WatchMission;
  readonly missionActive: boolean;
  readonly finishing: boolean;
  readonly aborting: boolean;
  readonly resolvingId: string | null;
  readonly finishError: { readonly message: string; readonly gates: Readonly<Record<string, unknown>> | null } | null;
  readonly onFinish: () => void;
  readonly onAbort: (target: AbortMissionTarget, reason: string) => Promise<void>;
  readonly onResolveItem: (
    missionId: string,
    itemId: string,
    why: string,
    evidence: string,
  ) => Promise<boolean>;
}) {
  const [confirmAbortTarget, setConfirmAbortTarget] = useState<AbortMissionTarget | null>(null);
  const [abortReason, setAbortReason] = useState("");
  const [draftWhy, setDraftWhy] = useState<Record<string, string>>({});
  const [draftEvidence, setDraftEvidence] = useState<Record<string, string>>({});
  const abortTriggerRef = useRef<HTMLButtonElement | null>(null);
  const restoreAbortFocusRef = useRef(false);

  const confirmAbortValid = isConfirmationTargetValid(
    confirmAbortTarget,
    mission.mission_id,
    missionActive,
    null,
    null,
  );

  useEffect(() => {
    if (confirmAbortTarget !== null && !confirmAbortValid) {
      setConfirmAbortTarget(null);
      setAbortReason("");
    }
  }, [confirmAbortTarget, confirmAbortValid]);

  useEffect(() => {
    if (confirmAbortTarget === null && restoreAbortFocusRef.current) {
      restoreAbortFocusRef.current = false;
      abortTriggerRef.current?.focus();
    }
  }, [confirmAbortTarget]);

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: "14px" }}>
      <section className="panel" aria-labelledby="gates-panel-heading">
        <div className="panel-header">
          <div className="panel-title-group">
            <h2 id="gates-panel-heading" className="panel-title">
              Finish gates
            </h2>
            <span className="panel-meta">
              {mission.checks_done}/{mission.checks_total} checklist resolved
            </span>
          </div>
          {missionActive && (
            <div style={{ display: "flex", gap: "8px", flexWrap: "wrap" }}>
              <button type="button" className="btn-neutral-light" onClick={onFinish} disabled={finishing || aborting}>
                {finishing ? "Finishing..." : "Finish mission"}
              </button>
              <button
                ref={abortTriggerRef}
                type="button"
                className="btn-danger"
                onClick={() => setConfirmAbortTarget({ kind: "abort", mission: mission.mission_id })}
                disabled={finishing || aborting}
              >
                Abort mission
              </button>
            </div>
          )}
        </div>

        <div className="panel-body" style={{ display: "flex", flexDirection: "column", gap: "10px" }}>
          {finishError && (
            <div className="banner banner-error" role="alert">
              <div>
                <strong>{finishError.message}</strong>
                {finishError.gates && (
                  <pre className="log-tail" style={{ marginTop: "8px", minHeight: "auto", maxHeight: "160px" }}>
                    {JSON.stringify(finishError.gates, null, 2)}
                  </pre>
                )}
              </div>
            </div>
          )}

          {confirmAbortValid && confirmAbortTarget !== null && (
            <ConfirmInline
              message="Abort this mission? Running workers and the lead will be stopped."
              confirmLabel="Confirm abort"
              busy={aborting}
              busyLabel="Aborting..."
              reason={abortReason}
              onReasonChange={setAbortReason}
              onConfirm={async () => {
                const target = confirmAbortTarget;
                await onAbort(target, abortReason);
                setConfirmAbortTarget(null);
                setAbortReason("");
              }}
              onCancel={() => {
                restoreAbortFocusRef.current = true;
                setConfirmAbortTarget(null);
                setAbortReason("");
              }}
            />
          )}

          <p className="text-secondary">
            <strong>Done predicate:</strong> {mission.done || "None recorded"}
          </p>

          <div>
            {mission.gates.map((gate) => (
              <div key={gate.id} className="gate-row" style={{ paddingInline: 0 }}>
                <div>
                  <span className="mono">{gate.id}</span>{" "}
                  <span className="text-secondary">{GATE_DESCRIPTIONS[gate.id] ?? ""}</span>
                </div>
                <span
                  className={
                    gate.status.toLowerCase() === "ok"
                      ? "pill pill-lime"
                      : gate.status.toLowerCase() === "block"
                        ? "pill pill-red"
                        : "pill pill-amber"
                  }
                >
                  {gate.status}
                </span>
              </div>
            ))}
          </div>
        </div>
      </section>

      <section className="panel" aria-labelledby="checklist-panel-heading">
        <div className="panel-header">
          <h2 id="checklist-panel-heading" className="panel-title">
            Checklist
          </h2>
          <span className="panel-meta">
            {mission.checks_done} of {mission.checks_total} resolved
          </span>
        </div>
        <div className="panel-body" style={{ display: "flex", flexDirection: "column", gap: "10px" }}>
          {mission.checks.length === 0 ? (
            <p className="text-muted">No checklist items in this mission.</p>
          ) : (
            mission.checks.map((item) => (
              <div key={item.id} className="claim-item">
                <div className="claim-item-head">
                  <div>
                    <span className="mono">{item.id}</span> · {item.item}
                  </div>
                  <span className={item.resolved ? "pill pill-lime" : "pill pill-amber"}>
                    {item.resolved ? "resolved" : "open"}
                  </span>
                </div>

                {!item.resolved && missionActive && (
                  <form
                    className="checklist-resolve-form"
                    onSubmit={async (e) => {
                      e.preventDefault();
                      const why = (draftWhy[item.id] ?? "").trim();
                      if (!why || resolvingId !== null) return;
                      const ok = await onResolveItem(
                        mission.mission_id,
                        item.id,
                        why,
                        (draftEvidence[item.id] ?? "").trim(),
                      );
                      if (ok) {
                        setDraftWhy((prev) => ({ ...prev, [item.id]: "" }));
                        setDraftEvidence((prev) => ({ ...prev, [item.id]: "" }));
                      }
                    }}
                  >
                    <input
                      type="text"
                      aria-label={`Reason to resolve ${item.id}`}
                      placeholder="Reason to resolve"
                      value={draftWhy[item.id] ?? ""}
                      onChange={(e) => setDraftWhy((prev) => ({ ...prev, [item.id]: e.target.value }))}
                      required
                      disabled={resolvingId !== null}
                    />
                    <input
                      type="text"
                      aria-label={`Evidence for ${item.id}`}
                      placeholder="Evidence (optional)"
                      value={draftEvidence[item.id] ?? ""}
                      onChange={(e) => setDraftEvidence((prev) => ({ ...prev, [item.id]: e.target.value }))}
                      disabled={resolvingId !== null}
                    />
                    <button type="submit" disabled={resolvingId !== null || !(draftWhy[item.id] ?? "").trim()}>
                      {resolvingId === item.id ? "Resolving..." : "Resolve"}
                    </button>
                  </form>
                )}
              </div>
            ))
          )}
        </div>
      </section>
    </div>
  );
}
