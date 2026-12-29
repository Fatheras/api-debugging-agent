import { describeDecisionSource } from "../format";
import type { ExportSummary, RunStatusResponse } from "../types";

interface DecisionSourceBadgeProps {
  run: Pick<RunStatusResponse, "status" | "agent_backend" | "model_id"> | null;
  exportSummary?: ExportSummary | null;
  compact?: boolean;
}

export function DecisionSourceBadge({
  run,
  exportSummary,
  compact = false,
}: DecisionSourceBadgeProps) {
  const source = describeDecisionSource(run);

  if (compact) {
    return (
      <span
        className={`pill pill-${source.tone}`}
        data-testid="decision-source-badge"
        title={source.detail}
      >
        <span aria-hidden="true">{source.symbol}</span>{" "}
        <span>{source.badgeText}</span>
      </span>
    );
  }

  return (
    <div className={`decision-source-bar tone-${source.tone}`} data-testid="decision-source-panel">
      <div className="decision-source-main">
        <span className="decision-source-kicker">Decision source</span>
        <span className={`pill pill-${source.tone}`} data-testid="decision-source-badge">
          <span aria-hidden="true">{source.symbol}</span>{" "}
          <strong>{source.label}</strong>
          {source.backendValue ? <code className="mono pill-code">{source.backendValue}</code> : null}
        </span>
        {source.modelId ? (
          <span className="meta-chip mono" data-testid="decision-source-model">
            model: {source.modelId}
          </span>
        ) : null}
        {exportSummary ? (
          <span
            className="meta-chip"
            title="Artifact storage backend is separate from the investigation decision backend."
          >
            Artifact export storage: <code className="mono">{exportSummary.backend}</code> ({exportSummary.status})
          </span>
        ) : null}
      </div>
      <p className="decision-source-note small muted">
        {source.detail}
        {source.executionNote ? <> {source.executionNote}</> : null}
        {source.modelWarning ? <span className="warning-inline"> {source.modelWarning}</span> : null}
      </p>
    </div>
  );
}
