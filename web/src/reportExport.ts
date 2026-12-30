import {
  describeDecisionSource,
  describeReportExecutionFacts,
  describeRunOutcome,
  describeTraceAction,
  describeTrialLegStatus,
  formatCostUsd,
  formatSequenceTransition,
  type TrialCheckRole,
} from "./format";
import type { EvidenceResponse, RunChecks, RunReportResponse, RunStatusResponse } from "./types";

function checkLine(
  label: string,
  checks: RunChecks | null,
  role: TrialCheckRole = "saved",
  reproduced?: boolean | null,
): string[] {
  if (!checks) {
    return [`- **${label}:** not recorded`];
  }
  const leg = describeTrialLegStatus(role, checks, undefined, reproduced);
  return [
    `- **${label} (${leg.badgeLabel}):** customers ${checks.customer_count}/${checks.expected_customers}, ` +
      `complete=${checks.complete}, unique=${checks.unique}, record_values=${checks.record_values}, ` +
      `response_shape=${checks.response_shape}, request_sequence=${checks.request_sequence}, ` +
      `event_delivered=${checks.event_delivered ?? "n/a"}, event_consumed=${checks.event_consumed ?? "n/a"}, ` +
      `received_topics=${checks.received_topics.length ? checks.received_topics.join(", ") : "none"}, ` +
      `http_responses=${checks.http_responses}`,
  ];
}

export function buildMarkdownReport(
  report: RunReportResponse,
  evidenceMap: Record<string, EvidenceResponse>,
  runStatus?: RunStatusResponse | null,
): string {
  const { investigation, proposal } = report;
  const ctx = investigation.context;
  const statusInfo = describeRunOutcome({ status: report.status, proposal });
  const decisionSource = describeDecisionSource(runStatus ?? null);
  const sequenceLabel = formatSequenceTransition(runStatus?.operation_sequences);
  const restoredSeq = runStatus?.operation_sequences?.restored_seq;
  const executionFacts = describeReportExecutionFacts(report.status, proposal, investigation.trials.length);
  const isApplied = Boolean(proposal?.latest_operation?.applied_revision || proposal?.verification);
  const beforeHeader = isApplied || proposal?.approval?.decision === "rejected" || proposal?.status === "stale"
    ? "Original Baseline"
    : "Baseline";
  const afterHeader = proposal?.verification?.passed
    ? "Applied (Verified)"
    : proposal?.verification?.passed === false
      ? "Applied (Verification Failed)"
      : proposal?.latest_operation?.status === "applied_pending_verification"
        ? "Applied (Verification Pending)"
        : "Proposed";
  const backendLine = decisionSource.backendValue
    ? `${decisionSource.label} (\`${decisionSource.backendValue}\`)`
    : decisionSource.label;
  const modelLine = decisionSource.modelId ? `\`${decisionSource.modelId}\`` : "unavailable";

  const lines: string[] = [
    `# Investigation Report: ${report.run_ref}`,
    "",
    "> **Environment:** Synthetic local integration lab (seeded fixtures; not production systems).",
    "",
    "## Outcome",
    "",
    `- **Status:** ${statusInfo.label} (\`${report.status}\`)`,
    `- **Decision source:** ${backendLine}`,
    `- **Model ID:** ${modelLine}`,
    `- **Terminal reason:** \`${report.terminal_reason || investigation.terminal_reason}\``,
    `- **Integration:** \`${ctx.integration_ref}\` (fixture: \`${ctx.fixture ?? "unknown"}\`, required API: \`${ctx.required_api_version ?? "unspecified"}\`)`,
    `- **Expected event:** ${ctx.expected_event ? `\`${ctx.expected_event}\`` : "unspecified"}`,
    `- **Baseline revision:** \`${ctx.baseline_revision ?? "—"}\``,
    `- **Resolved revision:** ${report.resolved_revision ? `\`${report.resolved_revision}\`` : "none"}`,
    ...(sequenceLabel ? [`- **Config sequence transition:** \`${sequenceLabel}\``] : []),
    `- **Corpus snapshot:** \`${ctx.corpus_snapshot_id}\``,
    "",
    ...(runStatus?.symptom ? ["## Symptom", "", runStatus.symptom, ""] : []),
    "## Summary",
    "",
    report.summary || investigation.summary || "(No summary recorded.)",
    "",
  ];

  if (proposal) {
    lines.push(
      proposal.verification
        ? proposal.verification.passed
          ? "## Applied Configuration Change"
          : "## Applied Configuration Change (Verification Failed)"
        : proposal.approval?.decision === "rejected"
          ? "## Rejected Proposal (Not Applied)"
          : proposal.latest_operation?.status === "applied_pending_verification"
            ? "## Applied Configuration Change (Verification Pending)"
            : "## Proposed Configuration Change (Not Verified)",
      "",
    );
    lines.push(
      `- **Proposal:** \`${proposal.proposal_ref}\` (revision ${proposal.proposal_revision}, status: \`${proposal.status}\`)`,
      `- **Proposal fingerprint:** \`${proposal.proposal_fingerprint}\``,
      `- **Candidate fingerprint:** \`${proposal.candidate_fingerprint}\``,
      "",
      `| Path | ${beforeHeader} | ${afterHeader} |`,
      "| --- | --- | --- |",
      ...proposal.diff.map((d) => `| \`${d.path}\` | \`${String(d.before)}\` | \`${String(d.after)}\` |`),
      "",
      `**Diagnosis explanation:** ${proposal.explanation}`,
      "",
      `**Expected effect:** ${proposal.expected_effect}`,
      "",
    );
    if (proposal.approval) {
      lines.push(
        `**Operator decision:** \`${proposal.approval.decision}\` by \`${proposal.approval.operator_id}\` at \`${proposal.approval.decided_at}\`` +
          (proposal.approval.reason ? ` — Reason: ${proposal.approval.reason}` : ""),
        "",
      );
    }
    if (proposal.verification) {
      const v = proposal.verification;
      lines.push(
        "## Post-Apply Verification",
        "",
        `- **Verification ref:** \`${v.verification_ref}\` (operation \`${v.operation_id}\`)`,
        `- **Passed:** ${v.passed}`,
        `- **Verified revision:** \`${v.verified_revision}\``,
        ...(sequenceLabel ? [`- **Sequence transition:** \`${sequenceLabel}\``] : []),
        ...(v.checks.failure_reason ? [`- **Failure reason:** \`${v.checks.failure_reason}\``] : []),
        `- **Restore outcome:** \`${v.restore_outcome}\`${v.restored_revision ? ` (restored revision \`${v.restored_revision}\`${typeof restoredSeq === "number" ? `, config_seq ${restoredSeq}` : ""})` : ""}`,
        `- **HTTP attempts:** ${v.http_attempts}`,
        ...checkLine("Saved configuration check", v.checks.saved, "saved"),
        ...checkLine("Healthy regression check", v.checks.healthy_regression, "healthy_regression"),
        "",
      );
    } else if (proposal.latest_operation) {
      const op = proposal.latest_operation;
      lines.push(
        "## Post-Apply Status",
        "",
        `- **Operation:** \`${op.operation_id}\` (status: \`${op.status}\`${op.error_code ? `, error: \`${op.error_code}\`` : ""})`,
        `- **Verification:** ${executionFacts.applyLine}`,
        "",
      );
    }
  }

  if (investigation.trials.length > 0) {
    lines.push("## Isolated Lab Trials", "");
    for (const trial of investigation.trials) {
      lines.push(
        `### Trial \`${trial.trial_ref}\``,
        "",
        `- **Outcome:** \`${trial.outcome}\` (reproduced: ${trial.reproduced ?? "n/a"}, HTTP attempts: ${trial.http_attempts})`,
        ...checkLine("Baseline", trial.baseline, "baseline", trial.reproduced),
        ...checkLine("Candidate", trial.candidate, "candidate", trial.reproduced),
        ...checkLine("Healthy regression", trial.healthy_regression, "healthy_regression", trial.reproduced),
        ...checkLine("Repeat baseline", trial.repeat_baseline, "repeat_baseline", trial.reproduced),
        "",
      );
    }
  }

  lines.push("## Evidence & Citations", "");
  if (report.artifacts.length === 0 && investigation.citations.length === 0) {
    lines.push("No evidence artifacts recorded.", "");
  } else {
    for (const citation of investigation.citations) {
      if (citation.document) {
        lines.push(
          `- **Document citation** \`${citation.evidence_ref}\` (via \`${citation.observed_via}\`): ` +
            `${citation.document.source_path} (${citation.document.api_version}, \`${citation.document.section_anchor}\`)`,
        );
      } else {
        lines.push(`- **Observation** \`${citation.evidence_ref}\` (via \`${citation.observed_via}\`)`);
      }
    }
    for (const artifact of report.artifacts) {
      const loaded = evidenceMap[artifact.id];
      if (!loaded) {
        lines.push(`- **Artifact** \`${artifact.id}\` (${artifact.kind})`);
      } else if (artifact.kind === "citation" && typeof loaded.data.excerpt === "string") {
        lines.push("", `> **Excerpt (${artifact.reference}):** ${loaded.data.excerpt.replace(/\s+/g, " ").trim()}`);
      }
    }
    lines.push("");
  }

  lines.push("## Action Trace", "");
  if (investigation.action_trace.length === 0) {
    lines.push("No recorded actions.", "");
  } else {
    investigation.action_trace.forEach((entry, idx) => {
      const attempt = entry.selected_by_model_attempt ? ` (model attempt ${entry.selected_by_model_attempt})` : "";
      lines.push(
        `${idx + 1}. ${describeTraceAction(entry.action)} [\`${entry.action}\` → \`${entry.outcome}\`]${attempt}`,
      );
    });
    lines.push("");
  }

  const c = investigation.counters;
  lines.push(
    "## Resource Usage",
    "",
    `- Model attempts: ${c.model_attempts} (logical decisions: ${c.logical_model_decisions})`,
    `- MCP attempts: ${c.mcp_attempts} (logical tool invocations: ${c.logical_tool_invocations})`,
    `- Trial attempts: ${c.trial_attempts} (trial HTTP requests: ${c.trial_http_attempts})`,
    `- Tokens reserved / charged: ${c.tokens_reserved} / ${c.tokens_charged ?? "—"}`,
    `- Estimated cost reserved / charged: ${formatCostUsd(c.estimated_cost_reserved_usd)} / ${formatCostUsd(c.estimated_cost_charged_usd)}`,
    "",
    "## Limitations & Uncertainty",
    "",
    "- Scope: This console is backed by the seeded local integration lab rather than live production systems.",
    `- Trial activity: ${executionFacts.trialLine}`,
    `- Application & verification: ${executionFacts.applyLine}`,
  );
  if (decisionSource.kind === "stub") {
    lines.push(
      "- Decision source: Investigation decisions came from the scripted local stub (`AGENT_MODE=stub`); local lab HTTP requests, PostgreSQL state, and any recorded trials or post-apply checks executed locally.",
    );
  } else if (decisionSource.kind !== "live") {
    lines.push(`- Decision source attribution: ${decisionSource.label} (${decisionSource.detail})`);
  }

  if (report.status === "resolved_verified") {
    lines.push(
      "- Verification scope: `resolved_verified` reflects passing saved-config and healthy-regression checks on the seeded fixture; semantic diagnosis support is evaluated offline.",
    );
  } else if (report.status === "diagnosed") {
    if (proposal?.approval?.decision === "rejected") {
      lines.push(
        "- Outcome status: Terminal (`diagnosed` / `proposal_rejected`); diagnosis and evidence are preserved for review.",
      );
    } else {
      lines.push(
        `- Outcome status: Terminal (\`diagnosed\` / \`${report.terminal_reason}\`); diagnosis and evidence are preserved.`,
      );
    }
  } else if (report.status === "unresolved") {
    lines.push(
      `- Unresolved outcome (\`${report.terminal_reason}\`): check operation, post-apply verification, or restore details before retrying.`,
    );
  } else {
    lines.push(
      `- Non-terminal or incomplete report (\`${report.status}\` / \`${report.terminal_reason}\`): investigation has not produced a verified resolution.`,
    );
  }
  if (investigation.model_error) {
    lines.push(`- Model error recorded: \`${investigation.model_error}\``);
  }
  for (const question of investigation.unresolved_questions) {
    lines.push(`- Unresolved question: ${question}`);
  }
  lines.push("");
  return lines.join("\n");
}

export function triggerFileDownload(filename: string, content: string, mimeType: string): void {
  const blob = new Blob([content], { type: mimeType });
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  link.rel = "noopener";
  document.body.appendChild(link);
  link.click();
  document.body.removeChild(link);
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}
