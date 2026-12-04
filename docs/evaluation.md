# Evaluation results

The [versioned synthetic suite](../eval/investigations-v1.json) has 36 cases
from 20 templates (18 development, 6 validation, 12 held out). The held-out
matrix ran three independent trials for each case and workflow. Each workflow
has 36 attempts, of which 21 cover seven supported cases. The original and
follow-up matrices each recorded all 144 cells. The follow-up replaced the 72
live cells with new Vertex attempts and carried forward the 72 offline results.
[Original benchmark](../eval/phase6-benchmark/REPORT.md) ·
[Usage-settlement follow-up](../eval/phase6-follow-up/REPORT.md)

## Held-out comparison

| Workflow | Verified originally | Verified in follow-up | Verified per repeat | Structured false resolutions per matrix |
| --- | ---: | ---: | --- | ---: |
| Adaptive, live Vertex | 0/21 | 0/21 | 0/7, 0/7, 0/7 | 0/36 |
| Fixed, live Vertex | 0/21 | 0/21 | 0/7, 0/7, 0/7 | 0/36 |
| Deterministic, offline | 21/21 | 21/21 | 7/7, 7/7, 7/7 | 0/36 |
| Blind search, offline | 15/21 | 15/21 | 5/7, 5/7, 5/7 | 0/36 |

Both live workflows missed the **80% target**, which required at least
**17/21** verified supported attempts each. Neither reached a candidate trial
or apply on a held-out case in either matrix. After budget settlement changed,
token and cost reservation refusals fell from 42 to zero across both workflows.
The unchanged 45,000-byte input guard stopped 53/72 live follow-up attempts.
The successful `pg-query-key` validation applies belong to the separate
validation set. [Budget validation](../eval/phase6-budget-admission/REPORT.md#validation)

On the original offline matrix, first-candidate verification was 21/21 for
deterministic and 9/21 for blind search. Clarification or escalation was 9/9
and 6/9 respectively. Blind search proposed unnecessary changes in 3/3 healthy
attempts and none were applied. The deterministic workflow recorded 0/3
unnecessary changes. [Held-out details](../eval/phase6-benchmark/REPORT.md#held-out-results)

## Retrieval and human review

Both retrieval modes used the same snapshot, public scope, and top-five limit
on 34 labeled queries. Across 28 answerable queries, mean recall@5 was
**100% hybrid** and **96.4% keyword-only**. Evidence-label hits were **30/30**
and **29/30** respectively. Six unanswerable queries were recorded separately.
[Retrieval results](../eval/phase6-benchmark/REPORT.md#retrieval-and-review)

The original matrix had **0/144** human reviews. The follow-up had **7/144**
confirmed reviews (six deterministic attempts and one fixed healthy attempt).
The reviewed results were **7/7** correct diagnoses, **4/7** supported
citations, and **3/6** joint repair quality on eligible supported attempts.
The 137 unreviewed attempts include 116 with incomplete review material and
21 other attempts. The structured false-resolution counts cover recorded
outcomes. Human assessment of prose claims is limited to the reviewed attempts.
[Confirmed review coverage](../eval/phase6-follow-up/REPORT.md#review-and-checks)

## Later scenario checks

- **Live webhook on GKE.** A single synthetic webhook run reached
  `resolved_verified` after an operator approved the topic change. It advanced
  the config once and passed authorized GCS report and evidence readback.
  This is the [sanitized example](examples/webhook-report.md).
- **GKE recreation and restore.** The verified dump restored the same resolved
  run, config sequence 2, and its checkpoint records. The restored API used
  the nonbillable stub runtime and read the original GCS objects with matching
  hashes. This checked the lifecycle of an existing run. [Recreate record](compatibility.md#phase-8-teardown-verification-and-recreate-2026-12-03)
- **Hosted publishing.** The deployment workflow, image build, and registry
  digest lookup were validated locally. A GitHub-hosted release and OIDC push
  were recorded as `not_run` because the provider and repository variables
  were unset. Helm deployment was run from the authorized operator network.
  [Release check record](compatibility.md#phase-8-teardown-verification-and-recreate-2026-12-03)

The later scenario checks are separate from the held-out benchmark.
