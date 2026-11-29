# Live budget admission, 2026-11-29

The committed [144-cell benchmark](../phase6-benchmark/REPORT.md) recorded
42 combined token/cost reservation refusals after six calls per attempt.
The live dispatcher recorded provider usage in the investigation report,
but left the full pre-send reservation in the counters that admitted the
next call. The PostgreSQL probe accounting helper likewise recorded
completion without adjusting its `used_tokens` and `used_cost` balances.

The dispatcher now reserves the full per-call amount before sending and
settles usable usage once per attempt. Prompt tokens and identifiable
output tokens use their configured rates. Any unattributed tokens are
priced at the higher rate. Missing, inconsistent, or unusable usage
leaves the full reservation charged. Attempt limits still count every
dispatch. The next call checks the charged token and cost balances.
Cumulative reservations remain available in the report for comparison
with the saved benchmark. The PostgreSQL path settles the outcome and
balance in one transaction. The worker carries the charged balances
across a restart and uses the full historical reservations for older state
without settlement fields.

An oversized input produces a sanitized `model_input_diagnostic` with the
exact serialized UTF-8 byte estimate, its configured limit, remaining
model slots, tokens, estimated USD, and active seconds. The diagnostic
contains no request text. The input guard remains in force.

## Validation

The two live `pg-query-key` attempts used the existing
[45,000 profile](../phase6-benchmark/profile-45000.sh), with a 300,000 run
token ceiling and $0.30 run cost ceiling.

| Workflow | Calls with provider usage | Provider and charged tokens | Charged estimate | Gross reserved tokens | Gross reserved estimate | Outcome |
|---|---:|---:|---:|---:|---:|---|
| Adaptive | 7 | 32,735 | $0.03029025 | 343,672 | $0.34377 | `resolved_verified` |
| Fixed | 4 | 21,807 | $0.02219325 | 196,384 | $0.19644 | `resolved_verified` |

Both records passed saved-revision and regression checks. Neither
validation hit the input guard. The focused offline checks exercised the
guard and the original fifth-call refusal pattern. The live journal pins
the source as run, before the final PostgreSQL type annotations and
explicit clock-row assertions. The affected PostgreSQL checks passed
again after those edits. The held-out files are byte-for-byte unchanged.

[Validation journal](validation.json) · [Configuration preflight](live-preflight.json)

## Commands

```bash
export UV_CACHE_DIR=/tmp/api-debugger-uv
docker compose up -d --wait postgres
source eval/phase6-benchmark/profile-45000.sh
uv run --offline --frozen --no-sync python -m api_debugger.cli preflight \
  --component worker --mode live > eval/phase6-budget-admission/live-preflight.json
uv run --offline --frozen --no-sync python -m api_debugger.cli eval-run --live --apply \
  --case pg-query-key --trials 1 --max-runs 4 --workflow adaptive --workflow fixed \
  --checkpoint eval/phase6-budget-admission/validation.json
uv run --offline --frozen --no-sync python -m api_debugger.cli eval-score \
  --report eval/phase6-budget-admission/validation.json

uv run --offline --frozen --no-sync pytest -q --tb=short \
  tests/test_probe_limits.py tests/test_probe_diagnostics.py \
  tests/integration/test_durable_accounting.py tests/integration/test_checkpoint_restart.py \
  tests/integration/test_investigation.py tests/integration/test_evaluation_comparison.py \
  tests/integration/test_worker_recovery.py::test_recover_saved_wait_and_spent_model_attempt
git diff --check
```

The affected batch reported **40 passed**. After the accounting type and
clock-row edits, the durable accounting and checkpoint restart rerun
reported **11 passed**. Offline lab preflight, targeted Pyright, and
`git diff --check` passed.
