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
  makeSetupFixture,
} from "./fixtures";

function createMockClient(overrides: Partial<ApiClient> = {}): ApiClient {
  return {
    getSetup: vi.fn(async () => makeSetupFixture()),
    getOptions: vi.fn(async () => makeOptionsFixture()),
    getWatch: vi.fn(async () => makeMissionFixture()),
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

    // Open Reap for coder-1 (launch-001) in LiveAgentCard
    const liveCard = (await screen.findByRole("heading", { name: /^coder-1$/i })).closest("section")!;
    await user.click(within(liveCard).getByRole("button", { name: /reap worker/i }));
    expect(within(liveCard).getByText(/stop and reap worker "coder-1"/i)).toBeInTheDocument();

    // Switching role to scout-1 must cancel the confirmation instead of retargeting scout-1
    await user.click(within(liveCard).getByRole("button", { name: /^scout-1$/i }));
    expect(within(liveCard).queryByRole("button", { name: /confirm reap/i })).not.toBeInTheDocument();

    // Switch back to coder-1, open Reap, then poll replaces launch-001 with launch-002
    await user.click(within(liveCard).getByRole("button", { name: /^coder-1$/i }));
    await user.click(within(liveCard).getByRole("button", { name: /reap worker/i }));
    expect(within(liveCard).getByRole("button", { name: /confirm reap/i })).toBeInTheDocument();

    currentSnapshot = {
      ...currentSnapshot,
      tasks: [
        makeReviewTaskFixture({ launch: "launch-002" }),
        ...currentSnapshot.tasks.slice(1),
      ],
    };
    act(() => {
      document.dispatchEvent(new Event("visibilitychange"));
    });

    await waitFor(() => {
      expect(within(liveCard).queryByRole("button", { name: /confirm reap/i })).not.toBeInTheDocument();
    });

    // Opening Reap again on launch-002 and confirming posts exact captured launch
    await user.click(within(liveCard).getByRole("button", { name: /reap worker/i }));
    await user.click(within(liveCard).getByRole("button", { name: /confirm reap/i }));
    await waitFor(() => {
      expect(reap).toHaveBeenCalledWith({
        mission: "web-fix-token-race-1a2b3c4d",
        role: "coder-1",
        launch: "launch-002",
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
    let currentSnapshot = makeMissionFixture();
    const client = createMockClient({
      getSetup: vi.fn(async () => makeSetupFixture({ interval: 60 })),
      getWatch: vi.fn(async () => currentSnapshot),
    });

    render(<App initialToken="tok" clientOverride={client} />);

    // Open Header Abort, InlineReviewCard Reap, and LiveAgentCard Reap
    await user.click(await screen.findByRole("button", { name: /abort mission/i }));
    expect(screen.getByRole("button", { name: /confirm abort/i })).toBeInTheDocument();

    const liveCard = screen.getByRole("heading", { name: /^coder-1$/i }).closest("section")!;
    await user.click(within(liveCard).getByRole("button", { name: /reap worker/i }));
    expect(within(liveCard).getByRole("button", { name: /confirm reap/i })).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /fix token race in session store/i }));
    const card = await screen.findByTestId("review-card-coder-1");
    await user.click(within(card).getByRole("button", { name: /reap worker/i }));
    expect(within(card).getByRole("button", { name: /confirm reap/i })).toBeInTheDocument();

    // Poll marks mission aborted and worker done -> all confirmations disappear
    currentSnapshot = makeMissionFixture({
      aborted: true,
      tasks: [
        makeReviewTaskFixture({ lane: "done", approved: true }),
        ...currentSnapshot.tasks.slice(1),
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

    const client = createMockClient({ getDiff });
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

      const menuBtn = await screen.findByRole("button", { name: /toggle navigation/i });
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
});
