# Sanitized webhook investigation report

**Recorded live result.** This excerpt is based on the saved Vertex AI
webhook smoke on GKE from December 2, 2026. It retains the synthetic evidence
references, outcome, and measured checks. [Original verification record](../compatibility.md#phase-8-private-gke-live-vertex-and-gcs-smoke-2026-12-02)

| Field | Recorded value |
| --- | --- |
| Run | `run-7a182cbe105242a6bc26b2a9078fa52e` |
| Integration | `lab-demo`, synthetic events fixture, API `v1` |
| Agent | Live Vertex AI, `gemini-3.8-flash` |
| Final status | `resolved_verified` |
| Activity | 6 Vertex turns, 11 MCP calls, 1 candidate trial |

## Case and symptom

Customer updates are missing from the sync. The intended topic is
`customer.updated`. The saved subscription is `customer.created`. It receives
a valid create event, while the existing customer's updated values never
appear in the sync.

## Retrieved evidence

| Saved reference or citation | What it showed |
| --- | --- |
| `lab-demo:delivery:1` via `inspect_event_delivery` | Subscription `sub-1` was set to `customer.created`. The recorded create event was delivered and consumed. |
| `lab-demo:request:4` via `get_request_details` | `POST /v1/subscriptions` returned HTTP 201. Creating the subscription succeeded. |
| `CustomerEventType` and `POST /v1/subscriptions` via `search_docs` | The v1 contract defines `customer.updated` for changes to existing customers and accepts it as a subscription topic. [Versioned source](../../knowledge/corpus/customer-events.openapi.yaml) |

The citations were pinned to corpus snapshot
`0bd8bf4ab4252caff98f05d38792e9fdb61911c087cc10863886109753024b4d` and
source revision `customer-events-v1`. The wrong topic explains why the delivery
endpoint could succeed while the intended update was absent.

## Proposed diff and isolated trial

Proposal `proposal-bcf5031ae99e410db71acbaf2252a8f2`, revision 1.

```json
[
  {
    "path": "/event_type",
    "before": "customer.created",
    "after": "customer.updated"
  }
]
```

| Trial leg | HTTP requests | Customers observed / expected | Intended event consumed | Record values matched |
| --- | ---: | ---: | --- | --- |
| Baseline | 5 | 6 / 5 | No | No |
| Candidate | 5 | 5 / 5 | Yes | Yes |
| Healthy regression | 3 | 2 / 2 | Yes | Yes |
| Repeat baseline | 5 | 6 / 5 | No | No |

Trial `trial-f9eeb51aa4f94a0ba65e0d2980ddbe98` passed after 18 HTTP requests.
The repeat baseline reproduced the symptom on a fresh fixture.

## Approval and verified application

The operator approved proposal revision 1. Operation
`op-5915bf59b8504b029a05ca1ade0ee90e` advanced the saved config from sequence
1 to 2. Verification `verify-263ae334c8464d859bcba078982b9ba4` recorded eight
HTTP requests across the saved configuration (5/5 expected customers) and
the healthy regression (2/2). Both consumed `customer.updated` and preserved
the expected record values.

The version 3 GCS report and 13 evidence objects passed authorized readback.
The saved report SHA-256 was
`f096aa11258ce849f2acec3e1d1a0928f96e3b38ec3684d4f026516bf044c252`.
The [recreate record](../compatibility.md#phase-8-teardown-verification-and-recreate-2026-12-03)
records subsequent readback of the same run.

## Stub clarification

**Separate recorded stub behavior.** Starting with “A customer event is
missing from the sync” and an unspecified event produces
`clarification_required`. The stub asks “Which customer event should this
integration consume?” and offers `customer.created` and `customer.updated`.
Selecting `customer.updated` resumes the same local run and leads to
`candidate_ready_for_review`. [Recorded Compose smoke](../compatibility.md#phase-8-container-packaging-and-compose-smoke-2026-11-30)
