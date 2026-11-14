"""Explicit network bootstrap; subsequent smoke tests load only pinned local files."""
import hashlib
import json
from pathlib import Path

from huggingface_hub import HfApi, snapshot_download

manifest_path = Path("knowledge/embedding-manifest.json")
repo = "Qdrant/bge-small-en-v1.5-onnx-Q"
if manifest_path.exists():
    manifest = json.loads(manifest_path.read_text())
    revision = manifest["revision"]
else:
    revision = HfApi().model_info(repo).sha
root = Path(snapshot_download(repo, revision=revision, local_dir=".cache/embedding-model",
                             allow_patterns=["*.json", "*.txt", "*.onnx"]))
files = {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
         for p in sorted(root.rglob("*")) if p.is_file() and ".cache" not in p.relative_to(root).parts}
manifest = {"model": "BAAI/bge-small-en-v1.5", "repository": repo,
            "revision": revision, "files": files}
if manifest_path.exists():
    assert json.loads(manifest_path.read_text()) == manifest, "artifact fingerprint mismatch"
else:
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n")
print(json.dumps(manifest, indent=2))
