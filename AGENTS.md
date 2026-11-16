# Project instructions

- Read `README.md` and the relevant public documentation before editing.
- Consult `docs/compatibility.md` for verified Phase 0 scope and deferred checks.
- Use Python 3.13 and uv. Commit `uv.lock` with dependency changes.
- Offline preflight and offline tests must work without cloud credentials
  or network access.
- Run billable model probes only on explicit request and with a bounded budget.
- Run the checks relevant to your change and report the actual results.
  Record Phase 0 probes as `passed`, `failed`, or `not_run` in
  `docs/compatibility.md`.
