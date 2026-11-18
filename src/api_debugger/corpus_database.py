"""Local PostgreSQL connections for corpus publishing and retrieval."""

from collections.abc import Iterator
from contextlib import contextmanager

import psycopg
from psycopg.conninfo import conninfo_to_dict
from pydantic import SecretStr

from api_debugger.corpus_sources import CorpusError


@contextmanager
def corpus_connection(url: SecretStr, *, read_only: bool = False) -> Iterator[psycopg.Connection]:
    dsn = url.get_secret_value()
    try:
        options = conninfo_to_dict(dsn)
    except psycopg.Error:
        raise CorpusError("invalid_corpus_database_url") from None
    host = options.get("host")
    if (host not in ("127.0.0.1", "localhost", "::1") or "hostaddr" in options or "service" in options
            or not options.get("user") or not options.get("dbname")):
        raise CorpusError("invalid_corpus_database_url")

    with psycopg.connect(
        dsn, hostaddr="::1" if host == "::1" else "127.0.0.1", autocommit=True, connect_timeout=3,
    ) as conn:
        conn.execute("SET search_path TO pg_catalog, app, public")
        if read_only:
            conn.execute("SET default_transaction_read_only TO on")
            conn.execute("SET statement_timeout TO '3000ms'")
        yield conn
