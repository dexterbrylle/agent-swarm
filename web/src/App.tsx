import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  ApiError,
  buildPrivateSessionLink,
  createApiClient,
  initSessionToken,
  type ApiClient,
} from "./api";
import { ActivityFeedCard } from "./components/ActivityFeedCard";
import { ConfirmInline } from "./components/ConfirmInline";
import { DiffDrawer } from "./components/DiffDrawer";
import type { ReviewDraft } from "./components/InlineReviewCard";
import { LiveAgentCard } from "./components/LiveAgentCard";
import { MetricsStrip } from "./components/MetricsStrip";
import { NewSwarmDialog } from "./components/NewSwarmDialog";
import {
  AgentsView,
  CodebaseView,
  EmptyMissionScreen,
  ErrorStateScreen,
  GatesView,
  NoTokenScreen,
  WaitingMissionScreen,
} from "./components/SecondaryViews";
import { Sidebar } from "./components/Sidebar";
import { TaskTimeline } from "./components/TaskTimeline";
import { TopBar } from "./components/TopBar";
import { WaitBreakdownCard } from "./components/WaitBreakdownCard";
import { buildInitialClaimCommands, captureReviewBaseline } from "./format";
import type {
  ConnectionState,
  DiffPayload,
  SetupInfo,
  SidebarSection,
  StartRequest,
  StartResponse,
  TaskRow,
  ViewMode,
  WatchSnapshot,
  WorkerOption,
} from "./types";

interface AppProps {
  readonly initialToken?: string | null;
  readonly clientOverride?: ApiClient;
}

function createInitialDraft(task: TaskRow): ReviewDraft {
  return {
    baseline: captureReviewBaseline(task),
    claimCommands: buildInitialClaimCommands(task),
    why: "",
    feedbackOpen: false,
    feedback: "",
    provider: "",
    profile: "",
    error: null,
  };
}

export function App({ initialToken, clientOverride }: AppProps = {}) {
  const [token] = useState<string | null>(() =>
    initialToken !== undefined ? initialToken : initSessionToken(),
  );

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
  const [section, setSection] = useState<SidebarSection>("tasks");
  const [viewMode, setViewMode] = useState<ViewMode>("timeline");
  const [search, setSearch] = useState<string>("");
  const [mobileMenuOpen, setMobileMenuOpen] = useState(false);

  const [snapshot, setSnapshot] = useState<WatchSnapshot | null>(null);
  const [connection, setConnection] = useState<ConnectionState>("connecting");
  const [pollError, setPollError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  // Persistent interactive UI state across polls
  const [expandedTaskIds, setExpandedTaskIds] = useState<Readonly<Record<string, true>>>({});
  const [drafts, setDrafts] = useState<Readonly<Record<string, ReviewDraft>>>({});
  const [busyByTask, setBusyByTask] = useState<
    Readonly<Record<string, "approve" | "request-changes" | "reap" | "resolve">>
  >({});

  // Diff drawer state
  const [diffTarget, setDiffTarget] = useState<{ readonly mission: string; readonly role: string } | null>(null);
  const [diffLoading, setDiffLoading] = useState(false);
  const [diffError, setDiffError] = useState<string | null>(null);
  const [diffData, setDiffData] = useState<DiffPayload | null>(null);

  // Mission-level actions
  const [newSwarmOpen, setNewSwarmOpen] = useState(false);
  const [finishing, setFinishing] = useState(false);
  const [finishError, setFinishError] = useState<{
    readonly message: string;
    readonly gates: Readonly<Record<string, unknown>> | null;
  } | null>(null);
  const [confirmHeaderAbort, setConfirmHeaderAbort] = useState(false);
  const [headerAbortReason, setHeaderAbortReason] = useState("");
  const [aborting, setAborting] = useState(false);
  const [reapingRole, setReapingRole] = useState<string | null>(null);
  const [resolvingId, setResolvingId] = useState<string | null>(null);

  // Refs for race-free, non-overlapping polling
  const selectedMissionRef = useRef(selectedMission);
  selectedMissionRef.current = selectedMission;

  const selectedRoleRef = useRef(selectedRole);
  selectedRoleRef.current = selectedRole;

  const intervalMsRef = useRef(1500);
  const pollTimerRef = useRef<number | null>(null);
  const inFlightAbortRef = useRef<AbortController | null>(null);
  const pollInFlightRef = useRef(false);
  const pollVersionRef = useRef(0);
  const mountedRef = useRef(true);
  const activeMutationsRef = useRef<Set<string>>(new Set());

  const loadOptions = useCallback(async () => {
    if (!client) return;
    try {
      const list = await client.getOptions();
      if (!mountedRef.current) return;
      setOptions(list);
      setOptionsError(null);
    } catch (err) {
      if (!mountedRef.current) return;
      setOptionsError(err instanceof Error ? err.message : "Could not load worker options.");
    }
  }, [client]);

  const pollOnce = useCallback(async (force: boolean = false) => {
    if (!client || !mountedRef.current) return;
    if (!force && pollInFlightRef.current) {
      return;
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
    const requestedRole = selectedRoleRef.current ?? undefined;

    try {
      const next = await client.getWatch(
        {
          ...(requestedMission ? { mission: requestedMission } : {}),
          ...(requestedRole ? { role: requestedRole } : {}),
        },
        controller.signal,
      );

      if (!mountedRef.current || version !== pollVersionRef.current) {
        return;
      }
      if (requestedMission !== selectedMissionRef.current) {
        return;
      }

      setSnapshot(next);
      setConnection("live");
      setPollError(null);
    } catch (err) {
      if (!mountedRef.current || version !== pollVersionRef.current) {
        return;
      }
      if (err instanceof DOMException && err.name === "AbortError") {
        return;
      }
      setConnection("disconnected");
      setPollError(err instanceof Error ? err.message : "Connection to dashboard lost.");
    } finally {
      if (version === pollVersionRef.current) {
        pollInFlightRef.current = false;
      }
      if (mountedRef.current && version === pollVersionRef.current) {
        const base = intervalMsRef.current;
        const delay = document.hidden ? Math.max(base * 4, 8000) : base;
        pollTimerRef.current = window.setTimeout(() => {
          void pollOnce(false);
        }, delay);
      }
    }
  }, [client]);

  const loadSetupAndStart = useCallback(async () => {
    if (!client) return;
    setSetupError(null);
    try {
      const info = await client.getSetup();
      if (!mountedRef.current) return;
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
      setConnection("disconnected");
      setSetupError(err instanceof Error ? err.message : "Could not connect to dashboard server.");
    }
  }, [client, loadOptions, pollOnce]);

  useEffect(() => {
    mountedRef.current = true;
    void loadSetupAndStart();
    return () => {
      mountedRef.current = false;
      if (pollTimerRef.current !== null) {
        window.clearTimeout(pollTimerRef.current);
      }
      inFlightAbortRef.current?.abort();
    };
  }, [loadSetupAndStart]);

  useEffect(() => {
    if (!client) return;
    function handleVisibility() {
      if (!document.hidden && setup) {
        void pollOnce(false);
      }
    }
    document.addEventListener("visibilitychange", handleVisibility);
    return () => document.removeEventListener("visibilitychange", handleVisibility);
  }, [client, setup, pollOnce]);

  const fetchDiff = useCallback(
    async (missionId: string, role: string) => {
      if (!client) return;
      setDiffLoading(true);
      setDiffError(null);
      try {
        const data = await client.getDiff({ mission: missionId, role });
        if (!mountedRef.current) return;
        setDiffData(data);
      } catch (err) {
        if (!mountedRef.current) return;
        setDiffError(err instanceof Error ? err.message : "Failed to load diff.");
      } finally {
        if (mountedRef.current) {
          setDiffLoading(false);
        }
      }
    },
    [client],
  );

  function handleSelectMission(missionId: string) {
    if (missionId === selectedMission) {
      return;
    }
    selectedMissionRef.current = missionId;
    selectedRoleRef.current = null;
    setSelectedMission(missionId);
    setSelectedRole(null);
    setExpandedTaskIds({});
    setDrafts({});
    setDiffTarget(null);
    setDiffData(null);
    setFinishError(null);
    setNotice(null);
    setConfirmHeaderAbort(false);
    void pollOnce(true);
  }

  function handleSelectRole(role: string) {
    selectedRoleRef.current = role;
    setSelectedRole(role);
    void pollOnce(true);
  }

  function handleToggleTask(task: TaskRow) {
    if (task.role !== null) {
      selectedRoleRef.current = task.role;
      setSelectedRole(task.role);
      void pollOnce(true);
    }
    setExpandedTaskIds((prev) => {
      if (prev[task.id]) {
        const next = { ...prev };
        delete next[task.id];
        return next;
      }
      return { ...prev, [task.id]: true };
    });
    setDrafts((prev) => {
      if (prev[task.id]) {
        return prev;
      }
      return { ...prev, [task.id]: createInitialDraft(task) };
    });
  }

  function handleUpdateDraft(taskId: string, updater: (prev: ReviewDraft) => ReviewDraft) {
    setDrafts((prev) => {
      const current = prev[taskId];
      if (!current) return prev;
      return { ...prev, [taskId]: updater(current) };
    });
  }

  function handleAcknowledgeChanges(task: TaskRow) {
    setDrafts((prev) => {
      const current = prev[task.id];
      const nextBaseline = captureReviewBaseline(task);
      const freshCommands = buildInitialClaimCommands(task);
      if (!current) {
        return { ...prev, [task.id]: createInitialDraft(task) };
      }
      return {
        ...prev,
        [task.id]: {
          ...current,
          baseline: nextBaseline,
          claimCommands: freshCommands,
          error: null,
        },
      };
    });
  }

  async function handleApprove(task: TaskRow) {
    if (!client || !snapshot || snapshot.kind !== "mission" || !task.role || !task.launch) {
      return;
    }
    const lockKey = `task:${task.id}`;
    if (activeMutationsRef.current.has(lockKey) || busyByTask[task.id]) {
      return;
    }
    activeMutationsRef.current.add(lockKey);
    const draft = drafts[task.id] ?? createInitialDraft(task);
    const claimCommands: Record<string, string> = {};
    for (const claim of task.claims) {
      if (claim.verdict === "VERIFIED" && claim.replay !== "verified" && claim.command !== null) {
        claimCommands[claim.id] = draft.claimCommands[claim.id] ?? claim.command;
      }
    }

    setBusyByTask((prev) => ({ ...prev, [task.id]: "approve" }));
    handleUpdateDraft(task.id, (prev) => ({ ...prev, error: null }));

    try {
      const res = await client.approveWorker({
        mission: snapshot.mission_id,
        role: task.role,
        launch: task.launch,
        head_sha: task.branch_status?.head_sha ?? null,
        claim_commands: claimCommands,
        ...(draft.why.trim() ? { why: draft.why.trim() } : {}),
      });
      if (!mountedRef.current) return;
      const parts = [`Approved ${task.role}.`];
      if (res.merged_sha) parts.push(`Merged ${res.merged_sha.slice(0, 7)}.`);
      if (res.verified.length > 0) parts.push(`Verified ${res.verified.length} claim(s).`);
      if (res.skipped_claims.length > 0) {
        parts.push(`Skipped ${res.skipped_claims.length} claim(s) without command.`);
      }
      setNotice(parts.join(" "));
      setExpandedTaskIds((prev) => {
        const next = { ...prev };
        delete next[task.id];
        return next;
      });
      await pollOnce(true);
    } catch (err) {
      if (!mountedRef.current) return;
      if (err instanceof ApiError) {
        handleUpdateDraft(task.id, (prev) => ({
          ...prev,
          error: {
            message: err.message,
            failedClaims: err.failedClaims,
            conflicts: err.conflicts,
          },
        }));
      } else {
        handleUpdateDraft(task.id, (prev) => ({
          ...prev,
          error: {
            message: err instanceof Error ? err.message : "Approval failed.",
            failedClaims: [],
            conflicts: [],
          },
        }));
      }
    } finally {
      activeMutationsRef.current.delete(lockKey);
      if (mountedRef.current) {
        setBusyByTask((prev) => {
          const next = { ...prev };
          delete next[task.id];
          return next;
        });
      }
    }
  }

  async function handleRequestChanges(task: TaskRow) {
    if (!client || !snapshot || snapshot.kind !== "mission" || !task.role || !task.launch) {
      return;
    }
    const lockKey = `task:${task.id}`;
    if (activeMutationsRef.current.has(lockKey) || busyByTask[task.id]) {
      return;
    }
    const draft = drafts[task.id];
    if (!draft || !draft.feedback.trim()) {
      return;
    }
    activeMutationsRef.current.add(lockKey);

    setBusyByTask((prev) => ({ ...prev, [task.id]: "request-changes" }));
    handleUpdateDraft(task.id, (prev) => ({ ...prev, error: null }));

    try {
      const res = await client.requestChanges({
        mission: snapshot.mission_id,
        role: task.role,
        launch: task.launch,
        feedback: draft.feedback.trim(),
        ...(draft.provider ? { provider: draft.provider } : {}),
        ...(draft.profile ? { profile: draft.profile } : {}),
      });
      if (!mountedRef.current) return;
      setNotice(`Requested changes from ${task.role}. Started revision ${res.role}.`);
      setExpandedTaskIds((prev) => {
        const next = { ...prev };
        delete next[task.id];
        return next;
      });
      handleUpdateDraft(task.id, (prev) => ({
        ...prev,
        feedback: "",
        feedbackOpen: false,
        error: null,
      }));
      await pollOnce(true);
    } catch (err) {
      if (!mountedRef.current) return;
      handleUpdateDraft(task.id, (prev) => ({
        ...prev,
        error: {
          message: err instanceof Error ? err.message : "Could not request changes.",
          failedClaims: [],
          conflicts: [],
        },
      }));
    } finally {
      activeMutationsRef.current.delete(lockKey);
      if (mountedRef.current) {
        setBusyByTask((prev) => {
          const next = { ...prev };
          delete next[task.id];
          return next;
        });
      }
    }
  }

  async function handleReapRole(role: string, reason: string) {
    if (!client || !snapshot || snapshot.kind !== "mission") {
      return;
    }
    const lockKey = `reap:${role}`;
    if (activeMutationsRef.current.has(lockKey) || reapingRole !== null) {
      return;
    }
    activeMutationsRef.current.add(lockKey);
    const matchingTask = snapshot.tasks.find((t) => t.role === role);
    setReapingRole(role);
    if (matchingTask) {
      setBusyByTask((prev) => ({ ...prev, [matchingTask.id]: "reap" }));
    }
    try {
      await client.reap({
        mission: snapshot.mission_id,
        role,
        ...(reason.trim() ? { reason: reason.trim() } : {}),
      });
      if (!mountedRef.current) return;
      setNotice(`Reaped worker ${role}.`);
      await pollOnce(true);
    } catch (err) {
      if (!mountedRef.current) return;
      setPollError(err instanceof Error ? err.message : `Failed to reap ${role}.`);
    } finally {
      activeMutationsRef.current.delete(lockKey);
      if (mountedRef.current) {
        setReapingRole(null);
        if (matchingTask) {
          setBusyByTask((prev) => {
            const next = { ...prev };
            delete next[matchingTask.id];
            return next;
          });
        }
      }
    }
  }

  async function handleStopLead(reason: string) {
    if (!client || !snapshot || snapshot.kind !== "mission") {
      return;
    }
    if (activeMutationsRef.current.has("reap:lead") || reapingRole !== null) {
      return;
    }
    activeMutationsRef.current.add("reap:lead");
    setReapingRole("__lead__");
    try {
      await client.reap({
        mission: snapshot.mission_id,
        lead: true,
        ...(reason.trim() ? { reason: reason.trim() } : {}),
      });
      if (!mountedRef.current) return;
      setNotice("Stopped autonomous lead.");
      await pollOnce(true);
    } catch (err) {
      if (!mountedRef.current) return;
      setPollError(err instanceof Error ? err.message : "Failed to stop lead.");
    } finally {
      activeMutationsRef.current.delete("reap:lead");
      if (mountedRef.current) {
        setReapingRole(null);
      }
    }
  }

  async function handleAbortMission(reason: string) {
    if (!client || !snapshot || snapshot.kind !== "mission") {
      return;
    }
    if (activeMutationsRef.current.has("abort") || aborting) {
      return;
    }
    activeMutationsRef.current.add("abort");
    setAborting(true);
    try {
      await client.reap({
        mission: snapshot.mission_id,
        abort: true,
        ...(reason.trim() ? { reason: reason.trim() } : {}),
      });
      if (!mountedRef.current) return;
      setNotice(`Aborted mission ${snapshot.mission_id}.`);
      setConfirmHeaderAbort(false);
      setHeaderAbortReason("");
      await pollOnce(true);
    } catch (err) {
      if (!mountedRef.current) return;
      setPollError(err instanceof Error ? err.message : "Failed to abort mission.");
    } finally {
      activeMutationsRef.current.delete("abort");
      if (mountedRef.current) {
        setAborting(false);
      }
    }
  }

  async function handleFinishMission() {
    if (!client || !snapshot || snapshot.kind !== "mission") {
      return;
    }
    if (activeMutationsRef.current.has("finish") || finishing) {
      return;
    }
    activeMutationsRef.current.add("finish");
    setFinishing(true);
    setFinishError(null);
    try {
      await client.finishMission(snapshot.mission_id);
      if (!mountedRef.current) return;
      setNotice(`Mission ${snapshot.mission_id} finished. All gates passed.`);
      await pollOnce(true);
    } catch (err) {
      if (!mountedRef.current) return;
      if (err instanceof ApiError) {
        setFinishError({ message: err.message, gates: err.gates });
      } else {
        setFinishError({
          message: err instanceof Error ? err.message : "Finish mission failed.",
          gates: null,
        });
      }
    } finally {
      activeMutationsRef.current.delete("finish");
      if (mountedRef.current) {
        setFinishing(false);
      }
    }
  }

  async function handleResolveItem(itemId: string, why: string, evidence: string) {
    if (!client || !snapshot || snapshot.kind !== "mission") {
      return;
    }
    const lockKey = `resolve:${itemId}`;
    if (activeMutationsRef.current.has(lockKey) || resolvingId !== null) {
      return;
    }
    activeMutationsRef.current.add(lockKey);
    setResolvingId(itemId);
    setBusyByTask((prev) => ({ ...prev, [itemId]: "resolve" }));
    try {
      await client.resolveItem({
        mission: snapshot.mission_id,
        item_id: itemId,
        why,
        ...(evidence ? { evidence } : {}),
      });
      if (!mountedRef.current) return;
      setNotice(`Resolved checklist item ${itemId}.`);
      await pollOnce(true);
    } catch (err) {
      if (!mountedRef.current) return;
      setPollError(err instanceof Error ? err.message : `Failed to resolve ${itemId}.`);
    } finally {
      activeMutationsRef.current.delete(lockKey);
      if (mountedRef.current) {
        setResolvingId(null);
        setBusyByTask((prev) => {
          const next = { ...prev };
          delete next[itemId];
          return next;
        });
      }
    }
  }

  function handleOpenDiff(role: string) {
    if (!snapshot || snapshot.kind !== "mission") {
      return;
    }
    setDiffTarget({ mission: snapshot.mission_id, role });
    setDiffData(null);
    void fetchDiff(snapshot.mission_id, role);
  }

  async function handleCopySessionLink(): Promise<boolean> {
    if (!token) {
      return false;
    }
    const url = buildPrivateSessionLink(token);
    try {
      if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
        await navigator.clipboard.writeText(url);
        return true;
      }
    } catch {
      // Fallback below
    }
    return false;
  }

  function handleMissionStarted(response: StartResponse) {
    selectedMissionRef.current = response.mission;
    selectedRoleRef.current = null;
    setSelectedMission(response.mission);
    setSelectedRole(null);
    setSection("tasks");
    setExpandedTaskIds({});
    setDrafts({});
    setFinishError(null);
    setNotice(
      response.errors.length > 0
        ? `Started ${response.mission} with warnings: ${response.errors.join("; ")}`
        : `Started mission ${response.mission}.`,
    );
    void pollOnce(true);
  }

  if (!client) {
    return <NoTokenScreen />;
  }

  const history = snapshot ? snapshot.history : [];
  const mission = snapshot?.kind === "mission" ? snapshot : null;
  const missionActive = mission !== null && mission.mode === "active" && !mission.aborted;

  const reviewCount = mission ? mission.kpis.waiting_on_you.count : 0;
  const agentCount = mission ? mission.workers.length + (mission.lead ? 1 : 0) : 0;
  const branchCount = mission ? mission.tasks.filter((t) => t.branch_status !== null).length : 0;
  const gatesPassed = mission
    ? mission.gates.filter((g) => g.status.toLowerCase() === "ok").length
    : 0;
  const gatesSummary = mission && mission.gates.length > 0 ? `${gatesPassed}/${mission.gates.length}` : "";

  const effectiveSelectedRole = selectedRole ?? mission?.selected ?? null;

  return (
    <div className="app-shell">
      <Sidebar
        setup={setup}
        section={section}
        onSelectSection={setSection}
        history={history}
        selectedMission={selectedMission}
        activeMissionId={mission?.mission_id ?? null}
        onSelectMission={handleSelectMission}
        reviewCount={reviewCount}
        agentCount={agentCount}
        branchCount={branchCount}
        gatesSummary={gatesSummary}
        mobileOpen={mobileMenuOpen}
        onCloseMobile={() => setMobileMenuOpen(false)}
      />

      <div className="workspace-main">
        <TopBar
          project={setup?.project ?? ""}
          section={section}
          connection={connection}
          search={search}
          onSearchChange={setSearch}
          onCopySessionLink={handleCopySessionLink}
          canFinish={missionActive}
          finishing={finishing}
          onFinishMission={handleFinishMission}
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

          {finishError && section !== "gates" && (
            <div className="banner banner-error" role="alert">
              <div>
                <strong>{finishError.message}</strong>
                {finishError.gates && (
                  <p className="text-secondary" style={{ marginTop: "3px" }}>
                    Open the Gates view to inspect full gate output.
                  </p>
                )}
              </div>
              <button type="button" onClick={() => setSection("gates")}>
                Open gates
              </button>
            </div>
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
              title="Disconnected from dashboard"
              message={pollError}
              onRetry={() => void pollOnce()}
            />
          )}

          {!setupError && !pollError && !snapshot && (
            <section className="state-screen" aria-label="Loading">
              <p className="text-secondary">Loading mission cockpit...</p>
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

          {mission && (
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

                {missionActive && !confirmHeaderAbort && (
                  <div className="mission-header-actions">
                    <button
                      type="button"
                      className="btn-ghost"
                      onClick={() => setConfirmHeaderAbort(true)}
                      disabled={aborting}
                    >
                      Abort mission
                    </button>
                  </div>
                )}
              </div>

              {confirmHeaderAbort && (
                <ConfirmInline
                  message={`Abort mission "${mission.mission_id}"? Running workers and any active lead will be stopped.`}
                  confirmLabel="Confirm abort"
                  busy={aborting}
                  busyLabel="Aborting..."
                  reason={headerAbortReason}
                  onReasonChange={setHeaderAbortReason}
                  onConfirm={() => void handleAbortMission(headerAbortReason)}
                  onCancel={() => {
                    setConfirmHeaderAbort(false);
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
                      {mission.aborted
                        ? "This mission was aborted."
                        : "Mission finished."}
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

              <MetricsStrip kpis={mission.kpis} />

              {section === "tasks" && (
                <div className="cockpit-grid">
                  <div className="cockpit-primary">
                    <TaskTimeline
                      tasks={mission.tasks}
                      totalSeconds={mission.seconds}
                      viewMode={viewMode}
                      onViewModeChange={setViewMode}
                      selectedRole={effectiveSelectedRole}
                      expandedTaskIds={expandedTaskIds}
                      drafts={drafts}
                      busyByTask={busyByTask}
                      missionActive={missionActive}
                      options={options}
                      search={search}
                      onToggleTask={handleToggleTask}
                      onUpdateDraft={handleUpdateDraft}
                      onAcknowledgeChanges={handleAcknowledgeChanges}
                      onApprove={(task) => void handleApprove(task)}
                      onRequestChanges={(task) => void handleRequestChanges(task)}
                      onViewDiff={handleOpenDiff}
                      onReapRole={(role, reason) => handleReapRole(role, reason)}
                      onResolveChecklist={(id, why, ev) => handleResolveItem(id, why, ev)}
                    />
                  </div>

                  <div className="cockpit-rail">
                    <LiveAgentCard
                      selectedRole={effectiveSelectedRole}
                      tasks={mission.tasks}
                      workers={mission.workers}
                      lead={mission.lead}
                      output={mission.output}
                      nextAction={mission.next_action}
                      missionActive={missionActive}
                      reaping={reapingRole !== null}
                      onSelectRole={handleSelectRole}
                      onReapRole={(role, reason) => handleReapRole(role, reason)}
                      onStopLead={(reason) => handleStopLead(reason)}
                    />
                    <WaitBreakdownCard rows={mission.wait_by_author} />
                    <ActivityFeedCard
                      decisions={mission.decisions}
                      gates={mission.gates}
                      events={mission.events}
                      search={search}
                    />
                  </div>
                </div>
              )}

              {section === "agents" && (
                <AgentsView
                  mission={mission}
                  reapingRole={reapingRole}
                  onInspectAgent={(role) => {
                    handleSelectRole(role);
                    setSection("tasks");
                  }}
                  onViewDiff={handleOpenDiff}
                  onReapRole={(role, reason) => handleReapRole(role, reason)}
                  onStopLead={(reason) => handleStopLead(reason)}
                />
              )}

              {section === "codebase" && (
                <CodebaseView setup={setup} mission={mission} onViewDiff={handleOpenDiff} />
              )}

              {section === "gates" && (
                <GatesView
                  mission={mission}
                  finishing={finishing}
                  aborting={aborting}
                  resolvingId={resolvingId}
                  finishError={finishError}
                  onFinish={() => void handleFinishMission()}
                  onAbort={(reason) => handleAbortMission(reason)}
                  onResolveItem={(id, why, ev) => handleResolveItem(id, why, ev)}
                />
              )}
            </>
          )}
        </main>
      </div>

      <DiffDrawer
        open={diffTarget !== null}
        role={diffTarget?.role ?? ""}
        loading={diffLoading}
        error={diffError}
        diff={diffData}
        onRetry={() => {
          if (diffTarget) {
            void fetchDiff(diffTarget.mission, diffTarget.role);
          }
        }}
        onClose={() => setDiffTarget(null)}
      />

      <NewSwarmDialog
        open={newSwarmOpen}
        setup={setup}
        options={options}
        optionsError={optionsError}
        onLoadOptions={loadOptions}
        onSubmit={(payload: StartRequest) => client.startMission(payload)}
        onStarted={handleMissionStarted}
        onClose={() => setNewSwarmOpen(false)}
      />
    </div>
  );
}
