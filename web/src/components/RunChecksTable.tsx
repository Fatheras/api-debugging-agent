import type { RunChecks } from "../types";
import { describeTrialLegStatus, type TrialCheckRole } from "../format";

interface RunChecksRow {
  label: string;
  checks: RunChecks | null | undefined;
  role?: TrialCheckRole;
  reproduced?: boolean | null;
}

interface RunChecksTableProps {
  rows: RunChecksRow[];
}

function boolBadge(value: boolean | null | undefined) {
  if (value === null || value === undefined) {
    return <span className="muted">n/a</span>;
  }
  return (
    <span className={`pill pill-${value ? "success" : "danger"}`}>
      <span aria-hidden="true">{value ? "✓" : "✗"}</span> {value ? "yes" : "no"}
    </span>
  );
}

export function RunChecksTable({ rows }: RunChecksTableProps) {
  const populated = rows.filter((row) => row.checks !== null && row.checks !== undefined);
  if (populated.length === 0) {
    return <p className="muted small">No detailed check snapshots recorded.</p>;
  }

  return (
    <div className="table-scroll">
      <table className="data-table">
        <thead>
          <tr>
            <th>Run</th>
            <th>Customers</th>
            <th>Complete</th>
            <th>Unique</th>
            <th>Values</th>
            <th>Event Delivered</th>
            <th>Event Consumed</th>
            <th>Topics</th>
            <th>HTTP</th>
          </tr>
        </thead>
        <tbody>
          {populated.map(({ label, checks, role = "saved", reproduced }) => {
            if (!checks) {
              return null;
            }
            const status = describeTrialLegStatus(role, checks, undefined, reproduced);
            return (
              <tr key={label}>
                <td>
                  <strong>{label}</strong>{" "}
                  <span className={`pill pill-${status.badgeTone}`}>
                    <span aria-hidden="true">{status.symbol}</span> {status.badgeLabel}
                  </span>
                </td>
                <td className="mono tabular">
                  {checks.customer_count} / {checks.expected_customers}
                </td>
                <td>{boolBadge(checks.complete)}</td>
                <td>{boolBadge(checks.unique)}</td>
                <td>{boolBadge(checks.record_values)}</td>
                <td>{boolBadge(checks.event_delivered)}</td>
                <td>{boolBadge(checks.event_consumed)}</td>
                <td className="mono wrap-anywhere">
                  {checks.received_topics.length > 0 ? checks.received_topics.join(", ") : "—"}
                </td>
                <td className="mono tabular">{checks.http_responses}</td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}
