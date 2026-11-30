import type { ConflictNotice, RunStatus, RunStatusResponse } from "./types";

export interface StatusDisplay {
  label: string;
  tone: "neutral" | "active" | "warning" | "success" | "danger";
}

const STATUS_DISPLAY: Record<RunStatus, StatusDisplay> = {
  queued: { label: "Queued for worker", tone: "active" },
  running: { label: "Investigating", tone: "active" },
  clarification_required: { label: "Waiting for clarification", tone: "warning" },
  candidate_ready_for_review: { label: "Waiting for approval", tone: "warning" },
  applying: { label: "Applying and verifying", tone: "active" },
  resolved_verified: { label: "Verified resolution", tone: "success" },
  diagnosed: { label: "Diagnosed (no change applied)", tone: "neutral" },
  partial: { label: "Partial report", tone: "warning" },
  unresolved: { label: "Unresolved", tone: "danger" },
  recovery_required: { label: "Recovery required", tone: "danger" },
};

export function describeRunStatus(status: RunStatus): StatusDisplay {
  return STATUS_DISPLAY[status];
}

export function isActiveRunStatus(status: RunStatus): boolean {
  return status === "queued" || status === "running" || status === "applying";
}

export function isWaitingForHumanStatus(status: RunStatus): boolean {
  return status === "clarification_required" || status === "candidate_ready_for_review";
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
