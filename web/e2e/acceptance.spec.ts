import fs from "node:fs";
import path from "node:path";
import { expect, test, type Download, type Page } from "@playwright/test";
import {
  apiGetJson,
  assertLoopbackDemoUrl,
  assertResetAllowed,
  assertResponsiveAndAccessible,
  createConsoleErrorTracker,
  ensureEvidenceDir,
  getDemoDbSnapshot,
  getRunDbEvidence,
  readOperatorToken,
  redactSecret,
  resetManagedDemo,
  unlockConsole,
  waitForRunArtifactsLoaded,
} from "./demoControl";

interface ApiRunStatus {
  run_ref: string;
  status: string;
  agent_backend: string | null;
  model_id: string | null;
  terminal_reason: string;
  operation_sequences: {
    operation_id: string;
    previous_seq: number | null;
    applied_seq: number | null;
    restored_seq: number | null;
  } | null;
  proposal: {
    proposal_ref: string;
    proposal_revision: number;
    status: string;
    diff: Array<{ path: string; before: unknown; after: unknown }>;
    approval: { decision: string; operator_id: string; reason: string | null } | null;
    latest_operation: { operation_id: string; status: string } | null;
    verification: {
      verification_ref: string;
      operation_id: string;
      verified_revision: string;
      passed: boolean;
      checks: {
        saved: { passed?: boolean; event_consumed?: boolean | null; customer_count: number; expected_customers: number } | null;
        healthy_regression: { passed?: boolean; customer_count: number; expected_customers: number } | null;
      };
    } | null;
  } | null;
}

interface ApiRunReport {
  run_ref: string;
  status: string;
  terminal_reason: string;
  resolved_revision: string | null;
  investigation: Record<string, unknown>;
  proposal: ApiRunStatus["proposal"];
  artifacts: Array<{ id: string; kind: string; reference: string }>;
}

async function saveDownload(download: Download, subDir: string, token: string): Promise<{ filePath: string; content: string }> {
  const dir = ensureEvidenceDir(subDir);
  const suggested = path.basename(download.suggestedFilename());
  const filePath = path.join(dir, suggested);
  await download.saveAs(filePath);
  const content = fs.readFileSync(filePath, "utf8");
  expect(content.includes(token), `Downloaded file ${suggested} contained operator credential`).toBe(false);
  return { filePath, content };
}

async function captureScreenshot(page: Page, filename: string, token: string, fullPage = false): Promise<void> {
  if (process.env.E2E_CAPTURE_SCREENSHOTS !== "1") {
    return;
  }
  const dir = ensureEvidenceDir("screenshots");
  const bodyText = await page.evaluate(() => document.body.innerText);
  expect(bodyText.includes(token), `Screenshot ${filename} would expose operator credential`).toBe(false);
  await expect(page.getByLabel("Operator Bearer Credential")).toHaveCount(0);
  await page.screenshot({ path: path.join(dir, filename), fullPage });
}

function extractRunRefFromUrl(page: Page): string {
  const match = /\/runs\/([^/?#]+)/.exec(page.url());
  expect(match?.[1], `Expected run URL, got ${page.url()}`).toBeTruthy();
  return decodeURIComponent(match![1]!);
}

function stageItem(page: Page, stageLabel: string) {
  return page
    .getByRole("region", { name: "Investigation stage progression" })
    .getByRole("listitem")
    .filter({ hasText: stageLabel });
}

async function runPresetToProposalReview(
  page: Page,
  token: string,
  { captureWalkthrough = false }: { captureWalkthrough?: boolean } = {},
): Promise<{ runRef: string; proposalRef: string; questionId: string }> {
  await page.goto("/");
  await unlockConsole(page, token);
  await assertResponsiveAndAccessible(page, "start-unlocked", token, { captureScreenshots: captureWalkthrough });

  await page.getByRole("button", { name: "Fill webhook demo", exact: true }).click();
  await expect(page.getByLabel(/Expected Event/i)).toHaveValue("unspecified");
  await expect(page.getByLabel(/Customer-visible symptom/i)).toHaveValue(
    "A customer event is missing from the sync.",
  );
  await page.locator("main").getByRole("button", { name: "Start Investigation", exact: true }).click();

  // Wait for clarification request.
  await expect(page.getByTestId("run-status-badge")).toContainText("Clarification required");
  const runRef = extractRunRefFromUrl(page);
  await expect(page.getByTestId("clarification-question-id")).toBeVisible();
  const questionId = (await page.getByTestId("clarification-question-id").innerText()).trim();
  expect(questionId.length).toBeGreaterThan(0);

  // Scripted decision-source attribution must be visible after worker claim.
  await expect(page.getByTestId("decision-source-badge")).toContainText("Scripted local stub");
  await expect(page.getByTestId("decision-source-badge")).toContainText("stub");
  await expect(page.getByTestId("decision-source-model")).toContainText("scripted-gemini");

  // Stage indicator accuracy at clarification_required.
  await expect(stageItem(page, "Clarification required")).toHaveClass(/\bstep-current\b/);
  await expect(stageItem(page, "Clarification required")).toHaveAttribute("aria-current", "step");
  await assertResponsiveAndAccessible(page, "clarification", token, { captureScreenshots: captureWalkthrough });
  if (captureWalkthrough) {
    await captureScreenshot(page, "01-clarification.png", token, false);
  }

  // Select customer.updated and submit clarification.
  await page.getByRole("radio", { name: /customer\.updated/i }).check();
  await page.getByRole("button", { name: "Submit Clarification", exact: true }).click();

  // Wait for candidate_ready_for_review.
  await expect(page.getByRole("button", { name: /^Review Proposed Change/i })).toBeVisible();
  await expect(page.getByTestId("run-status-badge")).toContainText("Candidate ready for review");
  await expect(stageItem(page, "Clarification required")).toHaveClass(/\bstep-done\b/);
  await expect(stageItem(page, "Candidate ready for review")).toHaveClass(/\bstep-current\b/);
  await expect(stageItem(page, "Candidate ready for review")).toHaveAttribute("aria-current", "step");

  await page.getByRole("button", { name: /^Review Proposed Change/i }).click();
  await expect(page.getByTestId("review-status-badge")).toContainText("Candidate ready for review");
  await waitForRunArtifactsLoaded(page);

  // Verify symptom, observed customer.created event, delivery receipt, contract citation, rationale, and diff.
  await expect(page.locator(".rationale-card")).toContainText("A customer event is missing from the sync.");
  const observedCard = page.locator(".evidence-summary-card", { hasText: "Observed Evidence" });
  await expect(observedCard).toContainText("customer.created");
  await expect(observedCard).toContainText("delivery-");
  await expect(observedCard).toContainText("yes");

  const contractCard = page.locator(".evidence-summary-card", { hasText: "Contract Evidence" });
  await expect(contractCard).toContainText("customer-events.openapi.yaml");
  await expect(contractCard).toContainText("v1");
  await expect(contractCard.locator(".excerpt-box")).not.toBeEmpty();

  const rationaleCard = page.locator(".rationale-card");
  await expect(rationaleCard).toContainText("customer.updated");

  const diffCard = page.getByTestId("proposal-diff-table");
  await expect(diffCard).toContainText("/event_type");
  await expect(diffCard).toContainText("customer.created");
  await expect(diffCard).toContainText("customer.updated");
  await expect(page.getByText("Baseline matches saved config")).toBeVisible();

  // Verify all four trial legs.
  const trialGrid = page.getByTestId("trial-legs-grid");
  await expect(trialGrid.locator("article")).toHaveCount(4);
  await expect(trialGrid.locator("article").nth(0)).toContainText("Baseline reproduction");
  await expect(trialGrid.locator("article").nth(0)).toContainText("Reproduced failure");
  await expect(trialGrid.locator("article").nth(1)).toContainText("Candidate verification");
  await expect(trialGrid.locator("article").nth(1)).toContainText("Passed");
  await expect(trialGrid.locator("article").nth(2)).toContainText("Healthy regression");
  await expect(trialGrid.locator("article").nth(2)).toContainText("Passed");
  await expect(trialGrid.locator("article").nth(3)).toContainText("Repeat baseline reproduction");
  await expect(trialGrid.locator("article").nth(3)).toContainText("Failure reproduced again");
  await expect(page.locator(".trial-meta-strip")).toContainText("Reproduced: yes");

  // Confirm full four-leg matrix expands cleanly without clipping.
  const matrixDetails = page.locator("details", { hasText: "View full four-leg check matrix" });
  await matrixDetails.locator("summary").click();
  await expect(matrixDetails).toHaveAttribute("open", "");
  await expect(matrixDetails.locator(".data-table tbody tr")).toHaveCount(4);
  await assertResponsiveAndAccessible(page, "review-proposal", token, { captureScreenshots: captureWalkthrough });
  // Collapse back before clean walkthrough screenshot.
  await matrixDetails.locator("summary").click();

  if (captureWalkthrough) {
    await page.locator(".review-grid-top").scrollIntoViewIfNeeded();
    await captureScreenshot(page, "02-review-proposal.png", token, false);
    await page.locator(".trial-section").scrollIntoViewIfNeeded();
    await captureScreenshot(page, "03-trial-legs.png", token, false);
  }

  // Extract proposal_ref dynamically from Technical identifiers & hashes.
  const techDetails = page.locator("details", { hasText: "Technical identifiers & hashes" });
  await techDetails.locator("summary").click();
  await expect(techDetails).toHaveAttribute("open", "");
  const proposalRef = (
    await techDetails.locator("dt", { hasText: "Proposal reference" }).locator("+ dd").innerText()
  ).trim();
  expect(proposalRef).toMatch(/^proposal-[a-f0-9]+$/);
  await techDetails.locator("summary").click();

  return { runRef, proposalRef, questionId };
}

test.describe.serial("managed demo end-to-end acceptance workflows", () => {
  let firstApprovalIds: { runRef: string; proposalRef: string; operationId: string } | null = null;

  test.beforeAll(() => {
    assertResetAllowed();
    assertLoopbackDemoUrl(process.env.E2E_BASE_URL);
  });

  test("approval workflow: clarify, inspect evidence and trials, approve, verify, export, and reload", async ({
    browser,
    page,
    baseURL,
  }) => {
    const safeBase = assertLoopbackDemoUrl(baseURL);
    resetManagedDemo(safeBase);
    const token = readOperatorToken();
    const tracker = createConsoleErrorTracker(page, token);

    const { runRef, proposalRef } = await runPresetToProposalReview(page, token, {
      captureWalkthrough: true,
    });

    // Establish that application has NOT occurred prior to explicit approval.
    const preApprovalDb = getRunDbEvidence(runRef);
    expect(preApprovalDb.operations).toHaveLength(0);
    expect(preApprovalDb.verifications).toHaveLength(0);
    const preApprovalSnap = getDemoDbSnapshot();
    expect(preApprovalSnap.config_seq).toBe(1);
    expect(preApprovalSnap.event_type).toBe("customer.created");
    await expect(page.getByRole("button", { name: "Approve & Apply" })).toBeEnabled();

    // Approve through the browser.
    await page.getByRole("button", { name: "Approve & Apply" }).click();

    // Wait for resolved_verified and open Report & Export.
    await expect(page.getByRole("button", { name: /Open Report & Export/i })).toBeVisible();
    await page.getByRole("button", { name: /Open Report & Export/i }).click();

    await expect(page.getByTestId("report-status-badge")).toContainText("Verified resolution");
    await expect(page.getByTestId("verification-status-badge")).toContainText("Persisted checks passed");
    await expect(page.getByTestId("report-sequence-transition")).toContainText("config_seq 1 → 2");
    await expect(page.getByTestId("decision-source-badge")).toContainText("Scripted local stub");
    await expect(page.getByTestId("decision-source-model")).toContainText("scripted-gemini");
    await expect(page.locator(".verif-check-card", { hasText: "Saved configuration check" })).toContainText("Passed");
    await expect(page.locator(".verif-check-card", { hasText: "Healthy regression check" })).toContainText("Passed");
    await expect(stageItem(page, "Candidate ready for review")).toHaveClass(/\bstep-done\b/);
    await expect(stageItem(page, "Applying and verifying")).toHaveClass(/\bstep-done\b/);
    await expect(stageItem(page, "Verified resolution")).toHaveClass(/\bstep-done\b/);
    await waitForRunArtifactsLoaded(page);

    // Check long hashes and check matrix inside progressive disclosure.
    const verifDetails = page.locator("details", { hasText: "View verification check matrix & full revisions" });
    await verifDetails.locator("summary").click();
    await expect(verifDetails).toHaveAttribute("open", "");
    await assertResponsiveAndAccessible(page, "verified-report", token, { captureScreenshots: true });
    await verifDetails.locator("summary").click();
    await captureScreenshot(page, "04-verified-outcome.png", token, false);

    // Trusted API verification (canonical JSON compatibility included).
    const statusApi = await apiGetJson<ApiRunStatus>(safeBase, `/api/runs/${encodeURIComponent(runRef)}`, token);
    expect(statusApi.status).toBe("resolved_verified");
    expect(statusApi.agent_backend).toBe("stub");
    expect(statusApi.model_id).toBe("scripted-gemini");
    expect(statusApi.operation_sequences?.previous_seq).toBe(1);
    expect(statusApi.operation_sequences?.applied_seq).toBe(2);
    expect(statusApi.operation_sequences?.restored_seq).toBeNull();
    const operationId = statusApi.operation_sequences!.operation_id;
    expect(operationId.length).toBeGreaterThan(0);

    const reportApi = await apiGetJson<ApiRunReport>(
      safeBase,
      `/api/runs/${encodeURIComponent(runRef)}/report`,
      token,
    );
    expect(reportApi.status).toBe("resolved_verified");
    expect("operation_sequences" in reportApi).toBe(false);
    expect("evidence_received" in reportApi.investigation).toBe(false);
    expect(reportApi.resolved_revision).toBe(reportApi.proposal?.verification?.verified_revision);
    expect(reportApi.resolved_revision).toMatch(/^[a-f0-9]{64}$/);

    // Read-only PostgreSQL verification: exactly 1 successful operation and 1 verification, seq 1 -> 2.
    const dbRun = getRunDbEvidence(runRef);
    expect(dbRun.run_status).toBe("resolved_verified");
    expect(dbRun.agent_backend).toBe("stub");
    expect(dbRun.model_id).toBe("scripted-gemini");
    expect(dbRun.resolved_revision).toBe(reportApi.resolved_revision);
    expect(dbRun.operations).toHaveLength(1);
    expect(dbRun.operations[0]?.status).toBe("verified_resolved");
    expect(dbRun.operations[0]?.previous_seq).toBe(1);
    expect(dbRun.operations[0]?.applied_seq).toBe(2);
    expect(dbRun.operations[0]?.restored_seq).toBeNull();
    expect(dbRun.verifications).toHaveLength(1);
    expect(dbRun.verifications[0]?.passed).toBe(true);
    expect(dbRun.verifications[0]?.verified_revision).toBe(reportApi.resolved_revision);
    expect(dbRun.verifications[0]?.operation_id).toBe(operationId);

    const dbSnap = getDemoDbSnapshot();
    expect(dbSnap.config_seq).toBe(2);
    expect(dbSnap.event_type).toBe("customer.updated");
    expect(dbSnap.config_revision).toBe(reportApi.resolved_revision);
    expect(dbSnap.revisions.map((r) => [r.config_seq, r.event_type])).toEqual([
      [1, "customer.created"],
      [2, "customer.updated"],
    ]);

    // Download and validate JSON & Markdown exports.
    const jsonDownloadPromise = page.waitForEvent("download");
    await page.getByRole("button", { name: "Download JSON" }).click();
    const jsonFile = await saveDownload(await jsonDownloadPromise, "downloads", token);
    const parsedJson = JSON.parse(jsonFile.content) as Record<string, unknown>;
    expect(parsedJson).toEqual(reportApi);
    expect("operation_sequences" in parsedJson).toBe(false);
    expect(
      "evidence_received" in (parsedJson.investigation as Record<string, unknown>),
    ).toBe(false);

    const mdDownloadPromise = page.waitForEvent("download");
    await page.getByRole("button", { name: "Download Markdown" }).click();
    const mdFile = await saveDownload(await mdDownloadPromise, "downloads", token);
    expect(mdFile.content).toContain("resolved_verified");
    expect(mdFile.content).toContain("Scripted local stub (`stub`)");
    expect(mdFile.content).toContain("`scripted-gemini`");
    expect(mdFile.content).toContain("`config_seq 1 → 2`");
    expect(mdFile.content).toContain("`/event_type`");
    expect(mdFile.content).toContain("`customer.created`");
    expect(mdFile.content).toContain("`customer.updated`");
    expect(mdFile.content).toContain("Saved configuration check (Passed)");
    expect(mdFile.content).toContain("Healthy regression check (Passed)");
    expect(mdFile.content).toContain("Failure reproduced again");

    // Reload clears session memory token; re-authenticating confirms persistence.
    await page.reload();
    await expect(page.getByLabel("Operator Bearer Credential")).toBeVisible();
    await unlockConsole(page, token);
    await expect(page.getByTestId("report-status-badge")).toContainText("Verified resolution");
    await expect(page.getByTestId("report-sequence-transition")).toContainText("config_seq 1 → 2");
    await expect(page.getByTestId("verification-status-badge")).toContainText("Persisted checks passed");

    // Fresh browser context reopening the investigation confirms persistence independently.
    const freshContext = await browser.newContext({ viewport: { width: 1440, height: 900 } });
    const freshPage = await freshContext.newPage();
    const freshTracker = createConsoleErrorTracker(freshPage, token);
    try {
      await freshPage.goto("/");
      await unlockConsole(freshPage, token);
      await freshPage.getByLabel("Run reference").fill(runRef);
      await freshPage.locator("aside form").getByRole("button", { name: "Open", exact: true }).click();
      await expect(freshPage.getByTestId("run-status-badge")).toContainText("Verified resolution");
      await freshPage.getByRole("button", { name: /Open Report & Export/i }).click();
      await expect(freshPage.getByTestId("report-status-badge")).toContainText("Verified resolution");
      await expect(freshPage.getByTestId("report-sequence-transition")).toContainText("config_seq 1 → 2");
      freshTracker.assertClean();
    } finally {
      await freshContext.close();
    }

    firstApprovalIds = { runRef, proposalRef, operationId };
    tracker.assertClean();
  });

  test("rejection workflow: clarify, review, reject, verify unchanged state, deduplicated export, and reload", async ({
    page,
    baseURL,
  }) => {
    const safeBase = assertLoopbackDemoUrl(baseURL);
    resetManagedDemo(safeBase);
    const token = readOperatorToken();
    const tracker = createConsoleErrorTracker(page, token);

    const { runRef } = await runPresetToProposalReview(page, token, { captureWalkthrough: false });

    const reason = "Hold change pending scheduled maintenance window";
    await page.getByLabel(/Decision Reason/i).fill(reason);
    await page.getByRole("button", { name: "Reject Proposal" }).click();

    await expect(page.getByRole("button", { name: /Open Report & Export/i })).toBeVisible();
    await page.getByRole("button", { name: /Open Report & Export/i }).click();

    await expect(page.getByTestId("report-status-badge")).toContainText("Rejected — config unchanged");
    await expect(page.locator(".meta-row").first()).toContainText("proposal_rejected");
    await expect(page.getByText("Rejected Proposal (Not Applied or Verified)")).toBeVisible();
    await expect(page.getByTestId("report-sequence-transition")).toContainText("unchanged (no apply)");
    await expect(page.getByTestId("verification-status-badge")).toHaveCount(0);
    await expect(page.getByText("config_seq 1 → 2")).toHaveCount(0);
    await expect(stageItem(page, "Candidate ready for review")).toHaveClass(/\bstep-halted\b/);
    await expect(stageItem(page, "Candidate ready for review")).toContainText("Rejected");
    await expect(stageItem(page, "Applying and verifying")).toHaveClass(/\bstep-skipped\b/);
    await expect(stageItem(page, "Verified resolution")).toHaveClass(/\bstep-skipped\b/);
    await expect(stageItem(page, "Verified resolution")).toContainText("Not applicable");
    await waitForRunArtifactsLoaded(page);

    await assertResponsiveAndAccessible(page, "rejection-report", token, { captureScreenshots: true });
    await captureScreenshot(page, "05-rejection-outcome.png", token, false);

    // Trusted API + read-only DB assertions.
    const statusApi = await apiGetJson<ApiRunStatus>(safeBase, `/api/runs/${encodeURIComponent(runRef)}`, token);
    expect(statusApi.status).toBe("diagnosed");
    expect(statusApi.terminal_reason).toBe("proposal_rejected");
    expect(statusApi.agent_backend).toBe("stub");
    expect(statusApi.model_id).toBe("scripted-gemini");
    expect(statusApi.operation_sequences).toBeNull();
    expect(statusApi.proposal?.status).toBe("rejected");
    expect(statusApi.proposal?.approval?.decision).toBe("rejected");
    expect(statusApi.proposal?.approval?.reason).toBe(reason);
    expect(statusApi.proposal?.latest_operation).toBeNull();
    expect(statusApi.proposal?.verification).toBeNull();

    const dbRun = getRunDbEvidence(runRef);
    expect(dbRun.run_status).toBe("diagnosed");
    expect(dbRun.terminal_reason).toBe("proposal_rejected");
    expect(dbRun.resolved_revision).toBeNull();
    expect(dbRun.operations).toHaveLength(0);
    expect(dbRun.verifications).toHaveLength(0);
    expect(dbRun.approvals).toHaveLength(1);
    expect(dbRun.approvals[0]?.decision).toBe("rejected");
    expect(dbRun.approvals[0]?.reason).toBe(reason);

    const dbSnap = getDemoDbSnapshot();
    expect(dbSnap.config_seq).toBe(1);
    expect(dbSnap.event_type).toBe("customer.created");
    expect(dbSnap.revisions.map((r) => [r.config_seq, r.event_type])).toEqual([[1, "customer.created"]]);
    expect(dbSnap.operations).toBe(0);
    expect(dbSnap.verifications).toBe(0);

    // Export validation including deduplicated rejection explanation check.
    const reportApi = await apiGetJson<ApiRunReport>(
      safeBase,
      `/api/runs/${encodeURIComponent(runRef)}/report`,
      token,
    );
    const jsonDownloadPromise = page.waitForEvent("download");
    await page.getByRole("button", { name: "Download JSON" }).click();
    const jsonFile = await saveDownload(await jsonDownloadPromise, "downloads", token);
    expect(JSON.parse(jsonFile.content)).toEqual(reportApi);

    const mdDownloadPromise = page.waitForEvent("download");
    await page.getByRole("button", { name: "Download Markdown" }).click();
    const mdFile = await saveDownload(await mdDownloadPromise, "downloads", token);
    expect(mdFile.content).toContain("## Rejected Proposal (Not Applied)");
    expect(mdFile.content).toContain("`proposal_rejected`");
    expect(mdFile.content).toContain(reason);
    expect(mdFile.content).not.toContain("config_seq 1 → 2");
    expect(mdFile.content).not.toContain("Post-Apply Verification");
    const rejectionPhrase =
      "No configuration change was applied and no post-apply verification was performed (proposal rejected).";
    const occurrences = mdFile.content.split(rejectionPhrase).length - 1;
    expect(
      occurrences,
      `Expected deduplicated rejection explanation exactly once in Markdown export, found ${occurrences}`,
    ).toBe(1);
    expect(mdFile.content).toContain("Terminal (`diagnosed` / `proposal_rejected`)");
    expect(mdFile.content).not.toContain("Non-terminal or incomplete report");

    // Reload and confirm rejection persists.
    await page.reload();
    await unlockConsole(page, token);
    await expect(page.getByTestId("report-status-badge")).toContainText("Rejected — config unchanged");
    await expect(page.getByTestId("report-sequence-transition")).toContainText("unchanged (no apply)");

    tracker.assertClean();
  });

  test("reset and repeatability: repeats approved workflow independently with fresh generated IDs", async ({
    browser,
    baseURL,
  }) => {
    const safeBase = assertLoopbackDemoUrl(baseURL);
    resetManagedDemo(safeBase);
    const token = readOperatorToken();

    const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
    const page = await context.newPage();
    const tracker = createConsoleErrorTracker(page, token);
    try {
      const { runRef, proposalRef } = await runPresetToProposalReview(page, token, {
        captureWalkthrough: false,
      });
      await page.getByRole("button", { name: "Approve & Apply" }).click();
      await expect(page.getByRole("button", { name: /Open Report & Export/i })).toBeVisible();
      await page.getByRole("button", { name: /Open Report & Export/i }).click();
      await expect(page.getByTestId("report-status-badge")).toContainText("Verified resolution");
      await expect(page.getByTestId("report-sequence-transition")).toContainText("config_seq 1 → 2");

      const statusApi = await apiGetJson<ApiRunStatus>(
        safeBase,
        `/api/runs/${encodeURIComponent(runRef)}`,
        token,
      );
      const operationId = statusApi.operation_sequences?.operation_id ?? "";
      expect(operationId.length).toBeGreaterThan(0);

      if (firstApprovalIds) {
        expect(runRef).not.toBe(firstApprovalIds.runRef);
        expect(proposalRef).not.toBe(firstApprovalIds.proposalRef);
        expect(operationId).not.toBe(firstApprovalIds.operationId);
      }

      const dbRun = getRunDbEvidence(runRef);
      expect(dbRun.operations).toHaveLength(1);
      expect(dbRun.verifications).toHaveLength(1);
      expect(dbRun.verifications[0]?.passed).toBe(true);
      const dbSnap = getDemoDbSnapshot();
      expect(dbSnap.config_seq).toBe(2);
      expect(dbSnap.event_type).toBe("customer.updated");

      tracker.assertClean();
    } catch (err) {
      throw new Error(redactSecret(err instanceof Error ? err.message : String(err), token));
    } finally {
      await context.close();
    }
  });
});
