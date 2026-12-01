"""Shared tokenizer limit and compatibility fingerprint for corpus vectors."""

from dataclasses import dataclass
from importlib.metadata import version
from pathlib import Path
from typing import TYPE_CHECKING

from api_debugger.cached_embedding import cached_artifact
from api_debugger.corpus_sources import CorpusError, digest
from api_debugger.local_checks import EmbeddingManifest

if TYPE_CHECKING:
    from tokenizers import Tokenizer

PREPROCESSING = "fastembed-passage-embed:no-added-prefix:cpu:float32:v1"


@dataclass(frozen=True)
class CorpusEmbedding:
    root: Path
    manifest: EmbeddingManifest
    tokenizer: "Tokenizer"
    token_limit: int
    fingerprint: str


def corpus_embedding(path: Path, manifest_path: Path | None = None) -> CorpusEmbedding:
    try:
        root, manifest = cached_artifact(path, manifest_path=manifest_path)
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

    fingerprint = digest({
        "artifact": manifest.model_dump(),
        "preprocessing": PREPROCESSING,
        "token_limit": model_limit,
        "versions": {name: version(name) for name in ("fastembed", "tokenizers", "onnxruntime")},
    })
    return CorpusEmbedding(root, manifest, tokenizer, model_limit, fingerprint)
