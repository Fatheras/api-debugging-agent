"""Explicit local CPU smoke probe; never imported by plain preflight."""

import hashlib
import json
from pathlib import Path
import resource
import socket
import sys
import time


def embed_cached(passages: list[str], query: str, model_path: str) -> dict:
    started = time.perf_counter()
    from fastembed import TextEmbedding
    import numpy as np

    root = Path(model_path)
    manifest = json.loads(Path("knowledge/embedding-manifest.json").read_text())
    for name, expected in manifest["files"].items():
        if hashlib.sha256((root / name).read_bytes()).hexdigest() != expected:
            raise ValueError("embedding artifact fingerprint mismatch")

    def no_network(*args, **kwargs):
        raise RuntimeError("embedding probe must use cached artifacts only")

    socket.socket = no_network
    socket.create_connection = no_network
    socket.getaddrinfo = no_network
    loading = time.perf_counter()
    model = TextEmbedding(
        model_name=manifest["model"], specific_model_path=str(root.resolve()),
        local_files_only=True, threads=1, providers=["CPUExecutionProvider"],
    )
    startup = time.perf_counter() - loading
    documents = list(model.passage_embed(passages))
    vector = list(model.query_embed(query))[0]
    # This pinned BGE implementation has identical text preprocessing for query
    # and passage; do not inject an extra instruction/prefix ourselves.
    np.testing.assert_allclose(vector, list(model.embed([query]))[0], atol=1e-7)
    assert model.model.model.get_providers() == ["CPUExecutionProvider"]
    for item in [*documents, vector]:
        assert item.shape == (384,) and np.isfinite(item).all()
        np.testing.assert_allclose(np.linalg.norm(item), 1, atol=1e-5)
    rss_kib = int(next(line.split()[1] for line in Path("/proc/self/status").read_text().splitlines()
                       if line.startswith("VmRSS:")))
    return {"documents": [item.tolist() for item in documents], "query": vector.tolist(),
            "cached_model_init_seconds": startup,
            "import_verify_load_embed_seconds": time.perf_counter() - started,
            "rss_kib": rss_kib, "peak_rss_kib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
            "providers": model.model.model.get_providers()}


if __name__ == "__main__":
    request = json.load(sys.stdin)
    print(json.dumps(embed_cached(**request)))
