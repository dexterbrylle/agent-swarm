import fs from "node:fs";
import path from "node:path";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { App } from "../App";
import { parseWatchSnapshot, type ApiClient } from "../api";
import { assignMissionCharacters, poseForState } from "../characters";
import type { TaskRow, WatchSnapshot, WorkerStep } from "../types";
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

describe("view-fix browser check items (A–D)", () => {
  it("A: right rail shows last 5 steps from /api/worker, keeps raw log behind a closed disclosure, and has an Open worker button", async () => {
    const user = userEvent.setup();
    const steps: WorkerStep[] = Array.from({ length: 7 }, (_, idx) => ({
      id: `step-${idx + 1}`,
      kind: "command",
      label: `Running step ${idx + 1}`,
      detail: `detail ${idx + 1}`,
      status: "ok",
      duration_s: idx + 1,
    }));
    const getWorker = vi.fn(async (params: { readonly mission: string; readonly role: string }) =>
      makeWorkerDetailFixture({
        mission: params.mission,
        role: params.role,
        launch: "launch-001",
        running: false,
        state: "done",
        steps,
        ended_at: "2026-12-27T07:50:10Z",
      }),
    );
    const client = createMockClient({ getWorker });
    render(<App initialToken="tok" clientOverride={client} />);

    const railHeading = await screen.findByRole("heading", { name: /coder-1/i });
    const rail = railHeading.closest("section")!;
    expect(await within(rail).findByText("Running step 7")).toBeInTheDocument();
    expect(within(rail).getByText("Running step 3")).toBeInTheDocument();
    expect(within(rail).queryByText("Running step 1")).not.toBeInTheDocument();
    expect(within(rail).queryByText("Running step 2")).not.toBeInTheDocument();

    const disclosure = rail.querySelector("details.worker-log-disclosure") as HTMLDetailsElement;
    expect(disclosure).not.toBeNull();
    expect(disclosure.open).toBe(false);
    expect(disclosure.querySelector("summary")?.textContent).toBe("Raw log");

    const openBtn = within(rail).getByRole("button", { name: /^open worker$/i });
    await user.click(openBtn);
    expect(await screen.findByTestId("worker-view")).toBeInTheDocument();
    expect(getWorker).toHaveBeenCalledWith(
      { mission: "web-fix-token-race-1a2b3c4d", role: "coder-1" },
      expect.any(AbortSignal),
    );
  });

  it("B: ISSUES verdict uses idle pose and idle line even after approval; only PASS uses done", async () => {
    expect(poseForState("done", { verdict: "ISSUES" })).toBe("idle");
    expect(poseForState("done", { verdict: "ISSUES", approved: true })).toBe("idle");
    expect(poseForState("approved", { verdict: "ISSUES", approved: true })).toBe("idle");
    expect(poseForState("passed", { verdict: "ISSUES" })).toBe("idle");
    expect(poseForState("issues")).toBe("idle");
    expect(poseForState("done", { verdict: "PASS" })).toBe("done");
    expect(poseForState("done", { verdict: "PASS", approved: true })).toBe("done");
    expect(poseForState("approved", { approved: true })).toBe("done");

    const issuesTask = makeReviewTaskFixture({
      approved: true,
      lane: "done",
      state: "done",
      verdict: "ISSUES",
    });
    const mission = makeMissionFixture({
      tasks: [issuesTask],
      workers: [
        {
          ...makeMissionFixture().workers[0]!,
          state: "done",
          verdict: "ISSUES",
        },
      ],
    });
    const chars = assignMissionCharacters(mission.mission_id, mission.tasks, null);
    const assigned = chars.get("coder-1")!;
    expect(assigned.profile).not.toBeNull();

    const client = createMockClient({
      getWatch: vi.fn(async () => mission),
      getWorker: vi.fn(async (params: { readonly mission: string; readonly role: string }) =>
        makeWorkerDetailFixture({
          mission: params.mission,
          role: params.role,
          launch: "launch-001",
          running: false,
          state: "done",
          lane: "done",
          ended_at: "2026-12-27T07:50:10Z",
        }),
      ),
    });
    const user = userEvent.setup();
    render(<App initialToken="tok" clientOverride={client} />);

    await user.click(await screen.findByRole("button", { name: /open worker coder-1/i }));
    const view = await screen.findByTestId("worker-view");
    expect(within(view).getByText(assigned.profile!.lines.idle)).toBeInTheDocument();
    expect(within(view).queryByText(assigned.profile!.lines.done)).not.toBeInTheDocument();
  });

  it("C: displays readable final report step label and detail verbatim without raw JSON", async () => {
    const user = userEvent.setup();
    const client = createMockClient({
      getWorker: vi.fn(async (params: { readonly mission: string; readonly role: string }) =>
        makeWorkerDetailFixture({
          mission: params.mission,
          role: params.role,
          launch: "launch-001",
          running: false,
          state: "done",
          ended_at: "2026-12-27T07:50:10Z",
          steps: [
            {
              id: "step-final",
              kind: "message",
              label: "Final report: PASS",
              detail: "Fixed the race condition and added regression tests.",
              status: "ok",
              duration_s: null,
            },
          ],
        }),
      ),
    });

    render(<App initialToken="tok" clientOverride={client} />);
    await user.click(await screen.findByRole("button", { name: /open worker coder-1/i }));
    const view = await screen.findByTestId("worker-view");
    expect(within(view).getByText("Final report: PASS")).toBeInTheDocument();
    expect(
      within(view).getByText("Fixed the race condition and added regression tests."),
    ).toBeInTheDocument();
    expect(view.textContent).not.toContain('{"role"');
  });

  it("D & #12: orders characters by first_began_s (falling back to work_began_s) so respawns do not shift characters", () => {
    const wireFixture = makeMissionFixture({
      tasks: [
        makeReviewTaskFixture({ first_began_s: 10, work_began_s: 900 }),
        makeRunningTaskFixture({ first_began_s: 20, work_began_s: 500 }),
      ],
    });
    const parsed = parseWatchSnapshot({
      ...wireFixture,
      gates: wireFixture.gates.map((g) => [g.id, g.status]),
    });
    expect(parsed.kind).toBe("mission");
    if (parsed.kind === "mission") {
      expect(parsed.tasks[0]?.first_began_s).toBe(10);
    }

    const beforeRespawn: TaskRow[] = [
      makeRunningTaskFixture({ id: "w-a", role: "w-a", harness: "claude", first_began_s: 10, work_began_s: 10 }),
      makeRunningTaskFixture({ id: "w-b", role: "w-b", harness: "claude", first_began_s: 20, work_began_s: 20 }),
      makeRunningTaskFixture({ id: "w-c", role: "w-c", harness: "claude", first_began_s: 30, work_began_s: 30 }),
    ];
    // w-a respawned later so work_began_s jumped past w-c, but first_began_s stayed 10
    const afterRespawn: TaskRow[] = [
      makeRunningTaskFixture({ id: "w-a", role: "w-a", harness: "claude", first_began_s: 10, work_began_s: 999 }),
      makeRunningTaskFixture({ id: "w-b", role: "w-b", harness: "claude", first_began_s: 20, work_began_s: 20 }),
      makeRunningTaskFixture({ id: "w-c", role: "w-c", harness: "claude", first_began_s: 30, work_began_s: 30 }),
    ];
    const mapBefore = assignMissionCharacters("m-1", beforeRespawn);
    const mapAfter = assignMissionCharacters("m-1", afterRespawn);
    for (const role of ["w-a", "w-b", "w-c"]) {
      expect(mapAfter.get(role)?.profile?.id).toBe(mapBefore.get(role)?.profile?.id);
    }

    // Fallback to work_began_s when first_began_s is missing
    const fallbackTasks: TaskRow[] = [
      makeRunningTaskFixture({ id: "x-late", role: "x-late", harness: "codex", work_began_s: 50 }),
      makeRunningTaskFixture({ id: "x-early", role: "x-early", harness: "codex", work_began_s: 5 }),
    ];
    const fallbackMap = assignMissionCharacters("m-1", fallbackTasks);
    expect(fallbackMap.get("x-early")?.profile?.id).not.toBe(fallbackMap.get("x-late")?.profile?.id);
    const orderedFirst = assignMissionCharacters("m-1", [
      makeRunningTaskFixture({ id: "x-early", role: "x-early", harness: "codex", first_began_s: 5, work_began_s: 5 }),
      makeRunningTaskFixture({ id: "x-late", role: "x-late", harness: "codex", first_began_s: 50, work_began_s: 50 }),
    ]);
    expect(fallbackMap.get("x-early")?.profile?.id).toBe(orderedFirst.get("x-early")?.profile?.id);
  });
});

describe("view-fix review findings", () => {
  it("#1: keeps polling while state is 'needs collect', updates to 'failed', and restarts poll on respawn launch change", async () => {
    vi.useFakeTimers();
    try {
      let scoutPhase: "collect" | "failed" | "respawned" = "collect";
      let watchSnapshot: WatchSnapshot = makeMissionFixture({
        selected: "scout-1",
        tasks: [
          makeRunningTaskFixture({
            id: "scout-1",
            role: "scout-1",
            launch: "launch-002",
            lane: "review",
            state: "needs collect",
          }),
        ],
        workers: [
          {
            ...makeMissionFixture().workers[1]!,
            state: "needs collect",
            animating: false,
          },
        ],
      });

      const getWatch = vi.fn(async () => watchSnapshot);
      const getWorker = vi.fn(async (params: { readonly mission: string; readonly role: string }) => {
        if (scoutPhase === "collect") {
          return makeWorkerDetailFixture({
            mission: params.mission,
            role: params.role,
            launch: "launch-002",
            running: false,
            state: "needs collect",
            lane: "review",
            ended_at: null,
          });
        }
        if (scoutPhase === "failed") {
          return makeWorkerDetailFixture({
            mission: params.mission,
            role: params.role,
            launch: "launch-002",
            running: false,
            state: "failed",
            lane: "review",
            ended_at: "2026-12-27T07:56:00Z",
          });
        }
        return makeWorkerDetailFixture({
          mission: params.mission,
          role: params.role,
          launch: "launch-003",
          running: true,
          state: "running",
          lane: "in_progress",
          ended_at: null,
          current: {
            id: "respawn-step",
            kind: "command",
            label: "Running fresh launch",
            detail: "",
            status: "running",
            duration_s: 1,
          },
          steps: [],
        });
      });

      const client = createMockClient({
        getSetup: vi.fn(async () => makeSetupFixture({ interval: 1 })),
        getWatch,
        getWorker,
      });

      render(<App initialToken="tok" clientOverride={client} />);
      await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
      });

      fireEvent.click(screen.getByRole("button", { name: /open worker scout-1/i }));
      await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
      });

      const view = screen.getByTestId("worker-view");
      // Must NOT show "Ended" for non-terminal "needs collect"
      expect(within(view).queryByText("Ended")).not.toBeInTheDocument();
      expect(within(view).getByText("Now")).toBeInTheDocument();

      // Next poll transitions to terminal "failed"
      scoutPhase = "failed";
      await act(async () => {
        vi.advanceTimersByTime(1100);
        await Promise.resolve();
        await Promise.resolve();
      });
      expect(within(view).getByText("Ended")).toBeInTheDocument();
      expect(view.querySelector(".worker-now-text")?.textContent).toBe("failed");

      const callsAfterFailed = getWorker.mock.calls.length;

      // Same role respawned with a new launch -> watch poll restarts /api/worker
      scoutPhase = "respawned";
      watchSnapshot = makeMissionFixture({
        selected: "scout-1",
        tasks: [
          makeRunningTaskFixture({
            id: "scout-1",
            role: "scout-1",
            launch: "launch-003",
            lane: "in_progress",
            state: "running",
          }),
        ],
        workers: [
          {
            ...makeMissionFixture().workers[1]!,
            state: "running",
            animating: true,
          },
        ],
      });

      await act(async () => {
        vi.advanceTimersByTime(1100);
        await Promise.resolve();
        await Promise.resolve();
      });

      expect(getWorker.mock.calls.length).toBeGreaterThan(callsAfterFailed);
      expect(within(view).getByText("Running fresh launch")).toBeInTheDocument();
      expect(within(view).queryByText("Ended")).not.toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });

  it("#3: treats a registry worker named 'lead' as a worker (not Autonomous lead) even when an autonomous lead is running", async () => {
    const user = userEvent.setup();
    const reap = vi.fn(async () => ({ ok: true as const }));
    const leadWorkerTask = makeRunningTaskFixture({
      id: "lead",
      role: "lead",
      title: "Worker named lead",
      launch: "launch-lead-worker",
      claims: [
        {
          id: "c-lead-worker",
          summary: "Lead worker claim",
          verdict: "VERIFIED",
          replay: "pending",
          command: "pytest -q",
        },
      ],
      summary: "Summary from worker named lead",
    });

    const client = createMockClient({
      reap,
      getWatch: vi.fn(async () =>
        makeMissionFixture({
          selected: "lead",
          tasks: [leadWorkerTask],
          workers: [
            {
              name: "lead",
              role_kind: "worker",
              state: "running",
              animating: true,
              model: "claude-sonnet-5-6",
              elapsed: "1m",
              tokens: "4.2k",
              began: 10,
              ended: 70,
              harness: "claude",
              branch: "",
              verdict: "",
              summary: "Summary from worker named lead",
            },
          ],
          lead: {
            running: true,
            harness: "claude",
            model: "claude-opus-5-6",
            started_at: "2026-12-27T07:00:00Z",
            output: ["autonomous lead line"],
          },
        }),
      ),
      getWorker: vi.fn(async (params: { readonly mission: string; readonly role: string }) =>
        makeWorkerDetailFixture({
          mission: params.mission,
          role: "lead",
          kind: "worker",
          launch: "launch-lead-worker",
          state: "running",
          running: true,
        }),
      ),
    });

    render(<App initialToken="tok" clientOverride={client} />);

    const openBtn = await screen.findByRole("button", { name: /open worker lead/i });
    await user.click(openBtn);
    const view = await screen.findByTestId("worker-view");

    // Must NOT show "Autonomous lead" or the duplicate "Lead (live)" picker button
    expect(within(view).getByRole("heading", { name: /^lead$/i })).toBeInTheDocument();
    expect(within(view).queryByText("Autonomous lead")).not.toBeInTheDocument();
    const picker = within(view).getByRole("group", { name: /^workers$/i });
    expect(within(picker).queryByRole("button", { name: /lead \(live\)/i })).not.toBeInTheDocument();
    expect(within(picker).getByRole("button", { name: /^lead$/i })).toBeInTheDocument();

    // Claims and summary from worker task must appear, and stop button must reap the worker
    expect(within(view).getByText("Lead worker claim")).toBeInTheDocument();
    await user.click(within(view).getByRole("button", { name: /^reap worker$/i }));
    await user.click(within(view).getByRole("button", { name: /^confirm reap$/i }));
    await waitFor(() => {
      expect(reap).toHaveBeenCalledWith({
        mission: "web-fix-token-race-1a2b3c4d",
        role: "lead",
        launch: "launch-lead-worker",
      });
    });
  });

  it("#5: keeps requesting the inspected worker's output when expanding another row", async () => {
    const user = userEvent.setup();
    const getWatch = vi.fn(async (params: { readonly role?: string }) =>
      makeMissionFixture({
        selected: params.role ?? "coder-1",
        output: [`output for ${params.role ?? "coder-1"}`],
      }),
    );

    const client = createMockClient({ getWatch });
    render(<App initialToken="tok" clientOverride={client} />);

    await user.click(await screen.findByRole("button", { name: /open worker coder-1/i }));
    const view = await screen.findByTestId("worker-view");
    const rawDisclosure = view.querySelector("details.worker-log-disclosure") as HTMLDetailsElement;
    rawDisclosure.open = true;
    fireEvent(rawDisclosure, new Event("toggle"));
    expect(await within(view).findByText("output for coder-1")).toBeInTheDocument();

    // Expanding scout-1's row while coder-1 is open must NOT switch /api/watch to scout-1
    await user.click(screen.getByRole("button", { name: /audit middleware headers/i }));
    await waitFor(() => {
      expect(getWatch).toHaveBeenCalled();
    });
    expect(within(view).getByText("output for coder-1")).toBeInTheDocument();
    expect(within(view).queryByText(/loading output for coder-1/i)).not.toBeInTheDocument();
  });

  it("#8: locks both documentElement and body overflow while mobile menu is open", async () => {
    const restore = mockMatchMedia(390);
    const user = userEvent.setup();
    try {
      render(<App initialToken="tok" clientOverride={createMockClient()} />);
      const menuBtn = await screen.findByRole("button", { name: /^menu$/i });
      await user.click(menuBtn);
      expect(document.documentElement.style.overflow).toBe("hidden");
      expect(document.body.style.overflow).toBe("hidden");

      await user.click(screen.getByRole("button", { name: /^close$/i }));
      expect(document.documentElement.style.overflow).not.toBe("hidden");
      expect(document.body.style.overflow).not.toBe("hidden");
    } finally {
      restore();
    }
  });

  it("#9: makes page content behind phone worker view inert, locks html+body scroll, and sets overscroll-behavior: contain", async () => {
    const restore = mockMatchMedia(390);
    const user = userEvent.setup();
    try {
      const css = fs.readFileSync(path.resolve(__dirname, "../styles/layout.css"), "utf8");
      expect(css).toMatch(/\.worker-view-phone\s*\{[^}]*overscroll-behavior:\s*contain/);

      render(<App initialToken="tok" clientOverride={createMockClient()} />);
      await user.click(await screen.findByRole("button", { name: /open worker scout-1/i }));

      const view = await screen.findByTestId("worker-view");
      const mainWrap = document.querySelector(".workspace-main")!;
      const sidebar = document.querySelector("aside.sidebar")!;
      expect(mainWrap).toHaveAttribute("inert");
      expect(sidebar).toHaveAttribute("inert");
      // Phone worker view must NOT be trapped inside the inert workspace-main wrapper
      expect(mainWrap.contains(view)).toBe(false);
      expect(document.documentElement.style.overflow).toBe("hidden");
      expect(document.body.style.overflow).toBe("hidden");

      await user.click(within(view).getByRole("button", { name: /^back$/i }));
      await waitFor(() => expect(screen.queryByTestId("worker-view")).not.toBeInTheDocument());
      expect(mainWrap).not.toHaveAttribute("inert");
      expect(document.documentElement.style.overflow).not.toBe("hidden");
      expect(document.body.style.overflow).not.toBe("hidden");
    } finally {
      restore();
    }
  });

  it("#11: makes desktop cockpit rail sticky with its own scroll and focuses heading with preventScroll", async () => {
    const css = fs.readFileSync(path.resolve(__dirname, "../styles/layout.css"), "utf8");
    expect(css).toMatch(/\.cockpit-rail\s*\{[^}]*position:\s*sticky/);
    expect(css).toMatch(/\.cockpit-rail\s*\{[^}]*overflow-y:\s*auto/);
    expect(css).toMatch(/\.cockpit-rail\s*>\s*\.panel\s*\{[^}]*flex:\s*0\s+0\s+auto/);

    const focusSpy = vi.spyOn(HTMLElement.prototype, "focus");
    const user = userEvent.setup();
    try {
      render(<App initialToken="tok" clientOverride={createMockClient()} />);
      await user.click(await screen.findByRole("button", { name: /open worker coder-1/i }));
      await screen.findByTestId("worker-view");
      const heading = screen.getByRole("heading", { name: /^coder-1$/i });
      const call = focusSpy.mock.calls.find((_args, idx) => focusSpy.mock.instances[idx] === heading);
      expect(call?.[0]).toEqual({ preventScroll: true });
    } finally {
      focusSpy.mockRestore();
    }
  });

  it("#13: phone Back closes diff before worker view, and mission change replaces leftover history state", async () => {
    const restore = mockMatchMedia(390);
    const user = userEvent.setup();
    const replaceStateSpy = vi.spyOn(window.history, "replaceState");
    try {
      render(<App initialToken="secret-tok" clientOverride={createMockClient()} />);
      await user.click(await screen.findByRole("button", { name: /open worker coder-1/i }));
      await screen.findByTestId("worker-view");

      // Open diff drawer over worker view
      await user.click(screen.getByRole("button", { name: /view diff/i }));
      expect(await screen.findByRole("dialog", { name: /diff for coder-1/i })).toBeInTheDocument();

      // First Back closes diff, leaving worker view open underneath
      act(() => {
        window.dispatchEvent(new PopStateEvent("popstate", { state: { aswWorkerView: true } }));
      });
      await waitFor(() =>
        expect(screen.queryByRole("dialog", { name: /diff for coder-1/i })).not.toBeInTheDocument(),
      );
      expect(screen.getByTestId("worker-view")).toBeInTheDocument();

      // Second Back closes worker view
      act(() => {
        window.dispatchEvent(new PopStateEvent("popstate", { state: null }));
      });
      await waitFor(() => expect(screen.queryByTestId("worker-view")).not.toBeInTheDocument());

      // Open worker view again, then switch mission -> replaces leftover history state without token
      await user.click(screen.getByRole("button", { name: /open worker coder-1/i }));
      await screen.findByTestId("worker-view");
      replaceStateSpy.mockClear();

      const priorMissionBtn = screen.getByRole("button", { name: /prior audit/i, hidden: true });
      fireEvent.click(priorMissionBtn);
      await waitFor(() => expect(screen.queryByTestId("worker-view")).not.toBeInTheDocument());
      expect(replaceStateSpy).toHaveBeenCalled();
      const replacedArgs = replaceStateSpy.mock.calls.at(-1);
      expect(replacedArgs?.[0]).toBeNull();
      expect(String(replacedArgs?.[2] ?? "")).not.toContain("secret-tok");
    } finally {
      replaceStateSpy.mockRestore();
      restore();
    }
  });

  it("#15: keeps focus on worker button when a poll changes its lane, and clears focus ref on blur", async () => {
    let snapshot: WatchSnapshot = makeMissionFixture({
      tasks: [makeRunningTaskFixture()],
    });
    const client = createMockClient({
      getWatch: vi.fn(async () => snapshot),
    });

    render(<App initialToken="tok" clientOverride={client} />);
    const workerBtn = await screen.findByRole("button", { name: /open worker scout-1/i });
    workerBtn.focus();
    expect(document.activeElement).toBe(workerBtn);

    // Poll moves scout-1 from in_progress -> review -> focus stays on scout-1's worker button
    snapshot = makeMissionFixture({
      tasks: [
        makeRunningTaskFixture({
          lane: "review",
          state: "done",
          verdict: "PASS",
        }),
      ],
    });
    act(() => {
      document.dispatchEvent(new Event("visibilitychange"));
    });

    await waitFor(() => {
      const movedBtn = screen.getByRole("button", { name: /open worker scout-1/i });
      expect(movedBtn).not.toBe(workerBtn);
      expect(document.activeElement).toBe(movedBtn);
    });

    // Blur (click empty space) -> subsequent lane change must NOT pull focus back
    const currentBtn = screen.getByRole("button", { name: /open worker scout-1/i });
    fireEvent.blur(currentBtn, { relatedTarget: null });
    (document.activeElement as HTMLElement | null)?.blur?.();

    snapshot = makeMissionFixture({
      tasks: [
        makeRunningTaskFixture({
          lane: "done",
          state: "done",
          verdict: "PASS",
          approved: true,
        }),
      ],
    });
    act(() => {
      document.dispatchEvent(new Event("visibilitychange"));
    });

    await waitFor(() => {
      expect(screen.getByRole("button", { name: /open worker scout-1/i })).not.toBe(currentBtn);
    });
    expect(document.activeElement).toBe(document.body);
  });
});
