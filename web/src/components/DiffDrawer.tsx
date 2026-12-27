import { useMemo, useRef } from "react";
import {
  escapeHiddenCharsForDisplay,
  inspectHiddenCommandChars,
  shortSha,
  type HiddenCharFinding,
} from "../format";
import type { DiffPayload } from "../types";
import { useFocusTrap } from "./useFocusTrap";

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
  const panelRef = useRef<HTMLDivElement | null>(null);
  useFocusTrap(open, panelRef, onClose);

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
    <div
      className="drawer-backdrop"
      onClick={(e) => {
        if (e.target === e.currentTarget) {
          onClose();
        }
      }}
    >
      <div
        ref={panelRef}
        className="drawer-panel"
        role="dialog"
        aria-modal="true"
        aria-labelledby="diff-drawer-title"
        tabIndex={-1}
      >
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
    </div>
  );
}
