import { expect, test, type Page, type Route } from "@playwright/test";
import {
  apiGetJson,
  assertLoopbackDemoUrl,
  assertManagedDemoReady,
  assertResetAllowed,
  createConsoleErrorTracker,
  getDemoDbSnapshot,
  readOperatorToken,
  resetManagedDemo,
  unlockConsole,
  waitForNoActiveJobs,
} from "./demoControl";

interface Deferred {
  promise: Promise<void>;
  resolve: () => void;
}

function createDeferred(): Deferred {
  let resolve!: () => void;
  const promise = new Promise<void>((res) => {
    resolve = res;
  });
  return { promise, resolve };
}

async function seedClarificationRunViaApi(baseUrl: string, token: string): Promise<string> {
  const startRes = await fetch(`${baseUrl}/api/runs`, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${token}`,
      "Content-Type": "application/json",
      "Idempotency-Key": `e2e-async-${crypto.randomUUID()}`,
    },
    body: JSON.stringify({
      symptom: "A customer event is missing from the sync.",
      integration_ref: "lab-demo",
      expected_event: null,
    }),
  });
  expect(startRes.status).toBe(202);
  const startBody = (await startRes.json()) as { run_ref: string };
  const runRef = startBody.run_ref;

  // Poll condition-based until the real worker reaches clarification_required.
  await expect
    .poll(
      async () => {
        const status = await apiGetJson<{ status: string }>(
          baseUrl,
          `/api/runs/${encodeURIComponent(runRef)}`,
          token,
        );
        return status.status;
      },
      { timeout: 30_000 },
    )
    .toBe("clarification_required");
  return runRef;
}

async function seedProposalRunViaApi(baseUrl: string, token: string): Promise<{ runRef: string; proposalRef: string }> {
  const runRef = await seedClarificationRunViaApi(baseUrl, token);
  const status = await apiGetJson<{ clarification: { question_id: string } }>(
    baseUrl,
    `/api/runs/${encodeURIComponent(runRef)}`,
    token,
  );
  const answerRes = await fetch(`${baseUrl}/api/runs/${encodeURIComponent(runRef)}/answers`, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${token}`,
      "Content-Type": "application/json",
      "Idempotency-Key": `e2e-async-ans-${crypto.randomUUID()}`,
    },
    body: JSON.stringify({
      question_id: status.clarification.question_id,
      event: "customer.updated",
    }),
  });
  expect(answerRes.status).toBe(202);

  await expect
    .poll(
      async () => {
        const current = await apiGetJson<{ status: string }>(
          baseUrl,
          `/api/runs/${encodeURIComponent(runRef)}`,
          token,
        );
        return current.status;
      },
      { timeout: 45_000 },
    )
    .toBe("candidate_ready_for_review");

  const ready = await apiGetJson<{ proposal: { proposal_ref: string } }>(
    baseUrl,
    `/api/runs/${encodeURIComponent(runRef)}`,
    token,
  );
  return { runRef, proposalRef: ready.proposal.proposal_ref };
}

async function flushUiFrames(page: Page): Promise<void> {
  await page.evaluate(
    () =>
      new Promise<void>((resolve) => {
        window.requestAnimationFrame(() => window.requestAnimationFrame(() => resolve()));
      }),
  );
}

async function ensureAsyncTestPrerequisites(
  baseUrl: string | undefined,
  { forceReset = false }: { forceReset?: boolean } = {},
): Promise<string> {
  assertResetAllowed();
  const safeBase = assertLoopbackDemoUrl(baseUrl);
  assertManagedDemoReady();
  await waitForNoActiveJobs();
  const snap = getDemoDbSnapshot();
  if (forceReset || snap.config_seq !== 1 || snap.event_type !== "customer.created") {
    resetManagedDemo(safeBase);
  }
  return safeBase;
}

async function openRunByRef(
  page: Page,
  runRef: string,
  view: "review" | "timeline",
  expectedProposalRef?: string,
): Promise<void> {
  await page.getByRole("button", { name: "1. Start Investigation", exact: true }).click();
  await page.getByLabel("Run reference").fill(runRef);
  await page.locator("aside form").getByRole("button", { name: "Open", exact: true }).click();
  await expect(page).toHaveURL(new RegExp(`/runs/${encodeURIComponent(runRef)}`));
  if (view === "review") {
    await page.getByRole("button", { name: /^3\. Review Change/i }).click();
    await expect(page).toHaveURL(new RegExp(`/runs/${encodeURIComponent(runRef)}\\?view=review`));
    await expect(page.getByTestId("review-status-badge")).toBeVisible();
    if (expectedProposalRef) {
      await expect(page.locator(".diff-meta")).toContainText(expectedProposalRef);
    }
  } else {
    await expect(page.getByTestId("run-status-badge")).toBeVisible();
    await expect(page.locator(".meta-row").first()).toContainText(runRef);
  }
}

test.describe.serial("controlled async response race regressions", () => {
  test.beforeAll(() => {
    assertResetAllowed();
    assertLoopbackDemoUrl(process.env.E2E_BASE_URL);
  });
  test("delayed investigation-start response is ignored after clearing credential and starting a new session", async ({
    page,
    baseURL,
  }) => {
    const safeBase = await ensureAsyncTestPrerequisites(baseURL, { forceReset: true });
    const token = readOperatorToken();
    const tracker = createConsoleErrorTracker(page, token);

    const releaseStart = createDeferred();
    const startHit = createDeferred();
    let createdRunRef: string | null = null;

    await page.route("**/api/runs", async (route: Route) => {
      if (route.request().method() !== "POST") {
        await route.continue();
        return;
      }
      // Forward the real POST to the server so we also exercise genuine server-side mutation.
      const realResponse = await route.fetch();
      const bodyText = await realResponse.text();
      const parsed = JSON.parse(bodyText) as { run_ref?: string };
      createdRunRef = parsed.run_ref ?? null;
      startHit.resolve();
      await releaseStart.promise;
      await route.fulfill({ response: realResponse, body: bodyText });
    });

    await page.goto("/");
    await unlockConsole(page, token);
    await page.getByRole("button", { name: "Fill webhook demo", exact: true }).click();
    await page.locator("main").getByRole("button", { name: "Start Investigation", exact: true }).click();
    await startHit.promise;
    expect(createdRunRef).toMatch(/^run-/);

    // Clear credentials and establish a fresh session while the start response is still in flight.
    await page.getByRole("button", { name: "Clear session credential", exact: true }).click();
    await unlockConsole(page, token);
    await expect(page.getByText("No runs queued in this browser session yet.")).toBeVisible();

    // Release the obsolete start response and allow the browser to settle.
    const startResponseDone = page.waitForResponse(
      (res) => res.url().endsWith("/api/runs") && res.request().method() === "POST",
    );
    releaseStart.resolve();
    const delivered = await startResponseDone;
    expect(delivered.status()).toBe(202);
    await flushUiFrames(page);

    // Obsolete response must NOT navigate to the old run, repopulate history, or clear the new credential.
    await expect(page).toHaveURL(`${safeBase}/`);
    await expect(page.getByText("Credential active")).toBeVisible();
    await expect(page.getByText("No runs queued in this browser session yet.")).toBeVisible();
    await expect(page.getByText(createdRunRef!)).toHaveCount(0);

    // Acknowledge the real server-side mutation completed even though the stale browser response was ignored.
    await expect
      .poll(
        async () => {
          const s = await apiGetJson<{ status: string }>(
            safeBase,
            `/api/runs/${encodeURIComponent(createdRunRef!)}`,
            token,
          );
          return s.status;
        },
        { timeout: 30_000 },
      )
      .toBe("clarification_required");
    await waitForNoActiveJobs();
    await page.unroute("**/api/runs");
    tracker.assertClean();
  });

  test("delayed clarification response cannot leak stale conflict after switching runs or returning", async ({
    page,
    baseURL,
  }) => {
    const safeBase = await ensureAsyncTestPrerequisites(baseURL);
    const token = readOperatorToken();
    const tracker = createConsoleErrorTracker(page, token, [/status of 409/i]);

    const runA = await seedClarificationRunViaApi(safeBase, token);
    const runB = await seedClarificationRunViaApi(safeBase, token);

    const releaseAnswer = createDeferred();
    const answerHit = createDeferred();
    await page.route(`**/api/runs/${encodeURIComponent(runA)}/answers`, async (route: Route) => {
      answerHit.resolve();
      await releaseAnswer.promise;
      await route.fulfill({
        status: 409,
        contentType: "application/json",
        body: JSON.stringify({ detail: "STALE_QUESTION" }),
      });
    });

    await page.goto("/");
    await unlockConsole(page, token);
    await openRunByRef(page, runA, "timeline");
    await expect(page.getByTestId("clarification-question-id")).toBeVisible();
    await page.getByRole("radio", { name: /customer\.updated/i }).check();
    await page.getByRole("button", { name: "Submit Clarification", exact: true }).click();
    await answerHit.promise;

    // Switch Run A -> Run B -> back to Run A (increments runEpoch across intervening change).
    await openRunByRef(page, runB, "timeline");
    await expect(page.getByTestId("clarification-question-id")).toBeVisible();
    await openRunByRef(page, runA, "timeline");
    await expect(page.getByTestId("clarification-question-id")).toBeVisible();

    const answerResponseDone = page.waitForResponse(
      (res) => res.url().endsWith(`/api/runs/${encodeURIComponent(runA)}/answers`) && res.request().method() === "POST",
    );
    releaseAnswer.resolve();
    const delivered = await answerResponseDone;
    expect(delivered.status()).toBe(409);
    await flushUiFrames(page);

    // Stale 409 from the pre-switch epoch must NOT display a conflict banner or alter the active run.
    await expect(page.locator(".conflict-banner")).toHaveCount(0);
    await expect(page.getByText("STALE_QUESTION")).toHaveCount(0);
    await expect(page).toHaveURL(new RegExp(`/runs/${encodeURIComponent(runA)}`));
    await expect(page.getByText("Credential active")).toBeVisible();
    // Because the 409 was synthetic and unforwarded, server-side runA remains waiting.
    const serverRunA = await apiGetJson<{ status: string }>(
      safeBase,
      `/api/runs/${encodeURIComponent(runA)}`,
      token,
    );
    expect(serverRunA.status).toBe("clarification_required");

    await page.unroute(`**/api/runs/${encodeURIComponent(runA)}/answers`);
    await waitForNoActiveJobs();
    tracker.assertClean();
  });

  test("delayed approval/rejection response cannot corrupt new session or returned run context", async ({
    page,
    baseURL,
  }) => {
    const safeBase = await ensureAsyncTestPrerequisites(baseURL);
    const token = readOperatorToken();
    const tracker = createConsoleErrorTracker(page, token, [/status of 409/i, /status of 401/i]);

    const { runRef: runA, proposalRef: propA } = await seedProposalRunViaApi(safeBase, token);
    const { runRef: runB, proposalRef: propB } = await seedProposalRunViaApi(safeBase, token);

    // Case 1: switch Run A -> Run B -> Run A while approval 409 is in flight.
    const releaseFirst = createDeferred();
    const firstHit = createDeferred();
    let callCount = 0;
    await page.route(`**/api/runs/${encodeURIComponent(runA)}/approvals`, async (route: Route) => {
      callCount += 1;
      if (callCount === 1) {
        firstHit.resolve();
        await releaseFirst.promise;
        await route.fulfill({
          status: 409,
          contentType: "application/json",
          body: JSON.stringify({ detail: "STALE_REVIEW" }),
        });
        return;
      }
      await route.fulfill({
        status: 401,
        contentType: "application/json",
        body: JSON.stringify({ detail: "NOT_AUTHORIZED" }),
      });
    });

    await page.goto("/");
    await unlockConsole(page, token);
    await openRunByRef(page, runA, "review", propA);
    await page.getByRole("button", { name: "Reject Proposal", exact: true }).click();
    await firstHit.promise;

    await openRunByRef(page, runB, "review", propB);
    await openRunByRef(page, runA, "review", propA);
    await expect(page.getByTestId("review-status-badge")).toContainText("Candidate ready for review");

    const firstRespDone = page.waitForResponse(
      (res) => res.url().endsWith(`/api/runs/${encodeURIComponent(runA)}/approvals`) && res.request().method() === "POST",
    );
    releaseFirst.resolve();
    const firstDelivered = await firstRespDone;
    expect(firstDelivered.status()).toBe(409);
    await flushUiFrames(page);
    await expect(page.locator(".conflict-banner")).toHaveCount(0);
    await expect(page.getByText("STALE_REVIEW")).toHaveCount(0);
    await expect(page.getByText("Credential active")).toBeVisible();

    // Case 2: delayed 401 after clearing credentials and establishing a new session must not poison the new session.
    const releaseSecond = createDeferred();
    const secondHit = createDeferred();
    await page.unroute(`**/api/runs/${encodeURIComponent(runA)}/approvals`);
    await page.route(`**/api/runs/${encodeURIComponent(runA)}/approvals`, async (route: Route) => {
      secondHit.resolve();
      await releaseSecond.promise;
      await route.fulfill({
        status: 401,
        contentType: "application/json",
        body: JSON.stringify({ detail: "NOT_AUTHORIZED" }),
      });
    });

    await page.getByRole("button", { name: "Approve & Apply", exact: true }).click();
    await secondHit.promise;
    await page.getByRole("button", { name: "Clear session credential", exact: true }).click();
    await unlockConsole(page, token);

    const secondRespDone = page.waitForResponse(
      (res) => res.url().endsWith(`/api/runs/${encodeURIComponent(runA)}/approvals`) && res.request().method() === "POST",
    );
    releaseSecond.resolve();
    const secondDelivered = await secondRespDone;
    expect(secondDelivered.status()).toBe(401);
    await flushUiFrames(page);
    await expect(page).toHaveURL(`${safeBase}/`);
    await expect(page.getByText("Credential active")).toBeVisible();
    await expect(page.getByText("HTTP 401 NOT_AUTHORIZED")).toHaveCount(0);

    const serverRunA = await apiGetJson<{ status: string }>(
      safeBase,
      `/api/runs/${encodeURIComponent(runA)}`,
      token,
    );
    expect(serverRunA.status).toBe("candidate_ready_for_review");

    await page.unroute(`**/api/runs/${encodeURIComponent(runA)}/approvals`);
    await waitForNoActiveJobs();
    tracker.assertClean();
  });
});
