# API Debugging Agent

[![Quality checks](https://github.com/Fatheras/api-debugging-agent/actions/workflows/quality.yml/badge.svg?branch=main)](https://github.com/Fatheras/api-debugging-agent/actions/workflows/quality.yml)

A customer sync reports success, but updates to existing customers never
arrive. The webhook is subscribed to `customer.created` instead of
`customer.updated`.

API Debugging Agent investigates failures in a synthetic HTTP lab, tests
configuration changes in isolation, and verifies the saved result after
operator approval.

![Proposal review view showing diagnosis, exact /event_type diff from customer.created to customer.updated, delivery receipt evt-42-created, and versioned API contract excerpt](docs/assets/demo/02-review-proposal.png)

*Local browser console running the scripted stub (`AGENT_MODE=stub`,
`model_id=scripted-gemini`) against local PostgreSQL, MCP, and synthetic HTTP
fixtures.*

- [70.8-second walkthrough recording (WebM/VP9, silent, 1.85 MB)](docs/assets/demo/webhook-demo-walkthrough.webm) — download or play locally (GitHub does not reliably play repository-relative WebM inline).
- [Sanitized live GKE webhook report (December 2, 2026)](docs/examples/webhook-report.md)
- [Additional screenshots, provenance, and operational measurements](docs/demo.md#visual-evidence)

## Local quickstart

Prerequisites: Bash, [uv](https://docs.astral.sh/uv/), Docker with Compose
v2.24.4+, `jq`, `curl`, `flock`, and a browser. First run downloads pinned
Python 3.13 dependencies, checksummed local embedding files, and Docker images;
later runs reuse caches and preserve demo state. The managed demo uses the
nonbillable scripted stub (`AGENT_MODE=stub`) and requires no cloud credentials
or paid inference.

Run these commands from the repository root:

```bash
./scripts/demo.sh up
```

PostgreSQL and MCP stay private on the Compose network; only loopback
[http://127.0.0.1:8000/](http://127.0.0.1:8000/) is published. Retrieve the
disposable local operator credential:

```bash
jq -er '.app_operator_credential' .cache/managed-demo/state.json
```

Fresh seeds start at `config_seq 1` (`customer.created`):

1. Open [http://127.0.0.1:8000/](http://127.0.0.1:8000/) and paste the local
   operator credential (held in React memory only).
2. Click **Fill webhook demo**, leave **Expected Event** as **Unspecified**,
   and click **Start Investigation**.
3. Select `customer.updated` at **Clarification Required** and submit.
4. Open **Review Proposed Change** and inspect the receipt, versioned contract
   excerpt, `/event_type` diff, and trial evidence.
5. Click **Approve & Apply** to reach `resolved_verified` (`config_seq 1 → 2`),
   or **Reject Proposal** to keep `config_seq 1` (`diagnosed`).

```bash
./scripts/demo.sh status   # Read-only check (exit 0 ready, 3 absent, 1 unhealthy/stopped)
./scripts/demo.sh down     # Stop runtime; preserve database volume, history, and caches
./scripts/demo.sh reset    # DESTRUCTIVE (managed demo DB only): fresh seq 1 seed
```

`down` followed by `up` preserves demo state. `reset` is **destructive** to
recognized `api-debugger-managed-demo` history only and refuses active, queued,
claimed, or unfinished work. See
[docs/demo.md](docs/demo.md#managed-demo-lifecycle-and-troubleshooting) for
troubleshooting, and
[docs/local-development.md](docs/local-development.md#manual-quickstart-disposable-developer-stack)
for the separate disposable manual Compose stack (`127.0.0.1:55432`).

## Architecture

```mermaid
flowchart TD
    UI["Browser console and FastAPI"]
    EXEC["Durable worker (LangGraph)"]
    MCP["Authenticated MCP tools and synthetic HTTP lab"]
    DOCS["Versioned docs (hybrid FTS + pgvector)"]
    TRIAL["Isolated candidate trial (up to 4 legs)"]
    APPROVAL["Operator approval (exact diff and revision)"]
    APPLY["Apply and post-commit verification"]
    LAB["Synthetic HTTP lab (saved config check)"]
    DB[("PostgreSQL (queue, checkpoints, revisions, evidence)")]

    UI -->|"Submit, inspect, approve"| DB
    EXEC <-->|"Claim job, checkpoint, record"| DB
    EXEC <-->|"Scoped observations"| MCP
    MCP <-->|"Pinned snapshot"| DOCS
    EXEC -->|"Bounded candidate diff"| TRIAL
    TRIAL -->|"Passing trial"| APPROVAL
    APPROVAL -->|"Approved proposal rev"| APPLY
    APPLY -->|"Saved config + regression"| LAB
    APPLY -->|"Revision, operation, result"| DB
```

LangGraph and the configured model backend (Vertex AI Gemini or the scripted
stub) choose observations, clarification questions, and candidate diffs within
hard budgets. Independent deterministic Python code validates proposals, runs
isolated HTTP trials, enforces approval binding, applies revisions via
compare-and-swap, and executes post-commit checks. When a candidate runs,
cached baseline evidence is reused if the baseline revision and fixture match;
a passing trial executes baseline reproduction, candidate verification, healthy
regression, and repeat baseline reproduction, while a candidate or regression
failure stops before later legs.

See [Architecture overview in docs/local-development.md](docs/local-development.md#architecture-overview)
for the detailed diagram including optional Cloud Storage export.

## Supported failure scenarios

| Fault family | Observable failure | Interface |
| --- | --- | --- |
| Pagination configuration | Sync silently drops later pages due to a wrong cursor field, query key, or request cap. | CLI, MCP, evaluation suite |
| API version and response shape | Client calls `v2` with the `v1` records selector and misses `data.customers`. | CLI, MCP, evaluation suite |
| Webhook subscription | Endpoint accepts `customer.created` while existing-customer updates (`customer.updated`) are missed. | Browser console, CLI, MCP, evaluation suite |

## Verification and results

| Check or evaluation | Mode / date | Recorded result | Source |
| --- | --- | --- | --- |
| Hosted application CI | Stub / `0bb0798` (Dec 30, 2026) | `695` offline, `115` integration, `9` recorder, `7` Playwright, `12` deployment config tests passed; Pyright `0` errors; manual image release skipped by design on push | [Quality run](https://github.com/Fatheras/api-debugging-agent/actions/runs/52864414496), [Deployment run](https://github.com/Fatheras/api-debugging-agent/actions/runs/52864414407) |
| Deterministic evaluation gate | Scripted stub / `0bb0798` (Dec 30, 2026) | All 3 splits (`36` cases, `20` templates) passed semantic checks; hybrid Recall@5 gate (`0.85`) passed | [Quality run](https://github.com/Fatheras/api-debugging-agent/actions/runs/52864414496) |
| Retrieval comparison | Snapshot pinned (34 labeled queries) | Hybrid `100%` mean Recall@5 (`30/30` labeled sections); keyword-only `96.4%` (`29/30`) across 28 answerable queries; 6 unanswerable recorded separately | [docs/evaluation.md](docs/evaluation.md#retrieval-and-human-review) |
| Deterministic held-out baseline | Offline (Nov 29, 2026) | `21/21` supported attempts verified; `0/36` structured false resolutions | [Original report](eval/phase6-benchmark/REPORT.md) |
| Blind-search held-out baseline | Offline (Nov 29, 2026) | `15/21` supported attempts verified; `0/36` structured false resolutions | [Original report](eval/phase6-benchmark/REPORT.md) |
| Live Vertex AI held-out workflows | Vertex `gemini-3.8-flash` (Nov 29, 2026) | Adaptive `0/21` and fixed `0/21` supported attempts verified (below 80% target); `0/36` structured false resolutions each | [Follow-up report](eval/phase6-follow-up/REPORT.md) |
| Recorded GKE webhook investigation | Vertex `gemini-3.8-flash` (Dec 2, 2026) | One verified repair (`resolved_verified`, `config_seq 1 → 2`, authorized GCS export readback) | [webhook-report.md](docs/examples/webhook-report.md) |

Scripted-stub runs verify pipeline and verification logic, not live model
accuracy. Mean Recall@5 averages per-query recall across the 28 answerable
queries, while `30/30` and `29/30` count individual labeled evidence sections;
only the hybrid Recall@5 threshold (`0.85`) is enforced by CI, and keyword-only
is a comparison metric.

In the November 29 held-out matrices (`12` cases × `3` repeats per workflow),
neither live Vertex AI workflow reached a candidate trial or apply. Fixing
usage settlement eliminated token/cost reservation refusals (`42 → 0`), leaving
the unchanged `45,000`-byte serialized input guard as the dominant blocker
(`53/72` follow-up attempts). The December 2 GKE webhook run is an individual
result after bounded retrieval and `enum` patch schema normalization; no newer
full live held-out benchmark has been run. See [docs/evaluation.md](docs/evaluation.md)
for full details and human-review coverage (`7/144` follow-up attempts).

## Key engineering decisions

- **Durable PostgreSQL-backed execution:** Jobs, LangGraph checkpoints (strict
  msgpack), proposals, approvals, operations, and verification results persist
  in PostgreSQL using a non-DDL runtime role (`app_runtime`).
- **Evidence-based investigation and bounded changes:** Read-only, scope-pinned
  MCP tools gather observations and versioned docs (`customer-events-v1`);
  proposals accept only allowlisted typed paths citing current evidence and
  pause for clarification when intent is ambiguous.
- **Isolated verification and explicit approval:** Candidates run on fresh
  loopback fixtures before review. Approval binds operator identity, proposal
  revision, baseline revision, and candidate fingerprint.
- **Idempotency:** Console `POST` routes require `Idempotency-Key` (replays
  reuse stored records; conflicts/stale decisions return HTTP `409`). Duplicate
  `review apply` calls with the same `operation_id` return the stored outcome.
- **Saved-state verification and conditional rollback:** Only passing
  saved-config and healthy-regression checks reach `resolved_verified`. Failed
  verification restores the previous config as a new revision only when a
  compare-and-swap confirms the applied revision is still current.
- **Confirmed-stop recovery:** A single worker leaves unfinished claims parked
  across crashes; after operator exit confirmation, recovery resumes from the
  recorded operation without re-applying a committed diff, or parks ambiguous
  mutation records with `recovery_required`.

## Limitations

- Operates on a synthetic HTTP lab, not arbitrary external APIs.
- Live Vertex AI held-out workflows scored `0/21` each in November 2026; no
  complete live re-evaluation has run after the December 1 retrieval and schema
  fixes.
- The browser console queue supports only the `lab-demo` webhook fixture.
- Recovery assumes a single worker (`strategy.type: Recreate` in Helm) and
  operator confirmation of process exit; it is not unconditional exactly-once
  execution.
- Dedicated live verification of ordered multi-call tool-response handling
  (mixed successful, failing, and pre-dispatch-rejected calls in one turn)
  remains unrun.
- Most archived evaluation attempts remain unreviewed by humans (`137/144` in
  the follow-up matrix).

## Documentation

- [Demo guide, visual evidence, and operational records](docs/demo.md)
- [Sanitized live webhook report](docs/examples/webhook-report.md)
- [Evaluation results and review coverage](docs/evaluation.md)
- [Local development, verification commands, and CI](docs/local-development.md)
- [Private GKE deployment and recovery runbook](docs/gcp-deployment.md)
- [Compatibility and verification record](docs/compatibility.md)
- [Architecture decision records](docs/adr/0001-adaptive-and-fixed-workflows.md)
- [Lab HTTP and MCP contracts](docs/pagination-scenario.md)
