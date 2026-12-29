import { useEffect, useRef, useState } from "react";
import { ApiError, newRequestKey, startInvestigation } from "../api";
import { isCurrentSession } from "../asyncGuards";
import type { EventType, StartRunPayload } from "../types";

interface StartViewProps {
  token: string;
  sessionEpoch: number;
  sessionRuns: Array<{ runRef: string; integrationRef: string; symptom: string }>;
  onStarted: (
    runRef: string,
    integrationRef: string,
    symptom: string,
    reused: boolean,
    originSessionEpoch: number,
  ) => void;
  onOpenExistingRun: (runRef: string) => void;
  onUnauthorized: (originSessionEpoch: number) => void;
}

const DEMO_SYMPTOM = "A customer event is missing from the sync.";

export function StartView({
  token,
  sessionEpoch,
  sessionRuns,
  onStarted,
  onOpenExistingRun,
  onUnauthorized,
}: StartViewProps) {
  const [integrationRef, setIntegrationRef] = useState("lab-demo");
  const [symptom, setSymptom] = useState("");
  const [expectedEventChoice, setExpectedEventChoice] = useState<"unspecified" | EventType>("unspecified");
  const [openRunInput, setOpenRunInput] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [lastKeyUsed, setLastKeyUsed] = useState<string | null>(null);
  const [canRetrySameKey, setCanRetrySameKey] = useState(false);

  const pendingDraftRef = useRef<{ signature: string; key: string; payload: StartRunPayload } | null>(null);
  const inFlightRef = useRef(false);
  const currentSessionRef = useRef({ sessionEpoch, hasToken: Boolean(token) });
  const mountedRef = useRef(true);

  currentSessionRef.current = { sessionEpoch, hasToken: Boolean(token) };

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const buildPayload = (): StartRunPayload => ({
    symptom: symptom.trim(),
    integration_ref: integrationRef.trim() || null,
    expected_event: expectedEventChoice === "unspecified" ? null : expectedEventChoice,
  });

  const submitPayload = async (payload: StartRunPayload, forcedKey?: string) => {
    if (inFlightRef.current) {
      return;
    }
    if (!token) {
      setError("Enter an operator bearer credential above before starting an investigation.");
      return;
    }
    if (!payload.symptom) {
      setError("Describe the customer-visible symptom before starting.");
      return;
    }
    const signature = JSON.stringify(payload);
    let requestKey = forcedKey;
    if (!requestKey) {
      if (pendingDraftRef.current && pendingDraftRef.current.signature === signature) {
        requestKey = pendingDraftRef.current.key;
      } else {
        requestKey = newRequestKey("start");
        pendingDraftRef.current = { signature, key: requestKey, payload };
      }
    }

    const originSession = { sessionEpoch, hasToken: Boolean(token) };
    const isStillValid = () =>
      mountedRef.current && isCurrentSession(originSession, currentSessionRef.current);

    inFlightRef.current = true;
    setLastKeyUsed(requestKey);
    setSubmitting(true);
    setError(null);
    setCanRetrySameKey(false);
    try {
      const response = await startInvestigation(token, payload, requestKey);
      if (!isStillValid()) {
        return;
      }
      pendingDraftRef.current = null;
      onStarted(
        response.run_ref,
        payload.integration_ref ?? "lab-demo",
        payload.symptom,
        response.reused,
        originSession.sessionEpoch,
      );
    } catch (err) {
      if (!isStillValid()) {
        return;
      }
      if (err instanceof ApiError) {
        if (err.status === 401) {
          onUnauthorized(originSession.sessionEpoch);
          setError("HTTP 401 NOT_AUTHORIZED — verify your operator bearer credential.");
        } else if (err.status === 403) {
          pendingDraftRef.current = null;
          setError(`HTTP 403 (${err.detail}) — this operator scope is not authorized to start this integration.`);
        } else if (err.status === 409) {
          setError(`HTTP 409 (${err.detail}) — request key conflicted with a different payload.`);
        } else if (err.status >= 500) {
          setCanRetrySameKey(true);
          setError(`HTTP ${err.status} (${err.detail}) — retry will reuse the same request key and payload.`);
        } else {
          setError(`HTTP ${err.status} (${err.detail}) — review the request fields before retrying.`);
        }
      } else {
        setCanRetrySameKey(true);
        setError("Network error while queueing run — retrying will reuse the same request key and payload.");
      }
    } finally {
      if (isStillValid()) {
        inFlightRef.current = false;
        setSubmitting(false);
      }
    }
  };

  const handleStart = async (event: React.FormEvent) => {
    event.preventDefault();
    await submitPayload(buildPayload());
  };

  const handleRetry = async () => {
    const pending = pendingDraftRef.current;
    if (!pending) {
      return;
    }
    await submitPayload(pending.payload, pending.key);
  };

  const handleOpenExisting = (event: React.FormEvent) => {
    event.preventDefault();
    const trimmed = openRunInput.trim();
    if (!trimmed) {
      return;
    }
    onOpenExistingRun(trimmed);
  };

  return (
    <div className="view-grid start-grid">
      <section className="card">
        <div className="card-header">
          <div>
            <h2>1. Start Investigation</h2>
            <p className="muted small">
              Queue a durable investigation in the local synthetic lab. The claiming worker selects and pins the
              decision backend (<code className="mono">stub</code> or <code className="mono">live</code>) when it
              starts the run.
            </p>
          </div>
          <button
            type="button"
            className="btn btn-secondary btn-sm"
            disabled={submitting}
            onClick={() => {
              setIntegrationRef("lab-demo");
              setSymptom(DEMO_SYMPTOM);
              setExpectedEventChoice("unspecified");
              setError(null);
              setCanRetrySameKey(false);
            }}
          >
            Fill webhook demo
          </button>
        </div>

        <form onSubmit={handleStart} className="stack-form">
          <div className="field">
            <label htmlFor="integration-ref-input" className="field-label">
              Seeded Integration (<code className="mono">integration_ref</code>)
            </label>
            <input
              id="integration-ref-input"
              type="text"
              value={integrationRef}
              onChange={(e) => setIntegrationRef(e.target.value)}
              placeholder="lab-demo"
              disabled={!token || submitting}
            />
            <span className="field-help">
              Default local demo target is <code className="mono">lab-demo</code> (<code className="mono">events</code>{" "}
              fixture). Syncs can finish successfully even when the subscribed event topic misses changes.
            </span>
          </div>

          <div className="field">
            <label htmlFor="symptom-input" className="field-label">
              Customer-visible symptom
            </label>
            <textarea
              id="symptom-input"
              rows={3}
              maxLength={2000}
              value={symptom}
              onChange={(e) => setSymptom(e.target.value)}
              placeholder="A customer event is missing from the sync."
              disabled={!token || submitting}
            />
            <span className="field-help">
              Leave the event topic unspecified to see how the console pauses and asks the operator for business intent
              instead of guessing between valid topics.
            </span>
          </div>

          <div className="field">
            <label htmlFor="expected-event-select" className="field-label">
              Expected Event (<code className="mono">expected_event</code>)
            </label>
            <select
              id="expected-event-select"
              value={expectedEventChoice}
              onChange={(e) => setExpectedEventChoice(e.target.value as "unspecified" | EventType)}
              disabled={!token || submitting}
            >
              <option value="unspecified">Unspecified (null — ask operator when ambiguous)</option>
              <option value="customer.created">customer.created — new customer records</option>
              <option value="customer.updated">customer.updated — updates to existing customers</option>
            </select>
          </div>

          {error ? (
            <div className="alert alert-danger" role="alert">
              <div>{error}</div>
              {lastKeyUsed ? (
                <div className="muted mono small wrap-anywhere" style={{ marginTop: "0.3rem" }}>
                  Idempotency-Key: {lastKeyUsed}
                </div>
              ) : null}
              {canRetrySameKey && pendingDraftRef.current ? (
                <button
                  type="button"
                  className="btn btn-secondary btn-sm"
                  style={{ marginTop: "0.5rem" }}
                  disabled={submitting || !token}
                  onClick={() => void handleRetry()}
                >
                  Retry with same request key
                </button>
              ) : null}
            </div>
          ) : null}

          <div className="form-actions">
            <button type="submit" className="btn btn-primary" disabled={!token || submitting}>
              {submitting ? "Queueing investigation…" : "Start Investigation"}
            </button>
          </div>
        </form>
      </section>

      <aside className="card">
        <h2>Open Existing Run</h2>
        <p className="muted small">Inspect a queued, waiting, or completed run by its reference.</p>

        <form onSubmit={handleOpenExisting} className="input-row">
          <label htmlFor="open-run-input" className="sr-only">
            Run reference
          </label>
          <input
            id="open-run-input"
            type="text"
            value={openRunInput}
            onChange={(e) => setOpenRunInput(e.target.value)}
            placeholder="run-..."
            disabled={!token}
          />
          <button type="submit" className="btn btn-secondary" disabled={!token || !openRunInput.trim()}>
            Open
          </button>
        </form>

        <div className="session-runs">
          <h3>Runs Started This Session</h3>
          {sessionRuns.length === 0 ? (
            <p className="muted small">No runs queued in this browser session yet.</p>
          ) : (
            <ul className="session-run-list">
              {sessionRuns.map((item) => (
                <li key={item.runRef} className="session-run-item">
                  <div className="min-w-0">
                    <code className="mono wrap-anywhere">{item.runRef}</code>
                    <div className="muted small">
                      {item.integrationRef} — {item.symptom}
                    </div>
                  </div>
                  <button
                    type="button"
                    className="btn btn-secondary btn-sm"
                    onClick={() => onOpenExistingRun(item.runRef)}
                    disabled={!token}
                  >
                    Open
                  </button>
                </li>
              ))}
            </ul>
          )}
        </div>
      </aside>
    </div>
  );
}
