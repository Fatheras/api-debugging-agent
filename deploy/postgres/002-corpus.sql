-- Apply as the database owner after provisioning pgvector.
BEGIN;
CREATE SCHEMA IF NOT EXISTS app;
REVOKE ALL ON SCHEMA app FROM PUBLIC;
SET LOCAL search_path TO pg_catalog, app, public;

CREATE TABLE IF NOT EXISTS app.corpus_snapshots (
    snapshot_id text PRIMARY KEY,
    embedding_fingerprint text NOT NULL,
    model_token_limit integer NOT NULL CHECK (model_token_limit > 0),
    document_count integer NOT NULL CHECK (document_count > 0),
    chunk_count integer NOT NULL CHECK (chunk_count >= document_count),
    created_at timestamptz NOT NULL DEFAULT transaction_timestamp()
);

CREATE TABLE IF NOT EXISTS app.documents (
    snapshot_id text NOT NULL REFERENCES app.corpus_snapshots,
    document_id text NOT NULL,
    source_path text NOT NULL,
    source_revision text NOT NULL,
    source_checksum text NOT NULL,
    title text NOT NULL,
    api_version text NOT NULL,
    access_scope text NOT NULL,
    supersedes_revision text,
    PRIMARY KEY (snapshot_id, document_id),
    UNIQUE (snapshot_id, source_path)
);

CREATE TABLE IF NOT EXISTS app.chunks (
    snapshot_id text NOT NULL,
    chunk_id text NOT NULL,
    document_id text NOT NULL,
    ordinal integer NOT NULL CHECK (ordinal >= 0),
    section_anchor text NOT NULL,
    section text NOT NULL,
    content text NOT NULL,
    token_count integer NOT NULL CHECK (token_count > 0),
    embedding vector(384) NOT NULL CHECK (abs(vector_norm(embedding) - 1) <= 0.00001),
    search_vector tsvector GENERATED ALWAYS AS (
        to_tsvector('pg_catalog.simple', section || ' ' || content)
    ) STORED,
    PRIMARY KEY (snapshot_id, chunk_id),
    UNIQUE (snapshot_id, document_id, ordinal),
    FOREIGN KEY (snapshot_id, document_id) REFERENCES app.documents
);

CREATE INDEX IF NOT EXISTS chunks_search_vector_idx ON app.chunks USING gin (search_vector);

CREATE TABLE IF NOT EXISTS app.active_corpus (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    snapshot_id text NOT NULL REFERENCES app.corpus_snapshots
);

COMMIT;
