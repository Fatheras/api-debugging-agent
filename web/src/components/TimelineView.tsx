import { useEffect, useRef, useState } from "react";
import { ApiError, newRequestKey, submitClarificationAnswer } from "../api";
import {
  describeRunStatus,
  describeTraceAction,
  formatCostUsd,
  isActiveRunStatus,
  isWaitingForHumanStatus,
} from "../format";
import type {
  ConflictNotice,
  ConsoleView,
  EventType,
  EvidenceResponse,
  RunStatusResponse,
  TraceEvent,
} from "../types";
import { EvidencePanel } from "./EvidencePanel";

interface TimelineViewProps {
  token: string;
  runRef: string;
  run: RunStatusResponse | null;
  events: TraceEvent[];
  nextAfter: number;
  loading: boolean;
  error: string | null;
  conflictNotice: ConflictNotice | null;
  evidenceCache: Record<string, EvidenceResponse>;
  evidenceLoading: Record<string, boolean>;
  evidenceErrors: Record<string, string>;
  onRefresh: () => Promise<RunStatusResponse | null>;
  onLoadArtifact: (artifactId: string) => void;
  onAnswerAccepted: () => Promise<void>;
  onAnswerConflict: (code: string, submittedQuestionId: string) => Promise<void>;
  onDismissConflict: () => void;
  onUnauthorized: () => void;
  onNavigate: (view: ConsoleView) => void;
}

export function TimelineView({
  token,
  runRef,
  run,
  events,
  nextAfter,
  loading,
  error,
  conflictNotice,
  evidenceCache,
  evidenceLoading,
  evidenceErrors,
  onRefresh,
  onLoadArtifact,
  onAnswerAccepted,
  onAnswerConflict,
  onDismissConflict,
  onUnauthorized,
  onNavigate,
}: TimelineViewProps) {
  const [selectedEvent, setSelectedEvent] = useState<EventType | "">("");
  const [submittingAnswer, setSubmittingAnswer] = useState(false);
  const [answerError, setAnswerError] = useState<string | null>(null);
  const [answerFeedback, setAnswerFeedback] = useState<string | null>(null);
  const [lastAnswerKey, setLastAnswerKey] = useState<string | null>(null);

  const answerKeysRef = useRef<Map<string, string>>(new Map());

  const activeQuestionId = run?.clarification?.question_id ?? null;

  useEffect(() => {
    setSelectedEvent("");
    setAnswerError(null);
    setAnswerFeedback(null);
  }, [runRef, activeQuestionId]);

  const handleSubmitClarification = async (event: React.FormEvent) => {
    event.preventDefault();
    if (!run?.clarification || !selectedEvent) {
      return;
    }
    const questionId = run.clarification.question_id;
    const signature = `${runRef}:${questionId}:${selectedEvent}`;
    let key = answerKeysRef.current.get(signature);
    if (!key) {
      key = newRequestKey("answer");
      answerKeysRef.current.set(signature, key);
    }
    setLastAnswerKey(key);
    setSubmittingAnswer(true);
    setAnswerError(null);
    setAnswerFeedback(null);

    try {
      const response = await submitClarificationAnswer(
        token,
        runRef,
        { question_id: questionId, event: selectedEvent },
        key,
      );
      setAnswerFeedback(
        response.reused
          ? `Clarification already recorded (request key reused; job ${response.job_id}).`
          : `Clarification queued for worker (job ${response.job_id}).`,
      );
      await onAnswerAccepted();
    } catch (err) {
      if (err instanceof ApiError) {
        if (err.status === 401) {
          onUnauthorized();
          setAnswerError("HTTP 401 NOT_AUTHORIZED — verify your operator bearer credential.");
        } else if (err.status === 409) {
          await onAnswerConflict(err.detail, questionId);
        } else {
          setAnswerError(`HTTP ${err.status} (${err.detail}) — retrying will reuse key ${key}.`);
        }
      } else {
        setAnswerError(`Network error — retrying will reuse key ${key}.`);
      }
    } finally {
      setSubmittingAnswer(false);
    }
  };

  if (!run && loading) {
    return (
      <section className="card">
        <p className="muted">Loading investigation <code className="mono">{runRef}</code>…</p>
      </section>
    );
  }

  if (!run && error) {
    return (
      <section className="card">
        <div className="alert alert-danger" role="alert">{error}</div>
        <button type="button" className="btn btn-secondary" onClick={() => void onRefresh()}>
          Retry load
        </button>
      </section>
    );
  }

  if (!run) {
    return null;
  }

  const statusInfo = describeRunStatus(run.status);
  const choices = (run.clarification?.allowed_choices.length
    ? run.clarification.allowed_choices
    : ["customer.created", "customer.updated"]
  ).filter((c): c is EventType => c === "customer.created" || c === "customer.updated");

  const pollingLabel = isActiveRunStatus(run.status)
    ? "Polling status & events every 0.9s"
    : isWaitingForHumanStatus(run.status)
      ? "Paused on operator input (background refresh every 4s)"
      : "Run reached terminal state (polling stopped)";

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

      {error ? (
        <div className="alert alert-danger" role="alert">{error}</div>
      ) : null}

      <section className="card">
        <div className="run-header">
          <div>
            <div className="title-row">
              <h2>2. Investigation Timeline</h2>
              <span className={`pill pill-${statusInfo.tone}`} data-testid="run-status-badge">
                {statusInfo.label}
              </span>
              <code className="mono muted">{run.status}</code>
            </div>
            <div className="meta-row">
              <span>Run: <code className="mono">{run.run_ref}</code></span>
              <span>Integration: <code className="mono">{run.integration_ref}</code></span>
              {run.terminal_reason ? (
                <span>Reason: <code className="mono">{run.terminal_reason}</code></span>
              ) : null}
            </div>
          </div>

          <div className="header-actions">
            <span className="muted small">{pollingLabel}</span>
            <button type="button" className="btn btn-secondary btn-sm" onClick={() => void onRefresh()} disabled={loading}>
              {loading ? "Refreshing…" : "Refresh"}
            </button>
          </div>
        </div>

        {run.summary ? <p className="summary-text">{run.summary}</p> : null}

        {run.status === "recovery_required" ? (
          <div className="alert alert-danger" role="alert">
            <strong>Worker recovery required.</strong> An earlier worker claim was interrupted without a clean stop.
            Confirm the worker process exited, then run{" "}
            <code>api_debugger.cli runs recover --run-ref {run.run_ref} --claim-id &lt;CLAIM_ID&gt; --confirm-stopped</code>.
          </div>
        ) : null}

        {run.status === "candidate_ready_for_review" && run.proposal ? (
          <div className="callout callout-warning">
            <div>
              <strong>Candidate ready for operator review</strong>
              <p className="muted small">
                Proposal <code>{run.proposal.proposal_ref}</code> (revision {run.proposal.proposal_revision}) passed
                isolated candidate and regression checks.
              </p>
            </div>
            <button type="button" className="btn btn-primary" onClick={() => onNavigate("review")}>
              Review Proposed Change →
            </button>
          </div>
        ) : null}

        {(run.status === "resolved_verified" ||
          run.status === "diagnosed" ||
          run.status === "partial" ||
          run.status === "unresolved") ? (
          <div className="callout callout-success">
            <div>
              <strong>Investigation {statusInfo.label.toLowerCase()}</strong>
              <p className="muted small">Open View 4 to inspect the full report, evidence, limitations, and exports.</p>
            </div>
            <button type="button" className="btn btn-primary" onClick={() => onNavigate("report")}>
              Open Report &amp; Export →
            </button>
          </div>
        ) : null}

        {run.status === "clarification_required" && run.clarification ? (
          <form className="clarification-box" onSubmit={handleSubmitClarification}>
            <div className="clarification-head">
              <h3>Clarification Required</h3>
              <span className="mono badge-subtle">
                question_id: <strong data-testid="clarification-question-id">{run.clarification.question_id}</strong>
              </span>
            </div>
            <p className="clarification-question">{run.clarification.question}</p>
            <p className="muted small">Missing fact: {run.clarification.missing_fact}</p>

            <fieldset className="choice-group">
              <legend className="field-label">Select intended customer event topic</legend>
              {choices.map((choice) => (
                <label key={choice} className={`choice-option ${selectedEvent === choice ? "choice-selected" : ""}`}>
                  <input
                    type="radio"
                    name="clarification-event"
                    value={choice}
                    checked={selectedEvent === choice}
                    onChange={() => setSelectedEvent(choice)}
                    disabled={submittingAnswer}
                  />
                  <code className="mono">{choice}</code>
                </label>
              ))}
            </fieldset>

            {answerError ? (
              <div className="alert alert-danger" role="alert">
                {answerError}
              </div>
            ) : null}
            {answerFeedback ? (
              <div className="alert alert-info" role="status">
                {answerFeedback}
              </div>
            ) : null}

            <div className="form-actions">
              <button
                type="submit"
                className="btn btn-primary"
                disabled={!selectedEvent || submittingAnswer}
              >
                {submittingAnswer ? "Submitting answer…" : "Submit Clarification"}
              </button>
              {lastAnswerKey ? (
                <span className="muted mono small">Request key: {lastAnswerKey}</span>
              ) : null}
            </div>
          </form>
        ) : null}
      </section>

      <div className="view-grid">
        <section className="card">
          <div className="card-header">
            <h3>Recorded Progress</h3>
            <span className="muted mono small">next_after: {nextAfter}</span>
          </div>

          {events.length === 0 ? (
            <p className="muted">
              {isActiveRunStatus(run.status)
                ? "Waiting for worker to publish the first checkpointed trace…"
                : "No action trace entries recorded."}
            </p>
          ) : (
            <ol className="trace-list">
              {events.map((entry) => (
                <li key={entry.sequence} className="trace-item">
                  <div className="trace-seq mono">#{entry.sequence}</div>
                  <div className="trace-main">
                    <div className="trace-title">{describeTraceAction(entry.action)}</div>
                    <div className="meta-row small">
                      <span>Action: <code className="mono">{entry.action}</code></span>
                      <span>Outcome: <code className="mono">{entry.outcome}</code></span>
                      {entry.selected_by_model_attempt ? (
                        <span>Model attempt #{entry.selected_by_model_attempt}</span>
                      ) : null}
                    </div>
                  </div>
                </li>
              ))}
            </ol>
          )}
        </section>

        <section className="card">
          <h3>Resource Usage &amp; Budgets</h3>
          <dl className="metrics-grid">
            <div className="metric-box">
              <dt>Model attempts</dt>
              <dd className="mono">
                {run.usage.model_attempts} / {run.budget.max_model_turns}
              </dd>
              <span className="muted small">Logical decisions: {run.usage.logical_model_decisions}</span>
            </div>
            <div className="metric-box">
              <dt>MCP tool calls</dt>
              <dd className="mono">
                {run.usage.mcp_attempts} / {run.budget.max_tool_calls}
              </dd>
              <span className="muted small">Logical invocations: {run.usage.logical_tool_invocations}</span>
            </div>
            <div className="metric-box">
              <dt>Trials / Trial HTTP</dt>
              <dd className="mono">
                {run.usage.trial_attempts} / {run.budget.max_trials} ({run.usage.trial_http_attempts} HTTP)
              </dd>
              <span className="muted small">
                Lab HTTP cap: {run.usage.lab_http_attempts_reserved} / {run.budget.max_lab_http_requests}
              </span>
            </div>
            <div className="metric-box">
              <dt>Remaining active time</dt>
              <dd className="mono">
                {run.remaining_active_seconds.toFixed(1)}s / {run.budget.max_active_seconds}s
              </dd>
              <span className="muted small">Excludes operator wait intervals</span>
            </div>
            <div className="metric-box">
              <dt>Tokens reserved / charged</dt>
              <dd className="mono">
                {run.usage.tokens_reserved} / {run.usage.tokens_charged ?? "—"}
              </dd>
              <span className="muted small">Ceiling: {run.budget.max_run_tokens}</span>
            </div>
            <div className="metric-box">
              <dt>Est. cost reserved / charged</dt>
              <dd className="mono">
                {formatCostUsd(run.usage.estimated_cost_reserved_usd)} /{" "}
                {formatCostUsd(run.usage.estimated_cost_charged_usd)}
              </dd>
              <span className="muted small">Ceiling: {formatCostUsd(run.budget.max_estimated_run_cost)}</span>
            </div>
          </dl>
        </section>
      </div>

      <section className="card">
        <h3>Evidence &amp; Artifacts</h3>
        <EvidencePanel
          artifacts={run.artifacts}
          evidenceCache={evidenceCache}
          loadingIds={evidenceLoading}
          errorIds={evidenceErrors}
          onLoadArtifact={onLoadArtifact}
        />
      </section>
    </div>
  );
}
