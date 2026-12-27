import { useEffect, useId, useRef, useState } from "react";
import { ApiError } from "../api";
import { formatTokens, formatUsd } from "../format";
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
import { useFocusTrap } from "./useFocusTrap";

interface NewSwarmDialogProps {
  readonly open: boolean;
  readonly setup: SetupInfo | null;
  readonly options: readonly WorkerOption[];
  readonly optionsError: string | null;
  readonly onLoadOptions: () => Promise<void>;
  readonly onSubmit: (payload: StartRequest) => Promise<StartResponse>;
  readonly onStarted: (response: StartResponse) => void;
  readonly onClose: () => void;
}

interface WorkerDraft {
  readonly key: number;
  readonly role: string;
  readonly optionIndex: number;
  readonly task: string;
  readonly write: boolean;
}

const PLAYBOOKS = ["implement", "investigate", "arena", "interrogate"] as const;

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

function defaultOptionIndex(options: readonly WorkerOption[], rowIndex: number): number {
  const preferredProfile = rowIndex === 0 ? "scout" : "worker";
  const prefIdx = options.findIndex((o) => o.installed && o.profile === preferredProfile);
  if (prefIdx >= 0) {
    return prefIdx;
  }
  const firstInstalled = options.findIndex((o) => o.installed);
  return firstInstalled >= 0 ? firstInstalled : 0;
}

export function NewSwarmDialog({
  open,
  setup,
  options,
  optionsError,
  onLoadOptions,
  onSubmit,
  onStarted,
  onClose,
}: NewSwarmDialogProps) {
  const titleId = useId();
  const panelRef = useRef<HTMLDivElement | null>(null);
  const nextKeyRef = useRef(1);

  const leads: readonly LeadOption[] = setup?.leads ?? [];
  const firstAvailableLead = leads.find((l) => l.available)?.harness ?? null;

  const [mode, setMode] = useState<"lead" | "wave">("lead");
  const [objective, setObjective] = useState("");
  const [done, setDone] = useState("");
  const [testCmd, setTestCmd] = useState("");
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

  useFocusTrap(open, panelRef, onClose, !submitting);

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
        { key: k1, role: "scout", optionIndex: defaultOptionIndex(options, 0), task: "", write: false },
        { key: k2, role: "worker-1", optionIndex: defaultOptionIndex(options, 1), task: "", write: false },
      ];
    });
  }, [open, options]);

  if (!open) {
    return null;
  }

  const budget = buildBudget({ maxUsd, maxTokens, maxSpawns, maxWaves, wallTimeout });
  const budgetSummaryParts: string[] = [];
  if (budget?.max_usd !== undefined) budgetSummaryParts.push(`Max spend ${formatUsd(budget.max_usd)}`);
  if (budget?.max_tokens !== undefined) budgetSummaryParts.push(`Max tokens ${formatTokens(budget.max_tokens)}`);
  if (budget?.max_spawns !== undefined) budgetSummaryParts.push(`Max spawns ${budget.max_spawns}`);
  if (budget?.max_waves !== undefined) budgetSummaryParts.push(`Max waves ${budget.max_waves}`);
  if (budget?.wall_timeout_s !== undefined) budgetSummaryParts.push(`Wall timeout ${budget.wall_timeout_s}s`);

  function addWorkerRow() {
    if (workers.length >= 20) {
      return;
    }
    const key = nextKeyRef.current++;
    const idx = workers.length;
    setWorkers((prev) => [
      ...prev,
      {
        key,
        role: `worker-${idx + 1}`,
        optionIndex: defaultOptionIndex(options, idx),
        task: "",
        write: false,
      },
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
        const opt = options[merged.optionIndex];
        if (opt && !opt.can_write) {
          return { ...merged, write: false };
        }
        return merged;
      }),
    );
  }

  async function handleSubmit(event: React.FormEvent) {
    event.preventDefault();
    if (submitting) {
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
        const opt = options[row.optionIndex];
        if (!opt || !opt.installed) {
          setErrorMsg(`Select an installed profile for worker "${row.role || "unnamed"}".`);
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
        ...(heldOut.length > 0 ? { held_out: heldOut } : {}),
        ...(budget ? { budget } : {}),
      };
    }

    setSubmitting(true);
    try {
      const response = await onSubmit(payload);
      setObjective("");
      setDone("");
      setTestCmd("");
      setHeldOutText("");
      setChecksText("");
      setWorkers([]);
      onStarted(response);
      onClose();
    } catch (err) {
      if (err instanceof ApiError) {
        setErrorMsg(err.message);
        setErrorDetails(err.errors);
      } else if (err instanceof Error) {
        setErrorMsg(err.message);
      } else {
        setErrorMsg("Failed to start swarm.");
      }
    } finally {
      setSubmitting(false);
    }
  }

  const hasInstalledOption = options.some((o) => o.installed);
  const canSubmit =
    !submitting &&
    (mode === "lead" ? selectedLead !== null : workers.length > 0 && hasInstalledOption);

  return (
    <div
      className="modal-backdrop"
      onClick={(e) => {
        if (e.target === e.currentTarget && !submitting) {
          onClose();
        }
      }}
    >
      <div
        ref={panelRef}
        className="modal-panel"
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        tabIndex={-1}
      >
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

        <div className="modal-tabs" role="tablist" aria-label="Launch mode">
          <button
            type="button"
            role="tab"
            id="tab-lead"
            aria-selected={mode === "lead"}
            aria-controls="panel-swarm-form"
            className="modal-tab"
            disabled={submitting}
            onClick={() => setMode("lead")}
          >
            Autonomous lead
          </button>
          <button
            type="button"
            role="tab"
            id="tab-wave"
            aria-selected={mode === "wave"}
            aria-controls="panel-swarm-form"
            className="modal-tab"
            disabled={submitting}
            onClick={() => setMode("wave")}
          >
            Custom wave
          </button>
        </div>

        <form id="panel-swarm-form" onSubmit={handleSubmit} style={{ display: "contents" }}>
          <div className="modal-body" role="tabpanel" aria-labelledby={mode === "lead" ? "tab-lead" : "tab-wave"}>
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
                            <span className="text-amber" style={{ fontSize: "11px" }}>
                              {lead.reason || "Unavailable"}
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

                <div className="banner banner-amber" role="note">
                  <div>
                    <strong>Launching confirms this mission.</strong>
                    <p className="text-secondary" style={{ marginTop: "3px" }}>
                      The autonomous lead runs headless with an explicit tool allowlist using your local CLI accounts.{" "}
                      {budgetSummaryParts.length > 0
                        ? `Budget: ${budgetSummaryParts.join(" · ")}.`
                        : "Budget: default mission limits apply."}
                    </p>
                  </div>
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
                    const selectedOption = options[row.optionIndex];
                    const writeDisabled = submitting || !selectedOption?.can_write;
                    const writeReason =
                      selectedOption && !selectedOption.can_write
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
                              value={row.optionIndex}
                              disabled={submitting}
                              onChange={(e) =>
                                updateWorkerRow(row.key, { optionIndex: Number(e.target.value) })
                              }
                            >
                              {options.map((opt, optIdx) => (
                                <option
                                  key={`${opt.profile}-${opt.provider}-${optIdx}`}
                                  value={optIdx}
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
                              ))}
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
                              checked={selectedOption?.can_write ? row.write : false}
                              disabled={writeDisabled}
                              onChange={(e) => updateWorkerRow(row.key, { write: e.target.checked })}
                            />
                            <span>Allow edit access in a separate Git worktree</span>
                          </label>
                          {writeReason && (
                            <p className="text-amber" style={{ fontSize: "11px", marginTop: "3px" }}>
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
            </div>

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
                    placeholder="10"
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
                    placeholder="500000"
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
                    placeholder="8"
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
                    placeholder="3"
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
                    placeholder="1800"
                  />
                </label>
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
    </div>
  );
}
