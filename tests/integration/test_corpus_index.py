"""Publish the approved corpus through the CLI using cached CPU embeddings and pgvector."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

from fastembed.common.preprocessor_utils import load_tokenizer
import psycopg
import pytest

from api_debugger.cached_embedding import DEFAULT_MODEL_PATH
from ort_stderr import unexpected_docs_index_stderr

pytestmark = pytest.mark.integration
MANIFEST = Path("knowledge/manifest.yaml")


def test_cli_publishes_idempotent_versioned_corpus(checkpoint_database, tmp_path):
    env = os.environ | {"CORPUS_DATABASE_URL": checkpoint_database, "HF_HUB_OFFLINE": "1"}

    def index(path=MANIFEST, model_path=None):
        overrides = {"EMBEDDING_MODEL_PATH": str(model_path)} if model_path is not None else {}
        child = subprocess.run(
            [sys.executable, "-m", "api_debugger.cli", "docs-index", "--manifest", str(path)],
            capture_output=True, text=True, timeout=25, env=env | overrides,
        )
        unexpected_stderr = unexpected_docs_index_stderr(child.stderr)
        assert not unexpected_stderr, f"Unexpected docs-index stderr: {unexpected_stderr!r}"
        return child.returncode, json.loads(child.stdout)

    def active(conn):
        return conn.execute("SELECT snapshot_id FROM app.active_corpus").fetchone()[0]

    with psycopg.connect(checkpoint_database, autocommit=True) as conn:
        conn.execute("CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA app")
        conn.execute(Path("deploy/postgres/002-corpus.sql").read_text())

        code, first = index()
        assert code == 0 and first["status"] == "passed" and not first["reused"]
        snapshot = first["snapshot_id"]
        assert active(conn) == snapshot
        assert first["document_count"] == 3 and first["chunk_count"] == 8
        assert len(first["embedding_fingerprint"]) == 64
        assert conn.execute("""
            SELECT model_token_limit, embedding_fingerprint FROM app.corpus_snapshots WHERE snapshot_id = %s
        """, (snapshot,)).fetchone() == (512, first["embedding_fingerprint"])
        documents = conn.execute("""
            SELECT source_path, source_revision, length(source_checksum), title, api_version, access_scope
            FROM app.documents WHERE snapshot_id = %s ORDER BY source_path
        """, (snapshot,)).fetchall()
        assert documents == [
            ("corpus/customer-events.openapi.yaml", "customer-events-v1", 64, "Customer events API v1", "v1", "public"),
            ("corpus/customers-v1.md", "customer-contract-v1", 64, "Customers API v1", "v1", "public"),
            ("corpus/customers-v2.md", "customer-contract-v1", 64, "Customers API v2", "v2", "public"),
        ]
        chunks = conn.execute("""
            SELECT chunk_id, section_anchor, content, token_count, vector_dims(embedding), vector_norm(embedding)
            FROM app.chunks WHERE snapshot_id = %s ORDER BY chunk_id
        """, (snapshot,)).fetchall()
        assert len(chunks) == first["chunk_count"] == len({row[0] for row in chunks})
        assert all(0 < row[3] <= 300 and row[4] == 384 and abs(row[5] - 1) <= 1e-5 for row in chunks)
        assert any(anchor == "#list-customers" and "data.customers" in content
                   for _, anchor, content, *_ in chunks)
        assert any(anchor == "#/paths/~1v1~1subscriptions/post" and "createSubscription" in content
                   for _, anchor, content, *_ in chunks)
        assert conn.execute("""
            SELECT count(*) FROM app.chunks
            WHERE search_vector @@ plainto_tsquery('simple', 'createSubscription')
        """).fetchone()[0] == 1
        assert "USING gin" in conn.execute("""
            SELECT indexdef FROM pg_indexes WHERE schemaname = 'app' AND indexname = 'chunks_search_vector_idx'
        """).fetchone()[0]

        assert index() == (0, first | {"reused": True})
        assert conn.execute("SELECT count(*) FROM app.corpus_snapshots").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM app.documents").fetchone()[0] == len(documents)
        assert conn.execute("SELECT chunk_id FROM app.chunks ORDER BY chunk_id").fetchall() == [
            (row[0],) for row in chunks
        ]

        copy = tmp_path / "knowledge"
        shutil.copytree(MANIFEST.parent / "corpus", copy / "corpus")
        manifest = copy / "manifest.yaml"
        shutil.copyfile(MANIFEST, manifest)
        source = copy / "corpus/customers-v2.md"
        oversized = "\n".join(
            f"GET /v2/customers returns data.customers and next_cursor for example {i}."
            for i in range(85)
        )
        base = source.read_text()
        source.write_text(base + "\n## Extended example\n\n" + oversized + "\n")

        tokenizer, _ = load_tokenizer(Path(env.get("EMBEDDING_MODEL_PATH", DEFAULT_MODEL_PATH)))
        tokenizer.no_truncation()
        assert len(tokenizer.encode(oversized).ids) > 512
        code, changed = index(manifest)
        assert code == 0 and not changed["reused"] and changed["snapshot_id"] != snapshot
        assert changed["embedding_fingerprint"] == first["embedding_fingerprint"]
        assert active(conn) == changed["snapshot_id"]
        parts = conn.execute("""
            SELECT content, token_count FROM app.chunks
            WHERE snapshot_id = %s AND section_anchor = '#extended-example' ORDER BY ordinal
        """, (changed["snapshot_id"],)).fetchall()
        assert len(parts) > 1 and all(len(tokenizer.encode(text).ids) == count <= 300 for text, count in parts)
        assert "example 0." in parts[0][0] and "example 84." in parts[-1][0]
        assert conn.execute(
            "SELECT count(*) FROM app.chunks WHERE snapshot_id = %s", (snapshot,),
        ).fetchone()[0] == len(chunks)

        # Trigger a database failure after the changed snapshot and documents are inserted.
        conn.execute("""
            ALTER TABLE app.chunks ADD CONSTRAINT reject_rebuild_for_test
            CHECK (content NOT LIKE '%reject-this-rebuild%') NOT VALID
        """)
        source.write_text(base + "\n## New Example\n\nreject-this-rebuild\n")
        assert index(manifest) == (1, {"status": "failed", "code": "corpus_database_error"})
        assert active(conn) == changed["snapshot_id"]
        assert conn.execute("SELECT count(*) FROM app.corpus_snapshots").fetchone()[0] == 2
        assert conn.execute("SELECT count(*) FROM app.documents").fetchone()[0] == 2 * len(documents)
        assert conn.execute("SELECT count(*) FROM app.chunks").fetchone()[0] == (
            first["chunk_count"] + changed["chunk_count"]
        )

        code, missing = index(manifest, tmp_path / "missing-model")
        assert code == 1 and missing["code"] == "embedding_cache_unavailable"
        assert "scripts/cache_embedding_model.py" in missing["hint"]
        assert active(conn) == changed["snapshot_id"]
