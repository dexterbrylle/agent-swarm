import { useEffect, useRef, useState, type RefObject } from "react";
import { formatLocalTime } from "../format";
import type { ConnectionState, SidebarSection } from "../types";

export function CopySessionLinkControl({
  onCopySessionLink,
  getPrivateSessionLink,
  className,
  tabIndex,
}: {
  readonly onCopySessionLink: () => Promise<boolean>;
  readonly getPrivateSessionLink?: () => string | null;
  readonly className?: string;
  readonly tabIndex?: number | undefined;
}) {
  const [copyState, setCopyState] = useState<"idle" | "copied" | "fallback">("idle");
  const [fallbackUrl, setFallbackUrl] = useState<string | null>(null);
  const timerRef = useRef<number | null>(null);
  const inputRef = useRef<HTMLInputElement | null>(null);

  useEffect(() => {
    return () => {
      if (timerRef.current !== null) {
        window.clearTimeout(timerRef.current);
      }
    };
  }, []);

  useEffect(() => {
    if (copyState === "fallback") {
      inputRef.current?.focus();
      inputRef.current?.select();
    }
  }, [copyState]);

  async function handleCopy() {
    if (timerRef.current !== null) {
      window.clearTimeout(timerRef.current);
      timerRef.current = null;
    }
    const ok = await onCopySessionLink();
    if (ok) {
      setFallbackUrl(null);
      setCopyState("copied");
      timerRef.current = window.setTimeout(() => {
        timerRef.current = null;
        setCopyState("idle");
      }, 2000);
      return;
    }
    const url = getPrivateSessionLink?.() ?? null;
    if (url) {
      setFallbackUrl(url);
      setCopyState("fallback");
    } else {
      setCopyState("idle");
    }
  }

  return (
    <div className={`copy-link-control${className ? ` ${className}` : ""}`}>
      <button type="button" tabIndex={tabIndex} onClick={handleCopy}>
        {copyState === "copied" ? "Session link copied" : "Copy private session link"}
      </button>
      {copyState === "fallback" && fallbackUrl && (
        <div className="copy-link-fallback">
          <input
            ref={inputRef}
            type="text"
            readOnly
            aria-label="Private session link"
            value={fallbackUrl}
            onFocus={(e) => e.currentTarget.select()}
          />
          <button
            type="button"
            className="btn-ghost"
            onClick={() => {
              setFallbackUrl(null);
              setCopyState("idle");
            }}
          >
            Hide
          </button>
        </div>
      )}
    </div>
  );
}

interface TopBarProps {
  readonly project: string;
  readonly section: SidebarSection;
  readonly connection: ConnectionState;
  readonly lastUpdatedAt: string | null;
  readonly search: string;
  readonly onSearchChange: (value: string) => void;
  readonly onCopySessionLink: () => Promise<boolean>;
  readonly getPrivateSessionLink: () => string | null;
  readonly canFinish: boolean;
  readonly finishDisabled?: boolean;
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
  lastUpdatedAt,
  search,
  onSearchChange,
  onCopySessionLink,
  getPrivateSessionLink,
  canFinish,
  finishDisabled = false,
  finishing,
  onFinishMission,
  onOpenNewSwarm,
  mobileMenuOpen,
  onToggleMobileMenu,
  menuButtonRef,
}: TopBarProps) {
  const formattedUpdated = formatLocalTime(lastUpdatedAt);

  const connectionLabel =
    connection === "live"
      ? "Live"
      : connection === "stale"
        ? "Stale"
        : connection === "disconnected"
          ? "Disconnected"
          : "Connecting";

  const dotClass =
    connection === "live"
      ? "status-dot status-dot-live"
      : connection === "stale"
        ? "status-dot status-dot-wait"
        : connection === "disconnected"
          ? "status-dot status-dot-error"
          : "status-dot";

  const showSearch = section !== "gates";

  return (
    <header className="topbar">
      <div className="topbar-left">
        <button
          ref={menuButtonRef}
          type="button"
          className="menu-toggle"
          aria-expanded={mobileMenuOpen}
          aria-controls="workspace-sidebar"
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
          {formattedUpdated && (
            <span className="text-muted connection-updated">
              Last updated {formattedUpdated.text}
            </span>
          )}
        </span>
      </div>

      <div className="topbar-controls">
        {showSearch && (
          <div className="search-box">
            <label htmlFor="cockpit-search" className="sr-only">
              Search tasks, agents, branches, and events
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
        )}

        <CopySessionLinkControl
          className="topbar-copy-link"
          onCopySessionLink={onCopySessionLink}
          getPrivateSessionLink={getPrivateSessionLink}
        />

        {canFinish && (
          <button
            type="button"
            onClick={onFinishMission}
            disabled={finishing || finishDisabled}
          >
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
