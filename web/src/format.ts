import type { LeadState, TaskClaim, TaskRow, WatchMission, WorkerDetail, WorkerLegacyRow } from "./types";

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

export function formatCost(amount: number | null): string {
  if (amount === null || !Number.isFinite(amount)) {
    return "not reported";
  }
  return formatUsd(amount);
}

export function formatRelativeTime(
  raw: string | null | undefined,
  nowMs: number = Date.now(),
): string {
  if (!raw || !raw.trim()) {
    return "—";
  }
  const date = parseIsoTimestamp(raw);
  if (date === null) {
    return "—";
  }
  const diffS = Math.max(0, Math.round((nowMs - date.getTime()) / 1000));
  if (diffS < 5) {
    return "just now";
  }
  if (diffS < 60) {
    return `${diffS}s ago`;
  }
  if (diffS < 3600) {
    return `${Math.floor(diffS / 60)}m ago`;
  }
  if (diffS < 86400) {
    return `${Math.floor(diffS / 3600)}h ago`;
  }
  return `${Math.floor(diffS / 86400)}d ago`;
}

export function describeWorkerEndState(state: string, verdict: string = ""): string {
  const s = state.trim().toLowerCase();
  const v = verdict.trim().toUpperCase();
  if (s === "reaped") return "reaped";
  if (s === "failed") return "failed";
  if (s === "blocked" || v === "BLOCKED") return "blocked";
  if (v === "ISSUES" || s === "issues") return "has issues";
  if (s === "passed" || s === "approved" || v === "PASS") return "passed";
  if (s === "stopped") return "stopped";
  if (s === "done" || s === "completed") return "finished";
  return state || "finished";
}

export function isBranchMergedForDisplay(task: TaskRow): boolean {
  const bs = task.branch_status;
  if (!bs) return false;
  return bs.merged || (task.approved && bs.ahead_commits === 0);
}

export function getBranchStatusLabel(task: TaskRow): string {
  const bs = task.branch_status;
  if (!bs) return "—";
  if (isBranchMergedForDisplay(task)) return "merged";
  if (bs.dirty) return "dirty";
  return "unmerged";
}

export function getDiffDisabledReason(task: TaskRow | null): string | null {
  if (!task || !task.role) {
    return "No worker branch";
  }
  const bs = task.branch_status;
  if (!bs) {
    return "No branch";
  }
  if (!bs.dirty && bs.ahead_commits === 0 && bs.changed_files === 0) {
    return isBranchMergedForDisplay(task) ? "Already merged" : "No changes";
  }
  return null;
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

export interface MissionDisplayLabel {
  readonly label: string;
  readonly disambiguator: string | null;
}

function missionShortId(id: string): string {
  const hexMatch = id.match(/-([a-f0-9]{6,12})$/i);
  if (hexMatch?.[1]) {
    return hexMatch[1];
  }
  const parts = id.split("-");
  const tail = parts[parts.length - 1];
  if (tail && tail.length >= 4 && tail !== id) {
    return tail;
  }
  return id.length > 10 ? id.slice(-8) : id;
}

export function disambiguateMissionLabels(
  ids: readonly string[],
): Readonly<Record<string, MissionDisplayLabel>> {
  const counts = new Map<string, number>();
  const baseLabels = new Map<string, string>();

  for (const id of ids) {
    const label = formatMissionLabel(id);
    baseLabels.set(id, label);
    counts.set(label, (counts.get(label) ?? 0) + 1);
  }

  const out: Record<string, MissionDisplayLabel> = {};
  for (const id of ids) {
    const label = baseLabels.get(id) ?? id;
    const repeats = (counts.get(label) ?? 0) > 1;
    out[id] = {
      label,
      disambiguator: repeats ? missionShortId(id) : null,
    };
  }
  return out;
}

export interface FormattedLocalTime {
  readonly text: string;
  readonly title: string;
  readonly dateTime: string | null;
}

const ISO_DATETIME_RE =
  /^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:?\d{2})?$/i;

function parseIsoTimestamp(raw: string): Date | null {
  const trimmed = raw.trim();
  const match = trimmed.match(ISO_DATETIME_RE);
  if (!match) {
    return null;
  }
  const [, datePart, timePart, fracPart, tzPart] = match;
  const msPart = fracPart ? `.${fracPart.slice(0, 3).padEnd(3, "0")}` : "";
  const tz = tzPart
    ? tzPart.toUpperCase() === "Z"
      ? "Z"
      : tzPart.includes(":")
        ? tzPart
        : `${tzPart.slice(0, 3)}:${tzPart.slice(3)}`
    : "Z";
  const parsed = new Date(`${datePart}T${timePart}${msPart}${tz}`);
  return Number.isNaN(parsed.getTime()) ? null : parsed;
}

const DATE_TIME_FORMATTER_CACHE = new Map<string, Intl.DateTimeFormat>();

function getCachedFormatter(
  locale: string | undefined,
  options: Intl.DateTimeFormatOptions,
): Intl.DateTimeFormat {
  const key = `${locale ?? ""}|${JSON.stringify(options)}`;
  const cached = DATE_TIME_FORMATTER_CACHE.get(key);
  if (cached) {
    return cached;
  }
  const formatter = new Intl.DateTimeFormat(locale, options);
  DATE_TIME_FORMATTER_CACHE.set(key, formatter);
  return formatter;
}

function calendarPartsInZone(
  date: Date,
  timeZone?: string,
): { readonly year: string; readonly month: string; readonly day: string } {
  const parts = getCachedFormatter("en-CA", {
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    ...(timeZone ? { timeZone } : {}),
  }).formatToParts(date);
  let year = "";
  let month = "";
  let day = "";
  for (const part of parts) {
    if (part.type === "year") year = part.value;
    else if (part.type === "month") month = part.value;
    else if (part.type === "day") day = part.value;
  }
  return { year, month, day };
}

export function formatLocalTime(
  raw: string | null | undefined,
  now: Date = new Date(),
  timeZone?: string,
): FormattedLocalTime | null {
  if (!raw || !raw.trim()) {
    return null;
  }
  const trimmed = raw.trim();
  const date = parseIsoTimestamp(trimmed);
  if (date === null) {
    return {
      text: trimmed,
      title: trimmed,
      dateTime: null,
    };
  }

  const targetCal = calendarPartsInZone(date, timeZone);
  const nowCal = calendarPartsInZone(now, timeZone);
  const isToday =
    targetCal.year === nowCal.year &&
    targetCal.month === nowCal.month &&
    targetCal.day === nowCal.day;
  const sameYear = targetCal.year === nowCal.year;

  const tzOpt = timeZone ? { timeZone } : {};
  const text = isToday
    ? getCachedFormatter(undefined, {
        hour: "2-digit",
        minute: "2-digit",
        second: "2-digit",
        ...tzOpt,
      }).format(date)
    : getCachedFormatter(undefined, {
        ...(sameYear ? {} : { year: "numeric" }),
        month: "short",
        day: "numeric",
        hour: "2-digit",
        minute: "2-digit",
        second: "2-digit",
        ...tzOpt,
      }).format(date);

  const title = getCachedFormatter(undefined, {
    year: "numeric",
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    timeZoneName: "short",
    ...tzOpt,
  }).format(date);

  return {
    text,
    title,
    dateTime: date.toISOString(),
  };
}

export interface HiddenCharFinding {
  readonly codePoint: number;
  readonly hex: string;
  readonly name: string;
  readonly shortTag: string;
  readonly count: number;
  readonly kind: "cr" | "bidi" | "control";
}

const BIDI_CHAR_NAMES: Readonly<Record<number, readonly [string, string]>> = {
  0x061c: ["Arabic Letter Mark", "ALM"],
  0x200e: ["Left-to-Right Mark", "LRM"],
  0x200f: ["Right-to-Left Mark", "RLM"],
  0x202a: ["Left-to-Right Embedding", "LRE"],
  0x202b: ["Right-to-Left Embedding", "RLE"],
  0x202c: ["Pop Directional Formatting", "PDF"],
  0x202d: ["Left-to-Right Override", "LRO"],
  0x202e: ["Right-to-Left Override", "RLO"],
  0x2066: ["Left-to-Right Isolate", "LRI"],
  0x2067: ["Right-to-Left Isolate", "RLI"],
  0x2068: ["First Strong Isolate", "FSI"],
  0x2069: ["Pop Directional Isolate", "PDI"],
};

const SPECIAL_HIDDEN_NAMES: Readonly<Record<number, readonly [string, string]>> = {
  0x0000: ["Null", "NUL"],
  0x0007: ["Bell", "BEL"],
  0x0008: ["Backspace", "BS"],
  0x000b: ["Vertical Tab", "VT"],
  0x000c: ["Form Feed", "FF"],
  0x001b: ["Escape", "ESC"],
  0x007f: ["Delete", "DEL"],
  0x00ad: ["Soft Hyphen", "SHY"],
  0x200b: ["Zero-Width Space", "ZWSP"],
  0x200c: ["Zero-Width Non-Joiner", "ZWNJ"],
  0x200d: ["Zero-Width Joiner", "ZWJ"],
  0x2028: ["Line Separator", "LS"],
  0x2029: ["Paragraph Separator", "PS"],
  0x2060: ["Word Joiner", "WJ"],
  0xfeff: ["Byte Order Mark", "BOM"],
};

function classifyHiddenCodePoint(
  code: number,
): { readonly kind: "cr" | "bidi" | "control"; readonly name: string; readonly shortTag: string } | null {
  if (code === 0x0d) {
    return { kind: "cr", name: "Carriage return", shortTag: "CR" };
  }
  const bidi = BIDI_CHAR_NAMES[code];
  if (bidi) {
    return { kind: "bidi", name: bidi[0], shortTag: bidi[1] };
  }
  const special = SPECIAL_HIDDEN_NAMES[code];
  if (special) {
    return { kind: "control", name: special[0], shortTag: special[1] };
  }
  if ((code >= 0x00 && code < 0x20 && code !== 0x09 && code !== 0x0a) || (code >= 0x80 && code <= 0x9f)) {
    return { kind: "control", name: "Control character", shortTag: `U+${code.toString(16).toUpperCase().padStart(4, "0")}` };
  }
  return null;
}

export function inspectHiddenCommandChars(text: string): readonly HiddenCharFinding[] {
  const byCode = new Map<number, { kind: "cr" | "bidi" | "control"; name: string; shortTag: string; count: number }>();
  for (const ch of text) {
    const code = ch.codePointAt(0);
    if (code === undefined) continue;
    const info = classifyHiddenCodePoint(code);
    if (!info) continue;
    const existing = byCode.get(code);
    if (existing) {
      existing.count += 1;
    } else {
      byCode.set(code, { ...info, count: 1 });
    }
  }
  const out: HiddenCharFinding[] = [];
  for (const [codePoint, info] of byCode.entries()) {
    const hex = `U+${codePoint.toString(16).toUpperCase().padStart(4, "0")}`;
    out.push({
      codePoint,
      hex,
      name: `${info.name} (${info.shortTag === hex ? hex : `${info.shortTag}, ${hex}`})`,
      shortTag: info.shortTag,
      count: info.count,
      kind: info.kind,
    });
  }
  return out;
}

export function escapeHiddenCharsForDisplay(text: string): string {
  let out = "";
  let changed = false;
  for (const ch of text) {
    const code = ch.codePointAt(0);
    if (code === undefined) continue;
    const info = classifyHiddenCodePoint(code);
    if (!info) {
      out += ch;
      continue;
    }
    changed = true;
    const hex = `U+${code.toString(16).toUpperCase().padStart(4, "0")}`;
    if (info.shortTag === hex) {
      out += `[${hex}]`;
    } else {
      out += `[${info.shortTag} ${hex}]`;
    }
  }
  return changed ? out : text;
}

export function normalizeCarriageReturns(text: string): string {
  return text.replace(/\r\n/g, "\n").replace(/\r/g, "\n");
}

export function isUnmergedTargetMissing(task: TaskRow): boolean {
  return (
    task.branch_status !== null &&
    !task.branch_status.merged &&
    !task.branch_status.target_branch.trim()
  );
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

  // Preserve optional user-typed commands for still-commandless VERIFIED claims.
  for (const claim of currentTask.claims) {
    if (isClaimMissingCommand(claim)) {
      const draftValue = draftClaimCommands[claim.id];
      if (draftValue !== undefined && draftValue.length > 0) {
        next[claim.id] = draftValue;
      }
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

export function hasWorkerNamedLead(tasks: readonly TaskRow[]): boolean {
  return tasks.some((t) => t.kind === "worker" && (t.role ?? t.id) === "lead");
}

export function resolveShownWorkerRole(
  displayedRole: string | null,
  tasks: readonly TaskRow[],
  workers: readonly WorkerLegacyRow[],
  lead: LeadState | null,
): { readonly role: string | null; readonly showingLead: boolean; readonly workerNamedLead: boolean } {
  const workerNamedLead = hasWorkerNamedLead(tasks);
  const showingLead =
    !workerNamedLead &&
    (displayedRole === "lead" ||
      (displayedRole === null && lead !== null && workers.length === 0));
  if (showingLead) {
    return { role: "lead", showingLead: true, workerNamedLead };
  }
  const selectedTask =
    tasks.find((t) => t.kind === "worker" && (t.role ?? t.id) === displayedRole) ??
    (displayedRole === null ? tasks.find((t) => t.kind === "worker") ?? null : null);
  const selectedWorker =
    workers.find((w) => w.name === (selectedTask?.role ?? displayedRole)) ?? null;
  return {
    role: displayedRole ?? selectedTask?.role ?? selectedWorker?.name ?? null,
    showingLead: false,
    workerNamedLead,
  };
}

export function isTerminalWorkerState(state: string, kind: "worker" | "lead"): boolean {
  const s = state.trim().toLowerCase();
  if (kind === "lead") {
    return s === "stopped";
  }
  return s === "done" || s === "failed" || s === "reaped";
}

export function isTerminalWorkerDetail(
  detail: Pick<WorkerDetail, "kind" | "state" | "running">,
): boolean {
  return !detail.running && isTerminalWorkerState(detail.state, detail.kind);
}
