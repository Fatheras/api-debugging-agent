# Phase 6 benchmark, 2026-11-29

**Partial.** The offline held-out matrix completed all 72 cells using the
configured limits. The live validation gate was blocked, leaving 72 held-out
cells untouched (36 adaptive, 36 fixed). The checkpoint lists each missing
cell by case, workflow, and trial. All 12 held-out cases have three independent
trials per offline workflow and a separate disposable integration per attempt.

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

## Live validation gate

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

## Held-out results

Each workflow has 36 recorded attempts. The supported denominator is
21 (seven cases across three trials). Clarification and escalation use
nine attempts (six ambiguous and three unsupported). Unnecessary changes
use three healthy attempts.

| Workflow | Passing candidate trial | Verified resolution | First-candidate verified | False resolution | Clarification or escalation | Unnecessary change |
|---|---:|---:|---:|---:|---:|---:|
| Deterministic | 21/21 | 21/21 | 21/21 | 0/36 | 9/9 | 0/3 |
| Blind | 15/21 | 15/21 | 9/21 | 0/36 | 6/9 | 3/3 |
| Adaptive (Vertex) | Pending | Pending | Pending | Pending | Pending | Pending |
| Fixed (Vertex) | Pending | Pending | Pending | Pending | Pending | Pending |

The three repeats produced identical trial-success and verified counts
within each baseline. Deterministic was **7/7, 7/7, 7/7** and blind was
**5/7, 5/7, 5/7**. Both had **0/12** false resolutions on each repeat.
All 36 verified applies across the two baselines used recorded outcome and
regression checks. Thirty-six attempts skipped apply because no candidate
was eligible. All 72 attempts returned reports and none failed at the
runner level.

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

## Retrieval and review

Both retrieval modes used all 34 labeled queries against the same snapshot,
public scope, and top five. Query-averaged recall@5 uses the **28 answerable
queries**. It was **100% hybrid** and **96.4% keyword-only**, both above the
85% target. The corresponding evidence-label hit rates are **30/30** and
**29/30**. Keyword-only missed the event-types section on paraphrase query
`pa-05`. The six unanswerable queries are recorded separately.

No human annotations were supplied. The [review packet](review-packet.json)
has 72 held-out entries with the authored mechanism, report, citations and
available verification, plus annotation drafts. Submit completed entries
using [the annotation array](review-annotations.json) and the scoring
command below. Diagnosis and citation review coverage is **0/72**. Joint
repair quality has **0 reviewed supported attempts out of 42** recorded
supported attempts, so its rate is undefined. Zero observed false
resolutions applies to the recorded offline cells. Prose claims and the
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

## Acceptance status

The versioned suite, durable evidence checks, offline baselines, retrieval
target, resumable checkpoint, and failure analysis are complete for the
recorded cells. The focused resume and comparison batch passed two tests.
Targeted Pyright, deterministic lab preflight, and `git diff --check`
passed. The live Vertex-to-verification validation gate, the 72 live held-out
cells, the 80% live verified-resolution target, the adaptive versus fixed
comparison, and human diagnosis and citation review remain pending.
