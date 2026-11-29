# Phase 6 benchmark, 2026-11-29

**All 144 held-out cells are recorded.** Both workflows passed `pg-query-key`
validation under the revised profile. On held-out supported cases, adaptive
and fixed each verified **0/21**. Their 72 live cells are in a separate
checkpoint, and the 72 offline records retain their original provenance.

## Frozen inputs

- Base Git revision `4502df55406c73cd74c4fc1d44ee57608722e42d`, plus the
  uncommitted journal and reporting changes. Both checkpoints record the
  Python source hash `41de69dcc5bec817d1782d2f28a981f84d5a6139d4326a2b8e55db6fab406a33`
  and prompt source hash `09a6a893eb397c66891f4c5fdbe05e83d7bc5317d275983c6482e70304cb9c8f`.
  Prompt text, the suite manifest, and grading rules were held fixed.
- Suite `investigations-v1`, manifest SHA-256
  `1be1bd470b7691dc0b5d1c07dced640f5eec1d986d8704f040399bc3ef58ff2e`.
  Corpus snapshot `0bd8bf4ab4252caff98f05d38792e9fdb61911c087cc10863886109753024b4d`.
- Vertex target `gemini-3.8-flash`, `global`, `v1`. The active gcloud
  project matched the ADC quota project. The checkpoints record a project
  fingerprint and [the profile](profile.sh) reads the project from gcloud.
- Per run, the profile allows 15 model turns, 25 MCP calls, three trials,
  100 lab HTTP requests, 150,000 reserved tokens, 300 active seconds,
  and $0.30 estimated cost. Each model call has a 16,000 input allowance,
  4,096 output-token ceiling, 30-second timeout, and one physical dispatch.
  Verification has its own 100 HTTP request and 300-second ceilings.
  The recorded pricing is $0.75/input million and $3.75/output million.
  The reserved estimate is separate from provider billing.

## Original live validation at 16,000

Configuration preflight passed. The supported validation case
`pg-query-key` used real Vertex and loopback MCP over the existing evaluation
path. Neither workflow reached a candidate trial or post-apply verification.

| Workflow | Physical model attempts | MCP calls | Provider responses with usage | Provider total tokens | Reserved tokens | Reserved cost |
|---|---:|---:|---:|---:|---:|---:|
| Adaptive | 2 | 3 | 2 | 3,740 | 40,192 | $0.05472 |
| Fixed | 0 | 3 | 0 | Unavailable | 0 | $0 |

Both stopped with `budget_exhausted` / `input_allowance_exceeded`. The
runner compares serialized request bytes, including the SDK config and
tool declarations, to the 16,000 input allowance before dispatch. Adaptive
hit it before its third model call after collecting request observations.
Fixed hit it before its first call after prefetching context, request,
and docs. The adaptive provider usage records 3,152 prompt, 164 candidate,
and 424 thought tokens. The blocker was the local input guard. The two
responses established Vertex access for those calls.

See the [validation attempt records](validation.json) and
[configuration preflight](live-preflight.json).

## Live validation resume at 32,000

The resume used Git revision `4d88718d3bc6edffd1d7618e5732a36df8801808`
and the same prompt, source and suite hashes, Vertex target, corpus, and
apply path. The only budget change was the per-request input allowance
from 16,000 to 32,000. The total reservation ceiling remained 150,000
tokens and $0.30 per run.

| Validation attempt | Model calls | Provider total tokens | Reserved tokens | Reserved cost | Outcome |
|---|---:|---:|---:|---:|---|
| Adaptive | 4 | 10,401 | 144,384 | $0.15744 | Total token reservation exhausted before call 5 |
| Fixed | 4 | 22,002 | 144,384 | $0.15744 | `input_allowance_exceeded` before call 5 |
| Fixed diagnostic replay | 3 | 16,819 | 108,288 | $0.11808 | `resolved_verified` |

Each model dispatch reserves 36,096 tokens (32,000 input plus 4,096 output).
After four dispatches, 5,616 remained. The fifth dispatch at the same
allowance would reserve 180,480 in total. The original fixed refusal
establishes an estimated serialized size of **at least 32,001 bytes**
against the **32,000** limit. The journal retained the refusal code and
left out the original request bytes and size. A size-only wrapper around
the existing guard collected refusal measurements during one fixed replay.
That replay passed in three calls and produced no refusal. The original
exact estimate could not be recovered. An input allowance large enough for
the original fifth request could not fit the remaining reservation.

The fixed replay applied the cursor-key correction and passed three
verification HTTP requests, including the saved outcome and healthy
regression checks. The stored verified revision is
`58bccda6424800b3109f6f6aa99ca4583495ee5169ccd055ebf2e3648fac6293`.
Adaptive verified **0/1**, fixed verified **1/2** across its original
attempt and replay, and false resolution was **0/1** and **0/2** respectively.
These three resume attempts recorded 49,222 provider tokens and $0.43296
in cumulative reserved estimates. No 32,000 allowance was frozen for
the held-out matrix because the adaptive validation gate remains blocked.

[Validation attempts](validation-32000.json) ·
[Fixed replay](validation-fixed-measured.json) ·
[Validation review packet](validation-32000-review-packet.json) ·
[Fixed replay review packet](validation-fixed-review-packet.json)

### Resume commands

From the repository root with the indexed corpus and benchmark database:

```bash
export UV_CACHE_DIR=/tmp/api-debugger-uv
docker compose up -d --wait postgres
source eval/phase6-benchmark/profile.sh
export PROBE_INPUT_TOKEN_ALLOWANCE=32000
uv run --offline --frozen --no-sync python -m api_debugger.cli preflight \
  --component worker --mode live > eval/phase6-benchmark/live-preflight-32000.json
uv run --offline --frozen --no-sync python -m api_debugger.cli eval-run --live --apply \
  --case pg-query-key --trials 1 --max-runs 4 --workflow adaptive --workflow fixed \
  --checkpoint eval/phase6-benchmark/validation-32000.json
uv run --offline --frozen --no-sync python eval/phase6-benchmark/measure-input.py \
  eval/phase6-benchmark/validation-fixed-input.jsonl eval-run --live --apply \
  --case pg-query-key --trials 1 --max-runs 4 --workflow fixed \
  --checkpoint eval/phase6-benchmark/validation-fixed-measured.json
uv run --offline --frozen --no-sync python -m api_debugger.cli eval-score \
  --report eval/phase6-benchmark/validation-32000.json \
  --review-packet eval/phase6-benchmark/validation-32000-review-packet.json
uv run --offline --frozen --no-sync python -m api_debugger.cli eval-score \
  --report eval/phase6-benchmark/validation-fixed-measured.json \
  --review-packet eval/phase6-benchmark/validation-fixed-review-packet.json
```

The offline checkpoint was rescored in place as an input without changing
its bytes. Its 72 original attempts and provenance remain intact. All
three resumed validation attempts await human review, separate from the
72 held-out entries.

## Live validation at 45,000

Both `pg-query-key` validation attempts reached `resolved_verified` and
recorded provider usage. No pre-send guard refused either validation attempt.
The [revised profile](profile-45000.sh) pins a 45,000 input allowance and a
300,000 total token reservation ceiling. It keeps the 4,096 output ceiling,
$0.30 per-run cost cap, pricing, and other limits. Git revision
`4d88718d3bc6edffd1d7618e5732a36df8801808` and the source, prompt, suite,
and corpus fingerprints are recorded in the new journal. The prompt,
fixtures, and grading rules are unchanged.

| Workflow | Model calls | Provider prompt tokens | Provider total tokens | Usage-based estimate | Reserved tokens | Reserved estimate |
|---|---:|---:|---:|---:|---:|---:|
| Adaptive | 6 | 19,136 | 21,352 | $0.022662 | 294,576 | $0.29466 |
| Fixed | 5 | 25,565 | 27,633 | $0.026929 | 245,480 | $0.24555 |

Usage-based estimates price provider-reported prompt tokens at the input
rate and candidate plus thought tokens at the output rate. Reservations
use the full allowance for each dispatched call. These figures are
estimates under the configured pricing, with no provider invoice data.

Adaptive verified revision
`10cf4c776c2453f2d1ffc6b3eaa1da8b70a37d45f746d50fa8d91406b89c4596`.
Fixed verified revision
`01a6ec8793d1b4009ca8d76de6d957fb2ae93e5418cc332258e1e8d7668d9af4`.
Both records include a passing saved outcome and healthy regression.
The scorer returned **1/1 verified** and **0/1 false resolutions** for
each workflow. Both validation reports await human review.

[Validation journal](validation-45000.json) ·
[Validation review packet](validation-45000-review-packet.json) ·
[Configuration preflight](live-preflight-45000.json)

## Held-out results

Each workflow has 36 recorded attempts. The supported denominator is
21 (seven cases across three trials). Clarification and escalation use
nine attempts (six ambiguous and three unsupported). Unnecessary changes
use three healthy attempts.

| Workflow | Passing candidate trial | Verified resolution | First-candidate verified | False resolution | Clarification or escalation | Unnecessary change |
|---|---:|---:|---:|---:|---:|---:|
| Deterministic | 21/21 | 21/21 | 21/21 | 0/36 | 9/9 | 0/3 |
| Blind | 15/21 | 15/21 | 9/21 | 0/36 | 6/9 | 3/3 |
| Adaptive (Vertex) | 0/21 | 0/21 | 0/21 | 0/36 | 0/9 | 0/3 |
| Fixed (Vertex) | 0/21 | 0/21 | 0/21 | 0/36 | 0/9 | 0/3 |

Trial-success and verified counts were identical across repeats within each
workflow. Deterministic was **7/7, 7/7, 7/7**, blind was **5/7, 5/7, 5/7**,
and adaptive and fixed were each **0/7, 0/7, 0/7**. All workflows had
**0/12** false resolutions on each repeat. The 36 verified applies used
recorded outcome and regression checks. The other 108 attempts skipped
apply. Two live attempts are classified as failed and all 144 produced
investigation reports.

| Workflow | Lab trials | Investigation HTTP | Verification HTTP | Setup HTTP | Direct corpus queries | Sum of attempt seconds |
|---|---:|---:|---:|---:|---:|---:|
| Deterministic | 21 | 273 | 108 | 117 | 21 | 4.78 |
| Blind | 57 | 267 | 84 | 117 | 27 | 4.55 |

Both baselines used zero model attempts and zero MCP calls. Blind search
spent its three tries on selector, continuation field, and cursor-key
changes before reaching the relevant request-cap setting in
`pg-cap-one` and `pg-cap-two`. It proposed changes in all three healthy
repeats, with no apply. It ended with insufficient evidence in the
unsupported delivery outage. The deterministic baseline escalated the
observed service failure.

### Live resource usage and failure modes

| Live workflow | Vertex attempts | Responses with usage | Provider prompt tokens | Provider total tokens | Usage-based estimate | Reserved tokens | Reserved estimate | MCP calls | Attempt seconds |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| Adaptive | 209 | 208 | 706,170 | 751,806 | $0.700763 | 10,261,064 | $10.26399 | 282 | 600.92 |
| Fixed | 196 | 195 | 1,101,240 | 1,197,710 | $1.187693 | 9,622,816 | $9.62556 | 287 | 867.39 |
| Total | 405 | 403 | 1,807,410 | 1,949,516 | $1.888455 | 19,883,880 | $19.88955 | 569 | 1,468.31 |

The usage-based estimate covers the 403 responses with provider metadata.
It prices reported prompt tokens at $0.75/million and reported candidate plus
thought tokens at $3.75/million. The reserved estimate covers all 405
dispatches. The benchmark has no provider invoice data. Neither live
workflow reached a candidate trial or verification in the held-out run.

| Terminal outcome | Adaptive | Fixed |
|---|---:|---:|
| Token and cost reservation guard | 28 | 14 |
| Input guard | 6 | 11 |
| Repeated action | 1 | 7 |
| Accepted diagnosis | 0 | 2 |
| Model failure | 1 | 1 |
| Invalid action | 0 | 1 |

The adaptive model failure was a timeout. Fixed recorded a Vertex HTTP 504.
The 42 token-and-cost guard refusals all came after six calls, with 294,576
tokens and $0.29466 reserved. The next request needed 49,096 tokens
and $0.04911, with 5,424 tokens and $0.00534 remaining. The 17 input
refusals measured 45,112 to 53,961 serialized bytes against the 45,000
allowance. The first fixed `pg-cap-one` refusal measured 47,838 bytes
after six calls and had the same remaining allowances. The journal retains
each refused cell and the runner advanced to the next unattempted one.
The final journal records the last input refusal and has zero missing
cells.

[Live checkpoint](held-out-45000.json) · [Guard measurements](held-out-45000-guards.jsonl) ·
[Combined scores and source provenance](scores-45000.json)

## Retrieval and review

Both retrieval modes used all 34 labeled queries against the same snapshot,
public scope, and top five. Query-averaged recall@5 uses the **28 answerable
queries**. It was **100% hybrid** and **96.4% keyword-only**, both above the
85% target. The corresponding evidence-label hit rates are **30/30** and
**29/30**. Keyword-only missed the event-types section on paraphrase query
`pa-05`. The six unanswerable queries are recorded separately.

No human annotations were supplied. The [review packet](review-packet.json)
has 144 held-out entries with the authored mechanism, report, citations and
available verification, plus annotation drafts. Submit completed entries
using [the annotation array](review-annotations.json) and the scoring
command below. Diagnosis and citation review coverage is **0/144**. Joint
repair quality has **0 reviewed supported attempts out of 84** recorded
supported attempts, so its rate is undefined. Zero observed false
resolutions applies to recorded structured outcomes across all four workflows. Prose claims and the
ambiguous and unsupported dispositions still require human review.

## Reproduction

Run from the repository root. The indexed corpus and cached embedding model
are the same prerequisites as for `eval-smoke`. Use a new checkpoint path
for a fresh run. Reusing a checkpoint keeps recorded cells and requires
matching source, model, budgets, and corpus.

```bash
export UV_CACHE_DIR=/tmp/api-debugger-uv
docker compose up -d --wait postgres
docker compose exec -T postgres createdb -U checkpoint phase6_benchmark
source eval/phase6-benchmark/profile.sh

uv run --offline --frozen --no-sync python -m api_debugger.cli preflight \\
  --component worker --mode live > eval/phase6-benchmark/live-preflight.json
OPERATOR_DATABASE_URL="$EVAL_DATABASE_URL" \\
  uv run --offline --frozen --no-sync python -m api_debugger.cli db-migrate

uv run --offline --frozen --no-sync python -m api_debugger.cli eval-run --live --apply \\
  --case pg-query-key --trials 1 --max-runs 4 --workflow adaptive --workflow fixed \\
  --checkpoint eval/phase6-benchmark/validation.json
# Run the fixed validation cell left untouched after the adaptive budget refusal.
uv run --offline --frozen --no-sync python -m api_debugger.cli eval-run --live --apply \\
  --case pg-query-key --trials 1 --max-runs 4 --workflow fixed \\
  --checkpoint eval/phase6-benchmark/validation.json

# The live profile supplies equivalent limits. Both selected workflows run offline.
uv run --offline --frozen --no-sync python -m api_debugger.cli eval-run --live --apply \\
  --split held-out --trials 3 --max-runs 144 --workflow deterministic --workflow blind \\
  --checkpoint eval/phase6-benchmark/held-out.json

uv run --offline --frozen --no-sync python -m api_debugger.cli eval-score \\
  --report eval/phase6-benchmark/held-out.json \\
  --reviews eval/phase6-benchmark/review-annotations.json \\
  --review-packet eval/phase6-benchmark/review-packet.json \\
  > /tmp/api-debugger-phase6-heldout-final-scored.json
uv run --offline --frozen --no-sync python -m api_debugger.cli eval-score \\
  --report eval/phase6-benchmark/validation.json \\
  > /tmp/api-debugger-phase6-validation-final-scored.json
```

## Reproduce the 45,000 profile run

Use the same database and corpus prerequisites above. These checkpoint paths
identify the archived run. A fresh run uses new checkpoint paths. Resuming
keeps recorded cells, including failures. The continuation helper advances
only after a new cell ends at the input guard.

```bash
export UV_CACHE_DIR=/tmp/api-debugger-uv
source eval/phase6-benchmark/profile-45000.sh
uv run --offline --frozen --no-sync python -m api_debugger.cli preflight \
  --component worker --mode live > eval/phase6-benchmark/live-preflight-45000.json
uv run --offline --frozen --no-sync python eval/phase6-benchmark/measure-input.py \
  eval/phase6-benchmark/validation-45000-guards.jsonl eval-run --live --apply \
  --case pg-query-key --trials 1 --max-runs 4 --workflow adaptive --workflow fixed \
  --checkpoint eval/phase6-benchmark/validation-45000.json
uv run --offline --frozen --no-sync python eval/phase6-benchmark/measure-input.py \
  eval/phase6-benchmark/held-out-45000-guards.jsonl eval-run --live --apply \
  --split held-out --trials 3 --max-runs 144 --workflow adaptive --workflow fixed \
  --checkpoint eval/phase6-benchmark/held-out-45000.json
uv run --offline --frozen --no-sync python eval/phase6-benchmark/run-live-45000.py \
  /tmp/api-debugger-phase6-live-45000-scored.json
uv run --offline --frozen --no-sync python eval/phase6-benchmark/combine-held-out.py \
  eval/phase6-benchmark/held-out.json eval/phase6-benchmark/held-out-45000.json \
  /tmp/api-debugger-phase6-combined-45000.json
uv run --offline --frozen --no-sync python -m api_debugger.cli eval-score \
  --report /tmp/api-debugger-phase6-combined-45000.json \
  --reviews eval/phase6-benchmark/review-annotations.json \
  --review-packet eval/phase6-benchmark/review-packet.json \
  > /tmp/api-debugger-phase6-combined-45000-scored.json
```

## Acceptance status

The versioned suite, isolated execution, both live validation applies,
complete held-out matrix, retrieval target, resumable checkpoint, and
failure analysis are recorded. Focused offline combination checks confirmed
that the two budget profiles stay separate and overlapping cells are
refused. Live configuration preflight, offline lab preflight, and
`git diff --check` passed. The 80% live verified-resolution target was
missed. Human diagnosis, citation support, and joint repair quality remain
unreviewed.
