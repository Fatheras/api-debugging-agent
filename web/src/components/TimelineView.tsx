import { useEffect, useRef, useState } from "react";
import { ApiError, newRequestKey, submitClarificationAnswer } from "../api";
import { isCurrentRunMutation } from "../asyncGuards";
import {
  describeEventTopic,
  describeRunOutcome,
  describeTraceAction,
  formatCostUsd,
  isActiveRunStatus,
  isWaitingForHumanStatus,
} from "../format";
import type {
  AnswerPayload,
  ConflictNotice,
  ConsoleView,
  EventType,
  EvidenceResponse,
  RunStatusResponse,
  TraceEvent,
} from "../types";
import { DecisionSourceBadge } from "./DecisionSourceBadge";
import { EvidencePanel } from "./EvidencePanel";
import { InvestigationStepper } from "./InvestigationStepper";

interface TimelineViewProps {
  token: string;
  sessionEpoch: number;
  runEpoch: number;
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
  onAnswerAccepted: (originSessionEpoch: number, originRunEpoch: number) => Promise<void>;
  onAnswerConflict: (
    code: string,
    submittedQuestionId: string,
    originSessionEpoch: number,
    originRunEpoch: number,
  ) => Promise<void>;
  onDismissConflict: () => void;
  onUnauthorized: (originSessionEpoch: number, originRunEpoch?: number) => void;
  onNavigate: (view: ConsoleView) => void;
}

export function TimelineView({
  token,
  sessionEpoch,
  runEpoch,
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
  const [retryableAnswer, setRetryableAnswer] = useState<{ key: string; payload: AnswerPayload } | null>(null);

  const answerKeysRef = useRef<Map<string, string>>(new Map());
  const inFlightRef = useRef(false);
  const mountedRef = useRef(true);

  const activeQuestionId = run?.clarification?.question_id ?? null;
  const currentCtxRef = useRef({
    hasToken: Boolean(token),
    ctx: { sessionEpoch, runEpoch, runRef, targetId: activeQuestionId },
  });
  currentCtxRef.current = {
    hasToken: Boolean(token),
    ctx: { sessionEpoch, runEpoch, runRef, targetId: activeQuestionId },
  };

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  useEffect(() => {
    setSelectedEvent("");
    setAnswerError(null);
    setAnswerFeedback(null);
    setRetryableAnswer(null);
    inFlightRef.current = false;
    setSubmittingAnswer(false);
  }, [runRef, runEpoch, activeQuestionId]);

  const sendAnswer = async (payload: AnswerPayload, forcedKey?: string) => {
    if (inFlightRef.current) {
      return;
    }
    const signature = `${runRef}:${payload.question_id}:${payload.event}`;
    let key = forcedKey ?? answerKeysRef.current.get(signature);
    if (!key) {
      key = newRequestKey("answer");
      answerKeysRef.current.set(signature, key);
    }

    const originCtx = {
      sessionEpoch,
      runEpoch,
      runRef,
      targetId: payload.question_id,
    };
    const isStillValid = () =>
      mountedRef.current &&
      isCurrentRunMutation(originCtx, currentCtxRef.current.ctx, currentCtxRef.current.hasToken);

    inFlightRef.current = true;
    setLastAnswerKey(key);
    setSubmittingAnswer(true);
    setAnswerError(null);
    setAnswerFeedback(null);
    setRetryableAnswer(null);

    try {
      const response = await submitClarificationAnswer(token, runRef, payload, key);
      if (!isStillValid()) {
        return;
      }
      setAnswerFeedback(
        response.reused
          ? `Clarification already recorded (request key reused; job ${response.job_id}).`
          : `Clarification submitted and queued for worker (job ${response.job_id}).`,
      );
      await onAnswerAccepted(originCtx.sessionEpoch, originCtx.runEpoch);
    } catch (err) {
      if (!isStillValid()) {
        return;
      }
      if (err instanceof ApiError) {
        if (err.status === 401) {
          onUnauthorized(originCtx.sessionEpoch, originCtx.runEpoch);
          setAnswerError("HTTP 401 NOT_AUTHORIZED — verify your operator bearer credential.");
        } else if (err.status === 403) {
          setAnswerError(`HTTP 403 (${err.detail}) — this operator scope cannot answer this clarification.`);
        } else if (err.status === 409) {
          await onAnswerConflict(err.detail, payload.question_id, originCtx.sessionEpoch, originCtx.runEpoch);
        } else if (err.status >= 500) {
          setRetryableAnswer({ key, payload });
          setAnswerError(`HTTP ${err.status} (${err.detail}) — retry will reuse key ${key}.`);
        } else {
          setAnswerError(`HTTP ${err.status} (${err.detail}) — check the selected event before retrying.`);
        }
      } else {
        setRetryableAnswer({ key, payload });
        setAnswerError(`Network error — retry will reuse key ${key} and the same selection.`);
      }
    } finally {
      if (isStillValid()) {
        inFlightRef.current = false;
        setSubmittingAnswer(false);
      }
    }
  };

  const handleSubmitClarification = async (event: React.FormEvent) => {
    event.preventDefault();
    if (!run?.clarification || !selectedEvent) {
      return;
    }
    await sendAnswer({ question_id: run.clarification.question_id, event: selectedEvent });
  };

  if (!run && loading) {
    return (
      <section className="card">
        <p className="muted">
          Loading investigation <code className="mono wrap-anywhere">{runRef}</code>…
        </p>
      </section>
    );
  }

  if (!run && error) {
    return (
      <section className="card">
        <div className="alert alert-danger" role="alert">
          {error}
        </div>
        <button type="button" className="btn btn-secondary" onClick={() => void onRefresh()}>
          Retry load
        </button>
      </section>
    );
  }

  if (!run) {
    return null;
  }

  const outcomeInfo = describeRunOutcome(run);
  const choices = (
    run.clarification?.allowed_choices.length
      ? run.clarification.allowed_choices
      : ["customer.created", "customer.updated"]
  ).filter((c): c is EventType => c === "customer.created" || c === "customer.updated");

  const pollingLabel = isActiveRunStatus(run.status)
    ? "Polling status & trace every 0.9s"
    : isWaitingForHumanStatus(run.status)
      ? "Waiting for operator input (refreshing every 4s)"
      : "Terminal state (polling stopped)";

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
        <div className="alert alert-danger" role="alert">
          {error}
        </div>
      ) : null}

      <InvestigationStepper run={run} events={events} />

      <section className="card">
        <div className="run-header">
          <div className="min-w-0">
            <div className="title-row">
              <h2>2. Investigation Timeline</h2>
              <span className={`pill pill-${outcomeInfo.tone}`} data-testid="run-status-badge">
                <span aria-hidden="true">{outcomeInfo.symbol}</span> {outcomeInfo.label}
              </span>
              <code className="mono muted small">{run.status}</code>
            </div>
            <div className="meta-row small">
              <span>
                Run: <code className="mono wrap-anywhere">{run.run_ref}</code>
              </span>
              <span>
                Integration: <code className="mono">{run.integration_ref}</code>
              </span>
              {run.terminal_reason ? (
                <span>
                  Reason: <code className="mono">{run.terminal_reason}</code>
                </span>
              ) : null}
            </div>
          </div>

          <div className="header-actions">
            <span className="muted small">{pollingLabel}</span>
            <button
              type="button"
              className="btn btn-secondary btn-sm"
              onClick={() => void onRefresh()}
              disabled={loading}
            >
              {loading ? "Refreshing…" : "Refresh"}
            </button>
          </div>
        </div>

        <DecisionSourceBadge run={run} exportSummary={run.export} />

        {run.symptom ? (
          <div className="symptom-strip">
            <span className="symptom-kicker">Customer-visible symptom</span>
            <p className="symptom-text">{run.symptom}</p>
          </div>
        ) : null}

        {run.summary &&
        !(
          run.status === "clarification_required" &&
          run.clarification &&
          run.summary.trim() === run.clarification.question.trim()
        ) ? (
          <p className="summary-text">{run.summary}</p>
        ) : null}

        {run.status === "recovery_required" ? (
          <div className="alert alert-danger" role="alert">
            <strong>! Worker recovery required.</strong> An earlier worker claim was interrupted or failed consistency
            checks. Confirm the old worker process exited, then run{" "}
            <code className="wrap-anywhere">
              api_debugger.cli runs recover --run-ref {run.run_ref} --claim-id &lt;CLAIM_ID&gt; --confirm-stopped
            </code>
            .
          </div>
        ) : null}

        {run.status === "candidate_ready_for_review" && run.proposal ? (
          <div className="callout callout-warning">
            <div>
              <strong>◆ Candidate ready for operator review</strong>
              <p className="muted small">
                Proposal <code className="mono">{run.proposal.proposal_ref}</code> (rev{" "}
                {run.proposal.proposal_revision}) passed isolated candidate and regression checks. Changes have{" "}
                <strong>not</strong> been applied to the saved configuration yet.
              </p>
            </div>
            <button type="button" className="btn btn-primary" onClick={() => onNavigate("review")}>
              Review Proposed Change →
            </button>
          </div>
        ) : null}

        {(run.status === "queued" || run.status === "running") &&
        run.proposal?.approval?.decision === "rejected" ? (
          <div className="callout callout-neutral">
            <div>
              <strong>⊘ Finalizing rejected decision</strong>
              <p className="muted small">
                The worker is finalizing the rejection. No configuration change will be applied and no post-apply
                verification will run.
              </p>
            </div>
          </div>
        ) : null}

        {run.status === "applying" ? (
          <div className="callout callout-info">
            <div>
              <strong>● Applying approved change and verifying saved behavior</strong>
              <p className="muted small">
                The worker is executing the approved operation and running independent saved-config and regression
                checks. Do not treat this as resolved until verification finishes.
              </p>
            </div>
          </div>
        ) : null}

        {(run.status === "resolved_verified" ||
          run.status === "diagnosed" ||
          run.status === "partial" ||
          run.status === "unresolved") ? (
          <div className={`callout callout-${outcomeInfo.tone === "success" ? "success" : outcomeInfo.tone === "danger" ? "danger" : "neutral"}`}>
            <div>
              <strong>
                <span aria-hidden="true">{outcomeInfo.symbol}</span> {outcomeInfo.label}
              </strong>
              <p className="muted small">
                Open View 4 to review the full report, recorded evidence, limitations, and exports.
              </p>
            </div>
            <button type="button" className="btn btn-primary" onClick={() => onNavigate("report")}>
              Open Report &amp; Export →
            </button>
          </div>
        ) : null}

        {run.status === "clarification_required" && run.clarification ? (
          <form className="clarification-box" onSubmit={handleSubmitClarification}>
            <div className="clarification-head">
              <h3>? Clarification Required — Operator Intent Needed</h3>
              <span className="mono badge-subtle">
                question_id: <strong data-testid="clarification-question-id">{run.clarification.question_id}</strong>
              </span>
            </div>
            <p className="clarification-question">{run.clarification.question}</p>
            <p className="muted small">
              Missing fact: {run.clarification.missing_fact}. More than one customer event topic is valid in the API
              contract, so the operator supplies which business event the sync must deliver rather than letting the
              agent guess.
            </p>

            <fieldset className="choice-group">
              <legend className="field-label">Select intended customer event topic</legend>
              {choices.map((choice) => {
                const desc = describeEventTopic(choice);
                return (
                  <label
                    key={choice}
                    className={`choice-option choice-card ${selectedEvent === choice ? "choice-selected" : ""}`}
                  >
                    <input
                      type="radio"
                      name="clarification-event"
                      value={choice}
                      checked={selectedEvent === choice}
                      onChange={() => setSelectedEvent(choice)}
                      disabled={submittingAnswer}
                    />
                    <span className="choice-body">
                      <span className="choice-title">
                        <code className="mono">{choice}</code> — {desc.title}
                      </span>
                      <span className="muted small">{desc.description}</span>
                    </span>
                  </label>
                );
              })}
            </fieldset>

            {answerError ? (
              <div className="alert alert-danger" role="alert">
                <div>{answerError}</div>
                {retryableAnswer ? (
                  <button
                    type="button"
                    className="btn btn-secondary btn-sm"
                    style={{ marginTop: "0.45rem" }}
                    disabled={submittingAnswer}
                    onClick={() => void sendAnswer(retryableAnswer.payload, retryableAnswer.key)}
                  >
                    Retry {retryableAnswer.payload.event} (same request key)
                  </button>
                ) : null}
              </div>
            ) : null}
            {answerFeedback ? (
              <div className="alert alert-info" role="status">
                {answerFeedback}
              </div>
            ) : null}

            <div className="form-actions">
              <button type="submit" className="btn btn-primary" disabled={!selectedEvent || submittingAnswer}>
                {submittingAnswer ? "Submitting answer…" : "Submit Clarification"}
              </button>
              {lastAnswerKey ? (
                <span className="muted mono small wrap-anywhere">Request key: {lastAnswerKey}</span>
              ) : null}
            </div>
          </form>
        ) : null}
      </section>

      <div className="view-grid">
        <section className="card">
          <div className="card-header">
            <h3>Recorded Action Trace</h3>
            <span className="muted mono small">cursor: {nextAfter}</span>
          </div>

          {events.length === 0 ? (
            <p className="muted small">
              {isActiveRunStatus(run.status)
                ? "Waiting for worker to publish the first checkpointed trace…"
                : "No action trace entries recorded."}
            </p>
          ) : (
            <ol className="trace-list">
              {events.map((entry) => (
                <li key={entry.sequence} className="trace-item">
                  <div className="trace-seq mono">#{entry.sequence}</div>
                  <div className="trace-main min-w-0">
                    <div className="trace-title">{describeTraceAction(entry.action)}</div>
                    <div className="meta-row small">
                      <span>
                        Action: <code className="mono">{entry.action}</code>
                      </span>
                      <span>
                        Outcome: <code className="mono">{entry.outcome}</code>
                      </span>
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
              <dd className="mono tabular">
                {run.usage.model_attempts} / {run.budget.max_model_turns}
              </dd>
              <span className="muted small">Logical decisions: {run.usage.logical_model_decisions}</span>
            </div>
            <div className="metric-box">
              <dt>MCP tool calls</dt>
              <dd className="mono tabular">
                {run.usage.mcp_attempts} / {run.budget.max_tool_calls}
              </dd>
              <span className="muted small">Logical invocations: {run.usage.logical_tool_invocations}</span>
            </div>
            <div className="metric-box">
              <dt>Trials / Trial HTTP</dt>
              <dd className="mono tabular">
                {run.usage.trial_attempts} / {run.budget.max_trials} ({run.usage.trial_http_attempts} HTTP)
              </dd>
              <span className="muted small">
                Lab HTTP cap: {run.usage.lab_http_attempts_reserved} / {run.budget.max_lab_http_requests}
              </span>
            </div>
            <div className="metric-box">
              <dt>Remaining active time</dt>
              <dd className="mono tabular">
                {run.remaining_active_seconds.toFixed(1)}s / {run.budget.max_active_seconds}s
              </dd>
              <span className="muted small">Excludes operator wait intervals</span>
            </div>
            <div className="metric-box">
              <dt>Tokens reserved / charged</dt>
              <dd className="mono tabular">
                {run.usage.tokens_reserved} / {run.usage.tokens_charged ?? "—"}
              </dd>
              <span className="muted small">Ceiling: {run.budget.max_run_tokens}</span>
            </div>
            <div className="metric-box">
              <dt>Est. cost reserved / charged</dt>
              <dd className="mono tabular">
                {formatCostUsd(run.usage.estimated_cost_reserved_usd)} /{" "}
                {formatCostUsd(run.usage.estimated_cost_charged_usd)}
              </dd>
              <span className="muted small">Ceiling: {formatCostUsd(run.budget.max_estimated_run_cost)}</span>
            </div>
          </dl>
        </section>
      </div>

      <section className="card">
        <h3>Authorized Evidence &amp; Artifacts</h3>
        <EvidencePanel
          artifacts={run.artifacts}
          evidenceCache={evidenceCache}
          loadingIds={evidenceLoading}
          errorIds={evidenceErrors}
          onLoadArtifact={onLoadArtifact}
          citedRefs={run.proposal?.evidence_refs}
        />
      </section>
    </div>
  );
}
