# Customers API v2

## List customers

Send `GET /v2/customers` to list one page of customer records. The records
are at `data.customers`, inside the `data` object. The `next_cursor`
field is at the top level alongside `data`. Each record includes an `id`
and may include a `name` and `status`.

```json
{"data": {"customers": [{"id": "customer-123", "name": "Example", "status": "active"}]},
 "next_cursor": "opaque-token"}
```

## Pagination

Omit `cursor` on the first request. To continue, send the opaque string
from `next_cursor` as the single URL-encoded `cursor` query parameter.
An empty `data.customers` array does not prevent continuation when
`next_cursor` is a string. A null `next_cursor` ends pagination.

An unknown cursor returns HTTP 400 with `{"error":"unknown_cursor"}`.
Repeated or additional query parameters return HTTP 400 with
`{"error":"invalid_query"}`.
