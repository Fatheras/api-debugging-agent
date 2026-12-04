# ADR 4 — Verify the saved change after approval

**Decision.** Run the exact typed candidate on isolated fixtures before
presenting it for review. Bind approval to the proposal revision, baseline
revision, and candidate fingerprint. The executor rechecks those values and
persists one operation. It applies the approved diff with a revision check
and records the new revision. Independent HTTP checks then verify the saved
behavior and a healthy regression before setting `resolved_verified`.
A failed verification restores the previous config as a new revision only
if the applied revision is still current.

**Trade-off.** Persisting approval, operation, revision, and verification
requires an explicit state machine, but makes retries inspectable. If a worker
stops after the apply commit, confirmed-stop recovery resumes the same
operation and its pending verification. With ambiguous state or unconfirmed
worker termination, the job stays parked for operator review.

[Trial checks](../../src/api_debugger/investigation_trial.py) ·
[Durable executor](../../src/api_debugger/durable_execution.py) ·
[Worker recovery](../gcp-deployment.md#confirmed-stop-recovery-in-gke)
