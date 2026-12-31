import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { DiffDrawer } from "../components/DiffDrawer";
import { NewSwarmDialog } from "../components/NewSwarmDialog";
import { makeOptionsFixture, makeSetupFixture } from "./fixtures";

describe("NewSwarmDialog", () => {
  it("submits Autonomous lead payload, displays confirmation/budget, and disables unavailable CLIs with reason", async () => {
    const user = userEvent.setup();
    const onSubmit = vi.fn(async () => ({ mission: "web-lead-11112222", errors: [] }));
    const onStarted = vi.fn();
    const onClose = vi.fn();

    render(
      <NewSwarmDialog
        open={true}
        setup={makeSetupFixture()}
        options={makeOptionsFixture()}
        optionsError={null}
        onLoadOptions={vi.fn(async () => {})}
        onSubmit={onSubmit}
        onStarted={onStarted}
        onClose={onClose}
      />,
    );

    // Lead tab is active by default, shows real default_budget limits in confirmation and placeholders (no amber)
    const confirmHeading = screen.getByText(/launching confirms this mission/i);
    expect(confirmHeading).toBeInTheDocument();
    const confirmBanner = confirmHeading.closest(".banner")!;
    expect(confirmBanner.className).not.toContain("banner-amber");
    expect(confirmBanner.textContent).not.toMatch(/default mission limits apply/i);
    expect(confirmBanner.textContent).toContain("Max spend $25.00");
    expect(confirmBanner.textContent).toContain("Max tokens 40.0M");
    expect(confirmBanner.textContent).toContain("Max spawns 20");
    expect(confirmBanner.textContent).toContain("Max waves 4");
    expect(confirmBanner.textContent).toContain("Wall timeout 1800s");

    expect(screen.getByLabelText(/max usd/i)).toHaveAttribute("placeholder", "25");
    expect(screen.getByLabelText(/max tokens/i)).toHaveAttribute("placeholder", "40000000");
    expect(screen.getByLabelText(/max spawns/i)).toHaveAttribute("placeholder", "20");
    expect(screen.getByLabelText(/max waves/i)).toHaveAttribute("placeholder", "4");
    expect(screen.getByLabelText(/wall timeout/i)).toHaveAttribute("placeholder", "1800");

    // Unavailable codex CLI is disabled and shows its reason in neutral (non-amber) style
    const codexBtn = screen.getByRole("button", { name: /codex/i });
    expect(codexBtn).toBeDisabled();
    const codexReason = screen.getByText(/codex sandbox denies network to child processes/i);
    expect(codexReason).toBeInTheDocument();
    expect(codexReason.className).not.toContain("text-amber");
    expect(codexReason.className).toContain("lead-option-reason");
    expect(codexReason.textContent).toMatch(/^Unavailable/);

    // Switch to pi lead
    await user.click(screen.getByRole("button", { name: /\bpi\b/i }));

    await user.type(screen.getByLabelText(/^objective$/i), "Build cockpit");
    await user.type(screen.getByLabelText(/done predicate/i), "Vitest and build pass");
    await user.selectOptions(screen.getByLabelText(/playbook/i), "investigate");
    await user.type(screen.getByLabelText(/initial checklist items/i), "check-a\ncheck-b");
    await user.type(screen.getByLabelText(/test command/i), "npm test");
    await user.type(screen.getByLabelText(/held-out paths/i), "tests/a.py, tests/b.py");
    await user.type(screen.getByLabelText(/max usd/i), "12.5");
    await user.type(screen.getByLabelText(/max spawns/i), "6");

    // Confirmation notice reflects entered overrides while keeping remaining defaults
    expect(confirmBanner.textContent).toContain("Max spend $12.50");
    expect(confirmBanner.textContent).toContain("Max tokens 40.0M");
    expect(confirmBanner.textContent).toContain("Max spawns 6");
    expect(confirmBanner.textContent).toContain("Max waves 4");
    expect(confirmBanner.textContent).toContain("Wall timeout 1800s");

    await user.click(screen.getByRole("button", { name: /confirm and start lead/i }));

    await waitFor(() => expect(onSubmit).toHaveBeenCalledTimes(1));
    expect(onSubmit).toHaveBeenCalledWith({
      mode: "lead",
      objective: "Build cockpit",
      done: "Vitest and build pass",
      lead: "pi",
      playbook: "investigate",
      checks: ["check-a", "check-b"],
      test: "npm test",
      held_out: ["tests/a.py", "tests/b.py"],
      budget: {
        max_usd: 12.5,
        max_spawns: 6,
      },
    });
    expect(onStarted).toHaveBeenCalledWith({ mission: "web-lead-11112222", errors: [] });
  });

  it("submits Custom wave payload and disables edit access with write_error when can_write is false", async () => {
    const user = userEvent.setup();
    const onSubmit = vi.fn(async () => ({ mission: "web-wave-33334444", errors: [] }));

    render(
      <NewSwarmDialog
        open={true}
        setup={makeSetupFixture()}
        options={makeOptionsFixture()}
        optionsError={null}
        onLoadOptions={vi.fn(async () => {})}
        onSubmit={onSubmit}
        onStarted={vi.fn()}
        onClose={vi.fn()}
      />,
    );

    await user.click(screen.getByRole("button", { name: /custom wave/i }));

    // Wave tab also shows real default_budget placeholders and confirmation text (non-amber)
    const waveConfirmBanner = screen.getByText(/launching confirms this mission/i).closest(".banner")!;
    expect(waveConfirmBanner.className).not.toContain("banner-amber");
    expect(waveConfirmBanner.textContent).not.toMatch(/default mission limits apply/i);
    expect(waveConfirmBanner.textContent).toContain("Max spend $25.00");
    expect(waveConfirmBanner.textContent).toContain("Max tokens 40.0M");
    expect(waveConfirmBanner.textContent).toContain("Max spawns 20");
    expect(waveConfirmBanner.textContent).toContain("Max waves 4");
    expect(waveConfirmBanner.textContent).toContain("Wall timeout 1800s");
    expect(screen.getByLabelText(/max usd/i)).toHaveAttribute("placeholder", "25");

    // First worker defaults to scout (can_write: false), second defaults to worker (can_write: true)
    const writeNote = screen.getByText("Profile scout is read-only.");
    expect(writeNote).toBeInTheDocument();
    expect(writeNote.className).not.toContain("text-amber");
    const checkboxes = screen.getAllByRole("checkbox", {
      name: /allow edit access in a separate git worktree/i,
    });
    expect(checkboxes).toHaveLength(2);
    expect(checkboxes[0]).toBeDisabled();
    expect(checkboxes[1]).toBeEnabled();

    await user.type(screen.getByLabelText(/^objective$/i), "Ship feature");
    await user.type(screen.getByLabelText(/done predicate/i), "All tests pass");

    const assignments = screen.getAllByLabelText(/assignment/i);
    await user.type(assignments[0]!, "Inspect existing code");
    await user.type(assignments[1]!, "Implement patch");
    await user.click(checkboxes[1]!);

    await user.type(screen.getByLabelText(/max tokens/i), "250000");

    await user.click(screen.getByRole("button", { name: /start wave/i }));

    await waitFor(() => expect(onSubmit).toHaveBeenCalledTimes(1));
    expect(onSubmit).toHaveBeenCalledWith({
      mode: "wave",
      objective: "Ship feature",
      done: "All tests pass",
      workers: [
        {
          role: "scout",
          task: "Inspect existing code",
          profile: "scout",
          provider: "anthropic",
          write: false,
        },
        {
          role: "worker-1",
          task: "Implement patch",
          profile: "worker",
          provider: "openai",
          write: true,
        },
      ],
      budget: {
        max_tokens: 250000,
      },
    });
  });

  it("tracks wave worker profile by provider/profile identity across option reloads and blocks when unavailable", async () => {
    const user = userEvent.setup();
    const onSubmit = vi.fn(async () => ({ mission: "web-wave-55556666", errors: [] }));
    const initialOptions = makeOptionsFixture();

    const { rerender } = render(
      <NewSwarmDialog
        open={true}
        setup={makeSetupFixture()}
        options={initialOptions}
        optionsError={null}
        onLoadOptions={vi.fn(async () => {})}
        onSubmit={onSubmit}
        onStarted={vi.fn()}
        onClose={vi.fn()}
      />,
    );

    await user.click(screen.getByRole("button", { name: /custom wave/i }));

    // Reorder options (worker/openai moves to index 0, scout/anthropic to index 1)
    const reordered = [initialOptions[1]!, initialOptions[0]!, initialOptions[2]!];
    rerender(
      <NewSwarmDialog
        open={true}
        setup={makeSetupFixture()}
        options={reordered}
        optionsError={null}
        onLoadOptions={vi.fn(async () => {})}
        onSubmit={onSubmit}
        onStarted={vi.fn()}
        onClose={vi.fn()}
      />,
    );

    await user.type(screen.getByLabelText(/^objective$/i), "Preserve identity");
    await user.type(screen.getByLabelText(/done predicate/i), "Matches original choices");
    const assignments = screen.getAllByLabelText(/assignment/i);
    await user.type(assignments[0]!, "Scout task");
    await user.type(assignments[1]!, "Worker task");

    // Mark scout/anthropic unavailable (installed: false) -> must warn and block submit
    const scoutUnavailable = [
      reordered[0]!,
      { ...reordered[1]!, installed: false },
      reordered[2]!,
    ];
    rerender(
      <NewSwarmDialog
        open={true}
        setup={makeSetupFixture()}
        options={scoutUnavailable}
        optionsError={null}
        onLoadOptions={vi.fn(async () => {})}
        onSubmit={onSubmit}
        onStarted={vi.fn()}
        onClose={vi.fn()}
      />,
    );

    const unavailableNote = screen.getByText(
      /previously selected profile \(scout · anthropic\) is no longer available/i,
    );
    expect(unavailableNote).toBeInTheDocument();
    expect(unavailableNote.className).not.toContain("text-amber");
    expect(screen.getByRole("button", { name: /start wave/i })).toBeDisabled();

    // Restore reordered options -> original identities remain selected and submit cleanly
    rerender(
      <NewSwarmDialog
        open={true}
        setup={makeSetupFixture()}
        options={reordered}
        optionsError={null}
        onLoadOptions={vi.fn(async () => {})}
        onSubmit={onSubmit}
        onStarted={vi.fn()}
        onClose={vi.fn()}
      />,
    );

    const submitBtn = screen.getByRole("button", { name: /start wave/i });
    expect(submitBtn).toBeEnabled();
    await user.click(submitBtn);

    await waitFor(() => expect(onSubmit).toHaveBeenCalledTimes(1));
    expect(onSubmit).toHaveBeenCalledWith({
      mode: "wave",
      objective: "Preserve identity",
      done: "Matches original choices",
      workers: [
        {
          role: "scout",
          task: "Scout task",
          profile: "scout",
          provider: "anthropic",
          write: false,
        },
        {
          role: "worker-1",
          task: "Worker task",
          profile: "worker",
          provider: "openai",
          write: false,
        },
      ],
    });
  });

  it("blocks blind retry when Start loses its response until mission history refreshes and user reconciles", async () => {
    const user = userEvent.setup();
    let attempt = 0;
    const onSubmit = vi.fn(async () => {
      attempt += 1;
      if (attempt === 1) {
        throw new TypeError("Failed to fetch");
      }
      return { mission: "web-lead-retry-9999", errors: [] };
    });

    const refreshDeferred: { resolve: ((history: readonly string[] | null) => void) | null } = {
      resolve: null,
    };
    const onRefreshHistory = vi.fn(
      () =>
        new Promise<readonly string[] | null>((resolve) => {
          refreshDeferred.resolve = resolve;
        }),
    );
    const onSelectMission = vi.fn();
    const onStarted = vi.fn();

    render(
      <NewSwarmDialog
        open={true}
        setup={makeSetupFixture()}
        options={makeOptionsFixture()}
        optionsError={null}
        history={["web-old-11111111"]}
        onLoadOptions={vi.fn(async () => {})}
        onRefreshHistory={onRefreshHistory}
        onSelectMission={onSelectMission}
        onSubmit={onSubmit}
        onStarted={onStarted}
        onClose={vi.fn()}
      />,
    );

    await user.type(screen.getByLabelText(/^objective$/i), "Launch safely");
    await user.type(screen.getByLabelText(/done predicate/i), "No duplicate missions");

    const startBtn = screen.getByRole("button", { name: /confirm and start lead/i });
    await user.click(startBtn);

    // Must warn that the mission may have started, trigger refresh, and keep Start disabled
    expect(await screen.findByText(/the mission may have started/i)).toBeInTheDocument();
    expect(onRefreshHistory).toHaveBeenCalledTimes(1);
    expect(screen.getByText(/refreshing mission list/i)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /confirm and start lead/i })).toBeDisabled();

    // Complete refresh with no new mission -> Start STILL disabled until user explicitly confirms
    refreshDeferred.resolve?.(["web-old-11111111"]);
    const confirmCheckbox = await screen.findByRole("checkbox", {
      name: /i checked the mission list and confirmed this swarm did not start/i,
    });
    expect(screen.getByRole("button", { name: /confirm and start lead/i })).toBeDisabled();

    // User checks reconciliation confirmation -> Start re-enables and retry works
    await user.click(confirmCheckbox);
    const retryBtn = screen.getByRole("button", { name: /confirm and start lead/i });
    expect(retryBtn).toBeEnabled();
    await user.click(retryBtn);

    await waitFor(() => expect(onSubmit).toHaveBeenCalledTimes(2));
    expect(onStarted).toHaveBeenCalledWith({ mission: "web-lead-retry-9999", errors: [] });
  });

  it("preserves unresolved ambiguous start attempt across dialog close and reopen (launch-ambiguous-retry)", async () => {
    const user = userEvent.setup();
    const onSubmit = vi.fn(async () => {
      throw new TypeError("Failed to fetch");
    });
    const onRefreshHistory = vi.fn(async () => ["web-old-11111111"]);
    const baseProps = {
      setup: makeSetupFixture(),
      options: makeOptionsFixture(),
      optionsError: null,
      history: ["web-old-11111111"],
      onLoadOptions: vi.fn(async () => {}),
      onRefreshHistory,
      onSelectMission: vi.fn(),
      onSubmit,
      onStarted: vi.fn(),
      onClose: vi.fn(),
    };

    const { rerender } = render(<NewSwarmDialog open={true} {...baseProps} />);

    await user.type(screen.getByLabelText(/^objective$/i), "Avoid duplicate start");
    await user.type(screen.getByLabelText(/done predicate/i), "Single mission launched");
    await user.click(screen.getByRole("button", { name: /confirm and start lead/i }));

    expect(await screen.findByText(/the mission may have started/i)).toBeInTheDocument();
    expect(
      await screen.findByRole("checkbox", {
        name: /i checked the mission list and confirmed this swarm did not start/i,
      }),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /confirm and start lead/i })).toBeDisabled();

    // Close and reopen the dialog without reconciling
    rerender(<NewSwarmDialog open={false} {...baseProps} />);
    rerender(<NewSwarmDialog open={true} {...baseProps} />);

    // Unresolved attempt warning must still be visible and Start must remain disabled
    expect(screen.getByText(/the mission may have started/i)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /confirm and start lead/i })).toBeDisabled();
    expect((screen.getByLabelText(/^objective$/i) as HTMLTextAreaElement).value).toBe(
      "Avoid duplicate start",
    );
  });

  it("shows Paths the swarm may change with default_allowed_prefixes placeholder and submits allowed_prefixes on both tabs (allowed-paths-at-launch)", async () => {
    const user = userEvent.setup();
    const onSubmit = vi.fn(async () => ({ mission: "web-scoped-11112222", errors: [] }));
    const setup = makeSetupFixture({ default_allowed_prefixes: ["src/", "tests/"] });

    const { rerender } = render(
      <NewSwarmDialog
        open={true}
        setup={setup}
        options={makeOptionsFixture()}
        optionsError={null}
        onLoadOptions={vi.fn(async () => {})}
        onSubmit={onSubmit}
        onStarted={vi.fn()}
        onClose={vi.fn()}
      />,
    );

    // Lead tab: field present with placeholder and help text
    const pathsInput = screen.getByLabelText(/paths the swarm may change/i);
    expect(pathsInput).toHaveAttribute("placeholder", "src/, tests/");
    expect(screen.getByText(/finish refuses changes elsewhere\./i)).toBeInTheDocument();

    await user.type(screen.getByLabelText(/^objective$/i), "Scoped lead");
    await user.type(screen.getByLabelText(/done predicate/i), "Only web changes");
    await user.type(pathsInput, "web/, src/asw/data/web/");
    await user.click(screen.getByRole("button", { name: /confirm and start lead/i }));

    await waitFor(() => expect(onSubmit).toHaveBeenCalledTimes(1));
    expect(onSubmit).toHaveBeenLastCalledWith(
      expect.objectContaining({
        mode: "lead",
        allowed_prefixes: ["web/", "src/asw/data/web/"],
      }),
    );

    // Reopen and switch to Custom wave tab: field also present and submits allowed_prefixes
    rerender(
      <NewSwarmDialog
        open={true}
        setup={setup}
        options={makeOptionsFixture()}
        optionsError={null}
        onLoadOptions={vi.fn(async () => {})}
        onSubmit={onSubmit}
        onStarted={vi.fn()}
        onClose={vi.fn()}
      />,
    );
    await user.click(screen.getByRole("button", { name: /custom wave/i }));
    const wavePathsInput = screen.getByLabelText(/paths the swarm may change/i);
    expect(wavePathsInput).toHaveAttribute("placeholder", "src/, tests/");
    expect(screen.getByText(/finish refuses changes elsewhere\./i)).toBeInTheDocument();

    await user.type(screen.getByLabelText(/^objective$/i), "Scoped wave");
    await user.type(screen.getByLabelText(/done predicate/i), "Only api changes");
    const assignments = screen.getAllByLabelText(/assignment/i);
    await user.type(assignments[0]!, "Inspect api");
    await user.type(assignments[1]!, "Patch api");
    await user.type(wavePathsInput, "src/api/, tests/api/");
    await user.click(screen.getByRole("button", { name: /start wave/i }));

    await waitFor(() => expect(onSubmit).toHaveBeenCalledTimes(2));
    expect(onSubmit).toHaveBeenLastCalledWith(
      expect.objectContaining({
        mode: "wave",
        allowed_prefixes: ["src/api/", "tests/api/"],
      }),
    );
  });

  it("uses a named group of pressed buttons for mode and clears old errors on switch", async () => {
    const user = userEvent.setup();
    render(
      <NewSwarmDialog
        open={true}
        setup={makeSetupFixture()}
        options={makeOptionsFixture()}
        optionsError={null}
        onLoadOptions={vi.fn(async () => {})}
        onSubmit={vi.fn(async () => ({ mission: "m", errors: [] }))}
        onStarted={vi.fn()}
        onClose={vi.fn()}
      />,
    );

    const group = screen.getByRole("group", { name: /launch mode/i });
    expect(group).toBeInTheDocument();
    expect(screen.queryByRole("tab")).not.toBeInTheDocument();
    const leadBtn = screen.getByRole("button", { name: /autonomous lead/i });
    const waveBtn = screen.getByRole("button", { name: /custom wave/i });
    expect(leadBtn).toHaveAttribute("aria-pressed", "true");
    expect(waveBtn).toHaveAttribute("aria-pressed", "false");

    await user.type(screen.getByLabelText(/^objective$/i), " ");
    await user.type(screen.getByLabelText(/done predicate/i), " ");
    await user.click(screen.getByRole("button", { name: /confirm and start lead/i }));
    expect(await screen.findByText(/enter both an objective and a done predicate/i)).toBeInTheDocument();
    await user.click(waveBtn);
    expect(screen.queryByText(/enter both an objective and a done predicate/i)).not.toBeInTheDocument();
    expect(waveBtn).toHaveAttribute("aria-pressed", "true");
    expect(leadBtn).toHaveAttribute("aria-pressed", "false");
  });

  it("stays open on Escape and on the native cancel event while submitting", async () => {
    const user = userEvent.setup();
    let finish = () => {};
    const onSubmit = vi.fn(
      () =>
        new Promise<{ mission: string; errors: [] }>((resolve) => {
          finish = () => resolve({ mission: "m", errors: [] });
        }),
    );
    const onClose = vi.fn();
    render(
      <NewSwarmDialog
        open={true}
        setup={makeSetupFixture()}
        options={makeOptionsFixture()}
        optionsError={null}
        onLoadOptions={vi.fn(async () => {})}
        onSubmit={onSubmit}
        onStarted={vi.fn()}
        onClose={onClose}
      />,
    );
    await user.type(screen.getByLabelText(/^objective$/i), "Ship it");
    await user.type(screen.getByLabelText(/done predicate/i), "Tests pass");
    await user.click(screen.getByRole("button", { name: /confirm and start lead/i }));
    await waitFor(() => expect(onSubmit).toHaveBeenCalledTimes(1));

    fireEvent.keyDown(document, { key: "Escape" });
    fireEvent(screen.getByRole("dialog"), new Event("cancel", { cancelable: true }));
    expect(onClose).not.toHaveBeenCalled();

    // Once the launch has answered, Escape closes again.
    await act(async () => finish());
    fireEvent.keyDown(document, { key: "Escape" });
    expect(onClose).toHaveBeenCalled();
  });

  it("opens as a native modal dialog with scroll lock, returns focus, and Escape closes only the top one", async () => {
    const trigger = document.createElement("button");
    trigger.textContent = "Open";
    document.body.appendChild(trigger);
    trigger.focus();
    const onCloseNew = vi.fn();
    const onCloseDiff = vi.fn();
    const base = {
      setup: makeSetupFixture(),
      options: makeOptionsFixture(),
      optionsError: null,
      onLoadOptions: vi.fn(async () => {}),
      onSubmit: vi.fn(async () => ({ mission: "m", errors: [] })),
      onStarted: vi.fn(),
      onClose: onCloseNew,
    };
    const { rerender, unmount } = render(<NewSwarmDialog open={false} {...base} />);
    rerender(<NewSwarmDialog open={true} {...base} />);
    const dialog = screen.getByRole("dialog") as HTMLDialogElement;
    expect(dialog.tagName).toBe("DIALOG");
    expect(dialog).toHaveAttribute("open");
    expect(document.body.style.overflow).toBe("hidden");
    expect(document.documentElement.style.overflow).toBe("hidden");

    // Focus has to be inside a dialog, or closing it proves nothing about where focus goes back to.
    const objective = screen.getByLabelText(/^objective$/i);
    objective.focus();

    // DiffDrawer opened second sits on top; Escape closes only it.
    const diffOnClose = onCloseDiff;
    const { rerender: rerenderDiff } = render(
      <DiffDrawer
        open={true}
        role="w"
        loading={true}
        error={null}
        diff={null}
        onRetry={vi.fn()}
        onClose={diffOnClose}
      />,
    );
    const dialogs = screen.getAllByRole("dialog");
    const diffDialog = dialogs.find((el) => el.classList.contains("drawer-dialog"))!;
    expect(diffDialog).toHaveAttribute("aria-busy", "true");
    fireEvent.keyDown(document, { key: "Escape" });
    expect(diffOnClose).toHaveBeenCalledTimes(1);
    expect(onCloseNew).not.toHaveBeenCalled();

    screen.getByRole("button", { name: /close diff/i }).focus();
    rerenderDiff(
      <DiffDrawer
        open={false}
        role="w"
        loading={false}
        error={null}
        diff={null}
        onRetry={vi.fn()}
        onClose={diffOnClose}
      />,
    );
    expect(document.body.style.overflow).toBe("hidden");
    expect(document.activeElement).toBe(objective);
    fireEvent.keyDown(document, { key: "Escape" });
    expect(onCloseNew).toHaveBeenCalledTimes(1);
    rerender(<NewSwarmDialog open={false} {...base} />);
    expect(document.body.style.overflow).toBe("");
    expect(document.activeElement).toBe(trigger);
    trigger.remove();
    unmount();
  });
});
