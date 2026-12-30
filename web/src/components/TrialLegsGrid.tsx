import { describeTrialLegStatus, type TrialCheckRole } from "../format";
import type { RunChecks, TrialResult, TrialSummary } from "../types";
import { RunChecksTable } from "./RunChecksTable";

interface TrialLegsGridProps {
  trial: TrialResult | null | undefined;
  summary?: TrialSummary | null;
  loading?: boolean;
  error?: string | null;
  onRetry?: () => void;
  contextNote?: string;
}

interface LegDescriptor {
  key: TrialCheckRole;
  order: string;
  title: string;
  role: string;
  checks: RunChecks | null | undefined;
  badgeLabel: string;
  badgeTone: "success" | "warning" | "danger" | "neutral";
  symbol: string;
  caption: string;
}

export function TrialLegsGrid({
  trial,
  summary,
  loading = false,
  error = null,
  onRetry,
  contextNote,
}: TrialLegsGridProps) {
  const reproduced = trial?.reproduced ?? summary?.reproduced ?? null;
  const httpAttempts = trial?.http_attempts ?? summary?.http_attempts ?? null;
  const outcome = trial?.outcome ?? summary?.outcome ?? null;

  const legSpecs: Array<{
    key: TrialCheckRole;
    order: string;
    title: string;
    role: string;
    checks: RunChecks | null | undefined;
    fallbackPassed?: boolean | null;
  }> = [
    {
      key: "baseline",
      order: "1",
      title: "Baseline reproduction",
      role: "Unchanged saved config on failing fixture",
      checks: trial?.baseline,
      fallbackPassed: summary?.baseline_passed,
    },
    {
      key: "candidate",
      order: "2",
      title: "Candidate verification",
      role: "Proposed diff on failing fixture",
      checks: trial?.candidate,
      fallbackPassed: summary?.candidate_passed,
    },
    {
      key: "healthy_regression",
      order: "3",
      title: "Healthy regression",
      role: "Proposed diff on 1-page healthy fixture",
      checks: trial?.healthy_regression,
      fallbackPassed: summary?.healthy_regression_passed,
    },
    {
      key: "repeat_baseline",
      order: "4",
      title: "Repeat baseline reproduction",
      role: "Unchanged saved config run again",
      checks: trial?.repeat_baseline,
      fallbackPassed: null,
    },
  ];

  const legs: LegDescriptor[] = legSpecs.map((spec) => {
    const status = describeTrialLegStatus(spec.key, spec.checks, spec.fallbackPassed, reproduced);
    return {
      key: spec.key,
      order: spec.order,
      title: spec.title,
      role: spec.role,
      checks: spec.checks,
      ...status,
    };
  });

  return (
    <div className="trial-section">
      {contextNote ? <p className="muted small trial-note">{contextNote}</p> : null}

      <div className="trial-meta-strip">
        <span>
          Trial outcome:{" "}
          <span className={`pill pill-${outcome === "passed" ? "success" : outcome === "failed" ? "danger" : "neutral"}`}>
            {outcome === "passed" ? "✓ passed" : outcome === "failed" ? "✗ failed" : outcome ?? "unavailable"}
          </span>
        </span>
        <span>
          Reproduced:{" "}
          <strong className="mono">
            {reproduced === true ? "yes" : reproduced === false ? "no" : "not recorded"}
          </strong>
        </span>
        {httpAttempts !== null ? (
          <span>
            Trial HTTP requests: <strong className="mono">{httpAttempts}</strong>
          </span>
        ) : null}
        {trial ? (
          <span className="muted small">
            {trial.baseline_reused ? "Baseline reused from prior trial" : "Fresh baseline executed"}
          </span>
        ) : null}
      </div>

      {loading && !trial ? <p className="muted small">Loading detailed four-leg trial evidence…</p> : null}
      {error && !trial ? (
        <div className="alert alert-danger small" role="alert">
          <span>Could not load full trial leg details ({error}). Showing persisted summary fields only.</span>{" "}
          {onRetry ? (
            <button type="button" className="btn btn-secondary btn-sm" onClick={onRetry}>
              Retry trial evidence
            </button>
          ) : null}
        </div>
      ) : null}

      <div className="trial-legs-grid" data-testid="trial-legs-grid">
        {legs.map((leg) => (
          <article key={leg.key} className={`trial-leg-card tone-${leg.badgeTone}`}>
            <div className="trial-leg-head">
              <span className="trial-leg-order mono">{leg.order}</span>
              <div>
                <h4 className="trial-leg-title">{leg.title}</h4>
                <div className="muted small">{leg.role}</div>
              </div>
            </div>

            <div className="trial-leg-badge">
              <span className={`pill pill-${leg.badgeTone}`}>
                <span aria-hidden="true">{leg.symbol}</span> {leg.badgeLabel}
              </span>
            </div>

            <p className="trial-leg-caption small">{leg.caption}</p>

            {leg.checks ? (
              <dl className="trial-leg-facts small">
                <div>
                  <dt>Customers</dt>
                  <dd className="mono">
                    {leg.checks.customer_count} / {leg.checks.expected_customers}
                  </dd>
                </div>
                <div>
                  <dt>HTTP</dt>
                  <dd className="mono">{leg.checks.http_responses}</dd>
                </div>
                {leg.checks.event_consumed !== null ? (
                  <div>
                    <dt>Event consumed</dt>
                    <dd className="mono">{leg.checks.event_consumed ? "yes" : "no"}</dd>
                  </div>
                ) : null}
                <div className="trial-leg-fact-wide">
                  <dt>Topics</dt>
                  <dd className="mono wrap-anywhere">
                    {leg.checks.received_topics.length > 0 ? leg.checks.received_topics.join(", ") : "none"}
                  </dd>
                </div>
              </dl>
            ) : (
              <p className="muted small">Detailed check counts unavailable.</p>
            )}
          </article>
        ))}
      </div>

      {trial ? (
        <details className="details-block">
          <summary>View full four-leg check matrix</summary>
          <div className="details-body">
            <RunChecksTable
              rows={[
                { label: "1. Baseline (saved config)", checks: trial.baseline, role: "baseline" },
                { label: "2. Candidate (proposed diff)", checks: trial.candidate, role: "candidate" },
                { label: "3. Healthy regression (1-page)", checks: trial.healthy_regression, role: "healthy_regression" },
                {
                  label: "4. Repeat baseline",
                  checks: trial.repeat_baseline,
                  role: "repeat_baseline",
                  reproduced: trial.reproduced,
                },
              ]}
            />
          </div>
        </details>
      ) : null}
    </div>
  );
}
