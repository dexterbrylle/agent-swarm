import { useEffect, useId, useRef, useState } from "react";
import { ApiError } from "../api";
import { formatMissionLabel, formatTokens, formatUsd } from "../format";
import type {
  LeadHarness,
  LeadOption,
  SetupInfo,
  StartBudget,
  StartRequest,
  StartResponse,
  StartWorkerPlan,
  WorkerOption,
} from "../types";
import "../styles/dialogs.css";

interface DialogScrollLockState {
  count: number;
  htmlOverflow: string;
  bodyOverflow: string;
  htmlPaddingRight: string;
  bodyPaddingRight: string;
}

const DIALOG_SCROLL_LOCK = "__aswDialogScrollLock";
const DIALOG_STACK = "__aswDialogStack";

function dialogStack(): HTMLDialogElement[] {
  const holder = window as unknown as Record<string, unknown>;
  let stack = holder[DIALOG_STACK] as HTMLDialogElement[] | undefined;
  if (!stack) {
    stack = [];
    holder[DIALOG_STACK] = stack;
  }
  return stack;
}

function acquireDialogScrollLock(): () => void {
  const holder = window as unknown as Record<string, unknown>;
  let state = holder[DIALOG_SCROLL_LOCK] as DialogScrollLockState | undefined;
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

function isTopDialog(dialog: HTMLDialogElement | null): boolean {
  if (!dialog) {
    return false;
  }
  const stack = dialogStack();
  return stack[stack.length - 1] === dialog;
}

interface NewSwarmDialogProps {
  readonly open: boolean;
  readonly setup: SetupInfo | null;
  readonly options: readonly WorkerOption[];
  readonly optionsError: string | null;
  readonly history?: readonly string[];
  readonly onLoadOptions: () => Promise<void>;
  readonly onRefreshHistory?: () => Promise<readonly string[] | null>;
  readonly onSelectMission?: (missionId: string) => void;
  readonly onSubmit: (payload: StartRequest) => Promise<StartResponse>;
  readonly onStarted: (response: StartResponse) => void;
  readonly onClose: () => void;
}

interface WorkerDraft {
  readonly key: number;
  readonly role: string;
  readonly optionId: string;
  readonly selectedProfile: string;
  readonly selectedProvider: string;
  readonly task: string;
  readonly write: boolean;
}

interface AmbiguousStartState {
  readonly errorMessage: string;
  readonly priorHistory: readonly string[];
  readonly refreshedHistory: readonly string[] | null;
  readonly refreshing: boolean;
  readonly refreshError: string | null;
  readonly acknowledged: boolean;
}

const PLAYBOOKS = ["implement", "investigate", "arena", "interrogate"] as const;

function optionIdentity(opt: Pick<WorkerOption, "profile" | "provider">): string {
  return `${opt.profile}\0${opt.provider}`;
}

function parseOptionalNumber(raw: string): number | undefined {
  const trimmed = raw.trim();
  if (!trimmed) {
    return undefined;
  }
  const parsed = Number(trimmed);
  if (!Number.isFinite(parsed) || parsed <= 0) {
    return undefined;
  }
  return parsed;
}

function buildBudget(fields: {
  readonly maxUsd: string;
  readonly maxTokens: string;
  readonly maxSpawns: string;
  readonly maxWaves: string;
  readonly wallTimeout: string;
}): StartBudget | undefined {
  const max_usd = parseOptionalNumber(fields.maxUsd);
  const max_tokens = parseOptionalNumber(fields.maxTokens);
  const max_spawns = parseOptionalNumber(fields.maxSpawns);
  const max_waves = parseOptionalNumber(fields.maxWaves);
  const wall_timeout_s = parseOptionalNumber(fields.wallTimeout);

  const budget: {
    max_usd?: number;
    max_tokens?: number;
    max_spawns?: number;
    max_waves?: number;
    wall_timeout_s?: number;
  } = {};

  if (max_usd !== undefined) budget.max_usd = max_usd;
  if (max_tokens !== undefined) budget.max_tokens = Math.floor(max_tokens);
  if (max_spawns !== undefined) budget.max_spawns = Math.floor(max_spawns);
  if (max_waves !== undefined) budget.max_waves = Math.floor(max_waves);
  if (wall_timeout_s !== undefined) budget.wall_timeout_s = Math.floor(wall_timeout_s);

  return Object.keys(budget).length > 0 ? budget : undefined;
}

function parseLines(raw: string): readonly string[] {
  return raw
    .split(/[\n,]/)
    .map((line) => line.trim())
    .filter((line) => line.length > 0);
}

function defaultWorkerOption(
  options: readonly WorkerOption[],
  rowIndex: number,
): WorkerOption | null {
  const preferredProfile = rowIndex === 0 ? "scout" : "worker";
  const pref = options.find((o) => o.installed && o.profile === preferredProfile);
  if (pref) {
    return pref;
  }
  return options.find((o) => o.installed) ?? null;
}

function createWorkerDraft(
  key: number,
  role: string,
  opt: WorkerOption | null,
): WorkerDraft {
  return {
    key,
    role,
    optionId: opt ? optionIdentity(opt) : "",
    selectedProfile: opt?.profile ?? "",
    selectedProvider: opt?.provider ?? "",
    task: "",
    write: false,
  };
}

export function NewSwarmDialog({
  open,
  setup,
  options,
  optionsError,
  history = [],
  onLoadOptions,
  onRefreshHistory,
  onSelectMission,
  onSubmit,
  onStarted,
  onClose,
}: NewSwarmDialogProps) {
  const titleId = useId();
  const allowedPathsHelpId = useId();
  const dialogRef = useRef<HTMLDialogElement | null>(null);
  const nextKeyRef = useRef(1);
  const mountedRef = useRef(true);
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;

  const leads: readonly LeadOption[] = setup?.leads ?? [];
  const firstAvailableLead = leads.find((l) => l.available)?.harness ?? null;

  const [mode, setMode] = useState<"lead" | "wave">("lead");
  const [objective, setObjective] = useState("");
  const [done, setDone] = useState("");
  const [testCmd, setTestCmd] = useState("");
  const [allowedPrefixesText, setAllowedPrefixesText] = useState("");
  const [heldOutText, setHeldOutText] = useState("");
  const [maxUsd, setMaxUsd] = useState("");
  const [maxTokens, setMaxTokens] = useState("");
  const [maxSpawns, setMaxSpawns] = useState("");
  const [maxWaves, setMaxWaves] = useState("");
  const [wallTimeout, setWallTimeout] = useState("");

  // Lead fields
  const [selectedLead, setSelectedLead] = useState<LeadHarness | null>(firstAvailableLead);
  const [playbook, setPlaybook] = useState<string>("implement");
  const [checksText, setChecksText] = useState("");

  // Wave fields
  const [workers, setWorkers] = useState<readonly WorkerDraft[]>([]);

  const [submitting, setSubmitting] = useState(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [errorDetails, setErrorDetails] = useState<readonly string[]>([]);
  const [ambiguousStart, setAmbiguousStart] = useState<AmbiguousStartState | null>(null);
  const canEscapeRef = useRef(!submitting);
  canEscapeRef.current = !submitting;

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  useEffect(() => {
    if (!open) {
      return;
    }
    const dialog = dialogRef.current;
    if (!dialog) {
      return;
    }
    const opener = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    const releaseScroll = acquireDialogScrollLock();
    const stack = dialogStack();
    stack.push(dialog);
    if (!dialog.hasAttribute("open")) {
      if (typeof dialog.showModal === "function") {
        dialog.showModal();
      } else {
        dialog.setAttribute("open", "");
      }
    }
    function handleKeyDown(event: KeyboardEvent) {
      if (event.key !== "Escape" || !isTopDialog(dialog)) {
        return;
      }
      event.preventDefault();
      if (canEscapeRef.current) {
        onCloseRef.current();
      }
    }
    document.addEventListener("keydown", handleKeyDown);
    return () => {
      document.removeEventListener("keydown", handleKeyDown);
      const index = stack.lastIndexOf(dialog);
      if (index >= 0) {
        stack.splice(index, 1);
      }
      if (typeof dialog.close === "function") {
        dialog.close();
      } else {
        dialog.removeAttribute("open");
      }
      releaseScroll();
      if (opener && opener.isConnected) {
        opener.focus();
      }
    };
  }, [open]);

  useEffect(() => {
    if (!open) {
      return;
    }
    setErrorMsg(null);
    setErrorDetails([]);
    void onLoadOptions();
  }, [open, onLoadOptions]);

  useEffect(() => {
    if (!open) {
      return;
    }
    const available = leads.find((l) => l.available)?.harness ?? null;
    setSelectedLead((prev) => {
      if (prev && leads.some((l) => l.harness === prev && l.available)) {
        return prev;
      }
      return available;
    });
  }, [open, leads]);

  useEffect(() => {
    if (!open || options.length === 0) {
      return;
    }
    setWorkers((prev) => {
      if (prev.length > 0) {
        return prev;
      }
      const k1 = nextKeyRef.current++;
      const k2 = nextKeyRef.current++;
      return [
        createWorkerDraft(k1, "scout", defaultWorkerOption(options, 0)),
        createWorkerDraft(k2, "worker-1", defaultWorkerOption(options, 1)),
      ];
    });
  }, [open, options]);

  if (!open) {
    return null;
  }

  const defaultBudget = setup?.default_budget ?? null;
  const budget = buildBudget({ maxUsd, maxTokens, maxSpawns, maxWaves, wallTimeout });
  const effectiveMaxUsd = budget?.max_usd ?? defaultBudget?.max_usd;
  const effectiveMaxTokens = budget?.max_tokens ?? defaultBudget?.max_tokens;
  const effectiveMaxSpawns = budget?.max_spawns ?? defaultBudget?.max_spawns;
  const effectiveMaxWaves = budget?.max_waves ?? defaultBudget?.max_waves;
  const effectiveWallTimeout = budget?.wall_timeout_s ?? defaultBudget?.wall_timeout_s;

  const budgetSummaryParts: string[] = [];
  if (effectiveMaxUsd !== undefined) budgetSummaryParts.push(`Max spend ${formatUsd(effectiveMaxUsd)}`);
  if (effectiveMaxTokens !== undefined) budgetSummaryParts.push(`Max tokens ${formatTokens(effectiveMaxTokens)}`);
  if (effectiveMaxSpawns !== undefined) budgetSummaryParts.push(`Max spawns ${effectiveMaxSpawns}`);
  if (effectiveMaxWaves !== undefined) budgetSummaryParts.push(`Max waves ${effectiveMaxWaves}`);
  if (effectiveWallTimeout !== undefined) budgetSummaryParts.push(`Wall timeout ${effectiveWallTimeout}s`);

  function switchMode(nextMode: "lead" | "wave") {
    if (nextMode === mode) {
      return;
    }
    setMode(nextMode);
    setErrorMsg(null);
    setErrorDetails([]);
  }

  function resetForm() {
    setObjective("");
    setDone("");
    setTestCmd("");
    setAllowedPrefixesText("");
    setHeldOutText("");
    setChecksText("");
    setWorkers([]);
    setAmbiguousStart(null);
    setErrorMsg(null);
    setErrorDetails([]);
  }

  async function refreshAmbiguousHistory() {
    if (!onRefreshHistory) {
      setAmbiguousStart((prev) =>
        prev
          ? {
              ...prev,
              refreshing: false,
              refreshedHistory: [...history],
              refreshError: null,
            }
          : null,
      );
      return;
    }

    setAmbiguousStart((prev) =>
      prev
        ? {
            ...prev,
            refreshing: true,
            refreshError: null,
            acknowledged: false,
          }
        : null,
    );

    try {
      const nextHistory = await onRefreshHistory();
      if (!mountedRef.current) return;
      if (nextHistory === null) {
        setAmbiguousStart((prev) =>
          prev
            ? {
                ...prev,
                refreshing: false,
                refreshError: "Could not refresh mission list. Retry before starting again.",
              }
            : null,
        );
      } else {
        setAmbiguousStart((prev) =>
          prev
            ? {
                ...prev,
                refreshing: false,
                refreshedHistory: nextHistory,
                refreshError: null,
              }
            : null,
        );
      }
    } catch {
      if (!mountedRef.current) return;
      setAmbiguousStart((prev) =>
        prev
          ? {
              ...prev,
              refreshing: false,
              refreshError: "Could not refresh mission list. Retry before starting again.",
            }
          : null,
      );
    }
  }

  function addWorkerRow() {
    if (workers.length >= 20) {
      return;
    }
    const key = nextKeyRef.current++;
    const idx = workers.length;
    setWorkers((prev) => [
      ...prev,
      createWorkerDraft(key, `worker-${idx + 1}`, defaultWorkerOption(options, idx)),
    ]);
  }

  function removeWorkerRow(key: number) {
    setWorkers((prev) => prev.filter((w) => w.key !== key));
  }

  function updateWorkerRow(key: number, patch: Partial<WorkerDraft>) {
    setWorkers((prev) =>
      prev.map((w) => {
        if (w.key !== key) {
          return w;
        }
        const merged = { ...w, ...patch };
        const opt = options.find((o) => optionIdentity(o) === merged.optionId) ?? null;
        if (!opt || !opt.can_write) {
          return { ...merged, write: false };
        }
        return merged;
      }),
    );
  }

  function selectWorkerOption(key: number, nextOptionId: string) {
    const opt = options.find((o) => optionIdentity(o) === nextOptionId) ?? null;
    updateWorkerRow(key, {
      optionId: opt ? nextOptionId : "",
      selectedProfile: opt?.profile ?? "",
      selectedProvider: opt?.provider ?? "",
    });
  }

  const allWorkersValid =
    workers.length > 0 &&
    workers.every((row) => {
      const opt = options.find((o) => optionIdentity(o) === row.optionId);
      return opt !== undefined && opt.installed;
    });

  const ambiguousBlocksSubmit =
    ambiguousStart !== null &&
    (ambiguousStart.refreshing ||
      ambiguousStart.refreshError !== null ||
      !ambiguousStart.acknowledged);

  async function handleSubmit(event: React.FormEvent) {
    event.preventDefault();
    if (submitting || ambiguousBlocksSubmit) {
      return;
    }
    setErrorMsg(null);
    setErrorDetails([]);

    const trimmedObjective = objective.trim();
    const trimmedDone = done.trim();
    if (!trimmedObjective || !trimmedDone) {
      setErrorMsg("Enter both an objective and a done predicate.");
      return;
    }

    const trimmedTest = testCmd.trim();
    const allowedPrefixes = parseLines(allowedPrefixesText);
    const heldOut = parseLines(heldOutText);

    let payload: StartRequest;
    if (mode === "lead") {
      if (!selectedLead) {
        setErrorMsg("Select an available lead CLI.");
        return;
      }
      const checks = checksText
        .split("\n")
        .map((c) => c.trim())
        .filter((c) => c.length > 0);

      payload = {
        mode: "lead",
        objective: trimmedObjective,
        done: trimmedDone,
        lead: selectedLead,
        playbook,
        ...(trimmedTest ? { test: trimmedTest } : {}),
        ...(allowedPrefixes.length > 0 ? { allowed_prefixes: allowedPrefixes } : {}),
        ...(heldOut.length > 0 ? { held_out: heldOut } : {}),
        ...(budget ? { budget } : {}),
        ...(checks.length > 0 ? { checks } : {}),
      };
    } else {
      if (workers.length === 0) {
        setErrorMsg("Add at least one worker.");
        return;
      }
      const workerPlans: StartWorkerPlan[] = [];
      for (const row of workers) {
        const opt = options.find((o) => optionIdentity(o) === row.optionId);
        if (!opt || !opt.installed) {
          setErrorMsg(`Select an available profile for worker "${row.role || "unnamed"}".`);
          return;
        }
        workerPlans.push({
          role: row.role.trim(),
          task: row.task.trim(),
          profile: opt.profile,
          provider: opt.provider,
          write: opt.can_write ? row.write : false,
        });
      }

      payload = {
        mode: "wave",
        objective: trimmedObjective,
        done: trimmedDone,
        workers: workerPlans,
        ...(trimmedTest ? { test: trimmedTest } : {}),
        ...(allowedPrefixes.length > 0 ? { allowed_prefixes: allowedPrefixes } : {}),
        ...(heldOut.length > 0 ? { held_out: heldOut } : {}),
        ...(budget ? { budget } : {}),
      };
    }

    setAmbiguousStart(null);
    setSubmitting(true);
    try {
      const response = await onSubmit(payload);
      if (!mountedRef.current) return;
      resetForm();
      onStarted(response);
      onClose();
    } catch (err) {
      if (!mountedRef.current) return;
      if (err instanceof ApiError) {
        setErrorMsg(err.message);
        setErrorDetails(err.errors);
      } else {
        const message =
          err instanceof Error && err.message
            ? err.message
            : "No response received from the dashboard server.";
        setAmbiguousStart({
          errorMessage: message,
          priorHistory: [...history],
          refreshedHistory: onRefreshHistory ? null : [...history],
          refreshing: Boolean(onRefreshHistory),
          refreshError: null,
          acknowledged: false,
        });
        if (onRefreshHistory) {
          void refreshAmbiguousHistory();
        }
      }
    } finally {
      if (mountedRef.current) {
        setSubmitting(false);
      }
    }
  }

  const canSubmit =
    !submitting &&
    !ambiguousBlocksSubmit &&
    (mode === "lead" ? selectedLead !== null : allWorkersValid);

  const ambiguousHistoryList = ambiguousStart
    ? Array.from(new Set([...(ambiguousStart.refreshedHistory ?? []), ...history]))
    : history;
  const newlyAppearedMissions = ambiguousStart
    ? ambiguousHistoryList.filter((id) => !ambiguousStart.priorHistory.includes(id))
    : [];

  return (
    <dialog
      ref={dialogRef}
      className="modal-dialog"
      aria-labelledby={titleId}
      onCancel={(e) => {
        e.preventDefault();
        if (isTopDialog(dialogRef.current) && canEscapeRef.current) {
          onClose();
        }
      }}
      onClick={(e) => {
        if (e.target === e.currentTarget && !submitting) {
          onClose();
        }
      }}
    >
      <div className="modal-panel">
        <div className="modal-header">
          <h2 id={titleId} className="panel-title" style={{ fontSize: "15px" }}>
            New swarm
          </h2>
          <button
            type="button"
            onClick={onClose}
            disabled={submitting}
            aria-label="Close new swarm dialog"
          >
            Close
          </button>
        </div>

        <div className="modal-tabs" role="group" aria-label="Launch mode">
          <button
            type="button"
            id="tab-lead"
            aria-pressed={mode === "lead"}
            className="modal-tab"
            disabled={submitting}
            onClick={() => switchMode("lead")}
          >
            Autonomous lead
          </button>
          <button
            type="button"
            id="tab-wave"
            aria-pressed={mode === "wave"}
            className="modal-tab"
            disabled={submitting}
            onClick={() => switchMode("wave")}
          >
            Custom wave
          </button>
        </div>

        <form id="panel-swarm-form" onSubmit={handleSubmit} style={{ display: "contents" }}>
          <div className="modal-body">
            {ambiguousStart && (
              <div className="banner banner-amber" role="alert">
                <div style={{ display: "flex", flexDirection: "column", gap: "8px", width: "100%" }}>
                  <div>
                    <strong>The mission may have started.</strong>
                    <p className="text-secondary" style={{ marginTop: "3px" }}>
                      No confirmation was received from the server ({ambiguousStart.errorMessage}).
                      Check the refreshed mission list before trying again so you do not start a
                      duplicate mission.
                    </p>
                  </div>

                  {ambiguousStart.refreshing ? (
                    <p className="text-secondary">Refreshing mission list...</p>
                  ) : ambiguousStart.refreshError ? (
                    <div style={{ display: "flex", gap: "8px", alignItems: "center", flexWrap: "wrap" }}>
                      <span className="text-red">{ambiguousStart.refreshError}</span>
                      <button type="button" onClick={() => void refreshAmbiguousHistory()}>
                        Refresh mission list
                      </button>
                    </div>
                  ) : (
                    <>
                      {newlyAppearedMissions.length > 0 ? (
                        <div>
                          <div style={{ fontWeight: 500, marginBottom: "4px" }}>
                            New mission found after refresh:
                          </div>
                          <div style={{ display: "flex", gap: "6px", flexWrap: "wrap" }}>
                            {newlyAppearedMissions.map((id) => (
                              <button
                                key={id}
                                type="button"
                                onClick={() => {
                                  resetForm();
                                  onSelectMission?.(id);
                                  onClose();
                                }}
                              >
                                Open {formatMissionLabel(id)} ({id})
                              </button>
                            ))}
                          </div>
                        </div>
                      ) : (
                        <div style={{ display: "flex", gap: "8px", alignItems: "center", flexWrap: "wrap" }}>
                          <span className="text-secondary">
                            Mission list refreshed ({ambiguousHistoryList.length}{" "}
                            {ambiguousHistoryList.length === 1 ? "mission" : "missions"} recorded).
                          </span>
                          <button type="button" onClick={() => void refreshAmbiguousHistory()}>
                            Refresh mission list
                          </button>
                        </div>
                      )}

                      <label className="checkbox-row">
                        <input
                          type="checkbox"
                          checked={ambiguousStart.acknowledged}
                          onChange={(e) => {
                            const checked = e.target.checked;
                            setAmbiguousStart((prev) =>
                              prev ? { ...prev, acknowledged: checked } : null,
                            );
                          }}
                        />
                        <span>I checked the mission list and confirmed this swarm did not start</span>
                      </label>
                    </>
                  )}
                </div>
              </div>
            )}

            {errorMsg && (
              <div className="banner banner-error" role="alert">
                <div>
                  <strong>{errorMsg}</strong>
                  {errorDetails.length > 0 && (
                    <ul className="structured-error-list">
                      {errorDetails.map((detail) => (
                        <li key={detail}>{detail}</li>
                      ))}
                    </ul>
                  )}
                </div>
              </div>
            )}

            {optionsError && mode === "wave" && (
              <div className="banner banner-error" role="alert">
                {optionsError}
              </div>
            )}

            <label className="form-field">
              <span className="form-field-label">Objective</span>
              <textarea
                rows={2}
                required
                disabled={submitting}
                value={objective}
                onChange={(e) => setObjective(e.target.value)}
                placeholder="What should the swarm accomplish?"
              />
            </label>

            <label className="form-field">
              <span className="form-field-label">Done predicate</span>
              <input
                type="text"
                required
                disabled={submitting}
                value={done}
                onChange={(e) => setDone(e.target.value)}
                placeholder="Condition that proves the mission is done"
              />
            </label>

            {mode === "lead" ? (
              <>
                <div className="form-field">
                  <span className="form-field-label">Lead CLI</span>
                  <div className="lead-option-grid" role="group" aria-label="Lead CLI selection">
                    {leads.map((lead) => {
                      const active = selectedLead === lead.harness;
                      return (
                        <button
                          key={lead.harness}
                          type="button"
                          className="lead-option-card"
                          aria-pressed={active}
                          disabled={!lead.available || submitting}
                          onClick={() => setSelectedLead(lead.harness)}
                        >
                          <div style={{ display: "flex", justifyContent: "space-between", width: "100%", gap: "6px" }}>
                            <strong>{lead.harness}</strong>
                            <span className="mono text-secondary">{lead.provider || "—"}</span>
                          </div>
                          <span className="mono text-muted" style={{ fontSize: "11px" }}>
                            {lead.model || "default"}
                            {lead.effort ? ` · ${lead.effort}` : ""}
                          </span>
                          {!lead.available && (
                            <span className="note-neutral lead-option-reason" style={{ fontSize: "11px" }}>
                              Unavailable{lead.reason ? `: ${lead.reason}` : ""}
                            </span>
                          )}
                        </button>
                      );
                    })}
                  </div>
                </div>

                <div className="form-grid-2">
                  <label className="form-field">
                    <span className="form-field-label">Playbook</span>
                    <select
                      value={playbook}
                      disabled={submitting}
                      onChange={(e) => setPlaybook(e.target.value)}
                    >
                      {PLAYBOOKS.map((pb) => (
                        <option key={pb} value={pb}>
                          {pb}
                        </option>
                      ))}
                    </select>
                  </label>

                  <label className="form-field">
                    <span className="form-field-label">Initial checklist items (optional)</span>
                    <textarea
                      rows={2}
                      disabled={submitting}
                      value={checksText}
                      onChange={(e) => setChecksText(e.target.value)}
                      placeholder="One check per line"
                    />
                  </label>
                </div>
              </>
            ) : (
              <div>
                <div
                  style={{
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "space-between",
                    marginBottom: "8px",
                  }}
                >
                  <span className="form-field-label">Workers ({workers.length})</span>
                  <button
                    type="button"
                    onClick={addWorkerRow}
                    disabled={submitting || workers.length >= 20 || options.length === 0}
                  >
                    Add worker
                  </button>
                </div>

                <div style={{ display: "flex", flexDirection: "column", gap: "10px" }}>
                  {workers.map((row, idx) => {
                    const selectedOption =
                      options.find((o) => optionIdentity(o) === row.optionId) ?? null;
                    const optionUnavailable =
                      row.optionId !== "" && (!selectedOption || !selectedOption.installed);
                    const selectValue =
                      selectedOption && selectedOption.installed ? row.optionId : "";
                    const writeDisabled =
                      submitting || !selectedOption?.installed || !selectedOption?.can_write;
                    const writeReason =
                      selectedOption && selectedOption.installed && !selectedOption.can_write
                        ? selectedOption.write_error || "Write access is unavailable for this option."
                        : null;

                    return (
                      <fieldset key={row.key} className="worker-fieldset">
                        <legend className="sr-only">Worker {idx + 1}</legend>
                        <div className="worker-fieldset-top">
                          <label className="form-field">
                            <span>Role</span>
                            <input
                              type="text"
                              required
                              maxLength={64}
                              pattern="[A-Za-z0-9][A-Za-z0-9_.\-]*"
                              value={row.role}
                              disabled={submitting}
                              onChange={(e) => updateWorkerRow(row.key, { role: e.target.value })}
                            />
                          </label>

                          <label className="form-field">
                            <span>Profile</span>
                            <select
                              value={selectValue}
                              disabled={submitting}
                              onChange={(e) => selectWorkerOption(row.key, e.target.value)}
                            >
                              {selectValue === "" && (
                                <option value="" disabled>
                                  Select an available profile...
                                </option>
                              )}
                              {options.map((opt) => {
                                const id = optionIdentity(opt);
                                return (
                                  <option
                                    key={id}
                                    value={id}
                                    disabled={!opt.installed}
                                  >
                                    {[
                                      opt.profile,
                                      opt.provider,
                                      opt.model,
                                      opt.effort,
                                      !opt.installed ? "CLI not installed" : "",
                                    ]
                                      .filter(Boolean)
                                      .join(" · ")}
                                  </option>
                                );
                              })}
                            </select>
                          </label>

                          <button
                            type="button"
                            onClick={() => removeWorkerRow(row.key)}
                            disabled={submitting || workers.length <= 1}
                            aria-label={`Remove worker ${row.role || idx + 1}`}
                          >
                            Remove
                          </button>
                        </div>

                        {optionUnavailable && (
                          <p className="note-neutral" role="alert" style={{ fontSize: "11px" }}>
                            Previously selected profile ({row.selectedProfile} ·{" "}
                            {row.selectedProvider}) is no longer available. Choose another profile.
                          </p>
                        )}

                        <label className="form-field">
                          <span>Assignment</span>
                          <input
                            type="text"
                            required
                            value={row.task}
                            disabled={submitting}
                            onChange={(e) => updateWorkerRow(row.key, { task: e.target.value })}
                            placeholder="Describe this worker's part of the objective"
                          />
                        </label>

                        <div>
                          <label className="checkbox-row">
                            <input
                              type="checkbox"
                              checked={
                                selectedOption?.installed && selectedOption.can_write
                                  ? row.write
                                  : false
                              }
                              disabled={writeDisabled}
                              onChange={(e) => updateWorkerRow(row.key, { write: e.target.checked })}
                            />
                            <span>Allow edit access in a separate Git worktree</span>
                          </label>
                          {writeReason && (
                            <p className="note-neutral" style={{ fontSize: "11px", marginTop: "3px" }}>
                              {writeReason}
                            </p>
                          )}
                        </div>
                      </fieldset>
                    );
                  })}
                </div>
              </div>
            )}

            <div className="form-grid-2">
              <label className="form-field">
                <span className="form-field-label">Test command (optional)</span>
                <input
                  type="text"
                  className="mono"
                  disabled={submitting}
                  value={testCmd}
                  onChange={(e) => setTestCmd(e.target.value)}
                  placeholder="pytest -q"
                />
              </label>

              <label className="form-field">
                <span className="form-field-label">Paths the swarm may change (optional)</span>
                <input
                  type="text"
                  className="mono"
                  disabled={submitting}
                  value={allowedPrefixesText}
                  onChange={(e) => setAllowedPrefixesText(e.target.value)}
                  placeholder={(setup?.default_allowed_prefixes ?? []).join(", ")}
                  aria-describedby={allowedPathsHelpId}
                />
                <span id={allowedPathsHelpId} className="field-help">
                  Finish refuses changes elsewhere.
                </span>
              </label>
            </div>

            <label className="form-field">
              <span className="form-field-label">Held-out paths (optional)</span>
              <input
                type="text"
                className="mono"
                disabled={submitting}
                value={heldOutText}
                onChange={(e) => setHeldOutText(e.target.value)}
                placeholder="tests/held_out.py, tests/e2e"
              />
            </label>

            <div>
              <span className="form-field-label" style={{ display: "block", marginBottom: "6px" }}>
                Budget limits (optional)
              </span>
              <div className="form-grid-3">
                <label className="form-field">
                  <span>Max USD</span>
                  <input
                    type="number"
                    min="0"
                    step="any"
                    disabled={submitting}
                    value={maxUsd}
                    onChange={(e) => setMaxUsd(e.target.value)}
                    placeholder={defaultBudget ? String(defaultBudget.max_usd) : ""}
                  />
                </label>

                <label className="form-field">
                  <span>Max tokens</span>
                  <input
                    type="number"
                    min="1"
                    step="1"
                    disabled={submitting}
                    value={maxTokens}
                    onChange={(e) => setMaxTokens(e.target.value)}
                    placeholder={defaultBudget ? String(defaultBudget.max_tokens) : ""}
                  />
                </label>

                <label className="form-field">
                  <span>Max spawns</span>
                  <input
                    type="number"
                    min="1"
                    step="1"
                    disabled={submitting}
                    value={maxSpawns}
                    onChange={(e) => setMaxSpawns(e.target.value)}
                    placeholder={defaultBudget ? String(defaultBudget.max_spawns) : ""}
                  />
                </label>

                <label className="form-field">
                  <span>Max waves</span>
                  <input
                    type="number"
                    min="1"
                    step="1"
                    disabled={submitting}
                    value={maxWaves}
                    onChange={(e) => setMaxWaves(e.target.value)}
                    placeholder={defaultBudget ? String(defaultBudget.max_waves) : ""}
                  />
                </label>

                <label className="form-field">
                  <span>Wall timeout (s)</span>
                  <input
                    type="number"
                    min="1"
                    step="1"
                    disabled={submitting}
                    value={wallTimeout}
                    onChange={(e) => setWallTimeout(e.target.value)}
                    placeholder={defaultBudget ? String(defaultBudget.wall_timeout_s) : ""}
                  />
                </label>
              </div>
            </div>

            <div className="banner banner-neutral" role="note">
              <div>
                <strong>Launching confirms this mission.</strong>
                <p className="text-secondary" style={{ marginTop: "3px" }}>
                  {mode === "lead"
                    ? "The autonomous lead runs headless with an explicit tool allowlist using your local CLI accounts."
                    : "Workers launch immediately using your local CLI accounts."}{" "}
                  {budgetSummaryParts.length > 0
                    ? `Budget: ${budgetSummaryParts.join(" · ")}.`
                    : "Budget limits will load once setup completes."}
                </p>
              </div>
            </div>
          </div>

          <div className="modal-footer">
            <button type="button" onClick={onClose} disabled={submitting}>
              Cancel
            </button>
            <button type="submit" className="btn-neutral-light" disabled={!canSubmit}>
              {submitting
                ? "Starting..."
                : mode === "lead"
                  ? "Confirm and start lead"
                  : "Start wave"}
            </button>
          </div>
        </form>
      </div>
    </dialog>
  );
}
