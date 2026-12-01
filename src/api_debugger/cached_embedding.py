"""Load the checksummed Phase 0 CPU artifact without fetching model files."""

import os
from pathlib import Path

from api_debugger.local_checks import EmbeddingManifest, verify_embedding_artifacts

_REPO_ROOT = Path(__file__).resolve().parents[2]
_REPO_MANIFEST = _REPO_ROOT / "knowledge" / "embedding-manifest.json"
_REPO_MODEL = _REPO_ROOT / ".cache" / "embedding-model"
ARTIFACT_MANIFEST = _REPO_MANIFEST if _REPO_MANIFEST.is_file() else Path("knowledge/embedding-manifest.json")
DEFAULT_MODEL_PATH = _REPO_MODEL if _REPO_MODEL.is_dir() else Path(".cache/embedding-model")
DIMENSIONS = 384


def resolve_embedding_manifest_path(manifest_path: Path | None = None) -> Path:
    if manifest_path is not None:
        return manifest_path
    if env := os.environ.get("EMBEDDING_ARTIFACT_MANIFEST", "").strip():
        return Path(env)
    return ARTIFACT_MANIFEST


def resolve_embedding_model_path(model_path: Path | None = None) -> Path:
    if model_path is not None:
        return model_path
    if env := os.environ.get("EMBEDDING_MODEL_PATH", "").strip():
        return Path(env)
    return DEFAULT_MODEL_PATH


def cached_artifact(path: Path, manifest_path: Path | None = None) -> tuple[Path, EmbeddingManifest]:
    resolved_manifest = resolve_embedding_manifest_path(manifest_path)
    manifest = EmbeddingManifest.model_validate_json(resolved_manifest.read_bytes())
    return verify_embedding_artifacts(path, manifest), manifest


def load_cpu_model(root: Path, manifest: EmbeddingManifest):
    from fastembed import TextEmbedding

    return TextEmbedding(
        model_name=manifest.model, specific_model_path=str(root),
        local_files_only=True, threads=1, providers=["CPUExecutionProvider"],
    )


def valid_vector(vector) -> bool:
    import numpy as np

    return bool(
        vector.shape == (DIMENSIONS,) and np.isfinite(vector).all()
        and abs(np.linalg.norm(vector) - 1) <= 1e-5
    )
