# Synthetic customer API v1: pagination

GET /v1/customers returns a customers array and a next_cursor field. To read
the next page, pass the preceding response's next_cursor value as the cursor
query parameter. A null next_cursor marks the final page. Keep the API version
and forward the cursor unchanged so the import continues beyond the first page.
