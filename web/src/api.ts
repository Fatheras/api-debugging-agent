import type {
  AnswerPayload,
  AnswerResponse,
  ApprovalPayload,
  ApprovalResponse,
  EvidenceResponse,
  EventsPageResponse,
  HealthReadyResponse,
  RunReportResponse,
  RunStatusResponse,
  StartRunPayload,
  StartRunResponse,
} from "./types";

export class ApiError extends Error {
  readonly status: number;
  readonly detail: string;

  constructor(status: number, detail: string) {
    super(`HTTP ${status}: ${detail}`);
    this.status = status;
    this.detail = detail;
  }
}

export function newRequestKey(prefix = "ui"): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return `${prefix}-${crypto.randomUUID()}`;
  }
  return `${prefix}-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
}

async function parseJsonSafe(response: Response): Promise<unknown> {
  const text = await response.text();
  if (!text) {
    return null;
  }
  try {
    return JSON.parse(text) as unknown;
  } catch {
    return null;
  }
}

async function requestJson<T>(
  path: string,
  options: {
    method?: "GET" | "POST";
    token?: string;
    idempotencyKey?: string;
    body?: unknown;
  } = {},
): Promise<T> {
  const headers: Record<string, string> = {};
  if (options.token) {
    headers.Authorization = `Bearer ${options.token}`;
  }
  if (options.idempotencyKey) {
    headers["Idempotency-Key"] = options.idempotencyKey;
  }
  if (options.body !== undefined) {
    headers["Content-Type"] = "application/json";
  }
  const response = await fetch(path, {
    method: options.method ?? "GET",
    headers,
    body: options.body !== undefined ? JSON.stringify(options.body) : undefined,
    cache: "no-store",
  });
  const payload = await parseJsonSafe(response);
  if (!response.ok) {
    const detail =
      payload && typeof payload === "object" && "detail" in payload && typeof payload.detail === "string"
        ? payload.detail
        : response.statusText || "REQUEST_FAILED";
    throw new ApiError(response.status, detail);
  }
  return payload as T;
}

export async function fetchHealthReady(): Promise<{ statusCode: number; body: HealthReadyResponse | null }> {
  const response = await fetch("/health/ready", { cache: "no-store" });
  const body = (await parseJsonSafe(response)) as HealthReadyResponse | null;
  return { statusCode: response.status, body };
}

export function startInvestigation(
  token: string,
  payload: StartRunPayload,
  idempotencyKey: string,
): Promise<StartRunResponse> {
  return requestJson<StartRunResponse>("/api/runs", {
    method: "POST",
    token,
    idempotencyKey,
    body: payload,
  });
}

export function fetchRunStatus(token: string, runRef: string): Promise<RunStatusResponse> {
  return requestJson<RunStatusResponse>(`/api/runs/${encodeURIComponent(runRef)}`, { token });
}

export function fetchRunEvents(
  token: string,
  runRef: string,
  after: number,
  limit = 25,
): Promise<EventsPageResponse> {
  const params = new URLSearchParams({ after: String(after), limit: String(limit) });
  return requestJson<EventsPageResponse>(`/api/runs/${encodeURIComponent(runRef)}/events?${params}`, {
    token,
  });
}

export function submitClarificationAnswer(
  token: string,
  runRef: string,
  payload: AnswerPayload,
  idempotencyKey: string,
): Promise<AnswerResponse> {
  return requestJson<AnswerResponse>(`/api/runs/${encodeURIComponent(runRef)}/answers`, {
    method: "POST",
    token,
    idempotencyKey,
    body: payload,
  });
}

export function submitProposalDecision(
  token: string,
  runRef: string,
  payload: ApprovalPayload,
  idempotencyKey: string,
): Promise<ApprovalResponse> {
  return requestJson<ApprovalResponse>(`/api/runs/${encodeURIComponent(runRef)}/approvals`, {
    method: "POST",
    token,
    idempotencyKey,
    body: payload,
  });
}

export function fetchRunReport(token: string, runRef: string): Promise<RunReportResponse> {
  return requestJson<RunReportResponse>(`/api/runs/${encodeURIComponent(runRef)}/report`, { token });
}

export function fetchEvidenceArtifact(token: string, artifactId: string): Promise<EvidenceResponse> {
  return requestJson<EvidenceResponse>(`/api/evidence/${encodeURIComponent(artifactId)}`, { token });
}
