"""Load the checksummed Phase 0 CPU artifact without fetching model files."""

from pathlib import Path

from api_debugger.local_checks import EmbeddingManifest, verify_embedding_artifacts

ARTIFACT_MANIFEST = Path("knowledge/embedding-manifest.json")
DEFAULT_MODEL_PATH = Path(".cache/embedding-model")
DIMENSIONS = 384


def cached_artifact(path: Path) -> tuple[Path, EmbeddingManifest]:
    manifest = EmbeddingManifest.model_validate_json(ARTIFACT_MANIFEST.read_bytes())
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
