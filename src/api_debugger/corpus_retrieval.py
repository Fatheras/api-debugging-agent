"""Read a pinned, authorized corpus using exact cosine and PostgreSQL full text."""

from dataclasses import dataclass
from fractions import Fraction
from typing import Literal

from pgvector.psycopg import register_vector
from psycopg.rows import class_row
from pydantic import SecretStr

from api_debugger.cached_embedding import (
    DEFAULT_MODEL_PATH, load_cpu_model, resolve_embedding_manifest_path,
    resolve_embedding_model_path, valid_vector,
)
from api_debugger.config import CorpusReadSettings
from api_debugger.corpus_database import corpus_connection
from api_debugger.corpus_embedding import corpus_embedding
from api_debugger.corpus_sources import CorpusError

CANDIDATE_LIMIT = 10
RESULT_LIMIT = 5
MAX_EXCERPT_BYTES = 1536
RRF_CONSTANT = 60
SearchMode = Literal["hybrid", "keyword"]

SELECT_CHUNK = """
    SELECT c.chunk_id, c.snapshot_id, d.title, d.api_version, d.source_path,
           d.source_revision, c.section_anchor, c.section, c.ordinal, c.content
    FROM app.chunks AS c
    JOIN app.documents AS d USING (snapshot_id, document_id)
"""
AUTHORIZED_CHUNKS = """
    WHERE c.snapshot_id = %(snapshot)s AND d.access_scope = ANY(%(scopes)s)
"""
VERSION_FILTER = " AND d.api_version = %(version)s"


@dataclass(frozen=True)
class CorpusChunk:
    chunk_id: str
    snapshot_id: str
    title: str
    api_version: str
    source_path: str
    source_revision: str
    section_anchor: str
    section: str
    ordinal: int
    content: str

    def citation(self) -> dict[str, str]:
        return {
            "chunk_id": self.chunk_id, "snapshot_id": self.snapshot_id, "title": self.title,
            "api_version": self.api_version, "source_path": self.source_path,
            "source_revision": self.source_revision, "section_anchor": self.section_anchor,
            "section": self.section,
        }

    def excerpt(self) -> dict[str, object]:
        encoded = self.content.encode("utf-8")
        return {
            **self.citation(),
            "excerpt": encoded[:MAX_EXCERPT_BYTES].decode("utf-8", errors="ignore"),
            "excerpt_truncated": len(encoded) > MAX_EXCERPT_BYTES,
        }


def rank_chunks(*rankings: list[CorpusChunk]) -> list[CorpusChunk]:
    chunks: dict[str, CorpusChunk] = {}
    scores: dict[str, Fraction] = {}
    for ranking in rankings:
        for rank, chunk in enumerate(ranking, start=1):
            chunks[chunk.chunk_id] = chunk
            scores[chunk.chunk_id] = scores.get(chunk.chunk_id, Fraction(0)) + Fraction(1, RRF_CONSTANT + rank)
    selected: list[CorpusChunk] = []
    for chunk_id in sorted(chunks, key=lambda key: (-scores[key], key)):
        chunk = chunks[chunk_id]
        if any(
            (other.source_path, other.source_revision, other.api_version)
            == (chunk.source_path, chunk.source_revision, chunk.api_version)
            and (
                other.content == chunk.content
                # The indexer overlaps consecutive chunks in the same section.
                or (other.section_anchor == chunk.section_anchor and abs(other.ordinal - chunk.ordinal) == 1)
            )
            for other in selected
        ):
            continue
        selected.append(chunk)
        if len(selected) == RESULT_LIMIT:
            break
    return selected


class CorpusRetriever:
    def __init__(self, settings: CorpusReadSettings) -> None:
        url = settings.corpus_read_database_url
        if url is None:
            raise CorpusError("corpus_read_database_required")
        self._url: SecretStr = url
        self._trusted_hosts: tuple[str, ...] = settings.postgres_trusted_hosts
        with corpus_connection(url, read_only=True, trusted_hosts=self._trusted_hosts) as conn:
            if settings.corpus_snapshot_id is None:
                row = conn.execute("""
                    SELECT s.snapshot_id, s.embedding_fingerprint, s.model_token_limit
                    FROM app.active_corpus AS a JOIN app.corpus_snapshots AS s USING (snapshot_id)
                    WHERE a.singleton
                """).fetchone()
            else:
                row = conn.execute("""
                    SELECT snapshot_id, embedding_fingerprint, model_token_limit
                    FROM app.corpus_snapshots WHERE snapshot_id = %s
                """, (settings.corpus_snapshot_id,)).fetchone()
        if row is None:
            raise CorpusError("corpus_snapshot_unavailable")
        self.snapshot_id, fingerprint, model_limit = row
        self._embedding = corpus_embedding(
            resolve_embedding_model_path(settings.embedding_model_path),
            manifest_path=resolve_embedding_manifest_path(settings.embedding_artifact_manifest),
        )
        if fingerprint != self._embedding.fingerprint or model_limit != self._embedding.token_limit:
            raise CorpusError("corpus_embedding_incompatible")
        self._model = load_cpu_model(self._embedding.root, self._embedding.manifest)

    def search(
        self, query: str, scopes: tuple[str, ...], version: str | None = None, *, mode: SearchMode = "hybrid",
    ) -> list[CorpusChunk]:
        if not scopes:
            return []
        if len(self._embedding.tokenizer.encode(query, add_special_tokens=True).ids) > self._embedding.token_limit:
            raise CorpusError("corpus_query_too_long")
        parameters = {
            "snapshot": self.snapshot_id, "scopes": list(scopes), "version": version,
            "query": query, "limit": CANDIDATE_LIMIT,
        }
        authorized = AUTHORIZED_CHUNKS + (VERSION_FILTER if version is not None else "")
        vector = None
        if mode == "hybrid":
            vector, = self._model.query_embed(query)
            if not valid_vector(vector):
                raise CorpusError("corpus_query_embedding_invalid")
        with corpus_connection(self._url, read_only=True, trusted_hosts=self._trusted_hosts) as conn:
            if vector is not None:
                register_vector(conn)
            with conn.cursor(row_factory=class_row(CorpusChunk)) as cursor:
                # Combine PostgreSQL-normalized query lexemes as OR terms so an
                # unmatched word does not discard an otherwise relevant document.
                keyword = cursor.execute(
                    """
                    WITH terms AS (
                        SELECT to_tsquery('pg_catalog.simple',
                                          coalesce(string_agg(quote_literal(term), ' | ' ORDER BY term), '')) AS query
                        FROM unnest(tsvector_to_array(to_tsvector('pg_catalog.simple', %(query)s))) AS words(term)
                    )
                    """ + SELECT_CHUNK + " CROSS JOIN terms " + authorized + """
                    AND c.search_vector @@ terms.query
                    ORDER BY ts_rank_cd(c.search_vector, terms.query) DESC, c.chunk_id
                    LIMIT %(limit)s
                    """, parameters,
                ).fetchall()
                if vector is None:
                    return rank_chunks(keyword)
                semantic = cursor.execute(
                    SELECT_CHUNK + authorized + """
                    ORDER BY c.embedding <=> %(vector)s, c.chunk_id
                    LIMIT %(limit)s
                    """, parameters | {"vector": vector},
                ).fetchall()
        return rank_chunks(semantic, keyword)

    def get_chunk(self, chunk_id: str, scopes: tuple[str, ...]) -> CorpusChunk | None:
        if not scopes:
            return None
        with (
            corpus_connection(self._url, read_only=True, trusted_hosts=self._trusted_hosts) as conn,
            conn.cursor(row_factory=class_row(CorpusChunk)) as cursor,
        ):
            return cursor.execute(
                SELECT_CHUNK + AUTHORIZED_CHUNKS + " AND c.chunk_id = %(chunk)s",
                {"snapshot": self.snapshot_id, "scopes": list(scopes), "chunk": chunk_id},
            ).fetchone()
