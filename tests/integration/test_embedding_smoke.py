"""Cached CPU embeddings ranked by real PostgreSQL pgvector cosine distance."""
import json
import os
from pathlib import Path
import subprocess
import sys

import numpy as np
from pgvector.psycopg import register_vector
import psycopg
import pytest

pytestmark = pytest.mark.integration


def test_cpu_embedding_pgvector(checkpoint_database):
    passages = [Path("knowledge/pagination.md").read_text(),
                "Bread dough rises when yeast ferments flour and water. Bake in a hot oven.",
                "Jupiter is a gas giant with many moons orbiting the Sun in our solar system."]
    query = "How can I fetch the remaining customers after receiving the initial batch?"
    child = subprocess.run(
        [sys.executable, "-m", "api_debugger.embedding_probe"],
        input=json.dumps({"passages": passages, "query": query,
                          "model_path": os.environ.get("EMBEDDING_MODEL_PATH", ".cache/embedding-model")}),
        capture_output=True, text=True, timeout=90,
        env=os.environ | {"HF_HUB_OFFLINE": "1", "HF_HUB_DISABLE_TELEMETRY": "1"},
    )
    assert child.returncode == 0, child.stderr
    result = json.loads(child.stdout)
    assert len(result["documents"]) == 3
    assert all(len(v) == 384 for v in [*result["documents"], result["query"]])
    with psycopg.connect(checkpoint_database, autocommit=True) as conn:
        conn.execute("CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA app")
        register_vector(conn)
        conn.execute("CREATE TEMP TABLE passages (id integer PRIMARY KEY, embedding vector(384))")
        with conn.cursor() as cursor:
            cursor.executemany("INSERT INTO passages VALUES (%s, %s)",
                               [(i, np.array(v)) for i, v in enumerate(result["documents"])])
        ranked = conn.execute(
            "SELECT id, embedding <=> %s AS distance FROM passages ORDER BY distance, id",
            (np.array(result["query"]),),
        ).fetchall()
        assert ranked[0][0] == 0
        assert ranked[0][1] < min(row[1] for row in ranked[1:])
        version = conn.execute("SELECT extversion FROM pg_extension WHERE extname='vector'").fetchone()[0]
    metrics = {key: value for key, value in result.items() if key not in ("documents", "query")}
    print(json.dumps(metrics | {"ranking": ranked, "vector_extension": version}, sort_keys=True))
