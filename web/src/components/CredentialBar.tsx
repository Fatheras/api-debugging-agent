import { useState } from "react";
import type { HealthReadyResponse } from "../types";

interface CredentialBarProps {
  token: string;
  health: { statusCode: number; body: HealthReadyResponse | null } | null;
  healthLoading: boolean;
  onCheckHealth: () => void;
  onSetToken: (token: string) => void;
  onClearToken: () => void;
}

export function CredentialBar({
  token,
  health,
  healthLoading,
  onCheckHealth,
  onSetToken,
  onClearToken,
}: CredentialBarProps) {
  const [draft, setDraft] = useState("");
  const [revealed, setRevealed] = useState(false);
  const [formError, setFormError] = useState<string | null>(null);

  const handleSubmit = (event: React.FormEvent) => {
    event.preventDefault();
    const trimmed = draft.trim();
    if (!trimmed) {
      setFormError("Enter an operator bearer credential.");
      return;
    }
    if (!/^[\x20-\x7E]+$/.test(trimmed)) {
      setFormError("Bearer credential must contain ASCII characters only.");
      return;
    }
    setFormError(null);
    onSetToken(trimmed);
    setDraft("");
    setRevealed(false);
  };

  const dbCheck = health?.body?.checks.database;
  const mcpCheck = health?.body?.checks.mcp;

  return (
    <header className="console-header">
      <div className="synthetic-banner" role="note">
        <strong>Synthetic Integration Lab</strong>
        <span>
          Local operator console backed by seeded HTTP fixtures, PostgreSQL persistence, and a local worker queue. Not
          connected to production customer systems.
        </span>
      </div>

      <div className="header-main">
        <div>
          <h1 className="app-title">API Debugging Agent</h1>
          <p className="app-subtitle">
            Symptom investigation, isolated trial evidence, operator approval, and saved-state verification
          </p>
        </div>

        <div className="health-strip" aria-label="Service readiness">
          <span
            className={`pill pill-${dbCheck === "passed" ? "success" : dbCheck === "failed" ? "danger" : "neutral"}`}
          >
            <span aria-hidden="true">{dbCheck === "passed" ? "✓" : dbCheck === "failed" ? "✗" : "○"}</span>{" "}
            DB: {dbCheck ?? "unknown"}
          </span>
          <span
            className={`pill pill-${mcpCheck === "passed" ? "success" : mcpCheck === "failed" ? "danger" : "neutral"}`}
          >
            <span aria-hidden="true">{mcpCheck === "passed" ? "✓" : mcpCheck === "failed" ? "✗" : "○"}</span>{" "}
            MCP: {mcpCheck ?? "unknown"}
          </span>
          <button
            type="button"
            className="btn btn-secondary btn-sm"
            onClick={onCheckHealth}
            disabled={healthLoading}
          >
            {healthLoading ? "Checking…" : "Check readiness"}
          </button>
        </div>
      </div>

      <div className="credential-panel">
        {token ? (
          <div className="credential-active">
            <div className="credential-status">
              <span className="pill pill-success">
                <span aria-hidden="true">✓</span> Credential active
              </span>
              <span className="muted small">
                Held in React session memory only — never written to browser storage or report exports.
              </span>
            </div>
            <button type="button" className="btn btn-secondary btn-sm" onClick={onClearToken}>
              Clear session credential
            </button>
          </div>
        ) : (
          <form className="credential-form" onSubmit={handleSubmit}>
            <div className="credential-input-group">
              <label htmlFor="operator-token-input" className="field-label">
                Operator Bearer Credential
              </label>
              <div className="input-row">
                <input
                  id="operator-token-input"
                  type={revealed ? "text" : "password"}
                  value={draft}
                  onChange={(e) => setDraft(e.target.value)}
                  placeholder="Paste APP_OPERATOR_CREDENTIAL"
                  autoComplete="off"
                  spellCheck={false}
                />
                <button
                  type="button"
                  className="btn btn-secondary btn-sm"
                  onClick={() => setRevealed((prev) => !prev)}
                  aria-pressed={revealed}
                >
                  {revealed ? "Hide" : "Show"}
                </button>
                <button type="submit" className="btn btn-primary">
                  Unlock Console
                </button>
              </div>
              {formError ? <p className="error-text" role="alert">{formError}</p> : null}
            </div>
          </form>
        )}
      </div>
    </header>
  );
}
