import type { LeadState, TaskClaim, TaskRow, WatchMission } from "./types";

export function formatDuration(seconds: number | null): string {
  if (seconds === null || !Number.isFinite(seconds)) {
    return "—";
  }
  const s = Math.max(0, Math.round(seconds));
  if (s < 60) {
    return `${s}s`;
  }
  if (s < 3600) {
    const mins = Math.floor(s / 60);
    const rem = s % 60;
    return rem === 0 ? `${mins}m` : `${mins}m ${rem}s`;
  }
  if (s < 86400) {
    const hours = Math.floor(s / 3600);
    const mins = Math.floor((s % 3600) / 60);
    return mins === 0 ? `${hours}h` : `${hours}h ${mins}m`;
  }
  const days = Math.floor(s / 86400);
  const hours = Math.floor((s % 86400) / 3600);
  return hours === 0 ? `${days}d` : `${days}d ${hours}h`;
}

export function formatMetricDuration(seconds: number | null): string {
  if (seconds === null || !Number.isFinite(seconds)) {
    return "—";
  }
  const s = Math.max(0, seconds);
  if (s < 60) {
    return `${Math.round(s)} s`;
  }
  if (s < 3600) {
    const mins = Math.round(s / 60);
    return `${mins} min`;
  }
  if (s < 86400) {
    const hours = s / 3600;
    return hours >= 10 ? `${Math.round(hours)} h` : `${hours.toFixed(1)} h`;
  }
  const days = s / 86400;
  return days >= 10 ? `${Math.round(days)} days` : `${days.toFixed(1)} days`;
}

export function formatUsd(amount: number | null): string {
  if (amount === null || !Number.isFinite(amount)) {
    return "—";
  }
  if (amount === 0) {
    return "$0.00";
  }
  if (amount < 0.01) {
    return `$${amount.toFixed(4)}`;
  }
  return `$${amount.toFixed(2)}`;
}

export function formatTokens(count: number | null): string {
  if (count === null || !Number.isFinite(count)) {
    return "—";
  }
  if (count >= 1_000_000) {
    return `${(count / 1_000_000).toFixed(1)}M`;
  }
  if (count >= 1_000) {
    return `${(count / 1_000).toFixed(1)}k`;
  }
  return String(Math.round(count));
}

export function formatMissionLabel(id: string): string {
  const trimmed = id.replace(/^web-(.*)-[a-f0-9]{8}$/, "$1").replaceAll("-", " ");
  if (!trimmed) {
    return id;
  }
  return trimmed.charAt(0).toUpperCase() + trimmed.slice(1);
}

export function shortSha(sha: string | null): string {
  if (!sha) {
    return "—";
  }
  return sha.slice(0, 7);
}

export interface TimelineBarSpan {
  readonly hasWork: boolean;
  readonly workLeftPct: number;
  readonly workWidthPct: number;
  readonly hasWait: boolean;
  readonly waitLeftPct: number;
  readonly waitWidthPct: number;
}

const MIN_VISIBLE_PCT = 0.8;

function clampPct(value: number): number {
  if (!Number.isFinite(value)) {
    return 0;
  }
  return Math.min(100, Math.max(0, value));
}

export function computeTimelineSpan(task: TaskRow, totalSeconds: number): TimelineBarSpan {
  const axis = Math.max(totalSeconds, 1);

  let hasWork = false;
  let workLeftPct = 0;
  let workWidthPct = 0;

  if (task.work_began_s !== null) {
    const start = Math.max(0, Math.min(axis, task.work_began_s));
    const endRaw = task.work_ended_s !== null ? task.work_ended_s : axis;
    const end = Math.max(start, Math.min(axis, endRaw));
    const rawLeft = clampPct((start / axis) * 100);
    const rawWidth = clampPct(((end - start) / axis) * 100);
    if (rawWidth > 0 || task.work_s > 0 || task.lane === "in_progress") {
      hasWork = true;
      workLeftPct = Math.min(rawLeft, 100 - MIN_VISIBLE_PCT);
      workWidthPct = Math.min(100 - workLeftPct, Math.max(MIN_VISIBLE_PCT, rawWidth));
    }
  }

  let hasWait = false;
  let waitLeftPct = 0;
  let waitWidthPct = 0;

  if (task.wait_began_s !== null && task.wait_s > 0) {
    const start = Math.max(0, Math.min(axis, task.wait_began_s));
    const endRaw = task.wait_ended_s !== null ? task.wait_ended_s : axis;
    const end = Math.max(start, Math.min(axis, endRaw));
    const rawLeft = clampPct((start / axis) * 100);
    const rawWidth = clampPct(((end - start) / axis) * 100);
    hasWait = true;
    const minLeft = hasWork ? Math.min(100 - MIN_VISIBLE_PCT, workLeftPct + workWidthPct) : 0;
    const computedLeft = Math.max(rawLeft, minLeft);
    waitLeftPct = Math.min(computedLeft, 100 - MIN_VISIBLE_PCT);
    waitWidthPct = Math.min(100 - waitLeftPct, Math.max(MIN_VISIBLE_PCT, rawWidth));
  }

  return {
    hasWork,
    workLeftPct,
    workWidthPct,
    hasWait,
    waitLeftPct,
    waitWidthPct,
  };
}

export function describeTaskTiming(task: TaskRow): string {
  const parts: string[] = [];
  if (task.work_s > 0 || task.work_began_s !== null) {
    parts.push(`worked ${formatDuration(task.work_s)}`);
  }
  if (task.wait_s > 0) {
    const label = task.lane === "review" ? "waiting" : "waited";
    parts.push(`${label} ${formatDuration(task.wait_s)}`);
  }
  if (parts.length === 0) {
    return task.lane === "todo" ? "Not started" : task.state || task.lane;
  }
  return parts.join(", ");
}

export function isClaimReplayEligible(claim: TaskClaim): boolean {
  return (
    claim.verdict === "VERIFIED" &&
    claim.replay !== "verified" &&
    claim.replay !== "superseded" &&
    claim.command !== null
  );
}

export function isClaimMissingCommand(claim: TaskClaim): boolean {
  return (
    claim.verdict === "VERIFIED" &&
    claim.replay !== "verified" &&
    claim.replay !== "superseded" &&
    claim.command === null
  );
}

export function buildInitialClaimCommands(task: TaskRow): Record<string, string> {
  const map: Record<string, string> = {};
  for (const claim of task.claims) {
    if (isClaimReplayEligible(claim) && claim.command !== null) {
      map[claim.id] = claim.command;
    }
  }
  return map;
}

export interface ReviewBaseline {
  readonly mission: string;
  readonly role: string | null;
  readonly launch: string | null;
  readonly head_sha: string | null;
  readonly target_branch: string | null;
  readonly executableClaims: Readonly<Record<string, string>>;
}

export function captureReviewBaseline(task: TaskRow, mission: string = ""): ReviewBaseline {
  return {
    mission,
    role: task.role,
    launch: task.launch,
    head_sha: task.branch_status?.head_sha ?? null,
    target_branch: task.branch_status?.target_branch || null,
    executableClaims: buildInitialClaimCommands(task),
  };
}

export function detectReviewChanges(
  baseline: ReviewBaseline,
  currentTask: TaskRow,
  currentMission: string = baseline.mission,
): readonly string[] {
  const reasons: string[] = [];

  if (baseline.mission !== currentMission) {
    reasons.push("Mission changed");
  }

  if (baseline.role !== currentTask.role) {
    reasons.push("Worker role changed");
  }

  if (baseline.launch !== currentTask.launch) {
    reasons.push("Worker launch updated");
  }

  const currentSha = currentTask.branch_status?.head_sha ?? null;
  if (baseline.head_sha !== currentSha) {
    reasons.push(`Branch HEAD changed (${shortSha(baseline.head_sha)} to ${shortSha(currentSha)})`);
  }

  const currentTargetBranch = currentTask.branch_status?.target_branch || null;
  if (baseline.target_branch !== currentTargetBranch) {
    reasons.push(
      `Target branch changed (${baseline.target_branch ?? "none"} to ${currentTargetBranch ?? "none"})`,
    );
  }

  const currentExecutable = buildInitialClaimCommands(currentTask);
  const baseIds = Object.keys(baseline.executableClaims);

  for (const id of baseIds) {
    if (!(id in currentExecutable)) {
      reasons.push(`Claim ${id} is no longer pending replay`);
    } else if (baseline.executableClaims[id] !== currentExecutable[id]) {
      reasons.push(`Command changed for claim ${id}`);
    }
  }

  for (const id of Object.keys(currentExecutable)) {
    if (!(id in baseline.executableClaims)) {
      reasons.push(`Claim ${id} became eligible for replay`);
    }
  }

  return reasons;
}

export interface ClaimEditConflict {
  readonly id: string;
  readonly baselineCommand: string;
  readonly editedCommand: string;
  readonly recordedCommand: string;
}

export type ClaimConflictChoice = "keep-edit" | "use-updated";

export interface ClaimConflictResolution {
  readonly choice: ClaimConflictChoice;
  readonly recordedCommand: string;
}

export function findConflictingClaimEdits(
  baseline: ReviewBaseline,
  draftClaimCommands: Readonly<Record<string, string>>,
  currentTask: TaskRow,
): readonly ClaimEditConflict[] {
  const currentExecutable = buildInitialClaimCommands(currentTask);
  const conflicts: ClaimEditConflict[] = [];

  for (const [id, recordedCommand] of Object.entries(currentExecutable)) {
    const baselineCommand = baseline.executableClaims[id];
    if (baselineCommand === undefined || baselineCommand === recordedCommand) {
      continue;
    }
    const editedCommand = draftClaimCommands[id];
    if (
      editedCommand !== undefined &&
      editedCommand !== baselineCommand &&
      editedCommand !== recordedCommand
    ) {
      conflicts.push({ id, baselineCommand, editedCommand, recordedCommand });
    }
  }

  return conflicts;
}

export function reconcileClaimCommands(
  baseline: ReviewBaseline,
  draftClaimCommands: Readonly<Record<string, string>>,
  currentTask: TaskRow,
  resolutions: Readonly<Record<string, ClaimConflictResolution>> = {},
): Record<string, string> {
  const currentExecutable = buildInitialClaimCommands(currentTask);
  const next: Record<string, string> = {};

  for (const [id, recordedCommand] of Object.entries(currentExecutable)) {
    const baselineCommand = baseline.executableClaims[id];
    const draftValue = draftClaimCommands[id];

    if (baselineCommand === undefined) {
      next[id] = recordedCommand;
    } else if (baselineCommand === recordedCommand) {
      next[id] = draftValue ?? recordedCommand;
    } else if (
      draftValue !== undefined &&
      draftValue !== baselineCommand &&
      draftValue !== recordedCommand
    ) {
      const resolution = resolutions[id];
      if (
        resolution !== undefined &&
        resolution.recordedCommand === recordedCommand &&
        resolution.choice === "keep-edit"
      ) {
        next[id] = draftValue;
      } else {
        next[id] = recordedCommand;
      }
    } else {
      next[id] = recordedCommand;
    }
  }

  return next;
}

export interface ReapWorkerTarget {
  readonly kind: "worker";
  readonly mission: string;
  readonly role: string;
  readonly launch: string | null;
}

export interface ReapLeadTarget {
  readonly kind: "lead";
  readonly mission: string;
}

export interface AbortMissionTarget {
  readonly kind: "abort";
  readonly mission: string;
}

export type ConfirmationTarget = ReapWorkerTarget | ReapLeadTarget | AbortMissionTarget;

export function taskScopeKey(missionId: string, taskId: string): string {
  return `${missionId}\0${taskId}`;
}

export function isMissionActionable(
  mission: WatchMission | null,
  requestedMission: string | null,
  selectedMission: string,
  sessionExpired: boolean,
): boolean {
  if (sessionExpired || !mission) {
    return false;
  }
  if (requestedMission !== selectedMission) {
    return false;
  }
  if (selectedMission !== "" && mission.mission_id !== selectedMission) {
    return false;
  }
  return mission.mode === "active" && !mission.aborted;
}

export function isTaskReviewActionable(missionActive: boolean, task: TaskRow | null): boolean {
  return (
    missionActive &&
    task !== null &&
    task.kind === "worker" &&
    task.role !== null &&
    task.launch !== null &&
    task.lane === "review" &&
    (task.state === "done" || task.state === "completed")
  );
}

export function isWorkerCompleted(task: TaskRow | null): boolean {
  if (!task || task.kind !== "worker") {
    return false;
  }
  const state = task.state.toLowerCase();
  return state === "done" || state === "completed";
}

export function isWorkerReapable(missionActive: boolean, task: TaskRow | null): boolean {
  return (
    missionActive &&
    task !== null &&
    task.kind === "worker" &&
    task.role !== null &&
    task.lane !== "done" &&
    !isWorkerCompleted(task)
  );
}

export function isLeadStoppable(missionActive: boolean, lead: LeadState | null): boolean {
  return missionActive && lead !== null && lead.running;
}

export function isConfirmationTargetValid(
  target: ConfirmationTarget | null,
  missionId: string | null,
  missionActive: boolean,
  task: TaskRow | null,
  lead: LeadState | null,
): boolean {
  if (!target || !missionActive || !missionId || target.mission !== missionId) {
    return false;
  }
  if (target.kind === "abort") {
    return true;
  }
  if (target.kind === "lead") {
    return isLeadStoppable(missionActive, lead);
  }
  return (
    isWorkerReapable(missionActive, task) &&
    task !== null &&
    task.role === target.role &&
    task.launch === target.launch
  );
}
