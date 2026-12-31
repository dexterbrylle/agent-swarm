import { vi } from "vitest";
import type { ApiClient } from "../api";
import type {
  DiffPayload,
  SetupInfo,
  TaskRow,
  WatchEmpty,
  WatchMission,
  WatchWaiting,
  WorkerDetail,
  WorkerOption,
} from "../types";

export function makeSetupFixture(overrides: Partial<SetupInfo> = {}): SetupInfo {
  return {
    project: "agent-swarm",
    mission: "",
    interval: 60,
    default_budget: {
      max_spawns: 20,
      max_usd: 25,
      max_tokens: 40_000_000,
      max_waves: 4,
      wall_timeout_s: 1800,
    },
    default_allowed_prefixes: ["src/", "tests/"],
    is_git_repo: true,
    branch: "main",
    dirty: false,
    leads: [
      {
        harness: "claude",
        provider: "anthropic",
        model: "claude-opus-5-6",
        effort: "medium",
        installed: true,
        available: true,
        reason: "",
      },
      {
        harness: "codex",
        provider: "openai",
        model: "gpt-6.2-sol",
        effort: "medium",
        installed: true,
        available: false,
        reason: "Codex sandbox denies network to child processes, so it cannot spawn workers.",
      },
      {
        harness: "agy",
        provider: "google",
        model: "gemini-4-neon-medium",
        effort: "medium",
        installed: false,
        available: false,
        reason: "CLI not installed.",
      },
      {
        harness: "pi",
        provider: "pi",
        model: "default",
        effort: "high",
        installed: true,
        available: true,
        reason: "",
      },
    ],
    ...overrides,
  };
}

export function makeOptionsFixture(): readonly WorkerOption[] {
  return [
    {
      profile: "scout",
      provider: "anthropic",
      harness: "claude",
      model: "claude-sonnet-5-6",
      effort: "medium",
      installed: true,
      can_write: false,
      write_error: "Profile scout is read-only.",
    },
    {
      profile: "worker",
      provider: "openai",
      harness: "codex",
      model: "gpt-6.2-sol",
      effort: "high",
      installed: true,
      can_write: true,
      write_error: "",
    },
    {
      profile: "reviewer",
      provider: "google",
      harness: "agy",
      model: "gemini-4-neon-medium",
      effort: "medium",
      installed: false,
      can_write: false,
      write_error: "CLI agy is not installed.",
    },
  ];
}

export function makeReviewTaskFixture(overrides: Partial<TaskRow> = {}): TaskRow {
  return {
    id: "coder-1",
    kind: "worker",
    role: "coder-1",
    title: "Fix token race in session store",
    lane: "review",
    state: "done",
    provider: "openai",
    harness: "codex",
    model: "gpt-6.2-sol",
    effort: "high",
    work_began_s: 10,
    work_ended_s: 310,
    wait_began_s: 310,
    wait_ended_s: 910,
    work_s: 300,
    wait_s: 600,
    summary: "Added atomic lock around session write and regression test.",
    verdict: "PASS",
    launch: "launch-001",
    claims: [
      {
        id: "c-auth",
        summary: "Race test passes under concurrent requests",
        verdict: "VERIFIED",
        replay: "pending",
        command: "pytest -q tests/test_auth.py",
      },
      {
        id: "c-doc",
        summary: "No command claim",
        verdict: "VERIFIED",
        replay: "pending",
        command: null,
      },
    ],
    artifacts: ["src/auth.py", "tests/test_auth.py"],
    branch_status: {
      branch: "fix-token-race/coder-1",
      target_branch: "main",
      head_sha: "abcdef1234567890",
      ahead_commits: 2,
      merged: false,
      dirty: false,
      changed_files: 2,
    },
    checklist_item_ids: ["coder-1"],
    approved: false,
    current_step: { kind: "command", label: "pytest -q tests/test_auth.py" },
    last_activity_at: "2026-12-27T07:50:10Z",
    tokens_used: 12400,
    cost_usd: 0.42,
    ...overrides,
  };
}

export function makeRunningTaskFixture(overrides: Partial<TaskRow> = {}): TaskRow {
  return {
    id: "scout-1",
    kind: "worker",
    role: "scout-1",
    title: "Audit middleware headers",
    lane: "in_progress",
    state: "running",
    provider: "anthropic",
    harness: "claude",
    model: "claude-sonnet-5-6",
    effort: "medium",
    work_began_s: 500,
    work_ended_s: 910,
    wait_began_s: null,
    wait_ended_s: null,
    work_s: 410,
    wait_s: 0,
    summary: "Scanning HTTP response headers.",
    verdict: "",
    launch: "launch-002",
    claims: [],
    artifacts: [],
    branch_status: null,
    checklist_item_ids: ["scout-1"],
    approved: false,
    current_step: { kind: "search", label: "Scanning HTTP response headers" },
    last_activity_at: "2026-12-27T07:55:00Z",
    tokens_used: 4200,
    cost_usd: null,
    ...overrides,
  };
}

export function makeTodoTaskFixture(overrides: Partial<TaskRow> = {}): TaskRow {
  return {
    id: "docs-check",
    kind: "checklist",
    role: null,
    title: "Update release notes",
    lane: "todo",
    state: "open",
    provider: "",
    harness: "",
    model: "",
    effort: "",
    work_began_s: null,
    work_ended_s: null,
    wait_began_s: null,
    wait_ended_s: null,
    work_s: 0,
    wait_s: 0,
    summary: "",
    verdict: "",
    launch: null,
    claims: [],
    artifacts: [],
    branch_status: null,
    checklist_item_ids: ["docs-check"],
    approved: false,
    current_step: null,
    last_activity_at: null,
    tokens_used: null,
    cost_usd: null,
    ...overrides,
  };
}

export function makeMissionFixture(overrides: Partial<WatchMission> = {}): WatchMission {
  const reviewTask = makeReviewTaskFixture();
  const runningTask = makeRunningTaskFixture();
  const todoTask = makeTodoTaskFixture();
  return {
    kind: "mission",
    mode: "active",
    aborted: false,
    mission_id: "web-fix-token-race-1a2b3c4d",
    status: "ACTIVE",
    playbook: "implement",
    objective: "Fix token race in session store",
    done: "All auth tests pass and G3 holds",
    wave: 1,
    next_action: "Review coder-1",
    checks_done: 0,
    checks_total: 3,
    checks: [
      { id: "coder-1", item: "Fix token race in session store", resolved: false },
      { id: "scout-1", item: "Audit middleware headers", resolved: false },
      { id: "docs-check", item: "Update release notes", resolved: false },
    ],
    gates: [
      { id: "G1", status: "BLOCK" },
      { id: "G2", status: "BLOCK" },
      { id: "G3", status: "pending" },
      { id: "G4", status: "BLOCK" },
    ],
    workers: [
      {
        name: "coder-1",
        role_kind: "worker",
        state: "done",
        animating: false,
        model: "gpt-6.2-sol",
        elapsed: "05:00",
        tokens: "12.4k",
        began: 10,
        ended: 310,
        harness: "codex",
        branch: "fix-token-race/coder-1",
        verdict: "PASS",
        summary: reviewTask.summary,
      },
      {
        name: "scout-1",
        role_kind: "scout",
        state: "running",
        animating: true,
        model: "claude-sonnet-5-6",
        elapsed: "06:50",
        tokens: "4.2k",
        began: 500,
        ended: 910,
        harness: "claude",
        branch: "",
        verdict: "",
        summary: runningTask.summary,
      },
    ],
    events: [
      {
        timestamp: "2026-12-27T07:50:10.837322Z",
        role_kind: "worker",
        role_name: "coder-1",
        kind: "DONE",
        summary: "Completed with PASS",
      },
    ],
    result_ready: false,
    event_count: 8,
    has_running: true,
    elapsed: "15:10",
    seconds: 910,
    history: ["web-fix-token-race-1a2b3c4d", "web-prior-audit-9f8e7d6c"],
    selected: "coder-1",
    output: ["line 1: reading src/auth.py", "line 2: running pytest", "line 3: 4 passed"],
    kpis: {
      waiting_on_you: { count: 1, oldest_wait_s: 600 },
      avg_work_seconds: 300,
      avg_wait_seconds: 600,
      spend: {
        usd_used: 0.42,
        max_usd: 10,
        tokens_used: 16600,
        max_tokens: 500000,
        spawns_used: 2,
        max_spawns: 8,
        cost_complete: false,
      },
    },
    tasks: [reviewTask, runningTask, todoTask],
    wait_by_author: [
      { role: "coder-1", provider: "openai", work_s: 300, wait_s: 600 },
      { role: "scout-1", provider: "anthropic", work_s: 410, wait_s: 0 },
    ],
    decisions: [
      {
        timestamp: "2026-12-27T07:45:00Z",
        role: "lead",
        what: "Dispatched wave 1",
        why: "Split implementation and header audit",
        result: "ok",
      },
    ],
    lead: null,
    ...overrides,
  };
}

export function makeDiffFixture(overrides: Partial<DiffPayload> = {}): DiffPayload {
  return {
    role: "coder-1",
    base_sha: "1111111111111111",
    head_sha: "abcdef1234567890",
    stat: " src/auth.py | 3 ++-\n 1 file changed, 2 insertions(+), 1 deletion(-)",
    truncated: false,
    files: [
      {
        path: "src/auth.py",
        old_path: null,
        status: "modified",
        additions: 2,
        deletions: 1,
        binary: false,
        mode_change: null,
        hunks: [
          {
            header: "@@ -10,3 +10,4 @@ def save_token():",
            lines: [
              { kind: "context", old: 10, new: 10, text: "def save_token(store, tok):" },
              { kind: "del", old: 11, new: null, text: "    store.write(tok)" },
              { kind: "add", old: null, new: 11, text: "    with store.lock():" },
              { kind: "add", old: null, new: 12, text: "        store.write(tok)" },
            ],
          },
        ],
      },
    ],
    ...overrides,
  };
}

export function makeWorkerDetailFixture(overrides: Partial<WorkerDetail> = {}): WorkerDetail {
  return {
    mission: "web-fix-token-race-1a2b3c4d",
    role: "scout-1",
    launch: "launch-002",
    kind: "worker",
    harness: "claude",
    provider: "anthropic",
    model: "claude-sonnet-5-6",
    effort: "medium",
    state: "running",
    lane: "in_progress",
    running: true,
    started_at: "2026-12-27T07:45:00Z",
    ended_at: null,
    last_activity_at: "2026-12-27T07:55:00Z",
    tokens_used: 4200,
    cost_usd: null,
    task: "Audit HTTP middleware headers for security gaps.\nLine 2 of task.\nLine 3 of task.\nLine 4 of task with extra details to allow expanding.",
    task_truncated: false,
    current: {
      id: "step-2",
      kind: "command",
      label: "npm run test",
      detail: "vitest run\n2 passed",
      status: "running",
      duration_s: 4.2,
    },
    steps: [
      {
        id: "step-1",
        kind: "read",
        label: "src/middleware.py",
        detail: "Read 120 lines",
        status: "ok",
        duration_s: 0.4,
      },
      {
        id: "step-2",
        kind: "command",
        label: "npm run test",
        detail: "vitest run\n2 passed",
        status: "running",
        duration_s: 4.2,
      },
    ],
    steps_truncated: false,
    counts: { command: 1, read: 1, edit: 0, search: 0, message: 0, tool: 0, error: 0 },
    files: [{ path: "src/middleware.py", action: "read", count: 1 }],
    notice: "",
    ...overrides,
  };
}

export const EMPTY_WATCH: WatchEmpty = { kind: "empty", history: [] };
export const WAITING_WATCH: WatchWaiting = {
  kind: "waiting",
  requested_mission: "missing-mission",
  reason: "Mission not started yet.",
  history: ["web-prior-audit-9f8e7d6c"],
};

export function createMockClient(overrides: Partial<ApiClient> = {}): ApiClient {
  return {
    getSetup: vi.fn(async () => makeSetupFixture()),
    getOptions: vi.fn(async () => makeOptionsFixture()),
    getWatch: vi.fn(async () => makeMissionFixture()),
    getWorker: vi.fn(async (params: { readonly mission: string; readonly role: string }) =>
      makeWorkerDetailFixture({ mission: params.mission, role: params.role }),
    ),
    getDiff: vi.fn(async () => makeDiffFixture()),
    startMission: vi.fn(async () => ({ mission: "web-new-12345678", errors: [] })),
    approveWorker: vi.fn(async () => ({
      ok: true as const,
      merged_sha: "deadbeef123",
      verified: ["c-auth"],
      skipped_claims: ["c-doc"],
      resolved: ["coder-1"],
    })),
    requestChanges: vi.fn(async () => ({ ok: true as const, role: "coder-1-r2" })),
    resolveItem: vi.fn(async () => ({ ok: true as const })),
    reap: vi.fn(async () => ({ ok: true as const })),
    finishMission: vi.fn(async () => ({ ok: true as const, gates: {}, result: {} })),
    ...overrides,
  };
}
