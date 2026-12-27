import fs from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";
import {
  buildInitialClaimCommands,
  captureReviewBaseline,
  computeTimelineSpan,
  describeTaskTiming,
  detectReviewChanges,
  disambiguateMissionLabels,
  escapeHiddenCharsForDisplay,
  findConflictingClaimEdits,
  formatDuration,
  formatLocalTime,
  formatMetricDuration,
  inspectHiddenCommandChars,
  isClaimMissingCommand,
  isClaimReplayEligible,
  isConfirmationTargetValid,
  isMissionActionable,
  isUnmergedTargetMissing,
  isWorkerReapable,
  normalizeCarriageReturns,
  reconcileClaimCommands,
} from "../format";
import {
  makeMissionFixture,
  makeReviewTaskFixture,
  makeRunningTaskFixture,
  makeTodoTaskFixture,
} from "./fixtures";

describe("timeline span maths", () => {
  it("computes sequential work and wait segments within [0, 100]%", () => {
    const task = makeReviewTaskFixture({
      work_began_s: 100,
      work_ended_s: 400,
      wait_began_s: 400,
      wait_ended_s: 1000,
      work_s: 300,
      wait_s: 600,
    });
    const span = computeTimelineSpan(task, 1000);
    expect(span.hasWork).toBe(true);
    expect(span.workLeftPct).toBeCloseTo(10, 4);
    expect(span.workWidthPct).toBeCloseTo(30, 4);
    expect(span.hasWait).toBe(true);
    expect(span.waitLeftPct).toBeCloseTo(40, 4);
    expect(span.waitWidthPct).toBeCloseTo(60, 4);
    expect(span.waitLeftPct + span.waitWidthPct).toBeLessThanOrEqual(100);
  });

  it("extends open spans to Now (axis end) when ended_s is null", () => {
    const running = makeRunningTaskFixture({
      work_began_s: 250,
      work_ended_s: null,
      wait_began_s: null,
      wait_ended_s: null,
      work_s: 750,
      wait_s: 0,
    });
    const span = computeTimelineSpan(running, 1000);
    expect(span.hasWork).toBe(true);
    expect(span.workLeftPct).toBeCloseTo(25, 4);
    expect(span.workWidthPct).toBeCloseTo(75, 4);
    expect(span.hasWait).toBe(false);
  });

  it("handles unstarted todo items and zero mission duration without NaN or overflow", () => {
    const todo = makeTodoTaskFixture();
    const todoSpan = computeTimelineSpan(todo, 0);
    expect(todoSpan.hasWork).toBe(false);
    expect(todoSpan.hasWait).toBe(false);

    const tiny = makeReviewTaskFixture({
      work_began_s: 999,
      work_ended_s: 1000,
      wait_began_s: 1000,
      wait_ended_s: 1000,
      work_s: 1,
      wait_s: 1,
    });
    const clamped = computeTimelineSpan(tiny, 1000);
    expect(clamped.workLeftPct + clamped.workWidthPct).toBeLessThanOrEqual(100);
    expect(clamped.waitLeftPct + clamped.waitWidthPct).toBeLessThanOrEqual(100);
  });

  it("describes timing in plain text for non-visual accessibility", () => {
    expect(describeTaskTiming(makeReviewTaskFixture({ work_s: 120, wait_s: 600 }))).toBe(
      "worked 2m, waiting 10m",
    );
    expect(describeTaskTiming(makeTodoTaskFixture())).toBe("Not started");
  });

  it("formats durations cleanly", () => {
    expect(formatDuration(null)).toBe("—");
    expect(formatDuration(45)).toBe("45s");
    expect(formatDuration(125)).toBe("2m 5s");
    expect(formatDuration(3660)).toBe("1h 1m");
    expect(formatMetricDuration(3600 * 36)).toBe("1.5 days");
  });
});

describe("changed-claim guard", () => {
  it("reports no changes when launch, head_sha, and claim commands match", () => {
    const task = makeReviewTaskFixture();
    const baseline = captureReviewBaseline(task);
    expect(detectReviewChanges(baseline, task)).toEqual([]);
  });

  it("detects launch, head_sha, and claim command changes", () => {
    const task = makeReviewTaskFixture();
    const baseline = captureReviewBaseline(task);

    const changed = makeReviewTaskFixture({
      launch: "launch-002",
      branch_status: {
        ...task.branch_status!,
        head_sha: "9999999999999999",
      },
      claims: [
        { ...task.claims[0]!, command: "pytest -q tests/other.py" },
        task.claims[1]!,
      ],
    });

    const reasons = detectReviewChanges(baseline, changed);
    expect(reasons).toHaveLength(3);
    expect(reasons.join(" | ")).toContain("launch");
    expect(reasons.join(" | ")).toContain("HEAD");
    expect(reasons.join(" | ")).toContain("c-auth");
  });

  it("detects isolated changes to launch, head_sha, command, verdict eligibility, and replay eligibility", () => {
    const task = makeReviewTaskFixture({
      claims: [
        {
          id: "c-auth",
          summary: "Pending verified claim",
          verdict: "VERIFIED",
          replay: "pending",
          command: "pytest -q tests/test_auth.py",
        },
        {
          id: "c-inc",
          summary: "Inconclusive claim with command",
          verdict: "INCONCLUSIVE",
          replay: "pending",
          command: "pytest -q tests/test_extra.py",
        },
        {
          id: "c-done",
          summary: "Already verified claim",
          verdict: "VERIFIED",
          replay: "verified",
          command: "pytest -q tests/test_done.py",
        },
      ],
    });
    const baseline = captureReviewBaseline(task, "m-1");

    // Launch alone
    expect(detectReviewChanges(baseline, { ...task, launch: "launch-002" }, "m-1")).toEqual([
      "Worker launch updated",
    ]);

    // HEAD SHA alone
    expect(
      detectReviewChanges(
        baseline,
        {
          ...task,
          branch_status: { ...task.branch_status!, head_sha: "9999999999999999" },
        },
        "m-1",
      ),
    ).toHaveLength(1);

    // Command alone
    expect(
      detectReviewChanges(
        baseline,
        {
          ...task,
          claims: [
            { ...task.claims[0]!, command: "pytest -q tests/test_auth.py -k v2" },
            task.claims[1]!,
            task.claims[2]!,
          ],
        },
        "m-1",
      ),
    ).toEqual(["Command changed for claim c-auth"]);

    // Verdict eligibility change alone (same ID & command)
    expect(
      detectReviewChanges(
        baseline,
        {
          ...task,
          claims: [
            task.claims[0]!,
            { ...task.claims[1]!, verdict: "VERIFIED" },
            task.claims[2]!,
          ],
        },
        "m-1",
      ),
    ).toEqual(["Claim c-inc became eligible for replay"]);

    // Target branch change alone
    expect(
      detectReviewChanges(
        baseline,
        {
          ...task,
          branch_status: { ...task.branch_status!, target_branch: "release/v2" },
        },
        "m-1",
      ),
    ).toEqual(["Target branch changed (main to release/v2)"]);

    // Superseded claim is neither replay-eligible nor missing-command, and never included in initial commands
    const supersededWithCmd = {
      id: "c-sup-cmd",
      summary: "Superseded claim with command",
      verdict: "VERIFIED",
      replay: "superseded" as const,
      command: "pytest -q tests/old.py",
    };
    const supersededNoCmd = {
      id: "c-sup-nocmd",
      summary: "Superseded claim without command",
      verdict: "VERIFIED",
      replay: "superseded" as const,
      command: null,
    };
    const commandlessPending = {
      id: "c-nocmd",
      summary: "Pending verified claim without command",
      verdict: "VERIFIED",
      replay: "pending" as const,
      command: null,
    };
    expect(isClaimReplayEligible(supersededWithCmd)).toBe(false);
    expect(isClaimMissingCommand(supersededWithCmd)).toBe(false);
    expect(isClaimMissingCommand(supersededNoCmd)).toBe(false);
    expect(isClaimMissingCommand(commandlessPending)).toBe(true);
    expect(
      buildInitialClaimCommands(
        makeReviewTaskFixture({ claims: [supersededWithCmd, supersededNoCmd, commandlessPending] }),
      ),
    ).toEqual({});

    // Replay state eligibility change alone (verified -> pending, same ID & command)
    expect(
      detectReviewChanges(
        baseline,
        {
          ...task,
          claims: [
            task.claims[0]!,
            task.claims[1]!,
            { ...task.claims[2]!, replay: "pending" },
          ],
        },
        "m-1",
      ),
    ).toEqual(["Claim c-done became eligible for replay"]);
  });

  it("preserves edits to unchanged claims and flags conflicts only when an edited claim's recorded command changes", () => {
    const task = makeReviewTaskFixture({
      claims: [
        {
          id: "c-1",
          summary: "First",
          verdict: "VERIFIED",
          replay: "pending",
          command: "pytest -q tests/a.py",
        },
        {
          id: "c-2",
          summary: "Second",
          verdict: "VERIFIED",
          replay: "pending",
          command: "pytest -q tests/b.py",
        },
      ],
    });
    const baseline = captureReviewBaseline(task, "m-1");
    const edited = {
      "c-1": "pytest -q tests/a.py -k custom",
      "c-2": "pytest -q tests/b.py",
    };

    // Unrelated update (head_sha + c-2 command changed, c-1 unchanged)
    const unrelatedUpdate = makeReviewTaskFixture({
      branch_status: { ...task.branch_status!, head_sha: "2222222222222222" },
      claims: [
        task.claims[0]!,
        { ...task.claims[1]!, command: "pytest -q tests/b_v2.py" },
      ],
    });
    expect(findConflictingClaimEdits(baseline, edited, unrelatedUpdate)).toEqual([]);
    expect(reconcileClaimCommands(baseline, edited, unrelatedUpdate)).toEqual({
      "c-1": "pytest -q tests/a.py -k custom",
      "c-2": "pytest -q tests/b_v2.py",
    });

    // Conflicting update on edited claim c-1
    const conflictingUpdate = makeReviewTaskFixture({
      claims: [
        { ...task.claims[0]!, command: "pytest -q tests/a_v2.py" },
        task.claims[1]!,
      ],
    });
    const conflicts = findConflictingClaimEdits(baseline, edited, conflictingUpdate);
    expect(conflicts).toHaveLength(1);
    expect(conflicts[0]).toMatchObject({
      id: "c-1",
      editedCommand: "pytest -q tests/a.py -k custom",
      recordedCommand: "pytest -q tests/a_v2.py",
    });

    expect(
      reconcileClaimCommands(baseline, edited, conflictingUpdate, {
        "c-1": { choice: "keep-edit", recordedCommand: "pytest -q tests/a_v2.py" },
      }),
    ).toEqual({
      "c-1": "pytest -q tests/a.py -k custom",
      "c-2": "pytest -q tests/b.py",
    });

    expect(
      reconcileClaimCommands(baseline, edited, conflictingUpdate, {
        "c-1": { choice: "use-updated", recordedCommand: "pytest -q tests/a_v2.py" },
      }),
    ).toEqual({
      "c-1": "pytest -q tests/a_v2.py",
      "c-2": "pytest -q tests/b.py",
    });
  });

  it("enforces snapshot selection match and confirmation target validity", () => {
    const m1 = makeMissionFixture({ mission_id: "m-1" });
    expect(isMissionActionable(m1, "m-1", "m-1", false)).toBe(true);
    expect(isMissionActionable(m1, "m-1", "m-2", false)).toBe(false);
    expect(isMissionActionable(m1, "m-1", "m-1", true)).toBe(false);

    const runningTask = makeRunningTaskFixture({ id: "coder-1", role: "coder-1", launch: "launch-001" });
    const completedTask = makeReviewTaskFixture({ launch: "launch-001", state: "done" });
    expect(isWorkerReapable(true, runningTask)).toBe(true);
    expect(isWorkerReapable(true, completedTask)).toBe(false);
    expect(isWorkerReapable(true, makeReviewTaskFixture({ state: "completed" }))).toBe(false);

    const target = { kind: "worker" as const, mission: "m-1", role: "coder-1", launch: "launch-001" };
    expect(isConfirmationTargetValid(target, "m-1", true, runningTask, null)).toBe(true);
    expect(isConfirmationTargetValid(target, "m-1", true, { ...runningTask, launch: "launch-002" }, null)).toBe(false);
    expect(isConfirmationTargetValid(target, "m-1", true, completedTask, null)).toBe(false);
    expect(isConfirmationTargetValid(target, "m-1", true, { ...runningTask, lane: "done" }, null)).toBe(false);
    expect(isConfirmationTargetValid(target, "m-1", false, runningTask, null)).toBe(false);
  });
});

function hexToRelativeLuminance(hex: string): number {
  const clean = hex.replace(/^#/, "");
  const r = parseInt(clean.slice(0, 2), 16) / 255;
  const g = parseInt(clean.slice(2, 4), 16) / 255;
  const b = parseInt(clean.slice(4, 6), 16) / 255;
  const toLinear = (c: number) => (c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4);
  return 0.2126 * toLinear(r) + 0.7152 * toLinear(g) + 0.0722 * toLinear(b);
}

function contrastRatio(hexA: string, hexB: string): number {
  const l1 = hexToRelativeLuminance(hexA);
  const l2 = hexToRelativeLuminance(hexB);
  const lighter = Math.max(l1, l2);
  const darker = Math.min(l1, l2);
  return (lighter + 0.05) / (darker + 0.05);
}

describe("design tokens and CSS contrast / focus rules", () => {
  it("uses a dedicated field border meeting WCAG 2.1 AA 3:1 non-text contrast and neutral focus ring", () => {
    const tokensCss = fs.readFileSync(path.resolve(__dirname, "../styles/tokens.css"), "utf8");
    const layoutCss = fs.readFileSync(path.resolve(__dirname, "../styles/layout.css"), "utf8");

    const tokenValue = (name: string): string => {
      const match = tokensCss.match(new RegExp(`${name}:\\s*(#[0-9a-fA-F]{6})`));
      expect(match?.[1], `Expected token ${name} to be a 6-digit hex color`).toBeTruthy();
      return match![1]!;
    };

    const borderInput = tokenValue("--border-input");
    const bgPanel = tokenValue("--bg-panel");
    const bgReview = tokenValue("--bg-review");
    const bgInput = tokenValue("--bg-input");

    expect(contrastRatio(borderInput, bgPanel)).toBeGreaterThanOrEqual(3);
    expect(contrastRatio(borderInput, bgReview)).toBeGreaterThanOrEqual(3);
    expect(contrastRatio(borderInput, bgInput)).toBeGreaterThanOrEqual(3);

    expect(layoutCss).toMatch(
      /input,\s*select,\s*textarea\s*\{[^}]*color:\s*var\(--text-primary\)/,
    );
    expect(layoutCss).toMatch(
      /input,\s*select,\s*textarea\s*\{[^}]*border:\s*1px solid var\(--border-input\)/,
    );
    expect(layoutCss).toMatch(
      /input::placeholder,\s*textarea::placeholder\s*\{[^}]*color:\s*var\(--text-muted\)/,
    );
    expect(layoutCss).toMatch(/:focus-visible\s*\{[^}]*outline:\s*2px solid var\(--focus-ring\)/);
    expect(layoutCss).not.toMatch(/:focus-visible\s*\{[^}]*var\(--lime\)/);
    expect(layoutCss).toMatch(/@media \(max-width: 960px\)[\s\S]*\.sidebar\s*\{[^}]*visibility:\s*hidden/);
    // Board cards left-align children inside flex column button
    expect(layoutCss).toMatch(/\.board-card\s*\{[^}]*align-items:\s*flex-start/);
    expect(layoutCss).toMatch(/\.board-card\s*\{[^}]*text-align:\s*left/);
    // Unsandboxed note does not use amber (amber is only for waiting on a person)
    expect(layoutCss).not.toMatch(/\.unsandboxed-note\s*\{[^}]*var\(--amber\)/);
    // 390px (<= 440px) keeps metrics strip in two columns instead of collapsing to one column
    expect(layoutCss).not.toMatch(/@media \(max-width: 440px\)\s*\{[\s\S]*\.metrics-strip\s*\{[^}]*grid-template-columns:\s*minmax\(0,\s*1fr\)/);
    // Clamped text breaks long words like SHAs
    expect(layoutCss).toMatch(/\.clamp-text\s*\{[^}]*overflow-wrap:\s*anywhere/);
  });
});

describe("local time, hidden characters, target check, and mission label disambiguation", () => {
  it("formats UTC ISO timestamps in local time (time to second today, with date on other days, full title with zone)", () => {
    const now = new Date("2026-12-27T10:00:00Z");
    const today = formatLocalTime("2026-12-27T01:18:43.837322Z", now, "Asia/Singapore");
    expect(today).not.toBeNull();
    expect(today?.dateTime).toBe("2026-12-27T01:18:43.837Z");
    expect(today?.text).toMatch(/9:18:43|09:18:43/);
    expect(today?.text).not.toContain("2026-12-27T");
    expect(today?.text).not.toContain("Dec");
    expect(today?.title).toMatch(/Dec\s+27,\s+2026/);
    expect(today?.title).toMatch(/9:18:43|09:18:43/);
    expect(today?.title).toMatch(/GMT\+8|SGT|\+08/);

    const yesterday = formatLocalTime("2026-12-25T23:05:09Z", now, "Asia/Singapore");
    expect(yesterday?.text).toMatch(/Dec\s+26/);
    expect(yesterday?.text).toMatch(/7:05:09|07:05:09/);
    expect(yesterday?.title).toMatch(/2026/);
  });

  it("detects and visibly escapes CR, bidi overrides, and hidden controls", () => {
    const tricky = "echo ok\r\n# \u202eevil\u202c\u200b";
    const findings = inspectHiddenCommandChars(tricky);
    expect(findings.map((f) => f.shortTag)).toEqual(["CR", "RLO", "PDF", "ZWSP"]);
    expect(findings[0]?.kind).toBe("cr");
    expect(findings[1]?.kind).toBe("bidi");

    const escaped = escapeHiddenCharsForDisplay(tricky);
    expect(escaped).toContain("[CR U+000D]");
    expect(escaped).toContain("[RLO U+202E]");
    expect(escaped).toContain("[PDF U+202C]");
    expect(escaped).toContain("[ZWSP U+200B]");
    expect(normalizeCarriageReturns("a\r\nb\rc")).toBe("a\nb\nc");

    // Plain multiline LF/tab text has zero findings
    expect(inspectHiddenCommandChars("pytest -q\n\techo done")).toEqual([]);
  });

  it("flags unmerged branches with no target branch and disambiguates repeated mission labels", () => {
    const detached = makeReviewTaskFixture({
      branch_status: {
        ...makeReviewTaskFixture().branch_status!,
        target_branch: "",
        merged: false,
      },
    });
    expect(isUnmergedTargetMissing(detached)).toBe(true);
    expect(
      isUnmergedTargetMissing({
        ...detached,
        branch_status: { ...detached.branch_status!, merged: true },
      }),
    ).toBe(false);
    expect(isUnmergedTargetMissing({ ...detached, branch_status: null })).toBe(false);

    const labels = disambiguateMissionLabels([
      "web-fix-tests-1a2b3c4d",
      "web-fix-tests-9f8e7d6c",
      "web-unique-mission-abcdef12",
    ]);
    expect(labels["web-fix-tests-1a2b3c4d"]).toEqual({
      label: "Fix tests",
      disambiguator: "1a2b3c4d",
    });
    expect(labels["web-fix-tests-9f8e7d6c"]).toEqual({
      label: "Fix tests",
      disambiguator: "9f8e7d6c",
    });
    expect(labels["web-unique-mission-abcdef12"]).toEqual({
      label: "Unique mission",
      disambiguator: null,
    });
  });
});
