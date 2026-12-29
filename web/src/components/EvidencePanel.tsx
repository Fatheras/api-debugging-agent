import { useState } from "react";
import { parseCitationData, summarizeObservationData } from "../format";
import type { ArtifactRef, EvidenceResponse, TrialResult, VerificationRecord } from "../types";
import { RunChecksTable } from "./RunChecksTable";

interface EvidencePanelProps {
  artifacts: ArtifactRef[];
  evidenceCache: Record<string, EvidenceResponse>;
  loadingIds: Record<string, boolean>;
  errorIds: Record<string, string>;
  onLoadArtifact: (artifactId: string) => void;
  citedRefs?: string[];
  defaultExpandedIds?: string[];
}

function artifactHeadline(artifact: ArtifactRef, cached: EvidenceResponse | undefined): string {
  if (cached && artifact.kind === "citation") {
    const parsed = parseCitationData(cached.data);
    if (parsed.title || parsed.section) {
      return [parsed.title, parsed.section].filter(Boolean).join(" — ");
    }
    if (parsed.sourcePath) {
      return parsed.sourcePath;
    }
  }
  if (cached && artifact.kind === "observation") {
    const parsed = summarizeObservationData(cached.data);
    return parsed.tool;
  }
  if (artifact.kind === "trial") {
    return "Four-leg isolated trial";
  }
  if (artifact.kind === "verification") {
    return "Post-apply saved verification";
  }
  return artifact.reference;
}

function renderArtifactBody(artifact: ArtifactRef, response: EvidenceResponse) {
  const data = response.data;
  if (artifact.kind === "citation") {
    const parsed = parseCitationData(data);
    return (
      <div className="evidence-body">
        <div className="meta-row small">
          <span>
            Source: <code className="mono wrap-anywhere">{parsed.sourcePath ?? "—"}</code>
          </span>
          <span>
            API: <code className="mono">{parsed.apiVersion ?? "—"}</code>
          </span>
          {parsed.sourceRevision ? (
            <span>
              Revision: <code className="mono">{parsed.sourceRevision}</code>
            </span>
          ) : null}
          <span>
            Section: <code className="mono wrap-anywhere">{parsed.sectionAnchor ?? "—"}</code>
          </span>
          {parsed.snapshotId ? (
            <span>
              Snapshot: <code className="mono wrap-anywhere">{parsed.snapshotId}</code>
            </span>
          ) : null}
        </div>
        {parsed.excerpt ? (
          <>
            <pre className="excerpt-box">{parsed.excerpt}</pre>
            {parsed.excerptTruncated ? (
              <p className="muted small">Excerpt truncated by server boundary.</p>
            ) : null}
          </>
        ) : (
          <p className="muted small">No excerpt text included in this citation record.</p>
        )}
        <details className="details-block">
          <summary>Raw authorized citation payload</summary>
          <pre className="json-box">{JSON.stringify(data, null, 2)}</pre>
        </details>
      </div>
    );
  }

  if (artifact.kind === "observation") {
    const parsed = summarizeObservationData(data);
    return (
      <div className="evidence-body">
        <div className="meta-row small">
          <span>
            Tool: <code className="mono">{parsed.tool}</code>
          </span>
          {parsed.status ? (
            <span>
              Status: <code className="mono">{parsed.status}</code>
            </span>
          ) : null}
        </div>
        {parsed.facts.length > 0 ? (
          <dl className="compact-facts">
            {parsed.facts.map((fact) => (
              <div key={`${fact.label}-${fact.value}`}>
                <dt>{fact.label}</dt>
                <dd className="mono wrap-anywhere">{fact.value}</dd>
              </div>
            ))}
          </dl>
        ) : null}
        {parsed.warnings.length > 0 ? (
          <ul className="muted small">
            {parsed.warnings.map((warning) => (
              <li key={warning}>{warning}</li>
            ))}
          </ul>
        ) : null}
        <details className="details-block">
          <summary>Raw authorized observation payload</summary>
          <pre className="json-box">{JSON.stringify(data, null, 2)}</pre>
        </details>
      </div>
    );
  }

  if (artifact.kind === "trial") {
    const trial = data as unknown as TrialResult;
    return (
      <div className="evidence-body">
        <div className="meta-row small">
          <span>
            Outcome: <code className="mono">{trial.outcome}</code>
          </span>
          <span>
            Reproduced: <code className="mono">{String(trial.reproduced)}</code>
          </span>
          <span>
            HTTP attempts: <code className="mono">{trial.http_attempts}</code>
          </span>
        </div>
        <RunChecksTable
          rows={[
            { label: "Baseline", checks: trial.baseline, role: "baseline" },
            { label: "Candidate", checks: trial.candidate, role: "candidate" },
            { label: "Healthy regression", checks: trial.healthy_regression, role: "healthy_regression" },
            {
              label: "Repeat baseline",
              checks: trial.repeat_baseline,
              role: "repeat_baseline",
              reproduced: trial.reproduced,
            },
          ]}
        />
      </div>
    );
  }

  if (artifact.kind === "verification") {
    const verif = data as unknown as VerificationRecord;
    return (
      <div className="evidence-body">
        <div className="meta-row small">
          <span>
            Passed: <code className="mono">{String(verif.passed)}</code>
          </span>
          <span>
            Restore outcome: <code className="mono">{verif.restore_outcome}</code>
          </span>
          <span>
            HTTP attempts: <code className="mono">{verif.http_attempts}</code>
          </span>
        </div>
        <RunChecksTable
          rows={[
            { label: "Saved integration", checks: verif.checks.saved, role: "saved" },
            {
              label: "Healthy regression",
              checks: verif.checks.healthy_regression,
              role: "healthy_regression",
            },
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
  citedRefs,
  defaultExpandedIds = [],
}: EvidencePanelProps) {
  const [expanded, setExpanded] = useState<Record<string, boolean>>(() => {
    const init: Record<string, boolean> = {};
    for (const id of defaultExpandedIds) {
      init[id] = true;
    }
    return init;
  });

  if (artifacts.length === 0) {
    return <p className="muted small">No evidence artifacts published yet.</p>;
  }

  const citedSet = citedRefs ? new Set(citedRefs) : null;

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
        const isCited = citedSet ? citedSet.has(artifact.reference) : false;
        const headline = artifactHeadline(artifact, cached);
        return (
          <li key={artifact.id} className="artifact-item">
            <div className="artifact-header">
              <div className="artifact-title min-w-0">
                <span className="pill pill-neutral">{artifact.kind}</span>
                {isCited ? <span className="pill pill-active">Cited by proposal</span> : null}
                <strong className="artifact-headline">{headline}</strong>
              </div>
              <button
                type="button"
                className="btn btn-secondary btn-sm"
                aria-expanded={isOpen}
                onClick={() => toggle(artifact.id)}
              >
                {isOpen ? "Hide details" : "Inspect"}
              </button>
            </div>
            <div className="artifact-id muted mono wrap-anywhere">ref: {artifact.reference}</div>
            {isOpen ? (
              <div className="artifact-detail">
                {loading ? <p className="muted small">Loading authorized evidence…</p> : null}
                {err ? (
                  <div className="alert alert-danger small" role="alert">
                    <span>Could not load evidence ({err}).</span>{" "}
                    <button
                      type="button"
                      className="btn btn-secondary btn-sm"
                      onClick={() => onLoadArtifact(artifact.id)}
                    >
                      Retry
                    </button>
                  </div>
                ) : null}
                {cached ? renderArtifactBody(artifact, cached) : null}
              </div>
            ) : null}
          </li>
        );
      })}
    </ul>
  );
}
