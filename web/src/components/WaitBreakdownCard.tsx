import { formatDuration } from "../format";
import type { WaitByAuthorRow } from "../types";

interface WaitBreakdownCardProps {
  readonly rows: readonly WaitByAuthorRow[];
}

export function WaitBreakdownCard({ rows }: WaitBreakdownCardProps) {
  const maxWait = rows.reduce((acc, row) => Math.max(acc, row.wait_s), 0);
  const totalWait = rows.reduce((acc, row) => acc + row.wait_s, 0);

  return (
    <section className="panel" aria-labelledby="wait-breakdown-heading">
      <div className="panel-header">
        <h2 id="wait-breakdown-heading" className="panel-title">
          Wait by author
        </h2>
        <span className="panel-meta">{rows.length} authors</span>
      </div>
      <div className="rail-card-body">
        {rows.length === 0 ? (
          <p className="text-muted" style={{ fontSize: "12px" }}>
            No worker wait times recorded yet.
          </p>
        ) : (
          <ul className="wait-author-list">
            {rows.map((row) => {
              const pct = maxWait > 0 ? Math.max(row.wait_s > 0 ? 4 : 0, (row.wait_s / maxWait) * 100) : 0;
              return (
                <li key={row.role} className="wait-author-row">
                  <span className="wait-author-name" title={`${row.role} (${row.provider})`}>
                    {row.role}
                  </span>
                  <div className="wait-bar-track" aria-hidden="true">
                    <div
                      className={`wait-bar-fill${row.wait_s > 0 ? "" : " wait-bar-fill-neutral"}`}
                      style={{ width: `${pct}%` }}
                    />
                  </div>
                  <span className={`wait-author-time${row.wait_s > 0 ? " text-amber" : " text-muted"}`}>
                    {formatDuration(row.wait_s)}
                  </span>
                  <span className="sr-only">
                    {row.role} ({row.provider}): worked {formatDuration(row.work_s)}, waited{" "}
                    {formatDuration(row.wait_s)}
                  </span>
                </li>
              );
            })}
          </ul>
        )}
        {rows.length > 0 && (
          <p className="panel-meta">
            Total wait across authors: <span className={totalWait > 0 ? "text-amber" : ""}>{formatDuration(totalWait)}</span>
          </p>
        )}
      </div>
    </section>
  );
}
