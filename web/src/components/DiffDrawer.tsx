import { useEffect, useMemo, useRef } from "react";
import {
  escapeHiddenCharsForDisplay,
  inspectHiddenCommandChars,
  shortSha,
  type HiddenCharFinding,
} from "../format";
import type { DiffPayload } from "../types";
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

interface DiffDrawerProps {
  readonly open: boolean;
  readonly role: string;
  readonly expectedHeadSha?: string | null;
  readonly hasReviewBaseline?: boolean;
  readonly loading: boolean;
  readonly error: string | null;
  readonly diff: DiffPayload | null;
  readonly onRefreshReview?: () => void;
  readonly onRetry: () => void;
  readonly onClose: () => void;
}

function collectDiffHiddenChars(diff: DiffPayload | null): readonly HiddenCharFinding[] {
  if (!diff) return [];
  const merged = new Map<number, HiddenCharFinding>();
  const scan = (text: string | null) => {
    if (!text) return;
    for (const f of inspectHiddenCommandChars(text)) {
      const existing = merged.get(f.codePoint);
      if (existing) {
        merged.set(f.codePoint, { ...existing, count: existing.count + f.count });
      } else {
        merged.set(f.codePoint, f);
      }
    }
  };
  for (const file of diff.files) {
    scan(file.path);
    scan(file.old_path);
    for (const hunk of file.hunks) {
      scan(hunk.header);
      for (const line of hunk.lines) {
        scan(line.text);
      }
    }
  }
  return Array.from(merged.values());
}

function linePrefix(kind: "context" | "add" | "del"): string {
  if (kind === "add") {
    return "+";
  }
  if (kind === "del") {
    return "-";
  }
  return " ";
}

export function DiffDrawer({
  open,
  role,
  expectedHeadSha = null,
  hasReviewBaseline = false,
  loading,
  error,
  diff,
  onRefreshReview,
  onRetry,
  onClose,
}: DiffDrawerProps) {
  const dialogRef = useRef<HTMLDialogElement | null>(null);
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;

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
      onCloseRef.current();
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

  const hiddenFindings = useMemo(() => collectDiffHiddenChars(diff), [diff]);

  if (!open) {
    return null;
  }

  const diffHead = diff?.head_sha || null;
  const revisionMismatch = Boolean(
    diff &&
      diffHead &&
      (expectedHeadSha !== null || hasReviewBaseline) &&
      diffHead !== expectedHeadSha,
  );

  return (
    <dialog
      ref={dialogRef}
      className="drawer-dialog"
      aria-labelledby="diff-drawer-title"
      aria-busy={loading}
      onCancel={(e) => {
        e.preventDefault();
        if (isTopDialog(dialogRef.current)) {
          onClose();
        }
      }}
      onClick={(e) => {
        if (e.target === e.currentTarget) {
          onClose();
        }
      }}
    >
      <div className="drawer-panel">
        <div className="drawer-header">
          <div>
            <h2 id="diff-drawer-title" className="panel-title">
              Diff for {role}
            </h2>
            {diff && (diff.base_sha || diff.head_sha) && (
              <p className="mono text-secondary" style={{ marginTop: "2px" }}>
                {shortSha(diff.base_sha)}..{shortSha(diff.head_sha)}
              </p>
            )}
          </div>
          <button type="button" onClick={onClose} aria-label="Close diff drawer">
            Close
          </button>
        </div>

        <div className="drawer-body">
          {loading && <p className="text-secondary">Loading diff...</p>}

          {!loading && error && (
            <div className="banner banner-error" role="alert">
              <span>{error}</span>
              <button type="button" onClick={onRetry}>
                Retry
              </button>
            </div>
          )}

          {!loading && !error && diff && (
            <>
              {revisionMismatch && (
                <div className="banner banner-amber" role="alert">
                  <div>
                    <strong>Diff commit does not match the review card.</strong>
                    <p className="text-secondary" style={{ marginTop: "3px" }}>
                      This diff is for commit <span className="mono">{shortSha(diffHead)}</span>,
                      but the review card baseline is{" "}
                      <span className="mono">{shortSha(expectedHeadSha)}</span>. Refresh and review
                      the updated details before approving.
                    </p>
                  </div>
                  {onRefreshReview && (
                    <button type="button" onClick={onRefreshReview}>
                      Refresh review
                    </button>
                  )}
                </div>
              )}

              {hiddenFindings.length > 0 && (
                <div className="banner banner-amber" role="alert">
                  <div>
                    <strong>Hidden or bidirectional characters detected in this diff.</strong>
                    <p className="text-secondary" style={{ marginTop: "3px" }}>
                      Escaped inline below so visual ordering cannot hide text:{" "}
                      {hiddenFindings.map((f, idx) => (
                        <span key={f.codePoint}>
                          {idx > 0 ? ", " : ""}
                          <span className="mono">
                            {f.name} ×{f.count}
                          </span>
                        </span>
                      ))}
                      .
                    </p>
                  </div>
                </div>
              )}

              {diff.truncated && (
                <div className="banner" role="status">
                  Patch output exceeded 256 KiB and was truncated at a line boundary.
                </div>
              )}

              {diff.stat && (
                <pre className="log-tail" style={{ minHeight: "auto", maxHeight: "140px" }}>
                  {escapeHiddenCharsForDisplay(diff.stat)}
                </pre>
              )}

              {diff.files.length === 0 ? (
                <p className="text-secondary">
                  No committed branch changes for this worker.
                </p>
              ) : (
                diff.files.map((file) => (
                  <article key={`${file.status}:${file.path}`} className="diff-file-card">
                    <div className="diff-file-head">
                      <div className="diff-file-name">
                        <span className="mono">
                          {file.old_path && file.old_path !== file.path
                            ? `${escapeHiddenCharsForDisplay(file.old_path)} -> ${escapeHiddenCharsForDisplay(file.path)}`
                            : escapeHiddenCharsForDisplay(file.path)}
                        </span>
                        {file.mode_change && (
                          <span className="pill mono">{file.mode_change}</span>
                        )}
                      </div>
                      <div style={{ display: "flex", gap: "6px", alignItems: "center" }}>
                        <span className="pill">{file.status}</span>
                        <span className="mono text-lime">+{file.additions}</span>
                        <span className="mono text-red">-{file.deletions}</span>
                      </div>
                    </div>

                    {file.binary ? (
                      <p className="text-muted" style={{ padding: "8px 10px", fontSize: "12px" }}>
                        Binary file changed.
                      </p>
                    ) : (
                      file.hunks.map((hunk, hIdx) => (
                        <div key={`${file.path}-hunk-${hIdx}`}>
                          <div className="diff-hunk-head">
                            {escapeHiddenCharsForDisplay(hunk.header)}
                          </div>
                          <div className="diff-lines">
                            {hunk.lines.map((line, lIdx) => (
                              <div
                                key={`${file.path}-${hIdx}-${lIdx}`}
                                className={`diff-line${
                                  line.kind === "add"
                                    ? " diff-line-add"
                                    : line.kind === "del"
                                      ? " diff-line-del"
                                      : ""
                                }`}
                              >
                                <span className="diff-ln">{line.old ?? ""}</span>
                                <span className="diff-ln">{line.new ?? ""}</span>
                                <span className="diff-prefix">{linePrefix(line.kind)}</span>
                                <span>{escapeHiddenCharsForDisplay(line.text)}</span>
                              </div>
                            ))}
                          </div>
                        </div>
                      ))
                    )}
                  </article>
                ))
              )}
            </>
          )}
        </div>
      </div>
    </dialog>
  );
}
