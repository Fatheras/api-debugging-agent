import type { RunChecks } from "../types";

interface RunChecksTableProps {
  rows: Array<{ label: string; checks: RunChecks | null | undefined }>;
}

function boolBadge(value: boolean | null | undefined) {
  if (value === null || value === undefined) {
    return <span className="muted">n/a</span>;
  }
  return <span className={`pill pill-${value ? "success" : "danger"}`}>{value ? "yes" : "no"}</span>;
}

export function RunChecksTable({ rows }: RunChecksTableProps) {
  const populated = rows.filter((row) => row.checks !== null && row.checks !== undefined);
  if (populated.length === 0) {
    return <p className="muted">No detailed check snapshots recorded.</p>;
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
          {populated.map(({ label, checks }) => {
            if (!checks) {
              return null;
            }
            const passed =
              checks.passed ??
              (checks.completed &&
                checks.response_shape &&
                checks.request_sequence &&
                checks.complete &&
                checks.unique &&
                checks.record_values &&
                checks.event_delivered !== false &&
                checks.event_consumed !== false);
            return (
              <tr key={label}>
                <td>
                  <strong>{label}</strong>{" "}
                  <span className={`pill pill-${passed ? "success" : "danger"}`}>{passed ? "passed" : "failed"}</span>
                </td>
                <td className="mono">
                  {checks.customer_count} / {checks.expected_customers}
                </td>
                <td>{boolBadge(checks.complete)}</td>
                <td>{boolBadge(checks.unique)}</td>
                <td>{boolBadge(checks.record_values)}</td>
                <td>{boolBadge(checks.event_delivered)}</td>
                <td>{boolBadge(checks.event_consumed)}</td>
                <td className="mono">
                  {checks.received_topics.length > 0 ? checks.received_topics.join(", ") : "—"}
                </td>
                <td className="mono">{checks.http_responses}</td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}
