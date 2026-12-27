import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { App } from "../App";
import type { ApiClient } from "../api";
import {
  makeDiffFixture,
  makeMissionFixture,
  makeOptionsFixture,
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

describe("worker view focus return", () => {
  it("returns focus to worker B's button after opening A then B from the list on Close and Escape", async () => {
    const user = userEvent.setup();
    render(<App initialToken="tok" clientOverride={createMockClient()} />);

    const btnA = await screen.findByRole("button", { name: /open worker coder-1/i });
    const btnB = screen.getByRole("button", { name: /open worker scout-1/i });

    // Close button
    await user.click(btnA);
    expect(await screen.findByTestId("worker-view")).toBeInTheDocument();
    await user.click(btnB);
    expect(screen.getByRole("heading", { name: /^scout-1$/i })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /^close$/i }));
    await waitFor(() => expect(screen.queryByTestId("worker-view")).not.toBeInTheDocument());
    await waitFor(() => expect(document.activeElement).toBe(btnB));

    // Escape key
    await user.click(btnA);
    expect(await screen.findByTestId("worker-view")).toBeInTheDocument();
    await user.click(btnB);
    expect(screen.getByRole("heading", { name: /^scout-1$/i })).toBeInTheDocument();
    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByTestId("worker-view")).not.toBeInTheDocument());
    await waitFor(() => expect(document.activeElement).toBe(btnB));
  });

  it("returns focus to the switched worker's list button on Back button and popstate on phone", async () => {
    const restore = mockMatchMedia(390);
    const user = userEvent.setup();
    try {
      render(<App initialToken="tok" clientOverride={createMockClient()} />);

      const btnA = await screen.findByRole("button", { name: /open worker coder-1/i });
      const btnB = screen.getByRole("button", { name: /open worker scout-1/i });

      // Back button after switching with picker inside worker view
      await user.click(btnA);
      let view = await screen.findByTestId("worker-view");
      await user.click(
        within(within(view).getByRole("group", { name: /^workers$/i })).getByRole("button", {
          name: "scout-1",
        }),
      );
      await user.click(within(view).getByRole("button", { name: /^back$/i }));
      await waitFor(() => expect(screen.queryByTestId("worker-view")).not.toBeInTheDocument());
      await waitFor(() => expect(document.activeElement).toBe(btnB));

      // Browser Back (popstate) after switching with picker inside worker view
      await user.click(btnA);
      view = await screen.findByTestId("worker-view");
      await user.click(
        within(within(view).getByRole("group", { name: /^workers$/i })).getByRole("button", {
          name: "scout-1",
        }),
      );
      act(() => {
        window.dispatchEvent(new PopStateEvent("popstate", { state: null }));
      });
      await waitFor(() => expect(screen.queryByTestId("worker-view")).not.toBeInTheDocument());
      await waitFor(() => expect(document.activeElement).toBe(btnB));
    } finally {
      restore();
    }
  });

  it("returns focus to the list button when switching with the picker inside the worker view on Tasks and Agents", async () => {
    const user = userEvent.setup();
    render(<App initialToken="tok" clientOverride={createMockClient()} />);

    // Timeline
    const timelineA = await screen.findByRole("button", { name: /open worker coder-1/i });
    const timelineB = screen.getByRole("button", { name: /open worker scout-1/i });
    await user.click(timelineA);
    let view = await screen.findByTestId("worker-view");
    await user.click(
      within(within(view).getByRole("group", { name: /^workers$/i })).getByRole("button", {
        name: "scout-1",
      }),
    );
    await user.click(screen.getByRole("button", { name: /^close$/i }));
    await waitFor(() => expect(screen.queryByTestId("worker-view")).not.toBeInTheDocument());
    await waitFor(() => expect(document.activeElement).toBe(timelineB));

    // Agents: open coder-1 via Log, switch to scout-1 via picker -> focuses scout-1 identity button
    await user.click(screen.getByRole("button", { name: /^agents/i }));
    const logBtns = screen.getAllByRole("button", { name: /^log$/i });
    const scoutAgentBtn = screen.getByRole("button", { name: /^scout-1$/i });
    await user.click(logBtns[0]!);
    view = await screen.findByTestId("worker-view");
    await user.click(
      within(within(view).getByRole("group", { name: /^workers$/i })).getByRole("button", {
        name: "scout-1",
      }),
    );
    await user.click(screen.getByRole("button", { name: /^close$/i }));
    await waitFor(() => expect(screen.queryByTestId("worker-view")).not.toBeInTheDocument());
    await waitFor(() => expect(document.activeElement).toBe(scoutAgentBtn));
  });

  it("falls back to the section heading when the switched worker has no list button on the page", async () => {
    const user = userEvent.setup();
    const base = makeMissionFixture();
    const client = createMockClient({
      getWatch: vi.fn(async () => ({
        ...base,
        workers: [
          ...base.workers,
          {
            name: "ghost-1",
            role_kind: "worker",
            state: "done",
            animating: false,
            model: "gpt-6.2-sol",
            elapsed: "01:00",
            tokens: "1k",
            began: 10,
            ended: 70,
            harness: "codex",
            branch: "",
            verdict: "PASS",
            summary: "Not in task list",
          },
        ],
      })),
    });

    render(<App initialToken="tok" clientOverride={client} />);

    const btnA = await screen.findByRole("button", { name: /open worker coder-1/i });
    await user.click(btnA);
    const view = await screen.findByTestId("worker-view");
    await user.click(
      within(within(view).getByRole("group", { name: /^workers$/i })).getByRole("button", {
        name: "ghost-1",
      }),
    );
    await user.click(screen.getByRole("button", { name: /^close$/i }));
    await waitFor(() => expect(screen.queryByTestId("worker-view")).not.toBeInTheDocument());
    await waitFor(() =>
      expect(document.activeElement).toBe(document.getElementById("timeline-heading")),
    );
  });

  it("returns focus to the exact Agents Log button when switching directly from A to B in the list", async () => {
    const user = userEvent.setup();
    render(<App initialToken="tok" clientOverride={createMockClient()} />);

    await screen.findByRole("button", { name: /open worker coder-1/i });
    await user.click(screen.getByRole("button", { name: /^agents/i }));
    const logBtns = screen.getAllByRole("button", { name: /^log$/i });
    await user.click(logBtns[0]!);
    expect(await screen.findByTestId("worker-view")).toBeInTheDocument();
    await user.click(logBtns[1]!);
    expect(screen.getByRole("heading", { name: /^scout-1$/i })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /^close$/i }));
    await waitFor(() => expect(screen.queryByTestId("worker-view")).not.toBeInTheDocument());
    await waitFor(() => expect(document.activeElement).toBe(logBtns[1]));
  });
});
