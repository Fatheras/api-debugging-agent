import { useEffect, useRef, useState } from "react";
import { ApiError, newRequestKey, submitProposalDecision } from "../api";
import { describeRunStatus, shortHash } from "../format";
import type {
  ConflictNotice,
  ConsoleView,
  EvidenceResponse,
  RunStatusResponse,
  TrialResult,
} from "../types";
import { EvidencePanel } from "./EvidencePanel";
import { RunChecksTable } from "./RunChecksTable";

interface ReviewViewProps {
  token: string;
  runRef: string;
  run: RunStatusResponse | null;
  conflictNotice: ConflictNotice | null;
  evidenceCache: Record<string, EvidenceResponse>;
  evidenceLoading: Record<string, boolean>;
  evidenceErrors: Record<string, string>;
  onLoadArtifact: (artifactId: string) => void;
  onRefresh: () => Promise<RunStatusResponse | null>;
  onDecisionAccepted: () => Promise<void>;
  onDecisionConflict: (
    code: string,
    submittedProposalRef: string,
    submittedRevision: number,
    previousBaselineRevision: string | null,
  ) => Promise<void>;
  onDismissConflict: () => void;
  onUnauthorized: () => void;
  onNavigate: (view: ConsoleView) => void;
}

export function ReviewView({
  token,
  runRef,
  run,
  conflictNotice,
  evidenceCache,
  evidenceLoading,
  evidenceErrors,
  onLoadArtifact,
  onRefresh,
  onDecisionAccepted,
  onDecisionConflict,
  onDismissConflict,
  onUnauthorized,
  onNavigate,
}: ReviewViewProps) {
  const [reason, setReason] = useState("");
  const [submitting, setSubmitting] = useState<"approved" | "rejected" | null>(null);
  const [submitError, setSubmitError] = useState<string | null>(null);
  const [submitNotice, setSubmitNotice] = useState<string | null>(null);
  const [lastDecisionKey, setLastDecisionKey] = useState<string | null>(null);
  const [lastSubmittedDecision, setLastSubmittedDecision] = useState<"approved" | "rejected" | null>(null);

  const decisionKeysRef = useRef<Map<string, string>>(new Map());

  const proposal = run?.proposal ?? null;
  const trialArtifactId = proposal ? `${runRef}:${proposal.trial_ref}` : null;

  useEffect(() => {
    if (trialArtifactId && !evidenceCache[trialArtifactId] && !evidenceLoading[trialArtifactId]) {
      onLoadArtifact(trialArtifactId);
    }
  }, [trialArtifactId, evidenceCache, evidenceLoading, onLoadArtifact]);

  const submitDecision = async (decision: "approved" | "rejected") => {
    if (!proposal || !run) {
      return;
    }
    const cleanedReason = reason.trim() || null;
    const signature = `${runRef}:${proposal.proposal_ref}:${proposal.proposal_revision}:${decision}:${cleanedReason ?? ""}`;
    let key = decisionKeysRef.current.get(signature);
    if (!key) {
      key = newRequestKey("review");
      decisionKeysRef.current.set(signature, key);
    }
    setLastDecisionKey(key);
    setLastSubmittedDecision(decision);
    setSubmitting(decision);
    setSubmitError(null);
    setSubmitNotice(null);

    try {
      const response = await submitProposalDecision(
        token,
        runRef,
        {
          proposal_ref: proposal.proposal_ref,
          proposal_revision: proposal.proposal_revision,
          decision,
          reason: cleanedReason,
        },
        key,
      );
      setSubmitNotice(
        `Decision '${response.decision}' recorded for revision ${response.proposal_revision}` +
          (response.reused ? " (idempotent replay reused existing record)." : "; worker resume queued."),
      );
      await onDecisionAccepted();
    } catch (err) {
      if (err instanceof ApiError) {
        if (err.status === 401) {
          onUnauthorized();
          setSubmitError("HTTP 401 NOT_AUTHORIZED — verify your operator bearer credential.");
        } else if (err.status === 409) {
          await onDecisionConflict(
            err.detail,
            proposal.proposal_ref,
            proposal.proposal_revision,
            proposal.baseline_revision,
          );
        } else {
          setSubmitError(`HTTP ${err.status} (${err.detail}) — retrying will reuse key ${key}.`);
        }
      } else {
        setSubmitError(`Network error — retrying will reuse key ${key}.`);
      }
    } finally {
      setSubmitting(null);
    }
  };

  if (!run) {
    return (
      <section className="card">
        <p className="muted">Loading run <code className="mono">{runRef}</code>…</p>
      </section>
    );
  }

  if (!proposal) {
    const statusInfo = describeRunStatus(run.status);
    return (
      <section className="card">
        <h2>3. Review Change</h2>
        <p className="muted">
          No candidate proposal is persisted for run <code className="mono">{run.run_ref}</code> yet (current
          status: <strong>{statusInfo.label}</strong>).
        </p>
        <button type="button" className="btn btn-secondary" onClick={() => onNavigate("timeline")}>
          ← Back to Timeline
        </button>
      </section>
    );
  }

  const trialData = trialArtifactId ? (evidenceCache[trialArtifactId]?.data as TrialResult | undefined) : undefined;
  const canSubmitDecision =
    run.status === "candidate_ready_for_review" &&
    proposal.status === "pending_review" &&
    submitting === null;
  const statusInfo = describeRunStatus(run.status);

  return (
    <div className="stack">
      {conflictNotice ? (
        <div className="alert alert-warning conflict-banner" role="alert">
          <div className="conflict-header">
            <strong>{conflictNotice.summary}</strong>
            <button type="button" className="btn btn-secondary btn-sm" onClick={onDismissConflict}>
              Dismiss
            </button>
          </div>
          <ul>
            {conflictNotice.details.map((line) => (
              <li key={line}>{line}</li>
            ))}
          </ul>
        </div>
      ) : null}

      <section className="card">
        <div className="run-header">
          <div>
            <div className="title-row">
              <h2>3. Review Change</h2>
              <span className={`pill pill-${statusInfo.tone}`} data-testid="review-status-badge">
                {statusInfo.label}
              </span>
              <code className="mono muted">{run.status}</code>
              <span className="pill pill-neutral">
                Proposal rev <strong data-testid="proposal-revision">{proposal.proposal_revision}</strong>
              </span>
              <span className="pill pill-neutral">Status: {proposal.status}</span>
            </div>
            <div className="meta-row small">
              <span>Proposal: <code className="mono">{proposal.proposal_ref}</code></span>
              <span>Integration: <code className="mono">{proposal.integration_ref}</code> ({proposal.fixture})</span>
              <span>Required API: <code className="mono">{proposal.required_api_version}</code></span>
              <span>Expected event: <code className="mono">{proposal.expected_event ?? "unspecified"}</code></span>
            </div>
          </div>
          <button type="button" className="btn btn-secondary btn-sm" onClick={() => void onRefresh()}>
            Refresh
          </button>
        </div>

        <div className="revision-strip">
          <div>
            <span className="muted small">Baseline revision</span>
            <div className="mono small" title={proposal.baseline_revision}>
              {shortHash(proposal.baseline_revision, 16)}
            </div>
          </div>
          <div>
            <span className="muted small">Current saved revision</span>
            <div className="mono small" title={proposal.current_config_revision}>
              {shortHash(proposal.current_config_revision, 16)}
            </div>
          </div>
          <div>
            <span className="muted small">Baseline currency</span>
            <div>
              <span className={`pill pill-${proposal.baseline_matches_current ? "success" : "danger"}`}>
                {proposal.baseline_matches_current ? "Matches current saved config" : "Saved config changed"}
              </span>
            </div>
          </div>
          <div>
            <span className="muted small">Candidate fingerprint</span>
            <div className="mono small" title={proposal.candidate_fingerprint}>
              {shortHash(proposal.candidate_fingerprint, 16)}
            </div>
          </div>
        </div>

        <div className="diff-section">
          <h3>Proposed Configuration Diff</h3>
          <div className="table-scroll">
            <table className="data-table diff-table" data-testid="proposal-diff-table">
              <thead>
                <tr>
                  <th>Path</th>
                  <th>Before</th>
                  <th>After</th>
                </tr>
              </thead>
              <tbody>
                {proposal.diff.map((change) => (
                  <tr key={change.path}>
                    <td className="mono">{change.path}</td>
                    <td className="diff-before mono">{String(change.before)}</td>
                    <td className="diff-after mono">{String(change.after)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>

        <div className="two-col">
          <div>
            <h3>Diagnosis Explanation</h3>
            <p>{proposal.explanation}</p>
          </div>
          <div>
            <h3>Expected Effect</h3>
            <p>{proposal.expected_effect}</p>
          </div>
        </div>
      </section>

      <section className="card">
        <div className="card-header">
          <h3>Trial &amp; Regression Evidence</h3>
          <span className="muted mono small">Trial ref: {proposal.trial_ref}</span>
        </div>

        <dl className="metrics-grid">
          <div className="metric-box">
            <dt>Trial outcome</dt>
            <dd className="mono">{proposal.trial_summary.outcome}</dd>
          </div>
          <div className="metric-box">
            <dt>Baseline passed</dt>
            <dd className="mono">{String(proposal.trial_summary.baseline_passed)}</dd>
          </div>
          <div className="metric-box">
            <dt>Candidate passed</dt>
            <dd className="mono">{String(proposal.trial_summary.candidate_passed)}</dd>
          </div>
          <div className="metric-box">
            <dt>Healthy regression</dt>
            <dd className="mono">{String(proposal.trial_summary.healthy_regression_passed)}</dd>
          </div>
          <div className="metric-box">
            <dt>Failure reproduced</dt>
            <dd className="mono">{String(proposal.trial_summary.reproduced)}</dd>
          </div>
          <div className="metric-box">
            <dt>Trial HTTP attempts</dt>
            <dd className="mono">{proposal.trial_summary.http_attempts}</dd>
          </div>
        </dl>

        {trialData ? (
          <div className="subsection">
            <h4>Detailed Before / After &amp; Regression Checks</h4>
            <RunChecksTable
              rows={[
                { label: "Baseline (saved config)", checks: trialData.baseline },
                { label: "Candidate (proposed diff)", checks: trialData.candidate },
                { label: "Healthy regression (1-page)", checks: trialData.healthy_regression },
                { label: "Repeat baseline", checks: trialData.repeat_baseline },
              ]}
            />
          </div>
        ) : null}

        {proposal.verification ? (
          <div className="subsection">
            <h4>Post-Apply Verification ({proposal.verification.passed ? "Passed" : "Failed"})</h4>
            <RunChecksTable
              rows={[
                { label: "Verified saved config", checks: proposal.verification.checks.saved },
                { label: "Post-apply regression", checks: proposal.verification.checks.healthy_regression },
              ]}
            />
          </div>
        ) : null}
      </section>

      <section className="card">
        <h3>Operator Decision</h3>

        {proposal.approval ? (
          <div className="alert alert-info" role="status">
            <strong>
              Recorded decision: {proposal.approval.decision} (revision {proposal.approval.proposal_revision})
            </strong>
            <div className="small muted">
              Operator: <code>{proposal.approval.operator_id}</code> · Decided at:{" "}
              <code>{proposal.approval.decided_at}</code> · Approval ref: <code>{proposal.approval.approval_ref}</code>
            </div>
            {proposal.approval.reason ? <div>Reason: {proposal.approval.reason}</div> : null}
            {(run.status === "queued" || run.status === "applying" || run.status === "running") ? (
              <div className="small" style={{ marginTop: "0.45rem" }}>
                Worker is processing the decision (current status: <code>{run.status}</code>)…
              </div>
            ) : null}
            <div className="form-actions" style={{ marginTop: "0.75rem" }}>
              <button type="button" className="btn btn-primary" onClick={() => onNavigate("report")}>
                Open Report &amp; Export →
              </button>
            </div>
          </div>
        ) : (
          <div className="stack-form">
            {!proposal.baseline_matches_current ? (
              <div className="alert alert-danger" role="alert">
                Saved integration configuration changed since this proposal was generated. Approving will be rejected
                with a stale-baseline conflict.
              </div>
            ) : null}

            <div className="field">
              <label htmlFor="review-reason-input" className="field-label">
                Decision Reason (optional)
              </label>
              <textarea
                id="review-reason-input"
                rows={2}
                maxLength={800}
                value={reason}
                onChange={(e) => setReason(e.target.value)}
                placeholder="Optional note recorded in the approval ledger"
                disabled={!canSubmitDecision}
              />
            </div>

            {submitError ? (
              <div className="alert alert-danger" role="alert">
                <div>{submitError}</div>
                {lastSubmittedDecision ? (
                  <button
                    type="button"
                    className="btn btn-secondary btn-sm"
                    style={{ marginTop: "0.5rem" }}
                    onClick={() => void submitDecision(lastSubmittedDecision)}
                    disabled={!canSubmitDecision}
                  >
                    Retry {lastSubmittedDecision} (same request key)
                  </button>
                ) : null}
              </div>
            ) : null}

            {submitNotice ? (
              <div className="alert alert-info" role="status">
                {submitNotice}
              </div>
            ) : null}

            <div className="form-actions">
              <button
                type="button"
                className="btn btn-primary"
                disabled={!canSubmitDecision}
                onClick={() => void submitDecision("approved")}
              >
                {submitting === "approved" ? "Approving…" : "Approve & Apply"}
              </button>
              <button
                type="button"
                className="btn btn-danger"
                disabled={!canSubmitDecision}
                onClick={() => void submitDecision("rejected")}
              >
                {submitting === "rejected" ? "Rejecting…" : "Reject Proposal"}
              </button>
              {lastDecisionKey ? (
                <span className="muted mono small">Idempotency-Key: {lastDecisionKey}</span>
              ) : null}
            </div>
          </div>
        )}
      </section>

      <section className="card">
        <h3>Cited Evidence</h3>
        <EvidencePanel
          artifacts={run.artifacts.filter((a) => proposal.evidence_refs.includes(a.reference) || a.kind === "trial")}
          evidenceCache={evidenceCache}
          loadingIds={evidenceLoading}
          errorIds={evidenceErrors}
          onLoadArtifact={onLoadArtifact}
        />
      </section>
    </div>
  );
}
