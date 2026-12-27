import { useRef } from "react";
import { shortSha } from "../format";
import type { DiffPayload } from "../types";
import { useFocusTrap } from "./useFocusTrap";

interface DiffDrawerProps {
  readonly open: boolean;
  readonly role: string;
  readonly loading: boolean;
  readonly error: string | null;
  readonly diff: DiffPayload | null;
  readonly onRetry: () => void;
  readonly onClose: () => void;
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
  loading,
  error,
  diff,
  onRetry,
  onClose,
}: DiffDrawerProps) {
  const panelRef = useRef<HTMLDivElement | null>(null);
  useFocusTrap(open, panelRef, onClose);

  if (!open) {
    return null;
  }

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
              {diff.truncated && (
                <div className="banner" role="status">
                  Patch output exceeded 256 KiB and was truncated at a line boundary.
                </div>
              )}

              {diff.stat && (
                <pre className="log-tail" style={{ minHeight: "auto", maxHeight: "140px" }}>
                  {diff.stat}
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
                            ? `${file.old_path} -> ${file.path}`
                            : file.path}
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
                          <div className="diff-hunk-head">{hunk.header}</div>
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
                                <span>{line.text}</span>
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
