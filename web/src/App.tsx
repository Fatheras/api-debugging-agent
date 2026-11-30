import { useCallback, useEffect, useRef, useState } from "react";
import {
  ApiError,
  fetchEvidenceArtifact,
  fetchHealthReady,
  fetchRunEvents,
  fetchRunReport,
  fetchRunStatus,
} from "./api";
import { CredentialBar } from "./components/CredentialBar";
import { ReportView } from "./components/ReportView";
import { ReviewView } from "./components/ReviewView";
import { StartView } from "./components/StartView";
import { TimelineView } from "./components/TimelineView";
import {
  describeAnswerConflict,
  describeApprovalConflict,
  isActiveRunStatus,
  isWaitingForHumanStatus,
} from "./format";
import type {
  ConflictNotice,
  ConsoleView,
  EvidenceResponse,
  HealthReadyResponse,
  RunReportResponse,
  RunStatusResponse,
  TraceEvent,
} from "./types";

interface SessionRunItem {
  runRef: string;
  integrationRef: string;
  symptom: string;
}

function readLocation(): { view: ConsoleView; runRef: string | null } {
  const path = window.location.pathname;
  const params = new URLSearchParams(window.location.search);
  const viewParam = params.get("view");
  const match = /^\/runs\/([^/]+)$/.exec(path);
  if (!match || !match[1]) {
    return { view: "start", runRef: null };
  }
  const runRef = decodeURIComponent(match[1]);
  if (viewParam === "review" || viewParam === "report" || viewParam === "timeline") {
    return { view: viewParam, runRef };
  }
  return { view: "timeline", runRef };
}

function buildLocation(view: ConsoleView, runRef: string | null): string {
  if (!runRef || view === "start") {
    return "/";
  }
  return `/runs/${encodeURIComponent(runRef)}?view=${view}`;
}

export function App() {
  const initial = readLocation();
  const [token, setToken] = useState("");
  const [activeView, setActiveView] = useState<ConsoleView>(initial.view);
  const [activeRunRef, setActiveRunRef] = useState<string | null>(initial.runRef);
  const [sessionRuns, setSessionRuns] = useState<SessionRunItem[]>([]);

  const [health, setHealth] = useState<{ statusCode: number; body: HealthReadyResponse | null } | null>(null);
  const [healthLoading, setHealthLoading] = useState(false);

  const [runStatus, setRunStatus] = useState<RunStatusResponse | null>(null);
  const [events, setEvents] = useState<TraceEvent[]>([]);
  const [nextAfter, setNextAfter] = useState(0);
  const [runLoading, setRunLoading] = useState(false);
  const [runError, setRunError] = useState<string | null>(null);
  const [runFatalError, setRunFatalError] = useState(false);

  const [report, setReport] = useState<RunReportResponse | null>(null);
  const [reportLoading, setReportLoading] = useState(false);
  const [reportError, setReportError] = useState<string | null>(null);

  const [conflictNotice, setConflictNotice] = useState<ConflictNotice | null>(null);

  const [evidenceCache, setEvidenceCache] = useState<Record<string, EvidenceResponse>>({});
  const [evidenceLoading, setEvidenceLoading] = useState<Record<string, boolean>>({});
  const [evidenceErrors, setEvidenceErrors] = useState<Record<string, string>>({});

  const tokenRef = useRef(token);
  const runRefCurrent = useRef(activeRunRef);
  const nextAfterRef = useRef(nextAfter);
  const evidenceCacheRef = useRef(evidenceCache);
  const evidenceInFlightRef = useRef<Set<string>>(new Set());

  tokenRef.current = token;
  runRefCurrent.current = activeRunRef;
  nextAfterRef.current = nextAfter;
  evidenceCacheRef.current = evidenceCache;

  const checkHealth = useCallback(async () => {
    setHealthLoading(true);
    try {
      const result = await fetchHealthReady();
      setHealth(result);
    } catch {
      setHealth({ statusCode: 503, body: null });
    } finally {
      setHealthLoading(false);
    }
  }, []);

  useEffect(() => {
    void checkHealth();
  }, [checkHealth]);

  useEffect(() => {
    const onPopState = () => {
      const parsed = readLocation();
      setActiveView(parsed.view);
      setActiveRunRef(parsed.runRef);
    };
    window.addEventListener("popstate", onPopState);
    return () => window.removeEventListener("popstate", onPopState);
  }, []);

  const navigate = useCallback(
    (view: ConsoleView, nextRunRef: string | null = activeRunRef) => {
      setActiveView(view);
      setActiveRunRef(nextRunRef);
      const url = buildLocation(view, nextRunRef);
      if (window.location.pathname + window.location.search !== url) {
        window.history.pushState(null, "", url);
      }
    },
    [activeRunRef],
  );

  const resetRunData = useCallback(() => {
    setRunStatus(null);
    setEvents([]);
    setNextAfter(0);
    nextAfterRef.current = 0;
    setRunError(null);
    setRunFatalError(false);
    setReport(null);
    setReportError(null);
    setConflictNotice(null);
    setEvidenceCache({});
    setEvidenceLoading({});
    setEvidenceErrors({});
    evidenceInFlightRef.current.clear();
  }, []);

  const handleSetToken = useCallback(
    (nextToken: string) => {
      resetRunData();
      setSessionRuns([]);
      setToken(nextToken);
    },
    [resetRunData],
  );

  const handleClearToken = useCallback(() => {
    setToken("");
    setSessionRuns([]);
    resetRunData();
    navigate("start", null);
  }, [navigate, resetRunData]);

  const loadArtifact = useCallback(async (artifactId: string) => {
    const currentToken = tokenRef.current;
    const currentRun = runRefCurrent.current;
    if (!currentToken || !currentRun) {
      return;
    }
    if (evidenceCacheRef.current[artifactId] || evidenceInFlightRef.current.has(artifactId)) {
      return;
    }
    evidenceInFlightRef.current.add(artifactId);
    setEvidenceLoading((prev) => ({ ...prev, [artifactId]: true }));
    setEvidenceErrors((prev) => {
      const next = { ...prev };
      delete next[artifactId];
      return next;
    });
    try {
      const response = await fetchEvidenceArtifact(currentToken, artifactId);
      if (tokenRef.current !== currentToken || runRefCurrent.current !== currentRun) {
        return;
      }
      setEvidenceCache((prev) => ({ ...prev, [artifactId]: response }));
    } catch (err) {
      if (tokenRef.current !== currentToken || runRefCurrent.current !== currentRun) {
        return;
      }
      const message = err instanceof ApiError ? `HTTP ${err.status} (${err.detail})` : "Failed to load artifact";
      setEvidenceErrors((prev) => ({ ...prev, [artifactId]: message }));
    } finally {
      evidenceInFlightRef.current.delete(artifactId);
      setEvidenceLoading((prev) => ({ ...prev, [artifactId]: false }));
    }
  }, []);

  const refreshReport = useCallback(async (targetRunRef: string, currentToken: string) => {
    setReportLoading(true);
    try {
      const fetched = await fetchRunReport(currentToken, targetRunRef);
      if (tokenRef.current !== currentToken || runRefCurrent.current !== targetRunRef) {
        return;
      }
      setReport(fetched);
      setReportError(null);
    } catch (err) {
      if (tokenRef.current !== currentToken || runRefCurrent.current !== targetRunRef) {
        return;
      }
      if (err instanceof ApiError && err.status === 404) {
        setReport(null);
        setReportError("No report has been published for this run yet (HTTP 404 REPORT_NOT_AVAILABLE).");
      } else if (err instanceof ApiError) {
        setReportError(`HTTP ${err.status} (${err.detail})`);
      } else {
        setReportError("Failed to fetch report.");
      }
    } finally {
      if (tokenRef.current === currentToken && runRefCurrent.current === targetRunRef) {
        setReportLoading(false);
      }
    }
  }, []);

  const refreshRun = useCallback(async (): Promise<RunStatusResponse | null> => {
    const currentToken = tokenRef.current;
    const currentRun = runRefCurrent.current;
    if (!currentToken || !currentRun) {
      return null;
    }
    setRunLoading(true);
    try {
      const status = await fetchRunStatus(currentToken, currentRun);
      if (tokenRef.current !== currentToken || runRefCurrent.current !== currentRun) {
        return null;
      }
      setRunStatus(status);
      setRunError(null);
      setRunFatalError(false);

      let cursor = nextAfterRef.current;
      const newPages: TraceEvent[] = [];
      for (let pageCount = 0; pageCount < 50; pageCount += 1) {
        const page = await fetchRunEvents(currentToken, currentRun, cursor, 25);
        if (tokenRef.current !== currentToken || runRefCurrent.current !== currentRun) {
          return null;
        }
        newPages.push(...page.events);
        cursor = page.next_after;
        if (!page.has_more || page.events.length === 0) {
          break;
        }
      }
      if (newPages.length > 0 || cursor !== nextAfterRef.current) {
        nextAfterRef.current = cursor;
        setNextAfter(cursor);
        setEvents((prev) => {
          const seen = new Set(prev.map((item) => item.sequence));
          const merged = [...prev];
          for (const item of newPages) {
            if (!seen.has(item.sequence)) {
              seen.add(item.sequence);
              merged.push(item);
            }
          }
          merged.sort((a, b) => a.sequence - b.sequence);
          return merged;
        });
      }

      if (status.status !== "queued" && status.status !== "running") {
        await refreshReport(currentRun, currentToken);
      }
      return status;
    } catch (err) {
      if (tokenRef.current !== currentToken || runRefCurrent.current !== currentRun) {
        return null;
      }
      if (err instanceof ApiError) {
        if (err.status === 401) {
          setRunError("HTTP 401 NOT_AUTHORIZED — verify your operator bearer credential.");
          setRunFatalError(true);
        } else if (err.status === 403) {
          setRunError("HTTP 403 NOT_AUTHORIZED — this bearer scope cannot access this run.");
          setRunFatalError(true);
        } else if (err.status === 404) {
          setRunError(`HTTP 404 NOT_FOUND — run ${currentRun} was not found.`);
          setRunFatalError(true);
        } else {
          setRunError(`HTTP ${err.status} (${err.detail})`);
        }
      } else {
        setRunError("Network error while polling run status.");
      }
      return null;
    } finally {
      if (tokenRef.current === currentToken && runRefCurrent.current === currentRun) {
        setRunLoading(false);
      }
    }
  }, [refreshReport]);

  useEffect(() => {
    resetRunData();
  }, [activeRunRef, resetRunData]);

  useEffect(() => {
    if (!token || !activeRunRef) {
      return;
    }
    void refreshRun();
  }, [token, activeRunRef, refreshRun]);

  useEffect(() => {
    if (!token || !activeRunRef || !runStatus || runFatalError || runLoading) {
      return;
    }
    if (!isActiveRunStatus(runStatus.status) && !isWaitingForHumanStatus(runStatus.status)) {
      return;
    }
    const delay = isActiveRunStatus(runStatus.status) ? 900 : 4000;
    const timerId = window.setTimeout(() => {
      void refreshRun();
    }, delay);
    return () => window.clearTimeout(timerId);
  }, [token, activeRunRef, runStatus, runFatalError, runLoading, refreshRun]);

  const handleStarted = (runRef: string, integrationRef: string, symptom: string) => {
    setSessionRuns((prev) => [
      { runRef, integrationRef, symptom },
      ...prev.filter((item) => item.runRef !== runRef),
    ]);
    navigate("timeline", runRef);
  };

  const handleOpenExistingRun = (runRef: string) => {
    navigate("timeline", runRef);
  };

  const handleAnswerAccepted = async () => {
    setConflictNotice(null);
    await refreshRun();
  };

  const handleAnswerConflict = async (code: string, submittedQuestionId: string) => {
    const refreshed = await refreshRun();
    if (refreshed) {
      setConflictNotice(describeAnswerConflict(code, submittedQuestionId, refreshed));
    }
  };

  const handleDecisionAccepted = async () => {
    setConflictNotice(null);
    await refreshRun();
  };

  const handleDecisionConflict = async (
    code: string,
    submittedProposalRef: string,
    submittedRevision: number,
    previousBaselineRevision: string | null,
  ) => {
    const refreshed = await refreshRun();
    if (refreshed) {
      setConflictNotice(
        describeApprovalConflict(
          code,
          submittedProposalRef,
          submittedRevision,
          previousBaselineRevision,
          refreshed,
        ),
      );
    }
  };

  return (
    <div className="app-shell">
      <CredentialBar
        token={token}
        health={health}
        healthLoading={healthLoading}
        onCheckHealth={() => void checkHealth()}
        onSetToken={handleSetToken}
        onClearToken={handleClearToken}
      />

      <nav className="view-tabs" aria-label="Investigation views">
        <button
          type="button"
          className={`tab-btn ${activeView === "start" ? "tab-active" : ""}`}
          onClick={() => navigate("start", activeRunRef)}
        >
          1. Start Investigation
        </button>
        <button
          type="button"
          className={`tab-btn ${activeView === "timeline" ? "tab-active" : ""}`}
          disabled={!activeRunRef}
          onClick={() => navigate("timeline", activeRunRef)}
        >
          2. Timeline &amp; Clarification
        </button>
        <button
          type="button"
          className={`tab-btn ${activeView === "review" ? "tab-active" : ""}`}
          disabled={!activeRunRef}
          onClick={() => navigate("review", activeRunRef)}
        >
          3. Review Change
          {runStatus?.status === "candidate_ready_for_review" ? <span className="tab-dot" aria-hidden="true" /> : null}
        </button>
        <button
          type="button"
          className={`tab-btn ${activeView === "report" ? "tab-active" : ""}`}
          disabled={!activeRunRef}
          onClick={() => navigate("report", activeRunRef)}
        >
          4. Report &amp; Export
        </button>
      </nav>

      <main className="main-content">
        {!token && activeView !== "start" ? (
          <section className="card">
            <p className="muted">
              Enter your operator bearer credential above to load run{" "}
              {activeRunRef ? <code className="mono">{activeRunRef}</code> : "details"}.
            </p>
          </section>
        ) : null}

        {activeView === "start" ? (
          <StartView
            token={token}
            sessionRuns={sessionRuns}
            onStarted={(runRef, integrationRef, symptom) => handleStarted(runRef, integrationRef, symptom)}
            onOpenExistingRun={handleOpenExistingRun}
            onUnauthorized={() => setRunFatalError(true)}
          />
        ) : null}

        {activeView === "timeline" && activeRunRef && token ? (
          <TimelineView
            token={token}
            runRef={activeRunRef}
            run={runStatus}
            events={events}
            nextAfter={nextAfter}
            loading={runLoading}
            error={runError}
            conflictNotice={conflictNotice}
            evidenceCache={evidenceCache}
            evidenceLoading={evidenceLoading}
            evidenceErrors={evidenceErrors}
            onRefresh={refreshRun}
            onLoadArtifact={(id) => void loadArtifact(id)}
            onAnswerAccepted={handleAnswerAccepted}
            onAnswerConflict={handleAnswerConflict}
            onDismissConflict={() => setConflictNotice(null)}
            onUnauthorized={() => setRunFatalError(true)}
            onNavigate={(view) => navigate(view, activeRunRef)}
          />
        ) : null}

        {activeView === "review" && activeRunRef && token ? (
          <ReviewView
            token={token}
            runRef={activeRunRef}
            run={runStatus}
            conflictNotice={conflictNotice}
            evidenceCache={evidenceCache}
            evidenceLoading={evidenceLoading}
            evidenceErrors={evidenceErrors}
            onLoadArtifact={(id) => void loadArtifact(id)}
            onRefresh={refreshRun}
            onDecisionAccepted={handleDecisionAccepted}
            onDecisionConflict={handleDecisionConflict}
            onDismissConflict={() => setConflictNotice(null)}
            onUnauthorized={() => setRunFatalError(true)}
            onNavigate={(view) => navigate(view, activeRunRef)}
          />
        ) : null}

        {activeView === "report" && activeRunRef && token ? (
          <ReportView
            runRef={activeRunRef}
            run={runStatus}
            report={report}
            loading={reportLoading}
            error={reportError}
            evidenceCache={evidenceCache}
            evidenceLoading={evidenceLoading}
            evidenceErrors={evidenceErrors}
            onLoadArtifact={(id) => void loadArtifact(id)}
            onRefresh={async () => {
              await refreshReport(activeRunRef, token);
            }}
            onNavigate={(view) => navigate(view, activeRunRef)}
          />
        ) : null}
      </main>
    </div>
  );
}
