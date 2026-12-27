import { useEffect, useRef, type RefObject } from "react";
import { disambiguateMissionLabels } from "../format";
import type { SetupInfo, SidebarSection } from "../types";
import { useFocusTrap } from "./useFocusTrap";

interface SidebarProps {
  readonly setup: SetupInfo | null;
  readonly section: SidebarSection;
  readonly onSelectSection: (section: SidebarSection) => void;
  readonly history: readonly string[];
  readonly selectedMission: string;
  readonly activeMissionId: string | null;
  readonly onSelectMission: (missionId: string) => void;
  readonly reviewCount: number;
  readonly agentCount: number;
  readonly branchCount: number;
  readonly gatesSummary: string;
  readonly isMobile: boolean;
  readonly mobileOpen: boolean;
  readonly onCloseMobile: () => void;
  readonly returnFocusRef?: RefObject<HTMLButtonElement | null>;
}

const NAV_ITEMS: readonly { readonly id: SidebarSection; readonly label: string }[] = [
  { id: "tasks", label: "Tasks" },
  { id: "agents", label: "Agents" },
  { id: "codebase", label: "Codebase" },
  { id: "gates", label: "Gates" },
];

export function Sidebar({
  setup,
  section,
  onSelectSection,
  history,
  selectedMission,
  activeMissionId,
  onSelectMission,
  reviewCount,
  agentCount,
  branchCount,
  gatesSummary,
  isMobile,
  mobileOpen,
  onCloseMobile,
  returnFocusRef,
}: SidebarProps) {
  const sidebarRef = useRef<HTMLElement | null>(null);
  const wasMobileOpenRef = useRef(false);
  const isMobileHidden = isMobile && !mobileOpen;

  useFocusTrap(isMobile && mobileOpen, sidebarRef, onCloseMobile);

  useEffect(() => {
    const el = sidebarRef.current;
    if (!el) {
      return;
    }
    el.inert = isMobileHidden;
    if (isMobileHidden) {
      el.setAttribute("inert", "");
    } else {
      el.removeAttribute("inert");
    }
  }, [isMobileHidden]);

  useEffect(() => {
    if (wasMobileOpenRef.current && !mobileOpen && isMobile) {
      returnFocusRef?.current?.focus();
    }
    wasMobileOpenRef.current = mobileOpen;
  }, [mobileOpen, isMobile, returnFocusRef]);

  function badgeFor(id: SidebarSection): { text: string; amber: boolean } | null {
    switch (id) {
      case "tasks":
        return reviewCount > 0 ? { text: String(reviewCount), amber: true } : null;
      case "agents":
        return agentCount > 0 ? { text: String(agentCount), amber: false } : null;
      case "codebase":
        return branchCount > 0 ? { text: String(branchCount), amber: false } : null;
      case "gates":
        return gatesSummary ? { text: gatesSummary, amber: false } : null;
    }
  }

  const missionIds = Array.from(
    new Set([selectedMission, ...history].filter((id) => id.length > 0)),
  );
  const missionLabels = disambiguateMissionLabels(missionIds);
  const itemTabIndex = isMobileHidden ? -1 : undefined;

  return (
    <>
      {mobileOpen && (
        <div
          className="mobile-backdrop"
          aria-hidden="true"
          onClick={onCloseMobile}
        />
      )}
      <aside
        id="workspace-sidebar"
        ref={sidebarRef}
        className={`sidebar${mobileOpen ? " open" : ""}`}
        aria-label="Workspace navigation"
        aria-hidden={isMobileHidden || undefined}
      >
        <div className="sidebar-brand">
          <img src="/scout.svg" alt="" width={22} height={22} />
          <div className="sidebar-brand-text">
            <span className="sidebar-brand-name">Agent Swarm</span>
            <span className="sidebar-brand-sub" title={setup?.project ?? ""}>
              {setup?.project || "Local workspace"}
            </span>
          </div>
        </div>

        <div className="sidebar-scroll">
          <div>
            <h2 className="sidebar-group-title">Workspace</h2>
            <nav className="sidebar-nav" aria-label="Views">
              {NAV_ITEMS.map((item) => {
                const badge = badgeFor(item.id);
                return (
                  <button
                    key={item.id}
                    type="button"
                    className="sidebar-item"
                    tabIndex={itemTabIndex}
                    aria-current={section === item.id ? "page" : undefined}
                    onClick={() => {
                      onSelectSection(item.id);
                      onCloseMobile();
                    }}
                  >
                    <span className="sidebar-item-label">{item.label}</span>
                    {badge && (
                      <span
                        className={`sidebar-badge${badge.amber ? " sidebar-badge-amber" : ""}`}
                      >
                        {badge.text}
                      </span>
                    )}
                  </button>
                );
              })}
            </nav>
          </div>

          <div>
            <h2 className="sidebar-group-title">Missions</h2>
            <nav className="sidebar-nav" aria-label="Missions">
              <button
                type="button"
                className="sidebar-item"
                tabIndex={itemTabIndex}
                aria-current={selectedMission === "" ? "true" : undefined}
                onClick={() => {
                  onSelectMission("");
                  onCloseMobile();
                }}
              >
                <span className="sidebar-item-label">Current mission</span>
              </button>
              {missionIds.map((id) => {
                const isSelected = selectedMission === id || (selectedMission === "" && activeMissionId === id);
                const display = missionLabels[id] ?? { label: id, disambiguator: null };
                return (
                  <button
                    key={id}
                    type="button"
                    className="sidebar-item"
                    tabIndex={itemTabIndex}
                    title={id}
                    aria-current={isSelected && selectedMission === id ? "true" : undefined}
                    onClick={() => {
                      onSelectMission(id);
                      onCloseMobile();
                    }}
                  >
                    <span className="sidebar-item-label">{display.label}</span>
                    {display.disambiguator && (
                      <span className="sidebar-badge mono">{display.disambiguator}</span>
                    )}
                  </button>
                );
              })}
              {missionIds.length === 0 && (
                <p className="text-muted" style={{ padding: "4px 8px", fontSize: "12px" }}>
                  No missions yet
                </p>
              )}
            </nav>
          </div>
        </div>

        <div className="sidebar-footer">
          <span className="status-dot" aria-hidden="true" />
          <span className="sidebar-footer-text mono" title={setup?.branch ?? ""}>
            {setup?.is_git_repo
              ? `${setup.branch ?? "detached"}${setup.dirty ? " (dirty)" : ""}`
              : "No git repository"}
          </span>
        </div>
      </aside>
    </>
  );
}
