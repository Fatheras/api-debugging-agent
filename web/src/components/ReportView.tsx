import { useEffect, useState } from "react";
import { describeRunStatus, describeTraceAction, formatCostUsd, shortHash } from "../format";
import { buildMarkdownReport, triggerFileDownload } from "../reportExport";
import type { ConsoleView, EvidenceResponse, RunReportResponse, RunStatusResponse } from "../types";
import { EvidencePanel } from "./EvidencePanel";
import { RunChecksTable } from "./RunChecksTable";

interface ReportViewProps {
  runRef: string;
  run: RunStatusResponse | null;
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

export function ReportView({
  runRef,
  run,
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
        <p className="muted">Loading report for <code className="mono">{runRef}</code>…</p>
      </section>
    );
  }

  if (!report) {
    const statusInfo = run ? describeRunStatus(run.status) : null;
    return (
      <section className="card">
        <h2>4. Final or Partial Report</h2>
        <p className="muted">
          {error ?? "No report has been published yet while the worker processes this run."}
          {statusInfo ? ` Current status: ${statusInfo.label}.` : ""}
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
    );
  }

  const statusInfo = describeRunStatus(report.status);
  const { investigation, proposal } = report;
  const ctx = investigation.context;

  const handleDownloadMarkdown = () => {
    const markdown = buildMarkdownReport(report, evidenceCache);
    const filename = `investigation-${report.run_ref}.md`;
    triggerFileDownload(filename, markdown, "text/markdown;charset=utf-8");
    setDownloadStatus(`Downloaded ${filename}`);
  };

  const handleDownloadJson = () => {
    const json = JSON.stringify(report, null, 2);
    const filename = `investigation-${report.run_ref}.json`;
    triggerFileDownload(filename, json, "application/json;charset=utf-8");
    setDownloadStatus(`Downloaded ${filename}`);
  };

  return (
    <div className="stack">
      <section className="card">
        <div className="run-header">
          <div>
            <div className="title-row">
              <h2>4. Investigation Report</h2>
              <span className={`pill pill-${statusInfo.tone}`} data-testid="report-status-badge">
                {statusInfo.label}
              </span>
              <code className="mono muted">{report.status}</code>
            </div>
            <div className="meta-row small">
              <span>Run: <code className="mono">{report.run_ref}</code></span>
              <span>Integration: <code className="mono">{ctx.integration_ref}</code></span>
              <span>Terminal reason: <code className="mono">{report.terminal_reason}</code></span>
              {report.resolved_revision ? (
                <span>
                  Resolved revision:{" "}
                  <code className="mono" title={report.resolved_revision}>
                    {shortHash(report.resolved_revision, 16)}
                  </code>
                </span>
              ) : null}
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

        {downloadStatus ? (
          <div className="alert alert-info" role="status" data-testid="download-status">
            {downloadStatus}
          </div>
        ) : null}

        <div className="subsection">
          <h3>Outcome Summary</h3>
          <p className="summary-text">{report.summary || investigation.summary}</p>
        </div>

        <dl className="metrics-grid">
          <div className="metric-box">
            <dt>Fixture / API</dt>
            <dd className="mono">
              {ctx.fixture ?? "—"} / {ctx.required_api_version ?? "—"}
            </dd>
          </div>
          <div className="metric-box">
            <dt>Expected event</dt>
            <dd className="mono">{ctx.expected_event ?? "unspecified"}</dd>
          </div>
          <div className="metric-box">
            <dt>Baseline revision</dt>
            <dd className="mono" title={ctx.baseline_revision ?? undefined}>
              {shortHash(ctx.baseline_revision, 16)}
            </dd>
          </div>
          <div className="metric-box">
            <dt>Corpus snapshot</dt>
            <dd className="mono" title={ctx.corpus_snapshot_id}>
              {shortHash(ctx.corpus_snapshot_id, 16)}
            </dd>
          </div>
          <div className="metric-box">
            <dt>Attempts (Model / MCP / Trial HTTP)</dt>
            <dd className="mono">
              {investigation.counters.model_attempts} / {investigation.counters.mcp_attempts} /{" "}
              {investigation.counters.trial_http_attempts}
            </dd>
          </div>
          <div className="metric-box">
            <dt>Cost reserved / charged</dt>
            <dd className="mono">
              {formatCostUsd(investigation.counters.estimated_cost_reserved_usd)} /{" "}
              {formatCostUsd(investigation.counters.estimated_cost_charged_usd)}
            </dd>
          </div>
        </dl>
      </section>

      {proposal ? (
        <section className="card">
          <h3>Configuration Proposal &amp; Verification</h3>
          <div className="meta-row small" style={{ marginBottom: "0.75rem" }}>
            <span>Proposal: <code className="mono">{proposal.proposal_ref}</code> rev {proposal.proposal_revision}</span>
            <span>Proposal status: <code className="mono">{proposal.status}</code></span>
            {proposal.approval ? (
              <span>
                Decision: <code className="mono">{proposal.approval.decision}</code> by{" "}
                <code className="mono">{proposal.approval.operator_id}</code>
              </span>
            ) : null}
          </div>

          <div className="table-scroll">
            <table className="data-table diff-table">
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

          {proposal.verification ? (
            <div className="subsection">
              <h4>
                Post-Apply Verification{" "}
                <span className={`pill pill-${proposal.verification.passed ? "success" : "danger"}`}>
                  {proposal.verification.passed ? "Passed" : "Failed"}
                </span>
              </h4>
              <div className="meta-row small" style={{ marginBottom: "0.5rem" }}>
                <span>Verification ref: <code className="mono">{proposal.verification.verification_ref}</code></span>
                <span>Operation: <code className="mono">{proposal.verification.operation_id}</code></span>
                <span>Restore outcome: <code className="mono">{proposal.verification.restore_outcome}</code></span>
                {proposal.verification.restored_revision ? (
                  <span>
                    Restored revision:{" "}
                    <code className="mono">{shortHash(proposal.verification.restored_revision, 16)}</code>
                  </span>
                ) : null}
              </div>
              <RunChecksTable
                rows={[
                  { label: "Saved integration", checks: proposal.verification.checks.saved },
                  { label: "Healthy regression", checks: proposal.verification.checks.healthy_regression },
                ]}
              />
            </div>
          ) : null}
        </section>
      ) : null}

      {investigation.trials.length > 0 ? (
        <section className="card">
          <h3>Isolated Lab Trials</h3>
          {investigation.trials.map((trial) => (
            <div key={trial.trial_ref} className="subsection">
              <div className="meta-row small" style={{ marginBottom: "0.5rem" }}>
                <span>Trial: <code className="mono">{trial.trial_ref}</code></span>
                <span>Outcome: <code className="mono">{trial.outcome}</code></span>
                <span>Reproduced: <code className="mono">{String(trial.reproduced)}</code></span>
                <span>HTTP attempts: <code className="mono">{trial.http_attempts}</code></span>
              </div>
              <RunChecksTable
                rows={[
                  { label: "Baseline", checks: trial.baseline },
                  { label: "Candidate", checks: trial.candidate },
                  { label: "Healthy regression", checks: trial.healthy_regression },
                  { label: "Repeat baseline", checks: trial.repeat_baseline },
                ]}
              />
            </div>
          ))}
        </section>
      ) : null}

      <section className="card">
        <h3>Evidence &amp; Source Links</h3>
        <EvidencePanel
          artifacts={report.artifacts}
          evidenceCache={evidenceCache}
          loadingIds={evidenceLoading}
          errorIds={evidenceErrors}
          onLoadArtifact={onLoadArtifact}
        />
      </section>

      <div className="view-grid">
        <section className="card">
          <h3>Limitations &amp; Uncertainty</h3>
          <ul className="limitations-list">
            <li>
              <strong>Synthetic Lab Scope:</strong> Observations, trials, and post-apply checks ran against the seeded
              local integration lab, not external production customer systems.
            </li>
            {report.status === "resolved_verified" ? (
              <li>
                <strong>Verified Outcome Scope:</strong> <code>resolved_verified</code> confirms saved-configuration
                and healthy-regression checks passed on revision <code>{shortHash(report.resolved_revision, 16)}</code>.
                Causal diagnosis quality is evaluated separately offline.
              </li>
            ) : null}
            {report.status === "diagnosed" ? (
              <li>
                <strong>No Change Applied:</strong> The saved integration configuration remains unchanged.
                {proposal?.approval?.decision === "rejected"
                  ? " The proposed configuration patch was rejected by the operator."
                  : ""}
              </li>
            ) : null}
            {report.status === "unresolved" ? (
              <li>
                <strong>Unresolved Outcome ({report.terminal_reason}):</strong>{" "}
                {proposal?.verification?.restore_outcome === "restored"
                  ? `Verification failed; previous configuration was restored as revision ${shortHash(proposal.verification.restored_revision, 16)}.`
                  : proposal?.verification?.restore_outcome === "needs_operator_attention"
                    ? "Saved configuration changed concurrently; manual operator reconciliation is required."
                    : proposal?.latest_operation?.error_code
                      ? `Application rejected (${proposal.latest_operation.error_code}).`
                      : "Investigation could not apply and verify a fix."}
              </li>
            ) : null}
            {report.status === "partial" ? (
              <li>
                <strong>Incomplete / Partial Investigation ({report.terminal_reason}):</strong> The run stopped before
                producing a verified configuration change or complete diagnosis.
              </li>
            ) : null}
            {(report.status === "clarification_required" || report.status === "candidate_ready_for_review") ? (
              <li>
                <strong>In-Progress Snapshot:</strong> The run is currently paused at <code>{report.status}</code> and
                has not reached a final outcome.
              </li>
            ) : null}
            {investigation.model_error ? (
              <li>
                <strong>Model Error Recorded:</strong> <code>{investigation.model_error}</code>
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
                <div className="trace-main">
                  <div className="trace-title">{describeTraceAction(entry.action)}</div>
                  <div className="meta-row small">
                    <span><code className="mono">{entry.action}</code></span>
                    <span>→ <code className="mono">{entry.outcome}</code></span>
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
