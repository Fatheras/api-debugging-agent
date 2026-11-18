"""Build and atomically publish a versioned local PostgreSQL corpus."""

import json
from collections.abc import Iterator
from dataclasses import dataclass
from importlib.metadata import version
from pathlib import Path

import psycopg
from pgvector.psycopg import register_vector
from psycopg.conninfo import conninfo_to_dict

from api_debugger.cached_embedding import DEFAULT_MODEL_PATH, cached_artifact, load_cpu_model, valid_vector
from api_debugger.config import CorpusIndexSettings
from api_debugger.corpus_sources import CorpusError, Document, Section, digest, load_corpus

TARGET_TOKENS = 300
OVERLAP_TOKENS = 32
PREPROCESSING = "fastembed-passage-embed:no-added-prefix:cpu:float32:v1"


@dataclass(frozen=True)
class Chunk:
    id: str
    document_id: str
    ordinal: int
    anchor: str
    section: str
    content: str
    tokens: int


def chunk_section(section: Section, title: str, tokenizer, model_limit: int) -> Iterator[tuple[str, int]]:
    prefix = f"{title}\n\n"
    body = section.body
    target = min(TARGET_TOKENS, model_limit)
    offsets = tokenizer.encode(body, add_special_tokens=False).offsets
    if not offsets:
        raise CorpusError("invalid_corpus_section")
    # Cut the original string by token offsets. Decoding tokens would alter
    # exact casing, punctuation and spacing in identifiers and code examples.
    start_token = 0
    while start_token < len(offsets):
        start_char = offsets[start_token][0] if start_token else 0
        end_token = min(start_token + target, len(offsets))
        while end_token > start_token:
            end_char = len(body) if end_token == len(offsets) else offsets[end_token][0]
            content = prefix + body[start_char:end_char].rstrip()
            length = len(tokenizer.encode(content, add_special_tokens=True).ids)
            if end_char > start_char and length <= target:
                break
            end_token -= 1
        else:
            raise CorpusError("corpus_section_exceeds_token_budget")
        yield content, length
        if end_token == len(offsets):
            break
        start_token = max(start_token + 1, end_token - OVERLAP_TOKENS)


def build_chunks(documents: list[Document], tokenizer, model_limit: int) -> list[Chunk]:
    chunks = []
    for doc in documents:
        ordinal = 0
        for section in doc.sections:
            title = section.title or doc.entry.title
            for content, tokens in chunk_section(section, title, tokenizer, model_limit):
                chunk_id = digest([doc.id, section.anchor, ordinal, content])
                chunks.append(Chunk(chunk_id, doc.id, ordinal, section.anchor, title, content, tokens))
                ordinal += 1
    return chunks


def insert_snapshot(
    conn, snapshot_id: str, embedding_fingerprint: str, model_limit: int,
    documents: list[Document], chunks: list[Chunk], vectors: list | None,
) -> bool:
    """Install rows and advance the pointer in the same transaction."""
    with conn.transaction():
        inserted = conn.execute(
            """INSERT INTO app.corpus_snapshots
               (snapshot_id, embedding_fingerprint, model_token_limit, document_count, chunk_count)
               VALUES (%s, %s, %s, %s, %s)
               ON CONFLICT (snapshot_id) DO NOTHING RETURNING snapshot_id""",
            (snapshot_id, embedding_fingerprint, model_limit, len(documents), len(chunks)),
        ).fetchone()
        if inserted is not None:
            if vectors is None:
                raise CorpusError("corpus_snapshot_changed")
            register_vector(conn)
            with conn.cursor() as cursor:
                cursor.executemany(
                    """INSERT INTO app.documents
                       (snapshot_id, document_id, source_path, source_revision, source_checksum,
                        title, api_version, access_scope, supersedes_revision)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                    [
                        (snapshot_id, doc.id, doc.source_path, doc.entry.revision, doc.checksum,
                         doc.entry.title, doc.entry.api_version, doc.entry.access_scope, doc.entry.supersedes_revision)
                        for doc in documents
                    ],
                )
                cursor.executemany(
                    """INSERT INTO app.chunks
                       (snapshot_id, chunk_id, document_id, ordinal, section_anchor, section,
                        content, token_count, embedding) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                    [
                        (snapshot_id, chunk.id, chunk.document_id, chunk.ordinal, chunk.anchor, chunk.section,
                         chunk.content, chunk.tokens, vector)
                        for chunk, vector in zip(chunks, vectors, strict=True)
                    ],
                )
        conn.execute(
            """INSERT INTO app.active_corpus (singleton, snapshot_id) VALUES (true, %s)
               ON CONFLICT (singleton) DO UPDATE SET snapshot_id = EXCLUDED.snapshot_id
               WHERE app.active_corpus.snapshot_id IS DISTINCT FROM EXCLUDED.snapshot_id""",
            (snapshot_id,),
        )
    return inserted is None


def index_corpus(manifest_path: Path, settings: CorpusIndexSettings) -> dict[str, object]:
    documents = load_corpus(manifest_path)
    try:
        root, manifest = cached_artifact(settings.embedding_model_path or DEFAULT_MODEL_PATH)
    except (OSError, ValueError, RuntimeError):
        raise CorpusError("embedding_cache_unavailable") from None

    from fastembed.common.preprocessor_utils import load_tokenizer

    try:
        tokenizer, _ = load_tokenizer(root)
        truncation = tokenizer.truncation
        if truncation is None:
            raise ValueError("tokenizer has no configured model limit")
        model_limit = truncation["max_length"]
        tokenizer.no_truncation()
        tokenizer.no_padding()
    except (ValueError, RuntimeError, KeyError, TypeError, OSError):
        raise CorpusError("embedding_tokenizer_unavailable") from None

    chunks = build_chunks(documents, tokenizer, model_limit)
    embedding_fingerprint = digest({
        "artifact": manifest.model_dump(),
        "preprocessing": PREPROCESSING,
        "token_limit": model_limit,
        "versions": {name: version(name) for name in ("fastembed", "tokenizers", "onnxruntime")},
    })
    snapshot_id = digest({
        "embedding_fingerprint": embedding_fingerprint, "documents": [doc.id for doc in documents],
        "chunks": [chunk.id for chunk in chunks],
    })

    dsn = settings.corpus_database_url.get_secret_value()
    try:
        options = conninfo_to_dict(dsn)
    except psycopg.Error:
        raise CorpusError("invalid_corpus_database_url") from None
    host = options.get("host")
    if (host not in ("127.0.0.1", "localhost", "::1") or "hostaddr" in options or "service" in options
            or not options.get("user") or not options.get("dbname")):
        raise CorpusError("invalid_corpus_database_url")

    with psycopg.connect(
        dsn, hostaddr="::1" if host == "::1" else "127.0.0.1", autocommit=True, connect_timeout=3,
    ) as conn:
        conn.execute("SET search_path TO pg_catalog, app, public")
        exists = conn.execute(
            "SELECT 1 FROM app.corpus_snapshots WHERE snapshot_id = %s", (snapshot_id,),
        ).fetchone()
        vectors = None
        if exists is None:
            try:
                model = load_cpu_model(root, manifest)
                vectors = list(model.passage_embed((chunk.content for chunk in chunks), batch_size=32))
                if len(vectors) != len(chunks) or not all(valid_vector(vector) for vector in vectors):
                    raise ValueError("invalid embedding")
            except Exception:
                raise CorpusError("embedding_generation_failed") from None
        reused = insert_snapshot(conn, snapshot_id, embedding_fingerprint, model_limit, documents, chunks, vectors)

    return {
        "status": "passed", "snapshot_id": snapshot_id, "embedding_fingerprint": embedding_fingerprint,
        "document_count": len(documents), "chunk_count": len(chunks), "reused": reused,
    }


def run_docs_index(manifest_path: Path) -> int:
    try:
        settings = CorpusIndexSettings.from_environment()
    except ValueError:
        result = {"status": "failed", "code": "invalid_corpus_configuration",
                  "hint": "Set CORPUS_DATABASE_URL to the local corpus writer connection string."}
    else:
        try:
            result = index_corpus(manifest_path, settings)
        except CorpusError as error:
            result = {"status": "failed", "code": str(error)}
            if str(error) == "embedding_cache_unavailable":
                result["hint"] = "Run uv run --frozen python scripts/cache_embedding_model.py from the repository root."
        except psycopg.errors.UndefinedTable:
            result = {"status": "failed", "code": "corpus_migration_required",
                      "hint": "Apply deploy/postgres/002-corpus.sql as the database owner."}
        except psycopg.Error:
            result = {"status": "failed", "code": "corpus_database_error"}
    print(json.dumps(result, sort_keys=True))
    return int(result["status"] == "failed")
