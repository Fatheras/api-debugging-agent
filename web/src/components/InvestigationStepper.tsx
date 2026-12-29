import { describeStageProgress } from "../format";
import type { RunStatusResponse, TraceEvent } from "../types";

interface InvestigationStepperProps {
  run: Pick<RunStatusResponse, "status" | "terminal_reason" | "proposal">;
  events?: TraceEvent[];
  actionTrace?: Array<{ action: string }>;
}

const STATE_SYMBOL: Record<string, string> = {
  done: "✓",
  current: "●",
  upcoming: "○",
  skipped: "–",
  halted: "!",
};

export function InvestigationStepper({
  run,
  events = [],
  actionTrace = [],
}: InvestigationStepperProps) {
  const { steps, exceptionBanner } = describeStageProgress(run, events, actionTrace);

  return (
    <section className="stepper-card" aria-label="Investigation stage progression">
      <ol className="stepper-list">
        {steps.map((step, index) => (
          <li
            key={step.id}
            className={`stepper-item step-${step.state}`}
            aria-current={step.state === "current" ? "step" : undefined}
          >
            <span className="stepper-marker" aria-hidden="true">
              {STATE_SYMBOL[step.state] ?? "○"}
            </span>
            <div className="stepper-text">
              <span className="stepper-label">
                <span className="sr-only">Step {index + 1}: </span>
                {step.label}
              </span>
              <span className="stepper-state small">
                {step.note ??
                  (step.state === "done"
                    ? "Completed"
                    : step.state === "current"
                      ? "Current stage"
                      : step.state === "skipped"
                        ? "Not needed"
                        : step.state === "halted"
                          ? "Stopped"
                          : "Pending")}
              </span>
            </div>
          </li>
        ))}
      </ol>

      {exceptionBanner ? (
        <div className={`alert alert-${exceptionBanner.tone === "neutral" ? "info" : exceptionBanner.tone} stepper-exception`} role="status">
          <strong>
            <span aria-hidden="true">{exceptionBanner.symbol}</span> {exceptionBanner.title}
          </strong>{" "}
          <span>{exceptionBanner.detail}</span>
        </div>
      ) : null}
    </section>
  );
}
