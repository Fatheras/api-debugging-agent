# Phase 6 follow-up after usage settlement

The live follow-up uses commit `f1c2d5c2aa1bca0909215d2179a3283b5959edf7`
and the successful adaptive and fixed validation already recorded for
`pg-query-key`. The historical benchmark remains the comparison baseline.
[Saved validation](../phase6-budget-admission/validation.json) ·
[Original report](../phase6-benchmark/REPORT.md)

## Frozen comparison

- Suite `investigations-v1`, the same 12 held-out cases, and three trials
  per workflow. Live cells use the original isolated `--apply` path.
- Vertex `gemini-3.8-flash`, `global`, `v1`, and the same project
  fingerprint. The input estimate limit is 45,000 serialized UTF-8 bytes,
  the run allowance is 300,000 tokens, and the estimated cost ceiling is
  $0.30 per attempt. Output, time, attempt, and pricing settings come from
  the same [profile](../phase6-benchmark/profile-45000.sh).
- Corpus snapshot
  `0bd8bf4ab4252caff98f05d38792e9fdb61911c087cc10863886109753024b4d`.
  The investigation source changed for budget diagnostics and settlement.
  The prompt text was checked against the original live revision.
- The original 72 offline cells are carried forward. The combiner checks
  the suite fingerprint, each case and fixture version, and the hashes
  of the suite, scorer, fixture code, and trial verifier. The original
  offline metrics were reproduced with the same `eval-score` used for
  the follow-up. The combined score preserves each source checkpoint's
  digest, revision, and budget profile.

## Outcome comparison

Both saved matrices have **144/144 cells**, with no missing or interrupted
cells. The follow-up contains **72 new Vertex attempts** and the original
72 offline attempts. Every workflow has 36 attempts, including 21 supported
attempts. The verification target requires at least 17/21 for each live
workflow.

| Workflow | Verified original | Verified follow-up | Structured false resolutions original → follow-up | Input refusals original → follow-up | Token/cost reservation refusals original → follow-up | 80% live target |
|---|---:|---:|---:|---:|---:|---|
| Adaptive | 0/21 | 0/21 | 0/36 → 0/36 | 6 → 28 | 28 → 0 | Missed |
| Fixed | 0/21 | 0/21 | 0/36 → 0/36 | 11 → 25 | 14 → 0 | Missed |
| Deterministic | 21/21 | 21/21 | 0/36 → 0/36 | 0 → 0 | 0 → 0 | Offline baseline |
| Blind | 15/21 | 15/21 | 0/36 → 0/36 | 0 → 0 | 0 → 0 | Offline baseline |

Neither live workflow reached a candidate trial or an apply on a held-out
case in either run. Verified resolution was 0/7 on each of the three live
repeats, per workflow. The successful validation applies are stored
separately and excluded from these denominators.

After settlement, the dominant refusal was the unchanged input guard.
Adaptive refusals measured 45,075–52,495 serialized UTF-8 bytes, and fixed
refusals measured 45,131–53,720, against the 45,000-byte input limit.
All 53 refused calls still had enough charged-token and cost headroom for
another full reservation, based on the stored diagnostics. The run also
retained 16 repeated-action stops, two Vertex HTTP 504 failures, and one
accepted diagnosis. Every attempted cell has a terminal record.

## Live resource comparison

| Workflow and run | Vertex calls | Responses with usage | Provider tokens | Estimate from usage | Gross reserved tokens | Gross reserved estimate | Charged tokens | Charged estimate |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| Adaptive original | 209 | 208 | 751,806 | $0.70076250 | 10,261,064 | $10.26399 | 10,261,064 | $10.26399 |
| Fixed original | 196 | 195 | 1,197,710 | $1.18769250 | 9,622,816 | $9.62556 | 9,622,816 | $9.62556 |
| Adaptive follow-up | 289 | 288 | 1,303,203 | $1.23636525 | 14,188,744 | $14.19279 | 1,352,299 | $1.28547525 |
| Fixed follow-up | 236 | 235 | 1,499,077 | $1.43903775 | 11,586,656 | $11.58996 | 1,548,173 | $1.48814775 |
| Follow-up total | 525 | 523 | 2,802,280 | $2.67540300 | 25,775,400 | $25.78275 | 2,900,472 | $2.77362300 |

The usage estimate applies the configured rates of $0.75 per million
reported prompt tokens and $3.75 per million reported candidate and
thought tokens. The original admission balance charged each dispatch's
full reservation. The follow-up charged estimate includes two full
reservations for dispatches without provider usage. Pricing estimates
exclude provider invoice data.

## Review and checks

Reviewer `stas` confirmed verdicts for **7/144** attempts. These cover the
three deterministic trials for `pg-cap-one`, the three for
`ver-object-selected`, and fixed trial 1 for `ok-event-updates`. The three
deterministic `uns-delivery-unavailable` trials were skipped. Their cited
request payloads are absent from the saved records.

| Workflow | Reviewed | Unreviewed | Diagnosis correct | Citations supported | Joint repair quality |
|---|---:|---:|---:|---:|---:|
| Adaptive | 0 | 36 | 0/0 | 0/0 | 0/0 |
| Fixed | 1 | 35 | 1/1 | 1/1 | 0/0 |
| Deterministic | 6 | 30 | 6/6 | 3/6 | 3/6 |
| Blind | 0 | 36 | 0/0 | 0/0 | 0/0 |
| **Total** | **7** | **137** | **7/7** | **4/7** | **3/6** |

Joint repair quality counts reviewed supported attempts with recorded
verification, a correct diagnosis, and supported citations. The reviewed
fixed attempt was a healthy case and falls outside that denominator.
`0/0` means there were no eligible annotations.

Of the 137 unreviewed attempts, **116 lack material for a complete review**
under this checklist. In 113, the saved result contains no case-specific
diagnosis, clarification, or repair rationale. This includes 71 live stops
before a substantive answer, 36 blind results with generic insufficiency
or search rationale, and six deterministic results with generic
insufficiency. The other three are the skipped trials with missing cited
payloads. **21** other attempts remain unreviewed. These are review-coverage
counts from the saved packet. The scorer includes all 137 in its unreviewed
total.

The annotated offline rescore left the mechanical outcome counts unchanged.
Adaptive and fixed each verified **0/21** supported attempts and missed the
**80%** live target. False resolution remains **0/36** for each workflow with
the supplied annotations. Prose claims in unreviewed attempts remain outside
that human check.

The saved artifacts were rescored with `eval-score`. The checks confirmed
144 unique case/workflow/trial keys per matrix, matching case and fixture
versions, exact source checkpoint digests, unchanged offline score groups,
and review coverage for every combined attempt. Both historical artifact
directories are byte-for-byte unchanged. The offline budget and journal
check passed **9 tests**. The focused combiner check, live configuration
preflight, deterministic offline preflight, and `git diff --check` passed.

[Live checkpoint](held-out-live.json) · [Pre-review scores and provenance](scores.json) ·
[Review packet](review-packet.json) · [Checklist](REVIEW-CHECKLIST.md) ·
[Confirmed annotations](review-annotations.json)

## Reproduction

The existing profile expects the indexed local corpus, the same benchmark
database and an authorized Vertex account. The follow-up launcher resumes
missing cells from its checkpoint. It advances after a recorded input
refusal and stops for other infrastructure blockers. The archived live
validation stays separate.

```bash
export UV_CACHE_DIR=/tmp/api-debugger-uv
docker compose up -d --wait postgres
source eval/phase6-benchmark/profile-45000.sh
uv run --offline --frozen --no-sync python -m api_debugger.cli preflight \\
  --component worker --mode live > eval/phase6-follow-up/live-preflight.json
uv run --offline --frozen --no-sync python eval/phase6-follow-up/run-live.py \\
  /tmp/api-debugger-phase6-follow-up-live-scored.json

uv run --offline --frozen --no-sync python eval/phase6-benchmark/combine-held-out.py \\
  eval/phase6-benchmark/held-out.json eval/phase6-benchmark/held-out-45000.json \\
  /tmp/api-debugger-phase6-follow-up-original.json
uv run --offline --frozen --no-sync python -m api_debugger.cli eval-score \\
  --report /tmp/api-debugger-phase6-follow-up-original.json \\
  --reviews eval/phase6-benchmark/review-annotations.json \\
  > /tmp/api-debugger-phase6-follow-up-original-scored.json

uv run --offline --frozen --no-sync python eval/phase6-follow-up/combine.py \\
  /tmp/api-debugger-phase6-follow-up-combined.json
uv run --offline --frozen --no-sync python -m api_debugger.cli eval-score \\
  --report /tmp/api-debugger-phase6-follow-up-combined.json \\
  --review-packet eval/phase6-follow-up/review-packet.json \\
  > /tmp/api-debugger-phase6-follow-up-combined-scored.json
```

Score the confirmed annotations offline from the saved combined checkpoint.
The combiner above checks that the checkout is at the recorded follow-up
revision when rebuilding that checkpoint.

```bash
export UV_CACHE_DIR=/tmp/api-debugger-uv
uv run --offline --frozen --no-sync python -m api_debugger.cli eval-score \
  --report /tmp/api-debugger-phase6-follow-up-combined.json \
  --reviews eval/phase6-follow-up/review-annotations.json \
  > /tmp/api-debugger-phase6-follow-up-reviewed-scored.json
```
