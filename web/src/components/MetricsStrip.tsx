import { formatMetricDuration, formatTokens, formatUsd } from "../format";
import type { KpiSummary } from "../types";

interface MetricsStripProps {
  readonly kpis: KpiSummary;
}

export function MetricsStrip({ kpis }: MetricsStripProps) {
  const { waiting_on_you, avg_work_seconds, avg_wait_seconds, spend } = kpis;

  const hasUsd = spend.usd_used !== null || spend.max_usd !== null;
  const primarySpend = hasUsd
    ? `${formatUsd(spend.usd_used)}${spend.max_usd !== null ? ` / ${formatUsd(spend.max_usd)}` : ""}`
    : spend.tokens_used !== null
      ? `${formatTokens(spend.tokens_used)} tok`
      : "—";

  const budgetNotes: string[] = [];
  if (spend.tokens_used !== null || spend.max_tokens !== null) {
    budgetNotes.push(
      spend.max_tokens !== null
        ? `${formatTokens(spend.tokens_used)} / ${formatTokens(spend.max_tokens)} tokens`
        : `${formatTokens(spend.tokens_used)} tokens`,
    );
  }
  if (spend.spawns_used !== null || spend.max_spawns !== null) {
    budgetNotes.push(
      spend.max_spawns !== null
        ? `${spend.spawns_used ?? 0}/${spend.max_spawns} spawns`
        : `${spend.spawns_used ?? 0} spawns`,
    );
  }

  return (
    <section className="metrics-strip" aria-label="Mission metrics">
      <div className="metric-cell">
        <span className="metric-label">Waiting on you</span>
        <div className="metric-value-row">
          <strong className={`metric-value${waiting_on_you.count > 0 ? " text-amber" : ""}`}>
            {waiting_on_you.count}
          </strong>
          <span className="metric-unit">
            {waiting_on_you.count === 1 ? "review" : "reviews"}
          </span>
        </div>
        <span className="metric-sub">
          {waiting_on_you.count > 0 && waiting_on_you.oldest_wait_s !== null ? (
            <>
              Oldest waiting{" "}
              <span className="text-amber">{formatMetricDuration(waiting_on_you.oldest_wait_s)}</span>
            </>
          ) : (
            "No tasks waiting for review"
          )}
        </span>
      </div>

      <div className="metric-cell">
        <span className="metric-label">Average work time</span>
        <div className="metric-value-row">
          <strong className={`metric-value${avg_work_seconds !== null ? " text-lime" : ""}`}>
            {formatMetricDuration(avg_work_seconds)}
          </strong>
        </div>
        <span className="metric-sub">Mean agent execution span</span>
      </div>

      <div className="metric-cell">
        <span className="metric-label">Average wait for review</span>
        <div className="metric-value-row">
          <strong className={`metric-value${avg_wait_seconds !== null ? " text-amber" : ""}`}>
            {formatMetricDuration(avg_wait_seconds)}
          </strong>
        </div>
        <span className="metric-sub">Time until a person settles it</span>
      </div>

      <div className="metric-cell">
        <span className="metric-label">Spend against budget</span>
        <div className="metric-value-row">
          <strong className="metric-value">{primarySpend}</strong>
        </div>
        <span className="metric-sub">
          {budgetNotes.join(" · ") || "No budget limits set"}
          {!spend.cost_complete && (
            <span className="text-amber" style={{ display: "block", marginTop: "2px" }}>
              Some costs not reported
            </span>
          )}
        </span>
      </div>
    </section>
  );
}
