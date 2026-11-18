# Customers API v1

## List customers

Send `GET /v1/customers` to list one page of customer records. The `customers`
array is at the top level. Each record includes an `id` and may include
a `name` and `status`.

```json
{"customers": [{"id": "customer-123", "name": "Example", "status": "active"}],
 "next_cursor": "opaque-token"}
```

## Pagination

Omit `cursor` for the first page. If the response's `next_cursor` is a
string, pass it unchanged as the single URL-encoded `cursor` query parameter
of the next request. An empty `customers` array can still have a continuation.
Stop when `next_cursor` is null.

An unknown cursor returns HTTP 400 with `{"error":"unknown_cursor"}`.
Repeated or additional query parameters return HTTP 400 with
`{"error":"invalid_query"}`.
