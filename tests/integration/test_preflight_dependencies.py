"""Read-only CLI dependency checks against provisioned local PostgreSQL."""

import json
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
import pytest

from api_debugger.cli import main

pytestmark = pytest.mark.integration


def test_local_checkpoint_identity_and_grants(checkpoint_database, monkeypatch, capsys):
    def invoke(url, expected_role=None):
        monkeypatch.setenv("CHECKPOINT_DATABASE_URL", url)
        if expected_role is None:
            monkeypatch.delenv("CHECKPOINT_DATABASE_ROLE", raising=False)
        else:
            monkeypatch.setenv("CHECKPOINT_DATABASE_ROLE", expected_role)
        code = main(["preflight", "--component", "lab", "--mode", "deterministic", "--check-dependencies"])
        output = capsys.readouterr()
        assert output.err == ""
        assert "CANARY" not in output.out
        return code, {check["check"]: check for check in json.loads(output.out)["checks"]}

    code, checks = invoke(checkpoint_database)
    assert code == 0
    assert all(checks[name]["status"] == "passed" for name in ("database", "database_identity", "database_grants"))
    code, checks = invoke(checkpoint_database, "different_configured_role")
    assert code == 1
    assert checks["database"]["status"] == "passed"
    assert checks["database_identity"]["status"] == "failed"

    # Operator setup creates a login without CREATEDB or schema creation grants.
    # The CLI itself never creates schemas, roles, or grants.
    role = "preflight_" + uuid4().hex
    with psycopg.connect(checkpoint_database, autocommit=True) as owner:
        owner.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD 'CANARY-local-test' NOCREATEDB").format(sql.Identifier(role)))
        try:
            params = conninfo_to_dict(checkpoint_database)
            params.pop("options", None)
            restricted_url = make_conninfo(**(params | {"user": role, "password": "CANARY-local-test"}))
            code, checks = invoke(restricted_url)
            assert code == 1
            assert checks["database"]["status"] == "passed"
            assert checks["database_identity"]["status"] == "passed"
            assert checks["database_grants"]["status"] == "failed"
        finally:
            owner.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))
