"""Offline tests for serving the built web console from FastAPI."""

import asyncio

import httpx
import pytest
from pydantic import SecretStr

from api_debugger.config import InvestigationConnectionSettings, OperatorAuthSettings
from api_debugger.console_api import create_app

pytestmark = pytest.mark.offline

OP_TOKEN = "primary-operator-token-24chars"
MCP_TOKEN = "local-mcp-service-token-24"
SNAPSHOT = "a" * 64


def _app(static_dir):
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
    return create_app(settings, connection, static_dir=static_dir)


def test_static_console_serving_and_boundaries(tmp_path):
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<!doctype html><div id='root'>console</div>", encoding="utf-8")
    (dist / "assets" / "app.js").write_text("console.log('ok');", encoding="utf-8")
    (dist / ".hidden").write_text("secret", encoding="utf-8")
    (tmp_path / "outside.txt").write_text("outside", encoding="utf-8")

    app = _app(dist)

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            assert (await client.get("/health/live")).json() == {"status": "alive"}
            root = await client.get("/")
            assert root.status_code == 200
            assert root.headers["cache-control"] == "no-store"
            assert "console" in root.text

            asset = await client.get("/assets/app.js")
            assert asset.status_code == 200
            assert "console.log('ok')" in asset.text

            spa = await client.get("/runs/run-123")
            assert spa.status_code == 200
            assert "console" in spa.text

            assert (await client.get("/assets/missing.js")).status_code == 404
            assert (await client.get("/api/does-not-exist")).status_code == 404
            assert (await client.get("/health/does-not-exist")).status_code == 404
            assert (await client.get("/.hidden")).status_code == 404
            assert (await client.get("/%2e%2e/outside.txt")).status_code == 404
            normalized = await client.get("/../outside.txt")
            assert "outside" not in normalized.text

    asyncio.run(exercise())


def test_missing_static_build_keeps_api_functional(tmp_path):
    app = _app(tmp_path / "missing-dist")

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            assert (await client.get("/health/live")).status_code == 200
            assert (await client.get("/")).status_code == 404

    asyncio.run(exercise())
