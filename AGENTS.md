# Project instructions

- Read the relevant sections of `docs/implementation-plan.md` before editing.
- Start with Phase 0. For the first task, read sections 16, 19, and 20.
- Use Python 3.13 and uv. Commit `uv.lock` with dependency changes.
- Offline preflight and offline tests must work without cloud credentials
  or network access.
- Run billable model probes only on explicit request and with a bounded budget.
- Run the checks relevant to your change and report the actual results.
  Record Phase 0 probes as `passed`, `failed`, or `not_run` in
  `docs/compatibility.md`.