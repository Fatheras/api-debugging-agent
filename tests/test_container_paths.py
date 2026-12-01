"""Offline tests for cwd-independent container asset paths and MCP scope refresh."""

import asyncio
import hashlib
import json
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr

from api_debugger.cached_embedding import cached_artifact, resolve_embedding_manifest_path, resolve_embedding_model_path
from api_debugger.config import (
    CorpusIndexSettings, InvestigationConnectionSettings, OperatorAuthSettings, OperatorDatabaseSettings,
)
from api_debugger.console_api import create_app, resolve_web_dist_dir
from api_debugger.corpus_index import resolve_corpus_manifest_path
from api_debugger.corpus_sources import load_corpus
from api_debugger.execution_database import (
    ExecutionError, apply_durable_execution_migrations, resolve_migrations_dir,
)
from api_debugger.lab.cases import SavedIntegration, load_saved_integration
from api_debugger.mcp_server import IntegrationScope, ToolFailure, observation_app, refresh_scope

pytestmark = pytest.mark.offline

OP_TOKEN = "primary-operator-token-24chars"
MCP_TOKEN = "local-mcp-service-token-24chars"
SNAPSHOT = "a" * 64


@pytest.fixture(autouse=True)
def isolated_path_env(monkeypatch):
    for key in (
        "WEB_DIST_DIR",
        "POSTGRES_MIGRATIONS_DIR",
        "CORPUS_MANIFEST_PATH",
        "EMBEDDING_ARTIFACT_MANIFEST",
        "EMBEDDING_MODEL_PATH",
    ):
        monkeypatch.delenv(key, raising=False)


def test_configured_asset_paths_work_from_arbitrary_cwd(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    dist = tmp_path / "ui"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<!doctype html><div>container-ui</div>", encoding="utf-8")
    (dist / "assets" / "app.js").write_text("console.log('bundle');", encoding="utf-8")

    migrations = tmp_path / "sql"
    migrations.mkdir()
    (migrations / "003-durable-execution.sql").write_text("-- stub", encoding="utf-8")

    knowledge = tmp_path / "kb"
    corpus = knowledge / "corpus"
    corpus.mkdir(parents=True)
    doc = corpus / "customers-v1.md"
    doc.write_text("# Customers\n\nBody.\n", encoding="utf-8")
    corpus_manifest = knowledge / "manifest.yaml"
    corpus_manifest.write_text(
        "schema_version: 1\ndocuments:\n  - path: customers-v1.md\n    format: markdown\n"
        "    title: Customers\n    revision: r1\n    api_version: v1\n    access_scope: public\n",
        encoding="utf-8",
    )

    model_dir = tmp_path / "model"
    model_dir.mkdir()
    weights = model_dir / "config.json"
    weights.write_bytes(b'{"dim":384}')
    emb_manifest = knowledge / "embedding-manifest.json"
    emb_manifest.write_text(json.dumps({
        "model": "BAAI/bge-small-en-v1.5",
        "repository": "Qdrant/bge-small-en-v1.5-onnx-Q",
        "revision": "a" * 40,
        "files": {"config.json": hashlib.sha256(weights.read_bytes()).hexdigest()},
    }), encoding="utf-8")

    monkeypatch.setenv("WEB_DIST_DIR", str(dist))
    monkeypatch.setenv("POSTGRES_MIGRATIONS_DIR", str(migrations))
    monkeypatch.setenv("CORPUS_MANIFEST_PATH", str(corpus_manifest))
    monkeypatch.setenv("EMBEDDING_ARTIFACT_MANIFEST", str(emb_manifest))
    monkeypatch.setenv("EMBEDDING_MODEL_PATH", str(model_dir))

    settings = OperatorAuthSettings(
        database_url=SecretStr("postgresql://checkpoint:checkpoint-local@127.0.0.1:55432/checkpoint_probe"),
        app_operator_credential=SecretStr(OP_TOKEN),
    )
    connection = InvestigationConnectionSettings(
        mcp_server_url="http://127.0.0.1:8765/mcp",
        mcp_service_credential=SecretStr(MCP_TOKEN),
        investigation_integration_ref="lab-demo",
        corpus_snapshot_id=SNAPSHOT,
    )
    index_settings = CorpusIndexSettings(
        corpus_database_url=SecretStr("postgresql://checkpoint:checkpoint-local@127.0.0.1:55432/checkpoint_probe"),
    )
    op_settings = OperatorDatabaseSettings(
        operator_database_url=SecretStr("postgresql://checkpoint:checkpoint-local@127.0.0.1:55432/checkpoint_probe"),
    )

    assert resolve_web_dist_dir(None, settings) == dist
    assert resolve_migrations_dir(op_settings.postgres_migrations_dir) == migrations
    assert resolve_corpus_manifest_path(None, index_settings) == corpus_manifest
    assert resolve_embedding_manifest_path(settings.embedding_artifact_manifest) == emb_manifest
    assert resolve_embedding_model_path(settings.embedding_model_path) == model_dir

    verified_root, parsed_manifest = cached_artifact(resolve_embedding_model_path(settings.embedding_model_path))
    assert verified_root == model_dir.resolve()
    assert parsed_manifest.files == {"config.json": hashlib.sha256(weights.read_bytes()).hexdigest()}
    assert len(load_corpus(resolve_corpus_manifest_path(None, index_settings))) == 1

    app = create_app(settings, connection)

    async def exercise_ui():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            assert "container-ui" in (await client.get("/")).text
            assert "console.log('bundle')" in (await client.get("/assets/app.js")).text

    asyncio.run(exercise_ui())


def test_repo_default_loaders_work_from_arbitrary_cwd(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert resolve_migrations_dir().is_dir()
    assert (resolve_migrations_dir() / "006-console-requests.sql").is_file()
    assert resolve_corpus_manifest_path().is_file()
    assert resolve_embedding_manifest_path().is_file()
    assert (resolve_web_dist_dir() / "index.html").is_file()


def test_missing_migrations_dir_fails_closed(tmp_path):
    with pytest.raises(ExecutionError, match="^MIGRATION_FILES_UNAVAILABLE$"):
        apply_durable_execution_migrations(
            SecretStr("postgresql://checkpoint:checkpoint-local@127.0.0.1:55432/checkpoint_probe"),
            migrations_dir=tmp_path / "missing-sql",
        )


def test_mcp_refresh_scope_updates_snapshot_and_fails_closed():
    initial = load_saved_integration("lab-demo", "events")
    updated_config = initial.config.model_copy(update={"event_type": "customer.updated"})
    updated = replace(initial, config=updated_config, revision_override="b" * 64)
    current = {"saved": initial}
    scope = IntegrationScope(
        initial.observe(), initial.seed, fixture=initial.fixture,
        revision_override=initial.revision, refresh_saved=lambda: current["saved"],
    )
    app = observation_app({MCP_TOKEN: scope})
    assert app is not None
    scope.evidence["ev-stale"] = '{"stale":true}'

    async def exercise():
        await refresh_scope(scope, (MCP_TOKEN,))
        assert scope.saved.revision == initial.revision
        assert "ev-stale" in scope.evidence

        current["saved"] = updated
        await refresh_scope(scope, (MCP_TOKEN,))
        assert scope.saved.revision == "b" * 64
        assert scope.snapshot.config.event_type == "customer.updated"
        assert "ev-stale" not in scope.evidence
        delivery_ref = scope.snapshot.delivery_ref(0)
        assert '"event_type": "customer.updated"' in scope.evidence[delivery_ref]
        assert '"consumed": true' in scope.evidence[delivery_ref]

        def broken_refresh():
            raise ExecutionError("DATABASE_UNAVAILABLE")

        scope.refresh_saved = broken_refresh
        with pytest.raises(ToolFailure, match="^SCOPE_UNAVAILABLE$"):
            await refresh_scope(scope, (MCP_TOKEN,))

    asyncio.run(exercise())
