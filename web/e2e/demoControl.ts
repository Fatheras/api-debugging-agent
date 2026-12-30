import { execFileSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { expect, type Page } from "@playwright/test";

export const REPO_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..");
export const DEMO_SCRIPT = path.join(REPO_ROOT, "scripts", "demo.sh");
export const DEMO_STATE_FILE = path.join(REPO_ROOT, ".cache", "managed-demo", "state.json");
export const EVIDENCE_ROOT = path.join(REPO_ROOT, ".cache", "browser-evidence");

export const DEMO_PROJECT = "api-debugger-managed-demo";
export const DEMO_PG_CONTAINER = "api-debugger-managed-demo-postgres-1";
export const DEMO_WORKER_CONTAINER = "api-debugger-managed-demo-worker-1";
export const EXPECTED_BASE_URL = "http://127.0.0.1:8000";

export const INSPECTION_VIEWPORTS = [
  { name: "1366x768", width: 1366, height: 768 },
  { name: "1440x900", width: 1440, height: 900 },
] as const;

export function assertLoopbackDemoUrl(rawUrl: string | undefined): string {
  const value = (rawUrl ?? EXPECTED_BASE_URL).trim();
  let parsed: URL;
  try {
    parsed = new URL(value);
  } catch {
    throw new Error(`Invalid E2E_BASE_URL: expected ${EXPECTED_BASE_URL}`);
  }
  if (
    parsed.protocol !== "http:" ||
    parsed.hostname !== "127.0.0.1" ||
    parsed.port !== "8000" ||
    (parsed.pathname !== "/" && parsed.pathname !== "") ||
    parsed.search !== "" ||
    parsed.hash !== "" ||
    parsed.username !== "" ||
    parsed.password !== ""
  ) {
    throw new Error(
      `Refusing non-managed-demo target URL. Expected ${EXPECTED_BASE_URL} (loopback HTTP port 8000).`,
    );
  }
  return EXPECTED_BASE_URL;
}

export function assertResetAllowed(): void {
  if (process.env.E2E_ALLOW_RESET !== "1") {
    throw new Error(
      "Refusing destructive managed-demo reset without E2E_ALLOW_RESET=1. " +
        "Use `pnpm --dir web test:e2e` for non-destructive checks, or " +
        "`pnpm --dir web test:e2e:reset` to explicitly enable isolated demo resets.",
    );
  }
}

export function redactSecret(text: string, secret: string): string {
  if (!secret) {
    return text;
  }
  return text.split(secret).join("[REDACTED]");
}

export function ensureEvidenceDir(subDir = ""): string {
  const target = subDir ? path.join(EVIDENCE_ROOT, subDir) : EVIDENCE_ROOT;
  for (const candidate of [EVIDENCE_ROOT, target]) {
    if (fs.existsSync(candidate)) {
      const stat = fs.lstatSync(candidate);
      if (stat.isSymbolicLink() || !stat.isDirectory()) {
        throw new Error(`Evidence path is not a regular directory: ${candidate}`);
      }
    } else {
      fs.mkdirSync(candidate, { recursive: true, mode: 0o700 });
    }
  }
  return target;
}

export function readOperatorToken(): string {
  if (!fs.existsSync(DEMO_STATE_FILE)) {
    throw new Error(
      `Managed demo state file not found at ${DEMO_STATE_FILE}. Run ./scripts/demo.sh up first.`,
    );
  }
  const stat = fs.lstatSync(DEMO_STATE_FILE);
  if (stat.isSymbolicLink() || !stat.isFile()) {
    throw new Error("Refusing non-regular or symlinked managed-demo state file.");
  }
  const parsed = JSON.parse(fs.readFileSync(DEMO_STATE_FILE, "utf8")) as Record<string, unknown>;
  const token = parsed.app_operator_credential;
  if (typeof token !== "string" || !token.trim() || !/^[\x20-\x7E]+$/.test(token)) {
    throw new Error("Managed demo state file does not contain a valid app_operator_credential.");
  }
  return token;
}

export interface DemoStatusReport {
  raw: string;
  seedSeq: number | null;
  seedEventType: string | null;
}

export function assertManagedDemoReady(): DemoStatusReport {
  let output: string;
  try {
    output = execFileSync(DEMO_SCRIPT, ["status"], {
      cwd: REPO_ROOT,
      encoding: "utf8",
      stdio: ["ignore", "pipe", "pipe"],
      timeout: 30_000,
    });
  } catch (err) {
    const details = err as { status?: number; stdout?: string; stderr?: string };
    throw new Error(
      `Managed demo is not ready (exit ${details.status ?? "unknown"}): ${details.stdout ?? ""}${details.stderr ?? ""}`.trim(),
    );
  }

  const requiredLines = [
    "Status: ready",
    `project:    ${DEMO_PROJECT}`,
    "ownership:  passed",
    "ports:      passed",
    "postgres:   running=true, db=passed",
    "mcp:        running=true, check=passed",
    "api:        running=true, ready=passed",
    "console_ui: passed",
    "worker:     running=true, ready=passed",
  ];
  for (const line of requiredLines) {
    if (!output.includes(line)) {
      throw new Error(`Managed demo readiness output missing "${line}".\n${output}`);
    }
  }

  // Confirm the live worker container runs strictly in stub mode with local artifacts.
  const workerRaw = execFileSync("docker", ["inspect", DEMO_WORKER_CONTAINER], {
    cwd: REPO_ROOT,
    encoding: "utf8",
    stdio: ["ignore", "pipe", "pipe"],
    timeout: 15_000,
  });
  const workers = JSON.parse(workerRaw) as Array<{
    Config?: { Labels?: Record<string, string>; Env?: string[] };
    State?: { Running?: boolean };
  }>;
  const worker = workers[0];
  if (!worker || worker.State?.Running !== true) {
    throw new Error("Managed demo worker container is not running.");
  }
  const labels = worker.Config?.Labels ?? {};
  if (
    labels["com.docker.compose.project"] !== DEMO_PROJECT ||
    labels["com.api-debugger.demo.managed"] !== "true" ||
    labels["com.api-debugger.demo.project"] !== DEMO_PROJECT
  ) {
    throw new Error("Managed demo worker container ownership labels did not match.");
  }
  const envMap = new Map<string, string>();
  for (const entry of worker.Config?.Env ?? []) {
    const idx = entry.indexOf("=");
    if (idx > 0) {
      const key = entry.slice(0, idx);
      if (key === "AGENT_MODE" || key === "ARTIFACT_BACKEND") {
        envMap.set(key, entry.slice(idx + 1));
      }
    }
  }
  if (envMap.get("AGENT_MODE") !== "stub") {
    throw new Error(
      `Refusing E2E run: worker AGENT_MODE must be "stub" (observed "${envMap.get("AGENT_MODE") ?? "missing"}").`,
    );
  }
  if (envMap.get("ARTIFACT_BACKEND") !== "local") {
    throw new Error(
      `Refusing E2E run: worker ARTIFACT_BACKEND must be "local" (observed "${envMap.get("ARTIFACT_BACKEND") ?? "missing"}").`,
    );
  }

  const seedMatch = /seed:\s+seq=(\d+),\s+event_type=([a-z.]+)/.exec(output);
  return {
    raw: output,
    seedSeq: seedMatch ? Number(seedMatch[1]) : null,
    seedEventType: seedMatch ? (seedMatch[2] ?? null) : null,
  };
}

export function queryDemoDbJson<T>(sqlQuery: string): T {
  // Always assert ownership before running read-only SQL against the demo container.
  const inspectRaw = execFileSync(
    "docker",
    [
      "inspect",
      "--format",
      "{{index .Config.Labels \"com.docker.compose.project\"}}|{{index .Config.Labels \"com.api-debugger.demo.managed\"}}|{{.State.Running}}",
      DEMO_PG_CONTAINER,
    ],
    {
      cwd: REPO_ROOT,
      encoding: "utf8",
      stdio: ["ignore", "pipe", "pipe"],
      timeout: 15_000,
    },
  ).trim();
  if (inspectRaw !== `${DEMO_PROJECT}|true|true`) {
    throw new Error(`Managed demo PostgreSQL container ownership check failed: ${inspectRaw}`);
  }

  const out = execFileSync(
    "docker",
    [
      "exec",
      "-i",
      DEMO_PG_CONTAINER,
      "psql",
      "-X",
      "-q",
      "-v",
      "ON_ERROR_STOP=1",
      "-U",
      "checkpoint",
      "-d",
      "checkpoint_probe",
      "-At",
    ],
    {
      cwd: REPO_ROOT,
      input: `SET default_transaction_read_only = on;\n${sqlQuery}\n`,
      encoding: "utf8",
      stdio: ["pipe", "pipe", "pipe"],
      timeout: 15_000,
    },
  ).trim();

  if (!out) {
    throw new Error("Read-only demo DB query returned empty output.");
  }
  // psql emits "SET" if command tags are printed; -At suppresses tags in most versions, but guard explicitly.
  const lines = out.split(/\r?\n/).filter((line) => line !== "SET" && line.length > 0);
  const payload = lines[lines.length - 1];
  if (!payload) {
    throw new Error("Read-only demo DB query produced no JSON line.");
  }
  return JSON.parse(payload) as T;
}

export interface DemoDbSnapshot {
  config_seq: number;
  event_type: string;
  config_revision: string;
  revisions: Array<{ config_seq: number; config_revision: string; event_type: string }>;
  runs: number;
  proposals: number;
  approvals: number;
  operations: number;
  verifications: number;
  active_jobs: number;
  active_operations: number;
}

export function getDemoDbSnapshot(): DemoDbSnapshot {
  return queryDemoDbJson<DemoDbSnapshot>(`
    SELECT json_build_object(
      'config_seq', (SELECT config_seq::int FROM app.integrations WHERE integration_ref = 'lab-demo'),
      'event_type', (SELECT config->>'event_type' FROM app.integrations WHERE integration_ref = 'lab-demo'),
      'config_revision', (SELECT config_revision FROM app.integrations WHERE integration_ref = 'lab-demo'),
      'revisions', COALESCE(
        (SELECT json_agg(json_build_object(
          'config_seq', config_seq::int,
          'config_revision', config_revision,
          'event_type', config->>'event_type'
        ) ORDER BY config_seq)
        FROM app.integration_revisions WHERE integration_ref = 'lab-demo'),
        '[]'::json
      ),
      'runs', (SELECT count(*)::int FROM app.runs),
      'proposals', (SELECT count(*)::int FROM app.proposals),
      'approvals', (SELECT count(*)::int FROM app.approvals),
      'operations', (SELECT count(*)::int FROM app.operations),
      'verifications', (SELECT count(*)::int FROM app.verification_results),
      'active_jobs', (SELECT count(*)::int FROM app.jobs WHERE status IN ('queued', 'claimed') OR recovery_error IS NOT NULL),
      'active_operations', (SELECT count(*)::int FROM app.operations WHERE status IN ('pending', 'applied_pending_verification'))
    );
  `);
}

export interface RunDbEvidence {
  run_status: string;
  terminal_reason: string;
  agent_backend: string | null;
  model_id: string;
  resolved_revision: string | null;
  operations: Array<{
    operation_id: string;
    status: string;
    previous_seq: number | null;
    applied_seq: number | null;
    restored_seq: number | null;
    applied_revision: string | null;
  }>;
  verifications: Array<{
    verification_ref: string;
    operation_id: string;
    passed: boolean;
    verified_revision: string;
    restore_outcome: string;
    http_attempts: number;
  }>;
  approvals: Array<{
    approval_ref: string;
    decision: string;
    reason: string | null;
  }>;
}

export function getRunDbEvidence(runRef: string): RunDbEvidence {
  if (!/^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$/.test(runRef)) {
    throw new Error(`Unsafe runRef format: ${runRef}`);
  }
  return queryDemoDbJson<RunDbEvidence>(`
    SELECT json_build_object(
      'run_status', r.status,
      'terminal_reason', r.terminal_reason,
      'agent_backend', r.agent_backend,
      'model_id', r.model_id,
      'resolved_revision', r.resolved_revision,
      'operations', COALESCE(
        (SELECT json_agg(json_build_object(
          'operation_id', o.operation_id,
          'status', o.status,
          'previous_seq', o.previous_seq::int,
          'applied_seq', o.applied_seq::int,
          'restored_seq', o.restored_seq::int,
          'applied_revision', o.applied_revision
        ) ORDER BY o.created_at)
        FROM app.operations o WHERE o.run_ref = r.run_ref),
        '[]'::json
      ),
      'verifications', COALESCE(
        (SELECT json_agg(json_build_object(
          'verification_ref', v.verification_ref,
          'operation_id', v.operation_id,
          'passed', v.passed,
          'verified_revision', v.verified_revision,
          'restore_outcome', v.restore_outcome,
          'http_attempts', v.http_attempts::int
        ) ORDER BY v.verified_at)
        FROM app.verification_results v WHERE v.run_ref = r.run_ref),
        '[]'::json
      ),
      'approvals', COALESCE(
        (SELECT json_agg(json_build_object(
          'approval_ref', a.approval_ref,
          'decision', a.decision,
          'reason', a.reason
        ) ORDER BY a.decided_at)
        FROM app.approvals a
        JOIN app.proposals p ON p.proposal_ref = a.proposal_ref AND p.proposal_revision = a.proposal_revision
        WHERE p.run_ref = r.run_ref),
        '[]'::json
      )
    )
    FROM app.runs r
    WHERE r.run_ref = '${runRef}';
  `);
}

export async function waitForNoActiveJobs(timeoutMs = 30_000): Promise<void> {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const snap = getDemoDbSnapshot();
    if (snap.active_jobs === 0 && snap.active_operations === 0) {
      return;
    }
    await new Promise((resolve) => setTimeout(resolve, 250));
  }
  const finalSnap = getDemoDbSnapshot();
  throw new Error(
    `Timed out waiting for idle managed demo (active_jobs=${finalSnap.active_jobs}, active_operations=${finalSnap.active_operations}).`,
  );
}

export function resetManagedDemo(baseUrl: string | undefined): DemoDbSnapshot {
  assertResetAllowed();
  assertLoopbackDemoUrl(baseUrl);
  assertManagedDemoReady();

  const before = getDemoDbSnapshot();
  if (before.active_jobs > 0 || before.active_operations > 0) {
    throw new Error(
      `Refusing reset: active work detected (active_jobs=${before.active_jobs}, active_operations=${before.active_operations}).`,
    );
  }

  const output = execFileSync(DEMO_SCRIPT, ["reset"], {
    cwd: REPO_ROOT,
    encoding: "utf8",
    stdio: ["ignore", "pipe", "pipe"],
    timeout: 180_000,
  });
  if (!output.includes("READY")) {
    throw new Error(`Managed demo reset did not report READY.\n${output}`);
  }

  const status = assertManagedDemoReady();
  expect(status.seedSeq).toBe(1);
  expect(status.seedEventType).toBe("customer.created");

  const snap = getDemoDbSnapshot();
  expect(snap.config_seq).toBe(1);
  expect(snap.event_type).toBe("customer.created");
  expect(snap.runs).toBe(0);
  expect(snap.operations).toBe(0);
  expect(snap.verifications).toBe(0);
  expect(snap.active_jobs).toBe(0);
  expect(snap.active_operations).toBe(0);
  return snap;
}

export async function apiGetJson<T>(baseUrl: string, apiPath: string, token: string): Promise<T> {
  const safeBase = assertLoopbackDemoUrl(baseUrl);
  const response = await fetch(`${safeBase}${apiPath}`, {
    method: "GET",
    headers: {
      Authorization: `Bearer ${token}`,
      "Cache-Control": "no-store",
    },
  });
  if (!response.ok) {
    throw new Error(`Trusted GET ${apiPath} failed with HTTP ${response.status}.`);
  }
  return (await response.json()) as T;
}

export async function unlockConsole(page: Page, token: string): Promise<void> {
  const input = page.getByLabel("Operator Bearer Credential");
  await expect(input).toBeVisible();
  try {
    await input.fill(token);
    await page.getByRole("button", { name: "Unlock Console", exact: true }).click();
    // Use locator.waitFor (not expect() matchers) while the token may still be mounted,
    // because Playwright 1.66 matcher failures attach ARIA snapshots that include password
    // input values in plaintext inside error-context.md.
    await page.getByText("Credential active").waitFor({ state: "visible", timeout: 15_000 });
    await input.waitFor({ state: "detached", timeout: 5_000 });
  } catch (err) {
    // Scrub the credential input defensively if unlock failed before React unmounted it.
    if ((await input.count()) > 0) {
      await input.fill("").catch(() => undefined);
    }
    const msg = err instanceof Error ? err.message : String(err);
    throw new Error(redactSecret(msg, token));
  }
  await expect(input).toHaveCount(0);
  const storageKeys = await page.evaluate(() => ({
    local: Object.keys(window.localStorage),
    session: Object.keys(window.sessionStorage),
  }));
  expect(storageKeys.local).toEqual([]);
  expect(storageKeys.session).toEqual([]);
}

export interface ConsoleTracker {
  errors: string[];
  assertClean: () => void;
}

export function createConsoleErrorTracker(
  page: Page,
  token: string,
  allowedConsolePatterns: RegExp[] = [],
): ConsoleTracker {
  const errors: string[] = [];
  page.on("pageerror", (err) => {
    errors.push(`pageerror: ${redactSecret(err.message, token)}`);
  });
  page.on("console", (msg) => {
    if (msg.type() !== "error") {
      return;
    }
    const text = redactSecret(msg.text(), token);
    if (allowedConsolePatterns.some((pattern) => pattern.test(text))) {
      return;
    }
    errors.push(`console.error: ${text}`);
  });
  return {
    errors,
    assertClean: () => {
      expect(errors, `Unexpected browser errors:\n${errors.join("\n")}`).toEqual([]);
    },
  };
}

export async function assertResponsiveAndAccessible(
  page: Page,
  label: string,
  token: string,
  { captureScreenshots = false }: { captureScreenshots?: boolean } = {},
): Promise<void> {
  const original = page.viewportSize() ?? { width: 1440, height: 900 };
  for (const vp of INSPECTION_VIEWPORTS) {
    await page.setViewportSize({ width: vp.width, height: vp.height });
    const audit = await page.evaluate(() => {
      const scrollWidth = document.documentElement.scrollWidth;
      const innerWidth = window.innerWidth;
      const overflowPx = scrollWidth - innerWidth;

      const unnamedControls: string[] = [];
      for (const el of Array.from(document.querySelectorAll("button, a[href], input, select, textarea"))) {
        const html = el as HTMLElement;
        const style = window.getComputedStyle(html);
        if (style.display === "none" || style.visibility === "hidden" || html.getAttribute("aria-hidden") === "true") {
          continue;
        }
        const rect = html.getBoundingClientRect();
        if (rect.width === 0 && rect.height === 0) {
          continue;
        }
        const ariaLabel = html.getAttribute("aria-label")?.trim() ?? "";
        const text = (html.textContent ?? "").trim();
        const id = html.getAttribute("id");
        const linkedLabel = id ? document.querySelector(`label[for="${CSS.escape(id)}"]`)?.textContent?.trim() ?? "" : "";
        const wrappingLabel = html.closest("label")?.textContent?.trim() ?? "";
        if (!ariaLabel && !text && !linkedLabel && !wrappingLabel) {
          unnamedControls.push(`${el.tagName.toLowerCase()}#${id ?? ""}`);
        }
      }

      const clippedOutsideCards: string[] = [];
      for (const el of Array.from(
        document.querySelectorAll(".card h2, .card h3, .pill, .diff-val, .trial-leg-card, .stepper-item, .btn"),
      )) {
        const html = el as HTMLElement;
        const style = window.getComputedStyle(html);
        if (style.display === "none" || style.visibility === "hidden") {
          continue;
        }
        const rect = html.getBoundingClientRect();
        if (rect.width === 0 || rect.height === 0) {
          continue;
        }
        if (rect.right > innerWidth + 2 || rect.left < -2) {
          clippedOutsideCards.push(`${html.className || html.tagName} (left=${Math.round(rect.left)}, right=${Math.round(rect.right)}, vw=${innerWidth})`);
        }
      }

      // Check overlapping sibling header/tab buttons.
      const overlaps: string[] = [];
      const tabButtons = Array.from(document.querySelectorAll(".view-tabs .tab-btn")).map((b) =>
        b.getBoundingClientRect(),
      );
      for (let i = 0; i < tabButtons.length; i += 1) {
        for (let j = i + 1; j < tabButtons.length; j += 1) {
          const a = tabButtons[i]!;
          const b = tabButtons[j]!;
          const xOverlap = Math.min(a.right, b.right) - Math.max(a.left, b.left);
          const yOverlap = Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top);
          if (xOverlap > 1 && yOverlap > 1) {
            overlaps.push(`tab ${i} overlaps tab ${j}`);
          }
        }
      }

      return {
        overflowPx,
        scrollWidth,
        innerWidth,
        unnamedControls,
        clippedOutsideCards,
        overlaps,
      };
    });

    expect(
      audit.overflowPx,
      `${label} @ ${vp.name}: horizontal overflow detected (${audit.scrollWidth}px > ${audit.innerWidth}px)`,
    ).toBeLessThanOrEqual(1);
    expect(audit.unnamedControls, `${label} @ ${vp.name}: unnamed interactive controls`).toEqual([]);
    expect(audit.clippedOutsideCards, `${label} @ ${vp.name}: elements clipped outside viewport`).toEqual([]);
    expect(audit.overlaps, `${label} @ ${vp.name}: overlapping navigation tabs`).toEqual([]);

    // Exercise genuine keyboard focus modality via Tab rather than programmatic .focus() after mouse clicks.
    await page.keyboard.press("Tab");
    const kbFocus = await page.evaluate(() => {
      const el = document.activeElement as HTMLElement | null;
      if (!el || el === document.body) {
        return { ok: false, debug: "activeElement=body" };
      }
      const style = window.getComputedStyle(el);
      const hasOutline = style.outlineStyle !== "none" && parseFloat(style.outlineWidth) > 0;
      const hasShadow = style.boxShadow !== "none" && style.boxShadow !== "";
      return {
        ok: hasOutline || hasShadow,
        debug: `tag=${el.tagName.toLowerCase()} outline=${style.outlineStyle}/${style.outlineWidth} shadow=${style.boxShadow} focusVisible=${el.matches(":focus-visible")}`,
      };
    });
    expect(
      kbFocus.ok,
      `${label} @ ${vp.name}: keyboard focus indicator missing (${kbFocus.debug})`,
    ).toBe(true);

    if (captureScreenshots && process.env.E2E_CAPTURE_SCREENSHOTS === "1") {
      const dir = ensureEvidenceDir("responsive");
      const safeLabel = label.replace(/[^a-z0-9-]+/gi, "-").toLowerCase();
      await page.screenshot({
        path: path.join(dir, `${safeLabel}-${vp.name}.png`),
        fullPage: false,
      });
    }
  }
  await page.setViewportSize(original);

  // Confirm the active token value never leaks into visible page text.
  const bodyText = await page.evaluate(() => document.body.innerText);
  expect(bodyText.includes(token), `${label}: operator credential leaked into visible text`).toBe(false);
}

export async function waitForRunArtifactsLoaded(page: Page): Promise<void> {
  await expect(page.getByText("Loading observation…")).toHaveCount(0);
  await expect(page.getByText("Loading documentation excerpt…")).toHaveCount(0);
  await expect(page.getByText("Loading detailed four-leg trial evidence…")).toHaveCount(0);
}
