import { useRef, useState } from "react";
import { ApiError, newRequestKey, startInvestigation } from "../api";
import type { EventType, StartRunPayload } from "../types";

interface StartViewProps {
  token: string;
  sessionRuns: Array<{ runRef: string; integrationRef: string; symptom: string }>;
  onStarted: (runRef: string, integrationRef: string, symptom: string, reused: boolean) => void;
  onOpenExistingRun: (runRef: string) => void;
  onUnauthorized: () => void;
}

const DEMO_SYMPTOM = "A customer event is missing from the sync.";

export function StartView({
  token,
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

  const pendingDraftRef = useRef<{ signature: string; key: string } | null>(null);

  const buildPayload = (): StartRunPayload => ({
    symptom: symptom.trim(),
    integration_ref: integrationRef.trim() || null,
    expected_event: expectedEventChoice === "unspecified" ? null : expectedEventChoice,
  });

  const getKeyForPayload = (payload: StartRunPayload): string => {
    const signature = JSON.stringify(payload);
    if (pendingDraftRef.current && pendingDraftRef.current.signature === signature) {
      return pendingDraftRef.current.key;
    }
    const key = newRequestKey("start");
    pendingDraftRef.current = { signature, key };
    return key;
  };

  const handleStart = async (event: React.FormEvent) => {
    event.preventDefault();
    if (!token) {
      setError("Enter an operator bearer credential above before starting an investigation.");
      return;
    }
    const payload = buildPayload();
    if (!payload.symptom) {
      setError("Describe the integration symptom before starting.");
      return;
    }
    const requestKey = getKeyForPayload(payload);
    setLastKeyUsed(requestKey);
    setSubmitting(true);
    setError(null);
    try {
      const response = await startInvestigation(token, payload, requestKey);
      pendingDraftRef.current = null;
      onStarted(
        response.run_ref,
        payload.integration_ref ?? "lab-demo",
        payload.symptom,
        response.reused,
      );
    } catch (err) {
      if (err instanceof ApiError) {
        if (err.status === 401) {
          onUnauthorized();
          setError("HTTP 401 NOT_AUTHORIZED — verify your operator bearer credential.");
        } else {
          setError(`HTTP ${err.status} (${err.detail}) — you can retry using the same request key.`);
        }
      } else {
        setError("Network error while queueing run — retrying will reuse the same request key.");
      }
    } finally {
      setSubmitting(false);
    }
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
    <div className="view-grid">
      <section className="card">
        <div className="card-header">
          <div>
            <h2>1. Start Investigation</h2>
            <p className="muted">
              Queue a durable investigation against a seeded integration in the local synthetic lab.
            </p>
          </div>
          <button
            type="button"
            className="btn btn-secondary btn-sm"
            onClick={() => {
              setIntegrationRef("lab-demo");
              setSymptom(DEMO_SYMPTOM);
              setExpectedEventChoice("unspecified");
              setError(null);
            }}
          >
            Fill webhook demo
          </button>
        </div>

        <form onSubmit={handleStart} className="stack-form">
          <div className="field">
            <label htmlFor="integration-ref-input" className="field-label">
              Seeded Integration (<code>integration_ref</code>)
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
              Default seeded webhook demo target is <code>lab-demo</code> (<code>events</code> fixture).
            </span>
          </div>

          <div className="field">
            <label htmlFor="symptom-input" className="field-label">
              Symptom
            </label>
            <textarea
              id="symptom-input"
              rows={4}
              maxLength={2000}
              value={symptom}
              onChange={(e) => setSymptom(e.target.value)}
              placeholder="A customer event is missing from the sync."
              disabled={!token || submitting}
            />
            <span className="field-help">
              Leave the specific event topic out of the symptom and select Unspecified below to exercise the
              clarification pause.
            </span>
          </div>

          <div className="field">
            <label htmlFor="expected-event-select" className="field-label">
              Expected Event (<code>expected_event</code>)
            </label>
            <select
              id="expected-event-select"
              value={expectedEventChoice}
              onChange={(e) => setExpectedEventChoice(e.target.value as "unspecified" | EventType)}
              disabled={!token || submitting}
            >
              <option value="unspecified">Unspecified (null — ask operator if ambiguous)</option>
              <option value="customer.updated">customer.updated</option>
              <option value="customer.created">customer.created</option>
            </select>
          </div>

          {error ? (
            <div className="alert alert-danger" role="alert">
              {error}
              {lastKeyUsed ? (
                <div className="muted mono">Idempotency-Key: {lastKeyUsed}</div>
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
        <p className="muted">Inspect a previously started run by its run reference.</p>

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
            <p className="muted">No runs queued in this session yet.</p>
          ) : (
            <ul className="session-run-list">
              {sessionRuns.map((item) => (
                <li key={item.runRef} className="session-run-item">
                  <div>
                    <code className="mono">{item.runRef}</code>
                    <div className="muted small">{item.integrationRef} — {item.symptom}</div>
                  </div>
                  <button
                    type="button"
                    className="btn btn-secondary btn-sm"
                    onClick={() => onOpenExistingRun(item.runRef)}
                    disabled={!token}
                  >
                    Open timeline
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
