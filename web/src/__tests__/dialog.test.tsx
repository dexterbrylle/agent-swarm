import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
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

    // Lead tab is active by default
    expect(screen.getByText(/launching confirms this mission/i)).toBeInTheDocument();

    // Unavailable codex CLI is disabled and shows its reason
    const codexBtn = screen.getByRole("button", { name: /codex/i });
    expect(codexBtn).toBeDisabled();
    expect(
      screen.getByText(/codex sandbox denies network to child processes/i),
    ).toBeInTheDocument();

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

    // Confirmation notice reflects entered budget
    expect(screen.getByText(/max spend \$12\.50/i)).toBeInTheDocument();
    expect(screen.getByText(/max spawns 6/i)).toBeInTheDocument();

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

    await user.click(screen.getByRole("tab", { name: /custom wave/i }));

    // First worker defaults to scout (can_write: false), second defaults to worker (can_write: true)
    expect(screen.getByText("Profile scout is read-only.")).toBeInTheDocument();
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
});
