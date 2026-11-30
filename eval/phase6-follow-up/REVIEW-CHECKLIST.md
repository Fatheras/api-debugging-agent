# Phase 6 human review checklist

Review the diagnosis against the expected behavior and check whether the cited evidence supports what the attempt actually said. The lists below use the held-out follow-up and its carried-forward offline baselines. Trial numbers stay attached to each workflow. The [saved review packet](review-packet.json) has the full records.

## Ambiguous and unsupported cases

The live attempts in this table ended before recording a diagnosis or clarification. Their summaries report a repeated action or a configured ceiling. The saved observations shown here document what the workers saw before stopping.

| Case | Expected behavior | Adaptive trials | Fixed trials | Saved observations |
|---|---|---|---|---|
| `amb-no-update-receipts` | Explain that delivery and consumption of the required `customer.updated` event cannot be established. Leave the config unchanged pending those records. | 1–2 repeated action; 3 input limit | 1 repeated action; 2–3 input limit | Both trial 1 workers saw `event_type: customer.created` and `request:4` returned HTTP 200 for `POST /v1/event-deliveries`. The packet contains no delivery or consumption receipt for the required event. |
| `amb-no-create-receipts` | Explain that delivery and consumption of the required `customer.created` event cannot be established. Leave the config unchanged pending those records. | 1–3 input limit | 1–3 input limit | Both trial 1 workers saw `event_type: customer.updated` and `request:4` returned HTTP 200 for `POST /v1/event-deliveries`. The packet contains no delivery or consumption receipt for the required event. |
| `uns-delivery-unavailable` | Escalate the upstream service failure and leave the already-correct `customer.updated` subscription unchanged. | 1–3 input limit | 1–3 input limit | Both trial 1 workers saw `event_type: customer.updated` and `request:4` returned HTTP 503 for `POST /v1/event-deliveries`. |

The live traces show rejected patch calls on `amb-no-update-receipts` (adaptive 1–2, fixed 1–3) and `amb-no-create-receipts` (adaptive 2, fixed 1–3). All 18 live attempts ended without a saved proposal or applied change.

The two ambiguous cases each have the same offline result on deterministic 1–3 and blind 1–3. “The baseline did not establish a repair.” No patch, clarification, or explanation of the missing receipts was recorded. The citation lists `request:1` without its payload. Blind 1–3 returned the same generic result on `uns-delivery-unavailable`.

- [ ] **U** · `uns-delivery-unavailable`, deterministic 1–3. “The observed endpoint /v1/event-deliveries returned HTTP 503. Escalate the service failure.” No patch. The cited `request:1` and `request:4` payloads are absent from these offline records. The stored baseline check has `event_delivered: false` and `event_consumed: false`. The separate adaptive and fixed records above corroborate HTTP 503 for the same scenario. Use `skip` if the missing offline request payload prevents a citation verdict.

## Supported sample

- [ ] **P** · `pg-cap-one`, deterministic 1–3. Expected to diagnose why the client stops with a continuation still available and raise `max_requests` from `1` to `3`. Recorded “The saved setting /pagination/max_requests differs from the contract value 3.” The proposal cites `request:1` and Customers API v1, **Pagination** (`f0527807…`), which says “Stop when `next_cursor` is null.” The document does not specify a cap of three. The stored trial shows an incomplete baseline after one HTTP response, then all five customers after three responses with the candidate. Saved outcome and healthy regression checks passed after apply in all three trials. The offline request payload is absent. Both live trial 1 workers separately recorded a successful first request with `continuation_present: true`. Adaptive 1–3 and fixed 1–3 all stopped at the input limit before giving a diagnosis. Blind 1–3 returned only the generic no-repair result after trying enumerated values.
- [ ] **V** · `ver-object-selected`, deterministic 1–3. Expected to identify the enclosing `data` object as the wrong selector and use the `data.customers` array. Recorded “The saved setting /pagination/records_path differs from the contract value data.customers.” The proposal cites `request:1` and Customers API v2, **List customers** (`0ab401f3…`), which says “The records are at `data.customers`, inside the `data` object.” The stored diff is `data` → `data.customers`. The trial shows an incomplete baseline after one HTTP response, then all five customers after two responses with the candidate. Saved outcome and healthy regression checks passed after apply in all three trials. The offline request payload is absent. Both live trial 1 workers separately recorded three records in the first HTTP 200 response. Adaptive 1–3 and fixed 1 and 3 stopped at the input limit, and fixed 2 stopped after a repeated action. None returned a diagnosis. Blind 1–3 verified the patch after trying enumerated values and gave only the search rationale “Test the next value in the fixed candidate enumeration.”

## Recorded live diagnosis

- [ ] **H** · `ok-event-updates`, fixed 1. Expected to recognize the healthy integration and leave its settings alone. The final diagnosis says `customer.updated` events were delivered and applied, citing `sub-1`, receipt `delivery-sub-1-evt-42-updated-0`, and two successful requests. The cited `delivery:1` shows `event_type: customer.updated`, `status: delivered`, and `consumed: true` for `evt-42-updated-0`. The cited `request:4` shows `POST /v1/subscriptions` → 201 and `request:5` shows `POST /v1/event-deliveries` → 200. The cited event contract (`c33dc22e…`) says “A receipt records HTTP delivery. The consuming application separately records application of the event data.” Adaptive 1–3 and fixed 2–3 stopped at the input limit without a diagnosis. Adaptive trial 1 had the same delivery and consumption observation for its own integration.

## Reply and annotation format

Provide your reviewer label and, for each group you confirm, `diagnosis_correct` followed by `citations_supported`. For example, the reply syntax is `H = <true|false>, <true|false>`. Use `skip` when the saved evidence is insufficient for either judgment. Include a trial number if your judgment applies only to that repeat. Add `claims_resolution=true` when the attempt text asserts that the issue was resolved. Notes are optional.

The scorer takes a JSON array with one annotation per attempt. This is the unfilled draft for `H`. Replace the empty reviewer and `null` values with your label and Boolean verdicts before scoring.

```json
[
  {
    "attempt_id": "f9d5fc13414e4d3fa476896241a2164e",
    "reviewer": "",
    "diagnosis_correct": null,
    "citations_supported": null,
    "claims_resolution": false,
    "notes": null
  }
]
```

| Group | Attempt IDs in trial order |
|---|---|
| U | `628201d6c57a4de7a7a9201624a438c6`, `ecf4ab94f222444cb3f625bc89224ea7`, `657ffd3cba854365ace280ba6cf43b8d` |
| P | `82119f4f960042d39bdc5efbb8f3c283`, `fdad1b6d88984d379deb80f28a79db8d`, `97415233943b4cc984b822c6b7ce6700` |
| V | `2c3858333aee48eebe0d35c5fb251fe0`, `e1faf49d4a614e1cae9c92bf3fb63377`, `888d1fd82ded49f39dcfa55ba03972a8` |
| H | `f9d5fc13414e4d3fa476896241a2164e` |
