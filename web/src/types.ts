export type LeadHarness = "claude" | "codex" | "agy" | "pi";

export interface LeadOption {
  readonly harness: LeadHarness;
  readonly provider: string;
  readonly model: string;
  readonly effort: string;
  readonly installed: boolean;
  readonly available: boolean;
  readonly reason: string;
}

export interface DefaultBudget {
  readonly max_spawns: number;
  readonly max_usd: number;
  readonly max_tokens: number;
  readonly max_waves: number;
  readonly wall_timeout_s: number;
}

export interface SetupInfo {
  readonly project: string;
  readonly mission: string;
  readonly interval: number;
  readonly default_budget: DefaultBudget;
  readonly default_allowed_prefixes: readonly string[];
  readonly is_git_repo: boolean;
  readonly branch: string | null;
  readonly dirty: boolean;
  readonly leads: readonly LeadOption[];
}

export interface WorkerOption {
  readonly profile: string;
  readonly provider: string;
  readonly harness: string;
  readonly model: string;
  readonly effort: string;
  readonly installed: boolean;
  readonly can_write: boolean;
  readonly write_error: string;
}

export type TaskKind = "worker" | "lead" | "checklist";
export type TaskLane = "review" | "in_progress" | "todo" | "done";
export type ClaimReplayState = "verified" | "failed" | "pending" | "superseded";

export interface TaskClaim {
  readonly id: string;
  readonly summary: string;
  readonly verdict: string;
  readonly replay: ClaimReplayState;
  readonly command: string | null;
}

export interface BranchStatus {
  readonly branch: string;
  readonly target_branch: string;
  readonly head_sha: string | null;
  readonly ahead_commits: number;
  readonly merged: boolean;
  readonly dirty: boolean;
  readonly changed_files: number;
}

export interface TaskCurrentStep {
  readonly kind: string;
  readonly label: string;
}

export interface TaskRow {
  readonly id: string;
  readonly kind: TaskKind;
  readonly role: string | null;
  readonly title: string;
  readonly lane: TaskLane;
  readonly state: string;
  readonly provider: string;
  readonly harness: string;
  readonly model: string;
  readonly effort: string;
  readonly first_began_s?: number | null;
  readonly work_began_s: number | null;
  readonly work_ended_s: number | null;
  readonly wait_began_s: number | null;
  readonly wait_ended_s: number | null;
  readonly work_s: number;
  readonly wait_s: number;
  readonly summary: string;
  readonly verdict: string;
  readonly launch: string | null;
  readonly claims: readonly TaskClaim[];
  readonly artifacts: readonly string[];
  readonly branch_status: BranchStatus | null;
  readonly checklist_item_ids: readonly string[];
  readonly approved: boolean;
  readonly current_step: TaskCurrentStep | null;
  readonly last_activity_at: string | null;
  readonly tokens_used: number | null;
  readonly cost_usd: number | null;
}

export type WorkerStepKind = "command" | "read" | "edit" | "search" | "message" | "tool" | "error";
export type WorkerStepStatus = "running" | "ok" | "failed" | "unknown";

export interface WorkerStep {
  readonly id: string;
  readonly kind: WorkerStepKind;
  readonly label: string;
  readonly detail: string;
  readonly status: WorkerStepStatus;
  readonly duration_s: number | null;
}

export interface WorkerCounts {
  readonly command: number;
  readonly read: number;
  readonly edit: number;
  readonly search: number;
  readonly message: number;
  readonly tool: number;
  readonly error: number;
}

export interface WorkerFileRef {
  readonly path: string;
  readonly action: "read" | "edit";
  readonly count: number;
}

export interface WorkerDetail {
  readonly mission: string;
  readonly role: string;
  readonly launch: string | null;
  readonly kind: "worker" | "lead";
  readonly harness: string;
  readonly provider: string;
  readonly model: string;
  readonly effort: string;
  readonly state: string;
  readonly lane: TaskLane;
  readonly running: boolean;
  readonly started_at: string | null;
  readonly ended_at: string | null;
  readonly last_activity_at: string | null;
  readonly tokens_used: number | null;
  readonly cost_usd: number | null;
  readonly task: string;
  readonly task_truncated: boolean;
  readonly current: WorkerStep | null;
  readonly steps: readonly WorkerStep[];
  readonly steps_truncated: boolean;
  readonly counts: WorkerCounts;
  readonly files: readonly WorkerFileRef[];
  readonly notice: string;
}

export interface KpiWaitingOnYou {
  readonly count: number;
  readonly oldest_wait_s: number | null;
}

export interface KpiSpend {
  readonly usd_used: number | null;
  readonly max_usd: number | null;
  readonly tokens_used: number | null;
  readonly max_tokens: number | null;
  readonly spawns_used: number | null;
  readonly max_spawns: number | null;
  readonly cost_complete: boolean;
}

export interface KpiSummary {
  readonly waiting_on_you: KpiWaitingOnYou;
  readonly avg_work_seconds: number | null;
  readonly avg_wait_seconds: number | null;
  readonly spend: KpiSpend;
}

export interface WaitByAuthorRow {
  readonly role: string;
  readonly provider: string;
  readonly work_s: number;
  readonly wait_s: number;
}

export interface DecisionEntry {
  readonly timestamp: string;
  readonly role: string;
  readonly what: string;
  readonly why: string;
  readonly result: string;
}

export interface LeadState {
  readonly running: boolean;
  readonly harness: string;
  readonly model: string;
  readonly started_at: string;
  readonly output: readonly string[];
}

export interface ChecklistItem {
  readonly id: string;
  readonly item: string;
  readonly resolved: boolean;
}

export interface GateStatus {
  readonly id: string;
  readonly status: string;
}

export interface WorkerLegacyRow {
  readonly name: string;
  readonly role_kind: string;
  readonly state: string;
  readonly animating: boolean;
  readonly model: string;
  readonly elapsed: string;
  readonly tokens: string;
  readonly began: number;
  readonly ended: number;
  readonly harness: string;
  readonly branch: string;
  readonly verdict: string;
  readonly summary: string;
}

export interface EventEntry {
  readonly timestamp: string;
  readonly role_kind: string;
  readonly role_name: string;
  readonly kind: string;
  readonly summary: string;
}

export interface WatchEmpty {
  readonly kind: "empty";
  readonly history: readonly string[];
}

export interface WatchWaiting {
  readonly kind: "waiting";
  readonly requested_mission: string;
  readonly reason: string;
  readonly history: readonly string[];
}

export interface WatchMission {
  readonly kind: "mission";
  readonly mode: "active" | "finished";
  readonly aborted: boolean;
  readonly reason: string;
  readonly mission_id: string;
  readonly status: string;
  readonly playbook: string;
  readonly objective: string;
  readonly done: string;
  readonly wave: number;
  readonly next_action: string;
  readonly checks_done: number;
  readonly checks_total: number;
  readonly checks: readonly ChecklistItem[];
  readonly gates: readonly GateStatus[];
  readonly workers: readonly WorkerLegacyRow[];
  readonly events: readonly EventEntry[];
  readonly result_ready: boolean;
  readonly event_count: number;
  readonly has_running: boolean;
  readonly elapsed: string;
  readonly seconds: number;
  readonly history: readonly string[];
  readonly selected: string | null;
  readonly output: readonly string[];
  readonly kpis: KpiSummary;
  readonly tasks: readonly TaskRow[];
  readonly wait_by_author: readonly WaitByAuthorRow[];
  readonly decisions: readonly DecisionEntry[];
  readonly lead: LeadState | null;
}

export type WatchSnapshot = WatchEmpty | WatchWaiting | WatchMission;

export type DiffFileStatus = "added" | "modified" | "deleted" | "renamed";
export type DiffLineKind = "context" | "add" | "del";

export interface DiffLine {
  readonly kind: DiffLineKind;
  readonly old: number | null;
  readonly new: number | null;
  readonly text: string;
}

export interface DiffHunk {
  readonly header: string;
  readonly lines: readonly DiffLine[];
}

export interface DiffFile {
  readonly path: string;
  readonly old_path: string | null;
  readonly status: DiffFileStatus;
  readonly additions: number;
  readonly deletions: number;
  readonly binary: boolean;
  readonly mode_change: string | null;
  readonly hunks: readonly DiffHunk[];
}

export interface DiffPayload {
  readonly role: string;
  readonly base_sha: string;
  readonly head_sha: string;
  readonly stat: string;
  readonly truncated: boolean;
  readonly files: readonly DiffFile[];
}

export interface StartBudget {
  readonly max_spawns?: number;
  readonly max_usd?: number;
  readonly max_tokens?: number;
  readonly max_waves?: number;
  readonly wall_timeout_s?: number;
}

export interface StartWorkerPlan {
  readonly role: string;
  readonly task: string;
  readonly profile: string;
  readonly provider: string;
  readonly write: boolean;
}

interface StartCommonRequest {
  readonly objective: string;
  readonly done: string;
  readonly test?: string;
  readonly allowed_prefixes?: readonly string[];
  readonly held_out?: readonly string[];
  readonly budget?: StartBudget;
}

export interface StartLeadRequest extends StartCommonRequest {
  readonly mode: "lead";
  readonly lead: LeadHarness;
  readonly playbook: string;
  readonly checks?: readonly string[];
}

export interface StartWaveRequest extends StartCommonRequest {
  readonly mode: "wave";
  readonly workers: readonly StartWorkerPlan[];
}

export type StartRequest = StartLeadRequest | StartWaveRequest;

export interface StartResponse {
  readonly mission: string;
  readonly errors: readonly string[];
}

export interface ApproveRequest {
  readonly mission: string;
  readonly role: string;
  readonly launch: string;
  readonly head_sha: string | null;
  readonly target_branch?: string | null;
  readonly claim_commands: Readonly<Record<string, string>>;
  readonly accept_ignored?: readonly string[];
  readonly why?: string;
}

export interface ApproveResponse {
  readonly ok: true;
  readonly merged_sha: string | null;
  readonly verified: readonly string[];
  readonly skipped_claims: readonly string[];
  readonly resolved: readonly string[];
}

export interface RequestChangesRequest {
  readonly mission: string;
  readonly role: string;
  readonly launch: string;
  readonly feedback: string;
  readonly provider?: string;
  readonly profile?: string;
}

export interface RequestChangesResponse {
  readonly ok: true;
  readonly role: string;
}

export interface ResolveRequest {
  readonly mission: string;
  readonly item_id: string;
  readonly why: string;
  readonly evidence?: string;
}

export interface ReapRoleRequest {
  readonly mission: string;
  readonly role: string;
  readonly launch?: string;
  readonly reason?: string;
}

export interface ReapLeadRequest {
  readonly mission: string;
  readonly lead: true;
  readonly reason?: string;
}

export interface ReapAbortRequest {
  readonly mission: string;
  readonly abort: true;
  readonly reason?: string;
}

export type ReapRequest = ReapRoleRequest | ReapLeadRequest | ReapAbortRequest;

export interface OkResponse {
  readonly ok: true;
}

export interface FinishResponse {
  readonly ok: true;
  readonly gates: Readonly<Record<string, unknown>>;
  readonly result: Readonly<Record<string, unknown>>;
}

export interface FailedClaimDetail {
  readonly id: string;
  readonly reason: string;
}

export interface ChecklistResolutionDraft {
  readonly why: string;
  readonly evidence: string;
}

export interface FinishErrorInfo {
  readonly message: string;
  readonly blockers: readonly string[];
  readonly outsidePaths: readonly string[];
  readonly gates: Readonly<Record<string, unknown>> | null;
}

export type SidebarSection = "tasks" | "agents" | "codebase" | "gates";
export type ViewMode = "timeline" | "board";
export type ConnectionState = "connecting" | "live" | "stale" | "disconnected";
