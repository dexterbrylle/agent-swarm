import type {
  ApproveRequest,
  ApproveResponse,
  BranchStatus,
  ChecklistItem,
  ClaimReplayState,
  DecisionEntry,
  DefaultBudget,
  DiffFile,
  DiffFileStatus,
  DiffHunk,
  DiffLine,
  DiffLineKind,
  DiffPayload,
  EventEntry,
  FailedClaimDetail,
  FinishResponse,
  GateStatus,
  KpiSummary,
  LeadHarness,
  LeadOption,
  LeadState,
  OkResponse,
  ReapRequest,
  RequestChangesRequest,
  RequestChangesResponse,
  ResolveRequest,
  SetupInfo,
  StartRequest,
  StartResponse,
  TaskClaim,
  TaskCurrentStep,
  TaskKind,
  TaskLane,
  TaskRow,
  WaitByAuthorRow,
  WatchMission,
  WatchSnapshot,
  WorkerCounts,
  WorkerDetail,
  WorkerFileRef,
  WorkerLegacyRow,
  WorkerOption,
  WorkerStep,
  WorkerStepKind,
  WorkerStepStatus,
} from "./types";

export const SESSION_TOKEN_KEY = "asw.session.token";
const LEGACY_TOKEN_KEY = "session";

const LEAD_HARNESSES: ReadonlySet<string> = new Set(["claude", "codex", "agy", "pi"]);
const TASK_KINDS: ReadonlySet<string> = new Set(["worker", "lead", "checklist"]);
const TASK_LANES: ReadonlySet<string> = new Set(["review", "in_progress", "todo", "done"]);
const CLAIM_REPLAYS: ReadonlySet<string> = new Set(["verified", "failed", "pending", "superseded"]);
const DIFF_STATUSES: ReadonlySet<string> = new Set(["added", "modified", "deleted", "renamed"]);
const DIFF_LINE_KINDS: ReadonlySet<string> = new Set(["context", "add", "del"]);
const STEP_KINDS: ReadonlySet<string> = new Set(["command", "read", "edit", "search", "message", "tool", "error"]);
const STEP_STATUSES: ReadonlySet<string> = new Set(["running", "ok", "failed", "unknown"]);
const FILE_ACTIONS: ReadonlySet<string> = new Set(["read", "edit"]);

export class ApiParseError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "ApiParseError";
  }
}

export class ApiError extends Error {
  readonly status: number;
  readonly failedClaims: readonly FailedClaimDetail[];
  readonly conflicts: readonly string[];
  readonly ignoredFiles: readonly string[];
  readonly blockers: readonly string[];
  readonly outsidePaths: readonly string[];
  readonly gates: Readonly<Record<string, unknown>> | null;
  readonly errors: readonly string[];

  constructor(
    message: string,
    status: number,
    details?: {
      readonly failedClaims?: readonly FailedClaimDetail[];
      readonly conflicts?: readonly string[];
      readonly ignoredFiles?: readonly string[];
      readonly blockers?: readonly string[];
      readonly outsidePaths?: readonly string[];
      readonly gates?: Readonly<Record<string, unknown>> | null;
      readonly errors?: readonly string[];
    },
  ) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.failedClaims = details?.failedClaims ?? [];
    this.conflicts = details?.conflicts ?? [];
    this.ignoredFiles = details?.ignoredFiles ?? [];
    this.blockers = details?.blockers ?? [];
    this.outsidePaths = details?.outsidePaths ?? [];
    this.gates = details?.gates ?? null;
    this.errors = details?.errors ?? [];
  }
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function expectRecord(value: unknown, path: string): Record<string, unknown> {
  if (!isRecord(value)) {
    throw new ApiParseError(`Expected object at ${path}.`);
  }
  return value;
}

function expectArray(value: unknown, path: string): readonly unknown[] {
  if (!Array.isArray(value)) {
    throw new ApiParseError(`Expected array at ${path}.`);
  }
  return value;
}

function expectString(value: unknown, path: string): string {
  if (typeof value !== "string") {
    throw new ApiParseError(`Expected string at ${path}.`);
  }
  return value;
}

function expectNullableString(value: unknown, path: string): string | null {
  if (value === null || value === undefined) {
    return null;
  }
  if (typeof value !== "string") {
    throw new ApiParseError(`Expected string or null at ${path}.`);
  }
  return value;
}

function expectStringOrEmpty(value: unknown, path: string): string {
  if (value === null || value === undefined) {
    return "";
  }
  if (typeof value !== "string") {
    throw new ApiParseError(`Expected string at ${path}.`);
  }
  return value;
}

function expectBoolean(value: unknown, path: string): boolean {
  if (typeof value !== "boolean") {
    throw new ApiParseError(`Expected boolean at ${path}.`);
  }
  return value;
}

function expectNumber(value: unknown, path: string): number {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    throw new ApiParseError(`Expected finite number at ${path}.`);
  }
  return value;
}

function expectNullableNumber(value: unknown, path: string): number | null {
  if (value === null || value === undefined) {
    return null;
  }
  if (typeof value !== "number" || !Number.isFinite(value)) {
    throw new ApiParseError(`Expected finite number or null at ${path}.`);
  }
  return value;
}

function expectStringArray(value: unknown, path: string): readonly string[] {
  return expectArray(value, path).map((item, idx) => expectString(item, `${path}[${idx}]`));
}

function expectLeadHarness(value: unknown, path: string): LeadHarness {
  const str = expectString(value, path);
  if (!LEAD_HARNESSES.has(str)) {
    throw new ApiParseError(`Invalid lead harness "${str}" at ${path}.`);
  }
  return str as LeadHarness;
}

function expectTaskKind(value: unknown, path: string): TaskKind {
  const str = expectString(value, path);
  if (!TASK_KINDS.has(str)) {
    throw new ApiParseError(`Invalid task kind "${str}" at ${path}.`);
  }
  return str as TaskKind;
}

function expectTaskLane(value: unknown, path: string): TaskLane {
  const str = expectString(value, path);
  if (!TASK_LANES.has(str)) {
    throw new ApiParseError(`Invalid task lane "${str}" at ${path}.`);
  }
  return str as TaskLane;
}

function expectClaimReplay(value: unknown, path: string): ClaimReplayState {
  const str = expectString(value, path);
  if (!CLAIM_REPLAYS.has(str)) {
    throw new ApiParseError(`Invalid claim replay "${str}" at ${path}.`);
  }
  return str as ClaimReplayState;
}

function expectDiffStatus(value: unknown, path: string): DiffFileStatus {
  const str = expectString(value, path);
  if (!DIFF_STATUSES.has(str)) {
    throw new ApiParseError(`Invalid diff file status "${str}" at ${path}.`);
  }
  return str as DiffFileStatus;
}

function expectDiffLineKind(value: unknown, path: string): DiffLineKind {
  const str = expectString(value, path);
  if (!DIFF_LINE_KINDS.has(str)) {
    throw new ApiParseError(`Invalid diff line kind "${str}" at ${path}.`);
  }
  return str as DiffLineKind;
}

function parseDefaultBudget(raw: unknown): DefaultBudget {
  const obj = expectRecord(raw, "setup.default_budget");
  return {
    max_spawns: expectNumber(obj.max_spawns, "setup.default_budget.max_spawns"),
    max_usd: expectNumber(obj.max_usd, "setup.default_budget.max_usd"),
    max_tokens: expectNumber(obj.max_tokens, "setup.default_budget.max_tokens"),
    max_waves: expectNumber(obj.max_waves, "setup.default_budget.max_waves"),
    wall_timeout_s: expectNumber(obj.wall_timeout_s, "setup.default_budget.wall_timeout_s"),
  };
}

export function parseSetup(raw: unknown): SetupInfo {
  const obj = expectRecord(raw, "setup");
  const default_budget = parseDefaultBudget(obj.default_budget);
  const leadsRaw = expectArray(obj.leads, "setup.leads");
  const leads: LeadOption[] = leadsRaw.map((entry, idx) => {
    const item = expectRecord(entry, `setup.leads[${idx}]`);
    return {
      harness: expectLeadHarness(item.harness, `setup.leads[${idx}].harness`),
      provider: expectStringOrEmpty(item.provider, `setup.leads[${idx}].provider`),
      model: expectStringOrEmpty(item.model, `setup.leads[${idx}].model`),
      effort: expectStringOrEmpty(item.effort, `setup.leads[${idx}].effort`),
      installed: expectBoolean(item.installed, `setup.leads[${idx}].installed`),
      available: expectBoolean(item.available, `setup.leads[${idx}].available`),
      reason: expectStringOrEmpty(item.reason, `setup.leads[${idx}].reason`),
    };
  });

  const default_allowed_prefixes =
    obj.default_allowed_prefixes === undefined || obj.default_allowed_prefixes === null
      ? []
      : expectStringArray(obj.default_allowed_prefixes, "setup.default_allowed_prefixes");

  return {
    project: expectString(obj.project, "setup.project"),
    mission: expectStringOrEmpty(obj.mission, "setup.mission"),
    interval: expectNumber(obj.interval, "setup.interval"),
    default_budget,
    default_allowed_prefixes,
    is_git_repo: expectBoolean(obj.is_git_repo, "setup.is_git_repo"),
    branch: expectNullableString(obj.branch, "setup.branch"),
    dirty: expectBoolean(obj.dirty, "setup.dirty"),
    leads,
  };
}

export function parseOptions(raw: unknown): readonly WorkerOption[] {
  return expectArray(raw, "options").map((entry, idx) => {
    const item = expectRecord(entry, `options[${idx}]`);
    return {
      profile: expectString(item.profile, `options[${idx}].profile`),
      provider: expectString(item.provider, `options[${idx}].provider`),
      harness: expectString(item.harness, `options[${idx}].harness`),
      model: expectString(item.model, `options[${idx}].model`),
      effort: expectStringOrEmpty(item.effort, `options[${idx}].effort`),
      installed: expectBoolean(item.installed, `options[${idx}].installed`),
      can_write: expectBoolean(item.can_write, `options[${idx}].can_write`),
      write_error: expectStringOrEmpty(item.write_error, `options[${idx}].write_error`),
    };
  });
}

function parseKpis(raw: unknown): KpiSummary {
  const obj = expectRecord(raw, "watch.kpis");
  const waiting = expectRecord(obj.waiting_on_you, "watch.kpis.waiting_on_you");
  const spend = expectRecord(obj.spend, "watch.kpis.spend");
  return {
    waiting_on_you: {
      count: expectNumber(waiting.count, "watch.kpis.waiting_on_you.count"),
      oldest_wait_s: expectNullableNumber(waiting.oldest_wait_s, "watch.kpis.waiting_on_you.oldest_wait_s"),
    },
    avg_work_seconds: expectNullableNumber(obj.avg_work_seconds, "watch.kpis.avg_work_seconds"),
    avg_wait_seconds: expectNullableNumber(obj.avg_wait_seconds, "watch.kpis.avg_wait_seconds"),
    spend: {
      usd_used: expectNullableNumber(spend.usd_used, "watch.kpis.spend.usd_used"),
      max_usd: expectNullableNumber(spend.max_usd, "watch.kpis.spend.max_usd"),
      tokens_used: expectNullableNumber(spend.tokens_used, "watch.kpis.spend.tokens_used"),
      max_tokens: expectNullableNumber(spend.max_tokens, "watch.kpis.spend.max_tokens"),
      spawns_used: expectNullableNumber(spend.spawns_used, "watch.kpis.spend.spawns_used"),
      max_spawns: expectNullableNumber(spend.max_spawns, "watch.kpis.spend.max_spawns"),
      cost_complete: expectBoolean(spend.cost_complete, "watch.kpis.spend.cost_complete"),
    },
  };
}

function parseBranchStatus(raw: unknown, path: string): BranchStatus | null {
  if (raw === null || raw === undefined) {
    return null;
  }
  const obj = expectRecord(raw, path);
  return {
    branch: expectString(obj.branch, `${path}.branch`),
    target_branch: expectStringOrEmpty(obj.target_branch, `${path}.target_branch`),
    head_sha: expectNullableString(obj.head_sha, `${path}.head_sha`),
    ahead_commits: expectNumber(obj.ahead_commits, `${path}.ahead_commits`),
    merged: expectBoolean(obj.merged, `${path}.merged`),
    dirty: expectBoolean(obj.dirty, `${path}.dirty`),
    changed_files: expectNumber(obj.changed_files, `${path}.changed_files`),
  };
}

function parseTaskClaim(raw: unknown, path: string): TaskClaim {
  const obj = expectRecord(raw, path);
  return {
    id: expectString(obj.id, `${path}.id`),
    summary: expectStringOrEmpty(obj.summary, `${path}.summary`),
    verdict: expectStringOrEmpty(obj.verdict, `${path}.verdict`),
    replay: expectClaimReplay(obj.replay, `${path}.replay`),
    command: expectNullableString(obj.command, `${path}.command`),
  };
}

function parseTaskCurrentStep(raw: unknown, path: string): TaskCurrentStep | null {
  if (raw === null || raw === undefined) {
    return null;
  }
  const obj = expectRecord(raw, path);
  return {
    kind: expectStringOrEmpty(obj.kind, `${path}.kind`),
    label: expectStringOrEmpty(obj.label, `${path}.label`),
  };
}

function parseTask(raw: unknown, path: string): TaskRow {
  const obj = expectRecord(raw, path);
  const claimsRaw = expectArray(obj.claims, `${path}.claims`);
  return {
    id: expectString(obj.id, `${path}.id`),
    kind: expectTaskKind(obj.kind, `${path}.kind`),
    role: expectNullableString(obj.role, `${path}.role`),
    title: expectString(obj.title, `${path}.title`),
    lane: expectTaskLane(obj.lane, `${path}.lane`),
    state: expectStringOrEmpty(obj.state, `${path}.state`),
    provider: expectStringOrEmpty(obj.provider, `${path}.provider`),
    harness: expectStringOrEmpty(obj.harness, `${path}.harness`),
    model: expectStringOrEmpty(obj.model, `${path}.model`),
    effort: expectStringOrEmpty(obj.effort, `${path}.effort`),
    first_began_s: expectNullableNumber(obj.first_began_s, `${path}.first_began_s`),
    work_began_s: expectNullableNumber(obj.work_began_s, `${path}.work_began_s`),
    work_ended_s: expectNullableNumber(obj.work_ended_s, `${path}.work_ended_s`),
    wait_began_s: expectNullableNumber(obj.wait_began_s, `${path}.wait_began_s`),
    wait_ended_s: expectNullableNumber(obj.wait_ended_s, `${path}.wait_ended_s`),
    work_s: expectNumber(obj.work_s, `${path}.work_s`),
    wait_s: expectNumber(obj.wait_s, `${path}.wait_s`),
    summary: expectStringOrEmpty(obj.summary, `${path}.summary`),
    verdict: expectStringOrEmpty(obj.verdict, `${path}.verdict`),
    launch: expectNullableString(obj.launch, `${path}.launch`),
    claims: claimsRaw.map((c, idx) => parseTaskClaim(c, `${path}.claims[${idx}]`)),
    artifacts: expectStringArray(obj.artifacts, `${path}.artifacts`),
    branch_status: parseBranchStatus(obj.branch_status, `${path}.branch_status`),
    checklist_item_ids: expectStringArray(obj.checklist_item_ids, `${path}.checklist_item_ids`),
    approved: expectBoolean(obj.approved, `${path}.approved`),
    current_step: parseTaskCurrentStep(obj.current_step, `${path}.current_step`),
    last_activity_at: expectNullableString(obj.last_activity_at, `${path}.last_activity_at`),
    tokens_used: expectNullableNumber(obj.tokens_used, `${path}.tokens_used`),
    cost_usd: expectNullableNumber(obj.cost_usd, `${path}.cost_usd`),
  };
}

function parseWorkerStep(raw: unknown, path: string): WorkerStep {
  const obj = expectRecord(raw, path);
  const kind = expectString(obj.kind, `${path}.kind`);
  if (!STEP_KINDS.has(kind)) {
    throw new ApiParseError(`Invalid step kind "${kind}" at ${path}.kind.`);
  }
  const status = expectString(obj.status, `${path}.status`);
  if (!STEP_STATUSES.has(status)) {
    throw new ApiParseError(`Invalid step status "${status}" at ${path}.status.`);
  }
  return {
    id: expectString(obj.id, `${path}.id`),
    kind: kind as WorkerStepKind,
    label: expectStringOrEmpty(obj.label, `${path}.label`),
    detail: expectStringOrEmpty(obj.detail, `${path}.detail`),
    status: status as WorkerStepStatus,
    duration_s: expectNullableNumber(obj.duration_s, `${path}.duration_s`),
  };
}

function parseWorkerCounts(raw: unknown, path: string): WorkerCounts {
  const obj = expectRecord(raw, path);
  return {
    command: expectNumber(obj.command, `${path}.command`),
    read: expectNumber(obj.read, `${path}.read`),
    edit: expectNumber(obj.edit, `${path}.edit`),
    search: expectNumber(obj.search, `${path}.search`),
    message: expectNumber(obj.message, `${path}.message`),
    tool: expectNumber(obj.tool, `${path}.tool`),
    error: expectNumber(obj.error, `${path}.error`),
  };
}

function parseWorkerFileRef(raw: unknown, path: string): WorkerFileRef {
  const obj = expectRecord(raw, path);
  const action = expectString(obj.action, `${path}.action`);
  if (!FILE_ACTIONS.has(action)) {
    throw new ApiParseError(`Invalid file action "${action}" at ${path}.action.`);
  }
  return {
    path: expectString(obj.path, `${path}.path`),
    action: action as "read" | "edit",
    count: expectNumber(obj.count, `${path}.count`),
  };
}

export function parseWorkerDetail(raw: unknown): WorkerDetail {
  const obj = expectRecord(raw, "worker");
  const kind = expectString(obj.kind, "worker.kind");
  if (kind !== "worker" && kind !== "lead") {
    throw new ApiParseError(`Invalid worker kind "${kind}" at worker.kind.`);
  }
  return {
    mission: expectString(obj.mission, "worker.mission"),
    role: expectString(obj.role, "worker.role"),
    launch: expectNullableString(obj.launch, "worker.launch"),
    kind,
    harness: expectStringOrEmpty(obj.harness, "worker.harness"),
    provider: expectStringOrEmpty(obj.provider, "worker.provider"),
    model: expectStringOrEmpty(obj.model, "worker.model"),
    effort: expectStringOrEmpty(obj.effort, "worker.effort"),
    state: expectStringOrEmpty(obj.state, "worker.state"),
    lane: expectTaskLane(obj.lane, "worker.lane"),
    running: expectBoolean(obj.running, "worker.running"),
    started_at: expectNullableString(obj.started_at, "worker.started_at"),
    ended_at: expectNullableString(obj.ended_at, "worker.ended_at"),
    last_activity_at: expectNullableString(obj.last_activity_at, "worker.last_activity_at"),
    tokens_used: expectNullableNumber(obj.tokens_used, "worker.tokens_used"),
    cost_usd: expectNullableNumber(obj.cost_usd, "worker.cost_usd"),
    task: expectStringOrEmpty(obj.task, "worker.task"),
    task_truncated: expectBoolean(obj.task_truncated, "worker.task_truncated"),
    current:
      obj.current === null || obj.current === undefined
        ? null
        : parseWorkerStep(obj.current, "worker.current"),
    steps: expectArray(obj.steps, "worker.steps").map((s, idx) =>
      parseWorkerStep(s, `worker.steps[${idx}]`),
    ),
    steps_truncated: expectBoolean(obj.steps_truncated, "worker.steps_truncated"),
    counts: parseWorkerCounts(obj.counts, "worker.counts"),
    files: expectArray(obj.files, "worker.files").map((f, idx) =>
      parseWorkerFileRef(f, `worker.files[${idx}]`),
    ),
    notice: expectStringOrEmpty(obj.notice, "worker.notice"),
  };
}

function parseWaitByAuthor(raw: unknown, path: string): WaitByAuthorRow {
  const obj = expectRecord(raw, path);
  return {
    role: expectString(obj.role, `${path}.role`),
    provider: expectStringOrEmpty(obj.provider, `${path}.provider`),
    work_s: expectNumber(obj.work_s, `${path}.work_s`),
    wait_s: expectNumber(obj.wait_s, `${path}.wait_s`),
  };
}

function parseDecision(raw: unknown, path: string): DecisionEntry {
  const obj = expectRecord(raw, path);
  return {
    timestamp: expectString(obj.timestamp, `${path}.timestamp`),
    role: expectStringOrEmpty(obj.role, `${path}.role`),
    what: expectStringOrEmpty(obj.what, `${path}.what`),
    why: expectStringOrEmpty(obj.why, `${path}.why`),
    result: expectStringOrEmpty(obj.result, `${path}.result`),
  };
}

function parseLeadState(raw: unknown, path: string): LeadState | null {
  if (raw === null || raw === undefined) {
    return null;
  }
  const obj = expectRecord(raw, path);
  return {
    running: expectBoolean(obj.running, `${path}.running`),
    harness: expectStringOrEmpty(obj.harness, `${path}.harness`),
    model: expectStringOrEmpty(obj.model, `${path}.model`),
    started_at: expectStringOrEmpty(obj.started_at, `${path}.started_at`),
    output: expectStringArray(obj.output ?? [], `${path}.output`),
  };
}

function parseChecklistItem(raw: unknown, path: string): ChecklistItem {
  const obj = expectRecord(raw, path);
  return {
    id: expectString(obj.id, `${path}.id`),
    item: expectString(obj.item, `${path}.item`),
    resolved: expectBoolean(obj.resolved, `${path}.resolved`),
  };
}

function parseGate(raw: unknown, path: string): GateStatus {
  const arr = expectArray(raw, path);
  if (arr.length < 2) {
    throw new ApiParseError(`Expected [id, status] tuple at ${path}.`);
  }
  return {
    id: expectString(arr[0], `${path}[0]`),
    status: expectString(arr[1], `${path}[1]`),
  };
}

function parseLegacyWorker(raw: unknown, path: string): WorkerLegacyRow {
  const obj = expectRecord(raw, path);
  return {
    name: expectString(obj.name, `${path}.name`),
    role_kind: expectStringOrEmpty(obj.role_kind, `${path}.role_kind`),
    state: expectStringOrEmpty(obj.state, `${path}.state`),
    animating: expectBoolean(obj.animating, `${path}.animating`),
    model: expectStringOrEmpty(obj.model, `${path}.model`),
    elapsed: expectStringOrEmpty(obj.elapsed, `${path}.elapsed`),
    tokens: expectStringOrEmpty(obj.tokens, `${path}.tokens`),
    began: expectNumber(obj.began ?? 0, `${path}.began`),
    ended: expectNumber(obj.ended ?? 0, `${path}.ended`),
    harness: expectStringOrEmpty(obj.harness, `${path}.harness`),
    branch: expectStringOrEmpty(obj.branch, `${path}.branch`),
    verdict: expectStringOrEmpty(obj.verdict, `${path}.verdict`),
    summary: expectStringOrEmpty(obj.summary, `${path}.summary`),
  };
}

function parseEvent(raw: unknown, path: string): EventEntry {
  const obj = expectRecord(raw, path);
  return {
    timestamp: expectString(obj.timestamp, `${path}.timestamp`),
    role_kind: expectStringOrEmpty(obj.role_kind, `${path}.role_kind`),
    role_name: expectStringOrEmpty(obj.role_name, `${path}.role_name`),
    kind: expectString(obj.kind, `${path}.kind`),
    summary: expectStringOrEmpty(obj.summary, `${path}.summary`),
  };
}

export function parseWatchSnapshot(raw: unknown): WatchSnapshot {
  const obj = expectRecord(raw, "watch");
  const history = expectStringArray(obj.history, "watch.history");

  if (obj.mode === "waiting") {
    return {
      kind: "waiting",
      requested_mission: expectStringOrEmpty(obj.requested_mission, "watch.requested_mission"),
      reason: expectStringOrEmpty(obj.reason, "watch.reason"),
      history,
    };
  }

  if (obj.mission_id === undefined || obj.mission_id === null || obj.mission_id === "") {
    if (obj.mode !== undefined && obj.mode !== "") {
      throw new ApiParseError(`Unexpected mode "${String(obj.mode)}" without mission_id.`);
    }
    return { kind: "empty", history };
  }

  const mode = expectString(obj.mode, "watch.mode");
  if (mode !== "active" && mode !== "finished") {
    throw new ApiParseError(`Invalid mission mode "${mode}" at watch.mode.`);
  }

  const mission: WatchMission = {
    kind: "mission",
    mode,
    aborted: obj.aborted === undefined ? false : expectBoolean(obj.aborted, "watch.aborted"),
    reason: expectStringOrEmpty(obj.reason, "watch.reason"),
    mission_id: expectString(obj.mission_id, "watch.mission_id"),
    status: expectStringOrEmpty(obj.status, "watch.status"),
    playbook: expectStringOrEmpty(obj.playbook, "watch.playbook"),
    objective: expectStringOrEmpty(obj.objective, "watch.objective"),
    done: expectStringOrEmpty(obj.done, "watch.done"),
    wave: expectNumber(obj.wave, "watch.wave"),
    next_action: expectStringOrEmpty(obj.next_action, "watch.next_action"),
    checks_done: expectNumber(obj.checks_done, "watch.checks_done"),
    checks_total: expectNumber(obj.checks_total, "watch.checks_total"),
    checks: expectArray(obj.checks ?? [], "watch.checks").map((c, idx) =>
      parseChecklistItem(c, `watch.checks[${idx}]`),
    ),
    gates: expectArray(obj.gates ?? [], "watch.gates").map((g, idx) =>
      parseGate(g, `watch.gates[${idx}]`),
    ),
    workers: expectArray(obj.workers ?? [], "watch.workers").map((w, idx) =>
      parseLegacyWorker(w, `watch.workers[${idx}]`),
    ),
    events: expectArray(obj.events ?? [], "watch.events").map((e, idx) =>
      parseEvent(e, `watch.events[${idx}]`),
    ),
    result_ready: obj.result_ready === undefined ? false : expectBoolean(obj.result_ready, "watch.result_ready"),
    event_count: expectNumber(obj.event_count, "watch.event_count"),
    has_running: expectBoolean(obj.has_running, "watch.has_running"),
    elapsed: expectStringOrEmpty(obj.elapsed, "watch.elapsed"),
    seconds: expectNumber(obj.seconds, "watch.seconds"),
    history,
    selected: expectNullableString(obj.selected, "watch.selected"),
    output: expectStringArray(obj.output ?? [], "watch.output"),
    kpis: parseKpis(obj.kpis),
    tasks: expectArray(obj.tasks, "watch.tasks").map((t, idx) => parseTask(t, `watch.tasks[${idx}]`)),
    wait_by_author: expectArray(obj.wait_by_author, "watch.wait_by_author").map((w, idx) =>
      parseWaitByAuthor(w, `watch.wait_by_author[${idx}]`),
    ),
    decisions: expectArray(obj.decisions, "watch.decisions").map((d, idx) =>
      parseDecision(d, `watch.decisions[${idx}]`),
    ),
    lead: parseLeadState(obj.lead, "watch.lead"),
  };

  return mission;
}

function parseDiffLine(raw: unknown, path: string): DiffLine {
  const obj = expectRecord(raw, path);
  return {
    kind: expectDiffLineKind(obj.kind, `${path}.kind`),
    old: expectNullableNumber(obj.old, `${path}.old`),
    new: expectNullableNumber(obj.new, `${path}.new`),
    text: expectString(obj.text, `${path}.text`),
  };
}

function parseDiffHunk(raw: unknown, path: string): DiffHunk {
  const obj = expectRecord(raw, path);
  return {
    header: expectString(obj.header, `${path}.header`),
    lines: expectArray(obj.lines, `${path}.lines`).map((l, idx) => parseDiffLine(l, `${path}.lines[${idx}]`)),
  };
}

function parseDiffFile(raw: unknown, path: string): DiffFile {
  const obj = expectRecord(raw, path);
  return {
    path: expectString(obj.path, `${path}.path`),
    old_path: expectNullableString(obj.old_path, `${path}.old_path`),
    status: expectDiffStatus(obj.status, `${path}.status`),
    additions: expectNumber(obj.additions, `${path}.additions`),
    deletions: expectNumber(obj.deletions, `${path}.deletions`),
    binary: expectBoolean(obj.binary, `${path}.binary`),
    mode_change: expectNullableString(obj.mode_change, `${path}.mode_change`),
    hunks: expectArray(obj.hunks, `${path}.hunks`).map((h, idx) => parseDiffHunk(h, `${path}.hunks[${idx}]`)),
  };
}

export function parseDiff(raw: unknown): DiffPayload {
  const obj = expectRecord(raw, "diff");
  return {
    role: expectString(obj.role, "diff.role"),
    base_sha: expectStringOrEmpty(obj.base_sha, "diff.base_sha"),
    head_sha: expectStringOrEmpty(obj.head_sha, "diff.head_sha"),
    stat: expectStringOrEmpty(obj.stat, "diff.stat"),
    truncated: expectBoolean(obj.truncated, "diff.truncated"),
    files: expectArray(obj.files, "diff.files").map((f, idx) => parseDiffFile(f, `diff.files[${idx}]`)),
  };
}

export function parseStartResponse(raw: unknown): StartResponse {
  const obj = expectRecord(raw, "start");
  return {
    mission: expectString(obj.mission, "start.mission"),
    errors: expectStringArray(obj.errors ?? [], "start.errors"),
  };
}

export function parseApproveResponse(raw: unknown): ApproveResponse {
  const obj = expectRecord(raw, "approve");
  if (obj.ok !== true) {
    throw new ApiParseError("Expected approve.ok to be true.");
  }
  return {
    ok: true,
    merged_sha: expectNullableString(obj.merged_sha, "approve.merged_sha"),
    verified: expectStringArray(obj.verified ?? [], "approve.verified"),
    skipped_claims: expectStringArray(obj.skipped_claims ?? [], "approve.skipped_claims"),
    resolved: expectStringArray(obj.resolved ?? [], "approve.resolved"),
  };
}

export function parseRequestChangesResponse(raw: unknown): RequestChangesResponse {
  const obj = expectRecord(raw, "requestChanges");
  if (obj.ok !== true) {
    throw new ApiParseError("Expected requestChanges.ok to be true.");
  }
  return {
    ok: true,
    role: expectString(obj.role, "requestChanges.role"),
  };
}

export function parseOkResponse(raw: unknown, label: string): OkResponse {
  const obj = expectRecord(raw, label);
  if (obj.ok !== true) {
    throw new ApiParseError(`Expected ${label}.ok to be true.`);
  }
  return { ok: true };
}

export function parseFinishResponse(raw: unknown): FinishResponse {
  const obj = expectRecord(raw, "finish");
  if (obj.ok !== true) {
    throw new ApiParseError("Expected finish.ok to be true.");
  }
  return {
    ok: true,
    gates: expectRecord(obj.gates, "finish.gates"),
    result: expectRecord(obj.result, "finish.result"),
  };
}

function parseErrorPayload(raw: unknown, status: number): ApiError {
  if (!isRecord(raw)) {
    return new ApiError(`Request failed with status ${status}.`, status);
  }
  const message = typeof raw.error === "string" && raw.error.trim()
    ? raw.error
    : `Request failed with status ${status}.`;

  const failedClaims: FailedClaimDetail[] = [];
  if (Array.isArray(raw.failed_claims)) {
    for (const item of raw.failed_claims) {
      if (isRecord(item) && typeof item.id === "string") {
        failedClaims.push({
          id: item.id,
          reason: typeof item.reason === "string" ? item.reason : "Replay failed.",
        });
      }
    }
  }

  const conflicts: string[] = [];
  if (Array.isArray(raw.conflicts)) {
    for (const item of raw.conflicts) {
      if (typeof item === "string") {
        conflicts.push(item);
      }
    }
  }

  const ignoredFiles: string[] = [];
  if (Array.isArray(raw.ignored_files)) {
    for (const item of raw.ignored_files) {
      if (typeof item === "string") {
        ignoredFiles.push(item);
      }
    }
  }

  const blockers: string[] = [];
  if (Array.isArray(raw.blockers)) {
    for (const item of raw.blockers) {
      if (typeof item === "string" && item.trim()) {
        blockers.push(item);
      }
    }
  }

  const outsidePaths: string[] = [];
  if (Array.isArray(raw.outside_paths)) {
    for (const item of raw.outside_paths) {
      if (typeof item === "string" && item.trim()) {
        outsidePaths.push(item);
      }
    }
  }

  const errors: string[] = [];
  if (Array.isArray(raw.errors)) {
    for (const item of raw.errors) {
      if (typeof item === "string") {
        errors.push(item);
      }
    }
  }

  const gates = isRecord(raw.gates) ? raw.gates : null;

  return new ApiError(message, status, {
    failedClaims,
    conflicts,
    ignoredFiles,
    blockers,
    outsidePaths,
    gates,
    errors,
  });
}

export interface TokenEnvironment {
  readonly location: {
    readonly hash: string;
    readonly pathname: string;
    readonly search: string;
    readonly origin: string;
  };
  readonly history: {
    replaceState(data: unknown, unused: string, url?: string | URL | null): void;
  };
  readonly sessionStorage: Pick<Storage, "getItem" | "setItem" | "removeItem">;
}

function sanitizeStoredToken(value: string | null): string | null {
  if (value === null) {
    return null;
  }
  const trimmed = value.trim();
  if (!trimmed || trimmed === "null" || trimmed === "undefined") {
    return null;
  }
  return trimmed;
}

export function initSessionToken(env: TokenEnvironment = window): string | null {
  const hashToken = sanitizeStoredToken(env.location.hash.replace(/^#/, ""));

  if (hashToken !== null) {
    env.sessionStorage.setItem(SESSION_TOKEN_KEY, hashToken);
    env.sessionStorage.removeItem(LEGACY_TOKEN_KEY);
    const cleanUrl = `${env.location.pathname || "/"}${env.location.search || ""}`;
    env.history.replaceState(null, "", cleanUrl);
    return hashToken;
  }

  if (env.location.hash) {
    const cleanUrl = `${env.location.pathname || "/"}${env.location.search || ""}`;
    env.history.replaceState(null, "", cleanUrl);
  }

  const currentRaw = env.sessionStorage.getItem(SESSION_TOKEN_KEY);
  const current = sanitizeStoredToken(currentRaw);
  if (current !== null) {
    return current;
  }
  if (currentRaw !== null) {
    env.sessionStorage.removeItem(SESSION_TOKEN_KEY);
  }

  const legacyRaw = env.sessionStorage.getItem(LEGACY_TOKEN_KEY);
  const legacy = sanitizeStoredToken(legacyRaw);
  if (legacy !== null) {
    env.sessionStorage.setItem(SESSION_TOKEN_KEY, legacy);
    env.sessionStorage.removeItem(LEGACY_TOKEN_KEY);
    return legacy;
  }
  if (legacyRaw !== null) {
    env.sessionStorage.removeItem(LEGACY_TOKEN_KEY);
  }

  return null;
}

export function clearSessionToken(
  env: Pick<TokenEnvironment, "sessionStorage"> = window,
): void {
  try {
    env.sessionStorage.removeItem(SESSION_TOKEN_KEY);
    env.sessionStorage.removeItem(LEGACY_TOKEN_KEY);
  } catch {
    // Ignore storage failures in restricted contexts.
  }
}

export function buildPrivateSessionLink(
  token: string,
  loc: Pick<Location, "origin" | "pathname"> = window.location,
): string {
  const path = loc.pathname || "/";
  return `${loc.origin}${path}#${token}`;
}

export interface ApiClient {
  getSetup(signal?: AbortSignal): Promise<SetupInfo>;
  getOptions(signal?: AbortSignal): Promise<readonly WorkerOption[]>;
  getWatch(params: { readonly mission?: string; readonly role?: string }, signal?: AbortSignal): Promise<WatchSnapshot>;
  getWorker(params: { readonly mission: string; readonly role: string }, signal?: AbortSignal): Promise<WorkerDetail>;
  getDiff(params: { readonly mission: string; readonly role: string }, signal?: AbortSignal): Promise<DiffPayload>;
  startMission(payload: StartRequest): Promise<StartResponse>;
  approveWorker(payload: ApproveRequest): Promise<ApproveResponse>;
  requestChanges(payload: RequestChangesRequest): Promise<RequestChangesResponse>;
  resolveItem(payload: ResolveRequest): Promise<OkResponse>;
  reap(payload: ReapRequest): Promise<OkResponse>;
  finishMission(mission: string, allowedPrefixes?: readonly string[]): Promise<FinishResponse>;
}

export function createApiClient(
  token: string,
  fetchImpl: typeof fetch = (...args) => window.fetch(...args),
): ApiClient {
  async function request<T>(
    path: string,
    parse: (raw: unknown) => T,
    options?: {
      readonly method?: "GET" | "POST";
      readonly body?: unknown;
      readonly signal?: AbortSignal;
    },
  ): Promise<T> {
    const method = options?.method ?? "GET";
    const headers: Record<string, string> = {
      Authorization: `Bearer ${token}`,
    };
    const init: RequestInit = { method, headers };
    if (options?.signal !== undefined) {
      init.signal = options.signal;
    }
    if (options?.body !== undefined) {
      headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(options.body);
    }

    const response = await fetchImpl(`/api/${path}`, init);
    const text = await response.text();
    let parsed: unknown = null;
    if (text.length > 0) {
      try {
        parsed = JSON.parse(text);
      } catch {
        if (!response.ok) {
          throw new ApiError(`Request failed with status ${response.status}.`, response.status);
        }
        throw new ApiParseError(`Invalid JSON received from /api/${path}.`);
      }
    }

    if (!response.ok) {
      throw parseErrorPayload(parsed, response.status);
    }
    return parse(parsed);
  }

  return {
    getSetup(signal) {
      return request("setup", parseSetup, signal !== undefined ? { signal } : undefined);
    },
    getOptions(signal) {
      return request("options", parseOptions, signal !== undefined ? { signal } : undefined);
    },
    getWatch(params, signal) {
      const qs = new URLSearchParams();
      if (params.mission) {
        qs.set("mission", params.mission);
      }
      if (params.role) {
        qs.set("role", params.role);
      }
      const query = qs.toString();
      return request(
        query ? `watch?${query}` : "watch",
        parseWatchSnapshot,
        signal !== undefined ? { signal } : undefined,
      );
    },
    getWorker(params, signal) {
      const qs = new URLSearchParams({ mission: params.mission, role: params.role });
      return request(
        `worker?${qs.toString()}`,
        parseWorkerDetail,
        signal !== undefined ? { signal } : undefined,
      );
    },
    getDiff(params, signal) {
      const qs = new URLSearchParams({ mission: params.mission, role: params.role });
      return request(`diff?${qs.toString()}`, parseDiff, signal !== undefined ? { signal } : undefined);
    },
    startMission(payload) {
      return request("start", parseStartResponse, { method: "POST", body: payload });
    },
    approveWorker(payload) {
      return request("approve", parseApproveResponse, { method: "POST", body: payload });
    },
    requestChanges(payload) {
      return request("request-changes", parseRequestChangesResponse, { method: "POST", body: payload });
    },
    resolveItem(payload) {
      return request("resolve", (raw) => parseOkResponse(raw, "resolve"), { method: "POST", body: payload });
    },
    reap(payload) {
      return request("reap", (raw) => parseOkResponse(raw, "reap"), { method: "POST", body: payload });
    },
    finishMission(mission, allowedPrefixes) {
      return request("finish", parseFinishResponse, {
        method: "POST",
        body: {
          mission,
          ...(allowedPrefixes && allowedPrefixes.length > 0
            ? { allowed_prefixes: [...allowedPrefixes] }
            : {}),
        },
      });
    },
  };
}
