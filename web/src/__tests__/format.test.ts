import { describe, expect, it } from "vitest";
import {
  captureReviewBaseline,
  computeTimelineSpan,
  describeTaskTiming,
  detectReviewChanges,
  formatDuration,
  formatMetricDuration,
} from "../format";
import { makeReviewTaskFixture, makeRunningTaskFixture, makeTodoTaskFixture } from "./fixtures";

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
});
