import { useEffect, useRef, useState } from "react";
import { computeTimelineSpan, describeTaskTiming, formatDuration, type ReapWorkerTarget } from "../format";
import type {
  ChecklistResolutionDraft,
  TaskLane,
  TaskRow,
  ViewMode,
  WorkerOption,
} from "../types";
import { InlineReviewCard, type ReviewDraft } from "./InlineReviewCard";

export interface TaskFocusRequest {
  readonly missionId: string;
  readonly taskId: string;
  readonly seq: number;
}

interface TaskTimelineProps {
  readonly missionId: string;
  readonly tasks: readonly TaskRow[];
  readonly totalSeconds: number;
  readonly viewMode: ViewMode;
  readonly onViewModeChange: (mode: ViewMode) => void;
  readonly selectedRole: string | null;
  readonly expandedTaskIds: Readonly<Record<string, true>>;
  readonly drafts: Readonly<Record<string, ReviewDraft>>;
  readonly checklistDrafts: Readonly<Record<string, ChecklistResolutionDraft>>;
  readonly busyByTask: Readonly<Record<string, "approve" | "request-changes" | "reap" | "resolve">>;
  readonly missionActive: boolean;
  readonly options: readonly WorkerOption[];
  readonly search: string;
  readonly focusRequest: TaskFocusRequest | null;
  readonly onClearFocusRequest: () => void;
  readonly onToggleTask: (task: TaskRow) => void;
  readonly onUpdateDraft: (taskId: string, updater: (prev: ReviewDraft) => ReviewDraft) => void;
  readonly onUpdateChecklistDraft: (
    itemId: string,
    patch: Partial<ChecklistResolutionDraft>,
  ) => void;
  readonly onAcknowledgeChanges: (task: TaskRow) => void;
  readonly onApprove: (task: TaskRow) => void;
  readonly onRequestChanges: (task: TaskRow) => void;
  readonly onViewDiff: (role: string) => void;
  readonly onReapRole: (target: ReapWorkerTarget, reason: string) => Promise<boolean>;
  readonly onResolveChecklist: (
    missionId: string,
    itemId: string,
    why: string,
    evidence: string,
  ) => Promise<boolean>;
}

const EMPTY_CHECKLIST_DRAFT: ChecklistResolutionDraft = { why: "", evidence: "" };

const LANE_META: readonly { readonly id: TaskLane; readonly label: string }[] = [
  { id: "review", label: "Review" },
  { id: "in_progress", label: "In progress" },
  { id: "todo", label: "To do" },
  { id: "done", label: "Done" },
];

const LANE_EMPTY_TEXT: Readonly<Record<TaskLane, string>> = {
  review: "Nothing waiting for review.",
  in_progress: "No tasks in progress.",
  todo: "No tasks to do.",
  done: "No completed tasks yet.",
};

function laneSummary(lane: TaskLane, count: number): string {
  if (count === 0) {
    return "";
  }
  if (lane === "review") {
    return `${count} waiting on you`;
  }
  if (lane === "in_progress") {
    return `${count} running`;
  }
  if (lane === "todo") {
    return `${count} open`;
  }
  return `${count} settled`;
}

function verdictBadgeClass(verdict: string): string {
  const upper = verdict.toUpperCase();
  if (upper === "PASS") {
    return "pill pill-lime";
  }
  if (upper === "BLOCKED" || upper === "ISSUES") {
    return "pill pill-red";
  }
  return "pill";
}

export function TaskTimeline({
  missionId,
  tasks,
  totalSeconds,
  viewMode,
  onViewModeChange,
  selectedRole,
  expandedTaskIds,
  drafts,
  checklistDrafts,
  busyByTask,
  missionActive,
  options,
  search,
  focusRequest,
  onClearFocusRequest,
  onToggleTask,
  onUpdateDraft,
  onUpdateChecklistDraft,
  onAcknowledgeChanges,
  onApprove,
  onRequestChanges,
  onViewDiff,
  onReapRole,
  onResolveChecklist,
}: TaskTimelineProps) {
  const [collapsed, setCollapsed] = useState<Readonly<Record<TaskLane, boolean>>>({
    review: false,
    in_progress: false,
    todo: false,
    done: false,
  });
  const headingRef = useRef<HTMLHeadingElement | null>(null);
  const rowButtonRefs = useRef<Map<string, HTMLButtonElement>>(new Map());

  useEffect(() => {
    if (!focusRequest || focusRequest.missionId !== missionId) {
      return;
    }
    const targetButton = rowButtonRefs.current.get(focusRequest.taskId);
    if (targetButton && targetButton.isConnected) {
      targetButton.focus();
    } else {
      headingRef.current?.focus();
    }
    onClearFocusRequest();
  }, [focusRequest, missionId, tasks, viewMode, onClearFocusRequest]);

  function registerRowButton(taskId: string, el: HTMLButtonElement | null) {
    if (el) {
      rowButtonRefs.current.set(taskId, el);
    } else {
      rowButtonRefs.current.delete(taskId);
    }
  }

  const query = search.trim().toLowerCase();
  const visibleTasks = query
    ? tasks.filter((t) =>
        `${t.title} ${t.role ?? ""} ${t.provider} ${t.model} ${t.state} ${t.summary}`
          .toLowerCase()
          .includes(query),
      )
    : tasks;

  const grouped: Record<TaskLane, TaskRow[]> = {
    review: [],
    in_progress: [],
    todo: [],
    done: [],
  };
  for (const task of visibleTasks) {
    grouped[task.lane].push(task);
  }

  function toggleLane(lane: TaskLane) {
    setCollapsed((prev) => ({ ...prev, [lane]: !prev[lane] }));
  }

  const axisSeconds = Math.max(totalSeconds, 1);

  return (
    <section className="panel" aria-labelledby="timeline-heading">
      <div className="panel-header">
        <div className="panel-title-group">
          <h2 id="timeline-heading" ref={headingRef} tabIndex={-1} className="panel-title">
            Where each task waits
          </h2>
          <span className="panel-meta">
            {visibleTasks.length} {visibleTasks.length === 1 ? "task" : "tasks"}
          </span>
        </div>

        <div className="segmented" role="group" aria-label="Task view mode">
          <button
            type="button"
            aria-pressed={viewMode === "board"}
            onClick={() => onViewModeChange("board")}
          >
            Board
          </button>
          <button
            type="button"
            aria-pressed={viewMode === "timeline"}
            onClick={() => onViewModeChange("timeline")}
          >
            Timeline
          </button>
        </div>
      </div>

      <div className="timeline-toolbar">
        <div className="timeline-legend" aria-label="Legend">
          <span className="legend-item">
            <span className="swatch swatch-work" aria-hidden="true" />
            <span>Agent work</span>
          </span>
          <span className="legend-item">
            <span className="swatch swatch-wait" aria-hidden="true" />
            <span>Waiting on you</span>
          </span>
          <span className="legend-item">
            <span className="swatch swatch-done" aria-hidden="true" />
            <span>Settled wait</span>
          </span>
          <span className="legend-item">
            <span className="swatch swatch-todo" aria-hidden="true" />
            <span>To do</span>
          </span>
        </div>
        <span>Elapsed: {formatDuration(totalSeconds)}</span>
      </div>

      {viewMode === "timeline" ? (
        <div>
          <div className="timeline-axis" aria-hidden="true">
            <span>Task</span>
            <span className="timeline-axis-author">Author</span>
            <div className="timeline-axis-ticks">
              <span>0s</span>
              <span>{formatDuration(axisSeconds / 2)}</span>
              <span className="timeline-axis-now">Now</span>
            </div>
            <span className="timeline-axis-right">Wait / time</span>
          </div>

          {LANE_META.map(({ id, label }) => {
            const laneTasks = grouped[id];
            const isCollapsed = collapsed[id];
            return (
              <div key={id} className="lane-group">
                <button
                  type="button"
                  className="lane-header"
                  aria-expanded={!isCollapsed}
                  onClick={() => toggleLane(id)}
                >
                  <span className="lane-header-left">
                    <svg
                      className={`lane-chevron${isCollapsed ? " lane-chevron-collapsed" : ""}`}
                      width="12"
                      height="12"
                      viewBox="0 0 12 12"
                      fill="none"
                      aria-hidden="true"
                    >
                      <path
                        d="M3 4.5L6 7.5L9 4.5"
                        stroke="currentColor"
                        strokeWidth="1.5"
                        strokeLinecap="round"
                        strokeLinejoin="round"
                      />
                    </svg>
                    <span>{label}</span>
                    <span className="lane-count">{laneTasks.length}</span>
                  </span>
                  <span className={id === "review" && laneTasks.length > 0 ? "text-amber" : "text-muted"}>
                    {laneSummary(id, laneTasks.length)}
                  </span>
                </button>

                {!isCollapsed && laneTasks.length === 0 && (
                  <p className="text-muted" style={{ padding: "8px 14px", fontSize: "12px" }}>
                    {LANE_EMPTY_TEXT[id]}
                  </p>
                )}

                {!isCollapsed &&
                  laneTasks.map((task) => {
                    const isExpanded = Boolean(expandedTaskIds[task.id]);
                    const draft = drafts[task.id];
                    const span = computeTimelineSpan(task, axisSeconds);
                    const timingText = describeTaskTiming(task);
                    const rightMetric =
                      task.lane === "review" && task.wait_s > 0
                        ? formatDuration(task.wait_s)
                        : task.work_s > 0
                          ? formatDuration(task.work_s)
                          : task.wait_s > 0
                            ? formatDuration(task.wait_s)
                            : "—";
                    const authorLabel = task.role ?? (task.kind === "checklist" ? "Checklist" : task.kind);

                    return (
                      <div
                        key={task.id}
                        className={`timeline-row-wrap${isExpanded ? " expanded" : ""}`}
                      >
                        <button
                          ref={(el) => registerRowButton(task.id, el)}
                          type="button"
                          className="timeline-row"
                          aria-expanded={isExpanded}
                          aria-current={task.role !== null && selectedRole === task.role ? "true" : undefined}
                          aria-label={`${task.title}, ${authorLabel}, ${label}, ${timingText}`}
                          onClick={() => onToggleTask(task)}
                        >
                          <span className="row-title-col">
                            <span className="row-title-head">
                              <span className="row-title">{task.title}</span>
                              {task.lane === "review" && task.verdict && (
                                <span className={`verdict-badge ${verdictBadgeClass(task.verdict)}`}>
                                  {task.verdict}
                                </span>
                              )}
                            </span>
                            <span className="row-sub">
                              {task.state || label}
                              {task.lane !== "review" && task.verdict ? ` · ${task.verdict}` : ""}
                              {" · "}
                              {timingText}
                            </span>
                          </span>

                          <span className="row-author-col">
                            <span className="avatar" aria-hidden="true">
                              {authorLabel.slice(0, 1).toUpperCase()}
                            </span>
                            <span className="row-author-text">
                              <span className="row-author-name">{authorLabel}</span>
                              <span className="row-author-provider">
                                {task.provider || task.model || task.kind}
                              </span>
                            </span>
                          </span>

                          <span className="row-track-col" aria-hidden="true">
                            {task.lane === "todo" && !span.hasWork && !span.hasWait && (
                              <span className="bar-todo-line" />
                            )}
                            {span.hasWork && (
                              <span
                                className={`bar-segment ${task.lane === "done" ? "bar-work-done" : "bar-work"}`}
                                style={{
                                  left: `${span.workLeftPct}%`,
                                  width: `${span.workWidthPct}%`,
                                }}
                              />
                            )}
                            {span.hasWait && (
                              <span
                                className={`bar-segment ${task.lane === "review" ? "bar-wait-review" : "bar-wait-done"}`}
                                style={{
                                  left: `${span.waitLeftPct}%`,
                                  width: `${span.waitWidthPct}%`,
                                }}
                              />
                            )}
                          </span>

                          <span
                            className={`row-duration-col${
                              task.lane === "review" && task.wait_s > 0
                                ? " text-amber"
                                : task.lane === "in_progress"
                                  ? " text-lime"
                                  : " text-secondary"
                            }`}
                          >
                            {rightMetric}
                          </span>
                        </button>

                        {isExpanded && draft && (
                          <InlineReviewCard
                            missionId={missionId}
                            task={task}
                            draft={draft}
                            checklistDraft={checklistDrafts[task.id] ?? EMPTY_CHECKLIST_DRAFT}
                            missionActive={missionActive}
                            options={options}
                            busyAction={busyByTask[task.id] ?? null}
                            onUpdateDraft={(updater) => onUpdateDraft(task.id, updater)}
                            onUpdateChecklistDraft={(patch) =>
                              onUpdateChecklistDraft(task.id, patch)
                            }
                            onAcknowledgeChanges={() => onAcknowledgeChanges(task)}
                            onApprove={() => onApprove(task)}
                            onRequestChanges={() => onRequestChanges(task)}
                            onViewDiff={onViewDiff}
                            onReapRole={onReapRole}
                            onResolveChecklist={onResolveChecklist}
                          />
                        )}
                      </div>
                    );
                  })}
              </div>
            );
          })}
        </div>
      ) : (
        <div className="board-grid" role="region" aria-label="Task board">
          {LANE_META.map(({ id, label }) => {
            const laneTasks = grouped[id];
            return (
              <div key={id} className="board-column">
                <div className="board-col-head">
                  <span>{label}</span>
                  <span className={id === "review" && laneTasks.length > 0 ? "text-amber" : "text-muted"}>
                    {laneTasks.length}
                  </span>
                </div>
                <div className="board-col-body">
                  {laneTasks.length === 0 ? (
                    <p className="text-muted" style={{ fontSize: "12px" }}>
                      Empty
                    </p>
                  ) : (
                    laneTasks.map((task) => {
                      const isExpanded = Boolean(expandedTaskIds[task.id]);
                      const draft = drafts[task.id];
                      return (
                        <div key={task.id}>
                          <button
                            ref={(el) => registerRowButton(task.id, el)}
                            type="button"
                            className={`board-card${
                              isExpanded
                                ? " board-card-expanded"
                                : id === "review"
                                  ? " board-card-review"
                                  : ""
                            }`}
                            aria-expanded={isExpanded}
                            onClick={() => onToggleTask(task)}
                          >
                            <span className="board-card-head">
                              <span className="board-card-title">{task.title}</span>
                              {id === "review" && task.verdict && (
                                <span className={`verdict-badge ${verdictBadgeClass(task.verdict)}`}>
                                  {task.verdict}
                                </span>
                              )}
                            </span>
                            <span className="text-secondary" style={{ fontSize: "12px" }}>
                              {task.role ?? "checklist"}
                              {task.provider ? ` · ${task.provider}` : ""}
                            </span>
                            <span
                              className={
                                id === "review" && task.wait_s > 0
                                  ? "text-amber"
                                  : id === "in_progress"
                                    ? "text-lime"
                                    : "text-muted"
                              }
                              style={{ fontSize: "11px" }}
                            >
                              {describeTaskTiming(task)}
                            </span>
                          </button>

                          {isExpanded && draft && (
                            <div
                              style={{
                                marginTop: "6px",
                                border: "1px solid var(--border-review)",
                                borderRadius: "var(--radius-md)",
                                background: "var(--bg-review)",
                              }}
                            >
                              <InlineReviewCard
                                missionId={missionId}
                                task={task}
                                draft={draft}
                                checklistDraft={checklistDrafts[task.id] ?? EMPTY_CHECKLIST_DRAFT}
                                missionActive={missionActive}
                                options={options}
                                busyAction={busyByTask[task.id] ?? null}
                                onUpdateDraft={(updater) => onUpdateDraft(task.id, updater)}
                                onUpdateChecklistDraft={(patch) =>
                                  onUpdateChecklistDraft(task.id, patch)
                                }
                                onAcknowledgeChanges={() => onAcknowledgeChanges(task)}
                                onApprove={() => onApprove(task)}
                                onRequestChanges={() => onRequestChanges(task)}
                                onViewDiff={onViewDiff}
                                onReapRole={onReapRole}
                                onResolveChecklist={onResolveChecklist}
                              />
                            </div>
                          )}
                        </div>
                      );
                    })
                  )}
                </div>
              </div>
            );
          })}
        </div>
      )}
    </section>
  );
}
