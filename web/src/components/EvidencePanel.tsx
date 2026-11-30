import { useState } from "react";
import type { ArtifactRef, EvidenceResponse, TrialResult, VerificationRecord } from "../types";
import { RunChecksTable } from "./RunChecksTable";

interface EvidencePanelProps {
  artifacts: ArtifactRef[];
  evidenceCache: Record<string, EvidenceResponse>;
  loadingIds: Record<string, boolean>;
  errorIds: Record<string, string>;
  onLoadArtifact: (artifactId: string) => void;
}

function renderArtifactBody(artifact: ArtifactRef, response: EvidenceResponse) {
  const data = response.data;
  if (artifact.kind === "citation") {
    const excerpt = typeof data.excerpt === "string" ? data.excerpt : null;
    const sourcePath = typeof data.source_path === "string" ? data.source_path : null;
    const apiVersion = typeof data.api_version === "string" ? data.api_version : null;
    const sectionAnchor = typeof data.section_anchor === "string" ? data.section_anchor : null;
    const doc = typeof data.document === "object" && data.document !== null ? (data.document as Record<string, unknown>) : null;
    return (
      <div className="evidence-body">
        <div className="meta-row">
          <span>Source: <code className="mono">{sourcePath ?? String(doc?.source_path ?? "—")}</code></span>
          <span>API Version: <code className="mono">{apiVersion ?? String(doc?.api_version ?? "—")}</code></span>
          <span>Section: <code className="mono">{sectionAnchor ?? String(doc?.section_anchor ?? "—")}</code></span>
        </div>
        {excerpt ? <pre className="excerpt-box">{excerpt}</pre> : null}
      </div>
    );
  }

  if (artifact.kind === "trial") {
    const trial = data as unknown as TrialResult;
    return (
      <div className="evidence-body">
        <div className="meta-row">
          <span>Outcome: <code className="mono">{trial.outcome}</code></span>
          <span>Reproduced: <code className="mono">{String(trial.reproduced)}</code></span>
          <span>HTTP attempts: <code className="mono">{trial.http_attempts}</code></span>
        </div>
        <RunChecksTable
          rows={[
            { label: "Baseline", checks: trial.baseline },
            { label: "Candidate", checks: trial.candidate },
            { label: "Healthy regression", checks: trial.healthy_regression },
            { label: "Repeat baseline", checks: trial.repeat_baseline },
          ]}
        />
      </div>
    );
  }

  if (artifact.kind === "verification") {
    const verif = data as unknown as VerificationRecord;
    return (
      <div className="evidence-body">
        <div className="meta-row">
          <span>Passed: <code className="mono">{String(verif.passed)}</code></span>
          <span>Restore outcome: <code className="mono">{verif.restore_outcome}</code></span>
          <span>HTTP attempts: <code className="mono">{verif.http_attempts}</code></span>
        </div>
        <RunChecksTable
          rows={[
            { label: "Saved integration", checks: verif.checks.saved },
            { label: "Healthy regression", checks: verif.checks.healthy_regression },
          ]}
        />
      </div>
    );
  }

  return (
    <div className="evidence-body">
      <pre className="json-box">{JSON.stringify(data, null, 2)}</pre>
    </div>
  );
}

export function EvidencePanel({
  artifacts,
  evidenceCache,
  loadingIds,
  errorIds,
  onLoadArtifact,
}: EvidencePanelProps) {
  const [expanded, setExpanded] = useState<Record<string, boolean>>({});

  if (artifacts.length === 0) {
    return <p className="muted">No evidence artifacts published yet.</p>;
  }

  const toggle = (artifactId: string) => {
    const nextOpen = !expanded[artifactId];
    setExpanded((prev) => ({ ...prev, [artifactId]: nextOpen }));
    if (nextOpen && !evidenceCache[artifactId] && !loadingIds[artifactId]) {
      onLoadArtifact(artifactId);
    }
  };

  return (
    <ul className="artifact-list">
      {artifacts.map((artifact) => {
        const isOpen = Boolean(expanded[artifact.id]);
        const cached = evidenceCache[artifact.id];
        const loading = Boolean(loadingIds[artifact.id]);
        const err = errorIds[artifact.id];
        return (
          <li key={artifact.id} className="artifact-item">
            <div className="artifact-header">
              <div className="artifact-title">
                <span className="pill pill-neutral">{artifact.kind}</span>
                <code className="mono artifact-ref">{artifact.reference}</code>
              </div>
              <button type="button" className="btn btn-secondary btn-sm" onClick={() => toggle(artifact.id)}>
                {isOpen ? "Hide evidence" : "Inspect evidence"}
              </button>
            </div>
            <div className="artifact-id muted mono">{artifact.id}</div>
            {isOpen ? (
              <div className="artifact-detail">
                {loading ? <p className="muted">Loading evidence…</p> : null}
                {err ? <p className="error-text">{err}</p> : null}
                {cached ? renderArtifactBody(artifact, cached) : null}
              </div>
            ) : null}
          </li>
        );
      })}
    </ul>
  );
}
