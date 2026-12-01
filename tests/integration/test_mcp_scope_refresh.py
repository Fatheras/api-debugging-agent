"""Integration tests for live DB-backed MCP scope refresh without restarts."""

import asyncio
import json
import os
import subprocess
import sys

import psycopg
from pydantic import SecretStr
import pytest

from api_debugger.execution_database import seed_integration
from api_debugger.investigation import INVESTIGATION_TOOLS, investigation_binding
from api_debugger.schema_bridge import discover_tools, open_mcp_session
from test_console_api import console_server
from test_durable_execution import PRIMARY_OP_TOKEN, _setup_execution_db
from test_observation_mcp import PRIMARY, observation_server

pytestmark = pytest.mark.integration


def test_mcp_refreshes_scope_after_apply_and_keeps_stale_run_mismatch(checkpoint_database):
    snapshot = _setup_execution_db(checkpoint_database, with_corpus=True)
    seed_integration(SecretStr(checkpoint_database), "lab-demo", "events", expected_event="customer.updated")
    env = os.environ | {
        "DATABASE_URL": checkpoint_database,
        "APP_OPERATOR_CREDENTIAL": PRIMARY_OP_TOKEN,
        "APP_OPERATOR_ID": "console-primary",
        "APP_OPERATOR_SCOPES": '["primary"]',
        "MCP_SERVICE_CREDENTIAL": PRIMARY,
        "INVESTIGATION_INTEGRATION_REF": "lab-demo",
        "CORPUS_SNAPSHOT_ID": snapshot,
        "LANGGRAPH_STRICT_MSGPACK": "true",
    }
    for name in ("APP_OPERATOR_BEARER_TOKEN", "INVESTIGATION_EXPECTED_EVENT", "INVESTIGATION_REQUIRED_API_VERSION"):
        env.pop(name, None)

    headers = {"Authorization": f"Bearer {PRIMARY_OP_TOKEN}"}

    def work():
        proc = subprocess.run(
            [sys.executable, "-m", "api_debugger.cli", "runs", "work-once"],
            env=env, capture_output=True, text=True, timeout=45,
        )
        assert proc.returncode == 0, (proc.stdout, proc.stderr)
        return json.loads(proc.stdout)

    async def inspect_mcp(mcp_url: str) -> dict:
        async with open_mcp_session(mcp_url, 5, SecretStr(PRIMARY)) as session:
            catalog = await discover_tools(session, INVESTIGATION_TOOLS)
            binding = investigation_binding(catalog)
            ctx_res = await session.call_tool("get_integration_context", {"integration_ref": "lab-demo"})
            ctx = json.loads(ctx_res.content[0].text)  # type: ignore[union-attr]
            delivery_ref = next(ref for ref in ctx["evidence_refs"] if ":delivery:" in ref)
            del_res = await session.call_tool("inspect_event_delivery", {"delivery_ref": delivery_ref})
            ev_res = await session.call_tool("read_evidence", {"evidence_ref": delivery_ref})
            docs_res = await session.call_tool(
                "search_docs", {"api_version": "v1", "query": "matching the subscription"},
            )
            return {
                "binding_revision": binding.baseline_revision,
                "context": ctx,
                "delivery": json.loads(del_res.content[0].text),  # type: ignore[union-attr]
                "evidence": json.loads(ev_res.content[0].text),  # type: ignore[union-attr]
                "docs": json.loads(docs_res.content[0].text),  # type: ignore[union-attr]
            }

    with psycopg.connect(checkpoint_database) as db:
        rev1 = db.execute("SELECT config_revision FROM app.integrations WHERE integration_ref = 'lab-demo'").fetchone()[0]

    with observation_server(settings={
        "CORPUS_READ_DATABASE_URL": checkpoint_database,
        "CORPUS_SNAPSHOT_ID": snapshot,
        "DATABASE_URL": checkpoint_database,
    }) as mcp_url:
        env["MCP_SERVER_URL"] = mcp_url
        with console_server(env) as client:
            # Enqueue two runs pinned to rev1: run1 applies rev2, stale_run stays at rev1.
            run1 = client.post(
                "/api/runs",
                headers=headers | {"Idempotency-Key": "run-1"},
                json={"integration_ref": "lab-demo", "symptom": "Customer updates are missing from the sync."},
            ).json()["run_ref"]
            stale_run = client.post(
                "/api/runs",
                headers=headers | {"Idempotency-Key": "run-stale"},
                json={"integration_ref": "lab-demo", "symptom": "Stale baseline run before apply."},
            ).json()["run_ref"]

            assert work()["status"] == "clarification_required"
            # Claim and advance stale_run to clarification_required while still on rev1.
            assert work()["status"] == "clarification_required"

            q1 = client.get(f"/api/runs/{run1}", headers=headers).json()["clarification"]["question_id"]
            assert client.post(
                f"/api/runs/{run1}/answers",
                headers=headers | {"Idempotency-Key": "ans-1"},
                json={"question_id": q1, "event": "customer.updated"},
            ).status_code == 202
            assert work()["status"] == "candidate_ready_for_review"
            proposal = client.get(f"/api/runs/{run1}", headers=headers).json()["proposal"]
            assert client.post(
                f"/api/runs/{run1}/approvals",
                headers=headers | {"Idempotency-Key": "app-1"},
                json={
                    "proposal_ref": proposal["proposal_ref"],
                    "proposal_revision": proposal["proposal_revision"],
                    "decision": "approved",
                },
            ).status_code == 202
            assert work()["status"] == "resolved_verified"

            with psycopg.connect(checkpoint_database) as db:
                row = db.execute(
                    "SELECT config_seq, config_revision, config->>'event_type' FROM app.integrations WHERE integration_ref = 'lab-demo'",
                ).fetchone()
                assert row is not None
                seq2, rev2, event2 = row
                assert seq2 == 2 and rev2 != rev1 and event2 == "customer.updated"

            # Without restarting MCP or reseeding, MCP serves rev2 scope & refreshed evidence.
            observed = asyncio.run(inspect_mcp(mcp_url))
            assert observed["binding_revision"] == rev2
            assert observed["context"]["data"]["baseline_revision"] == rev2
            assert observed["context"]["data"]["configuration"]["event_type"] == "customer.updated"
            assert observed["delivery"]["data"]["subscription"]["event_type"] == "customer.updated"
            assert observed["delivery"]["data"]["consumption"]["consumed"] is True
            assert "customer.updated" in observed["evidence"]["data"]["excerpt"]
            assert observed["docs"]["status"] == "ok" and observed["docs"]["data"]["results"]

            # Stale existing run pinned to rev1 still fails closed with SCOPE_MISMATCH on resume.
            q_stale = client.get(f"/api/runs/{stale_run}", headers=headers).json()["clarification"]["question_id"]
            assert client.post(
                f"/api/runs/{stale_run}/answers",
                headers=headers | {"Idempotency-Key": "ans-stale"},
                json={"question_id": q_stale, "event": "customer.updated"},
            ).status_code == 202
            failed = subprocess.run(
                [sys.executable, "-m", "api_debugger.cli", "runs", "work-once"],
                env=env, capture_output=True, text=True, timeout=45,
            )
            assert failed.returncode == 1
            assert json.loads(failed.stdout)["error"] == "SCOPE_MISMATCH"
            with psycopg.connect(checkpoint_database) as db:
                db.execute(
                    "UPDATE app.jobs SET status = 'completed', completed_at = clock_timestamp() WHERE run_ref = %s AND status = 'claimed'",
                    (stale_run,),
                )

            # New run against lab-demo sees rev2, avoids SCOPE_MISMATCH, and leaves config unchanged.
            run2 = client.post(
                "/api/runs",
                headers=headers | {"Idempotency-Key": "run-2"},
                json={
                    "integration_ref": "lab-demo",
                    "symptom": "Customer updates are missing from the sync. The integration should consume customer.updated.",
                    "expected_event": "customer.updated",
                },
            ).json()["run_ref"]
            result2 = work()
            report2 = client.get(f"/api/runs/{run2}/report", headers=headers).json()
            assert result2["status"] in ("partial", "unresolved", "diagnosed")
            assert report2["investigation"]["context"]["baseline_revision"] == rev2
            assert report2["terminal_reason"] != "scope_mismatch"
            trace = [(item["action"], item["outcome"]) for item in report2["investigation"]["action_trace"]]
            assert ("get_integration_context", "passed") in trace
            assert ("inspect_event_delivery", "passed") in trace
            assert ("search_docs", "passed") in trace
            assert ("propose_config_patch", "EMPTY_DIFF") in trace
            assert result2["status"] == report2["status"]
            with psycopg.connect(checkpoint_database) as db:
                assert db.execute(
                    "SELECT config_seq, config_revision, config->>'event_type' FROM app.integrations WHERE integration_ref = 'lab-demo'",
                ).fetchone() == (2, rev2, "customer.updated")
