import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  ApiError,
  buildPrivateSessionLink,
  clearSessionToken,
  createApiClient,
  initSessionToken,
  type ApiClient,
} from "./api";
import { assignMissionCharacters } from "./characters";
import { ActivityFeedCard } from "./components/ActivityFeedCard";
import { ConfirmInline } from "./components/ConfirmInline";
import { DiffDrawer } from "./components/DiffDrawer";
import type { ReviewDraft } from "./components/InlineReviewCard";
import { MetricsStrip } from "./components/MetricsStrip";
import { NewSwarmDialog } from "./components/NewSwarmDialog";
import {
  AgentsView,
  CodebaseView,
  EmptyMissionScreen,
  ErrorStateScreen,
  FinishErrorBanner,
  GatesView,
  NoTokenScreen,
  WaitingMissionScreen,
} from "./components/SecondaryViews";
import { Sidebar } from "./components/Sidebar";
import { TaskTimeline, type TaskFocusRequest } from "./components/TaskTimeline";
import { TopBar } from "./components/TopBar";
import { WaitBreakdownCard } from "./components/WaitBreakdownCard";
import { WorkerView } from "./components/WorkerView";
import {
  buildInitialClaimCommands,
  captureReviewBaseline,
  detectReviewChanges,
  hasWorkerNamedLead,
  inspectHiddenCommandChars,
  isClaimMissingCommand,
  isConfirmationTargetValid,
  isMissionActionable,
  isTaskReviewActionable,
  isTerminalWorkerDetail,
  isUnmergedTargetMissing,
  reconcileClaimCommands,
  resolveShownWorkerRole,
  taskScopeKey,
  type AbortMissionTarget,
  type ReapLeadTarget,
  type ReapWorkerTarget,
} from "./format";
import type {
  ChecklistResolutionDraft,
  ConnectionState,
  DiffPayload,
  FinishErrorInfo,
  SetupInfo,
  SidebarSection,
  StartRequest,
  StartResponse,
  TaskRow,
  ViewMode,
  WatchMission,
  WatchSnapshot,
  WorkerDetail,
  WorkerOption,
} from "./types";

const WATCH_TIMEOUT_MS = 10_000;

interface AppProps {
  readonly initialToken?: string | null;
  readonly clientOverride?: ApiClient;
  readonly watchTimeoutMs?: number;
}

interface SnapshotRecord {
  readonly snapshot: WatchSnapshot;
  readonly requestedMission: string;
  readonly requestedRole: string | null;
}

function createInitialDraft(task: TaskRow, missionId: string): ReviewDraft {
  return {
    baseline: captureReviewBaseline(task, missionId),
    claimCommands: buildInitialClaimCommands(task),
    conflictResolutions: {},
    confirmedHiddenCommands: {},
    observedDiffHeadSha: null,
    ignoredFiles: [],
    acceptIgnored: false,
    why: "",
    feedbackOpen: false,
    feedback: "",
    provider: "",
    profile: "",
    error: null,
  };
}

function detectViewport(maxWidth: number): boolean {
  if (typeof window === "undefined") {
    return false;
  }
  if (typeof window.matchMedia === "function") {
    return window.matchMedia(`(max-width: ${maxWidth}px)`).matches;
  }
  return window.innerWidth <= maxWidth;
}

function isAuthExpiredError(err: unknown): boolean {
  return err instanceof ApiError && err.status === 403;
}

function focusSectionHeading(section: SidebarSection): void {
  const idMap: Readonly<Record<SidebarSection, string>> = {
    tasks: "timeline-heading",
    agents: "agents-view-heading",
    codebase: "worker-branches-heading",
    gates: "gates-panel-heading",
  };
  document.getElementById(idMap[section])?.focus();
}

function findWorkerListButton(role: string): HTMLButtonElement | null {
  const buttons = document.querySelectorAll<HTMLButtonElement>(
    ".row-author-btn, .board-worker-btn, .worker-identity-btn",
  );
  const ariaLabel = `Open worker ${role}`;
  let leadFallback: HTMLButtonElement | null = null;
  for (const btn of buttons) {
    if (btn.classList.contains("worker-identity-btn")) {
      const label = btn.querySelector("strong")?.textContent?.trim();
      if (label === role) {
        return btn;
      }
      if (role === "lead" && label === "Autonomous lead") {
        leadFallback = btn;
      }
    } else if (btn.getAttribute("aria-label") === ariaLabel) {
      return btn;
    }
  }
  return leadFallback;
}

interface PageScrollLockState {
  count: number;
  htmlOverflow: string;
  bodyOverflow: string;
  htmlPaddingRight: string;
  bodyPaddingRight: string;
}

const DIALOG_SCROLL_LOCK = "__aswDialogScrollLock";

// Shares the ref-counted lock used by DiffDrawer and NewSwarmDialog.
function acquirePageScrollLock(): () => void {
  const holder = window as unknown as Record<string, unknown>;
  let state = holder[DIALOG_SCROLL_LOCK] as PageScrollLockState | undefined;
  if (!state) {
    state = {
      count: 0,
      htmlOverflow: "",
      bodyOverflow: "",
      htmlPaddingRight: "",
      bodyPaddingRight: "",
    };
    holder[DIALOG_SCROLL_LOCK] = state;
  }
  const lock = state;
  if (lock.count === 0) {
    lock.htmlOverflow = document.documentElement.style.overflow;
    lock.bodyOverflow = document.body.style.overflow;
    lock.htmlPaddingRight = document.documentElement.style.paddingRight;
    lock.bodyPaddingRight = document.body.style.paddingRight;
    document.documentElement.style.overflow = "hidden";
    document.body.style.overflow = "hidden";
  }
  lock.count += 1;
  let released = false;
  return () => {
    if (released) {
      return;
    }
    released = true;
    lock.count = Math.max(0, lock.count - 1);
    if (lock.count === 0) {
      document.documentElement.style.overflow = lock.htmlOverflow;
      document.body.style.overflow = lock.bodyOverflow;
      document.documentElement.style.paddingRight = lock.htmlPaddingRight;
      document.body.style.paddingRight = lock.bodyPaddingRight;
    }
  };
}

function getActiveDetailRole(
  inspectorRole: string | null,
  activeSection: SidebarSection,
  selRole: string | null,
  mission: WatchMission | null,
): string | null {
  if (inspectorRole !== null) {
    return inspectorRole;
  }
  if (activeSection !== "tasks" || !mission) {
    return null;
  }
  return resolveShownWorkerRole(
    selRole ?? mission.selected ?? null,
    mission.tasks,
    mission.workers,
    mission.lead,
  ).role;
}

function findTaskForRole(mission: WatchMission, role: string): TaskRow | null {
  const workerNamedLead = hasWorkerNamedLead(mission.tasks);
  if (role === "lead" && !workerNamedLead) {
    return mission.tasks.find((t) => t.kind === "lead") ?? null;
  }
  return mission.tasks.find((t) => t.kind === "worker" && (t.role ?? t.id) === role) ?? null;
}

function cleanCurrentUrl(): string {
  return `${window.location.pathname || "/"}${window.location.search || ""}`;
}

export function App({
  initialToken,
  clientOverride,
  watchTimeoutMs = WATCH_TIMEOUT_MS,
}: AppProps = {}) {
  const [token] = useState<string | null>(() =>
    initialToken !== undefined ? initialToken : initSessionToken(),
  );
  const [sessionExpired, setSessionExpired] = useState(false);

  const client = useMemo<ApiClient | null>(() => {
    if (clientOverride) {
      return clientOverride;
    }
    if (!token) {
      return null;
    }
    return createApiClient(token);
  }, [clientOverride, token]);

  const [setup, setSetup] = useState<SetupInfo | null>(null);
  const [setupError, setSetupError] = useState<string | null>(null);
  const [options, setOptions] = useState<readonly WorkerOption[]>([]);
  const [optionsError, setOptionsError] = useState<string | null>(null);

  const [selectedMission, setSelectedMission] = useState<string>("");
  const [selectedRole, setSelectedRole] = useState<string | null>(null);
  const [workerViewRole, setWorkerViewRole] = useState<string | null>(null);
  const [section, setSection] = useState<SidebarSection>("tasks");
  const [viewMode, setViewMode] = useState<ViewMode>("timeline");
  const [search, setSearch] = useState<string>("");
  const [isMobile, setIsMobile] = useState<boolean>(() => detectViewport(960));
  const [isPhone, setIsPhone] = useState<boolean>(() => detectViewport(680));
  const [mobileMenuOpen, setMobileMenuOpen] = useState(false);

  const [snapshotRecord, setSnapshotRecord] = useState<SnapshotRecord | null>(null);
  const [connection, setConnection] = useState<ConnectionState>("connecting");
  const [lastUpdatedAt, setLastUpdatedAt] = useState<string | null>(null);
  const [pollError, setPollError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  // Worker detail state (/api/worker)
  const [workerDetail, setWorkerDetail] = useState<WorkerDetail | null>(null);
  const [workerDetailLoading, setWorkerDetailLoading] = useState(false);
  const [workerDetailError, setWorkerDetailError] = useState<string | null>(null);

  // Mission-scoped persistent interactive UI state across polls
  const [expandedTaskKeys, setExpandedTaskKeys] = useState<Readonly<Record<string, true>>>({});
  const [draftsByKey, setDraftsByKey] = useState<Readonly<Record<string, ReviewDraft>>>({});
  const [checklistDraftsByKey, setChecklistDraftsByKey] = useState<
    Readonly<Record<string, ChecklistResolutionDraft>>
  >({});
  const [busyByKey, setBusyByKey] = useState<
    Readonly<Record<string, "approve" | "request-changes" | "reap" | "resolve">>
  >({});
  const [pendingTaskFocus, setPendingTaskFocus] = useState<TaskFocusRequest | null>(null);

  // Diff drawer state
  const [diffTarget, setDiffTarget] = useState<{
    readonly mission: string;
    readonly role: string;
    readonly taskId: string | null;
    readonly expectedHeadSha: string | null;
    readonly hasReviewBaseline: boolean;
  } | null>(null);
  const [diffLoading, setDiffLoading] = useState(false);
  const [diffError, setDiffError] = useState<string | null>(null);
  const [diffData, setDiffData] = useState<DiffPayload | null>(null);

  // Mission-level actions (scoped by mission ID)
  const [newSwarmOpen, setNewSwarmOpen] = useState(false);
  const [finishingByMission, setFinishingByMission] = useState<Readonly<Record<string, true>>>({});
  const [finishErrorByMission, setFinishErrorByMission] = useState<
    Readonly<Record<string, FinishErrorInfo>>
  >({});
  const [confirmHeaderAbortTarget, setConfirmHeaderAbortTarget] =
    useState<AbortMissionTarget | null>(null);
  const [headerAbortReason, setHeaderAbortReason] = useState("");
  const [abortingByMission, setAbortingByMission] = useState<Readonly<Record<string, true>>>({});
  const [reapingByMission, setReapingByMission] = useState<Readonly<Record<string, string>>>({});
  const [resolvingByMission, setResolvingByMission] = useState<Readonly<Record<string, string>>>({});

  // Refs for race-free, non-overlapping polling, mutations, and focus management
  const selectedMissionRef = useRef(selectedMission);
  selectedMissionRef.current = selectedMission;

  const selectedRoleRef = useRef(selectedRole);
  selectedRoleRef.current = selectedRole;

  const workerViewRoleRef = useRef(workerViewRole);
  workerViewRoleRef.current = workerViewRole;

  const sectionRef = useRef(section);
  sectionRef.current = section;

  const isPhoneRef = useRef(isPhone);
  isPhoneRef.current = isPhone;

  const snapshotRecordRef = useRef(snapshotRecord);
  snapshotRecordRef.current = snapshotRecord;

  const sessionExpiredRef = useRef(sessionExpired);
  sessionExpiredRef.current = sessionExpired;

  const intervalMsRef = useRef(1500);
  const pollTimerRef = useRef<number | null>(null);
  const inFlightAbortRef = useRef<AbortController | null>(null);
  const pollInFlightRef = useRef(false);
  const pollVersionRef = useRef(0);

  const workerPollTimerRef = useRef<number | null>(null);
  const workerAbortRef = useRef<AbortController | null>(null);
  const workerReqVersionRef = useRef(0);
  const workerFinishedKeyRef = useRef<string | null>(null);
  const workerDetailRoleRef = useRef<string | null>(null);
  const effectiveDetailRoleRef = useRef<string | null>(null);
  const workerDetailRef = useRef<WorkerDetail | null>(null);
  workerDetailRef.current = workerDetail;
  const lastWatchTaskSigRef = useRef<string | null>(null);
  const pollWorkerDetailRef = useRef<
    ((missionId: string, role: string, force?: boolean) => Promise<void>) | null
  >(null);
  const workerOpenerRef = useRef<HTMLButtonElement | null>(null);
  const workerOpenerRoleRef = useRef<string | null>(null);
  const workerPushedHistoryRef = useRef(false);

  const diffTargetRef = useRef(diffTarget);
  diffTargetRef.current = diffTarget;
  const diffPushedHistoryRef = useRef(false);
  const diffAbortRef = useRef<AbortController | null>(null);
  const diffRequestIdRef = useRef(0);
  const focusSeqRef = useRef(0);
  const mountedRef = useRef(true);
  const activeMutationsRef = useRef<Set<string>>(new Set());

  const headerAbortTriggerRef = useRef<HTMLButtonElement | null>(null);
  const restoreHeaderAbortFocusRef = useRef(false);

  const stopWorkerPolling = useCallback(() => {
    if (workerPollTimerRef.current !== null) {
      window.clearTimeout(workerPollTimerRef.current);
      workerPollTimerRef.current = null;
    }
    workerReqVersionRef.current += 1;
    workerAbortRef.current?.abort();
    workerAbortRef.current = null;
  }, []);

  const clearPushedHistory = useCallback(() => {
    if (workerPushedHistoryRef.current || diffPushedHistoryRef.current) {
      window.history.replaceState(null, "", cleanCurrentUrl());
    }
    workerPushedHistoryRef.current = false;
    diffPushedHistoryRef.current = false;
  }, []);

  const expireSession = useCallback(() => {
    if (sessionExpiredRef.current) {
      return;
    }
    sessionExpiredRef.current = true;
    setSessionExpired(true);
    setConnection("disconnected");
    setNewSwarmOpen(false);
    setConfirmHeaderAbortTarget(null);
    setWorkerViewRole(null);
    workerViewRoleRef.current = null;
    workerDetailRoleRef.current = null;
    effectiveDetailRoleRef.current = null;
    workerDetailRef.current = null;
    setWorkerDetail(null);
    if (pollTimerRef.current !== null) {
      window.clearTimeout(pollTimerRef.current);
      pollTimerRef.current = null;
    }
    inFlightAbortRef.current?.abort();
    inFlightAbortRef.current = null;
    stopWorkerPolling();
    diffRequestIdRef.current += 1;
    diffAbortRef.current?.abort();
    diffAbortRef.current = null;
    diffTargetRef.current = null;
    clearPushedHistory();
    setDiffTarget(null);
    setDiffData(null);
    setDiffError(null);
    setDiffLoading(false);
    clearSessionToken();
  }, [clearPushedHistory, stopWorkerPolling]);

  const isViewingMission = useCallback((missionId: string): boolean => {
    if (sessionExpiredRef.current) {
      return false;
    }
    const sel = selectedMissionRef.current;
    if (sel !== "" && sel !== missionId) {
      return false;
    }
    const rec = snapshotRecordRef.current;
    if (!rec || rec.snapshot.kind !== "mission") {
      return false;
    }
    return rec.requestedMission === sel && rec.snapshot.mission_id === missionId;
  }, []);

  const getLiveActionableMission = useCallback((targetMission: string): WatchMission | null => {
    const rec = snapshotRecordRef.current;
    const liveMission = rec?.snapshot.kind === "mission" ? rec.snapshot : null;
    if (
      !liveMission ||
      liveMission.mission_id !== targetMission ||
      !isMissionActionable(
        liveMission,
        rec?.requestedMission ?? null,
        selectedMissionRef.current,
        sessionExpiredRef.current,
      )
    ) {
      return null;
    }
    return liveMission;
  }, []);

  useEffect(() => {
    if (typeof window === "undefined") {
      return;
    }
    const update = () => {
      const mobile = detectViewport(960);
      const phone = detectViewport(680);
      setIsMobile(mobile);
      setIsPhone(phone);
      if (!mobile) {
        setMobileMenuOpen(false);
      }
    };
    update();
    const mqlMobile =
      typeof window.matchMedia === "function" ? window.matchMedia("(max-width: 960px)") : null;
    const mqlPhone =
      typeof window.matchMedia === "function" ? window.matchMedia("(max-width: 680px)") : null;
    mqlMobile?.addEventListener?.("change", update);
    mqlPhone?.addEventListener?.("change", update);
    window.addEventListener("resize", update);
    return () => {
      mqlMobile?.removeEventListener?.("change", update);
      mqlPhone?.removeEventListener?.("change", update);
      window.removeEventListener("resize", update);
    };
  }, []);

  const phoneWorkerViewOpen =
    isPhone &&
    workerViewRole !== null &&
    snapshotRecord !== null &&
    (selectedMission === "" || snapshotRecord.requestedMission === selectedMission) &&
    snapshotRecord.snapshot.kind === "mission";

  // Lock page scrolling (html + body) while mobile menu or phone worker view is open.
  useEffect(() => {
    if (!(isMobile && mobileMenuOpen) && !phoneWorkerViewOpen) {
      return;
    }
    return acquirePageScrollLock();
  }, [isMobile, mobileMenuOpen, phoneWorkerViewOpen]);

  const loadOptions = useCallback(async () => {
    if (!client || sessionExpiredRef.current) return;
    try {
      const list = await client.getOptions();
      if (!mountedRef.current || sessionExpiredRef.current) return;
      setOptions(list);
      setOptionsError(null);
    } catch (err) {
      if (!mountedRef.current) return;
      if (isAuthExpiredError(err)) {
        expireSession();
        return;
      }
      setOptionsError(err instanceof Error ? err.message : "Could not load worker options.");
    }
  }, [client, expireSession]);

  const pollOnce = useCallback(
    async (force: boolean = false): Promise<readonly string[] | null> => {
      if (!client || !mountedRef.current || sessionExpiredRef.current) {
        return null;
      }
      if (!force && pollInFlightRef.current) {
        return null;
      }

      if (pollTimerRef.current !== null) {
        window.clearTimeout(pollTimerRef.current);
        pollTimerRef.current = null;
      }

      inFlightAbortRef.current?.abort();
      const controller = new AbortController();
      inFlightAbortRef.current = controller;
      pollInFlightRef.current = true;

      const version = ++pollVersionRef.current;
      const requestedMission = selectedMissionRef.current;
      const requestedRole = workerViewRoleRef.current ?? selectedRoleRef.current ?? null;

      let timedOut = false;
      const timeoutId = window.setTimeout(() => {
        timedOut = true;
        controller.abort();
      }, watchTimeoutMs);

      try {
        const next = await client.getWatch(
          {
            ...(requestedMission ? { mission: requestedMission } : {}),
            ...(requestedRole ? { role: requestedRole } : {}),
          },
          controller.signal,
        );

        if (
          !mountedRef.current ||
          sessionExpiredRef.current ||
          version !== pollVersionRef.current
        ) {
          return null;
        }
        if (requestedMission !== selectedMissionRef.current) {
          return null;
        }

        const nextRecord: SnapshotRecord = {
          snapshot: next,
          requestedMission,
          requestedRole,
        };
        snapshotRecordRef.current = nextRecord;
        setSnapshotRecord(nextRecord);
        if (next.kind === "mission") {
          const activeRole = getActiveDetailRole(
            workerViewRoleRef.current,
            sectionRef.current,
            selectedRoleRef.current,
            next,
          );
          const currentDetail = workerDetailRef.current;
          if (
            activeRole !== null &&
            currentDetail !== null &&
            currentDetail.mission === next.mission_id &&
            currentDetail.role === activeRole
          ) {
            const activeTask = findTaskForRole(next, activeRole);
            if (activeTask !== null) {
              const taskSig = `${next.mission_id}\0${activeRole}\0${activeTask.launch ?? ""}\0${activeTask.state.trim().toLowerCase()}`;
              const launchChanged = (activeTask.launch ?? null) !== (currentDetail.launch ?? null);
              const stateChanged =
                activeTask.state.trim().toLowerCase() !== currentDetail.state.trim().toLowerCase();
              const watchChanged = lastWatchTaskSigRef.current !== taskSig;
              lastWatchTaskSigRef.current = taskSig;
              if (launchChanged || (stateChanged && watchChanged)) {
                workerFinishedKeyRef.current = null;
                effectiveDetailRoleRef.current = activeRole;
                void pollWorkerDetailRef.current?.(next.mission_id, activeRole, true);
              }
            }
          } else if (activeRole !== null) {
            const activeTask = findTaskForRole(next, activeRole);
            if (activeTask !== null) {
              lastWatchTaskSigRef.current = `${next.mission_id}\0${activeRole}\0${activeTask.launch ?? ""}\0${activeTask.state.trim().toLowerCase()}`;
            }
          }
        }
        setConnection("live");
        setLastUpdatedAt(new Date().toISOString());
        setPollError(null);
        return next.history;
      } catch (err) {
        if (!mountedRef.current || version !== pollVersionRef.current) {
          return null;
        }
        if (!timedOut && err instanceof DOMException && err.name === "AbortError") {
          return null;
        }
        if (isAuthExpiredError(err)) {
          expireSession();
          return null;
        }
        const hadSnapshot = snapshotRecordRef.current !== null;
        setConnection(hadSnapshot ? "stale" : "disconnected");
        setPollError(
          timedOut
            ? "Dashboard update timed out. Data may be stale."
            : err instanceof Error
              ? err.message
              : "Connection to dashboard lost.",
        );
        return null;
      } finally {
        window.clearTimeout(timeoutId);
        if (version === pollVersionRef.current) {
          pollInFlightRef.current = false;
        }
        if (
          mountedRef.current &&
          !sessionExpiredRef.current &&
          version === pollVersionRef.current
        ) {
          const base = intervalMsRef.current;
          const delay = document.hidden ? Math.max(base * 4, 8000) : base;
          pollTimerRef.current = window.setTimeout(() => {
            void pollOnce(false);
          }, delay);
        }
      }
    },
    [client, expireSession, watchTimeoutMs],
  );

  const pollWorkerDetail = useCallback(
    async (missionId: string, role: string, force: boolean = false) => {
      if (!client || !mountedRef.current || sessionExpiredRef.current) {
        return;
      }
      if (effectiveDetailRoleRef.current !== role) {
        return;
      }
      const key = `${missionId}\0${role}`;
      if (!force && workerFinishedKeyRef.current === key) {
        return;
      }

      if (workerPollTimerRef.current !== null) {
        window.clearTimeout(workerPollTimerRef.current);
        workerPollTimerRef.current = null;
      }

      workerAbortRef.current?.abort();
      const controller = new AbortController();
      workerAbortRef.current = controller;
      const version = ++workerReqVersionRef.current;

      let timedOut = false;
      const timeoutId = window.setTimeout(() => {
        timedOut = true;
        controller.abort();
      }, watchTimeoutMs);

      setWorkerDetailLoading(true);
      try {
        const data = await client.getWorker({ mission: missionId, role }, controller.signal);
        if (
          !mountedRef.current ||
          sessionExpiredRef.current ||
          version !== workerReqVersionRef.current ||
          effectiveDetailRoleRef.current !== role
        ) {
          return;
        }
        workerDetailRef.current = data;
        setWorkerDetail(data);
        setWorkerDetailError(null);
        setWorkerDetailLoading(false);

        if (isTerminalWorkerDetail(data)) {
          workerFinishedKeyRef.current = key;
          return;
        }
        workerFinishedKeyRef.current = null;
        const base = intervalMsRef.current;
        const delay = document.hidden ? Math.max(base * 4, 8000) : base;
        workerPollTimerRef.current = window.setTimeout(() => {
          void pollWorkerDetail(missionId, role, false);
        }, delay);
      } catch (err) {
        if (
          !mountedRef.current ||
          version !== workerReqVersionRef.current ||
          effectiveDetailRoleRef.current !== role
        ) {
          return;
        }
        if (!timedOut && err instanceof DOMException && err.name === "AbortError") {
          return;
        }
        if (isAuthExpiredError(err)) {
          expireSession();
          return;
        }
        setWorkerDetailLoading(false);
        if (err instanceof ApiError && err.status === 400) {
          setWorkerDetailError(err.message || "Worker not found or request was invalid.");
          return;
        }
        setWorkerDetailError(
          timedOut
            ? "Request timed out while loading worker progress. Retrying..."
            : "Could not reach the dashboard server. Retrying...",
        );
        const base = intervalMsRef.current;
        const delay = document.hidden ? Math.max(base * 4, 8000) : base;
        workerPollTimerRef.current = window.setTimeout(() => {
          void pollWorkerDetail(missionId, role, false);
        }, delay);
      } finally {
        window.clearTimeout(timeoutId);
      }
    },
    [client, expireSession, watchTimeoutMs],
  );
  pollWorkerDetailRef.current = pollWorkerDetail;

  const loadSetupAndStart = useCallback(async () => {
    if (!client || sessionExpiredRef.current) return;
    setSetupError(null);
    try {
      const info = await client.getSetup();
      if (!mountedRef.current || sessionExpiredRef.current) return;
      setSetup(info);
      intervalMsRef.current = Math.max(250, Math.round(info.interval * 1000));
      if (info.mission) {
        selectedMissionRef.current = info.mission;
        setSelectedMission(info.mission);
      }
      void loadOptions();
      void pollOnce(true);
    } catch (err) {
      if (!mountedRef.current) return;
      if (isAuthExpiredError(err)) {
        expireSession();
        return;
      }
      setConnection("disconnected");
      setSetupError(err instanceof Error ? err.message : "Could not connect to dashboard server.");
    }
  }, [client, expireSession, loadOptions, pollOnce]);

  useEffect(() => {
    mountedRef.current = true;
    void loadSetupAndStart();
    return () => {
      mountedRef.current = false;
      if (pollTimerRef.current !== null) {
        window.clearTimeout(pollTimerRef.current);
      }
      inFlightAbortRef.current?.abort();
      stopWorkerPolling();
      diffAbortRef.current?.abort();
    };
  }, [loadSetupAndStart, stopWorkerPolling]);

  useEffect(() => {
    if (!client) return;
    function handleVisibility() {
      if (!document.hidden && setup && !sessionExpiredRef.current) {
        void pollOnce(false);
        const rec = snapshotRecordRef.current;
        const activeMissionId = rec?.snapshot.kind === "mission" ? rec.snapshot.mission_id : null;
        if (activeMissionId && effectiveDetailRoleRef.current) {
          void pollWorkerDetail(activeMissionId, effectiveDetailRoleRef.current, false);
        }
      }
    }
    document.addEventListener("visibilitychange", handleVisibility);
    return () => document.removeEventListener("visibilitychange", handleVisibility);
  }, [client, setup, pollOnce, pollWorkerDetail]);

  const closeWorkerViewInternal = useCallback(
    (restoreFocus: boolean) => {
      const rec = snapshotRecordRef.current;
      const liveMission = rec?.snapshot.kind === "mission" ? rec.snapshot : null;
      const nextDetailRole = getActiveDetailRole(
        null,
        sectionRef.current,
        selectedRoleRef.current,
        liveMission,
      );
      const closingRole = workerViewRoleRef.current;
      workerViewRoleRef.current = null;
      setWorkerViewRole(null);
      if (!nextDetailRole) {
        stopWorkerPolling();
        workerFinishedKeyRef.current = null;
        workerDetailRoleRef.current = null;
        effectiveDetailRoleRef.current = null;
        workerDetailRef.current = null;
        setWorkerDetail(null);
        setWorkerDetailError(null);
        setWorkerDetailLoading(false);
      }
      if (restoreFocus) {
        const opener = workerOpenerRef.current;
        const openerRole = workerOpenerRoleRef.current;
        workerOpenerRef.current = null;
        workerOpenerRoleRef.current = null;
        window.setTimeout(() => {
          if (opener && opener.isConnected && openerRole === closingRole) {
            opener.focus();
            return;
          }
          const listButton = closingRole ? findWorkerListButton(closingRole) : null;
          if (listButton) {
            listButton.focus();
            return;
          }
          focusSectionHeading(sectionRef.current);
        }, 0);
      } else {
        workerOpenerRef.current = null;
        workerOpenerRoleRef.current = null;
      }
    },
    [stopWorkerPolling],
  );

  const closeDiffInternal = useCallback(() => {
    diffRequestIdRef.current += 1;
    diffAbortRef.current?.abort();
    diffAbortRef.current = null;
    diffTargetRef.current = null;
    setDiffTarget(null);
    setDiffData(null);
    setDiffError(null);
    setDiffLoading(false);
  }, []);

  const closeDiff = useCallback(() => {
    if (diffPushedHistoryRef.current) {
      diffPushedHistoryRef.current = false;
      closeDiffInternal();
      window.history.back();
      return;
    }
    closeDiffInternal();
  }, [closeDiffInternal]);

  const handleCloseWorkerView = useCallback(() => {
    if (workerPushedHistoryRef.current) {
      workerPushedHistoryRef.current = false;
      closeWorkerViewInternal(true);
      window.history.back();
      return;
    }
    closeWorkerViewInternal(true);
  }, [closeWorkerViewInternal]);

  // Browser Back closes the topmost phone overlay (diff first, then worker view).
  useEffect(() => {
    function handlePopState(event: PopStateEvent) {
      if (diffTargetRef.current !== null) {
        diffPushedHistoryRef.current = false;
        closeDiffInternal();
        return;
      }
      if (!workerViewRoleRef.current) {
        return;
      }
      const state = event.state as { aswWorkerView?: boolean } | null;
      if (!state?.aswWorkerView) {
        workerPushedHistoryRef.current = false;
        closeWorkerViewInternal(true);
      }
    }
    window.addEventListener("popstate", handlePopState);
    return () => window.removeEventListener("popstate", handlePopState);
  }, [closeDiffInternal, closeWorkerViewInternal]);

  const handleOpenWorker = useCallback(
    (role: string, opener: HTMLButtonElement | null) => {
      const rec = snapshotRecordRef.current;
      const liveMissionId = rec?.snapshot.kind === "mission" ? rec.snapshot.mission_id : null;
      if (!liveMissionId) {
        return;
      }
      const wasOpen = workerViewRoleRef.current !== null;
      const fromInsideWorkerView =
        opener !== null && opener.closest('[data-testid="worker-view"]') !== null;
      if (opener && !fromInsideWorkerView) {
        workerOpenerRef.current = opener;
        workerOpenerRoleRef.current = role;
      }

      if (isPhoneRef.current && !wasOpen) {
        setMobileMenuOpen(false);
        window.history.pushState({ aswWorkerView: true, role }, "", cleanCurrentUrl());
        workerPushedHistoryRef.current = true;
      }

      selectedRoleRef.current = role;
      setSelectedRole(role);
      workerViewRoleRef.current = role;
      setWorkerViewRole(role);
      effectiveDetailRoleRef.current = role;
      workerDetailRoleRef.current = `${liveMissionId}\0${role}`;

      // Immediately clear previous worker data so stale data is never shown.
      stopWorkerPolling();
      workerFinishedKeyRef.current = null;
      workerDetailRef.current = null;
      setWorkerDetail(null);
      setWorkerDetailError(null);
      setWorkerDetailLoading(true);

      void pollOnce(true);
      void pollWorkerDetail(liveMissionId, role, true);
    },
    [pollOnce, pollWorkerDetail, stopWorkerPolling],
  );

  const fetchDiff = useCallback(
    async (missionId: string, role: string, taskId: string | null) => {
      if (!client || sessionExpiredRef.current) return;
      const reqId = ++diffRequestIdRef.current;
      diffAbortRef.current?.abort();
      const controller = new AbortController();
      diffAbortRef.current = controller;

      setDiffLoading(true);
      setDiffError(null);
      try {
        const data = await client.getDiff({ mission: missionId, role }, controller.signal);
        if (!mountedRef.current || sessionExpiredRef.current || reqId !== diffRequestIdRef.current) {
          return;
        }
        setDiffData(data);
        if (taskId) {
          const scopeKey = taskScopeKey(missionId, taskId);
          setDraftsByKey((prev) => {
            const current = prev[scopeKey];
            if (!current) return prev;
            const diffHead = data.head_sha || null;
            const nextObserved =
              diffHead && diffHead !== current.baseline.head_sha ? diffHead : null;
            if (current.observedDiffHeadSha === nextObserved) {
              return prev;
            }
            return {
              ...prev,
              [scopeKey]: {
                ...current,
                observedDiffHeadSha: nextObserved,
              },
            };
          });
        }
      } catch (err) {
        if (!mountedRef.current || reqId !== diffRequestIdRef.current) {
          return;
        }
        if (err instanceof DOMException && err.name === "AbortError") {
          return;
        }
        if (isAuthExpiredError(err)) {
          expireSession();
          return;
        }
        setDiffError(err instanceof Error ? err.message : "Failed to load diff.");
      } finally {
        if (mountedRef.current && reqId === diffRequestIdRef.current) {
          setDiffLoading(false);
        }
      }
    },
    [client, expireSession],
  );

  function handleSelectMission(missionId: string) {
    if (missionId === selectedMission) {
      return;
    }
    selectedMissionRef.current = missionId;
    selectedRoleRef.current = null;
    setSelectedMission(missionId);
    setSelectedRole(null);
    closeWorkerViewInternal(false);
    stopWorkerPolling();
    workerDetailRoleRef.current = null;
    effectiveDetailRoleRef.current = null;
    workerDetailRef.current = null;
    setWorkerDetail(null);
    setWorkerDetailError(null);
    setWorkerDetailLoading(false);
    closeDiffInternal();
    clearPushedHistory();
    setNotice(null);
    setPollError(null);
    setConnection("connecting");
    setConfirmHeaderAbortTarget(null);
    setHeaderAbortReason("");
    void pollOnce(true);
  }

  function handleToggleTask(missionId: string, task: TaskRow) {
    if (task.role !== null) {
      selectedRoleRef.current = task.role;
      setSelectedRole(task.role);
      void pollOnce(true);
    }
    const key = taskScopeKey(missionId, task.id);
    setExpandedTaskKeys((prev) => {
      if (prev[key]) {
        const next = { ...prev };
        delete next[key];
        return next;
      }
      return { ...prev, [key]: true };
    });
    setDraftsByKey((prev) => {
      if (prev[key]) {
        return prev;
      }
      return { ...prev, [key]: createInitialDraft(task, missionId) };
    });
  }

  function handleUpdateDraft(
    missionId: string,
    taskId: string,
    updater: (prev: ReviewDraft) => ReviewDraft,
  ) {
    const key = taskScopeKey(missionId, taskId);
    setDraftsByKey((prev) => {
      const current = prev[key];
      if (!current) return prev;
      return { ...prev, [key]: updater(current) };
    });
  }

  function handleUpdateChecklistDraft(
    missionId: string,
    itemId: string,
    patch: Partial<ChecklistResolutionDraft>,
  ) {
    const key = taskScopeKey(missionId, itemId);
    setChecklistDraftsByKey((prev) => {
      const current = prev[key] ?? { why: "", evidence: "" };
      return { ...prev, [key]: { ...current, ...patch } };
    });
  }

  function handleAcknowledgeChanges(missionId: string, task: TaskRow) {
    const key = taskScopeKey(missionId, task.id);
    const existingDraft = draftsByKey[key];
    if (
      existingDraft?.observedDiffHeadSha &&
      (task.branch_status?.head_sha ?? null) !== existingDraft.observedDiffHeadSha
    ) {
      void pollOnce(true);
      return;
    }
    setDraftsByKey((prev) => {
      const current = prev[key];
      const nextBaseline = captureReviewBaseline(task, missionId);
      if (!current) {
        return { ...prev, [key]: createInitialDraft(task, missionId) };
      }
      const nextCommands = reconcileClaimCommands(
        current.baseline,
        current.claimCommands,
        task,
        current.conflictResolutions,
      );
      return {
        ...prev,
        [key]: {
          ...current,
          baseline: nextBaseline,
          claimCommands: nextCommands,
          conflictResolutions: {},
          confirmedHiddenCommands: {},
          observedDiffHeadSha: null,
          ignoredFiles: [],
          acceptIgnored: false,
          error: null,
        },
      };
    });
  }

  function shouldRestoreTaskFocus(): boolean {
    const active = document.activeElement;
    if (!active || active === document.body) {
      return true;
    }
    return (
      active.closest(".topbar, .sidebar, .modal-panel, .drawer-panel, .cockpit-rail") === null
    );
  }

  async function handleApprove(missionId: string, task: TaskRow) {
    if (!client) return;
    const liveMission = getLiveActionableMission(missionId);
    const liveTask = liveMission?.tasks.find((t) => t.id === task.id) ?? null;
    if (!liveMission || !isTaskReviewActionable(true, liveTask) || !liveTask) {
      return;
    }

    const scopeKey = taskScopeKey(missionId, task.id);
    const draft = draftsByKey[scopeKey] ?? createInitialDraft(liveTask, missionId);
    if (
      !draft.baseline.role ||
      !draft.baseline.launch ||
      detectReviewChanges(draft.baseline, liveTask, missionId).length > 0 ||
      (draft.observedDiffHeadSha !== null &&
        draft.observedDiffHeadSha !== draft.baseline.head_sha) ||
      isUnmergedTargetMissing(liveTask) ||
      (liveTask.branch_status !== null &&
        !liveTask.branch_status.merged &&
        !draft.baseline.target_branch)
    ) {
      return;
    }

    const claimCommands: Record<string, string> = {};
    for (const [claimId, baselineCmd] of Object.entries(draft.baseline.executableClaims)) {
      claimCommands[claimId] = draft.claimCommands[claimId] ?? baselineCmd;
    }
    for (const claim of liveTask.claims) {
      if (isClaimMissingCommand(claim)) {
        const optionalCmd = draft.claimCommands[claim.id];
        if (optionalCmd !== undefined && optionalCmd.trim().length > 0) {
          claimCommands[claim.id] = optionalCmd;
        }
      }
    }

    for (const [claimId, cmd] of Object.entries(claimCommands)) {
      if (
        inspectHiddenCommandChars(cmd).length > 0 &&
        draft.confirmedHiddenCommands[claimId] !== cmd
      ) {
        return;
      }
    }

    const lockKey = `task:${scopeKey}`;
    if (activeMutationsRef.current.has(lockKey) || busyByKey[scopeKey]) {
      return;
    }
    activeMutationsRef.current.add(lockKey);

    const role = draft.baseline.role;
    const launch = draft.baseline.launch;
    const headSha = draft.baseline.head_sha;
    const targetBranch = draft.baseline.target_branch;
    const acceptIgnored =
      draft.acceptIgnored && draft.ignoredFiles.length > 0 ? [...draft.ignoredFiles] : undefined;

    setBusyByKey((prev) => ({ ...prev, [scopeKey]: "approve" }));
    handleUpdateDraft(missionId, task.id, (prev) => ({ ...prev, error: null }));

    try {
      const res = await client.approveWorker({
        mission: missionId,
        role,
        launch,
        head_sha: headSha,
        target_branch: targetBranch,
        claim_commands: claimCommands,
        ...(acceptIgnored ? { accept_ignored: acceptIgnored } : {}),
        ...(draft.why.trim() ? { why: draft.why.trim() } : {}),
      });
      if (!mountedRef.current) return;

      const restoreFocus = isViewingMission(missionId) && shouldRestoreTaskFocus();

      setExpandedTaskKeys((prev) => {
        if (!prev[scopeKey]) return prev;
        const next = { ...prev };
        delete next[scopeKey];
        return next;
      });
      handleUpdateDraft(missionId, task.id, (prev) => ({
        ...prev,
        ignoredFiles: [],
        acceptIgnored: false,
        error: null,
      }));

      if (isViewingMission(missionId)) {
        const parts = [`Approved ${role}.`];
        if (res.merged_sha) parts.push(`Merged ${res.merged_sha.slice(0, 7)}.`);
        if (res.verified.length > 0) parts.push(`Verified ${res.verified.length} claim(s).`);
        if (res.skipped_claims.length > 0) {
          parts.push(`Skipped ${res.skipped_claims.length} claim(s) without command.`);
        }
        setNotice(parts.join(" "));
        await pollOnce(true);
        if (mountedRef.current && restoreFocus && isViewingMission(missionId)) {
          setPendingTaskFocus({
            missionId,
            taskId: task.id,
            seq: ++focusSeqRef.current,
          });
        }
      }
    } catch (err) {
      if (!mountedRef.current) return;
      if (isAuthExpiredError(err)) {
        expireSession();
        return;
      }
      if (err instanceof ApiError) {
        handleUpdateDraft(missionId, task.id, (prev) => ({
          ...prev,
          ...(err.ignoredFiles.length > 0
            ? { ignoredFiles: err.ignoredFiles, acceptIgnored: false }
            : {}),
          error: {
            message: err.message,
            failedClaims: err.failedClaims,
            conflicts: err.conflicts,
            ignoredFiles: err.ignoredFiles,
          },
        }));
      } else {
        handleUpdateDraft(missionId, task.id, (prev) => ({
          ...prev,
          error: {
            message: err instanceof Error ? err.message : "Approval failed.",
            failedClaims: [],
            conflicts: [],
            ignoredFiles: [],
          },
        }));
      }
    } finally {
      activeMutationsRef.current.delete(lockKey);
      if (mountedRef.current) {
        setBusyByKey((prev) => {
          if (!prev[scopeKey]) return prev;
          const next = { ...prev };
          delete next[scopeKey];
          return next;
        });
      }
    }
  }

  async function handleRequestChanges(missionId: string, task: TaskRow) {
    if (!client) return;
    const liveMission = getLiveActionableMission(missionId);
    const liveTask = liveMission?.tasks.find((t) => t.id === task.id) ?? null;
    if (!liveMission || !isTaskReviewActionable(true, liveTask) || !liveTask) {
      return;
    }

    const scopeKey = taskScopeKey(missionId, task.id);
    const draft = draftsByKey[scopeKey];
    if (
      !draft ||
      !draft.feedback.trim() ||
      !draft.baseline.role ||
      !draft.baseline.launch ||
      detectReviewChanges(draft.baseline, liveTask, missionId).length > 0 ||
      (draft.observedDiffHeadSha !== null &&
        draft.observedDiffHeadSha !== draft.baseline.head_sha)
    ) {
      return;
    }

    const lockKey = `task:${scopeKey}`;
    if (activeMutationsRef.current.has(lockKey) || busyByKey[scopeKey]) {
      return;
    }
    activeMutationsRef.current.add(lockKey);

    const role = draft.baseline.role;
    const launch = draft.baseline.launch;

    setBusyByKey((prev) => ({ ...prev, [scopeKey]: "request-changes" }));
    handleUpdateDraft(missionId, task.id, (prev) => ({ ...prev, error: null }));

    try {
      const res = await client.requestChanges({
        mission: missionId,
        role,
        launch,
        feedback: draft.feedback.trim(),
        ...(draft.provider ? { provider: draft.provider } : {}),
        ...(draft.profile ? { profile: draft.profile } : {}),
      });
      if (!mountedRef.current) return;

      const restoreFocus = isViewingMission(missionId) && shouldRestoreTaskFocus();

      setExpandedTaskKeys((prev) => {
        if (!prev[scopeKey]) return prev;
        const next = { ...prev };
        delete next[scopeKey];
        return next;
      });
      handleUpdateDraft(missionId, task.id, (prev) => ({
        ...prev,
        feedback: "",
        feedbackOpen: false,
        error: null,
      }));

      if (isViewingMission(missionId)) {
        setNotice(`Requested changes from ${role}. Started revision ${res.role}.`);
        await pollOnce(true);
        if (mountedRef.current && restoreFocus && isViewingMission(missionId)) {
          setPendingTaskFocus({
            missionId,
            taskId: task.id,
            seq: ++focusSeqRef.current,
          });
        }
      }
    } catch (err) {
      if (!mountedRef.current) return;
      if (isAuthExpiredError(err)) {
        expireSession();
        return;
      }
      handleUpdateDraft(missionId, task.id, (prev) => ({
        ...prev,
        error: {
          message: err instanceof Error ? err.message : "Could not request changes.",
          failedClaims: [],
          conflicts: [],
          ignoredFiles: [],
        },
      }));
    } finally {
      activeMutationsRef.current.delete(lockKey);
      if (mountedRef.current) {
        setBusyByKey((prev) => {
          if (!prev[scopeKey]) return prev;
          const next = { ...prev };
          delete next[scopeKey];
          return next;
        });
      }
    }
  }

  async function handleReapRole(target: ReapWorkerTarget, reason: string): Promise<boolean> {
    if (!client) return false;
    const liveMission = getLiveActionableMission(target.mission);
    const liveTask = liveMission?.tasks.find((t) => t.role === target.role) ?? null;
    if (
      !liveMission ||
      !isConfirmationTargetValid(target, liveMission.mission_id, true, liveTask, null)
    ) {
      return false;
    }

    const lockKey = `reap:${target.mission}:${target.role}`;
    if (
      activeMutationsRef.current.has(lockKey) ||
      reapingByMission[target.mission] !== undefined
    ) {
      return false;
    }
    activeMutationsRef.current.add(lockKey);

    const scopeKey = liveTask ? taskScopeKey(target.mission, liveTask.id) : null;
    setReapingByMission((prev) => ({ ...prev, [target.mission]: target.role }));
    if (scopeKey) {
      setBusyByKey((prev) => ({ ...prev, [scopeKey]: "reap" }));
    }

    try {
      await client.reap({
        mission: target.mission,
        role: target.role,
        ...(target.launch ? { launch: target.launch } : {}),
        ...(reason.trim() ? { reason: reason.trim() } : {}),
      });
      if (!mountedRef.current) return false;
      if (isViewingMission(target.mission)) {
        setNotice(`Reaped worker ${target.role}.`);
        await pollOnce(true);
      }
      return true;
    } catch (err) {
      if (!mountedRef.current) return false;
      if (isAuthExpiredError(err)) {
        expireSession();
        return false;
      }
      if (isViewingMission(target.mission)) {
        setPollError(err instanceof Error ? err.message : `Failed to reap ${target.role}.`);
      }
      return false;
    } finally {
      activeMutationsRef.current.delete(lockKey);
      if (mountedRef.current) {
        setReapingByMission((prev) => {
          if (prev[target.mission] !== target.role) return prev;
          const next = { ...prev };
          delete next[target.mission];
          return next;
        });
        if (scopeKey) {
          setBusyByKey((prev) => {
            if (!prev[scopeKey]) return prev;
            const next = { ...prev };
            delete next[scopeKey];
            return next;
          });
        }
      }
    }
  }

  async function handleStopLead(target: ReapLeadTarget, reason: string): Promise<boolean> {
    if (!client) return false;
    const liveMission = getLiveActionableMission(target.mission);
    if (
      !liveMission ||
      !isConfirmationTargetValid(target, liveMission.mission_id, true, null, liveMission.lead)
    ) {
      return false;
    }

    const lockKey = `reap:${target.mission}:lead`;
    if (
      activeMutationsRef.current.has(lockKey) ||
      reapingByMission[target.mission] !== undefined
    ) {
      return false;
    }
    activeMutationsRef.current.add(lockKey);
    setReapingByMission((prev) => ({ ...prev, [target.mission]: "__lead__" }));

    try {
      await client.reap({
        mission: target.mission,
        lead: true,
        ...(reason.trim() ? { reason: reason.trim() } : {}),
      });
      if (!mountedRef.current) return false;
      if (isViewingMission(target.mission)) {
        setNotice("Stopped autonomous lead.");
        await pollOnce(true);
      }
      return true;
    } catch (err) {
      if (!mountedRef.current) return false;
      if (isAuthExpiredError(err)) {
        expireSession();
        return false;
      }
      if (isViewingMission(target.mission)) {
        setPollError(err instanceof Error ? err.message : "Failed to stop lead.");
      }
      return false;
    } finally {
      activeMutationsRef.current.delete(lockKey);
      if (mountedRef.current) {
        setReapingByMission((prev) => {
          if (prev[target.mission] !== "__lead__") return prev;
          const next = { ...prev };
          delete next[target.mission];
          return next;
        });
      }
    }
  }

  async function handleAbortMission(target: AbortMissionTarget, reason: string): Promise<boolean> {
    if (!client) return false;
    const liveMission = getLiveActionableMission(target.mission);
    if (
      !liveMission ||
      !isConfirmationTargetValid(target, liveMission.mission_id, true, null, null)
    ) {
      return false;
    }

    const lockKey = `abort:${target.mission}`;
    if (activeMutationsRef.current.has(lockKey) || abortingByMission[target.mission]) {
      return false;
    }
    activeMutationsRef.current.add(lockKey);
    setAbortingByMission((prev) => ({ ...prev, [target.mission]: true }));

    try {
      await client.reap({
        mission: target.mission,
        abort: true,
        ...(reason.trim() ? { reason: reason.trim() } : {}),
      });
      if (!mountedRef.current) return false;
      setConfirmHeaderAbortTarget((prev) =>
        prev && prev.mission === target.mission ? null : prev,
      );
      if (isViewingMission(target.mission)) {
        setHeaderAbortReason("");
        setNotice(`Aborted mission ${target.mission}.`);
        await pollOnce(true);
      }
      return true;
    } catch (err) {
      if (!mountedRef.current) return false;
      if (isAuthExpiredError(err)) {
        expireSession();
        return false;
      }
      if (isViewingMission(target.mission)) {
        setPollError(err instanceof Error ? err.message : "Failed to abort mission.");
      }
      return false;
    } finally {
      activeMutationsRef.current.delete(lockKey);
      if (mountedRef.current) {
        setAbortingByMission((prev) => {
          if (!prev[target.mission]) return prev;
          const next = { ...prev };
          delete next[target.mission];
          return next;
        });
      }
    }
  }

  async function handleFinishMission(
    targetMission: string,
    allowedPrefixes?: readonly string[],
  ) {
    if (!client) return;
    const liveMission = getLiveActionableMission(targetMission);
    if (!liveMission) {
      return;
    }

    const lockKey = `finish:${targetMission}`;
    if (activeMutationsRef.current.has(lockKey) || finishingByMission[targetMission]) {
      return;
    }
    activeMutationsRef.current.add(lockKey);
    setFinishingByMission((prev) => ({ ...prev, [targetMission]: true }));
    setFinishErrorByMission((prev) => {
      if (!prev[targetMission]) return prev;
      const next = { ...prev };
      delete next[targetMission];
      return next;
    });

    try {
      if (allowedPrefixes && allowedPrefixes.length > 0) {
        await client.finishMission(targetMission, allowedPrefixes);
      } else {
        await client.finishMission(targetMission);
      }
      if (!mountedRef.current) return;
      if (isViewingMission(targetMission)) {
        setNotice(`Mission ${targetMission} finished. All gates passed.`);
        await pollOnce(true);
      }
    } catch (err) {
      if (!mountedRef.current) return;
      if (isAuthExpiredError(err)) {
        expireSession();
        return;
      }
      const nextErr: FinishErrorInfo =
        err instanceof ApiError
          ? {
              message: err.message,
              blockers: err.blockers,
              outsidePaths: err.outsidePaths,
              gates: err.gates,
            }
          : {
              message: err instanceof Error ? err.message : "Finish mission failed.",
              blockers: [],
              outsidePaths: [],
              gates: null,
            };
      setFinishErrorByMission((prev) => ({ ...prev, [targetMission]: nextErr }));
    } finally {
      activeMutationsRef.current.delete(lockKey);
      if (mountedRef.current) {
        setFinishingByMission((prev) => {
          if (!prev[targetMission]) return prev;
          const next = { ...prev };
          delete next[targetMission];
          return next;
        });
      }
    }
  }

  async function handleResolveItem(
    missionId: string,
    itemId: string,
    why: string,
    evidence: string,
  ): Promise<boolean> {
    if (!client) return false;
    const liveMission = getLiveActionableMission(missionId);
    if (!liveMission) {
      return false;
    }

    const scopeKey = taskScopeKey(missionId, itemId);
    const lockKey = `resolve:${scopeKey}`;
    if (
      activeMutationsRef.current.has(lockKey) ||
      resolvingByMission[missionId] !== undefined
    ) {
      return false;
    }
    activeMutationsRef.current.add(lockKey);
    setResolvingByMission((prev) => ({ ...prev, [missionId]: itemId }));
    setBusyByKey((prev) => ({ ...prev, [scopeKey]: "resolve" }));

    try {
      await client.resolveItem({
        mission: missionId,
        item_id: itemId,
        why,
        ...(evidence ? { evidence } : {}),
      });
      if (!mountedRef.current) return false;
      setChecklistDraftsByKey((prev) => {
        if (!prev[scopeKey]) return prev;
        const next = { ...prev };
        delete next[scopeKey];
        return next;
      });
      if (isViewingMission(missionId)) {
        setNotice(`Resolved checklist item ${itemId}.`);
        await pollOnce(true);
      }
      return true;
    } catch (err) {
      if (!mountedRef.current) return false;
      if (isAuthExpiredError(err)) {
        expireSession();
        return false;
      }
      if (isViewingMission(missionId)) {
        setPollError(err instanceof Error ? err.message : `Failed to resolve ${itemId}.`);
      }
      return false;
    } finally {
      activeMutationsRef.current.delete(lockKey);
      if (mountedRef.current) {
        setResolvingByMission((prev) => {
          if (prev[missionId] !== itemId) return prev;
          const next = { ...prev };
          delete next[missionId];
          return next;
        });
        setBusyByKey((prev) => {
          if (!prev[scopeKey]) return prev;
          const next = { ...prev };
          delete next[scopeKey];
          return next;
        });
      }
    }
  }

  function handleOpenDiff(missionId: string, role: string) {
    if (!isViewingMission(missionId)) {
      return;
    }
    const rec = snapshotRecordRef.current;
    const liveMission = rec?.snapshot.kind === "mission" ? rec.snapshot : null;
    const task = liveMission?.tasks.find((t) => t.role === role) ?? null;
    const scopeKey = task ? taskScopeKey(missionId, task.id) : null;
    const existingDraft = scopeKey ? draftsByKey[scopeKey] ?? null : null;
    const expectedHeadSha =
      existingDraft !== null
        ? existingDraft.baseline.head_sha
        : task?.branch_status?.head_sha ?? null;

    if (isPhoneRef.current && workerViewRoleRef.current !== null && diffTargetRef.current === null) {
      window.history.pushState({ aswDiff: true, role }, "", cleanCurrentUrl());
      diffPushedHistoryRef.current = true;
    }
    const nextDiffTarget = {
      mission: missionId,
      role,
      taskId: task?.id ?? null,
      expectedHeadSha,
      hasReviewBaseline: existingDraft !== null,
    };
    diffTargetRef.current = nextDiffTarget;
    setDiffTarget(nextDiffTarget);
    setDiffData(null);
    void fetchDiff(missionId, role, task?.id ?? null);
  }

  const getPrivateSessionLink = useCallback((): string | null => {
    if (!token) return null;
    return buildPrivateSessionLink(token);
  }, [token]);

  const handleCopySessionLink = useCallback(async (): Promise<boolean> => {
    if (!token) return false;
    const url = buildPrivateSessionLink(token);
    try {
      if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
        await navigator.clipboard.writeText(url);
        return true;
      }
    } catch {
      // Fallback handled by CopySessionLinkControl
    }
    return false;
  }, [token]);

  function handleMissionStarted(response: StartResponse) {
    selectedMissionRef.current = response.mission;
    selectedRoleRef.current = null;
    setSelectedMission(response.mission);
    setSelectedRole(null);
    closeWorkerViewInternal(false);
    stopWorkerPolling();
    workerDetailRoleRef.current = null;
    effectiveDetailRoleRef.current = null;
    workerDetailRef.current = null;
    setWorkerDetail(null);
    setWorkerDetailError(null);
    setWorkerDetailLoading(false);
    setSection("tasks");
    closeDiffInternal();
    clearPushedHistory();
    setConfirmHeaderAbortTarget(null);
    setHeaderAbortReason("");
    setNotice(
      response.errors.length > 0
        ? `Started ${response.mission} with warnings: ${response.errors.join("; ")}`
        : `Started mission ${response.mission}.`,
    );
    void pollOnce(true);
  }

  const snapshotMatchesSelection =
    snapshotRecord !== null &&
    (selectedMission === "" || snapshotRecord.requestedMission === selectedMission);

  const snapshot = snapshotMatchesSelection ? snapshotRecord.snapshot : null;
  const mission = snapshot?.kind === "mission" ? snapshot : null;
  const missionId = mission?.mission_id ?? null;

  const effectiveDetailRole = getActiveDetailRole(workerViewRole, section, selectedRole, mission);
  effectiveDetailRoleRef.current = effectiveDetailRole;

  useEffect(() => {
    if (!client || sessionExpired) {
      return;
    }
    if (!missionId || !effectiveDetailRole) {
      if (workerDetailRoleRef.current !== null) {
        workerDetailRoleRef.current = null;
        stopWorkerPolling();
        workerFinishedKeyRef.current = null;
        workerDetailRef.current = null;
        setWorkerDetail(null);
        setWorkerDetailError(null);
        setWorkerDetailLoading(false);
      }
      return;
    }
    const key = `${missionId}\0${effectiveDetailRole}`;
    if (workerDetailRoleRef.current !== key) {
      workerDetailRoleRef.current = key;
      stopWorkerPolling();
      workerFinishedKeyRef.current = null;
      workerDetailRef.current = null;
      setWorkerDetail(null);
      setWorkerDetailError(null);
      void pollWorkerDetail(missionId, effectiveDetailRole, true);
    }
  }, [client, sessionExpired, missionId, effectiveDetailRole, pollWorkerDetail, stopWorkerPolling]);

  const stale = connection === "stale" || connection === "disconnected";

  const missionActive = isMissionActionable(
    mission,
    snapshotRecord?.requestedMission ?? null,
    selectedMission,
    sessionExpired,
  );

  const headerAbortValid =
    !stale &&
    isConfirmationTargetValid(
      confirmHeaderAbortTarget,
      missionId,
      missionActive,
      null,
      null,
    );

  useEffect(() => {
    if (confirmHeaderAbortTarget !== null && !headerAbortValid) {
      setConfirmHeaderAbortTarget(null);
      setHeaderAbortReason("");
    }
  }, [confirmHeaderAbortTarget, headerAbortValid]);

  useEffect(() => {
    if (confirmHeaderAbortTarget === null && restoreHeaderAbortFocusRef.current) {
      restoreHeaderAbortFocusRef.current = false;
      headerAbortTriggerRef.current?.focus();
    }
  }, [confirmHeaderAbortTarget]);

  const characters = useMemo(() => {
    if (!missionId || !mission) {
      return new Map();
    }
    return assignMissionCharacters(missionId, mission.tasks, mission.lead);
  }, [missionId, mission]);

  const missionExpandedTaskIds = useMemo<Readonly<Record<string, true>>>(() => {
    if (!missionId) return {};
    const prefix = `${missionId}\0`;
    const out: Record<string, true> = {};
    for (const key of Object.keys(expandedTaskKeys)) {
      if (key.startsWith(prefix)) {
        out[key.slice(prefix.length)] = true;
      }
    }
    return out;
  }, [missionId, expandedTaskKeys]);

  const missionDrafts = useMemo<Readonly<Record<string, ReviewDraft>>>(() => {
    if (!missionId) return {};
    const prefix = `${missionId}\0`;
    const out: Record<string, ReviewDraft> = {};
    for (const [key, value] of Object.entries(draftsByKey)) {
      if (key.startsWith(prefix)) {
        out[key.slice(prefix.length)] = value;
      }
    }
    return out;
  }, [missionId, draftsByKey]);

  const missionChecklistDrafts = useMemo<Readonly<Record<string, ChecklistResolutionDraft>>>(() => {
    if (!missionId) return {};
    const prefix = `${missionId}\0`;
    const out: Record<string, ChecklistResolutionDraft> = {};
    for (const [key, value] of Object.entries(checklistDraftsByKey)) {
      if (key.startsWith(prefix)) {
        out[key.slice(prefix.length)] = value;
      }
    }
    return out;
  }, [missionId, checklistDraftsByKey]);

  const clearPendingTaskFocus = useCallback(() => {
    setPendingTaskFocus(null);
  }, []);

  const missionBusyByTask = useMemo<
    Readonly<Record<string, "approve" | "request-changes" | "reap" | "resolve">>
  >(() => {
    if (!missionId) return {};
    const prefix = `${missionId}\0`;
    const out: Record<string, "approve" | "request-changes" | "reap" | "resolve"> = {};
    for (const [key, value] of Object.entries(busyByKey)) {
      if (key.startsWith(prefix)) {
        out[key.slice(prefix.length)] = value;
      }
    }
    return out;
  }, [missionId, busyByKey]);

  if (!client || sessionExpired) {
    return <NoTokenScreen expired={sessionExpired} />;
  }

  const history = snapshotRecord ? snapshotRecord.snapshot.history : [];
  const finishError = missionId ? (finishErrorByMission[missionId] ?? null) : null;
  const finishingCurrent = missionId !== null && Boolean(finishingByMission[missionId]);
  const abortingCurrent = missionId !== null && Boolean(abortingByMission[missionId]);
  const reapingRoleForCurrent = missionId !== null ? (reapingByMission[missionId] ?? null) : null;
  const resolvingIdForCurrent = missionId !== null ? (resolvingByMission[missionId] ?? null) : null;

  const reviewCount = mission ? mission.kpis.waiting_on_you.count : 0;
  const agentCount = mission ? mission.workers.length + (mission.lead ? 1 : 0) : 0;
  const branchCount = mission ? mission.tasks.filter((t) => t.branch_status !== null).length : 0;
  const gatesPassed = mission
    ? mission.gates.filter((g) => g.status.toLowerCase() === "ok").length
    : 0;
  const gatesSummary =
    mission && mission.gates.length > 0 ? `${gatesPassed}/${mission.gates.length}` : "";

  const activeMissionStatus = mission
    ? mission.aborted
      ? "aborted"
      : mission.mode === "finished"
        ? "finished"
        : "active"
    : null;

  const effectiveSelectedRole = workerViewRole ?? selectedRole ?? mission?.selected ?? null;
  const inspectorOpen = workerViewRole !== null && mission !== null;
  const escapeDisabled = diffTarget !== null || newSwarmOpen || mobileMenuOpen;

  const renderWorkerView = () =>
    mission && missionId ? (
      <WorkerView
        missionId={missionId}
        inspectorOpen={inspectorOpen}
        isPhone={isPhone}
        escapeDisabled={escapeDisabled}
        displayedRole={effectiveSelectedRole}
        outputRole={mission.selected}
        tasks={mission.tasks}
        workers={mission.workers}
        lead={mission.lead}
        output={mission.output}
        nextAction={mission.next_action}
        missionActive={missionActive}
        stale={stale}
        reaping={reapingRoleForCurrent !== null}
        characters={characters}
        detail={workerDetail}
        detailLoading={workerDetailLoading}
        detailError={workerDetailError}
        onRetryDetail={() => {
          if (missionId && effectiveDetailRole) {
            void pollWorkerDetail(missionId, effectiveDetailRole, true);
          }
        }}
        onOpenWorker={handleOpenWorker}
        onCloseInspector={handleCloseWorkerView}
        onViewDiff={(role) => handleOpenDiff(missionId, role)}
        onReapRole={(target, reason) => handleReapRole(target, reason)}
        onStopLead={(target, reason) => handleStopLead(target, reason)}
      />
    ) : null;

  return (
    <div className="app-shell">
      <Sidebar
        setup={setup}
        section={section}
        onSelectSection={setSection}
        history={history}
        selectedMission={selectedMission}
        activeMissionId={missionId}
        activeMissionStatus={activeMissionStatus}
        onSelectMission={handleSelectMission}
        onCopySessionLink={handleCopySessionLink}
        getPrivateSessionLink={getPrivateSessionLink}
        reviewCount={reviewCount}
        agentCount={agentCount}
        branchCount={branchCount}
        gatesSummary={gatesSummary}
        isMobile={isMobile}
        mobileOpen={mobileMenuOpen && !phoneWorkerViewOpen}
        onCloseMobile={() => setMobileMenuOpen(false)}
      />

      <div className="workspace-main" inert={(isMobile && mobileMenuOpen) || phoneWorkerViewOpen}>
        <TopBar
          project={setup?.project ?? ""}
          section={section}
          connection={connection}
          lastUpdatedAt={lastUpdatedAt}
          search={search}
          onSearchChange={setSearch}
          onCopySessionLink={handleCopySessionLink}
          getPrivateSessionLink={getPrivateSessionLink}
          canFinish={missionActive}
          finishDisabled={stale}
          finishing={finishingCurrent}
          onFinishMission={() => {
            if (missionId) {
              void handleFinishMission(missionId);
            }
          }}
          onOpenNewSwarm={() => setNewSwarmOpen(true)}
          mobileMenuOpen={mobileMenuOpen}
          onToggleMobileMenu={() => setMobileMenuOpen((prev) => !prev)}
        />

        <main className="page-body">
          {pollError && snapshot !== null && (
            <div className="banner banner-error" role="alert">
              <span>{pollError}</span>
              <button type="button" onClick={() => void pollOnce(true)}>
                Retry now
              </button>
            </div>
          )}

          {finishError && section !== "gates" && missionId && (
            <FinishErrorBanner
              finishError={finishError}
              missionActive={missionActive}
              finishing={finishingCurrent}
              disabled={abortingCurrent || stale}
              onAllowPathsAndFinish={(paths) => void handleFinishMission(missionId, paths)}
              onOpenGates={() => setSection("gates")}
            />
          )}

          {notice && (
            <div className="banner banner-lime" role="status">
              <span>{notice}</span>
              <button type="button" className="btn-ghost" onClick={() => setNotice(null)}>
                Dismiss
              </button>
            </div>
          )}

          {setupError && !snapshot && (
            <ErrorStateScreen
              title="Cannot reach dashboard"
              message={setupError}
              onRetry={() => void loadSetupAndStart()}
            />
          )}

          {!setupError && pollError && !snapshot && (
            <ErrorStateScreen
              title={selectedMission ? `Could not load mission ${selectedMission}` : "Disconnected from dashboard"}
              message={pollError}
              onRetry={() => void pollOnce(true)}
            />
          )}

          {!setupError && !pollError && !snapshot && (
            <section className="state-screen" aria-label="Loading" aria-busy="true">
              <p className="text-secondary">
                {selectedMission
                  ? `Loading mission ${selectedMission}...`
                  : "Loading mission cockpit..."}
              </p>
            </section>
          )}

          {snapshot?.kind === "empty" && (
            <EmptyMissionScreen onOpenNewSwarm={() => setNewSwarmOpen(true)} />
          )}

          {snapshot?.kind === "waiting" && (
            <WaitingMissionScreen
              requestedMission={snapshot.requested_mission}
              reason={snapshot.reason}
              history={snapshot.history}
              onSelectMission={handleSelectMission}
              onOpenNewSwarm={() => setNewSwarmOpen(true)}
            />
          )}

          {mission && missionId && (
            <>
              <div className="mission-header">
                <div className="mission-header-main">
                  <h1 className="mission-title">{mission.objective || mission.mission_id}</h1>
                  <div className="mission-subtitle">
                    <span
                      className={
                        mission.aborted
                          ? "pill pill-red"
                          : mission.mode === "finished"
                            ? "pill pill-lime"
                            : "pill"
                      }
                    >
                      {mission.aborted
                        ? "aborted"
                        : mission.mode === "finished"
                          ? "finished"
                          : mission.status || "active"}
                    </span>
                    {mission.playbook && <span>{mission.playbook}</span>}
                    {mission.wave > 0 && <span>Wave {mission.wave}</span>}
                    <span className="mono">{mission.mission_id}</span>
                    <span>Elapsed {mission.elapsed}</span>
                    {mission.done && <span className="text-muted">Done: {mission.done}</span>}
                  </div>
                </div>

                {missionActive && !headerAbortValid && (
                  <div className="mission-header-actions">
                    <button
                      ref={headerAbortTriggerRef}
                      type="button"
                      className="btn-ghost"
                      onClick={() =>
                        setConfirmHeaderAbortTarget({ kind: "abort", mission: missionId })
                      }
                      disabled={abortingCurrent || stale}
                    >
                      Abort mission
                    </button>
                  </div>
                )}
              </div>

              {headerAbortValid && confirmHeaderAbortTarget !== null && (
                <ConfirmInline
                  message={`Abort mission "${confirmHeaderAbortTarget.mission}"? Running workers and any active lead will be stopped.`}
                  confirmLabel="Confirm abort"
                  busy={abortingCurrent}
                  busyLabel="Aborting..."
                  reason={headerAbortReason}
                  onReasonChange={setHeaderAbortReason}
                  onConfirm={() => {
                    const target = confirmHeaderAbortTarget;
                    void handleAbortMission(target, headerAbortReason);
                  }}
                  onCancel={() => {
                    restoreHeaderAbortFocusRef.current = true;
                    setConfirmHeaderAbortTarget(null);
                    setHeaderAbortReason("");
                  }}
                />
              )}

              {(mission.mode === "finished" || mission.aborted) && (
                <div
                  className={`banner ${mission.aborted ? "banner-error" : "banner-lime"}`}
                  role="status"
                >
                  <div>
                    <strong>
                      {mission.aborted ? "This mission was aborted." : "Mission finished."}
                    </strong>{" "}
                    <span className="text-secondary">
                      {mission.aborted
                        ? "Clock stopped at the abort decision. Approvals and finish actions are locked."
                        : mission.result_ready
                          ? "All finish gates passed and result.json is ready."
                          : "Clock stopped at the finish event."}
                    </span>
                  </div>
                  <button type="button" onClick={() => setNewSwarmOpen(true)}>
                    Start another swarm
                  </button>
                </div>
              )}

              {section === "tasks" && <MetricsStrip kpis={mission.kpis} />}

              {section === "tasks" && (
                <div className="cockpit-grid">
                  <div className="cockpit-primary">
                    <TaskTimeline
                      missionId={missionId}
                      tasks={mission.tasks}
                      totalSeconds={mission.seconds}
                      viewMode={viewMode}
                      onViewModeChange={setViewMode}
                      selectedRole={effectiveSelectedRole}
                      expandedTaskIds={missionExpandedTaskIds}
                      drafts={missionDrafts}
                      checklistDrafts={missionChecklistDrafts}
                      busyByTask={missionBusyByTask}
                      missionActive={missionActive}
                      stale={stale}
                      options={options}
                      search={search}
                      characters={characters}
                      focusRequest={pendingTaskFocus}
                      onClearFocusRequest={clearPendingTaskFocus}
                      onToggleTask={(task) => handleToggleTask(missionId, task)}
                      onOpenWorker={handleOpenWorker}
                      onUpdateDraft={(taskId, updater) =>
                        handleUpdateDraft(missionId, taskId, updater)
                      }
                      onUpdateChecklistDraft={(itemId, patch) =>
                        handleUpdateChecklistDraft(missionId, itemId, patch)
                      }
                      onAcknowledgeChanges={(task) => handleAcknowledgeChanges(missionId, task)}
                      onApprove={(task) => void handleApprove(missionId, task)}
                      onRequestChanges={(task) => void handleRequestChanges(missionId, task)}
                      onViewDiff={(role) => handleOpenDiff(missionId, role)}
                      onReapRole={(target, reason) => handleReapRole(target, reason)}
                      onResolveChecklist={(mId, id, why, ev) =>
                        handleResolveItem(mId, id, why, ev)
                      }
                    />
                  </div>

                  <div className="cockpit-rail">
                    {!phoneWorkerViewOpen && renderWorkerView()}
                    <WaitBreakdownCard rows={mission.wait_by_author} />
                    <ActivityFeedCard
                      decisions={mission.decisions}
                      gates={mission.gates}
                      events={mission.events}
                      search={search}
                      onOpenGates={() => setSection("gates")}
                      onOpenWorker={handleOpenWorker}
                    />
                  </div>
                </div>
              )}

              {section !== "tasks" && (
                <div className={inspectorOpen && !isPhone ? "cockpit-grid" : undefined}>
                  <div className={inspectorOpen && !isPhone ? "cockpit-primary" : undefined}>
                    {section === "agents" && (
                      <AgentsView
                        mission={mission}
                        missionActive={missionActive}
                        stale={stale}
                        search={search}
                        characters={characters}
                        reapingRole={reapingRoleForCurrent}
                        onInspectAgent={handleOpenWorker}
                        onViewDiff={(role) => handleOpenDiff(missionId, role)}
                        onReapRole={(target, reason) => handleReapRole(target, reason)}
                        onStopLead={(target, reason) => handleStopLead(target, reason)}
                      />
                    )}

                    {section === "codebase" && (
                      <CodebaseView
                        setup={setup}
                        mission={mission}
                        search={search}
                        characters={characters}
                        onInspectAgent={handleOpenWorker}
                        onViewDiff={(role) => handleOpenDiff(missionId, role)}
                      />
                    )}

                    {section === "gates" && (
                      <GatesView
                        mission={mission}
                        missionActive={missionActive}
                        stale={stale}
                        finishing={finishingCurrent}
                        aborting={abortingCurrent}
                        resolvingId={resolvingIdForCurrent}
                        finishError={finishError}
                        checklistDrafts={missionChecklistDrafts}
                        onUpdateChecklistDraft={(itemId, patch) =>
                          handleUpdateChecklistDraft(missionId, itemId, patch)
                        }
                        onFinish={() => void handleFinishMission(missionId)}
                        onAllowPathsAndFinish={(paths) => void handleFinishMission(missionId, paths)}
                        onAbort={(target, reason) => handleAbortMission(target, reason)}
                        onResolveItem={(mId, id, why, ev) => handleResolveItem(mId, id, why, ev)}
                      />
                    )}
                  </div>

                  {inspectorOpen && !phoneWorkerViewOpen && (
                    <div className="cockpit-rail">
                      {renderWorkerView()}
                    </div>
                  )}
                </div>
              )}
            </>
          )}
        </main>
      </div>

      {phoneWorkerViewOpen && renderWorkerView()}

      <DiffDrawer
        open={diffTarget !== null}
        role={diffTarget?.role ?? ""}
        expectedHeadSha={
          diffTarget?.taskId &&
          draftsByKey[taskScopeKey(diffTarget.mission, diffTarget.taskId)]
            ? draftsByKey[taskScopeKey(diffTarget.mission, diffTarget.taskId)]!.baseline.head_sha
            : diffTarget?.expectedHeadSha ?? null
        }
        hasReviewBaseline={
          diffTarget?.taskId
            ? Boolean(draftsByKey[taskScopeKey(diffTarget.mission, diffTarget.taskId)])
            : Boolean(diffTarget?.hasReviewBaseline)
        }
        loading={diffLoading}
        error={diffError}
        diff={diffData}
        onRefreshReview={() => {
          void pollOnce(true);
          if (diffTarget) {
            void fetchDiff(diffTarget.mission, diffTarget.role, diffTarget.taskId);
          }
        }}
        onRetry={() => {
          if (diffTarget) {
            void fetchDiff(diffTarget.mission, diffTarget.role, diffTarget.taskId);
          }
        }}
        onClose={closeDiff}
      />

      <NewSwarmDialog
        open={newSwarmOpen}
        setup={setup}
        options={options}
        optionsError={optionsError}
        history={history}
        onLoadOptions={loadOptions}
        onRefreshHistory={() => pollOnce(true)}
        onSelectMission={handleSelectMission}
        onSubmit={async (payload: StartRequest) => {
          try {
            return await client.startMission(payload);
          } catch (err) {
            if (isAuthExpiredError(err)) {
              expireSession();
            }
            throw err;
          }
        }}
        onStarted={handleMissionStarted}
        onClose={() => setNewSwarmOpen(false)}
      />
    </div>
  );
}
