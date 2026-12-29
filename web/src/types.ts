export type EventType = "customer.created" | "customer.updated";

export type RunStatus =
  | "queued"
  | "running"
  | "clarification_required"
  | "candidate_ready_for_review"
  | "applying"
  | "resolved_verified"
  | "diagnosed"
  | "partial"
  | "unresolved"
  | "recovery_required";

export type ProposalStatus =
  | "pending_review"
  | "approved"
  | "rejected"
  | "stale"
  | "applied"
  | "verified"
  | "failed_verification";

export type ArtifactKind = "citation" | "observation" | "trial" | "verification";

export interface HealthReadyResponse {
  status: "ready" | "unready";
  checks: {
    database: "passed" | "failed";
    mcp: "passed" | "failed";
  };
}

export interface RunBudget {
  max_model_turns: number;
  max_tool_calls: number;
  max_trials: number;
  max_lab_http_requests: number;
  max_run_tokens: number;
  max_estimated_run_cost: string | number;
  max_active_seconds: number;
}

export interface RunCounters {
  logical_model_decisions: number;
  logical_tool_invocations: number;
  model_attempts: number;
  mcp_attempts: number;
  lab_http_attempts_reserved: number;
  trial_attempts: number;
  trial_http_attempts: number;
  tokens_reserved: number;
  provider_usage: Record<string, number> | null;
  estimated_cost_reserved_usd: string | number;
  tokens_charged: number | null;
  estimated_cost_charged_usd: string | number | null;
}

export interface ClarificationPrompt {
  question_id: string;
  question: string;
  missing_fact: string;
  allowed_choices: string[];
}

export interface DocumentCitation {
  chunk_id: string;
  snapshot_id: string;
  api_version: "v1" | "v2";
  source_path: string;
  source_revision: string;
  section_anchor: string;
}

export interface EvidenceItem {
  evidence_ref: string;
  observed_via: string;
  document: DocumentCitation | null;
}

export interface AppliedChange {
  path: string;
  before: string | number;
  after: string | number;
}

export interface TrialSummary {
  outcome: string;
  reproduced: boolean | null;
  http_attempts: number;
  baseline_passed: boolean | null;
  candidate_passed: boolean | null;
  healthy_regression_passed: boolean | null;
}

export interface ApprovalRecord {
  approval_ref: string;
  proposal_ref: string;
  proposal_revision: number;
  proposal_fingerprint: string;
  candidate_fingerprint: string;
  baseline_revision: string;
  integration_ref: string;
  authorized_scope: string;
  decision: "approved" | "rejected";
  operator_id: string;
  reason: string | null;
  decided_at: string;
  proposal_status: string;
  run_status: string;
  reused: boolean;
}

export interface OperationSummary {
  operation_id: string;
  status: string;
  error_code: string | null;
  previous_revision: string | null;
  applied_revision: string | null;
  restored_revision: string | null;
  restore_status: "not_needed" | "restored" | "needs_operator_attention" | null;
  applied_at: string | null;
  completed_at: string | null;
  verification_deadline: string | null;
  verification_http_limit: number | null;
  verification_requests: number | null;
}

export interface RunChecks {
  completed: boolean;
  response_shape: boolean;
  request_sequence: boolean;
  complete: boolean;
  unique: boolean;
  record_values: boolean;
  event_delivered: boolean | null;
  event_consumed: boolean | null;
  customer_count: number;
  expected_customers: number;
  http_responses: number;
  received_topics: string[];
  passed?: boolean;
}

export interface VerificationRecord {
  verification_ref: string;
  operation_id: string;
  verified_revision: string;
  fixture_version: string;
  passed: boolean;
  http_attempts: number;
  restore_outcome: "not_needed" | "restored" | "needs_operator_attention";
  restored_revision: string | null;
  checks: {
    saved: RunChecks | null;
    healthy_regression: RunChecks | null;
    failure_reason: string | null;
  };
  verified_at: string;
}

export interface ReviewProposalView {
  proposal_ref: string;
  proposal_revision: number;
  proposal_fingerprint: string;
  run_ref: string;
  integration_ref: string;
  authorized_scope: string;
  status: ProposalStatus;
  run_status: string;
  terminal_reason: string;
  fixture: string;
  fixture_version: string;
  required_api_version: "v1" | "v2";
  expected_event: EventType | null;
  baseline_revision: string;
  current_config_revision: string;
  baseline_matches_current: boolean;
  candidate_fingerprint: string;
  diff: AppliedChange[];
  explanation: string;
  expected_effect: string;
  evidence_refs: string[];
  citations: EvidenceItem[];
  trial_ref: string;
  trial_summary: TrialSummary;
  approval: ApprovalRecord | null;
  latest_operation: OperationSummary | null;
  verification: VerificationRecord | null;
}

export interface ArtifactRef {
  id: string;
  kind: ArtifactKind;
  reference: string;
}

export interface OperationSequences {
  operation_id: string;
  previous_seq: number | null;
  applied_seq: number | null;
  restored_seq: number | null;
}

export interface ExportSummary {
  backend: string;
  bucket: string | null;
  report_version: number;
  report_object_key: string | null;
  report_sha256: string | null;
  status: string;
  last_error: string | null;
  attempts: number;
  completed_at: string | null;
}

export interface RunStatusResponse {
  run_ref: string;
  status: RunStatus;
  integration_ref: string;
  agent_backend?: string | null;
  model_id?: string | null;
  symptom?: string;
  terminal_reason: string;
  summary: string;
  budget: RunBudget;
  usage: RunCounters;
  remaining_active_seconds: number;
  clarification: ClarificationPrompt | null;
  proposal: ReviewProposalView | null;
  operation_sequences?: OperationSequences | null;
  artifacts: ArtifactRef[];
  export?: ExportSummary | null;
}

export interface StartRunPayload {
  symptom: string;
  integration_ref: string | null;
  expected_event: EventType | null;
}

export interface StartRunResponse {
  run_ref: string;
  thread_id: string;
  status: string;
  reused: boolean;
}

export interface TraceEvent {
  sequence: number;
  action: string;
  outcome: string;
  selected_by_model_attempt?: number;
}

export interface EventsPageResponse {
  status: RunStatus;
  events: TraceEvent[];
  next_after: number;
  has_more: boolean;
}

export interface AnswerPayload {
  question_id: string;
  event: EventType;
}

export interface AnswerResponse {
  run_ref: string;
  job_id: string;
  reused: boolean;
}

export interface ApprovalPayload {
  proposal_ref: string;
  proposal_revision: number;
  decision: "approved" | "rejected";
  reason: string | null;
}

export interface ApprovalResponse extends ApprovalRecord {
  run_ref: string;
}

export interface ProposalSnapshot {
  proposal_ref: string;
  proposal_revision: number;
  run_ref: string;
  integration_ref: string;
  corpus_snapshot_id: string;
  baseline_revision: string;
  fixture_version: string;
  candidate_fingerprint: string;
  diff: AppliedChange[];
  evidence_refs: string[];
  explanation: string;
  expected_effect: string;
}

export interface TrialResult {
  trial_ref: string;
  proposal_ref: string;
  candidate_fingerprint: string;
  outcome: string;
  http_attempts: number;
  baseline_reused: boolean;
  baseline: RunChecks | null;
  candidate: RunChecks | null;
  healthy_regression: RunChecks | null;
  repeat_baseline: RunChecks | null;
  reproduced: boolean | null;
}

export interface InvestigationReportData {
  status: "diagnosed" | "partial" | "clarification_required" | "candidate_ready_for_review";
  terminal_reason: string;
  model_error: string | null;
  model_input_diagnostic: Record<string, unknown> | null;
  context: {
    integration_ref: string;
    corpus_snapshot_id: string;
    model_id: string;
    agent_backend?: string | null;
    run_ref: string;
    fixture: string | null;
    baseline_revision: string | null;
    required_api_version: "v1" | "v2" | null;
    expected_event: EventType | null;
  };
  counters: RunCounters;
  action_trace: Array<{ action: string; outcome: string; selected_by_model_attempt?: number }>;
  citations: EvidenceItem[];
  summary: string;
  clarification: Omit<ClarificationPrompt, "question_id"> | null;
  unresolved_questions: string[];
  proposals: ProposalSnapshot[];
  trials: TrialResult[];
}

export interface RunReportResponse {
  run_ref: string;
  status: RunStatus;
  terminal_reason: string;
  summary: string;
  resolved_revision: string | null;
  investigation: InvestigationReportData;
  proposal: ReviewProposalView | null;
  artifacts: ArtifactRef[];
}

export interface EvidenceResponse {
  artifact: ArtifactRef;
  data: Record<string, unknown>;
}

export interface ConflictNotice {
  source: "answer" | "approval";
  code: string;
  summary: string;
  details: string[];
}

export type ConsoleView = "start" | "timeline" | "review" | "report";
