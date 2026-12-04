# Seven-minute webhook demo

Open the [sanitized report](examples/webhook-report.md), the
[event contract](../knowledge/corpus/customer-events.openapi.yaml), and the
[evaluation summary](evaluation.md) before presenting. For a hands-on demo,
start the [local quickstart](../README.md#local-quickstart) in advance with a
fresh seed. For a fully offline replay, follow the **Recorded** column using
the linked files. The console steps use the **Stub**. The **Live** entries
describe the previously verified Vertex AI run.

| Time | Show in the local console (stub) | Show from the repository (recorded) |
| --- | --- | --- |
| 0:00–0:55 | Open the console, enter the demo credential, and select **Fill webhook demo**. The symptom is “A customer event is missing from the sync.” | Use the [case and symptom](examples/webhook-report.md#case-and-symptom). The saved client ran to completion but consumed a create event while an update was expected. |
| 0:55–1:45 | Leave the event **Unspecified** and select **Start Investigation**. When **Clarification Required** appears, select `customer.updated` and click **Submit Clarification**. | Read the [stub clarification](examples/webhook-report.md#stub-clarification). The event catalog has two valid topics, so the intended behavior must come from the operator. |
| 1:45–3:00 | In the timeline, open **Evidence & Artifacts** and inspect a delivery observation and a document citation. | Show the [observed delivery and v1 citation](examples/webhook-report.md#retrieved-evidence). The delivery read succeeded and returned the configured create topic. That observation points to a subscription mismatch and makes a delivery outage less likely for this run. |
| 3:00–4:25 | Open the review view. Compare the exact `/event_type` diff and the baseline, candidate, healthy regression, and repeat-baseline evidence. | Read the [diff and isolated trial](examples/webhook-report.md#proposed-diff-and-isolated-trial). Point out that only the candidate consumed the intended update on the failing fixture. |
| 4:25–5:35 | Select **Approve & Apply**, then open **Report & Export** once verification finishes. Show the saved revision and post-apply checks. | Show the [recorded approval and verification](examples/webhook-report.md#approval-and-verified-application). The independently executed checks passed on the saved config and the healthy fixture. |
| 5:35–6:25 | Keep the resolved report on screen. | Read the [recorded recovery](#recorded-recovery) below. Distinguish the injected worker stop from the live webhook run. |
| 6:25–7:15 | Close on the report status. | Show the [held-out comparison](evaluation.md#held-out-comparison) and the [later scenario checks](evaluation.md#later-scenario-checks). The two live workflows each missed the held-out target. The successful webhook and restore checks cover individual scenarios. |

## Recorded recovery

In a separate GKE test, the **stub** worker applied the webhook diff and stopped
after the database commit but before its first verification request. The saved
operation showed `applied_pending_verification` with config sequence 2 and
zero verification requests or results. [Termination evidence and outcome](compatibility.md#phase-8-gke-recovery-and-database-restore-2026-12-03)

1. Kubernetes recorded exit code 137 for the exact container that held the
   claim. The operator matched the Pod UID, container ID, and claim time before
   confirming the stop.
2. The replacement worker resumed the same run, thread, job, and operation
   under a new claim. The revision history stayed at sequences 1 and 2, and
   exactly one passing verification was recorded.

The recorded recovery run was `run-79d417c8f90a4d4082f16e60a15bacbd`.
The [runbook](gcp-deployment.md#confirmed-stop-recovery-in-gke) describes the
operator confirmation.

For a repeat of the interactive demo, remove the disposable stack and volume
as shown in the quickstart, then start again from the broken seed.
