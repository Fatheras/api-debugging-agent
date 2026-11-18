"""Real corpus retrieval through the normal CLI and official MCP client."""

import asyncio
import json
from pathlib import Path
import shutil

from google.genai import types
import psycopg
from pydantic import SecretStr
import pytest

from api_debugger.cli import main
from api_debugger.config import CorpusIndexSettings, CorpusReadSettings
from api_debugger.corpus_index import index_corpus
from api_debugger.corpus_retrieval import CorpusRetriever
from api_debugger.corpus_sources import CorpusError
from api_debugger.schema_bridge import LAB_TOOLS, OPTIONAL_LAB_TOOLS, discover_tools, open_mcp_session, validate_and_dispatch
from test_observation_mcp import PRIMARY, REJECTED, SECONDARY, call, client_session, observation_server

pytestmark = pytest.mark.integration


def test_scoped_search_and_pinned_citations(checkpoint_database, tmp_path, monkeypatch, capsys):
    writer = CorpusIndexSettings(corpus_database_url=SecretStr(checkpoint_database))
    reader = CorpusReadSettings(corpus_read_database_url=SecretStr(checkpoint_database))
    with psycopg.connect(checkpoint_database, autocommit=True) as db:
        db.execute("CREATE EXTENSION vector WITH SCHEMA app")
        db.execute(Path("deploy/postgres/002-corpus.sql").read_text())
        first = index_corpus(Path("knowledge/manifest.yaml"), writer)["snapshot_id"]

        # Seed an existing record in a second scope in this isolated test database.
        db.execute("UPDATE app.documents SET access_scope = 'partner' WHERE source_path = %s",
                   ("corpus/customer-events.openapi.yaml",))
        with observation_server(settings={
            "CORPUS_READ_DATABASE_URL": checkpoint_database, "MCP_SECONDARY_CORPUS_SCOPES": '["partner"]',
        }) as url:
            monkeypatch.delenv("CHECKPOINT_DATABASE_URL", raising=False)
            monkeypatch.setenv("MCP_SERVER_URL", url)
            monkeypatch.setenv("MCP_SERVICE_CREDENTIAL", PRIMARY)
            assert main(["preflight", "--component", "lab", "--mode", "deterministic", "--check-dependencies"]) == 0
            preflight = json.loads(capsys.readouterr().out)
            assert next(check for check in preflight["checks"] if check["check"] == "mcp")["tool_count"] == 8

            async def exercise():
                query = {"query": "Which object contains the customer record array?", "api_version": "v2"}
                async with open_mcp_session(url, 3, SecretStr(PRIMARY)) as primary:
                    catalog = await discover_tools(primary, LAB_TOOLS, optional=OPTIONAL_LAB_TOOLS)
                    assert set(catalog.tools) == LAB_TOOLS | {"search_docs"}
                    declaration = next(item for item in catalog.declarations if item.name == "search_docs")
                    assert declaration.parameters_json_schema["additionalProperties"] is False
                    assert declaration.parameters_json_schema["properties"]["query"]["maxLength"] == 512
                    assert "scope" not in declaration.parameters_json_schema["properties"]

                    class Budget:
                        def reserve_tool(self):
                            pass

                    outcome = await validate_and_dispatch(primary, catalog.tools["search_docs"], types.FunctionCall(
                        name="search_docs", args=query,
                    ), Budget())
                    assert outcome["status"] == "passed"
                    v2 = outcome["observation"]
                    assert v2["data"]["snapshot_id"] == first
                    results = v2["data"]["results"]
                    assert results[0]["section_anchor"] == "#list-customers"
                    assert "data.customers" in results[0]["excerpt"]
                    assert all(hit["api_version"] == "v2" and hit["snapshot_id"] == first for hit in results)

                    v1 = await call(primary, "search_docs", query | {"api_version": "v1"})
                    assert v1["data"]["results"][0]["source_path"] == "corpus/customers-v1.md"
                    mixed = await call(primary, "search_docs", {"query": query["query"]})
                    assert {hit["api_version"] for hit in mixed["data"]["results"]} == {"v1", "v2"}

                    hit = results[0]
                    ref = v2["evidence_refs"][0]
                    assert ref == hit["chunk_id"]
                    evidence = await call(primary, "read_evidence", {"evidence_ref": ref})
                    decoded = json.loads(evidence["data"]["excerpt"])
                    assert decoded["chunk_id"] == ref and decoded["content"] == hit["excerpt"]
                    for bad in (
                        query | {"scope": REJECTED}, query | {"snapshot_id": first},
                        query | {"query": " "}, query | {"query": "x" * 513}, query | {"api_version": "v3"},
                    ):
                        await call(primary, "search_docs", bad, "INVALID_ARGUMENT")

                    async with client_session(url, SECONDARY) as secondary:
                        empty = await call(secondary, "search_docs", query)
                        assert empty["data"]["results"] == [] and not empty["evidence_refs"]
                        await call(secondary, "read_evidence", {"evidence_ref": ref}, "NOT_FOUND")
                        event_query = {"query": "pollEventDeliveries receipt subscription_id", "api_version": "v1"}
                        events = await call(secondary, "search_docs", event_query)
                        assert events["data"]["results"][0]["section_anchor"] == "#/paths/~1v1~1event-deliveries/post"
                        event_ref = events["evidence_refs"][0]
                        await call(secondary, "read_evidence", {"evidence_ref": event_ref})
                        primary_results = await call(primary, "search_docs", event_query)
                        assert event_ref not in primary_results["evidence_refs"]
                        await call(primary, "read_evidence", {"evidence_ref": event_ref}, "NOT_FOUND")

                    copy = tmp_path / "knowledge"
                    shutil.copytree("knowledge/corpus", copy / "corpus")
                    manifest = copy / "manifest.yaml"
                    shutil.copyfile("knowledge/manifest.yaml", manifest)
                    source = copy / "corpus/customers-v2.md"
                    source.write_text(source.read_text() + "\n## Additional section\n\nNew example metadata.\n")
                    second = await asyncio.to_thread(index_corpus, manifest, writer)
                    assert second["snapshot_id"] != first
                    assert db.execute("SELECT snapshot_id FROM app.active_corpus").fetchone()[0] == second["snapshot_id"]
                    assert await call(primary, "search_docs", query) == v2
                    assert await call(primary, "read_evidence", {"evidence_ref": ref}) == evidence

                    fresh = await asyncio.to_thread(CorpusRetriever, reader)
                    assert fresh.snapshot_id == second["snapshot_id"]
                    new_hit = next(hit for hit in fresh.search(
                        "new example metadata", ("public",), "v2", mode="keyword",
                    ) if hit.section_anchor == "#additional-section")
                    await call(primary, "read_evidence", {"evidence_ref": new_hit.chunk_id}, "NOT_FOUND")
                    assert fresh.search("next_cursor", ("partner",), "v2", mode="keyword") == []

            asyncio.run(exercise())

        db.execute("UPDATE app.corpus_snapshots SET embedding_fingerprint = 'different' WHERE snapshot_id = %s",
                   (first,))
        with pytest.raises(CorpusError, match="^corpus_embedding_incompatible$"):
            CorpusRetriever(reader.model_copy(update={"corpus_snapshot_id": first}))
