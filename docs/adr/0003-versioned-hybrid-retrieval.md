# ADR 3 — Pin the corpus and fuse lexical and vector ranks

**Decision.** Index approved API docs into versioned PostgreSQL snapshots
using a checksummed CPU embedding model. Filter by snapshot and authorized
scope before ranking, with an API version filter when supplied. Combine
PostgreSQL full-text search and exact pgvector similarity with reciprocal
rank fusion. Keep source revision, section, and chunk ID in citations.
Bound model-facing excerpts while retaining sanitized evidence for review.

**Trade-off.** One small corpus fits exact search and avoids a second storage
service or an approximate index. Lexical search preserves exact API field
names, and the semantic rank helps with paraphrases. The labeled retrieval
comparison compared both on the same snapshot and top-five limit. A matching
citation still requires review of how it supports the diagnosis.

[Approved source manifest](../../knowledge/manifest.yaml) ·
[Retrieval code](../../src/api_debugger/corpus_retrieval.py) ·
[Measured retrieval results](../evaluation.md#retrieval-and-human-review)
