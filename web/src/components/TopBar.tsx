import { useState, type RefObject } from "react";
import type { ConnectionState, SidebarSection } from "../types";

interface TopBarProps {
  readonly project: string;
  readonly section: SidebarSection;
  readonly connection: ConnectionState;
  readonly search: string;
  readonly onSearchChange: (value: string) => void;
  readonly onCopySessionLink: () => Promise<boolean>;
  readonly canFinish: boolean;
  readonly finishing: boolean;
  readonly onFinishMission: () => void;
  readonly onOpenNewSwarm: () => void;
  readonly mobileMenuOpen: boolean;
  readonly onToggleMobileMenu: () => void;
  readonly menuButtonRef?: RefObject<HTMLButtonElement | null>;
}

const SECTION_LABELS: Readonly<Record<SidebarSection, string>> = {
  tasks: "Tasks",
  agents: "Agents",
  codebase: "Codebase",
  gates: "Gates",
};

export function TopBar({
  project,
  section,
  connection,
  search,
  onSearchChange,
  onCopySessionLink,
  canFinish,
  finishing,
  onFinishMission,
  onOpenNewSwarm,
  mobileMenuOpen,
  onToggleMobileMenu,
  menuButtonRef,
}: TopBarProps) {
  const [copyState, setCopyState] = useState<"idle" | "copied" | "failed">("idle");

  async function handleCopy() {
    const ok = await onCopySessionLink();
    setCopyState(ok ? "copied" : "failed");
    window.setTimeout(() => setCopyState("idle"), 2000);
  }

  const connectionLabel =
    connection === "live"
      ? "Live"
      : connection === "disconnected"
        ? "Disconnected"
        : "Connecting";

  const dotClass =
    connection === "live"
      ? "status-dot status-dot-live"
      : connection === "disconnected"
        ? "status-dot status-dot-error"
        : "status-dot";

  return (
    <header className="topbar">
      <div className="topbar-left">
        <button
          ref={menuButtonRef}
          type="button"
          className="menu-toggle"
          aria-expanded={mobileMenuOpen}
          aria-controls="workspace-sidebar"
          aria-label="Toggle navigation"
          onClick={onToggleMobileMenu}
        >
          Menu
        </button>

        <nav className="breadcrumb" aria-label="Breadcrumb">
          <span className="breadcrumb-project" title={project}>
            {project || "Workspace"}
          </span>
          <span aria-hidden="true">/</span>
          <span className="breadcrumb-current">{SECTION_LABELS[section]}</span>
        </nav>

        <span className="connection-pill" role="status" aria-live="polite">
          <span className={dotClass} aria-hidden="true" />
          <span>{connectionLabel}</span>
        </span>
      </div>

      <div className="topbar-controls">
        <div className="search-box">
          <label htmlFor="cockpit-search" className="sr-only">
            Search tasks, roles, and events
          </label>
          <input
            id="cockpit-search"
            type="search"
            className="search-input"
            value={search}
            onChange={(e) => onSearchChange(e.target.value)}
            placeholder="Search tasks, roles..."
          />
        </div>

        <button type="button" onClick={handleCopy}>
          {copyState === "copied"
            ? "Session link copied"
            : copyState === "failed"
              ? "Copy failed"
              : "Copy private session link"}
        </button>

        {canFinish && (
          <button type="button" onClick={onFinishMission} disabled={finishing}>
            {finishing ? "Finishing..." : "Finish mission"}
          </button>
        )}

        <button type="button" className="btn-neutral-light" onClick={onOpenNewSwarm}>
          New swarm
        </button>
      </div>
    </header>
  );
}
