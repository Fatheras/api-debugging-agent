import { useEffect, useState } from "react";
import {
  checksPassed,
  describeDecisionSource,
  describeReportExecutionFacts,
  describeRunOutcome,
  describeTraceAction,
  formatCostUsd,
  formatDurationSeconds,
  formatSequenceTransition,
  formatTimestamp,
  shortHash,
  shortRef,
} from "../format";
import { buildMarkdownReport, triggerFileDownload } from "../reportExport";
import type {
  ConsoleView,
  EvidenceResponse,
  RunChecks,
  RunReportResponse,
  RunStatusResponse,
  TraceEvent,
} from "../types";
import { DecisionSourceBadge } from "./DecisionSourceBadge";
import { EvidencePanel } from "./EvidencePanel";
import { InvestigationStepper } from "./InvestigationStepper";
import { RunChecksTable } from "./RunChecksTable";
import { TrialLegsGrid } from "./TrialLegsGrid";

interface ReportViewProps {
  runRef: string;
  run: RunStatusResponse | null;
  events: TraceEvent[];
  report: RunReportResponse | null;
  loading: boolean;
  error: string | null;
  evidenceCache: Record<string, EvidenceResponse>;
  evidenceLoading: Record<string, boolean>;
  evidenceErrors: Record<string, string>;
  onLoadArtifact: (artifactId: string) => void;
  onRefresh: () => Promise<void>;
  onNavigate: (view: ConsoleView) => void;
}

function VerificationCheckCard({ title, checks }: { title: string; checks: RunChecks | null }) {
  const passed = checksPassed(checks);
  const tone = passed === true ? "success" : passed === false ? "danger" : "neutral";
  const label = passed === true ? "✓ Passed" : passed === false ? "✗ Failed" : "Not recorded";

  return (
    <div className={`verif-check-card tone-${tone}`}>
      <div className="verif-check-head">
        <h4>{title}</h4>
        <span className={`pill pill-${tone}`}>{label}</span>
      </div>
      {checks ? (
        <dl className="compact-facts">
          <div>
            <dt>Customers</dt>
            <dd className="mono tabular">
              {checks.customer_count} / {checks.expected_customers}
            </dd>
          </div>
          <div>
            <dt>Complete / unique / values</dt>
            <dd className="mono">
              {checks.complete ? "yes" : "no"} / {checks.unique ? "yes" : "no"} /{" "}
              {checks.record_values ? "yes" : "no"}
            </dd>
          </div>
          {checks.event_delivered !== null || checks.event_consumed !== null ? (
            <div>
              <dt>Event delivered / consumed</dt>
              <dd className="mono">
                {checks.event_delivered === null ? "n/a" : checks.event_delivered ? "yes" : "no"} /{" "}
                {checks.event_consumed === null ? "n/a" : checks.event_consumed ? "yes" : "no"}
              </dd>
            </div>
          ) : null}
          <div>
            <dt>Received topics</dt>
            <dd className="mono wrap-anywhere">
              {checks.received_topics.length > 0 ? checks.received_topics.join(", ") : "none"}
            </dd>
          </div>
          <div>
            <dt>HTTP responses</dt>
            <dd className="mono tabular">{checks.http_responses}</dd>
          </div>
        </dl>
      ) : (
        <p className="muted small">Check snapshot was not recorded.</p>
      )}
    </div>
  );
}

export function ReportView({
  runRef,
  run,
  events,
  report,
  loading,
  error,
  evidenceCache,
  evidenceLoading,
  evidenceErrors,
  onLoadArtifact,
  onRefresh,
  onNavigate,
}: ReportViewProps) {
  const [downloadStatus, setDownloadStatus] = useState<string | null>(null);

  useEffect(() => {
    if (!report) {
      return;
    }
    for (const artifact of report.artifacts) {
      if (!evidenceCache[artifact.id] && !evidenceLoading[artifact.id] && !evidenceErrors[artifact.id]) {
        onLoadArtifact(artifact.id);
      }
    }
  }, [report, evidenceCache, evidenceLoading, evidenceErrors, onLoadArtifact]);

  if (loading && !report) {
    return (
      <section className="card">
        <p className="muted">
          Loading report for <code className="mono wrap-anywhere">{runRef}</code>…
        </p>
      </section>
    );
  }

  if (!report) {
    const outcomeInfo = run ? describeRunOutcome(run) : null;
    return (
      <div className="stack">
        {run ? <InvestigationStepper run={run} events={events} /> : null}
        <section className="card">
          <h2>4. Final or Partial Report</h2>
          <DecisionSourceBadge run={run} exportSummary={run?.export} />
          <p className="muted" style={{ marginTop: "0.75rem" }}>
            {error ?? "No report has been published yet while the worker processes this run."}
            {outcomeInfo ? ` Current status: ${outcomeInfo.label}.` : ""}
          </p>
          <div className="form-actions">
            <button type="button" className="btn btn-secondary" onClick={() => onNavigate("timeline")}>
              ← Back to Timeline
            </button>
            <button type="button" className="btn btn-secondary" onClick={() => void onRefresh()}>
              Check again
            </button>
          </div>
        </section>
      </div>
    );
  }

  const outcomeInfo = describeRunOutcome({ status: report.status, proposal: report.proposal });
  const { investigation, proposal } = report;
  const ctx = investigation.context;
  const source = describeDecisionSource(run);
  const sequenceLabel = formatSequenceTransition(run?.operation_sequences);
  const applyDuration = formatDurationSeconds(
    proposal?.latest_operation?.applied_at,
    proposal?.latest_operation?.completed_at,
  );
  const restoredSeq = run?.operation_sequences?.restored_seq;
  const backendMismatch =
    source.backendValue !== null &&
    typeof ctx.agent_backend === "string" &&
    ctx.agent_backend !== source.backendValue;

  const handleDownloadMarkdown = () => {
    const markdown = buildMarkdownReport(report, evidenceCache, run);
    const filename = `investigation-${report.run_ref}.md`;
    triggerFileDownload(filename, markdown, "text/markdown;charset=utf-8");
    setDownloadStatus(`Downloaded ${filename}`);
  };

  const handleDownloadJson = () => {
    const json = JSON.stringify(report, null, 2);
    const filename = `investigation-${report.run_ref}.json`;
    triggerFileDownload(filename, json, "application/json;charset=utf-8");
    setDownloadStatus(`Downloaded ${filename} (canonical API report)`);
  };

  const isVerifiedResolution =
    report.status === "resolved_verified" && proposal?.verification?.passed === true;
  const executionFacts = describeReportExecutionFacts(report.status, proposal, investigation.trials.length);
  const diffBeforeLabel =
    proposal &&
    proposal.baseline_matches_current &&
    !proposal.verification &&
    !proposal.latest_operation?.applied_revision &&
    proposal.status !== "stale" &&
    proposal.approval?.decision !== "rejected"
      ? "Baseline value"
      : "Original baseline value";
  const diffAfterLabel = proposal?.verification?.passed
    ? "Applied value (verified)"
    : proposal?.verification?.passed === false
      ? "Applied value (verification failed)"
      : proposal?.latest_operation?.status === "applied_pending_verification"
        ? "Applied value (verification pending)"
        : "Proposed value";

  return (
    <div className="stack">
      <InvestigationStepper
        run={run ?? { status: report.status, terminal_reason: report.terminal_reason, proposal }}
        events={events}
        actionTrace={investigation.action_trace}
      />

      <section className="card">
        <div className="run-header">
          <div className="min-w-0">
            <div className="title-row">
              <h2>4. Investigation Report</h2>
              <span className={`pill pill-${outcomeInfo.tone}`} data-testid="report-status-badge">
                <span aria-hidden="true">{outcomeInfo.symbol}</span> {outcomeInfo.label}
              </span>
              <code className="mono muted small">{report.status}</code>
            </div>
            <div className="meta-row small">
              <span>
                Run: <code className="mono wrap-anywhere">{report.run_ref}</code>
              </span>
              <span>
                Integration: <code className="mono">{ctx.integration_ref}</code>
              </span>
              <span>
                Terminal reason: <code className="mono">{report.terminal_reason}</code>
              </span>
            </div>
          </div>

          <div className="header-actions">
            <button type="button" className="btn btn-secondary btn-sm" onClick={() => void onRefresh()}>
              Refresh
            </button>
            <button type="button" className="btn btn-primary btn-sm" onClick={handleDownloadMarkdown}>
              Download Markdown
            </button>
            <button type="button" className="btn btn-secondary btn-sm" onClick={handleDownloadJson}>
              Download JSON
            </button>
          </div>
        </div>

        <DecisionSourceBadge run={run} exportSummary={run?.export} />
        {backendMismatch ? (
          <div className="alert alert-warning small" role="status" style={{ marginTop: "0.65rem" }}>
            Stored report context recorded <code className="mono">{ctx.agent_backend}</code>, while the authoritative
            run record reports <code className="mono">{source.backendValue}</code>.
          </div>
        ) : null}

        {downloadStatus ? (
          <div className="alert alert-info small" role="status" data-testid="download-status" style={{ marginTop: "0.65rem" }}>
            {downloadStatus}
          </div>
        ) : null}

        {run?.symptom ? (
          <div className="symptom-strip">
            <span className="symptom-kicker">Customer-visible symptom</span>
            <p className="symptom-text">{run.symptom}</p>
          </div>
        ) : null}

        <div className="subsection">
          <h3>Outcome Summary</h3>
          <p className="summary-text">{report.summary || investigation.summary}</p>
        </div>

        <dl className="metrics-grid" style={{ marginTop: "0.85rem" }}>
          <div className="metric-box">
            <dt>Revision sequence</dt>
            <dd className="mono tabular" data-testid="report-sequence-transition">
              {sequenceLabel ??
                (isVerifiedResolution
                  ? "unavailable"
                  : proposal?.latest_operation?.status === "applied_pending_verification"
                    ? "pending / unavailable"
                    : "unchanged (no apply)")}
            </dd>
            <span className="muted small">
              {sequenceLabel
                ? "From persisted operation record"
                : proposal?.latest_operation
                  ? "Sequence values unavailable"
                  : "No apply operation"}
            </span>
          </div>
          <div className="metric-box">
            <dt>Fixture / API</dt>
            <dd className="mono">
              {ctx.fixture ?? "—"} / {ctx.required_api_version ?? "—"}
            </dd>
            <span className="muted small">Expected event: {ctx.expected_event ?? "unspecified"}</span>
          </div>
          <div className="metric-box">
            <dt>Attempts (Model / MCP / Trial HTTP)</dt>
            <dd className="mono tabular">
              {investigation.counters.model_attempts} / {investigation.counters.mcp_attempts} /{" "}
              {investigation.counters.trial_http_attempts}
            </dd>
            <span className="muted small">
              Cost reserved / charged:{" "}
              <span className="nowrap">{formatCostUsd(investigation.counters.estimated_cost_reserved_usd)}</span> /{" "}
              <span className="nowrap">{formatCostUsd(investigation.counters.estimated_cost_charged_usd)}</span>
            </span>
          </div>
          <div className="metric-box">
            <dt>Apply + verify duration</dt>
            <dd className="mono tabular">{applyDuration ?? "unavailable"}</dd>
            <span className="muted small">
              {applyDuration ? "applied_at → completed_at" : "Requires persisted start & end"}
            </span>
          </div>
        </dl>
      </section>

      {proposal ? (
        <section className="card">
          <div className="card-header">
            <div>
              <h3>
                {proposal.verification
                  ? proposal.verification.passed
                    ? "Applied Change & Persisted Verification"
                    : "Applied Change & Failed Verification"
                  : proposal.approval?.decision === "rejected"
                    ? "Rejected Proposal (Not Applied or Verified)"
                    : proposal.latest_operation?.status === "applied_pending_verification"
                      ? "Approved Change (Verification Pending)"
                      : proposal.latest_operation?.status === "pending"
                        ? "Approved Proposal (Application Pending)"
                        : proposal.latest_operation?.status === "apply_rejected"
                          ? "Approved Proposal (Apply Rejected — Not Applied)"
                          : proposal.status === "stale"
                            ? "Stale Proposal (Not Applied)"
                            : "Configuration Proposal (Not Verified)"}
              </h3>
              <div className="meta-row small">
                <span>
                  Proposal: <code className="mono">{proposal.proposal_ref}</code> rev {proposal.proposal_revision}
                </span>
                <span>
                  Proposal status: <code className="mono">{proposal.status}</code>
                </span>
                {proposal.approval ? (
                  <span>
                    Decision: <code className="mono">{proposal.approval.decision}</code> by{" "}
                    <code className="mono">{proposal.approval.operator_id}</code>
                  </span>
                ) : null}
              </div>
            </div>
            {proposal.verification ? (
              <span
                className={`pill pill-${proposal.verification.passed ? "success" : "danger"}`}
                data-testid="verification-status-badge"
              >
                {proposal.verification.passed ? "✓ Persisted checks passed" : "✗ Persisted checks failed"}
              </span>
            ) : null}
          </div>

          <div className="diff-cards">
            {proposal.diff.map((change) => (
              <div key={change.path} className="diff-change-card">
                <div className="diff-path">
                  <span className="muted small">
                    {proposal.verification?.passed
                      ? "Applied configuration path"
                      : proposal.approval?.decision === "rejected"
                        ? "Rejected configuration path"
                        : "Proposed configuration path"}
                  </span>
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

          {proposal.verification ? (
            <div className="subsection">
              <div className="verif-ref-strip">
                <div>
                  <span className="muted small">Operation ref</span>
                  <div className="mono small nowrap" title={proposal.verification.operation_id}>
                    {shortRef(proposal.verification.operation_id, 12, 6)}
                  </div>
                </div>
                <div>
                  <span className="muted small">Verification ref</span>
                  <div className="mono small nowrap" title={proposal.verification.verification_ref}>
                    {shortRef(proposal.verification.verification_ref, 14, 6)}
                  </div>
                </div>
                <div>
                  <span className="muted small">Verified revision</span>
                  <div className="mono small nowrap" title={proposal.verification.verified_revision}>
                    {shortRef(proposal.verification.verified_revision, 12, 6)}
                  </div>
                </div>
                <div>
                  <span className="muted small">Verified at</span>
                  <div className="mono small">{formatTimestamp(proposal.verification.verified_at)}</div>
                </div>
                <div>
                  <span className="muted small">Verification HTTP</span>
                  <div className="mono small tabular">{proposal.verification.http_attempts} requests</div>
                </div>
                <div>
                  <span className="muted small">Restore outcome</span>
                  <div className="mono small">{proposal.verification.restore_outcome}</div>
                </div>
              </div>

              {proposal.verification.checks.failure_reason ? (
                <div className="alert alert-danger small" role="alert" style={{ marginTop: "0.75rem" }}>
                  Verification failure reason:{" "}
                  <code className="mono">{proposal.verification.checks.failure_reason}</code>
                  {proposal.verification.restored_revision ? (
                    <>
                      {" "}
                      — restored revision{" "}
                      <code className="mono wrap-anywhere">{proposal.verification.restored_revision}</code>
                      {typeof restoredSeq === "number" ? ` (config_seq ${restoredSeq})` : ""}
                    </>
                  ) : null}
                </div>
              ) : null}

              <div className="two-col">
                <VerificationCheckCard
                  title="Saved configuration check"
                  checks={proposal.verification.checks.saved}
                />
                <VerificationCheckCard
                  title="Healthy regression check"
                  checks={proposal.verification.checks.healthy_regression}
                />
              </div>

              <details className="details-block">
                <summary>View verification check matrix &amp; full revisions</summary>
                <div className="details-body">
                  <RunChecksTable
                    rows={[
                      { label: "Saved integration", checks: proposal.verification.checks.saved, role: "saved" },
                      {
                        label: "Healthy regression",
                        checks: proposal.verification.checks.healthy_regression,
                        role: "healthy_regression",
                      },
                    ]}
                  />
                  <dl className="id-grid small" style={{ marginTop: "0.75rem" }}>
                    <div>
                      <dt>Operation ref</dt>
                      <dd className="mono wrap-anywhere">{proposal.verification.operation_id}</dd>
                    </div>
                    <div>
                      <dt>Verification ref</dt>
                      <dd className="mono wrap-anywhere">{proposal.verification.verification_ref}</dd>
                    </div>
                    <div>
                      <dt>Baseline revision</dt>
                      <dd className="mono wrap-anywhere">{ctx.baseline_revision ?? "—"}</dd>
                    </div>
                    <div>
                      <dt>Resolved revision</dt>
                      <dd className="mono wrap-anywhere">{report.resolved_revision ?? "none"}</dd>
                    </div>
                    <div>
                      <dt>Corpus snapshot</dt>
                      <dd className="mono wrap-anywhere">{ctx.corpus_snapshot_id}</dd>
                    </div>
                    <div>
                      <dt>Verified revision</dt>
                      <dd className="mono wrap-anywhere">{proposal.verification.verified_revision}</dd>
                    </div>
                  </dl>
                </div>
              </details>
            </div>
          ) : proposal.latest_operation ? (
            <div
              className={`alert alert-${proposal.latest_operation.status === "applied_pending_verification" ? "info" : "warning"} small`}
              role="status"
              style={{ marginTop: "0.75rem" }}
            >
              {executionFacts.applyLine}
            </div>
          ) : null}
        </section>
      ) : null}

      {investigation.trials.length > 0 ? (
        <section className="card">
          <h3>Pre-Approval Isolated Trial</h3>
          {investigation.trials.map((trial) => (
            <div key={trial.trial_ref} className="subsection" style={{ marginTop: "0.5rem" }}>
              <div className="meta-row small" style={{ marginBottom: "0.4rem" }}>
                <span>
                  Trial ref: <code className="mono wrap-anywhere">{trial.trial_ref}</code>
                </span>
              </div>
              <TrialLegsGrid
                trial={trial}
                contextNote="Recorded before operator approval against isolated synthetic fixtures."
              />
            </div>
          ))}
        </section>
      ) : null}

      <section className="card">
        <h3>Authorized Evidence &amp; Source Citations</h3>
        <EvidencePanel
          artifacts={report.artifacts}
          evidenceCache={evidenceCache}
          loadingIds={evidenceLoading}
          errorIds={evidenceErrors}
          onLoadArtifact={onLoadArtifact}
          citedRefs={proposal?.evidence_refs}
        />
      </section>

      <div className="view-grid">
        <section className="card">
          <h3>Limitations &amp; Uncertainty</h3>
          <ul className="limitations-list small">
            <li>
              <strong>Synthetic Lab Scope:</strong> This console is backed by the seeded local integration lab rather
              than external production customer systems.
            </li>
            <li>
              <strong>Trial Activity:</strong> {executionFacts.trialLine}
            </li>
            <li>
              <strong>Application &amp; Verification:</strong> {executionFacts.applyLine}
            </li>
            {source.kind === "stub" ? (
              <li>
                <strong>Scripted Decision Source:</strong> Decisions came from the local scripted stub (
                <code className="mono">AGENT_MODE=stub</code>), not a live LLM. Local lab HTTP requests, PostgreSQL
                state, and any recorded trials or post-apply checks executed locally.
              </li>
            ) : null}
            {source.kind === "unavailable" || source.kind === "unrecognized" ? (
              <li>
                <strong>Decision Source Notice:</strong> {source.detail}
              </li>
            ) : null}
            {report.status === "resolved_verified" ? (
              <li>
                <strong>Verified Outcome Scope:</strong> <code className="mono">resolved_verified</code> confirms
                saved-configuration and healthy-regression checks passed on revision{" "}
                <code className="mono">{shortHash(report.resolved_revision, 16)}</code>. Semantic diagnosis quality is
                evaluated separately offline.
              </li>
            ) : null}
            {report.status === "unresolved" ? (
              <li>
                <strong>Unresolved Outcome ({report.terminal_reason}):</strong>{" "}
                {proposal?.verification?.restore_outcome === "restored"
                  ? `Verification failed; previous configuration was restored as revision ${shortHash(proposal.verification.restored_revision, 16)}${typeof restoredSeq === "number" ? ` (config_seq ${restoredSeq})` : ""}.`
                  : proposal?.verification?.restore_outcome === "needs_operator_attention"
                    ? "Saved configuration changed concurrently; manual operator reconciliation is required."
                    : proposal?.latest_operation?.error_code
                      ? `Application rejected (${proposal.latest_operation.error_code}).`
                      : "Investigation did not produce a verified resolution."}
              </li>
            ) : null}
            {report.status === "clarification_required" || report.status === "candidate_ready_for_review" ? (
              <li>
                <strong>In-Progress Snapshot:</strong> The run is currently paused at{" "}
                <code className="mono">{report.status}</code> and has not reached a final outcome.
              </li>
            ) : null}
            {investigation.model_error ? (
              <li>
                <strong>Model Error Recorded:</strong> <code className="mono">{investigation.model_error}</code>
              </li>
            ) : null}
            {investigation.unresolved_questions.map((question) => (
              <li key={question}>
                <strong>Unresolved Question:</strong> {question}
              </li>
            ))}
          </ul>
        </section>

        <section className="card">
          <h3>Recorded Action Trace</h3>
          <ol className="trace-list">
            {investigation.action_trace.map((entry, idx) => (
              <li key={`${idx}-${entry.action}`} className="trace-item">
                <div className="trace-seq mono">#{idx + 1}</div>
                <div className="trace-main min-w-0">
                  <div className="trace-title">{describeTraceAction(entry.action)}</div>
                  <div className="meta-row small">
                    <span>
                      <code className="mono">{entry.action}</code>
                    </span>
                    <span>
                      → <code className="mono">{entry.outcome}</code>
                    </span>
                  </div>
                </div>
              </li>
            ))}
          </ol>
        </section>
      </div>
    </div>
  );
}
