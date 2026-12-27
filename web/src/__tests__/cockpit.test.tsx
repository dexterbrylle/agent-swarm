import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { App } from "../App";
import { ApiError, type ApiClient } from "../api";
import type { WatchSnapshot } from "../types";
import {
  EMPTY_WATCH,
  WAITING_WATCH,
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

describe("Cockpit screens and interactions", () => {
  it("explains how to open the private link when no token is present", () => {
    render(<App initialToken={null} />);
    expect(screen.getByRole("heading", { name: /open your private session link/i })).toBeInTheDocument();
    expect(screen.getByText(/asw watch --web/i)).toBeInTheDocument();
  });

  it("renders empty, waiting, error, and finished screens cleanly", async () => {
    const emptyClient = createMockClient({ getWatch: vi.fn(async () => EMPTY_WATCH) });
    const { unmount: u1 } = render(<App initialToken="tok" clientOverride={emptyClient} />);
    expect(await screen.findByRole("heading", { name: /start your first swarm/i })).toBeInTheDocument();
    u1();

    const waitClient = createMockClient({ getWatch: vi.fn(async () => WAITING_WATCH) });
    const { unmount: u2 } = render(<App initialToken="tok" clientOverride={waitClient} />);
    expect(await screen.findByRole("heading", { name: /waiting for mission/i })).toBeInTheDocument();
    expect(screen.getByText(/missing-mission/)).toBeInTheDocument();
    u2();

    const errClient = createMockClient({
      getSetup: vi.fn(async () => {
        throw new Error("Connection refused");
      }),
    });
    const { unmount: u3 } = render(<App initialToken="tok" clientOverride={errClient} />);
    expect(await screen.findByRole("heading", { name: /cannot reach dashboard/i })).toBeInTheDocument();
    expect(screen.getByText("Connection refused")).toBeInTheDocument();
    u3();

    const finishedClient = createMockClient({
      getWatch: vi.fn(async () =>
        makeMissionFixture({ mode: "finished", status: "FINISHED", result_ready: true }),
      ),
    });
    const { unmount: u4 } = render(<App initialToken="tok" clientOverride={finishedClient} />);
    expect(await screen.findByText(/mission finished\./i)).toBeInTheDocument();
    u4();
  });

  it("shows 'Some costs not reported' when cost_complete is false", async () => {
    const client = createMockClient();
    render(<App initialToken="tok" clientOverride={client} />);
    expect(await screen.findByText(/some costs not reported/i)).toBeInTheDocument();
  });

  it("preserves open review card, edited command, typed feedback, focus, diff drawer, and log scroll across polls", async () => {
    const user = userEvent.setup();
    let currentSnapshot = makeMissionFixture({
      output: ["l1", "l2", "l3", "l4", "l5"],
    });
    const getWatch = vi.fn(async () => currentSnapshot);
    const client = createMockClient({
      getSetup: vi.fn(async () => makeSetupFixture({ interval: 60 })),
      getWatch,
    });

    render(<App initialToken="tok" clientOverride={client} />);

    // Open review card for coder-1
    const rowButton = await screen.findByRole("button", { name: /fix token race in session store/i });
    await user.click(rowButton);

    const card = await screen.findByTestId("review-card-coder-1");
    expect(within(card).getByText(/run unsandboxed on this computer/i)).toBeInTheDocument();

    // Edit command
    const cmdInput = within(card).getByLabelText(/claim c-auth/i) as HTMLInputElement;
    await user.clear(cmdInput);
    await user.type(cmdInput, "pytest -q -k lock");

    // Open request changes and type feedback
    await user.click(within(card).getByRole("button", { name: /request changes/i }));
    const feedbackBox = within(card).getByPlaceholderText(/explain what needs to change/i) as HTMLTextAreaElement;
    await user.type(feedbackBox, "Also cover timeout cleanup");
    expect(document.activeElement).toBe(feedbackBox);

    // Scroll log container up so stick-to-bottom is false
    const logEl = screen.getByLabelText(/coder-1 output/i) as HTMLPreElement;
    Object.defineProperty(logEl, "scrollHeight", { value: 600, configurable: true });
    Object.defineProperty(logEl, "clientHeight", { value: 200, configurable: true });
    logEl.scrollTop = 42;
    fireEvent.scroll(logEl);

    // Trigger a fresh poll via visibilitychange with updated wait_s and new log lines
    currentSnapshot = makeMissionFixture({
      event_count: 9,
      seconds: 950,
      tasks: [
        makeReviewTaskFixture({ wait_s: 640, wait_ended_s: 950 }),
        ...currentSnapshot.tasks.slice(1),
      ],
      output: ["l1", "l2", "l3", "l4", "l5", "l6: new line"],
    });

    Object.defineProperty(document, "hidden", { value: false, configurable: true });
    act(() => {
      document.dispatchEvent(new Event("visibilitychange"));
    });

    await waitFor(() => {
      expect(logEl.textContent).toContain("l6: new line");
    });

    // Everything survived the poll
    expect(screen.getByTestId("review-card-coder-1")).toBeInTheDocument();
    expect((within(card).getByLabelText(/claim c-auth/i) as HTMLInputElement).value).toBe(
      "pytest -q -k lock",
    );
    expect(
      (within(card).getByPlaceholderText(/explain what needs to change/i) as HTMLTextAreaElement)
        .value,
    ).toBe("Also cover timeout cleanup");
    expect(document.activeElement).toBe(feedbackBox);
    expect(logEl.scrollTop).toBe(42);

    // Open DiffDrawer, trigger another poll, ensure drawer stays open, then Escape closes and restores focus
    const diffBtn = within(card).getByRole("button", { name: /view diff/i });
    await user.click(diffBtn);
    const drawer = await screen.findByRole("dialog", { name: /diff for coder-1/i });
    expect(drawer).toBeInTheDocument();
    expect(await within(drawer).findByText("src/auth.py")).toBeInTheDocument();

    act(() => {
      document.dispatchEvent(new Event("visibilitychange"));
    });
    expect(screen.getByRole("dialog", { name: /diff for coder-1/i })).toBeInTheDocument();

    await user.keyboard("{Escape}");
    expect(screen.queryByRole("dialog", { name: /diff for coder-1/i })).not.toBeInTheDocument();
    expect(document.activeElement).toBe(diffBtn);
  });

  it("blocks Approve when launch, head_sha, or claim command changes while card is open", async () => {
    const user = userEvent.setup();
    let currentSnapshot = makeMissionFixture();
    const client = createMockClient({
      getSetup: vi.fn(async () => makeSetupFixture({ interval: 60 })),
      getWatch: vi.fn(async () => currentSnapshot),
    });

    render(<App initialToken="tok" clientOverride={client} />);

    await user.click(await screen.findByRole("button", { name: /fix token race in session store/i }));
    const card = await screen.findByTestId("review-card-coder-1");
    const approveBtn = within(card).getByRole("button", { name: /^approve$/i });
    expect(approveBtn).toBeEnabled();

    // Backend updates claim command and head_sha on next poll
    currentSnapshot = makeMissionFixture({
      event_count: 10,
      tasks: [
        makeReviewTaskFixture({
          launch: "launch-002",
          branch_status: {
            ...makeReviewTaskFixture().branch_status!,
            head_sha: "9999999999999999",
          },
          claims: [
            {
              ...makeReviewTaskFixture().claims[0]!,
              command: "pytest -q tests/test_new_claim.py",
            },
            makeReviewTaskFixture().claims[1]!,
          ],
        }),
        ...currentSnapshot.tasks.slice(1),
      ],
    });

    act(() => {
      document.dispatchEvent(new Event("visibilitychange"));
    });

    expect(
      await within(card).findByText(/worker updated while this review card was open/i),
    ).toBeInTheDocument();
    expect(within(card).getByRole("button", { name: /^approve$/i })).toBeDisabled();

    // User acknowledges updated details -> baseline refreshes and Approve re-enables
    await user.click(within(card).getByRole("button", { name: /review updated details/i }));
    expect(within(card).getByRole("button", { name: /^approve$/i })).toBeEnabled();
    expect((within(card).getByLabelText(/claim c-auth/i) as HTMLInputElement).value).toBe(
      "pytest -q tests/test_new_claim.py",
    );
  });

  it("surfaces structured approve errors (failed_claims and conflicts) and prevents double-click", async () => {
    const user = userEvent.setup();
    let resolveApprove: ((err: ApiError) => void) | null = null;
    const approveWorker = vi.fn(
      () =>
        new Promise<never>((_resolve, reject) => {
          resolveApprove = reject;
        }),
    );

    const client = createMockClient({ approveWorker });
    render(<App initialToken="tok" clientOverride={client} />);

    await user.click(await screen.findByRole("button", { name: /fix token race in session store/i }));
    const card = await screen.findByTestId("review-card-coder-1");

    const cmdInput = within(card).getByLabelText(/claim c-auth/i);
    await user.clear(cmdInput);
    await user.type(cmdInput, "pytest -q -k race");

    const approveBtn = within(card).getByRole("button", { name: /^approve$/i });
    // Exercise rapid double activation (two clicks before state resolves)
    fireEvent.click(approveBtn);
    fireEvent.click(approveBtn);

    // Shows progress and disables to prevent further clicks
    const busyApproveBtn = within(card).getByRole("button", { name: /approving/i });
    expect(busyApproveBtn).toBeDisabled();
    fireEvent.click(busyApproveBtn);
    expect(approveWorker).toHaveBeenCalledTimes(1);
    expect(approveWorker).toHaveBeenCalledWith({
      mission: "web-fix-token-race-1a2b3c4d",
      role: "coder-1",
      launch: "launch-001",
      head_sha: "abcdef1234567890",
      target_branch: "main",
      claim_commands: { "c-auth": "pytest -q -k race" },
    });

    // Reject with structured 422 + conflicts
    act(() => {
      resolveApprove?.(
        new ApiError("Replay failed and merge conflicted.", 422, {
          failedClaims: [{ id: "c-auth", reason: "Passed on base" }],
          conflicts: ["src/auth.py"],
        }),
      );
    });

    expect(await within(card).findByText("Replay failed and merge conflicted.")).toBeInTheDocument();
    expect(within(card).getByText(/passed on base/i)).toBeInTheDocument();
    expect(within(card).getByText("src/auth.py")).toBeInTheDocument();
  });

  it("asks for in-page confirmation for abort (never window.confirm)", async () => {
    const user = userEvent.setup();
    const confirmSpy = vi.spyOn(window, "confirm");
    const reap = vi.fn(async () => ({ ok: true as const }));
    const client = createMockClient({ reap });

    render(<App initialToken="tok" clientOverride={client} />);

    await user.click(await screen.findByRole("button", { name: /abort mission/i }));
    expect(confirmSpy).not.toHaveBeenCalled();

    const confirmBtn = await screen.findByRole("button", { name: /confirm abort/i });
    await user.click(confirmBtn);

    await waitFor(() => {
      expect(reap).toHaveBeenCalledWith({
        mission: "web-fix-token-race-1a2b3c4d",
        abort: true,
      });
    });
    confirmSpy.mockRestore();
  });

  it("ignores stale responses for a mission that is no longer selected", async () => {
    const user = userEvent.setup();
    let resolveSlow: ((snap: WatchSnapshot) => void) | null = null;
    const getWatch = vi.fn(async (params: { readonly mission?: string }) => {
      if (params.mission === "web-prior-audit-9f8e7d6c") {
        return makeMissionFixture({
          mission_id: "web-prior-audit-9f8e7d6c",
          objective: "Prior security audit",
        });
      }
      if (getWatch.mock.calls.length === 1) {
        return makeMissionFixture({
          mission_id: "web-fix-token-race-1a2b3c4d",
          objective: "Fix token race in session store",
        });
      }
      return new Promise<WatchSnapshot>((resolve) => {
        resolveSlow = resolve;
      });
    });

    const client = createMockClient({ getWatch });
    render(<App initialToken="tok" clientOverride={client} />);

    expect(
      await screen.findByRole("heading", { name: /fix token race in session store/i }),
    ).toBeInTheDocument();

    // Trigger a slow poll for mission 1
    act(() => {
      document.dispatchEvent(new Event("visibilitychange"));
    });

    // Switch to mission 2 before mission 1's slow poll finishes
    await user.click(screen.getByRole("button", { name: /prior audit/i }));
    expect(
      await screen.findByRole("heading", { name: /prior security audit/i }),
    ).toBeInTheDocument();

    // Late resolution of mission 1 must be ignored
    act(() => {
      resolveSlow?.(
        makeMissionFixture({
          mission_id: "web-fix-token-race-1a2b3c4d",
          objective: "Stale mission objective",
        }),
      );
    });

    expect(
      screen.getByRole("heading", { name: /prior security audit/i }),
    ).toBeInTheDocument();
    expect(screen.queryByText("Stale mission objective")).not.toBeInTheDocument();
  });

  it("supports Board view and Sidebar views (Agents, Codebase, Gates)", async () => {
    const user = userEvent.setup();
    const client = createMockClient();
    render(<App initialToken="tok" clientOverride={client} />);

    expect(await screen.findByRole("heading", { name: /where each task waits/i })).toBeInTheDocument();

    // Switch to Board view
    await user.click(screen.getByRole("button", { name: /^board$/i }));
    expect(screen.getByRole("region", { name: /task board/i })).toBeInTheDocument();

    // Switch sidebar views
    await user.click(screen.getByRole("button", { name: /^agents/i }));
    expect(screen.getByRole("heading", { name: /^agents$/i })).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /^codebase/i }));
    expect(screen.getByRole("heading", { name: /worker branches and diffs/i })).toBeInTheDocument();
    expect(screen.getByText("fix-token-race/coder-1")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /^gates/i }));
    expect(screen.getByRole("heading", { name: /finish gates/i })).toBeInTheDocument();
  });

  it("does not overlap polls and slows down when document is hidden", async () => {
    vi.useFakeTimers();
    try {
      let resolvePoll: ((snap: WatchSnapshot) => void) | null = null;
      const getWatch = vi.fn(
        () =>
          new Promise<WatchSnapshot>((resolve) => {
            resolvePoll = resolve;
          }),
      );
      const client = createMockClient({
        getSetup: vi.fn(async () => makeSetupFixture({ interval: 1 })),
        getWatch,
      });

      render(<App initialToken="tok" clientOverride={client} />);
      await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
      });
      expect(getWatch).toHaveBeenCalledTimes(1);

      // Even if visibilitychange fires while poll 1 is in flight, no overlapping poll starts
      act(() => {
        document.dispatchEvent(new Event("visibilitychange"));
      });
      expect(getWatch).toHaveBeenCalledTimes(1);

      // Hide tab before poll 1 resolves so next timer uses slowed interval (>= 8000ms)
      Object.defineProperty(document, "hidden", { value: true, configurable: true });
      await act(async () => {
        resolvePoll?.(makeMissionFixture());
        await Promise.resolve();
      });

      // After 2000ms (> 1000ms normal interval), still no second poll while hidden
      await act(async () => {
        vi.advanceTimersByTime(2000);
        await Promise.resolve();
      });
      expect(getWatch).toHaveBeenCalledTimes(1);

      // After 8000ms total, slowed poll fires
      await act(async () => {
        vi.advanceTimersByTime(6500);
        await Promise.resolve();
      });
      expect(getWatch).toHaveBeenCalledTimes(2);
    } finally {
      Object.defineProperty(document, "hidden", { value: false, configurable: true });
      vi.useRealTimers();
    }
  });

  it("hides mutation controls while a newly selected mission's first poll is pending (finish-previous-mission)", async () => {
    const user = userEvent.setup();
    let resolveSecondMission: ((snap: WatchSnapshot) => void) | null = null;
    const finishMission = vi.fn(async () => ({ ok: true as const, gates: {}, result: {} }));
    const getWatch = vi.fn(async (params: { readonly mission?: string }) => {
      if (params.mission === "web-prior-audit-9f8e7d6c") {
        return new Promise<WatchSnapshot>((resolve) => {
          resolveSecondMission = resolve;
        });
      }
      return makeMissionFixture({ mission_id: "web-fix-token-race-1a2b3c4d" });
    });

    const client = createMockClient({ getWatch, finishMission });
    render(<App initialToken="tok" clientOverride={client} />);

    expect(await screen.findByRole("button", { name: /finish mission/i })).toBeInTheDocument();

    // Select another mission while its first poll is still pending
    await user.click(screen.getByRole("button", { name: /prior audit/i }));

    // Mutation controls must disappear immediately so Finish cannot post the previous mission ID
    expect(screen.queryByRole("button", { name: /finish mission/i })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /abort mission/i })).not.toBeInTheDocument();
    expect(finishMission).not.toHaveBeenCalled();

    // Once the new mission's snapshot arrives, Finish posts the new mission ID
    act(() => {
      resolveSecondMission?.(
        makeMissionFixture({
          mission_id: "web-prior-audit-9f8e7d6c",
          objective: "Prior security audit",
        }),
      );
    });

    const newFinishBtn = await screen.findByRole("button", { name: /finish mission/i });
    await user.click(newFinishBtn);
    await waitFor(() => {
      expect(finishMission).toHaveBeenCalledWith("web-prior-audit-9f8e7d6c");
    });
  });

  it("cancels Reap confirmation on role or launch change and sends captured launch (reap-retarget)", async () => {
    const user = userEvent.setup();
    const reap = vi.fn(async () => ({ ok: true as const }));
    let currentSnapshot = makeMissionFixture({
      selected: "scout-1",
      tasks: [
        makeReviewTaskFixture(),
        makeRunningTaskFixture({ id: "scout-1", role: "scout-1", launch: "launch-002" }),
      ],
      lead: {
        running: false,
        harness: "claude",
        model: "claude-opus-5-6",
        started_at: "10:00:00",
        output: [],
      },
    });
    const client = createMockClient({
      getSetup: vi.fn(async () => makeSetupFixture({ interval: 60 })),
      getWatch: vi.fn(async (params) => ({
        ...currentSnapshot,
        selected: params.role ?? currentSnapshot.selected,
      })),
      reap,
    });

    render(<App initialToken="tok" clientOverride={client} />);

    // Open Reap for running scout-1 (launch-002) in LiveAgentCard
    const liveCard = (await screen.findByRole("heading", { name: /^scout-1$/i })).closest("section")!;
    await user.click(within(liveCard).getByRole("button", { name: /reap worker/i }));
    expect(within(liveCard).getByText(/stop and reap worker "scout-1"/i)).toBeInTheDocument();

    // Switching role to coder-1 must cancel the confirmation instead of retargeting coder-1
    await user.click(within(liveCard).getByRole("button", { name: /^coder-1$/i }));
    expect(within(liveCard).queryByRole("button", { name: /confirm reap/i })).not.toBeInTheDocument();

    // Switch back to scout-1, open Reap, then poll replaces launch-002 with launch-003
    await user.click(within(liveCard).getByRole("button", { name: /^scout-1$/i }));
    await user.click(within(liveCard).getByRole("button", { name: /reap worker/i }));
    expect(within(liveCard).getByRole("button", { name: /confirm reap/i })).toBeInTheDocument();

    currentSnapshot = {
      ...currentSnapshot,
      tasks: [
        makeReviewTaskFixture(),
        makeRunningTaskFixture({ id: "scout-1", role: "scout-1", launch: "launch-003" }),
      ],
    };
    act(() => {
      document.dispatchEvent(new Event("visibilitychange"));
    });

    await waitFor(() => {
      expect(within(liveCard).queryByRole("button", { name: /confirm reap/i })).not.toBeInTheDocument();
    });

    // Opening Reap again on launch-003 and confirming posts exact captured launch
    await user.click(within(liveCard).getByRole("button", { name: /reap worker/i }));
    await user.click(within(liveCard).getByRole("button", { name: /confirm reap/i }));
    await waitFor(() => {
      expect(reap).toHaveBeenCalledWith({
        mission: "web-fix-token-race-1a2b3c4d",
        role: "scout-1",
        launch: "launch-003",
      });
    });
  });

  it("displays and submits multiline replay commands verbatim in a textarea (multiline-replay)", async () => {
    const user = userEvent.setup();
    const multilineCmd = "python -c '\nimport sys\nprint(sys.version_info[0])\n'";
    const approveWorker = vi.fn(async () => ({
      ok: true as const,
      merged_sha: "abc1234",
      verified: ["c-auth"],
      skipped_claims: [],
      resolved: ["coder-1"],
    }));
    const client = createMockClient({
      getWatch: vi.fn(async () =>
        makeMissionFixture({
          tasks: [
            makeReviewTaskFixture({
              claims: [
                {
                  id: "c-auth",
                  summary: "Multiline command claim",
                  verdict: "VERIFIED",
                  replay: "pending",
                  command: multilineCmd,
                },
              ],
            }),
          ],
        }),
      ),
      approveWorker,
    });

    render(<App initialToken="tok" clientOverride={client} />);
    await user.click(await screen.findByRole("button", { name: /fix token race in session store/i }));
    const card = await screen.findByTestId("review-card-coder-1");

    const editor = within(card).getByLabelText(/claim c-auth/i);
    expect(editor.tagName).toBe("TEXTAREA");
    expect((editor as HTMLTextAreaElement).value).toBe(multilineCmd);

    await user.click(within(card).getByRole("button", { name: /^approve$/i }));
    await waitFor(() => {
      expect(approveWorker).toHaveBeenCalledWith(
        expect.objectContaining({
          claim_commands: { "c-auth": multilineCmd },
        }),
      );
    });
  });

  it("blocks Approve on isolated claim eligibility change, isolated head_sha change, and blocks stale feedback on isolated launch change", async () => {
    const user = userEvent.setup();
    const requestChanges = vi.fn(async () => ({ ok: true as const, role: "coder-1-r2" }));
    const approveWorker = vi.fn(async () => ({
      ok: true as const,
      merged_sha: "abc1234",
      verified: ["c-auth", "c-extra"],
      skipped_claims: [],
      resolved: ["coder-1"],
    }));

    let currentSnapshot = makeMissionFixture({
      tasks: [
        makeReviewTaskFixture({
          claims: [
            makeReviewTaskFixture().claims[0]!,
            {
              id: "c-extra",
              summary: "Initially inconclusive",
              verdict: "INCONCLUSIVE",
              replay: "pending",
              command: "pytest -q tests/test_extra.py",
            },
          ],
        }),
      ],
    });
    const client = createMockClient({
      getSetup: vi.fn(async () => makeSetupFixture({ interval: 60 })),
      getWatch: vi.fn(async () => currentSnapshot),
      requestChanges,
      approveWorker,
    });

    render(<App initialToken="tok" clientOverride={client} />);
    await user.click(await screen.findByRole("button", { name: /fix token race in session store/i }));
    const card = await screen.findByTestId("review-card-coder-1");

    // 1. Isolated claim eligibility change (same id, command, launch, head_sha)
    currentSnapshot = makeMissionFixture({
      tasks: [
        makeReviewTaskFixture({
          claims: [
            makeReviewTaskFixture().claims[0]!,
            {
              id: "c-extra",
              summary: "Now verified",
              verdict: "VERIFIED",
              replay: "pending",
              command: "pytest -q tests/test_extra.py",
            },
          ],
        }),
      ],
    });
    act(() => {
      document.dispatchEvent(new Event("visibilitychange"));
    });

    expect(await within(card).findByText(/claim c-extra became eligible for replay/i)).toBeInTheDocument();
    expect(within(card).getByRole("button", { name: /^approve$/i })).toBeDisabled();
    await user.click(within(card).getByRole("button", { name: /review updated details/i }));
    expect(within(card).getByRole("button", { name: /^approve$/i })).toBeEnabled();

    // 2. Open feedback, type draft, then isolated launch change arrives (stale-feedback)
    await user.click(within(card).getByRole("button", { name: /request changes/i }));
    const feedbackBox = within(card).getByPlaceholderText(/explain what needs to change/i) as HTMLTextAreaElement;
    await user.type(feedbackBox, "Add edge-case coverage");
    expect(within(card).getByRole("button", { name: /send change request/i })).toBeEnabled();

    currentSnapshot = makeMissionFixture({
      tasks: [
        makeReviewTaskFixture({
          launch: "launch-002",
          claims: currentSnapshot.tasks[0]!.claims,
        }),
      ],
    });
    act(() => {
      document.dispatchEvent(new Event("visibilitychange"));
    });

    expect(await within(card).findByText(/worker launch updated/i)).toBeInTheDocument();
    expect(within(card).getByRole("button", { name: /send change request/i })).toBeDisabled();
    expect(feedbackBox.value).toBe("Add edge-case coverage");

    // Acknowledge retains draft and submits against launch-002
    await user.click(within(card).getByRole("button", { name: /review updated details/i }));
    expect(feedbackBox.value).toBe("Add edge-case coverage");
    await user.click(within(card).getByRole("button", { name: /send change request/i }));
    await waitFor(() => {
      expect(requestChanges).toHaveBeenCalledWith(
        expect.objectContaining({
          mission: "web-fix-token-race-1a2b3c4d",
          role: "coder-1",
          launch: "launch-002",
          feedback: "Add edge-case coverage",
        }),
      );
    });
  });

  it("preserves command edits across unrelated updates and requires explicit choice on conflicting command edits", async () => {
    const user = userEvent.setup();
    let currentSnapshot = makeMissionFixture();
    const client = createMockClient({
      getSetup: vi.fn(async () => makeSetupFixture({ interval: 60 })),
      getWatch: vi.fn(async () => currentSnapshot),
    });

    render(<App initialToken="tok" clientOverride={client} />);
    await user.click(await screen.findByRole("button", { name: /fix token race in session store/i }));
    const card = await screen.findByTestId("review-card-coder-1");

    const cmdEditor = within(card).getByLabelText(/claim c-auth/i) as HTMLTextAreaElement;
    await user.clear(cmdEditor);
    await user.type(cmdEditor, "pytest -q -k custom");

    // Unrelated head_sha change arrives
    currentSnapshot = makeMissionFixture({
      tasks: [
        makeReviewTaskFixture({
          branch_status: {
            ...makeReviewTaskFixture().branch_status!,
            head_sha: "2222222222222222",
          },
        }),
        ...currentSnapshot.tasks.slice(1),
      ],
    });
    act(() => {
      document.dispatchEvent(new Event("visibilitychange"));
    });

    await user.click(await within(card).findByRole("button", { name: /review updated details/i }));
    expect((within(card).getByLabelText(/claim c-auth/i) as HTMLTextAreaElement).value).toBe(
      "pytest -q -k custom",
    );

    // Now the server updates c-auth's recorded command -> conflict requires explicit choice
    currentSnapshot = makeMissionFixture({
      tasks: [
        makeReviewTaskFixture({
          branch_status: {
            ...makeReviewTaskFixture().branch_status!,
            head_sha: "2222222222222222",
          },
          claims: [
            { ...makeReviewTaskFixture().claims[0]!, command: "pytest -q tests/test_auth_v2.py" },
            makeReviewTaskFixture().claims[1]!,
          ],
        }),
        ...currentSnapshot.tasks.slice(1),
      ],
    });
    act(() => {
      document.dispatchEvent(new Event("visibilitychange"));
    });

    const ackBtn = await within(card).findByRole("button", { name: /review updated details/i });
    expect(ackBtn).toBeDisabled();

    // Choosing "Keep my edit" unlocks acknowledgement and preserves user's command
    await user.click(within(card).getByRole("button", { name: /keep my edit \(c-auth\)/i }));
    expect(ackBtn).toBeEnabled();
    await user.click(ackBtn);
    expect((within(card).getByLabelText(/claim c-auth/i) as HTMLTextAreaElement).value).toBe(
      "pytest -q -k custom",
    );

    // Next conflicting update -> choosing "Use updated command" adopts the new recorded command
    currentSnapshot = makeMissionFixture({
      tasks: [
        makeReviewTaskFixture({
          branch_status: {
            ...makeReviewTaskFixture().branch_status!,
            head_sha: "2222222222222222",
          },
          claims: [
            { ...makeReviewTaskFixture().claims[0]!, command: "pytest -q tests/test_auth_v3.py" },
            makeReviewTaskFixture().claims[1]!,
          ],
        }),
        ...currentSnapshot.tasks.slice(1),
      ],
    });
    act(() => {
      document.dispatchEvent(new Event("visibilitychange"));
    });

    const ackBtn2 = await within(card).findByRole("button", { name: /review updated details/i });
    expect(ackBtn2).toBeDisabled();
    await user.click(within(card).getByRole("button", { name: /use updated command \(c-auth\)/i }));
    expect(ackBtn2).toBeEnabled();
    await user.click(ackBtn2);
    expect((within(card).getByLabelText(/claim c-auth/i) as HTMLTextAreaElement).value).toBe(
      "pytest -q tests/test_auth_v3.py",
    );
  });

  it("closes open Abort and Reap confirmations when mission finishes or worker becomes ineligible (inactive-confirmations)", async () => {
    const user = userEvent.setup();
    let currentSnapshot = makeMissionFixture({ selected: "scout-1" });
    const client = createMockClient({
      getSetup: vi.fn(async () => makeSetupFixture({ interval: 60 })),
      getWatch: vi.fn(async () => currentSnapshot),
    });

    render(<App initialToken="tok" clientOverride={client} />);

    // Open Header Abort, LiveAgentCard Reap, and InlineReviewCard Reap for running scout-1
    await user.click(await screen.findByRole("button", { name: /abort mission/i }));
    expect(screen.getByRole("button", { name: /confirm abort/i })).toBeInTheDocument();

    const liveCard = screen.getByRole("heading", { name: /^scout-1$/i }).closest("section")!;
    await user.click(within(liveCard).getByRole("button", { name: /reap worker/i }));
    expect(within(liveCard).getByRole("button", { name: /confirm reap/i })).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /audit middleware headers/i }));
    const card = await screen.findByTestId("review-card-scout-1");
    await user.click(within(card).getByRole("button", { name: /reap worker/i }));
    expect(within(card).getByRole("button", { name: /confirm reap/i })).toBeInTheDocument();

    // Poll marks mission aborted and worker done -> all confirmations disappear
    currentSnapshot = makeMissionFixture({
      aborted: true,
      selected: "scout-1",
      tasks: [
        makeReviewTaskFixture({ lane: "done", approved: true }),
        makeRunningTaskFixture({ lane: "done", state: "done" }),
        ...currentSnapshot.tasks.slice(2),
      ],
    });
    act(() => {
      document.dispatchEvent(new Event("visibilitychange"));
    });

    await waitFor(() => {
      expect(screen.queryByRole("button", { name: /confirm abort/i })).not.toBeInTheDocument();
      expect(within(card).queryByRole("button", { name: /confirm reap/i })).not.toBeInTheDocument();
      expect(within(liveCard).queryByRole("button", { name: /confirm reap/i })).not.toBeInTheDocument();
    });
  });

  it("ignores late diff responses from closed or previous worker requests (late-diff)", async () => {
    const user = userEvent.setup();
    let resolveCoderDiff: ((d: ReturnType<typeof makeDiffFixture>) => void) | null = null;
    const getDiff = vi.fn(async (params: { readonly mission: string; readonly role: string }) => {
      if (params.role === "coder-1") {
        return new Promise<ReturnType<typeof makeDiffFixture>>((resolve) => {
          resolveCoderDiff = resolve;
        });
      }
      return makeDiffFixture({
        role: "scout-1",
        files: [
          {
            ...makeDiffFixture().files[0]!,
            path: "src/middleware.py",
          },
        ],
      });
    });

    const client = createMockClient({
      getDiff,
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

    // Open slow diff for coder-1, close it, then open fast diff for scout-1
    await user.click(await screen.findByRole("button", { name: /fix token race in session store/i }));
    const coderCard = await screen.findByTestId("review-card-coder-1");
    await user.click(within(coderCard).getByRole("button", { name: /view diff/i }));
    expect(await screen.findByRole("dialog", { name: /diff for coder-1/i })).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /close diff drawer/i }));

    await user.click(screen.getByRole("button", { name: /audit middleware headers/i }));
    const scoutCard = await screen.findByTestId("review-card-scout-1");
    await user.click(within(scoutCard).getByRole("button", { name: /view diff/i }));

    const scoutDrawer = await screen.findByRole("dialog", { name: /diff for scout-1/i });
    expect(await within(scoutDrawer).findByText("src/middleware.py")).toBeInTheDocument();

    // Late resolution of coder-1's diff must not overwrite scout-1's patch
    await act(async () => {
      resolveCoderDiff?.(makeDiffFixture({ role: "coder-1" }));
      await Promise.resolve();
    });
    expect(within(scoutDrawer).getByText("src/middleware.py")).toBeInTheDocument();
    expect(within(scoutDrawer).queryByText("src/auth.py")).not.toBeInTheDocument();
  });

  it("ignores late mutation responses after switching missions with matching task IDs (late-mutation)", async () => {
    const user = userEvent.setup();
    let resolveM1RequestChanges: ((res: { readonly ok: true; readonly role: string }) => void) | null =
      null;
    const requestChanges = vi.fn(
      () =>
        new Promise<{ readonly ok: true; readonly role: string }>((resolve) => {
          resolveM1RequestChanges = resolve;
        }),
    );
    const getWatch = vi.fn(async (params: { readonly mission?: string }) => {
      if (params.mission === "web-prior-audit-9f8e7d6c") {
        return makeMissionFixture({
          mission_id: "web-prior-audit-9f8e7d6c",
          objective: "Prior security audit",
        });
      }
      return makeMissionFixture({
        mission_id: "web-fix-token-race-1a2b3c4d",
        objective: "Fix token race in session store",
      });
    });

    const client = createMockClient({ getWatch, requestChanges });
    render(<App initialToken="tok" clientOverride={client} />);

    // Open coder-1 on Mission 1 and submit a slow change request
    await user.click(await screen.findByRole("button", { name: /fix token race in session store/i }));
    const m1Card = await screen.findByTestId("review-card-coder-1");
    await user.click(within(m1Card).getByRole("button", { name: /request changes/i }));
    await user.type(within(m1Card).getByPlaceholderText(/explain what needs to change/i), "M1 feedback");
    await user.click(within(m1Card).getByRole("button", { name: /send change request/i }));
    expect(requestChanges).toHaveBeenCalledTimes(1);

    // Switch to Mission 2, open its coder-1 row, and type new feedback
    await user.click(screen.getByRole("button", { name: /prior audit/i }));
    expect(await screen.findByRole("heading", { name: /prior security audit/i })).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /fix token race in session store/i }));
    const m2Card = await screen.findByTestId("review-card-coder-1");
    await user.click(within(m2Card).getByRole("button", { name: /request changes/i }));
    const m2Feedback = within(m2Card).getByPlaceholderText(/explain what needs to change/i) as HTMLTextAreaElement;
    await user.type(m2Feedback, "M2 draft feedback");

    // Mission 1's requestChanges resolves late -> must NOT close M2's card or clear M2's draft
    await act(async () => {
      resolveM1RequestChanges?.({ ok: true, role: "coder-1-r2" });
      await Promise.resolve();
    });

    expect(screen.getByTestId("review-card-coder-1")).toBeInTheDocument();
    expect(m2Feedback.value).toBe("M2 draft feedback");
  });

  it("never shows another agent's live or paused log output under a newly selected agent heading (logs-under-wrong-agent)", async () => {
    const user = userEvent.setup();
    let resolveScoutWatch: ((snap: WatchSnapshot) => void) | null = null;
    const getWatch = vi.fn(async (params: { readonly role?: string }) => {
      if (params.role === "scout-1") {
        return new Promise<WatchSnapshot>((resolve) => {
          resolveScoutWatch = resolve;
        });
      }
      return makeMissionFixture({
        selected: "coder-1",
        output: ["coder-1 secret output line"],
      });
    });

    const client = createMockClient({ getWatch });
    render(<App initialToken="tok" clientOverride={client} />);

    expect(await screen.findByText("coder-1 secret output line")).toBeInTheDocument();

    // Pause log on coder-1, then select scout-1 while scout-1 poll is pending
    await user.click(screen.getByRole("button", { name: /pause log/i }));
    await user.click(screen.getByRole("button", { name: /audit middleware headers/i }));

    // Heading updated to scout-1; coder-1's output (live or paused) must NOT show under scout-1
    expect(screen.getByRole("heading", { name: /^scout-1$/i })).toBeInTheDocument();
    expect(screen.queryByText(/coder-1 secret output line/i)).not.toBeInTheDocument();
    expect(screen.getByText(/loading output for scout-1/i)).toBeInTheDocument();

    // Once scout-1's poll arrives, scout-1's own output appears
    act(() => {
      resolveScoutWatch?.(
        makeMissionFixture({
          selected: "scout-1",
          output: ["scout-1 fresh output line"],
        }),
      );
    });
    expect(await screen.findByText("scout-1 fresh output line")).toBeInTheDocument();
  });

  it("stops polling, disables actions, and shows private-link screen on 403 after a working session (expired-session)", async () => {
    vi.useFakeTimers();
    try {
      let calls = 0;
      const getWatch = vi.fn(async () => {
        calls += 1;
        if (calls === 1) {
          return makeMissionFixture();
        }
        throw new ApiError("Invalid session token", 403);
      });

      const client = createMockClient({
        getSetup: vi.fn(async () => makeSetupFixture({ interval: 1 })),
        getWatch,
      });

      render(<App initialToken="tok" clientOverride={client} />);

      await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
      });
      expect(screen.getByRole("button", { name: /finish mission/i })).toBeInTheDocument();
      expect(getWatch).toHaveBeenCalledTimes(1);

      // Next scheduled poll returns 403
      await act(async () => {
        vi.advanceTimersByTime(1100);
        await Promise.resolve();
        await Promise.resolve();
      });

      expect(
        screen.getByRole("heading", { name: /session expired — open your private session link/i }),
      ).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: /finish mission/i })).not.toBeInTheDocument();
      expect(getWatch).toHaveBeenCalledTimes(2);

      // Polling must remain paused afterwards
      await act(async () => {
        vi.advanceTimersByTime(10000);
        await Promise.resolve();
      });
      expect(getWatch).toHaveBeenCalledTimes(2);
    } finally {
      vi.useRealTimers();
    }
  });

  it("retains checklist resolution drafts on error and clears only after success in both review card and Gates view (resolve-draft-loss)", async () => {
    const user = userEvent.setup();
    let shouldFail = true;
    const resolveItem = vi.fn(async () => {
      if (shouldFail) {
        throw new ApiError("Conflict while resolving", 409);
      }
      return { ok: true as const };
    });

    const client = createMockClient({ resolveItem });
    render(<App initialToken="tok" clientOverride={client} />);

    // 1. InlineReviewCard checklist todo item
    await user.click(await screen.findByRole("button", { name: /update release notes/i }));
    const reviewWhy = screen.getByLabelText(/reason to resolve docs-check/i) as HTMLInputElement;
    const reviewEv = screen.getByLabelText(/evidence for docs-check/i) as HTMLInputElement;
    await user.type(reviewWhy, "Verified release notes");
    await user.type(reviewEv, "docs/CHANGELOG.md");
    await user.click(screen.getByRole("button", { name: /resolve item/i }));

    await waitFor(() => expect(resolveItem).toHaveBeenCalledTimes(1));
    expect(reviewWhy.value).toBe("Verified release notes");
    expect(reviewEv.value).toBe("docs/CHANGELOG.md");

    shouldFail = false;
    await user.click(screen.getByRole("button", { name: /resolve item/i }));
    await waitFor(() => expect(reviewWhy.value).toBe(""));
    expect(reviewEv.value).toBe("");

    // 2. GatesView checklist item
    shouldFail = true;
    await user.click(screen.getByRole("button", { name: /^gates/i }));
    const gateWhy = screen.getByLabelText(/reason to resolve coder-1/i) as HTMLInputElement;
    const gateEv = screen.getByLabelText(/evidence for coder-1/i) as HTMLInputElement;
    await user.type(gateWhy, "Checked manually");
    await user.type(gateEv, "pytest output");
    const resolveBtns = screen.getAllByRole("button", { name: /^resolve$/i });
    await user.click(resolveBtns[0]!);

    await waitFor(() => expect(resolveItem).toHaveBeenCalledTimes(3));
    expect(gateWhy.value).toBe("Checked manually");
    expect(gateEv.value).toBe("pytest output");

    shouldFail = false;
    await user.click(resolveBtns[0]!);
    await waitFor(() => expect(gateWhy.value).toBe(""));
    expect(gateEv.value).toBe("");
  });

  it("hides closed mobile sidebar from focus and AT at 360px and restores focus to Menu on close (mobile-navigation-focus)", async () => {
    const user = userEvent.setup();
    const originalMatchMedia = window.matchMedia;
    window.matchMedia = vi.fn().mockImplementation((query: string) => ({
      matches: query.includes("960px"),
      media: query,
      onchange: null,
      addListener: vi.fn(),
      removeListener: vi.fn(),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      dispatchEvent: vi.fn(),
    }));

    try {
      const client = createMockClient();
      render(<App initialToken="tok" clientOverride={client} />);

      const menuBtn = await screen.findByRole("button", { name: /^menu$/i });
      const aside = document.getElementById("workspace-sidebar")!;
      expect(aside).toHaveAttribute("aria-hidden", "true");
      expect(aside).toHaveAttribute("inert");
      for (const btn of Array.from(aside.querySelectorAll("button"))) {
        expect(btn).toHaveAttribute("tabindex", "-1");
      }

      // Open menu -> sidebar becomes focusable and accessible
      await user.click(menuBtn);
      expect(aside).not.toHaveAttribute("aria-hidden");
      expect(aside).not.toHaveAttribute("inert");
      expect(aside.contains(document.activeElement)).toBe(true);

      // Escape closes menu and restores focus to Menu button
      await user.keyboard("{Escape}");
      expect(aside).toHaveAttribute("aria-hidden", "true");
      expect(document.activeElement).toBe(menuBtn);
    } finally {
      window.matchMedia = originalMatchMedia;
    }
  });

  it("focuses Abort confirmation prompt when opened and restores focus to Abort on cancel (confirmation-focus)", async () => {
    const user = userEvent.setup();
    const client = createMockClient();
    render(<App initialToken="tok" clientOverride={client} />);

    const abortBtn = await screen.findByRole("button", { name: /abort mission/i });
    abortBtn.focus();
    await user.keyboard("{Enter}");

    const region = await screen.findByRole("region", { name: /confirmation required/i });
    expect(document.activeElement).toBe(region);

    await user.click(within(region).getByRole("button", { name: /^cancel$/i }));
    const restoredAbortBtn = await screen.findByRole("button", { name: /abort mission/i });
    expect(document.activeElement).toBe(restoredAbortBtn);
  });

  it("uses neutral palette for repo/branch status pills and truncated diff notice (semantic-palette)", async () => {
    const user = userEvent.setup();
    const client = createMockClient({
      getSetup: vi.fn(async () => makeSetupFixture({ dirty: true })),
      getWatch: vi.fn(async () =>
        makeMissionFixture({
          tasks: [
            makeReviewTaskFixture({
              branch_status: {
                ...makeReviewTaskFixture().branch_status!,
                merged: true,
                dirty: false,
              },
            }),
          ],
        }),
      ),
      getDiff: vi.fn(async () => makeDiffFixture({ truncated: true })),
    });

    render(<App initialToken="tok" clientOverride={client} />);

    await user.click(await screen.findByRole("button", { name: /^codebase/i }));
    const repoPill = screen.getByText(/dirty working tree/i);
    expect(repoPill.className).toBe("pill");
    const branchPill = screen.getByText(/^merged$/i);
    expect(branchPill.className).toBe("pill");

    await user.click(screen.getByRole("button", { name: /view diff/i }));
    const truncatedNotice = await screen.findByText(/truncated at a line boundary/i);
    expect(truncatedNotice.className).toBe("banner");
  });

  it("blocks Approve on target_branch change while open and sends updated target_branch after acknowledgement", async () => {
    const user = userEvent.setup();
    const approveWorker = vi.fn(async () => ({
      ok: true as const,
      merged_sha: "abc1234",
      verified: ["c-auth"],
      skipped_claims: ["c-doc"],
      resolved: ["coder-1"],
    }));
    let currentSnapshot = makeMissionFixture();
    const client = createMockClient({
      getSetup: vi.fn(async () => makeSetupFixture({ interval: 60 })),
      getWatch: vi.fn(async () => currentSnapshot),
      approveWorker,
    });

    render(<App initialToken="tok" clientOverride={client} />);
    await user.click(await screen.findByRole("button", { name: /fix token race in session store/i }));
    const card = await screen.findByTestId("review-card-coder-1");
    expect(within(card).getByRole("button", { name: /^approve$/i })).toBeEnabled();

    // Target branch changes while the review card is open
    currentSnapshot = makeMissionFixture({
      tasks: [
        makeReviewTaskFixture({
          branch_status: {
            ...makeReviewTaskFixture().branch_status!,
            target_branch: "release/2.0",
          },
        }),
        ...currentSnapshot.tasks.slice(1),
      ],
    });
    act(() => {
      document.dispatchEvent(new Event("visibilitychange"));
    });

    expect(
      await within(card).findByText(/target branch changed \(main to release\/2\.0\)/i),
    ).toBeInTheDocument();
    expect(within(card).getByRole("button", { name: /^approve$/i })).toBeDisabled();

    // Acknowledge and approve -> sends the updated target_branch
    await user.click(within(card).getByRole("button", { name: /review updated details/i }));
    await user.click(within(card).getByRole("button", { name: /^approve$/i }));
    await waitFor(() => {
      expect(approveWorker).toHaveBeenCalledWith(
        expect.objectContaining({
          target_branch: "release/2.0",
        }),
      );
    });
  });

  it("renders superseded claims with neutral badge, no command field, and never sends them on Approve", async () => {
    const user = userEvent.setup();
    const approveWorker = vi.fn(async () => ({
      ok: true as const,
      merged_sha: "abc1234",
      verified: ["c-active"],
      skipped_claims: [],
      resolved: ["coder-1"],
    }));
    const client = createMockClient({
      getWatch: vi.fn(async () =>
        makeMissionFixture({
          tasks: [
            makeReviewTaskFixture({
              claims: [
                {
                  id: "c-active",
                  summary: "Active claim",
                  verdict: "VERIFIED",
                  replay: "pending",
                  command: "pytest -q tests/test_active.py",
                },
                {
                  id: "c-sup-cmd",
                  summary: "Superseded claim with command",
                  verdict: "VERIFIED",
                  replay: "superseded",
                  command: "pytest -q tests/test_old.py",
                },
                {
                  id: "c-sup-null",
                  summary: "Superseded claim without command",
                  verdict: "VERIFIED",
                  replay: "superseded",
                  command: null,
                },
              ],
            }),
          ],
        }),
      ),
      approveWorker,
    });

    render(<App initialToken="tok" clientOverride={client} />);
    await user.click(await screen.findByRole("button", { name: /fix token race in session store/i }));
    const card = await screen.findByTestId("review-card-coder-1");

    // Neutral pill badge for superseded replay
    const supersededBadges = within(card).getAllByText(/replay: superseded/i);
    expect(supersededBadges).toHaveLength(2);
    for (const badge of supersededBadges) {
      expect(badge.className).toBe("pill");
    }

    // No command editor field for superseded claims, and not warned as commandless finish-gate blocker
    expect(within(card).queryByLabelText(/claim c-sup-cmd/i)).not.toBeInTheDocument();
    expect(within(card).queryByLabelText(/claim c-sup-null/i)).not.toBeInTheDocument();
    expect(within(card).queryByText(/will block the finish gate/i)).not.toBeInTheDocument();

    // Approve sends only c-active
    await user.click(within(card).getByRole("button", { name: /^approve$/i }));
    await waitFor(() => {
      expect(approveWorker).toHaveBeenCalledWith(
        expect.objectContaining({
          claim_commands: { "c-active": "pytest -q tests/test_active.py" },
        }),
      );
    });
  });

  it("warns about commandless VERIFIED claims by name and hides unsandboxed warning when no commands exist", async () => {
    const user = userEvent.setup();
    const client = createMockClient({
      getWatch: vi.fn(async () =>
        makeMissionFixture({
          tasks: [
            makeReviewTaskFixture({
              claims: [
                {
                  id: "c-manual-1",
                  summary: "Checked by eye",
                  verdict: "VERIFIED",
                  replay: "pending",
                  command: null,
                },
                {
                  id: "c-manual-2",
                  summary: "Also no command",
                  verdict: "VERIFIED",
                  replay: "pending",
                  command: null,
                },
              ],
            }),
          ],
        }),
      ),
    });

    render(<App initialToken="tok" clientOverride={client} />);
    await user.click(await screen.findByRole("button", { name: /fix token race in session store/i }));
    const card = await screen.findByTestId("review-card-coder-1");

    // Unsandboxed warning must NOT appear when there are no commands to run
    expect(within(card).queryByText(/run unsandboxed on this computer/i)).not.toBeInTheDocument();

    // Card explicitly names the commandless claims and warns that Approve skips them and blocks finish gate
    const warning = within(card).getByRole("note");
    expect(warning.className).not.toContain("banner-amber");
    expect(warning.textContent).toContain("c-manual-1");
    expect(warning.textContent).toContain("c-manual-2");
    expect(warning.textContent).toMatch(/block the finish gate/i);
  });

  it("displays diff mode_change beside file name, review verdict badges, SVG lane chevrons, clamped summaries, and hides Reap for completed workers", async () => {
    const user = userEvent.setup();
    const longSummary =
      "Verified commit 0123456789abcdef0123456789abcdef01234567 after fixing concurrency race and regenerating all bundle assets cleanly across all checks.";
    const blockedTask = makeReviewTaskFixture({
      id: "blocked-worker",
      role: "blocked-worker",
      title: "Migrate schema safely",
      verdict: "BLOCKED",
      summary: longSummary,
    });
    const issuesTask = makeReviewTaskFixture({
      id: "issues-worker",
      role: "issues-worker",
      title: "Verify edge retries",
      verdict: "ISSUES",
      summary: "Found flaky retry path.",
    });
    const runningTask = makeRunningTaskFixture({
      id: "scout-1",
      role: "scout-1",
      summary: "Inspecting endpoints.",
    });

    const client = createMockClient({
      getWatch: vi.fn(async () =>
        makeMissionFixture({
          selected: "blocked-worker",
          tasks: [blockedTask, issuesTask, runningTask],
        }),
      ),
      getDiff: vi.fn(async () =>
        makeDiffFixture({
          role: "blocked-worker",
          files: [
            {
              ...makeDiffFixture().files[0]!,
              path: "scripts/deploy.sh",
              mode_change: "100644 -> 100755",
            },
          ],
        }),
      ),
    });

    render(<App initialToken="tok" clientOverride={client} />);

    // 1. Lane header uses inline SVG chevron (not bare "-") and toggles collapsed class
    const reviewLaneBtn = await screen.findByRole("button", { name: /^review.*waiting on you/i });
    const chevronSvg = reviewLaneBtn.querySelector("svg.lane-chevron");
    expect(chevronSvg).not.toBeNull();
    expect(chevronSvg?.getAttribute("class")).not.toContain("lane-chevron-collapsed");
    expect(reviewLaneBtn.textContent).not.toContain("-");
    await user.click(reviewLaneBtn);
    expect(reviewLaneBtn.querySelector("svg.lane-chevron")?.getAttribute("class")).toContain(
      "lane-chevron-collapsed",
    );
    await user.click(reviewLaneBtn);

    // 2. Review rows display verdict badges distinguishing BLOCKED and ISSUES (Timeline + Board)
    const blockedRow = screen.getByRole("button", { name: /migrate schema safely/i });
    const blockedBadge = within(blockedRow).getByText("BLOCKED");
    expect(blockedBadge.className).toContain("pill-red");

    const issuesRow = screen.getByRole("button", { name: /verify edge retries/i });
    const issuesBadge = within(issuesRow).getByText("ISSUES");
    expect(issuesBadge.className).toContain("pill-red");

    await user.click(screen.getByRole("button", { name: /^board$/i }));
    const boardRegion = screen.getByRole("region", { name: /task board/i });
    expect(within(boardRegion).getByText("BLOCKED").className).toContain("pill-red");
    expect(within(boardRegion).getByText("ISSUES").className).toContain("pill-red");
    await user.click(screen.getByRole("button", { name: /^timeline$/i }));

    // 3. Right rail shows "Result" for finished worker with clamped text + Show more toggle
    const liveCard = screen.getByRole("heading", { name: /^blocked-worker$/i }).closest("section")!;
    expect(within(liveCard).getByText("Result")).toBeInTheDocument();
    expect(within(liveCard).queryByText("Current step")).not.toBeInTheDocument();
    const showMoreBtn = within(liveCard).getByRole("button", { name: /show more/i });
    await user.click(showMoreBtn);
    expect(within(liveCard).getByRole("button", { name: /show less/i })).toBeInTheDocument();
    // Completed worker does not offer Reap
    expect(within(liveCard).queryByRole("button", { name: /reap/i })).not.toBeInTheDocument();

    // 4. Diff drawer shows mode_change beside file name
    await user.click(screen.getByRole("button", { name: /migrate schema safely/i }));
    const reviewCard = await screen.findByTestId("review-card-blocked-worker");
    await user.click(within(reviewCard).getByRole("button", { name: /view diff/i }));
    const drawer = await screen.findByRole("dialog", { name: /diff for blocked-worker/i });
    expect(await within(drawer).findByText("scripts/deploy.sh")).toBeInTheDocument();
    expect(within(drawer).getByText("100644 -> 100755")).toBeInTheDocument();
    await user.keyboard("{Escape}");

    // 5. Agents table clamps summary with Show more and omits Reap for completed workers while keeping Reap for running workers
    await user.click(screen.getByRole("button", { name: /^agents/i }));
    const blockedTableRow = screen.getByText("blocked-worker").closest("tr")!;
    expect(within(blockedTableRow).getByRole("button", { name: /show more/i })).toBeInTheDocument();
    expect(within(blockedTableRow).queryByRole("button", { name: /^reap$/i })).not.toBeInTheDocument();

    const scoutTableRow = screen.getByText("scout-1").closest("tr")!;
    expect(within(scoutTableRow).getByRole("button", { name: /^reap$/i })).toBeInTheDocument();
  });

  it("shows CR explicitly in replay commands, blocks untouched CR approval, and allows approval after edit (multiline-replay)", async () => {
    const user = userEvent.setup();
    const crCmd = "echo first\r\necho second";
    const approveWorker = vi.fn(async () => ({
      ok: true as const,
      merged_sha: "abc1234",
      verified: ["c-cr"],
      skipped_claims: [],
      resolved: ["coder-1"],
    }));
    const client = createMockClient({
      getWatch: vi.fn(async () =>
        makeMissionFixture({
          tasks: [
            makeReviewTaskFixture({
              claims: [
                {
                  id: "c-cr",
                  summary: "Command with CRLF",
                  verdict: "VERIFIED",
                  replay: "pending",
                  command: crCmd,
                },
              ],
            }),
          ],
        }),
      ),
      approveWorker,
    });

    render(<App initialToken="tok" clientOverride={client} />);
    await user.click(await screen.findByRole("button", { name: /fix token race in session store/i }));
    const card = await screen.findByTestId("review-card-coder-1");

    // CR warning and explicit escaped preview shown; Approve disabled while untouched
    expect(within(card).getByText(/carriage return \(cr, u\+000d\)/i)).toBeInTheDocument();
    expect(within(card).getByText(/\[CR U\+000D\]/)).toBeInTheDocument();
    expect(within(card).getByRole("button", { name: /^approve$/i })).toBeDisabled();

    // Converting CR to LF removes the hidden CR and enables Approve
    await user.click(within(card).getByRole("button", { name: /convert cr to lf \(c-cr\)/i }));
    const approveBtn = within(card).getByRole("button", { name: /^approve$/i });
    expect(approveBtn).toBeEnabled();
    await user.click(approveBtn);

    await waitFor(() => {
      expect(approveWorker).toHaveBeenCalledWith(
        expect.objectContaining({
          claim_commands: { "c-cr": "echo first\necho second" },
        }),
      );
    });
  });

  it("disables Approve for an unmerged worker with no target branch (detached HEAD) until a target branch is named (approve-unseen-target)", async () => {
    const user = userEvent.setup();
    const approveWorker = vi.fn(async () => ({
      ok: true as const,
      merged_sha: "abc1234",
      verified: ["c-auth"],
      skipped_claims: ["c-doc"],
      resolved: ["coder-1"],
    }));
    let currentSnapshot = makeMissionFixture({
      tasks: [
        makeReviewTaskFixture({
          branch_status: {
            ...makeReviewTaskFixture().branch_status!,
            target_branch: "",
            merged: false,
          },
        }),
      ],
    });
    const client = createMockClient({
      getSetup: vi.fn(async () => makeSetupFixture({ interval: 60, branch: null })),
      getWatch: vi.fn(async () => currentSnapshot),
      approveWorker,
    });

    render(<App initialToken="tok" clientOverride={client} />);
    await user.click(await screen.findByRole("button", { name: /fix token race in session store/i }));
    const card = await screen.findByTestId("review-card-coder-1");

    expect(within(card).queryByText(/into current branch/i)).not.toBeInTheDocument();
    expect(within(card).getByText(/no named target branch/i)).toBeInTheDocument();
    expect(
      within(card).getByText(/approve is disabled until a target branch is checked out/i),
    ).toBeInTheDocument();
    expect(within(card).getByRole("button", { name: /^approve$/i })).toBeDisabled();

    // User checks out main and next poll arrives -> after reviewing updated details, Approve enables
    currentSnapshot = makeMissionFixture();
    act(() => {
      document.dispatchEvent(new Event("visibilitychange"));
    });

    await user.click(await within(card).findByRole("button", { name: /review updated details/i }));
    const approveBtn = within(card).getByRole("button", { name: /^approve$/i });
    expect(approveBtn).toBeEnabled();
    await user.click(approveBtn);

    await waitFor(() => {
      expect(approveWorker).toHaveBeenCalledWith(
        expect.objectContaining({
          target_branch: "main",
        }),
      );
    });
  });

  it("warns on diff HEAD mismatch and requires fresh review before approving (diff-review-revision-mismatch)", async () => {
    const user = userEvent.setup();
    let currentSnapshot = makeMissionFixture();
    const client = createMockClient({
      getSetup: vi.fn(async () => makeSetupFixture({ interval: 60 })),
      getWatch: vi.fn(async () => currentSnapshot),
      getDiff: vi.fn(async () =>
        makeDiffFixture({
          head_sha: "9999999999999999",
        }),
      ),
    });

    render(<App initialToken="tok" clientOverride={client} />);
    await user.click(await screen.findByRole("button", { name: /fix token race in session store/i }));
    const card = await screen.findByTestId("review-card-coder-1");
    expect(within(card).getByRole("button", { name: /^approve$/i })).toBeEnabled();

    // Open diff which returns a newer commit than the card's baseline
    await user.click(within(card).getByRole("button", { name: /view diff/i }));
    const drawer = await screen.findByRole("dialog", { name: /diff for coder-1/i });
    expect(
      await within(drawer).findByText(/diff commit does not match the review card/i),
    ).toBeInTheDocument();
    expect(within(drawer).getByText("9999999")).toBeInTheDocument();
    expect(within(drawer).getByText("abcdef1")).toBeInTheDocument();

    // Closing drawer leaves Approve disabled until the snapshot refreshes and user reviews
    await user.click(within(drawer).getByRole("button", { name: /close diff drawer/i }));
    expect(within(card).getByRole("button", { name: /^approve$/i })).toBeDisabled();

    // Snapshot catches up to 9999999999999999 and user clicks Refresh review details -> then acknowledges
    currentSnapshot = makeMissionFixture({
      tasks: [
        makeReviewTaskFixture({
          branch_status: {
            ...makeReviewTaskFixture().branch_status!,
            head_sha: "9999999999999999",
          },
        }),
        ...currentSnapshot.tasks.slice(1),
      ],
    });
    await user.click(within(card).getByRole("button", { name: /refresh review details/i }));
    await user.click(await within(card).findByRole("button", { name: /review updated details/i }));
    expect(within(card).getByRole("button", { name: /^approve$/i })).toBeEnabled();
  });

  it("lists all ignored_files from a 409 response and sends accept_ignored when checked (ignored-file-conflict-details, ignored-files)", async () => {
    const user = userEvent.setup();
    const twelvePaths = Array.from({ length: 12 }, (_, i) => `build/out-${i + 1}.tmp`);
    let attempt = 0;
    const approveWorker = vi.fn(async () => {
      attempt += 1;
      if (attempt === 1) {
        throw new ApiError("Ignored files block replay.", 409, {
          ignoredFiles: twelvePaths,
        });
      }
      return {
        ok: true as const,
        merged_sha: "abc1234",
        verified: ["c-auth"],
        skipped_claims: ["c-doc"],
        resolved: ["coder-1"],
      };
    });

    const client = createMockClient({ approveWorker });
    render(<App initialToken="tok" clientOverride={client} />);
    await user.click(await screen.findByRole("button", { name: /fix token race in session store/i }));
    const card = await screen.findByTestId("review-card-coder-1");

    await user.click(within(card).getByRole("button", { name: /^approve$/i }));

    // All 12 paths rendered (not truncated to 10)
    expect(await within(card).findByText("build/out-12.tmp")).toBeInTheDocument();
    expect(within(card).getByText("build/out-1.tmp")).toBeInTheDocument();

    const acceptBox = within(card).getByRole("checkbox", {
      name: /replay with these untracked files present/i,
    });
    expect(acceptBox).not.toBeChecked();
    await user.click(acceptBox);
    await user.click(within(card).getByRole("button", { name: /^approve$/i }));

    await waitFor(() => expect(approveWorker).toHaveBeenCalledTimes(2));
    expect(approveWorker).toHaveBeenLastCalledWith(
      expect.objectContaining({
        accept_ignored: twelvePaths,
      }),
    );
  });

  it("scopes Gates checklist drafts per mission and prevents late resolve success from clearing another mission's text (checklist-drafts-cross-missions)", async () => {
    const user = userEvent.setup();
    let resolveM1Item: ((res: { readonly ok: true }) => void) | null = null;
    const resolveItem = vi.fn(
      () =>
        new Promise<{ readonly ok: true }>((resolve) => {
          resolveM1Item = resolve;
        }),
    );
    const getWatch = vi.fn(async (params: { readonly mission?: string }) => {
      if (params.mission === "web-prior-audit-9f8e7d6c") {
        return makeMissionFixture({
          mission_id: "web-prior-audit-9f8e7d6c",
          objective: "Prior security audit",
        });
      }
      return makeMissionFixture({
        mission_id: "web-fix-token-race-1a2b3c4d",
        objective: "Fix token race in session store",
      });
    });

    const client = createMockClient({ getWatch, resolveItem });
    render(<App initialToken="tok" clientOverride={client} />);

    await user.click(await screen.findByRole("button", { name: /^gates/i }));
    const m1Why = screen.getByLabelText(/reason to resolve coder-1/i) as HTMLInputElement;
    const m1Ev = screen.getByLabelText(/evidence for coder-1/i) as HTMLInputElement;
    await user.type(m1Why, "M1 reason");
    await user.type(m1Ev, "M1 evidence");
    await user.click(screen.getAllByRole("button", { name: /^resolve$/i })[0]!);
    expect(resolveItem).toHaveBeenCalledTimes(1);

    // Switch directly to Mission 2 while Mission 1's resolve is in flight
    await user.click(screen.getByRole("button", { name: /prior audit/i }));
    expect(await screen.findByRole("heading", { name: /prior security audit/i })).toBeInTheDocument();

    const m2Why = screen.getByLabelText(/reason to resolve coder-1/i) as HTMLInputElement;
    const m2Ev = screen.getByLabelText(/evidence for coder-1/i) as HTMLInputElement;
    expect(m2Why.value).toBe("");
    expect(m2Ev.value).toBe("");

    await user.type(m2Why, "M2 independent reason");
    await user.type(m2Ev, "M2 independent evidence");

    // Mission 1's resolve succeeds late -> must NOT clear Mission 2's typed draft
    await act(async () => {
      resolveM1Item?.({ ok: true });
      await Promise.resolve();
    });

    expect(m2Why.value).toBe("M2 independent reason");
    expect(m2Ev.value).toBe("M2 independent evidence");
  });

  it("preserves checklist drafts across card collapse, Timeline/Board view switches, and failed pending submissions (checklist-drafts-discarded-on-view-change)", async () => {
    const user = userEvent.setup();
    let rejectResolve: ((err: Error) => void) | null = null;
    const resolveItem = vi.fn(
      () =>
        new Promise<{ readonly ok: true }>((_resolve, reject) => {
          rejectResolve = reject;
        }),
    );

    const client = createMockClient({ resolveItem });
    render(<App initialToken="tok" clientOverride={client} />);

    // Open todo checklist card and type draft
    const todoRow = await screen.findByRole("button", { name: /update release notes/i });
    await user.click(todoRow);
    await user.type(screen.getByLabelText(/reason to resolve docs-check/i), "Release notes updated");
    await user.type(screen.getByLabelText(/evidence for docs-check/i), "CHANGELOG.md");

    // Collapse card and switch to Board view, then reopen -> draft survives
    await user.click(todoRow);
    await user.click(screen.getByRole("button", { name: /^board$/i }));
    await user.click(screen.getByRole("button", { name: /update release notes/i }));

    expect(
      (screen.getByLabelText(/reason to resolve docs-check/i) as HTMLInputElement).value,
    ).toBe("Release notes updated");
    expect((screen.getByLabelText(/evidence for docs-check/i) as HTMLInputElement).value).toBe(
      "CHANGELOG.md",
    );

    // Submit while in Board, switch back to Timeline while in-flight, then fail -> draft survives
    await user.click(screen.getByRole("button", { name: /resolve item/i }));
    await user.click(screen.getByRole("button", { name: /^timeline$/i }));
    await act(async () => {
      rejectResolve?.(new ApiError("Busy", 409));
      await Promise.resolve();
    });

    expect(
      (screen.getByLabelText(/reason to resolve docs-check/i) as HTMLInputElement).value,
    ).toBe("Release notes updated");
    expect((screen.getByLabelText(/evidence for docs-check/i) as HTMLInputElement).value).toBe(
      "CHANGELOG.md",
    );
  });

  it("keeps Gates abort confirmation and typed reason open when abort fails with 409 or network error (gates-abort-error-discards-reason)", async () => {
    const user = userEvent.setup();
    let shouldFail = true;
    const reap = vi.fn(async () => {
      if (shouldFail) {
        throw new ApiError("Mission lock busy", 409);
      }
      return { ok: true as const };
    });

    const client = createMockClient({ reap });
    render(<App initialToken="tok" clientOverride={client} />);

    await user.click(await screen.findByRole("button", { name: /^gates/i }));
    const gatesSection = screen.getByRole("heading", { name: /finish gates/i }).closest("section")!;
    await user.click(within(gatesSection).getByRole("button", { name: /abort mission/i }));

    const reasonInput = within(gatesSection).getByLabelText(/reason \(optional\)/i) as HTMLInputElement;
    await user.type(reasonInput, "Superseded by hotfix");
    await user.click(within(gatesSection).getByRole("button", { name: /confirm abort/i }));

    await waitFor(() => expect(reap).toHaveBeenCalledTimes(1));
    // Confirmation remains open with reason intact on failure
    expect(within(gatesSection).getByRole("button", { name: /confirm abort/i })).toBeInTheDocument();
    expect(
      (within(gatesSection).getByLabelText(/reason \(optional\)/i) as HTMLInputElement).value,
    ).toBe("Superseded by hotfix");

    // Retrying after lock clears closes confirmation
    shouldFail = false;
    await user.click(within(gatesSection).getByRole("button", { name: /confirm abort/i }));
    await waitFor(() =>
      expect(
        within(gatesSection).queryByRole("button", { name: /confirm abort/i }),
      ).not.toBeInTheDocument(),
    );
  });

  it("flags and escapes bidirectional controls in replay commands and diffs while preserving exact command text when confirmed (review-controls-can-hide-text-order)", async () => {
    const user = userEvent.setup();
    const bidiCmd = "pytest -q # \u202eok\u202c";
    const approveWorker = vi.fn(async () => ({
      ok: true as const,
      merged_sha: "abc1234",
      verified: ["c-bidi"],
      skipped_claims: [],
      resolved: ["coder-1"],
    }));

    const client = createMockClient({
      getWatch: vi.fn(async () =>
        makeMissionFixture({
          tasks: [
            makeReviewTaskFixture({
              claims: [
                {
                  id: "c-bidi",
                  summary: "Command with bidi control",
                  verdict: "VERIFIED",
                  replay: "pending",
                  command: bidiCmd,
                },
              ],
            }),
          ],
        }),
      ),
      getDiff: vi.fn(async () =>
        makeDiffFixture({
          files: [
            {
              ...makeDiffFixture().files[0]!,
              hunks: [
                {
                  header: "@@ -1,1 +1,1 @@",
                  lines: [
                    { kind: "add", old: null, new: 1, text: "if access == '\u202eadmin\u202c':" },
                  ],
                },
              ],
            },
          ],
        }),
      ),
      approveWorker,
    });

    render(<App initialToken="tok" clientOverride={client} />);
    await user.click(await screen.findByRole("button", { name: /fix token race in session store/i }));
    const card = await screen.findByTestId("review-card-coder-1");

    // Bidi control is named in warning, visibly escaped, and blocks Approve until confirmed
    expect(within(card).getByText(/right-to-left override \(rlo, u\+202e\)/i)).toBeInTheDocument();
    expect(within(card).getByText(/\[RLO U\+202E\]/)).toBeInTheDocument();
    expect(within(card).getByRole("button", { name: /^approve$/i })).toBeDisabled();

    // Open diff -> DiffDrawer also flags and escapes bidi controls inline
    await user.click(within(card).getByRole("button", { name: /view diff/i }));
    const drawer = await screen.findByRole("dialog", { name: /diff for coder-1/i });
    expect(
      await within(drawer).findByText(/hidden or bidirectional characters detected/i),
    ).toBeInTheDocument();
    expect(within(drawer).getByText(/\[RLO U\+202E\]/)).toBeInTheDocument();
    await user.click(within(drawer).getByRole("button", { name: /close diff drawer/i }));

    // Explicit confirmation enables Approve and preserves exact underlying text
    await user.click(
      within(card).getByRole("checkbox", {
        name: /i reviewed the hidden characters in claim c-bidi/i,
      }),
    );
    const approveBtn = within(card).getByRole("button", { name: /^approve$/i });
    expect(approveBtn).toBeEnabled();
    await user.click(approveBtn);

    await waitFor(() => {
      expect(approveWorker).toHaveBeenCalledWith(
        expect.objectContaining({
          claim_commands: { "c-bidi": bidiCmd },
        }),
      );
    });
  });

  it("restores keyboard focus to the resulting task row after Approve moves it to Done (review-success-loses-keyboard-focus)", async () => {
    const user = userEvent.setup();
    let approved = false;
    const approveWorker = vi.fn(async () => {
      approved = true;
      return {
        ok: true as const,
        merged_sha: "abc1234",
        verified: ["c-auth"],
        skipped_claims: ["c-doc"],
        resolved: ["coder-1"],
      };
    });
    const getWatch = vi.fn(async () =>
      makeMissionFixture({
        tasks: [
          makeReviewTaskFixture(
            approved
              ? { lane: "done", approved: true, state: "done" }
              : { lane: "review", approved: false, state: "done" },
          ),
          makeRunningTaskFixture(),
        ],
      }),
    );

    const client = createMockClient({ getWatch, approveWorker });
    render(<App initialToken="tok" clientOverride={client} />);

    await user.click(await screen.findByRole("button", { name: /fix token race in session store/i }));
    const card = await screen.findByTestId("review-card-coder-1");
    await user.click(within(card).getByRole("button", { name: /^approve$/i }));

    await waitFor(() => {
      expect(screen.queryByTestId("review-card-coder-1")).not.toBeInTheDocument();
      const movedRow = screen.getByRole("button", {
        name: /fix token race in session store.*done/i,
      });
      expect(document.activeElement).toBe(movedRow);
    });
  });

  it("falls back focus to the task heading after Request changes when Done lane is collapsed (review-success-loses-keyboard-focus)", async () => {
    const user = userEvent.setup();
    let requested = false;
    const requestChanges = vi.fn(async () => {
      requested = true;
      return { ok: true as const, role: "coder-1-r2" };
    });
    const getWatch = vi.fn(async () =>
      makeMissionFixture({
        tasks: [
          makeReviewTaskFixture(
            requested
              ? { lane: "done", approved: false, state: "done" }
              : { lane: "review", approved: false, state: "done" },
          ),
          makeRunningTaskFixture(),
        ],
      }),
    );

    const client = createMockClient({ getWatch, requestChanges });
    render(<App initialToken="tok" clientOverride={client} />);

    // Collapse the Done lane so the moved row is not mounted after Request changes
    await user.click(await screen.findByRole("button", { name: /^done/i }));

    await user.click(screen.getByRole("button", { name: /fix token race in session store/i }));
    const card = await screen.findByTestId("review-card-coder-1");
    await user.click(within(card).getByRole("button", { name: /request changes/i }));
    await user.type(within(card).getByPlaceholderText(/explain what needs to change/i), "Fix edge case");
    await user.click(within(card).getByRole("button", { name: /send change request/i }));

    await waitFor(() => {
      expect(screen.queryByTestId("review-card-coder-1")).not.toBeInTheDocument();
      expect(document.activeElement).toBe(
        screen.getByRole("heading", { name: /where each task waits/i }),
      );
    });
  });

  it("displays viewer local time in <time> elements for decisions, events, and lead Started (local-time)", async () => {
    const user = userEvent.setup();
    const rawDecisionTs = "2026-12-27T01:18:43.837322Z";
    const rawEventTs = "2026-12-27T01:20:15.123456Z";
    const rawLeadTs = "2026-12-27T01:10:05.000000Z";

    const client = createMockClient({
      getWatch: vi.fn(async () =>
        makeMissionFixture({
          selected: "lead",
          decisions: [
            {
              timestamp: rawDecisionTs,
              role: "lead",
              what: "Dispatched wave 1",
              why: "Ready",
              result: "ok",
            },
          ],
          events: [
            {
              timestamp: rawEventTs,
              role_kind: "worker",
              role_name: "coder-1",
              kind: "DONE",
              summary: "Finished",
            },
          ],
          lead: {
            running: true,
            harness: "claude",
            model: "claude-opus-5-6",
            started_at: rawLeadTs,
            output: ["lead running"],
          },
        }),
      ),
    });

    render(<App initialToken="tok" clientOverride={client} />);

    // Decisions tab: no raw UTC string; <time> has dateTime and full title
    await screen.findByText(/dispatched wave 1/i);
    expect(screen.queryByText(rawDecisionTs)).not.toBeInTheDocument();
    const decisionTime = document.querySelector(`time[datetime="2026-12-27T01:18:43.837Z"]`);
    expect(decisionTime).not.toBeNull();
    expect(decisionTime?.getAttribute("title")).toMatch(/2026/);
    expect(decisionTime?.textContent).not.toContain("T01:18:43");

    // Events tab: no raw UTC string; <time> has dateTime and full title
    await user.click(screen.getByRole("button", { name: /^events \(/i }));
    expect(screen.queryByText(rawEventTs)).not.toBeInTheDocument();
    const eventTime = document.querySelector(`time[datetime="2026-12-27T01:20:15.123Z"]`);
    expect(eventTime).not.toBeNull();
    expect(eventTime?.getAttribute("title")).toMatch(/2026/);

    // Lead Started value in LiveAgentCard: rendered as <time>, never raw UTC string
    expect(screen.queryByText(rawLeadTs)).not.toBeInTheDocument();
    const leadTime = document.querySelector(`time[datetime="2026-12-27T01:10:05.000Z"]`);
    expect(leadTime).not.toBeNull();
    expect(leadTime?.getAttribute("title")).toMatch(/2026/);
  });

  it("shows Finish blockers without raw JSON and requires explicit click for outside_paths override (finish-error-is-raw-json)", async () => {
    const user = userEvent.setup();
    let call = 0;
    const finishMission = vi.fn(async () => {
      call += 1;
      if (call === 1) {
        throw new ApiError("Finish blocked by integrity gate.", 422, {
          blockers: ["G3 integrity failed: 2 files changed outside allowed paths."],
          outsidePaths: ["docs/guide.md", "scripts/release.sh"],
          gates: { G3: { passed: false, raw_debug: "SHOULD_NOT_APPEAR" } },
        });
      }
      return { ok: true as const, gates: {}, result: {} };
    });

    const client = createMockClient({ finishMission });
    render(<App initialToken="tok" clientOverride={client} />);

    // Open Gates view and click Finish mission
    await user.click(await screen.findByRole("button", { name: /^gates/i }));
    const gatesPanel = screen.getByRole("heading", { name: /finish gates/i }).closest("section")!;
    await user.click(within(gatesPanel).getByRole("button", { name: /finish mission/i }));

    // Blockers shown once (no duplicate alert, no raw gate JSON)
    const alerts = await screen.findAllByRole("alert");
    expect(alerts).toHaveLength(1);
    expect(alerts[0]!.textContent).toContain(
      "G3 integrity failed: 2 files changed outside allowed paths.",
    );
    expect(alerts[0]!.textContent).not.toContain("SHOULD_NOT_APPEAR");
    expect(alerts[0]!.textContent).toContain("docs/guide.md");
    expect(alerts[0]!.textContent).toContain("scripts/release.sh");
    expect(alerts[0]!.textContent).toMatch(/widens what the integrity gate accepts/i);

    // First call did NOT send allowed_prefixes
    expect(finishMission).toHaveBeenCalledWith("web-fix-token-race-1a2b3c4d");

    // Clicking explicit override sends outside_paths as allowed_prefixes
    await user.click(within(alerts[0]!).getByRole("button", { name: /allow these paths and finish/i }));
    await waitFor(() => expect(finishMission).toHaveBeenCalledTimes(2));
    expect(finishMission).toHaveBeenLastCalledWith("web-fix-token-race-1a2b3c4d", [
      "docs/guide.md",
      "scripts/release.sh",
    ]);
  });

  it("lets reviewers enter an optional replay command for commandless VERIFIED claims (commandless-claims)", async () => {
    const user = userEvent.setup();
    const approveWorker = vi.fn(async () => ({
      ok: true as const,
      merged_sha: "abc1234",
      verified: ["c-manual"],
      skipped_claims: [],
      resolved: ["coder-1"],
    }));
    const client = createMockClient({
      getWatch: vi.fn(async () =>
        makeMissionFixture({
          tasks: [
            makeReviewTaskFixture({
              claims: [
                {
                  id: "c-manual",
                  summary: "Verified manually",
                  verdict: "VERIFIED",
                  replay: "pending",
                  command: null,
                },
              ],
            }),
          ],
        }),
      ),
      approveWorker,
    });

    render(<App initialToken="tok" clientOverride={client} />);
    await user.click(await screen.findByRole("button", { name: /fix token race in session store/i }));
    const card = await screen.findByTestId("review-card-coder-1");

    // Initially warns about skipping c-manual and hides unsandboxed warning
    expect(within(card).getByRole("note").textContent).toContain("c-manual");
    expect(within(card).queryByText(/run unsandboxed on this computer/i)).not.toBeInTheDocument();

    // Typing a command removes the skip warning, reveals unsandboxed note, and submits claim_commands
    const optionalInput = within(card).getByLabelText(/optional command for claim c-manual/i);
    await user.type(optionalInput, "pytest -q tests/test_manual.py");
    expect(within(card).queryByRole("note")).not.toBeInTheDocument();
    expect(within(card).getByText(/run unsandboxed on this computer/i)).toBeInTheDocument();

    await user.click(within(card).getByRole("button", { name: /^approve$/i }));
    await waitFor(() => {
      expect(approveWorker).toHaveBeenCalledWith(
        expect.objectContaining({
          claim_commands: { "c-manual": "pytest -q tests/test_manual.py" },
        }),
      );
    });
  });

  it("uses natural empty-lane wording and disambiguates duplicate mission names in the sidebar (small things)", async () => {
    const client = createMockClient({
      getWatch: vi.fn(async () =>
        makeMissionFixture({
          tasks: [],
          history: [
            "web-fix-token-race-1a2b3c4d",
            "web-fix-token-race-9f8e7d6c",
            "web-prior-audit-55556666",
          ],
        }),
      ),
    });

    render(<App initialToken="tok" clientOverride={client} />);

    // Natural empty-lane copy (no "in in progress" or "in to do")
    expect(await screen.findByText("No tasks in progress.")).toBeInTheDocument();
    expect(screen.getByText("No tasks to do.")).toBeInTheDocument();
    expect(screen.queryByText(/in in progress/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/in to do/i)).not.toBeInTheDocument();

    // Sidebar distinguishes duplicate mission labels with short IDs
    const sidebar = document.getElementById("workspace-sidebar")!;
    expect(within(sidebar).getByText("1a2b3c4d")).toBeInTheDocument();
    expect(within(sidebar).getByText("9f8e7d6c")).toBeInTheDocument();
    expect(within(sidebar).queryByText("55556666")).not.toBeInTheDocument();
  });
});
