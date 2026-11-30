"""PostgreSQL connections for corpus publishing and retrieval."""

from collections.abc import Collection, Iterator
from contextlib import contextmanager
from typing import Any

import psycopg
from psycopg.conninfo import conninfo_to_dict
from pydantic import SecretStr

from api_debugger.config import LOOPBACK_HOSTS
from api_debugger.corpus_sources import CorpusError


@contextmanager
def corpus_connection(
    url: SecretStr, *, read_only: bool = False, trusted_hosts: Collection[str] = (),
) -> Iterator[psycopg.Connection]:
    dsn = url.get_secret_value()
    try:
        options = conninfo_to_dict(dsn)
    except psycopg.Error:
        raise CorpusError("invalid_corpus_database_url") from None
    host = options.get("host")
    allowed = set(LOOPBACK_HOSTS) | {item.lower() for item in trusted_hosts}
    if (
        not isinstance(host, str)
        or not host
        or host.lower() not in allowed
        or "hostaddr" in options
        or "service" in options
        or not options.get("user")
        or not options.get("dbname")
    ):
        raise CorpusError("invalid_corpus_database_url")

    connect_kwargs: dict[str, Any] = {"autocommit": True, "connect_timeout": 3}
    if host.lower() in LOOPBACK_HOSTS:
        connect_kwargs["hostaddr"] = "::1" if host == "::1" else "127.0.0.1"
    with psycopg.connect(dsn, **connect_kwargs) as conn:
        conn.execute("SET search_path TO pg_catalog, app, public")
        if read_only:
            conn.execute("SET default_transaction_read_only TO on")
            conn.execute("SET statement_timeout TO '3000ms'")
        yield conn
