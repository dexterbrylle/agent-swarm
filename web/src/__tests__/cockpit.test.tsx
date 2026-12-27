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
    await user.click(approveBtn);

    // Shows progress and disables to prevent double-click
    expect(within(card).getByRole("button", { name: /approving/i })).toBeDisabled();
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
});
