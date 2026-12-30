import type {
  AppliedChange,
  ConflictNotice,
  OperationSequences,
  RunChecks,
  RunStatus,
  RunStatusResponse,
  TraceEvent,
} from "./types";

export type StatusTone = "neutral" | "active" | "warning" | "success" | "danger";

export interface StatusDisplay {
  label: string;
  symbol: string;
  tone: StatusTone;
}

const STATUS_DISPLAY: Record<RunStatus, StatusDisplay> = {
  queued: { label: "Queued", symbol: "◷", tone: "active" },
  running: { label: "Investigating", symbol: "●", tone: "active" },
  clarification_required: { label: "Clarification required", symbol: "?", tone: "warning" },
  candidate_ready_for_review: { label: "Candidate ready for review", symbol: "◆", tone: "warning" },
  applying: { label: "Applying and verifying", symbol: "●", tone: "active" },
  resolved_verified: { label: "Verified resolution", symbol: "✓", tone: "success" },
  diagnosed: { label: "Diagnosed (no change applied)", symbol: "ℹ", tone: "neutral" },
  partial: { label: "Partial report", symbol: "!", tone: "warning" },
  unresolved: { label: "Unresolved", symbol: "✗", tone: "danger" },
  recovery_required: { label: "Recovery required", symbol: "!", tone: "danger" },
};

export function describeRunStatus(status: RunStatus): StatusDisplay {
  return STATUS_DISPLAY[status];
}

export function describeRunOutcome(run: Pick<RunStatusResponse, "status" | "proposal">): StatusDisplay {
  if (run.status === "diagnosed" && run.proposal?.approval?.decision === "rejected") {
    return { label: "Rejected — config unchanged", symbol: "⊘", tone: "neutral" };
  }
  return describeRunStatus(run.status);
}

export function isActiveRunStatus(status: RunStatus): boolean {
  return status === "queued" || status === "running" || status === "applying";
}

export function isWaitingForHumanStatus(status: RunStatus): boolean {
  return status === "clarification_required" || status === "candidate_ready_for_review";
}

export interface DecisionSourceDisplay {
  kind: "queued_pending" | "stub" | "live" | "unavailable" | "unrecognized";
  label: string;
  badgeText: string;
  tone: StatusTone;
  symbol: string;
  backendValue: string | null;
  modelId: string | null;
  modelWarning: string | null;
  detail: string;
  executionNote: string | null;
}

const NON_LIVE_MODEL_IDS = new Set(["scripted-gemini", "deterministic", "blind"]);

export function describeDecisionSource(
  run: Pick<RunStatusResponse, "status" | "agent_backend" | "model_id"> | null,
): DecisionSourceDisplay {
  const rawBackend = run?.agent_backend;
  const backend = typeof rawBackend === "string" ? rawBackend.trim() : null;
  const rawModel = run?.model_id;
  const cleanedModel = typeof rawModel === "string" && rawModel.trim() ? rawModel.trim() : null;

  if (!run || !backend) {
    if (run?.status === "queued") {
      return {
        kind: "queued_pending",
        label: "Pending worker selection",
        badgeText: "Queued · backend not selected",
        tone: "neutral",
        symbol: "◷",
        backendValue: null,
        modelId: null,
        modelWarning: null,
        detail: "No worker has claimed this run yet. The claiming worker pins stub or live.",
        executionNote: "Investigation decisions have not started yet.",
      };
    }
    return {
      kind: "unavailable",
      label: "Backend attribution unavailable",
      badgeText: "Decision source: unavailable",
      tone: "warning",
      symbol: "!",
      backendValue: null,
      modelId: null,
      modelWarning: null,
      detail: "Persisted backend attribution is missing or unavailable for this record.",
      executionNote: null,
    };
  }

  if (backend === "stub") {
    const modelMatches = cleanedModel === "scripted-gemini";
    return {
      kind: "stub",
      label: "Scripted local stub",
      badgeText: "Decision source: scripted local stub",
      tone: "neutral",
      symbol: "⚙",
      backendValue: "stub",
      modelId: modelMatches ? cleanedModel : null,
      modelWarning:
        cleanedModel && !modelMatches ? `Recorded model metadata (${cleanedModel}) does not match stub.` : null,
      detail: "Scripted model decisions for repeatable local demonstrations (no billable inference).",
      executionNote: "Local lab HTTP requests, PostgreSQL state, and any recorded trials or post-apply checks execute locally.",
    };
  }

  if (backend === "live") {
    const validLiveModel = cleanedModel !== null && !NON_LIVE_MODEL_IDS.has(cleanedModel);
    return {
      kind: "live",
      label: "Live Vertex AI",
      badgeText: "Decision source: live Vertex AI",
      tone: "active",
      symbol: "●",
      backendValue: "live",
      modelId: validLiveModel ? cleanedModel : null,
      modelWarning: !cleanedModel
        ? "Model identifier is unavailable in persisted run metadata."
        : !validLiveModel
          ? `Recorded model metadata (${cleanedModel}) is inconsistent with the live backend.`
          : null,
      detail: "Live model decisions via Vertex AI using the worker's pinned configuration.",
      executionNote: "Lab HTTP requests, PostgreSQL state, and any recorded trials or post-apply checks use the configured lab.",
    };
  }

  return {
    kind: "unrecognized",
    label: `Unrecognized backend (${backend})`,
    badgeText: `Decision source: ${backend}`,
    tone: "warning",
    symbol: "!",
    backendValue: backend,
    modelId: null,
    modelWarning: "Persisted backend value is not recognized as stub or live.",
    detail: "This console does not assume whether an unrecognized backend is scripted or live.",
    executionNote: null,
  };
}

export interface EventTopicDescription {
  title: string;
  description: string;
}

export function describeEventTopic(topic: string): EventTopicDescription {
  if (topic === "customer.created") {
    return {
      title: "New customer created",
      description: "Delivers full records when new customer records are added.",
    };
  }
  if (topic === "customer.updated") {
    return {
      title: "Existing customer updated",
      description: "Delivers replacement records when existing customer records change.",
    };
  }
  return {
    title: topic,
    description: "Valid topic returned by the investigation clarification prompt.",
  };
}

export type StageStepState = "done" | "current" | "upcoming" | "skipped" | "halted";

export interface StageStep {
  id:
    | "queued"
    | "investigating"
    | "clarification"
    | "review"
    | "applying"
    | "verified";
  label: string;
  state: StageStepState;
  note?: string;
}

export interface StageProgression {
  steps: StageStep[];
  exceptionBanner: {
    tone: StatusTone;
    symbol: string;
    title: string;
    detail: string;
  } | null;
}

export function describeStageProgress(
  run: Pick<RunStatusResponse, "status" | "terminal_reason" | "proposal">,
  events: TraceEvent[] = [],
  actionTrace: Array<{ action: string }> = [],
): StageProgression {
  const status = run.status;
  const hasClarificationAction =
    status === "clarification_required" ||
    events.some((e) => e.action === "ask_user") ||
    actionTrace.some((e) => e.action === "ask_user");
  const hasProposal = run.proposal !== null;
  const approvalDecision = run.proposal?.approval?.decision ?? null;
  const hasApproval = approvalDecision !== null;
  const rejected = approvalDecision === "rejected";
  const hasOperation = run.proposal?.latest_operation !== null && run.proposal?.latest_operation !== undefined;
  const opStatus = run.proposal?.latest_operation?.status ?? null;
  const verif = run.proposal?.verification ?? null;

  const steps: StageStep[] = [
    { id: "queued", label: "Queued", state: "upcoming" },
    { id: "investigating", label: "Investigating", state: "upcoming" },
    { id: "clarification", label: "Clarification required", state: "upcoming" },
    { id: "review", label: "Candidate ready for review", state: "upcoming" },
    { id: "applying", label: "Applying and verifying", state: "upcoming" },
    { id: "verified", label: "Verified resolution", state: "upcoming" },
  ];

  const set = (id: StageStep["id"], state: StageStepState, note?: string) => {
    const item = steps.find((step) => step.id === id);
    if (item) {
      item.state = state;
      item.note = note;
    }
  };

  const markPriorCompleted = () => {
    set("queued", "done");
    set("investigating", "done");
    set(
      "clarification",
      hasClarificationAction ? "done" : "skipped",
      hasClarificationAction ? "Answered" : "Not needed",
    );
  };

  let exceptionBanner: StageProgression["exceptionBanner"] = null;

  switch (status) {
    case "queued":
      if (rejected) {
        markPriorCompleted();
        set("review", "current", "Rejection queued");
        set("applying", "skipped", "Not applicable");
        set("verified", "skipped", "Not applicable");
      } else if (approvalDecision === "approved") {
        markPriorCompleted();
        set("review", "done", "Approved");
        set("applying", "current", "Queued for worker");
      } else if (hasClarificationAction) {
        set("queued", "done");
        set("clarification", "done", "Answered");
        set("investigating", "current", "Resume queued");
      } else {
        set("queued", "current", "Waiting for worker");
      }
      break;
    case "running":
      if (rejected) {
        markPriorCompleted();
        set("review", "current", "Finalizing rejection");
        set("applying", "skipped", "Not applicable");
        set("verified", "skipped", "Not applicable");
      } else if (approvalDecision === "approved") {
        markPriorCompleted();
        set("review", "done", "Approved");
        set(
          "applying",
          "current",
          opStatus === "applied_pending_verification" ? "Verifying saved config" : "Applying change",
        );
      } else if (hasClarificationAction) {
        set("queued", "done");
        set("clarification", "done", "Answered");
        set("investigating", "current", "Resumed after reply");
      } else {
        set("queued", "done");
        set("investigating", "current");
      }
      break;
    case "clarification_required":
      set("queued", "done");
      set("investigating", "done");
      set("clarification", "current", "Operator input needed");
      break;
    case "candidate_ready_for_review":
      markPriorCompleted();
      set(
        "review",
        "current",
        run.proposal?.status === "stale" ? "Stale — baseline changed" : "Awaiting decision",
      );
      break;
    case "applying":
      markPriorCompleted();
      set("review", "done", "Approved");
      set(
        "applying",
        "current",
        opStatus === "applied_pending_verification" ? "Verifying saved config" : "Applying and verifying",
      );
      break;
    case "resolved_verified":
      markPriorCompleted();
      set("review", "done", "Approved");
      set("applying", "done", "Applied & verified");
      set("verified", "done");
      break;
    case "diagnosed":
      markPriorCompleted();
      if (rejected) {
        set("review", "halted", "Rejected");
      } else if (hasProposal) {
        set("review", "halted", "Not applied");
      } else {
        set("review", "skipped", "No change proposed");
      }
      set("applying", "skipped", "Not run");
      set("verified", "skipped", "Not applicable");
      exceptionBanner = {
        tone: "neutral",
        symbol: rejected ? "⊘" : "ℹ",
        title: rejected
          ? "Proposal rejected — saved configuration unchanged"
          : "Diagnosed — no configuration change applied",
        detail: rejected
          ? "The recorded diagnosis and evidence remain available; no configuration change was applied and no post-apply verification ran."
          : "Investigation finished with a diagnosis; no configuration change was applied and no post-apply verification ran.",
      };
      break;
    case "partial":
      set("queued", "done");
      set("investigating", "halted", run.terminal_reason || "Stopped early");
      if (hasClarificationAction) {
        set("clarification", "done", "Answered");
      }
      set("review", "skipped", "Not reached");
      set("applying", "skipped", "Not run");
      set("verified", "skipped", "Not applicable");
      exceptionBanner = {
        tone: "warning",
        symbol: "!",
        title: `Partial report (${run.terminal_reason || "incomplete"})`,
        detail:
          "Investigation stopped before producing a candidate ready for review. No change was applied and no post-apply verification ran.",
      };
      break;
    case "unresolved": {
      markPriorCompleted();
      if (hasProposal) {
        set("review", "done", hasApproval ? "Approved" : undefined);
      } else {
        set("review", "skipped", "Not reached");
      }
      const applyingNote =
        opStatus === "apply_rejected"
          ? "Apply rejected"
          : verif?.passed === false
            ? "Verification failed"
            : opStatus ?? (run.terminal_reason || "Failed");
      set("applying", "halted", applyingNote);
      set("verified", "skipped", "Not verified");
      const restore = verif?.restore_outcome;
      const errCode = run.proposal?.latest_operation?.error_code;
      const detail =
        restore === "restored"
          ? "Post-apply verification failed; the prior configuration was restored as a new revision."
          : restore === "needs_operator_attention"
            ? "Saved configuration changed before verification or restore completed; operator reconciliation is required."
            : opStatus === "apply_rejected" && errCode
              ? `Application was rejected (${errCode}); no configuration change was applied and no post-apply verification ran.`
              : errCode
                ? `Operation did not reach verified resolution (${errCode}).`
                : hasOperation
                  ? "The operation did not reach verified resolution."
                  : "No verified change was recorded for this run.";
      exceptionBanner = {
        tone: "danger",
        symbol: "✗",
        title: `Unresolved (${run.terminal_reason || "not_verified"})`,
        detail,
      };
      break;
    }
    case "recovery_required":
      set("queued", "done");
      if (hasClarificationAction) {
        set("clarification", "done", "Answered");
      }
      if (rejected) {
        set("investigating", "done");
        set("review", "halted", "Claim parked");
        set("applying", "skipped", "Not applicable");
        set("verified", "skipped", "Not applicable");
      } else if (approvalDecision === "approved") {
        set("investigating", "done");
        set("review", "done", "Approved");
        set("applying", "halted", "Claim parked");
        set("verified", "skipped", "Pending recovery");
      } else {
        set("investigating", "halted", "Claim parked");
        set("review", "skipped", "Paused");
        set("applying", "skipped", "Not run");
        set("verified", "skipped", "Not reached");
      }
      exceptionBanner = {
        tone: "danger",
        symbol: "!",
        title: "Recovery required",
        detail:
          "A worker claim stopped or failed consistency checks and is parked. Confirm the old worker process exited before running operator recovery.",
      };
      break;
  }

  return { steps, exceptionBanner };
}

export interface ProposalDecisionEligibility {
  canApprove: boolean;
  canReject: boolean;
  approveDisabledReason: string | null;
}

export function getProposalDecisionEligibility(
  run: Pick<RunStatusResponse, "status" | "proposal"> | null,
  submitting: boolean,
): ProposalDecisionEligibility {
  const proposal = run?.proposal ?? null;
  if (!run || !proposal) {
    return { canApprove: false, canReject: false, approveDisabledReason: "No proposal is available." };
  }
  if (submitting) {
    return { canApprove: false, canReject: false, approveDisabledReason: "A decision request is in flight." };
  }
  if (proposal.approval !== null) {
    return { canApprove: false, canReject: false, approveDisabledReason: "A decision has already been recorded." };
  }
  if (run.status !== "candidate_ready_for_review") {
    return {
      canApprove: false,
      canReject: false,
      approveDisabledReason: `Run status is ${run.status}, not candidate_ready_for_review.`,
    };
  }
  const canReject = proposal.status === "pending_review" || proposal.status === "stale";
  const isStale = proposal.status === "stale" || !proposal.baseline_matches_current;
  if (isStale) {
    return {
      canApprove: false,
      canReject,
      approveDisabledReason:
        "The saved configuration changed since this proposal was generated. Approval is disabled; reject this stale proposal and start a new investigation.",
    };
  }
  if (proposal.status !== "pending_review") {
    return {
      canApprove: false,
      canReject,
      approveDisabledReason: `Proposal status is ${proposal.status}.`,
    };
  }
  return { canApprove: true, canReject: true, approveDisabledReason: null };
}

export type TrialCheckRole =
  | "baseline"
  | "repeat_baseline"
  | "candidate"
  | "healthy_regression"
  | "saved";

export interface TrialLegStatus {
  badgeLabel: string;
  badgeTone: "success" | "warning" | "danger" | "neutral";
  symbol: string;
  caption: string;
}

export function describeTrialLegStatus(
  role: TrialCheckRole,
  checks: RunChecks | null | undefined,
  fallbackPassed?: boolean | null,
  reproduced?: boolean | null,
): TrialLegStatus {
  const passed = checksPassed(checks) ?? fallbackPassed ?? null;
  if (passed === null) {
    return {
      badgeLabel: "Not recorded",
      badgeTone: "neutral",
      symbol: "–",
      caption:
        role === "repeat_baseline"
          ? "Repeated baseline check was not recorded for this trial."
          : "No check record available for this leg.",
    };
  }
  if (role === "baseline") {
    if (!passed) {
      return {
        badgeLabel: "Reproduced failure",
        badgeTone: "warning",
        symbol: "↺",
        caption: "Expected failure confirmed against the unchanged saved config.",
      };
    }
    return {
      badgeLabel: "Did not reproduce",
      badgeTone: "danger",
      symbol: "!",
      caption: "Saved config passed here, so it did not reproduce the reported failure.",
    };
  }
  if (role === "repeat_baseline") {
    if (!passed) {
      if (reproduced === true) {
        return {
          badgeLabel: "Failure reproduced again",
          badgeTone: "warning",
          symbol: "↺",
          caption: "Repeat baseline failed and matched the original baseline failure.",
        };
      }
      if (reproduced === false) {
        return {
          badgeLabel: "Failed (mismatch)",
          badgeTone: "danger",
          symbol: "!",
          caption: "Repeat baseline failed, but did not match the original baseline result.",
        };
      }
      return {
        badgeLabel: "Failed (unconfirmed)",
        badgeTone: "neutral",
        symbol: "?",
        caption: "Repeat baseline failed; reproduction match flag is unavailable.",
      };
    }
    return {
      badgeLabel: "Did not reproduce",
      badgeTone: "danger",
      symbol: "!",
      caption: "Repeat baseline passed unexpectedly; failure was not reproduced.",
    };
  }
  if (passed) {
    return {
      badgeLabel: "Passed",
      badgeTone: "success",
      symbol: "✓",
      caption:
        role === "candidate"
          ? "Proposed diff satisfied the failing fixture checks."
          : role === "healthy_regression"
            ? "Proposed diff kept healthy 1-page behavior intact."
            : "Saved configuration check passed.",
    };
  }
  return {
    badgeLabel: "Failed",
    badgeTone: "danger",
    symbol: "✗",
    caption:
      role === "candidate"
        ? "Proposed diff failed the fixture checks."
        : role === "healthy_regression"
          ? "Proposed diff regressed healthy 1-page behavior."
          : "Saved configuration check failed.",
  };
}

export function describeReportExecutionFacts(
  status: RunStatus,
  proposal: RunStatusResponse["proposal"],
  trialCount: number,
): {
  applyLine: string;
  trialLine: string;
} {
  const op = proposal?.latest_operation ?? null;
  const verif = proposal?.verification ?? null;

  const trialLine =
    trialCount > 0
      ? `Isolated trial evidence recorded (${trialCount} trial${trialCount === 1 ? "" : "s"}) against fresh synthetic fixtures prior to operator decision.`
      : "No isolated candidate trial was recorded for this run.";

  let applyLine: string;
  if (verif) {
    if (verif.passed) {
      applyLine = `Post-apply verification passed (${verif.http_attempts} HTTP requests) against the saved lab configuration.`;
    } else if (verif.restore_outcome === "restored") {
      applyLine = `Post-apply verification failed (${verif.checks.failure_reason ?? "unspecified"}; ${verif.http_attempts} HTTP requests); the previous configuration was restored as a new revision.`;
    } else if (verif.restore_outcome === "needs_operator_attention") {
      applyLine = `Post-apply verification failed (${verif.checks.failure_reason ?? "unspecified"}; ${verif.http_attempts} HTTP requests); operator attention is required before publishing resolution.`;
    } else {
      applyLine = `Post-apply verification failed (${verif.checks.failure_reason ?? "unspecified"}; ${verif.http_attempts} HTTP requests).`;
    }
  } else if (proposal?.approval?.decision === "rejected") {
    applyLine = "No configuration change was applied and no post-apply verification was performed (proposal rejected).";
  } else if (op?.status === "applied_pending_verification") {
    applyLine =
      "Configuration change applied and committed; post-apply verification is pending (no completed verification record yet).";
  } else if (op?.status === "pending") {
    applyLine = "Approved operation is pending; application and post-apply verification have not completed.";
  } else if (op?.status === "apply_rejected") {
    applyLine = `Application was rejected (${op.error_code ?? "unknown"}); no configuration change was applied and no post-apply verification ran.`;
  } else if (op) {
    applyLine = `Operation ${op.operation_id} has status ${op.status}; no post-apply verification result is recorded.`;
  } else if (proposal?.approval?.decision === "approved") {
    applyLine = "Proposal was approved; application and post-apply verification are pending or unavailable.";
  } else if (status === "candidate_ready_for_review") {
    applyLine = "Candidate is awaiting operator review; no configuration change was applied and no post-apply verification has run.";
  } else if (status === "clarification_required") {
    applyLine = "Run is awaiting operator clarification; no configuration change was applied and no post-apply verification has run.";
  } else if (status === "partial" || status === "diagnosed") {
    applyLine = "No configuration change was applied and no post-apply verification ran.";
  } else if (status === "recovery_required") {
    applyLine = "Run requires confirmed-stop worker recovery; no completed post-apply verification is recorded.";
  } else {
    applyLine = "No post-apply verification result is recorded for this run.";
  }

  return { applyLine, trialLine };
}

export function checksPassed(checks: RunChecks | null | undefined): boolean | null {
  if (!checks) {
    return null;
  }
  if (typeof checks.passed === "boolean") {
    return checks.passed;
  }
  return (
    checks.completed &&
    checks.response_shape &&
    checks.request_sequence &&
    checks.complete &&
    checks.unique &&
    checks.record_values &&
    checks.event_delivered !== false &&
    checks.event_consumed !== false
  );
}

export function formatSequenceTransition(seq: OperationSequences | null | undefined): string | null {
  if (!seq) {
    return null;
  }
  if (
    typeof seq.previous_seq === "number" &&
    Number.isInteger(seq.previous_seq) &&
    seq.previous_seq >= 1 &&
    typeof seq.applied_seq === "number" &&
    Number.isInteger(seq.applied_seq) &&
    seq.applied_seq >= 1
  ) {
    return `config_seq ${seq.previous_seq} → ${seq.applied_seq}`;
  }
  return null;
}

export function formatDurationSeconds(startIso: string | null | undefined, endIso: string | null | undefined): string | null {
  if (!startIso || !endIso) {
    return null;
  }
  const start = Date.parse(startIso);
  const end = Date.parse(endIso);
  if (!Number.isFinite(start) || !Number.isFinite(end) || end < start) {
    return null;
  }
  const seconds = (end - start) / 1000;
  return seconds < 10 ? `${seconds.toFixed(2)}s` : `${seconds.toFixed(1)}s`;
}

export function formatTimestamp(iso: string | null | undefined): string {
  if (!iso) {
    return "unavailable";
  }
  const parsed = Date.parse(iso);
  if (!Number.isFinite(parsed)) {
    return iso;
  }
  return new Date(parsed).toISOString().replace("T", " ").replace(/\.\d+Z$/, " UTC");
}

export function summarizeDiffChange(change: AppliedChange): string {
  return `${change.path}: ${String(change.before)} → ${String(change.after)}`;
}

const ACTION_LABELS: Record<string, string> = {
  get_integration_context: "Read saved integration configuration",
  query_requests: "Queried observed API requests",
  get_request_details: "Inspected API request details",
  inspect_event_delivery: "Inspected webhook delivery and subscription",
  probe_api: "Sent read-only customer list probe",
  run_client_trial: "Ran isolated baseline client trial",
  read_evidence: "Read authorized evidence excerpt",
  search_docs: "Searched versioned API documentation",
  propose_config_patch: "Validated candidate configuration patch",
  verify_candidate: "Tested candidate and healthy regression in lab",
  ask_user: "Requested operator clarification",
  finish_investigation: "Finished investigation summary",
};

export function describeTraceAction(action: string): string {
  return ACTION_LABELS[action] ?? `Executed action (${action})`;
}

export function describeAnswerConflict(
  code: string,
  submittedQuestionId: string,
  refreshed: RunStatusResponse,
): ConflictNotice {
  const currentQuestionId = refreshed.clarification?.question_id ?? null;
  const details: string[] = [
    `Submitted question ID: ${submittedQuestionId}`,
    `Refreshed run status: ${describeRunStatus(refreshed.status).label} (${refreshed.status})`,
  ];
  if (currentQuestionId && currentQuestionId !== submittedQuestionId) {
    details.push(`Question changed: active question ID is now ${currentQuestionId}`);
  } else if (!currentQuestionId) {
    details.push(`Question ${submittedQuestionId} is no longer active.`);
    if (refreshed.proposal) {
      details.push(
        `Active proposal: ${refreshed.proposal.proposal_ref} (revision ${refreshed.proposal.proposal_revision}, status: ${refreshed.proposal.status})`,
      );
    }
  } else {
    details.push(`Active question ID remains ${currentQuestionId} (recorded reply or request key conflict).`);
  }
  return {
    source: "answer",
    code,
    summary:
      currentQuestionId && currentQuestionId !== submittedQuestionId
        ? `Clarification changed (${code}): question ${submittedQuestionId} was replaced by ${currentQuestionId}.`
        : `Clarification conflict (${code}): run state refreshed from the server.`,
    details,
  };
}

export function describeApprovalConflict(
  code: string,
  submittedProposalRef: string,
  submittedRevision: number,
  previousBaselineRevision: string | null,
  refreshed: RunStatusResponse,
): ConflictNotice {
  const current = refreshed.proposal;
  const details: string[] = [
    `Submitted proposal: ${submittedProposalRef} (revision ${submittedRevision})`,
    `Refreshed run status: ${describeRunStatus(refreshed.status).label} (${refreshed.status})`,
  ];

  let summary = `Review conflict (${code}): run state refreshed from the server.`;
  if (!current) {
    details.push("No active proposal is currently attached to this run.");
    if (refreshed.clarification) {
      details.push(`Active clarification question: ${refreshed.clarification.question_id}`);
      summary = `Proposal ${submittedProposalRef} rev ${submittedRevision} is no longer active; question ${refreshed.clarification.question_id} is active.`;
    }
  } else if (
    current.proposal_ref !== submittedProposalRef ||
    current.proposal_revision !== submittedRevision
  ) {
    details.push(
      `Proposal changed: current proposal is ${current.proposal_ref} (revision ${current.proposal_revision}, status: ${current.status}).`,
    );
    summary = `Proposal changed (${code}): ${submittedProposalRef} rev ${submittedRevision} → ${current.proposal_ref} rev ${current.proposal_revision}.`;
  } else {
    details.push(`Current proposal status: ${current.status}`);
    if (!current.baseline_matches_current) {
      details.push(
        `Saved integration revision changed from ${current.baseline_revision} to ${current.current_config_revision}.`,
      );
      summary = `Baseline changed (${code}): saved configuration moved from ${previousBaselineRevision ?? current.baseline_revision} to ${current.current_config_revision}.`;
    }
    if (current.approval) {
      details.push(
        `Recorded decision: ${current.approval.decision} by ${current.approval.operator_id} at ${current.approval.decided_at}.`,
      );
      summary = `Proposal already decided (${code}): ${current.approval.decision} by ${current.approval.operator_id}.`;
    }
  }

  return {
    source: "approval",
    code,
    summary,
    details,
  };
}

export function formatCostUsd(value: string | number | null | undefined): string {
  if (value === null || value === undefined) {
    return "—";
  }
  const num = typeof value === "number" ? value : Number(value);
  if (!Number.isFinite(num)) {
    return String(value);
  }
  return `$${num.toFixed(4)}`;
}

export function shortHash(value: string | null | undefined, length = 12): string {
  if (!value) {
    return "—";
  }
  return value.length <= length ? value : `${value.slice(0, length)}…`;
}

export function shortRef(value: string | null | undefined, head = 14, tail = 6): string {
  if (!value) {
    return "—";
  }
  return value.length <= head + tail + 1 ? value : `${value.slice(0, head)}…${value.slice(-tail)}`;
}

export function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

export interface ParsedObservationSummary {
  tool: string;
  evidenceRefs: string[];
  status: string | null;
  facts: Array<{ label: string; value: string }>;
  warnings: string[];
}

export function summarizeObservationData(data: Record<string, unknown>): ParsedObservationSummary {
  const tool = typeof data.tool === "string" ? data.tool : "observation";
  const obs = isRecord(data.observation) ? data.observation : data;
  const status = typeof obs.status === "string" ? obs.status : null;
  const evidenceRefs = Array.isArray(obs.evidence_refs)
    ? obs.evidence_refs.filter((item): item is string => typeof item === "string")
    : [];
  const warnings = Array.isArray(obs.warnings)
    ? obs.warnings.filter((item): item is string => typeof item === "string")
    : [];
  const payload = isRecord(obs.data) ? obs.data : null;
  const facts: Array<{ label: string; value: string }> = [];

  if (payload) {
    if (isRecord(payload.subscription)) {
      if (typeof payload.subscription.id === "string") {
        facts.push({ label: "Subscription", value: payload.subscription.id });
      }
      if (typeof payload.subscription.event_type === "string") {
        facts.push({ label: "Subscribed topic", value: payload.subscription.event_type });
      }
    }
    if (isRecord(payload.receipt)) {
      if (typeof payload.receipt.id === "string") {
        facts.push({ label: "Delivery receipt", value: payload.receipt.id });
      }
      if (typeof payload.receipt.event_id === "string") {
        facts.push({ label: "Delivered event", value: payload.receipt.event_id });
      }
      if (typeof payload.receipt.status === "string") {
        facts.push({ label: "Delivery status", value: payload.receipt.status });
      }
    }
    if (isRecord(payload.consumption)) {
      if (typeof payload.consumption.consumed === "boolean") {
        facts.push({ label: "Consumed by client", value: payload.consumption.consumed ? "yes" : "no" });
      }
      if (typeof payload.consumption.event_id === "string") {
        facts.push({ label: "Consumed event ID", value: payload.consumption.event_id });
      }
    }
    if (typeof payload.method === "string" || typeof payload.path === "string") {
      facts.push({
        label: "Request",
        value: `${typeof payload.method === "string" ? payload.method : ""} ${typeof payload.path === "string" ? payload.path : ""}`.trim(),
      });
    }
    if (typeof payload.status === "number") {
      facts.push({ label: "HTTP status", value: String(payload.status) });
    }
    if (facts.length === 0) {
      for (const [key, value] of Object.entries(payload).slice(0, 6)) {
        if (typeof value === "string" || typeof value === "number" || typeof value === "boolean") {
          facts.push({ label: key, value: String(value) });
        }
      }
    }
  }

  return { tool, evidenceRefs, status, facts, warnings };
}

export interface ParsedCitationData {
  title: string | null;
  section: string | null;
  sourcePath: string | null;
  apiVersion: string | null;
  sourceRevision: string | null;
  sectionAnchor: string | null;
  snapshotId: string | null;
  excerpt: string | null;
  excerptTruncated: boolean;
}

export function parseCitationData(data: Record<string, unknown>): ParsedCitationData {
  const doc = isRecord(data.document) ? data.document : null;
  const pickString = (key: string): string | null => {
    const direct = data[key];
    if (typeof direct === "string" && direct.trim()) {
      return direct;
    }
    const nested = doc ? doc[key] : undefined;
    return typeof nested === "string" && nested.trim() ? nested : null;
  };
  return {
    title: pickString("title"),
    section: pickString("section"),
    sourcePath: pickString("source_path"),
    apiVersion: pickString("api_version"),
    sourceRevision: pickString("source_revision"),
    sectionAnchor: pickString("section_anchor"),
    snapshotId: pickString("snapshot_id"),
    excerpt: typeof data.excerpt === "string" ? data.excerpt : null,
    excerptTruncated: data.excerpt_truncated === true,
  };
}
