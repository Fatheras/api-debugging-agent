"""Deterministic ranking and excerpt bounds without starting the model."""

from dataclasses import replace

import pytest

from api_debugger.corpus_retrieval import MAX_EXCERPT_BYTES, CorpusChunk, rank_chunks

pytestmark = pytest.mark.offline


def test_rank_fuses_with_stable_ties_and_keeps_distinct_versions():
    original = CorpusChunk("a", "snapshot", "API", "v1", "source", "revision", "#section", "Section", 0, "article")
    neighbor = replace(original, chunk_id="c", ordinal=1, content="overlapping article")
    distant = replace(original, chunk_id="d", ordinal=3, content="separate passage")
    versioned = replace(original, chunk_id="b", api_version="v2")
    assert rank_chunks([original, versioned, neighbor, distant], [versioned, original]) == [
        original, versioned, distant,
    ]


def test_excerpt_truncation_preserves_utf8():
    chunk = CorpusChunk("a", "snapshot", "API", "v1", "source", "revision", "#section", "Section", 0,
                        "x" * (MAX_EXCERPT_BYTES - 1) + "é")
    result = chunk.excerpt()
    assert result["excerpt_truncated"] is True
    assert result["excerpt"] == "x" * (MAX_EXCERPT_BYTES - 1)
