"""Shared isolated PostgreSQL 16 fixture for local integration probes."""
import os
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
import pytest


@pytest.fixture
def checkpoint_database():
    # Only a loopback PostgreSQL 16 service is permitted by this local probe.
    uri = os.environ.get("CHECKPOINT_DATABASE_URL", "postgresql://checkpoint:checkpoint-local@127.0.0.1:55432/checkpoint_probe")
    params = conninfo_to_dict(uri)
    assert params.get("host") in ("127.0.0.1", "localhost", "::1")
    database = "phase0_" + uuid4().hex
    with psycopg.connect(uri, autocommit=True, connect_timeout=5) as admin:
        assert admin.info.server_version // 10000 == 16
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
        try:
            child_uri = make_conninfo(uri, dbname=database, connect_timeout=5)
            with psycopg.connect(child_uri, autocommit=True) as conn:
                conn.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
                conn.execute("CREATE SCHEMA app")
                conn.execute("REVOKE ALL ON SCHEMA app FROM PUBLIC")
            yield make_conninfo(child_uri, options="-c search_path=app")
        finally:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(database)))

