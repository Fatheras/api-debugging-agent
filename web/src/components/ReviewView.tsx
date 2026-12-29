import { useEffect, useRef, useState } from "react";
import { ApiError, newRequestKey, submitProposalDecision } from "../api";
import { isCurrentRunMutation } from "../asyncGuards";
import {
  describeRunOutcome,
  getProposalDecisionEligibility,
  parseCitationData,
  shortHash,
  summarizeObservationData,
} from "../format";
import type {
  ApprovalPayload,
  ArtifactRef,
  ConflictNotice,
  ConsoleView,
  EvidenceResponse,
  RunStatusResponse,
  TraceEvent,
  TrialResult,
} from "../types";
import { DecisionSourceBadge } from "./DecisionSourceBadge";
import { EvidencePanel } from "./EvidencePanel";
import { InvestigationStepper } from "./InvestigationStepper";
import { RunChecksTable } from "./RunChecksTable";
import { TrialLegsGrid } from "./TrialLegsGrid";

interface ReviewViewProps {
  token: string;
  sessionEpoch: number;
  runEpoch: number;
  runRef: string;
  run: RunStatusResponse | null;
  events: TraceEvent[];
  conflictNotice: ConflictNotice | null;
  evidenceCache: Record<string, EvidenceResponse>;
  evidenceLoading: Record<string, boolean>;
  evidenceErrors: Record<string, string>;
  onLoadArtifact: (artifactId: string) => void;
  onRefresh: () => Promise<RunStatusResponse | null>;
  onDecisionAccepted: (originSessionEpoch: number, originRunEpoch: number) => Promise<void>;
  onDecisionConflict: (
    code: string,
    submittedProposalRef: string,
    submittedRevision: number,
    previousBaselineRevision: string | null,
    originSessionEpoch: number,
    originRunEpoch: number,
  ) => Promise<void>;
  onDismissConflict: () => void;
  onUnauthorized: (originSessionEpoch: number, originRunEpoch?: number) => void;
  onNavigate: (view: ConsoleView) => void;
}

export function ReviewView({
  token,
  sessionEpoch,
  runEpoch,
  runRef,
  run,
  events,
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
  const [retryableDecision, setRetryableDecision] = useState<{
    key: string;
    payload: ApprovalPayload;
  } | null>(null);

  const decisionKeysRef = useRef<Map<string, string>>(new Map());
  const inFlightRef = useRef(false);
  const mountedRef = useRef(true);

  const proposal = run?.proposal ?? null;
  const trialArtifactId = proposal ? `${runRef}:${proposal.trial_ref}` : null;
  const citedArtifacts: ArtifactRef[] =
    run && proposal
      ? run.artifacts.filter((a) => proposal.evidence_refs.includes(a.reference))
      : [];

  const citedIdsKey = citedArtifacts.map((a) => a.id).join("|");
  const currentCtxRef = useRef({
    hasToken: Boolean(token),
    ctx: {
      sessionEpoch,
      runEpoch,
      runRef,
      targetId: proposal?.proposal_ref ?? null,
      targetRevision: proposal?.proposal_revision ?? null,
    },
  });
  currentCtxRef.current = {
    hasToken: Boolean(token),
    ctx: {
      sessionEpoch,
      runEpoch,
      runRef,
      targetId: proposal?.proposal_ref ?? null,
      targetRevision: proposal?.proposal_revision ?? null,
    },
  };

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  // Reset transient submission messages when switching run or proposal revision.
  useEffect(() => {
    setReason("");
    setSubmitError(null);
    setSubmitNotice(null);
    setRetryableDecision(null);
    setLastDecisionKey(null);
    inFlightRef.current = false;
    setSubmitting(null);
  }, [runRef, runEpoch, proposal?.proposal_ref, proposal?.proposal_revision]);

  // Fetch trial evidence and proposal-cited evidence once each (never looping on error).
  useEffect(() => {
    if (
      trialArtifactId &&
      !evidenceCache[trialArtifactId] &&
      !evidenceLoading[trialArtifactId] &&
      !evidenceErrors[trialArtifactId]
    ) {
      onLoadArtifact(trialArtifactId);
    }
    for (const artifact of citedArtifacts) {
      if (
        !evidenceCache[artifact.id] &&
        !evidenceLoading[artifact.id] &&
        !evidenceErrors[artifact.id]
      ) {
        onLoadArtifact(artifact.id);
      }
    }
    // citedIdsKey tracks the exact list of cited artifact IDs.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [trialArtifactId, citedIdsKey, evidenceCache, evidenceLoading, evidenceErrors, onLoadArtifact]);

  const sendDecision = async (payload: ApprovalPayload, forcedKey?: string) => {
    if (inFlightRef.current || !proposal || !run) {
      return;
    }
    const signature = `${runRef}:${payload.proposal_ref}:${payload.proposal_revision}:${payload.decision}:${payload.reason ?? ""}`;
    let key = forcedKey ?? decisionKeysRef.current.get(signature);
    if (!key) {
      key = newRequestKey("review");
      decisionKeysRef.current.set(signature, key);
    }

    const originCtx = {
      sessionEpoch,
      runEpoch,
      runRef,
      targetId: payload.proposal_ref,
      targetRevision: payload.proposal_revision,
    };
    const isStillValid = () =>
      mountedRef.current &&
      isCurrentRunMutation(originCtx, currentCtxRef.current.ctx, currentCtxRef.current.hasToken);

    inFlightRef.current = true;
    setLastDecisionKey(key);
    setSubmitting(payload.decision);
    setSubmitError(null);
    setSubmitNotice(null);
    setRetryableDecision(null);

    try {
      const response = await submitProposalDecision(token, runRef, payload, key);
      if (!isStillValid()) {
        return;
      }
      setSubmitNotice(
        response.decision === "approved"
          ? response.reused
            ? `Approval already recorded for revision ${response.proposal_revision} (idempotent replay). Application and verification run asynchronously on the worker.`
            : `Approval recorded for revision ${response.proposal_revision}; queued for worker to apply and verify. Do not treat this as verified until post-apply checks finish.`
          : response.reused
            ? `Rejection already recorded for revision ${response.proposal_revision} (idempotent replay). Saved configuration remains unchanged.`
            : `Rejection recorded for revision ${response.proposal_revision}; queued to finalize the diagnosis with no configuration change.`,
      );
      await onDecisionAccepted(originCtx.sessionEpoch, originCtx.runEpoch);
    } catch (err) {
      if (!isStillValid()) {
        return;
      }
      if (err instanceof ApiError) {
        if (err.status === 401) {
          onUnauthorized(originCtx.sessionEpoch, originCtx.runEpoch);
          setSubmitError("HTTP 401 NOT_AUTHORIZED — verify your operator bearer credential.");
        } else if (err.status === 403) {
          setSubmitError(
            `HTTP 403 (${err.detail}) — this operator scope is not authorized to record a decision on this proposal.`,
          );
        } else if (err.status === 409) {
          await onDecisionConflict(
            err.detail,
            payload.proposal_ref,
            payload.proposal_revision,
            proposal.baseline_revision,
            originCtx.sessionEpoch,
            originCtx.runEpoch,
          );
        } else if (err.status >= 500) {
          setRetryableDecision({ key, payload });
          setSubmitError(
            `HTTP ${err.status} (${err.detail}) — submission outcome uncertain. Retry preserves the exact same payload and request key.`,
          );
        } else {
          setSubmitError(`HTTP ${err.status} (${err.detail}) — review the request before submitting again.`);
        }
      } else {
        setRetryableDecision({ key, payload });
        setSubmitError(
          "Network error — submission outcome uncertain. Retry preserves the exact same payload and request key.",
        );
      }
    } finally {
      if (isStillValid()) {
        inFlightRef.current = false;
        setSubmitting(null);
      }
    }
  };

  const handleDecisionClick = (decision: "approved" | "rejected") => {
    if (!proposal) {
      return;
    }
    const cleanedReason = reason.trim() || null;
    void sendDecision({
      proposal_ref: proposal.proposal_ref,
      proposal_revision: proposal.proposal_revision,
      decision,
      reason: cleanedReason,
    });
  };

  if (!run) {
    return (
      <section className="card">
        <p className="muted">
          Loading run <code className="mono wrap-anywhere">{runRef}</code>…
        </p>
      </section>
    );
  }

  if (!proposal) {
    const outcomeInfo = describeRunOutcome(run);
    return (
      <div className="stack">
        <InvestigationStepper run={run} events={events} />
        <section className="card">
          <h2>3. Review Change</h2>
          <DecisionSourceBadge run={run} exportSummary={run.export} />
          <p className="muted" style={{ marginTop: "0.75rem" }}>
            No candidate proposal is persisted for run <code className="mono wrap-anywhere">{run.run_ref}</code> yet
            (current status: <strong>{outcomeInfo.label}</strong>).
          </p>
          <button type="button" className="btn btn-secondary" onClick={() => onNavigate("timeline")}>
            ← Back to Timeline
          </button>
        </section>
      </div>
    );
  }

  const trialData = trialArtifactId ? (evidenceCache[trialArtifactId]?.data as TrialResult | undefined) : undefined;
  const trialError = trialArtifactId ? evidenceErrors[trialArtifactId] ?? null : null;
  const trialLoading = trialArtifactId ? Boolean(evidenceLoading[trialArtifactId]) : false;

  const eligibility = getProposalDecisionEligibility(run, submitting !== null);
  const { canApprove, canReject, approveDisabledReason } = eligibility;
  const canInteractWithReason = canApprove || canReject;
  const canRetryStoredDecision =
    retryableDecision !== null &&
    (retryableDecision.payload.decision === "approved" ? canApprove : canReject);
  const outcomeInfo = describeRunOutcome(run);
  const diffBeforeLabel =
    proposal.baseline_matches_current &&
    !proposal.verification &&
    !proposal.latest_operation?.applied_revision &&
    proposal.status !== "stale" &&
    proposal.approval?.decision !== "rejected"
      ? "Baseline value"
      : "Original baseline value";
  const diffAfterLabel = proposal.verification?.passed
    ? "Applied value (verified)"
    : proposal.verification?.passed === false
      ? "Applied value (verification failed)"
      : proposal.latest_operation?.status === "applied_pending_verification"
        ? "Applied value (verification pending)"
        : "Proposed value";

  const observedArtifacts = citedArtifacts.filter((a) => a.kind === "observation");
  const contractArtifacts = citedArtifacts.filter((a) => a.kind === "citation");
  const missingCitedRefs = proposal.evidence_refs.filter(
    (ref) => !run.artifacts.some((artifact) => artifact.reference === ref),
  );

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

      <InvestigationStepper run={run} events={events} />

      <section className="card">
        <div className="run-header">
          <div className="min-w-0">
            <div className="title-row">
              <h2>3. Review Proposed Change</h2>
              <span className={`pill pill-${outcomeInfo.tone}`} data-testid="review-status-badge">
                <span aria-hidden="true">{outcomeInfo.symbol}</span> {outcomeInfo.label}
              </span>
              <span className="pill pill-neutral">
                Proposal rev <strong data-testid="proposal-revision">{proposal.proposal_revision}</strong>
              </span>
              <span className="pill pill-neutral">{proposal.status}</span>
            </div>
            <div className="meta-row small">
              <span>
                Integration: <code className="mono">{proposal.integration_ref}</code> ({proposal.fixture})
              </span>
              <span>
                Required API: <code className="mono">{proposal.required_api_version}</code>
              </span>
              <span>
                Expected event: <code className="mono">{proposal.expected_event ?? "unspecified"}</code>
              </span>
            </div>
          </div>
          <button type="button" className="btn btn-secondary btn-sm" onClick={() => void onRefresh()}>
            Refresh
          </button>
        </div>

        <DecisionSourceBadge run={run} exportSummary={run.export} />

        {/* A. Diagnosis & Rationale */}
        <div className="review-grid-top">
          <div className="rationale-card">
            <h3>Diagnosis &amp; Rationale</h3>
            {run.symptom ? (
              <div className="rationale-row">
                <span className="rationale-label">Observed symptom</span>
                <p>{run.symptom}</p>
              </div>
            ) : null}
            <div className="rationale-row">
              <span className="rationale-label">Why the current config fails intent</span>
              <p>{proposal.explanation}</p>
            </div>
            <div className="rationale-row">
              <span className="rationale-label">Expected effect of this change</span>
              <p>{proposal.expected_effect}</p>
            </div>
          </div>

          {/* B. Exact Configuration Diff */}
          <div className="diff-hero-card">
            <div className="diff-hero-head">
              <h3>Exact Configuration Diff</h3>
              <span
                className={`pill pill-${proposal.baseline_matches_current ? "success" : "danger"}`}
              >
                <span aria-hidden="true">{proposal.baseline_matches_current ? "✓" : "!"}</span>{" "}
                {proposal.baseline_matches_current ? "Baseline matches saved config" : "Saved config changed"}
              </span>
            </div>

            <div className="diff-cards" data-testid="proposal-diff-table">
              {proposal.diff.map((change) => (
                <div key={change.path} className="diff-change-card">
                  <div className="diff-path">
                    <span className="muted small">Configuration path</span>
                    <code className="mono">{change.path}</code>
                  </div>
                  <div className="diff-values">
                    <div className="diff-val diff-before">
                      <span className="diff-val-label">{diffBeforeLabel}</span>
                      <code className="mono">{String(change.before)}</code>
                    </div>
                    <span className="diff-arrow" aria-hidden="true">→</span>
                    <div className="diff-val diff-after">
                      <span className="diff-val-label">{diffAfterLabel}</span>
                      <code className="mono">{String(change.after)}</code>
                    </div>
                  </div>
                </div>
              ))}
            </div>

            <div className="diff-meta small muted">
              <span>
                Proposal: <code className="mono">{proposal.proposal_ref}</code> (rev {proposal.proposal_revision})
              </span>
              <span>
                Baseline: <code className="mono" title={proposal.baseline_revision}>{shortHash(proposal.baseline_revision, 12)}</code>
              </span>
              <span>
                Saved: <code className="mono" title={proposal.current_config_revision}>{shortHash(proposal.current_config_revision, 12)}</code>
              </span>
            </div>

            <details className="details-block">
              <summary>Technical identifiers &amp; hashes</summary>
              <dl className="id-grid small">
                <div>
                  <dt>Proposal reference</dt>
                  <dd className="mono wrap-anywhere">{proposal.proposal_ref}</dd>
                </div>
                <div>
                  <dt>Proposal revision</dt>
                  <dd className="mono">{proposal.proposal_revision}</dd>
                </div>
                <div>
                  <dt>Authorized scope</dt>
                  <dd className="mono">{proposal.authorized_scope}</dd>
                </div>
                <div>
                  <dt>Fixture version</dt>
                  <dd className="mono">{proposal.fixture_version}</dd>
                </div>
                <div>
                  <dt>Candidate fingerprint</dt>
                  <dd className="mono wrap-anywhere">{proposal.candidate_fingerprint}</dd>
                </div>
                <div>
                  <dt>Proposal fingerprint</dt>
                  <dd className="mono wrap-anywhere">{proposal.proposal_fingerprint}</dd>
                </div>
                <div>
                  <dt>Baseline revision</dt>
                  <dd className="mono wrap-anywhere">{proposal.baseline_revision}</dd>
                </div>
                <div>
                  <dt>Current saved revision</dt>
                  <dd className="mono wrap-anywhere">{proposal.current_config_revision}</dd>
                </div>
              </dl>
            </details>
          </div>
        </div>
      </section>

      {/* C. Observed Evidence & Contract Evidence */}
      <section className="card">
        <div className="card-header">
          <div>
            <h3>Cited Evidence Summary</h3>
            <p className="muted small">
              Loaded from the authorized evidence API scoped to this run. Missing or failed evidence is shown
              explicitly and never reconstructed client-side.
            </p>
          </div>
          <span className="muted small mono">
            {proposal.evidence_refs.length} reference{proposal.evidence_refs.length === 1 ? "" : "s"}
          </span>
        </div>

        {missingCitedRefs.length > 0 ? (
          <div className="alert alert-warning small" role="alert">
            Evidence reference{missingCitedRefs.length === 1 ? "" : "s"} not available in published artifacts:{" "}
            <code className="mono wrap-anywhere">{missingCitedRefs.join(", ")}</code>
          </div>
        ) : null}

        <div className="two-col evidence-summary-grid">
          <div className="evidence-summary-card">
            <h4>Observed Evidence</h4>
            {observedArtifacts.length === 0 ? (
              <p className="muted small">No observation artifacts cited by this proposal.</p>
            ) : (
              observedArtifacts.map((artifact) => {
                const cached = evidenceCache[artifact.id];
                const loading = Boolean(evidenceLoading[artifact.id]);
                const err = evidenceErrors[artifact.id];
                const parsed = cached ? summarizeObservationData(cached.data) : null;
                return (
                  <div key={artifact.id} className="evidence-excerpt-block">
                    <div className="evidence-excerpt-head">
                      <code className="mono wrap-anywhere">{artifact.reference}</code>
                      {parsed ? <span className="pill pill-neutral">{parsed.tool}</span> : null}
                    </div>
                    {loading && !cached ? <p className="muted small">Loading observation…</p> : null}
                    {err && !cached ? (
                      <div className="alert alert-danger small" role="alert">
                        <span>Failed to retrieve observation ({err}).</span>{" "}
                        <button
                          type="button"
                          className="btn btn-secondary btn-sm"
                          onClick={() => onLoadArtifact(artifact.id)}
                        >
                          Retry
                        </button>
                      </div>
                    ) : null}
                    {parsed && cached ? (
                      <>
                        {parsed.facts.length > 0 ? (
                          <dl className="compact-facts">
                            {parsed.facts.map((fact) => (
                              <div key={`${fact.label}-${fact.value}`}>
                                <dt>{fact.label}</dt>
                                <dd className="mono wrap-anywhere">{fact.value}</dd>
                              </div>
                            ))}
                          </dl>
                        ) : (
                          <p className="muted small">Observation loaded; inspect raw JSON below for full details.</p>
                        )}
                        <details className="details-block">
                          <summary>Authorized observation JSON</summary>
                          <pre className="json-box">{JSON.stringify(cached.data, null, 2)}</pre>
                        </details>
                      </>
                    ) : null}
                  </div>
                );
              })
            )}
          </div>

          <div className="evidence-summary-card">
            <h4>Contract Evidence (Versioned Docs)</h4>
            {contractArtifacts.length === 0 ? (
              <p className="muted small">No documentation citations recorded for this proposal.</p>
            ) : (
              contractArtifacts.map((artifact) => {
                const cached = evidenceCache[artifact.id];
                const loading = Boolean(evidenceLoading[artifact.id]);
                const err = evidenceErrors[artifact.id];
                const parsed = cached ? parseCitationData(cached.data) : null;
                return (
                  <div key={artifact.id} className="evidence-excerpt-block">
                    <div className="evidence-excerpt-head">
                      <strong>{parsed?.title ?? parsed?.sourcePath ?? "Contract citation"}</strong>
                      {parsed?.apiVersion ? (
                        <span className="pill pill-neutral mono">{parsed.apiVersion}</span>
                      ) : null}
                    </div>
                    {parsed ? (
                      <div className="meta-row small">
                        <span>
                          Source: <code className="mono wrap-anywhere">{parsed.sourcePath ?? "—"}</code>
                        </span>
                        {parsed.sourceRevision ? (
                          <span>
                            Rev: <code className="mono">{parsed.sourceRevision}</code>
                          </span>
                        ) : null}
                        {parsed.sectionAnchor ? (
                          <span>
                            Section: <code className="mono wrap-anywhere">{parsed.sectionAnchor}</code>
                          </span>
                        ) : null}
                      </div>
                    ) : null}
                    {loading && !cached ? <p className="muted small">Loading documentation excerpt…</p> : null}
                    {err && !cached ? (
                      <div className="alert alert-danger small" role="alert">
                        <span>Failed to retrieve contract citation ({err}).</span>{" "}
                        <button
                          type="button"
                          className="btn btn-secondary btn-sm"
                          onClick={() => onLoadArtifact(artifact.id)}
                        >
                          Retry
                        </button>
                      </div>
                    ) : null}
                    {parsed && cached ? (
                      <>
                        {parsed.excerpt ? (
                          <>
                            <pre className="excerpt-box">{parsed.excerpt}</pre>
                            {parsed.excerptTruncated ? (
                              <p className="muted small">Excerpt truncated by server boundary.</p>
                            ) : null}
                          </>
                        ) : (
                          <p className="muted small">No excerpt body included in this record.</p>
                        )}
                        <details className="details-block">
                          <summary>Citation metadata &amp; snapshot</summary>
                          <div className="meta-row small" style={{ marginTop: "0.45rem" }}>
                            <span>
                              Chunk: <code className="mono wrap-anywhere">{artifact.reference}</code>
                            </span>
                            {parsed.snapshotId ? (
                              <span>
                                Snapshot: <code className="mono wrap-anywhere">{parsed.snapshotId}</code>
                              </span>
                            ) : null}
                          </div>
                          <pre className="json-box">{JSON.stringify(cached.data, null, 2)}</pre>
                        </details>
                      </>
                    ) : null}
                  </div>
                );
              })
            )}
          </div>
        </div>
      </section>

      {/* D. Four-Leg Isolated Trial */}
      <section className="card">
        <div className="card-header">
          <div>
            <h3>Four-Leg Isolated Trial</h3>
          </div>
          <span className="muted mono small wrap-anywhere">trial: {proposal.trial_ref}</span>
        </div>

        <TrialLegsGrid
          trial={trialData}
          summary={proposal.trial_summary}
          loading={trialLoading}
          error={trialError}
          onRetry={trialArtifactId ? () => onLoadArtifact(trialArtifactId) : undefined}
          contextNote="Tested against fresh isolated fixtures before touching saved configuration. A passing trial means the candidate is ready for review — it is NOT a persisted or verified resolution."
        />

        {proposal.verification ? (
          <div className="subsection">
            <h4>
              Post-Apply Persisted Verification{" "}
              <span className={`pill pill-${proposal.verification.passed ? "success" : "danger"}`}>
                {proposal.verification.passed ? "✓ Passed" : "✗ Failed"}
              </span>
            </h4>
            <RunChecksTable
              rows={[
                { label: "Verified saved config", checks: proposal.verification.checks.saved, role: "saved" },
                {
                  label: "Post-apply regression",
                  checks: proposal.verification.checks.healthy_regression,
                  role: "healthy_regression",
                },
              ]}
            />
          </div>
        ) : null}
      </section>

      {/* E. Operator Decision */}
      <section className="card decision-card">
        <div className="card-header">
          <div>
            <h3>Operator Decision</h3>
            <p className="muted small">
              Proposal review is separate from persisted application. Server-side authorization, scope, proposal
              revision, and baseline checks remain authoritative.
            </p>
          </div>
        </div>

        {run.status === "recovery_required" ? (
          <div className="alert alert-danger" role="alert">
            <strong>! Recovery required.</strong> Confirm the stopped worker claim and recover before taking further
            mutation actions on this run.
          </div>
        ) : null}

        {proposal.approval ? (
          <div className="alert alert-info" role="status">
            <strong>
              Recorded decision: {proposal.approval.decision} (revision {proposal.approval.proposal_revision})
            </strong>
            <div className="small muted">
              Operator: <code className="mono">{proposal.approval.operator_id}</code> · Decided at:{" "}
              <code className="mono">{proposal.approval.decided_at}</code> · Approval ref:{" "}
              <code className="mono wrap-anywhere">{proposal.approval.approval_ref}</code>
            </div>
            {proposal.approval.reason ? <div>Reason: {proposal.approval.reason}</div> : null}
            {run.status === "queued" || run.status === "applying" || run.status === "running" ? (
              <div className="small" style={{ marginTop: "0.45rem" }}>
                {proposal.approval.decision === "rejected"
                  ? "Worker is finalizing the rejection. No configuration change will be applied and no post-apply verification will run."
                  : `Worker is processing the approved decision (current status: ${run.status}). Wait for post-apply verification before treating the change as resolved.`}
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
            {!proposal.baseline_matches_current || proposal.status === "stale" ? (
              <div className="alert alert-danger" role="alert">
                <strong>! Stale proposal — saved configuration changed.</strong>{" "}
                {approveDisabledReason ??
                  "Approve & Apply is disabled because this proposal no longer matches the current saved revision. You can reject it (leaving the saved configuration unchanged) and start a new investigation."}
              </div>
            ) : null}

            <div className="decision-scope-grid">
              <div className="decision-scope-box">
                <strong>Approve &amp; Apply permits:</strong>
                <p className="muted small">
                  Applying the exact stored diff above to <code className="mono">{proposal.integration_ref}</code>{" "}
                  (rev {proposal.proposal_revision}) and running independent saved-config and healthy-regression
                  verification.
                </p>
              </div>
              <div className="decision-scope-box">
                <strong>Reject Proposal does:</strong>
                <p className="muted small">
                  Records the rejection in the approval ledger, preserves the diagnosis and evidence, and leaves the
                  saved configuration unchanged.
                </p>
              </div>
            </div>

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
                disabled={!canInteractWithReason}
              />
            </div>

            {submitError ? (
              <div className="alert alert-danger" role="alert">
                <div>{submitError}</div>
                {retryableDecision ? (
                  <button
                    type="button"
                    className="btn btn-secondary btn-sm"
                    style={{ marginTop: "0.5rem" }}
                    onClick={() => void sendDecision(retryableDecision.payload, retryableDecision.key)}
                    disabled={!canRetryStoredDecision}
                  >
                    Retry {retryableDecision.payload.decision} (same payload &amp; request key)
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
                disabled={!canApprove}
                title={approveDisabledReason ?? undefined}
                onClick={() => handleDecisionClick("approved")}
              >
                {submitting === "approved" ? "Submitting approval…" : "Approve & Apply"}
              </button>
              <button
                type="button"
                className="btn btn-outline-danger"
                disabled={!canReject}
                onClick={() => handleDecisionClick("rejected")}
              >
                {submitting === "rejected" ? "Submitting rejection…" : "Reject Proposal"}
              </button>
              {lastDecisionKey ? (
                <span className="muted mono small wrap-anywhere">Idempotency-Key: {lastDecisionKey}</span>
              ) : null}
            </div>
          </div>
        )}
      </section>

      {/* F. Full Authorized Artifacts */}
      <section className="card">
        <details className="details-block" style={{ marginTop: 0, border: 0, padding: 0 }}>
          <summary className="details-summary-lg">
            All Authorized Evidence &amp; Artifacts ({run.artifacts.length})
          </summary>
          <div className="details-body">
            <p className="muted small" style={{ marginTop: 0 }}>
              Includes proposal-cited artifacts and any additional retrieved context scoped to this run.
            </p>
            <EvidencePanel
              artifacts={run.artifacts}
              evidenceCache={evidenceCache}
              loadingIds={evidenceLoading}
              errorIds={evidenceErrors}
              onLoadArtifact={onLoadArtifact}
              citedRefs={proposal.evidence_refs}
            />
          </div>
        </details>
      </section>
    </div>
  );
}
