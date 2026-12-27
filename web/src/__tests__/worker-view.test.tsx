import fs from "node:fs";
import path from "node:path";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { App } from "../App";
import { ApiError, parseWorkerDetail, type ApiClient } from "../api";
import { assignMissionCharacters, baseRoleName, poseForState } from "../characters";
import { ExpandableText } from "../components/ExpandableText";
import { formatCost, formatLocalTime, getBranchStatusLabel, getDiffDisabledReason } from "../format";
import type { TaskRow, WatchSnapshot, WorkerDetail } from "../types";
import {
  makeDiffFixture,
  makeMissionFixture,
  makeOptionsFixture,
  makeReviewTaskFixture,
  makeRunningTaskFixture,
  makeSetupFixture,
  makeWorkerDetailFixture,
} from "./fixtures";

function createMockClient(overrides: Partial<ApiClient> = {}): ApiClient {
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

function mockMatchMedia(maxWidthMatches: number) {
  const original = window.matchMedia;
  window.matchMedia = vi.fn().mockImplementation((query: string) => {
    const m = query.match(/max-width:\s*(\d+)px/);
    const limit = m ? Number(m[1]) : 0;
    return {
      matches: maxWidthMatches <= limit,
      media: query,
      onchange: null,
      addListener: vi.fn(),
      removeListener: vi.fn(),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      dispatchEvent: vi.fn(),
    };
  });
  return () => {
    window.matchMedia = original;
  };
}

describe("characters and pose mapping", () => {
  it("assigns distinct characters to 6 workers of the same CLI, stably across reloads, preserves revision character, and handles unknown harness", () => {
    const sixWorkers: TaskRow[] = Array.from({ length: 6 }, (_, i) =>
      makeRunningTaskFixture({
        id: `w-${i + 1}`,
        role: `w-${i + 1}`,
        harness: "claude",
        work_began_s: i * 10,
      }),
    );
    const revision = makeRunningTaskFixture({
      id: "w-2-r2",
      role: "w-2-r2",
      harness: "claude",
      work_began_s: 90,
    });
    const unknown = makeRunningTaskFixture({
      id: "mystery",
      role: "mystery",
      harness: "unknown-cli",
      work_began_s: 100,
    });

    const map1 = assignMissionCharacters("mission-alpha", [...sixWorkers, revision, unknown]);
    const map2 = assignMissionCharacters("mission-alpha", [...sixWorkers, revision, unknown]);

    const ids = sixWorkers.map((w) => map1.get(w.role!)?.profile?.id);
    expect(new Set(ids).size).toBe(6);

    // Stable across calls
    for (const w of sixWorkers) {
      expect(map1.get(w.role!)?.column).toBe(map2.get(w.role!)?.column);
      expect(map1.get(w.role!)?.profile?.id).toBe(map2.get(w.role!)?.profile?.id);
    }

    // Revision keeps character of worker it revises
    expect(baseRoleName("w-2-r2")).toBe("w-2");
    expect(map1.get("w-2-r2")?.profile?.id).toBe(map1.get("w-2")?.profile?.id);
    expect(map1.get("w-2-r2")?.column).toBe(map1.get("w-2")?.column);

    // Unknown harness uses neutral initial
    const unknownChar = map1.get("mystery");
    expect(unknownChar?.sheetUrl).toBeNull();
    expect(unknownChar?.profile).toBeNull();
    expect(unknownChar?.initial).toBe("M");

    // Lead uses lead sheet
    const withLead = assignMissionCharacters("mission-alpha", sixWorkers, {
      running: true,
      harness: "claude",
      model: "claude-opus-5-6",
      started_at: "2026-12-27T07:00:00Z",
      output: [],
    });
    expect(withLead.get("lead")?.harness).toBe("lead");
    expect(withLead.get("lead")?.profile).not.toBeNull();
  });

  it("maps worker states to the right poses", () => {
    expect(poseForState("running")).toBe("working");
    expect(poseForState("passed")).toBe("done");
    expect(poseForState("approved")).toBe("done");
    expect(poseForState("failed")).toBe("failed");
    expect(poseForState("reaped")).toBe("failed");
    expect(poseForState("blocked")).toBe("failed");
    expect(poseForState("open")).toBe("idle");
    expect(poseForState("done")).toBe("idle");
    expect(poseForState("done", { approved: true })).toBe("done");
    expect(poseForState("done", { verdict: "BLOCKED" })).toBe("failed");
  });

  it("parses /api/worker payload cleanly and formats null cost as 'not reported'", () => {
    const parsed = parseWorkerDetail(makeWorkerDetailFixture({ cost_usd: null }));
    expect(parsed.cost_usd).toBeNull();
    expect(formatCost(null)).toBe("not reported");
    expect(formatCost(0)).toBe("$0.00");
    expect(formatCost(0.42)).toBe("$0.42");
  });
});

describe("worker view interactions and polling", () => {
  it("opens from Timeline, Board, Agents (in place), Codebase, right rail, and Activity feed; keeps worker button beside expand button", async () => {
    const user = userEvent.setup();
    const client = createMockClient({
      getWatch: vi.fn(async () =>
        makeMissionFixture({
          tasks: [
            makeReviewTaskFixture(),
            makeRunningTaskFixture({
              branch_status: {
                branch: "fix-token-race/scout-1",
                target_branch: "main",
                head_sha: "fedcba0987654321",
                ahead_commits: 1,
                merged: false,
                dirty: false,
                changed_files: 1,
              },
            }),
          ],
        }),
      ),
    });

    render(<App initialToken="tok" clientOverride={client} />);

    // Timeline: worker button is beside expand button (never nested)
    const timelineWorkerBtn = await screen.findByRole("button", { name: /open worker coder-1/i });
    expect(timelineWorkerBtn.closest("button")).toBe(timelineWorkerBtn);
    expect(timelineWorkerBtn.parentElement?.querySelector(".timeline-row-main")).not.toBeNull();
    await user.click(timelineWorkerBtn);
    expect(await screen.findByTestId("worker-view")).toBeInTheDocument();
    expect(document.activeElement).toBe(screen.getByRole("heading", { name: /^coder-1$/i }));
    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByTestId("worker-view")).not.toBeInTheDocument());
    await waitFor(() => expect(document.activeElement).toBe(timelineWorkerBtn));

    // Board: worker button is beside expand button (never nested)
    await user.click(screen.getByRole("button", { name: /^board$/i }));
    const boardWorkerBtn = screen.getByRole("button", { name: /open worker scout-1/i });
    expect(boardWorkerBtn.parentElement?.querySelector(".board-card")).not.toBeNull();
    await user.click(boardWorkerBtn);
    expect(await screen.findByTestId("worker-view")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /^close$/i }));
    await waitFor(() => expect(document.activeElement).toBe(boardWorkerBtn));

    // Activity feed opens worker view
    await user.click(screen.getByRole("button", { name: /^lead$/i }));
    expect(await screen.findByTestId("worker-view")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /^close$/i }));

    // Agents "Log" opens worker view IN PLACE (stays on Agents)
    await user.click(screen.getByRole("button", { name: /^agents/i }));
    expect(screen.getByRole("heading", { name: /^agents$/i })).toBeInTheDocument();
    const logBtns = screen.getAllByRole("button", { name: /^log$/i });
    await user.click(logBtns[0]!);
    expect(await screen.findByTestId("worker-view")).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: /^agents$/i })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /^close$/i }));

    // Codebase worker name opens worker view in place
    await user.click(screen.getByRole("button", { name: /^codebase/i }));
    await user.click(screen.getByRole("button", { name: /^coder-1$/i }));
    expect(await screen.findByTestId("worker-view")).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: /worker branches and diffs/i })).toBeInTheDocument();
  });

  it("opens full-height page on phone with sticky Back bar, pushes history without token, and closes on Back", async () => {
    const restore = mockMatchMedia(390);
    const user = userEvent.setup();
    const pushStateSpy = vi.spyOn(window.history, "pushState");
    try {
      const client = createMockClient();
      render(<App initialToken="secret-tok-123" clientOverride={client} />);

      const workerBtn = await screen.findByRole("button", { name: /open worker scout-1/i });
      await user.click(workerBtn);

      const view = await screen.findByTestId("worker-view");
      expect(view.className).toContain("worker-view-phone");
      expect(within(view).getByRole("button", { name: /^back$/i })).toBeInTheDocument();
      expect(pushStateSpy).toHaveBeenCalled();
      const pushedUrl = String(pushStateSpy.mock.calls.at(-1)?.[2] ?? "");
      expect(pushedUrl).not.toContain("secret-tok-123");
      expect(pushedUrl).not.toContain("#");

      // Browser Back (popstate) closes the worker view and returns focus
      act(() => {
        window.dispatchEvent(new PopStateEvent("popstate", { state: null }));
      });
      await waitFor(() => expect(screen.queryByTestId("worker-view")).not.toBeInTheDocument());
    } finally {
      pushStateSpy.mockRestore();
      restore();
    }
  });

  it("polls /api/worker for the shown rail worker and open inspector, stops on terminal state, and keeps open step disclosures across polls", async () => {
    vi.useFakeTimers();
    try {
      let scoutCalls = 0;
      const getWorker = vi.fn(async (params: { readonly mission: string; readonly role: string }) => {
        if (params.role === "coder-1") {
          return makeWorkerDetailFixture({
            mission: params.mission,
            role: "coder-1",
            launch: "launch-001",
            running: false,
            state: "done",
            lane: "review",
            ended_at: "2026-12-27T07:50:10Z",
          });
        }
        scoutCalls += 1;
        return makeWorkerDetailFixture({
          mission: params.mission,
          role: params.role,
          launch: "launch-002",
          running: scoutCalls === 1,
          state: scoutCalls === 1 ? "running" : "done",
          ended_at: scoutCalls === 1 ? null : "2026-12-27T07:56:00Z",
          cost_usd: null,
        });
      });

      const client = createMockClient({
        getSetup: vi.fn(async () => makeSetupFixture({ interval: 1 })),
        getWorker,
      });

      render(<App initialToken="tok" clientOverride={client} />);
      await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
      });

      // Right rail polls its shown worker (coder-1) once and stops on terminal state "done"
      expect(getWorker).toHaveBeenCalledTimes(1);
      expect(getWorker).toHaveBeenLastCalledWith(
        { mission: "web-fix-token-race-1a2b3c4d", role: "coder-1" },
        expect.any(AbortSignal),
      );

      // Open worker view for scout-1 -> first read starts (running: true)
      fireEvent.click(screen.getByRole("button", { name: /open worker scout-1/i }));
      await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
      });
      expect(scoutCalls).toBe(1);

      const view = screen.getByTestId("worker-view");
      expect(within(view).getByText("not reported")).toBeInTheDocument();

      // Open step disclosure before next poll
      const detailsEl = view.querySelector("details.worker-step-detail") as HTMLDetailsElement;
      expect(detailsEl).not.toBeNull();
      detailsEl.open = true;
      fireEvent(detailsEl, new Event("toggle"));

      // Second read returns running: false, state: "done" (terminal read)
      await act(async () => {
        vi.advanceTimersByTime(1100);
        await Promise.resolve();
        await Promise.resolve();
      });
      expect(scoutCalls).toBe(2);
      expect(detailsEl.open).toBe(true);
      expect(within(view).getByText("Ended")).toBeInTheDocument();
      expect(view.querySelector(".worker-now-text")?.textContent).toBe("finished");

      // Further timer advances must NOT poll again
      await act(async () => {
        vi.advanceTimersByTime(5000);
        await Promise.resolve();
      });
      expect(scoutCalls).toBe(2);
    } finally {
      vi.useRealTimers();
    }
  });

  it("ignores late responses when switching workers quickly and handles 400 errors in plain words", async () => {
    const user = userEvent.setup();
    let resolveSlow: ((d: WorkerDetail) => void) | null = null;
    const getWorker = vi.fn(async (params: { readonly mission: string; readonly role: string }) => {
      if (params.role === "coder-1") {
        return new Promise<WorkerDetail>((resolve) => {
          resolveSlow = resolve;
        });
      }
      if (params.role === "scout-1") {
        return makeWorkerDetailFixture({
          mission: params.mission,
          role: "scout-1",
          current: {
            id: "s-new",
            kind: "command",
            label: "fresh-scout-step",
            detail: "",
            status: "running",
            duration_s: 1,
          },
          steps: [],
        });
      }
      throw new ApiError("Worker does not exist", 400);
    });

    const client = createMockClient({ getWorker });
    render(<App initialToken="tok" clientOverride={client} />);

    // Open slow coder-1, then immediately switch to scout-1
    await user.click(await screen.findByRole("button", { name: /open worker coder-1/i }));
    await user.click(screen.getByRole("button", { name: /open worker scout-1/i }));

    expect(await screen.findByText("fresh-scout-step")).toBeInTheDocument();

    // Late response for coder-1 must be ignored
    await act(async () => {
      resolveSlow?.(
        makeWorkerDetailFixture({
          role: "coder-1",
          current: {
            id: "stale",
            kind: "command",
            label: "STALE-CODER-STEP",
            detail: "",
            status: "running",
            duration_s: 1,
          },
          steps: [],
        }),
      );
      await Promise.resolve();
    });
    expect(screen.getByText("fresh-scout-step")).toBeInTheDocument();
    expect(screen.queryByText("STALE-CODER-STEP")).not.toBeInTheDocument();

    // Clicking unknown worker in activity feed surfaces 400 error in plain words
    await user.click(screen.getByRole("button", { name: /^lead$/i }));
    expect(await screen.findByText("Worker does not exist")).toBeInTheDocument();
  });
});

describe("audit fixes", () => {
  it("shows all workers in rail picker without a lead and with more than 4 workers (#3)", async () => {
    const sixWorkers = Array.from({ length: 6 }, (_, i) =>
      makeRunningTaskFixture({ id: `w-${i + 1}`, role: `w-${i + 1}`, work_began_s: i * 5 }),
    );
    const client = createMockClient({
      getWatch: vi.fn(async () =>
        makeMissionFixture({
          lead: null,
          tasks: sixWorkers,
          workers: sixWorkers.map((w) => ({
            name: w.role!,
            role_kind: "worker",
            state: "running",
            animating: true,
            model: w.model,
            elapsed: "1m",
            tokens: "1k",
            began: 0,
            ended: 0,
            harness: "claude",
            branch: "",
            verdict: "",
            summary: "",
          })),
        }),
      ),
    });

    render(<App initialToken="tok" clientOverride={client} />);
    const picker = await screen.findByRole("group", { name: /^workers$/i });
    for (let i = 1; i <= 6; i += 1) {
      expect(within(picker).getByRole("button", { name: `w-${i}` })).toBeInTheDocument();
    }
  });

  it("marks watch stale after deadline timeout, shows Last updated, and disables Finish (#4)", async () => {
    vi.useFakeTimers();
    try {
      let calls = 0;
      const getWatch = vi.fn((_params: unknown, signal?: AbortSignal) => {
        calls += 1;
        if (calls === 1) {
          return Promise.resolve(makeMissionFixture());
        }
        return new Promise<WatchSnapshot>((_resolve, reject) => {
          signal?.addEventListener("abort", () => {
            reject(new DOMException("Aborted", "AbortError"));
          });
        });
      });

      const client = createMockClient({
        getSetup: vi.fn(async () => makeSetupFixture({ interval: 1 })),
        getWatch,
      });

      render(<App initialToken="tok" clientOverride={client} watchTimeoutMs={200} />);
      await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
      });

      expect(screen.getByText(/last updated/i)).toBeInTheDocument();
      expect(screen.getByRole("button", { name: /finish mission/i })).toBeEnabled();

      // Advance past interval + deadline timeout
      await act(async () => {
        vi.advanceTimersByTime(1300);
        await Promise.resolve();
        await Promise.resolve();
      });

      expect(screen.getByText(/^stale$/i)).toBeInTheDocument();
      expect(screen.getByRole("button", { name: /finish mission/i })).toBeDisabled();
    } finally {
      vi.useRealTimers();
    }
  });

  it("shows loading and retry for newly selected mission instead of stale previous mission (#5)", async () => {
    const user = userEvent.setup();
    let rejectSecond: ((err: Error) => void) | null = null;
    const getWatch = vi.fn((params: { readonly mission?: string }) => {
      if (params.mission === "web-prior-audit-9f8e7d6c") {
        return new Promise<WatchSnapshot>((_resolve, reject) => {
          rejectSecond = reject;
        });
      }
      return Promise.resolve(makeMissionFixture());
    });

    const client = createMockClient({ getWatch });
    render(<App initialToken="tok" clientOverride={client} />);

    expect(
      await screen.findByRole("heading", { name: /fix token race in session store/i }),
    ).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /prior audit/i }));
    expect(
      screen.queryByRole("heading", { name: /fix token race in session store/i }),
    ).not.toBeInTheDocument();
    expect(screen.getByText(/loading mission web-prior-audit-9f8e7d6c/i)).toBeInTheDocument();

    act(() => {
      rejectSecond?.(new Error("Server error"));
    });
    expect(
      await screen.findByRole("heading", { name: /could not load mission web-prior-audit-9f8e7d6c/i }),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /retry connection/i })).toBeInTheDocument();
  });

  it("falls back to selectable read-only field when clipboard API is unavailable (#12) and clears sidebar duplicates (#24)", async () => {
    const user = userEvent.setup();
    const originalClipboard = navigator.clipboard;
    Object.defineProperty(navigator, "clipboard", { value: undefined, configurable: true });
    try {
      const client = createMockClient();
      render(<App initialToken="tok-abc" clientOverride={client} />);

      await screen.findByRole("heading", { name: /fix token race in session store/i });

      // #24: no duplicate "Current mission" button in sidebar; active mission marked with status text
      const missionsNav = screen.getByRole("navigation", { name: /missions/i });
      expect(within(missionsNav).queryByRole("button", { name: /current mission/i })).not.toBeInTheDocument();
      expect(within(missionsNav).getByText("active")).toBeInTheDocument();

      // #12: fallback input appears with full link
      const copyBtns = screen.getAllByRole("button", { name: /copy private session link/i });
      await user.click(copyBtns[0]!);
      const linkInput = await screen.findByLabelText(/private session link/i) as HTMLInputElement;
      expect(linkInput.readOnly).toBe(true);
      expect(linkInput.value).toContain("#tok-abc");
    } finally {
      Object.defineProperty(navigator, "clipboard", { value: originalClipboard, configurable: true });
    }
  });

  it("hides metrics strip off Tasks (#17), hides search on Gates and filters Agents/Codebase (#16), turns Activity gates pill into button without G1-G4 rows (#18)", async () => {
    const user = userEvent.setup();
    const client = createMockClient();
    render(<App initialToken="tok" clientOverride={client} />);

    expect(await screen.findByRole("region", { name: /mission metrics/i })).toBeInTheDocument();

    // Activity has no G1..G4 rows; gates pill navigates to Gates
    const activity = screen.getByRole("heading", { name: /^activity$/i }).closest("section")!;
    expect(within(activity).queryByText("Liveness")).not.toBeInTheDocument();

    // Filter Agents with search
    await user.click(screen.getByRole("button", { name: /^agents/i }));
    expect(screen.queryByRole("region", { name: /mission metrics/i })).not.toBeInTheDocument();
    const search = screen.getByPlaceholderText(/search tasks, roles/i);
    await user.type(search, "nonexistent-xyz");
    expect(screen.getByText(/no agents match your search/i)).toBeInTheDocument();

    // Filter Codebase with search
    await user.click(screen.getByRole("button", { name: /^codebase/i }));
    expect(screen.getByText(/no branches match your search/i)).toBeInTheDocument();

    // Search hidden on Gates
    await user.click(screen.getByRole("button", { name: /^gates/i }));
    expect(screen.queryByPlaceholderText(/search tasks, roles/i)).not.toBeInTheDocument();

    // Return to Tasks and use Activity gates pill button to jump to Gates
    await user.click(screen.getByRole("button", { name: /^tasks/i }));
    await user.click(screen.getByRole("button", { name: /0\/4 gates/i }));
    expect(screen.getByRole("heading", { name: /finish gates/i })).toBeInTheDocument();
  });

  it("labels time column with work/wait (#15), includes verdict & state in row aria-label (#14), disables empty diff and labels approved 0-ahead as merged (#19)", async () => {
    const mergedTask = makeReviewTaskFixture({
      approved: true,
      branch_status: {
        branch: "fix/a",
        target_branch: "main",
        head_sha: "abcdef1234567890",
        ahead_commits: 0,
        merged: false,
        dirty: false,
        changed_files: 0,
      },
    });
    expect(getBranchStatusLabel(mergedTask)).toBe("merged");
    expect(getDiffDisabledReason(mergedTask)).toBe("Already merged");

    const client = createMockClient({
      getWatch: vi.fn(async () =>
        makeMissionFixture({ tasks: [mergedTask, makeRunningTaskFixture()] }),
      ),
    });
    render(<App initialToken="tok" clientOverride={client} />);

    const row = await screen.findByRole("button", { name: /fix token race in session store/i });
    const label = row.getAttribute("aria-label") ?? "";
    expect(label).toContain("done");
    expect(label).toContain("PASS");
    expect(within(row).getByText(/wait$/i)).toBeInTheDocument();
  });

  it("keeps ExpandableText expanded when text changes with same resetKey (#21) and caches Intl.DateTimeFormat (#22)", async () => {
    const user = userEvent.setup();
    const { rerender } = render(
      <ExpandableText
        text={"A".repeat(120)}
        lines={2}
        resetKey="same-key"
      />,
    );
    await user.click(screen.getByRole("button", { name: /show more/i }));
    expect(screen.getByRole("button", { name: /show less/i })).toBeInTheDocument();

    rerender(
      <ExpandableText
        text={"B".repeat(120)}
        lines={2}
        resetKey="same-key"
      />,
    );
    expect(screen.getByRole("button", { name: /show less/i })).toBeInTheDocument();

    rerender(
      <ExpandableText
        text={"B".repeat(120)}
        lines={2}
        resetKey="other-key"
      />,
    );
    expect(screen.getByRole("button", { name: /show more/i })).toBeInTheDocument();

    // Formatter caching (#22)
    const spy = vi.spyOn(Intl, "DateTimeFormat");
    const first = formatLocalTime("2026-12-27T01:18:43Z", new Date("2026-12-27T10:00:00Z"), "UTC");
    const countAfterFirst = spy.mock.calls.length;
    const second = formatLocalTime("2026-12-27T02:19:44Z", new Date("2026-12-27T10:00:00Z"), "UTC");
    expect(spy.mock.calls.length).toBe(countAfterFirst);
    expect(first?.text).not.toBe(second?.text);
    spy.mockRestore();
  });

  it("keeps mobile menu inert handling correct with Close button and background inert (#7)", async () => {
    const restore = mockMatchMedia(390);
    const user = userEvent.setup();
    try {
      const client = createMockClient();
      render(<App initialToken="tok" clientOverride={client} />);

      const menuBtn = await screen.findByRole("button", { name: /^menu$/i });
      const mainWrap = document.querySelector(".workspace-main")!;
      expect(mainWrap).not.toHaveAttribute("inert");

      await user.click(menuBtn);
      expect(mainWrap).toHaveAttribute("inert");
      expect(document.body.style.overflow).toBe("hidden");

      await user.click(screen.getByRole("button", { name: /^close$/i }));
      expect(mainWrap).not.toHaveAttribute("inert");
      expect(document.body.style.overflow).not.toBe("hidden");
      expect(document.activeElement).toBe(menuBtn);
    } finally {
      restore();
    }
  });

  it("satisfies CSS audit checks (#1, #8, #9, #10, #13, #20, #23) and reduced-motion bob rule", () => {
    const css = fs.readFileSync(path.resolve(__dirname, "../styles/layout.css"), "utf8");
    expect(css).toMatch(/input::placeholder,\s*textarea::placeholder\s*\{[^}]*opacity:\s*1/);
    expect(css).toMatch(/\.banner\s*\{[^}]*flex-wrap:\s*wrap/);
    expect(css).toMatch(/min-height:\s*44px/);
    expect(css).toMatch(/\.board-grid\s+\.inline-review-grid\s*\{[^}]*minmax\(0,\s*1fr\)/);
    expect(css).toMatch(/::selection\s*\{/);
    expect(css).toMatch(/caret-color:\s*var\(--lime\)/);
    expect(css).toMatch(/scrollbar-color:/);
    expect(css).toMatch(/\.data-table-stackable/);
    expect(css).toMatch(/\.row-duration-col\s*\{[^}]*grid-row:\s*1/);
    expect(css).toMatch(/prefers-reduced-motion:\s*reduce[\s\S]*\.character-working\s*\{[^}]*animation:\s*none/);
  });
});
