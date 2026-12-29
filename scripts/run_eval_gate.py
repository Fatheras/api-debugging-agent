"""Automated deterministic evaluation execution and semantic quality gate (Stage 2.3C.2).

Orchestrates an isolated stub-mode evaluation run against a disposable loopback PostgreSQL 16
instance with pgvector, creating fresh uniquely named corpus and evaluation databases per
invocation, cleaning up only databases verified as created by this invocation, executing all
three splits with ``--stub`` and ``--apply``, validating results with ``scripts/check_eval.py
--mode semantic``, enforcing the documented hybrid retrieval Recall@5 threshold, emitting
sanitized JSON and Markdown summaries, and optionally writing a concise sanitized GitHub
Actions step summary.

Does not install dependencies, download models, manage Docker containers, invoke live models,
or touch existing corpus/evaluation databases.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import secrets
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, LiteralString, cast
from urllib.parse import urlsplit

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from pydantic import SecretStr

from api_debugger.cached_embedding import cached_artifact
from api_debugger.config import validate_postgres_url
from api_debugger.evaluation_scoring import WORKFLOWS as MATRIX_WORKFLOWS
from api_debugger.retrieval_evaluation import RECALL_TARGET

REPO_ROOT = Path(__file__).resolve().parents[1]
VECTOR_SQL_PATH = REPO_ROOT / "deploy" / "postgres" / "001-vector.sql"
CORPUS_MANIFEST_PATH = REPO_ROOT / "knowledge" / "manifest.yaml"
SUITE_PATH = REPO_ROOT / "eval" / "investigations-v1.json"
DEFAULT_EMBEDDING_DIR = REPO_ROOT / ".cache" / "embedding-model"
DEFAULT_EMBEDDING_MANIFEST = REPO_ROOT / "knowledge" / "embedding-manifest.json"
DEFAULT_EVALUATIONS_DIR = REPO_ROOT / ".cache" / "evaluations"
CHECK_EVAL_SCRIPT = REPO_ROOT / "scripts" / "check_eval.py"

SPLIT_SPECS: tuple[tuple[str, int], ...] = (
    ("development", 18),
    ("validation", 6),
    ("held-out", 12),
)
# Preserve the historical evaluation database.
RESERVED_DB_NAMES: frozenset[str] = frozenset({
    "postgres", "template0", "template1", "checkpoint_probe", "portfolio_eval",
})
DISPOSABLE_DB_RE = re.compile(r"^api_dbg_eval_(?:corpus|matrix)_[0-9a-f]{16}$")
GIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
SYS_ID_RE = re.compile(r"^[0-9]{1,32}$")
PENDING_STAGES: frozenset[str] = frozenset({
    "create_outcome_uncertain",
    "oid_lookup_pending",
    "oid_capture_failed",
})
SAFE_ENV_PASSTHROUGH: tuple[str, ...] = (
    "PATH", "HOME", "TMPDIR", "USER", "LOGNAME", "LANG", "LC_ALL",
    "UV_CACHE_DIR", "UV_PYTHON_INSTALL_DIR", "XDG_CACHE_HOME",
)
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]+")


class GateError(RuntimeError):
    """Sanitized failure holding only fixed criteria and safe messages."""

    def __init__(self, criterion: str, message: str) -> None:
        super().__init__(message)
        self.criterion = criterion
        self.safe_message = message


@dataclass(frozen=True)
class DatabaseTarget:
    dsn: str
    display_target: str
    admin_dbname: str
    system_identifier: str
    server_version: str
    vector_version: str


@dataclass(frozen=True)
class OwnedDatabase:
    name: str
    oid: int
    role: str


@dataclass(frozen=True)
class PendingDatabase:
    name: str
    role: str
    cluster_system_identifier: str
    stage: str


@dataclass
class RunState:
    run_dir: Path | None = None
    artifacts_dir: Path | None = None
    summaries_dir: Path | None = None
    logs_dir: Path | None = None
    git_revision: str | None = None
    worktree_clean: bool | None = None
    snapshot_id: str | None = None
    admin_dbname: str = ""
    corpus_db: OwnedDatabase | None = None
    eval_db: OwnedDatabase | None = None
    owned_dbs: list[OwnedDatabase] = field(default_factory=list)
    pending_dbs: dict[str, PendingDatabase] = field(default_factory=dict)
    cleanup_status: dict[str, str] = field(default_factory=dict)
    step_timings_ms: list[tuple[str, int]] = field(default_factory=list)
    failure_criterion: str | None = None
    failure_message: str | None = None
    checker_failures: list[dict[str, Any]] = field(default_factory=list)
    summary_data: dict[str, Any] | None = None


def _base_child_env(extra: Mapping[str, str]) -> dict[str, str]:
    env: dict[str, str] = {
        key: os.environ[key]
        for key in SAFE_ENV_PASSTHROUGH
        if key in os.environ and os.environ[key]
    }
    env["UV_OFFLINE"] = "1"
    env["HF_HUB_OFFLINE"] = "1"
    env["HF_HUB_DISABLE_TELEMETRY"] = "1"
    env["LANGGRAPH_STRICT_MSGPACK"] = "true"
    env.update(extra)
    return env


def validate_database_url(dsn: str) -> tuple[str, str, str]:
    """Validate CHECKPOINT_DATABASE_URL as an explicit loopback PostgreSQL URL."""
    if not dsn or not dsn.strip():
        raise GateError(
            "missing_database_url",
            "CHECKPOINT_DATABASE_URL must be set to a disposable loopback PostgreSQL 16 URL.",
        )
    try:
        parsed = urlsplit(dsn)
        params = conninfo_to_dict(dsn)
        if parsed.scheme not in ("postgres", "postgresql"):
            raise ValueError("unsupported scheme")
        validate_postgres_url(SecretStr(dsn))
    except Exception:
        raise GateError(
            "unsafe_database_url",
            "CHECKPOINT_DATABASE_URL must be a valid postgres:// or postgresql:// URL "
            "targeting an explicit loopback host, user, and database without hostaddr or service.",
        ) from None
    host = str(params["host"]).lower()
    port = str(params.get("port") or "5432")
    dbname = str(params["dbname"])
    display = f"[{host}]:{port}/{dbname}" if ":" in host else f"{host}:{port}/{dbname}"
    return host, display, dbname


def verify_prerequisites(dsn: str) -> DatabaseTarget:
    """Verify PostgreSQL 16, pgvector, CREATEDB privilege, and capture cluster identity."""
    _, display_target, _ = validate_database_url(dsn)
    try:
        with psycopg.connect(dsn, connect_timeout=3, autocommit=True) as conn:
            conn.execute("SET statement_timeout = '3000ms'")
            conn.execute("SET default_transaction_read_only = on")
            row = conn.execute(
                """
                SELECT current_database(),
                       current_setting('server_version'),
                       current_setting('server_version_num')::int,
                       (SELECT system_identifier::text FROM pg_control_system()),
                       has_database_privilege(current_user, current_database(), 'CONNECT'),
                       has_database_privilege(current_user, current_database(), 'CREATE'),
                       (SELECT rolcreatedb OR rolsuper FROM pg_roles WHERE rolname = current_user),
                       (SELECT default_version FROM pg_available_extensions WHERE name = 'vector')
                """
            ).fetchone()
    except Exception:
        raise GateError(
            "database_unavailable",
            "Could not connect to CHECKPOINT_DATABASE_URL or query PostgreSQL prerequisites.",
        ) from None
    if row is None:
        raise GateError("database_unavailable", "PostgreSQL prerequisite query returned no result.")
    current_db, version_text, version_num, sys_id, can_connect, can_create, can_createdb, vector_ver = row
    if version_num // 10000 != 16:
        raise GateError(
            "unsupported_postgres_version",
            f"PostgreSQL major version 16 is required (found {version_text}).",
        )
    if not vector_ver:
        raise GateError(
            "pgvector_unavailable",
            "pgvector extension ('vector') is not available in the target PostgreSQL instance.",
        )
    if not (can_connect and can_create and can_createdb):
        raise GateError(
            "insufficient_database_privileges",
            "Target PostgreSQL role lacks required disposable evaluation privileges (CONNECT, CREATE, CREATEDB).",
        )
    return DatabaseTarget(
        dsn=dsn,
        display_target=display_target,
        admin_dbname=str(current_db),
        system_identifier=str(sys_id),
        server_version=str(version_text),
        vector_version=str(vector_ver),
    )


def verify_embedding_cache(model_path: Path, manifest_path: Path) -> tuple[Path, str, int]:
    try:
        root, manifest = cached_artifact(model_path, manifest_path)
    except Exception:
        raise GateError(
            "embedding_cache_invalid",
            "Embedding cache verification failed. Provision pinned artifacts explicitly with "
            "scripts/cache_embedding_model.py or verify EMBEDDING_MODEL_PATH and EMBEDDING_ARTIFACT_MANIFEST.",
        ) from None
    return root, str(manifest.revision), len(manifest.files)


def allocate_database_name(role: str, admin_dbname: str) -> str:
    if role not in ("corpus", "matrix"):
        raise GateError("invalid_database_role", "Unsupported temporary database role.")
    name = f"api_dbg_eval_{role}_{secrets.token_hex(8)}"
    if (
        not DISPOSABLE_DB_RE.fullmatch(name)
        or name in RESERVED_DB_NAMES
        or name == admin_dbname
    ):
        raise GateError("unsafe_database_name", "Generated database name failed safety validation.")
    return name


def _safe_pending_fields(
    entry: PendingDatabase,
    *,
    admin_dbname: str = "",
) -> tuple[str | None, str, str, str]:
    safe_name = (
        entry.name
        if DISPOSABLE_DB_RE.fullmatch(entry.name)
        and entry.name not in RESERVED_DB_NAMES
        and entry.name != admin_dbname
        else None
    )
    safe_role = entry.role if entry.role in ("corpus", "matrix") else "unknown"
    safe_stage = entry.stage if entry.stage in PENDING_STAGES else "create_outcome_uncertain"
    safe_sys_id = (
        entry.cluster_system_identifier
        if SYS_ID_RE.fullmatch(entry.cluster_system_identifier)
        else "unavailable"
    )
    return safe_name, safe_role, safe_stage, safe_sys_id


def format_unresolved_database_diagnostics(
    pending: Iterable[PendingDatabase],
    *,
    admin_dbname: str = "",
) -> list[str]:
    lines: list[str] = []
    for entry in sorted(pending, key=lambda item: item.name):
        safe_name, safe_role, safe_stage, safe_sys_id = _safe_pending_fields(
            entry, admin_dbname=admin_dbname,
        )
        display_name = safe_name if safe_name is not None else "redacted_unsafe_name"
        lines.append(
            f"UNRESOLVED_DB: name={display_name} role={safe_role} stage={safe_stage} "
            f"cluster_system_identifier={safe_sys_id} "
            "(not dropped automatically because OID ownership was not confirmed)"
        )
        if safe_name is not None and safe_sys_id != "unavailable":
            lines.append(
                "  Manual recovery (read-only verification first): "
                f"confirm SELECT system_identifier FROM pg_control_system(); equals {safe_sys_id}, "
                "then inspect "
                f"SELECT datname, oid, pg_get_userbyid(datdba) FROM pg_database WHERE datname = '{safe_name}'; "
                f"and only after confirming ownership manually drop \"{safe_name}\"."
            )
        else:
            lines.append(
                "  Manual recovery withheld because database identity or cluster system_identifier "
                "failed safety validation."
            )
    return lines


def create_owned_database(
    target: DatabaseTarget,
    role: str,
    *,
    owned_dbs: list[OwnedDatabase] | None = None,
    pending_dbs: dict[str, PendingDatabase] | None = None,
    on_registered: Callable[[OwnedDatabase], None] | None = None,
) -> OwnedDatabase:
    """Create a disposable database and register confirmed OID ownership atomically w.r.t. signals.

    Defers SIGINT/SIGTERM (when not ignored by the caller) across CREATE DATABASE, OID lookup,
    and ownership registration inside the creation connection context, restores handlers, and
    then raises KeyboardInterrupt if a signal was deferred. Never drops a database by name.
    """
    name = allocate_database_name(role, target.admin_dbname)
    deferred_signals: list[int] = []
    prev_handlers: dict[int, Any] = {}
    create_issued = False
    registered = False
    create_stage = "connecting"
    db: OwnedDatabase | None = None

    try:
        if threading.current_thread() is threading.main_thread():
            def _defer_signal(signum: int, _frame: Any) -> None:
                deferred_signals.append(signum)

            for sig in (signal.SIGINT, signal.SIGTERM):
                prev = signal.getsignal(sig)
                if prev is not signal.SIG_IGN:
                    prev_handlers[sig] = prev
                    signal.signal(sig, _defer_signal)

        with psycopg.connect(target.dsn, connect_timeout=3, autocommit=True) as conn:
            create_issued = True
            create_stage = "create_outcome_uncertain"
            if pending_dbs is not None:
                pending_dbs[name] = PendingDatabase(
                    name=name,
                    role=role,
                    cluster_system_identifier=target.system_identifier,
                    stage=create_stage,
                )
            conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
            create_stage = "oid_lookup_pending"
            if pending_dbs is not None:
                pending_dbs[name] = PendingDatabase(
                    name=name,
                    role=role,
                    cluster_system_identifier=target.system_identifier,
                    stage=create_stage,
                )
            row = conn.execute(
                "SELECT oid::bigint FROM pg_database WHERE datname = %s",
                (name,),
            ).fetchone()
            if row is None or isinstance(row[0], bool) or not isinstance(row[0], int) or row[0] <= 0:
                if pending_dbs is not None:
                    pending_dbs[name] = PendingDatabase(
                        name=name,
                        role=role,
                        cluster_system_identifier=target.system_identifier,
                        stage="oid_capture_failed",
                    )
                raise GateError(
                    "database_ownership_unconfirmed",
                    f"Could not capture a valid OID for newly created {role} database; "
                    "automated cleanup will not drop it by name.",
                )
            db = OwnedDatabase(name=name, oid=row[0], role=role)
            if owned_dbs is not None:
                owned_dbs.append(db)
            if pending_dbs is not None:
                pending_dbs.pop(name, None)
            registered = True
            if on_registered is not None:
                on_registered(db)
    except KeyboardInterrupt:
        if create_issued and not registered and pending_dbs is not None:
            pending_dbs[name] = PendingDatabase(
                name=name,
                role=role,
                cluster_system_identifier=target.system_identifier,
                stage="oid_capture_failed" if create_stage == "oid_lookup_pending" else "create_outcome_uncertain",
            )
        raise
    except GateError:
        raise
    except Exception:
        if registered:
            raise GateError(
                "database_create_failed",
                f"Error occurred after registering disposable {role} database; "
                "registered database remains eligible for cleanup.",
            ) from None
        if not create_issued:
            raise GateError(
                "database_create_failed",
                f"Failed to connect to create disposable {role} database.",
            ) from None
        stage = "oid_capture_failed" if create_stage == "oid_lookup_pending" else "create_outcome_uncertain"
        if pending_dbs is not None:
            pending_dbs[name] = PendingDatabase(
                name=name,
                role=role,
                cluster_system_identifier=target.system_identifier,
                stage=stage,
            )
        if stage == "oid_capture_failed":
            raise GateError(
                "database_ownership_unconfirmed",
                f"Disposable {role} database creation may have succeeded, but OID ownership could not be confirmed; "
                "automated cleanup will not drop it by name.",
            ) from None
        raise GateError(
            "database_create_failed",
            f"Failed to create disposable {role} database; creation outcome is uncertain.",
        ) from None
    finally:
        for sig, prev in prev_handlers.items():
            signal.signal(sig, prev)

    if deferred_signals:
        sig_num = deferred_signals[0]
        try:
            sig_name = signal.Signals(sig_num).name
        except ValueError:
            sig_name = str(sig_num)
        raise KeyboardInterrupt(f"Deferred {sig_name} received during disposable database creation")

    assert db is not None
    return db


def enable_pgvector(target: DatabaseTarget, db: OwnedDatabase) -> None:
    if not VECTOR_SQL_PATH.is_file():
        raise GateError("migration_files_unavailable", "Missing deploy/postgres/001-vector.sql.")
    statement = VECTOR_SQL_PATH.read_text(encoding="utf-8")
    db_dsn = make_conninfo(target.dsn, dbname=db.name)
    try:
        with psycopg.connect(db_dsn, connect_timeout=3, autocommit=True) as conn:
            conn.execute(cast(LiteralString, statement))
    except Exception:
        raise GateError(
            "pgvector_enable_failed",
            "Failed to enable pgvector extension in disposable corpus database.",
        ) from None


def cleanup_owned_databases(target: DatabaseTarget | None, owned: Sequence[OwnedDatabase]) -> dict[str, str]:
    """Drop only databases whose cluster identity, name, and OID match what we created."""
    statuses: dict[str, str] = {}
    if target is None or not owned:
        return statuses

    prev_sigint = signal.signal(signal.SIGINT, signal.SIG_IGN)
    prev_sigterm = signal.signal(signal.SIGTERM, signal.SIG_IGN)
    try:
        try:
            with psycopg.connect(target.dsn, connect_timeout=3, autocommit=True) as conn:
                sys_row = conn.execute("SELECT system_identifier::text FROM pg_control_system()").fetchone()
                if sys_row is None or str(sys_row[0]) != target.system_identifier:
                    for db in reversed(owned):
                        statuses[db.name] = "skipped_cluster_mismatch"
                    return statuses

                for db in reversed(owned):
                    if not DISPOSABLE_DB_RE.fullmatch(db.name) or db.name in RESERVED_DB_NAMES or db.name == target.admin_dbname:
                        statuses[db.name] = "skipped_unsafe_name"
                        continue
                    oid_row = conn.execute(
                        "SELECT oid::bigint FROM pg_database WHERE datname = %s",
                        (db.name,),
                    ).fetchone()
                    if oid_row is None:
                        statuses[db.name] = "already_absent"
                        continue
                    if int(oid_row[0]) != db.oid:
                        statuses[db.name] = "skipped_oid_mismatch"
                        continue
                    try:
                        conn.execute(
                            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                            "WHERE datname = %s AND pid <> pg_backend_pid()",
                            (db.name,),
                        )
                        recheck = conn.execute(
                            "SELECT oid::bigint FROM pg_database WHERE datname = %s",
                            (db.name,),
                        ).fetchone()
                        if recheck is None or int(recheck[0]) != db.oid:
                            statuses[db.name] = "skipped_oid_mismatch"
                            continue
                        conn.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(db.name)))
                        statuses[db.name] = "dropped"
                    except Exception:
                        statuses[db.name] = "drop_failed"
        except Exception:
            for db in reversed(owned):
                statuses.setdefault(db.name, "cleanup_connection_failed")
    finally:
        signal.signal(signal.SIGINT, prev_sigint)
        signal.signal(signal.SIGTERM, prev_sigterm)
    return statuses


def _is_within(path: Path, directory: Path) -> bool:
    try:
        path.relative_to(directory)
        return True
    except ValueError:
        return False


def _has_symlink_component(path: Path) -> bool:
    current = Path(path.anchor) if path.is_absolute() else Path()
    parts = path.parts[1:] if path.is_absolute() else path.parts
    for part in parts:
        current = current / part
        if current.is_symlink():
            return True
    return False


def allocate_run_directories(output_dir: Path | None) -> tuple[Path, Path, Path, Path]:
    if output_dir is None:
        DEFAULT_EVALUATIONS_DIR.mkdir(parents=True, exist_ok=True)
        run_dir = Path(tempfile.mkdtemp(prefix="eval-gate-", dir=DEFAULT_EVALUATIONS_DIR))
        os.chmod(run_dir, 0o700)
    else:
        if _has_symlink_component(output_dir):
            raise GateError("unsafe_output_dir", "EVAL_OUTPUT_DIR must not target or traverse a symbolic link.")
        resolved = output_dir.resolve(strict=False)
        for parent in resolved.parents:
            if parent.exists() and not parent.is_dir():
                raise GateError("unsafe_output_dir", "EVAL_OUTPUT_DIR has a non-directory parent component.")
        for protected_name in ("src", "tests", "scripts", "eval", "knowledge", "deploy", "docs", ".github", ".git"):
            protected_root = (REPO_ROOT / protected_name).resolve(strict=False)
            if resolved == protected_root or _is_within(resolved, protected_root):
                raise GateError("unsafe_output_dir", "EVAL_OUTPUT_DIR must not target a repository source or manifest directory.")
        if resolved.exists():
            if not resolved.is_dir():
                raise GateError("unsafe_output_dir", "EVAL_OUTPUT_DIR exists and is not a directory.")
            if any(resolved.iterdir()):
                raise GateError("unsafe_output_dir", "EVAL_OUTPUT_DIR must be empty or non-existent to prevent overwrites.")
        else:
            resolved.mkdir(parents=True, mode=0o700)
        os.chmod(resolved, 0o700)
        run_dir = resolved

    artifacts_dir = run_dir / "artifacts"
    summaries_dir = run_dir / "summaries"
    logs_dir = run_dir / "logs"
    for child in (artifacts_dir, summaries_dir, logs_dir):
        child.mkdir(mode=0o700, exist_ok=True)
        os.chmod(child, 0o700)
    return run_dir, artifacts_dir, summaries_dir, logs_dir


def _run_step(
    label: str,
    cmd: Sequence[str],
    *,
    env: Mapping[str, str],
    cwd: Path,
    stdout_path: Path | None,
    stderr_path: Path,
    state: RunState,
    failure_criterion: str,
    allow_nonzero: bool = False,
) -> tuple[int, str]:
    """Execute one subprocess without shell pipelines or credential echoing."""
    start = time.monotonic()
    stdout_text = ""
    stderr_path.parent.mkdir(parents=True, exist_ok=True)
    if stdout_path is not None:
        stdout_path.parent.mkdir(parents=True, exist_ok=True)
        with stdout_path.open("w", encoding="utf-8") as out_f, stderr_path.open("w", encoding="utf-8") as err_f:
            os.chmod(stdout_path, 0o600)
            os.chmod(stderr_path, 0o600)
            proc = subprocess.run(list(cmd), cwd=cwd, env=dict(env), stdout=out_f, stderr=err_f, check=False)
        rc = proc.returncode
    else:
        with stderr_path.open("w", encoding="utf-8") as err_f:
            os.chmod(stderr_path, 0o600)
            proc = subprocess.run(list(cmd), cwd=cwd, env=dict(env), capture_output=True, text=True, check=False)
            err_f.write(proc.stderr or "")
        rc = proc.returncode
        stdout_text = proc.stdout or ""
    duration_ms = int(round((time.monotonic() - start) * 1000))
    state.step_timings_ms.append((label, duration_ms))
    print(f"  [{duration_ms} ms] {label}: exit {rc}", flush=True)
    if rc != 0 and not allow_nonzero:
        # Leave raw stderr in private log file; never dump raw stderr to stdout/CI.
        raise GateError(failure_criterion, f"Step '{label}' failed with exit status {rc}.")
    return rc, stdout_text


def _git_metadata(cwd: Path) -> tuple[str, bool]:
    try:
        rev = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=cwd, text=True).strip()
        porcelain = subprocess.check_output(["git", "status", "--porcelain=v1"], cwd=cwd, text=True)
    except Exception:
        raise GateError("git_metadata_unavailable", "Could not determine Git HEAD revision or worktree status.") from None
    if not GIT_SHA_RE.fullmatch(rev):
        raise GateError("git_metadata_unavailable", "Git HEAD revision is not a valid 40-hex SHA.")
    return rev, not bool(porcelain.strip())


def enforce_retrieval_threshold(summary: Mapping[str, Any], *, recall_target: float = RECALL_TARGET) -> None:
    """Enforce documented hybrid Recall@5 >= recall_target across all distinct retrieval configs."""
    retrieval = summary.get("retrieval")
    if not isinstance(retrieval, dict):
        raise GateError("retrieval_incomplete", "Evaluation summary is missing retrieval results.")
    configs = retrieval.get("configurations")
    if not isinstance(configs, list) or not configs:
        raise GateError("retrieval_incomplete", "Evaluation summary contains no retrieval configurations.")
    for idx, cfg in enumerate(configs):
        if not isinstance(cfg, dict):
            raise GateError("retrieval_incomplete", f"Retrieval configuration {idx} is invalid.")
        methods = cfg.get("methods")
        hybrid = methods.get("hybrid") if isinstance(methods, dict) else None
        if not isinstance(hybrid, dict):
            raise GateError("retrieval_incomplete", f"Retrieval configuration {idx} is missing hybrid results.")
        recall = hybrid.get("recall_at_5")
        meets = hybrid.get("meets_recall_target")
        if (
            not isinstance(recall, (int, float))
            or isinstance(recall, bool)
            or recall < recall_target
            or meets is not True
        ):
            raise GateError(
                "retrieval_recall_below_target",
                f"Hybrid Recall@5 did not meet the required threshold ({recall_target}).",
            )


def _format_step_summary_md(state: RunState, *, passed: bool) -> str:
    clean_label = "clean committed revision" if state.worktree_clean else "uncommitted local changes present"
    lines = [
        f"## Evaluation Quality Gate — {'PASSED' if passed else 'FAILED'}",
        "",
        f"- **Evaluated revision:** `{state.git_revision or 'unavailable'}` ({clean_label})",
        f"- **Corpus snapshot:** `{state.snapshot_id or 'unavailable'}`",
        "- **Mode:** deterministic offline stub (`--stub`, simulated operator approval, `live_database_verified: false`)",
        "",
    ]
    if not passed:
        lines.extend([
            f"- **Failure criterion:** `{state.failure_criterion or 'evaluation_gate_failed'}`",
            f"- **Detail:** {CONTROL_RE.sub(' ', state.failure_message or 'Evaluation gate failed.')}",
        ])
        if state.checker_failures:
            lines.extend(["", "| Criterion | Split | Case | Workflow |", "| --- | --- | --- | --- |"])
            safe_crit_re = re.compile(r"^[a-z][a-z0-9_]{1,63}$")
            safe_id_re = re.compile(r"^[a-z][a-z0-9-]{1,63}$")
            for item in state.checker_failures[:20]:
                raw_crit = item.get("criterion")
                crit = raw_crit if isinstance(raw_crit, str) and safe_crit_re.fullmatch(raw_crit) else "redacted_criterion"
                raw_sp = item.get("split")
                sp = raw_sp if isinstance(raw_sp, str) and raw_sp in ("development", "validation", "held-out") else "—"
                raw_cid = item.get("case_id")
                cid = raw_cid if isinstance(raw_cid, str) and safe_id_re.fullmatch(raw_cid) else "—"
                raw_wf = item.get("workflow")
                wf = raw_wf if isinstance(raw_wf, str) and raw_wf in MATRIX_WORKFLOWS else "—"
                lines.append(f"| `{crit}` | {sp} | {cid} | {wf} |")
    elif state.summary_data is not None:
        counts = state.summary_data.get("counts") or {}
        workflows = state.summary_data.get("workflows") or {}
        review = state.summary_data.get("human_review_coverage") or {}
        retrieval = state.summary_data.get("retrieval") or {}
        lines.extend([
            f"- **Coverage:** {counts.get('unique_cases')} unique cases · "
            f"{counts.get('smoke_attempts')} smoke attempts · "
            f"{counts.get('scored_attempts')} scored attempts · "
            f"**{counts.get('total_persisted_verified_repairs')}** persisted verified repairs",
            f"- **Human review:** {review.get('reviewed_attempts', 0)}/{review.get('total_attempts', 0)} reviewed",
            "",
            "| Workflow | Verified Repairs | No-Change Matches | False Resolutions | Speculative Proposals | Model Actions | MCP Calls |",
            "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
        ])
        for wf in MATRIX_WORKFLOWS:
            w = workflows.get(wf) or {}
            sr = (w.get("supported_repairs") or {}).get("persisted_approved_repairs") or {}
            nc = (w.get("no_change") or {}).get("expected_outcome_matches") or {}
            fr = w.get("false_resolutions") or {}
            sp = (w.get("speculative_proposals") or {}).get("total_speculative_proposals", 0)
            res = w.get("resources") or {}
            lines.append(
                f"| `{wf}` | {sr.get('numerator')}/{sr.get('denominator')} "
                f"| {nc.get('numerator')}/{nc.get('denominator')} "
                f"| {fr.get('numerator')}/{fr.get('denominator')} "
                f"| {sp} | {res.get('model_attempts')} | {res.get('mcp_attempts')} |"
            )
        configs = retrieval.get("configurations") or []
        if configs:
            methods = configs[0].get("methods") or {}
            hy = methods.get("hybrid") or {}
            kw = methods.get("keyword_only") or {}
            lines.extend([
                "",
                f"- **Retrieval (deduplicated, {configs[0].get('answerable_queries')}/{configs[0].get('total_queries')} answerable):** "
                f"hybrid Recall@5 `{hy.get('recall_at_5')}` (target met: `{hy.get('meets_recall_target')}`), "
                f"keyword-only Recall@5 `{kw.get('recall_at_5')}`",
            ])
    if state.cleanup_status:
        lines.extend(["", f"- **Disposable DB cleanup:** {', '.join(f'`{k}`={v}' for k, v in sorted(state.cleanup_status.items()))}"])
    if state.pending_dbs:
        lines.extend([
            "",
            "- **Unresolved disposable databases (not dropped automatically; OID ownership unconfirmed):**",
            "",
            "| Database | Role | Stage | Cluster system_identifier |",
            "| --- | --- | --- | --- |",
        ])
        for entry in sorted(state.pending_dbs.values(), key=lambda item: item.name):
            safe_name, safe_role, safe_stage, safe_sys_id = _safe_pending_fields(
                entry, admin_dbname=state.admin_dbname,
            )
            display_name = f"`{safe_name}`" if safe_name is not None else "redacted"
            lines.append(f"| {display_name} | {safe_role} | `{safe_stage}` | `{safe_sys_id}` |")
        lines.extend([
            "",
            "  Verify `SELECT system_identifier FROM pg_control_system();` and inspect matching "
            "`pg_database` entries (name, OID, owner) before manually dropping any confirmed leftover database.",
        ])
    return "\n".join(lines) + "\n"


def write_github_step_summary(summary_path: Path | None, state: RunState, *, passed: bool) -> None:
    if summary_path is None:
        return
    if _has_symlink_component(summary_path):
        return
    try:
        with summary_path.open("a", encoding="utf-8") as handle:
            handle.write(_format_step_summary_md(state, passed=passed))
    except OSError:
        # Never mask evaluation gate outcome or emit raw OS path errors.
        print("NOTE: Could not append sanitized summary to GITHUB_STEP_SUMMARY.", flush=True)


def _safe_rel_display(path: Path | None) -> str:
    if path is None:
        return "none"
    try:
        return str(path.relative_to(REPO_ROOT))
    except ValueError:
        return path.name


def run_eval_gate(
    *,
    checkpoint_database_url: str,
    embedding_model_path: Path,
    embedding_manifest_path: Path,
    output_dir: Path | None = None,
    github_step_summary: Path | None = None,
    repo_root: Path = REPO_ROOT,
) -> tuple[int, RunState]:
    state = RunState()
    target: DatabaseTarget | None = None
    prev_sigterm = signal.getsignal(signal.SIGTERM)

    def _handle_sigterm(_signum: int, _frame: Any) -> None:
        raise KeyboardInterrupt("SIGTERM received")

    exit_code = 1
    signal.signal(signal.SIGTERM, _handle_sigterm)
    try:
        print("==> Verify disposable PostgreSQL 16 and pgvector (read-only)", flush=True)
        target = verify_prerequisites(checkpoint_database_url)
        state.admin_dbname = target.admin_dbname
        print(
            f"Database ready: {target.display_target} (db={target.admin_dbname}, "
            f"PostgreSQL {target.server_version}, pgvector {target.vector_version})",
            flush=True,
        )

        print("\n==> Verify pinned embedding cache integrity", flush=True)
        emb_root, emb_rev, emb_count = verify_embedding_cache(embedding_model_path, embedding_manifest_path)
        print(f"Embedding cache ready: revision {emb_rev} ({emb_count} files verified)", flush=True)

        state.git_revision, state.worktree_clean = _git_metadata(repo_root)
        run_dir, artifacts_dir, summaries_dir, logs_dir = allocate_run_directories(output_dir)
        state.run_dir = run_dir
        state.artifacts_dir = artifacts_dir
        state.summaries_dir = summaries_dir
        state.logs_dir = logs_dir

        print("\n==> Validate evaluation suite manifest", flush=True)
        _run_step(
            "eval-validate",
            ["uv", "run", "--offline", "--no-sync", "--frozen", "python", "-m", "api_debugger.cli", "eval-validate"],
            env=_base_child_env({}),
            cwd=repo_root,
            stdout_path=None,
            stderr_path=logs_dir / "eval-validate.err",
            state=state,
            failure_criterion="eval_validate_failed",
        )

        print("\n==> Provision isolated disposable corpus and evaluation databases", flush=True)
        def _register_corpus(db: OwnedDatabase) -> None:
            state.corpus_db = db

        corpus_db = create_owned_database(
            target,
            "corpus",
            owned_dbs=state.owned_dbs,
            pending_dbs=state.pending_dbs,
            on_registered=_register_corpus,
        )
        print(f"Created disposable corpus database: {corpus_db.name}", flush=True)
        enable_pgvector(target, corpus_db)
        corpus_url = make_conninfo(target.dsn, dbname=corpus_db.name)

        _run_step(
            "corpus-db-migrate",
            [
                "uv", "run", "--offline", "--no-sync", "--frozen",
                "python", "-m", "api_debugger.cli", "db-migrate", "--include-corpus",
            ],
            env=_base_child_env({"OPERATOR_DATABASE_URL": corpus_url}),
            cwd=repo_root,
            stdout_path=None,
            stderr_path=logs_dir / "corpus-db-migrate.err",
            state=state,
            failure_criterion="corpus_migration_failed",
        )

        _, index_stdout = _run_step(
            "docs-index",
            [
                "uv", "run", "--offline", "--no-sync", "--frozen",
                "python", "-m", "api_debugger.cli", "docs-index",
                "--manifest", str(CORPUS_MANIFEST_PATH),
            ],
            env=_base_child_env({
                "CORPUS_DATABASE_URL": corpus_url,
                "EMBEDDING_MODEL_PATH": str(emb_root),
                "EMBEDDING_ARTIFACT_MANIFEST": str(embedding_manifest_path),
            }),
            cwd=repo_root,
            stdout_path=None,
            stderr_path=logs_dir / "docs-index.err",
            state=state,
            failure_criterion="corpus_index_failed",
        )
        try:
            index_payload = json.loads(index_stdout)
        except json.JSONDecodeError:
            raise GateError("corpus_index_failed", "docs-index did not emit valid JSON output.") from None
        snapshot_id = index_payload.get("snapshot_id") if isinstance(index_payload, dict) else None
        if index_payload.get("status") != "passed" or not isinstance(snapshot_id, str) or not SHA256_RE.fullmatch(snapshot_id):
            raise GateError("corpus_index_failed", "docs-index failed or omitted a valid 64-hex snapshot_id.")
        state.snapshot_id = snapshot_id
        print(f"Indexed corpus snapshot: {snapshot_id}", flush=True)

        def _register_eval(db: OwnedDatabase) -> None:
            state.eval_db = db

        eval_db = create_owned_database(
            target,
            "matrix",
            owned_dbs=state.owned_dbs,
            pending_dbs=state.pending_dbs,
            on_registered=_register_eval,
        )
        print(f"Created disposable evaluation database: {eval_db.name}", flush=True)
        eval_url = make_conninfo(target.dsn, dbname=eval_db.name)

        _run_step(
            "eval-db-migrate",
            ["uv", "run", "--offline", "--no-sync", "--frozen", "python", "-m", "api_debugger.cli", "db-migrate"],
            env=_base_child_env({"OPERATOR_DATABASE_URL": eval_url}),
            cwd=repo_root,
            stdout_path=None,
            stderr_path=logs_dir / "eval-db-migrate.err",
            state=state,
            failure_criterion="eval_migration_failed",
        )

        print("\n==> Execute deterministic stub evaluation matrix (3 splits)", flush=True)
        split_env = _base_child_env({
            "CORPUS_READ_DATABASE_URL": corpus_url,
            "CORPUS_SNAPSHOT_ID": snapshot_id,
            "EVAL_DATABASE_URL": eval_url,
            "EMBEDDING_MODEL_PATH": str(emb_root),
            "EMBEDDING_ARTIFACT_MANIFEST": str(embedding_manifest_path),
        })
        for split, case_count in SPLIT_SPECS:
            _run_step(
                f"eval-smoke:{split}",
                [
                    "uv", "run", "--offline", "--no-sync", "--frozen",
                    "python", "-m", "api_debugger.cli", "eval-smoke",
                    "--stub", "--split", split, "--max-runs", str(2 * case_count),
                ],
                env=split_env,
                cwd=repo_root,
                stdout_path=artifacts_dir / f"{split}.smoke.json",
                stderr_path=logs_dir / f"{split}.smoke.err",
                state=state,
                failure_criterion="eval_smoke_failed",
            )
            _run_step(
                f"eval-run:{split}",
                [
                    "uv", "run", "--offline", "--no-sync", "--frozen",
                    "python", "-m", "api_debugger.cli", "eval-run",
                    "--stub", "--apply", "--split", split, "--trials", "1",
                    "--max-runs", str(4 * case_count),
                    "--checkpoint", str(artifacts_dir / f"{split}.checkpoint.json"),
                ],
                env=split_env,
                cwd=repo_root,
                stdout_path=artifacts_dir / f"{split}.scored.json",
                stderr_path=logs_dir / f"{split}.scored.err",
                state=state,
                failure_criterion="eval_run_failed",
            )

        print("\n==> Run semantic evaluation gate and render summaries", flush=True)
        summary_json = summaries_dir / "summary.json"
        summary_md = summaries_dir / "summary.md"
        check_rc, check_stdout = _run_step(
            "check-eval-semantic",
            [
                "uv", "run", "--offline", "--no-sync", "--frozen",
                "python", str(CHECK_EVAL_SCRIPT),
                "--artifacts-dir", str(artifacts_dir),
                "--suite", str(SUITE_PATH),
                "--mode", "semantic",
                "--expected-revision", state.git_revision,
                "--expected-snapshot", snapshot_id,
                "--summary-json", str(summary_json),
                "--summary-md", str(summary_md),
            ],
            env=_base_child_env({}),
            cwd=repo_root,
            stdout_path=None,
            stderr_path=logs_dir / "check-eval.err",
            state=state,
            failure_criterion="semantic_check_failed",
            allow_nonzero=True,
        )
        try:
            check_payload = json.loads(check_stdout)
        except json.JSONDecodeError:
            raise GateError("semantic_check_failed", "check_eval.py did not emit valid JSON output.") from None
        if not isinstance(check_payload, dict):
            raise GateError("semantic_check_failed", "check_eval.py output must be a JSON object.")
        raw_failures = check_payload.get("failures")
        if isinstance(raw_failures, list):
            state.checker_failures = [item for item in raw_failures if isinstance(item, dict)]
        if (
            check_rc != 0
            or check_payload.get("status") != "passed"
            or check_payload.get("integrity_status") != "passed"
            or check_payload.get("semantic_status") != "passed"
            or check_payload.get("semantic_correctness_verified") is not True
        ):
            raise GateError("semantic_check_failed", "Semantic evaluation verification failed.")

        reports = check_payload.get("reports")
        if not isinstance(reports, dict) or reports.get("json") != "written" or reports.get("markdown") != "written":
            raise GateError("summary_generation_failed", "Required JSON and Markdown summaries were not written.")
        if not summary_json.is_file() or not summary_md.is_file():
            raise GateError("summary_generation_failed", "Generated summary files are missing.")
        try:
            summary_data = json.loads(summary_json.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            raise GateError("summary_generation_failed", "Could not read generated summary JSON.") from None
        if not isinstance(summary_data, dict) or summary_data.get("status") != "passed":
            raise GateError("summary_generation_failed", "Generated summary JSON did not report passed status.")
        state.summary_data = summary_data

        print("\n==> Enforce documented hybrid retrieval threshold", flush=True)
        enforce_retrieval_threshold(summary_data, recall_target=RECALL_TARGET)

        timings_path = logs_dir / "timings.json"
        timings_path.write_text(
            json.dumps(
                {
                    "git_revision": state.git_revision,
                    "worktree_clean": state.worktree_clean,
                    "corpus_snapshot_id": state.snapshot_id,
                    "steps": [{"step": name, "duration_ms": ms} for name, ms in state.step_timings_ms],
                },
                indent=2, sort_keys=True,
            ) + "\n",
            encoding="utf-8",
        )
        os.chmod(timings_path, 0o600)
        exit_code = 0
    except GateError as error:
        state.failure_criterion = error.criterion
        state.failure_message = error.safe_message
        print(f"ERROR: [{error.criterion}] {error.safe_message}", file=sys.stderr, flush=True)
        exit_code = 1
    except KeyboardInterrupt:
        state.failure_criterion = "interrupted"
        state.failure_message = "Evaluation gate interrupted."
        print("ERROR: [interrupted] Evaluation gate interrupted.", file=sys.stderr, flush=True)
        exit_code = 130
    except Exception:
        state.failure_criterion = "unexpected_eval_gate_error"
        state.failure_message = "Evaluation gate aborted due to an unexpected internal error."
        print("ERROR: [unexpected_eval_gate_error] Evaluation gate aborted.", file=sys.stderr, flush=True)
        exit_code = 1
    finally:
        try:
            if state.owned_dbs or state.pending_dbs:
                print("\n==> Clean up disposable databases", flush=True)
                if state.owned_dbs:
                    state.cleanup_status = cleanup_owned_databases(target, state.owned_dbs)
                    for db_name, status in sorted(state.cleanup_status.items()):
                        print(f"  {db_name}: {status}", flush=True)
                    if any(st not in ("dropped", "already_absent") for st in state.cleanup_status.values()) and exit_code == 0:
                        state.failure_criterion = "cleanup_failed"
                        state.failure_message = "One or more disposable evaluation databases could not be cleanly dropped."
                        print(f"ERROR: [{state.failure_criterion}] {state.failure_message}", file=sys.stderr, flush=True)
                        exit_code = 1
                if state.pending_dbs:
                    for line in format_unresolved_database_diagnostics(
                        state.pending_dbs.values(),
                        admin_dbname=target.admin_dbname if target is not None else state.admin_dbname,
                    ):
                        print(line, file=sys.stderr, flush=True)
                    if exit_code == 0:
                        state.failure_criterion = "database_ownership_unconfirmed"
                        state.failure_message = (
                            "One or more generated disposable databases have unconfirmed ownership and were not dropped."
                        )
                        print(f"ERROR: [{state.failure_criterion}] {state.failure_message}", file=sys.stderr, flush=True)
                        exit_code = 1
        finally:
            signal.signal(signal.SIGTERM, prev_sigterm)

    write_github_step_summary(github_step_summary, state, passed=(exit_code == 0 and not state.pending_dbs))
    if state.run_dir is not None:
        print(f"\nRun artifacts directory: {_safe_rel_display(state.run_dir)}", flush=True)
        if state.summaries_dir is not None:
            print(f"Summary JSON: {_safe_rel_display(state.summaries_dir / 'summary.json')}", flush=True)
            print(f"Summary Markdown: {_safe_rel_display(state.summaries_dir / 'summary.md')}", flush=True)
    if exit_code == 0:
        clean_note = "clean committed revision" if state.worktree_clean else "uncommitted local changes present"
        print(f"\nEvaluation verification completed successfully ({clean_note}).", flush=True)
    return exit_code, state


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="run_eval_gate.py",
        description="Execute the isolated deterministic stub evaluation matrix and semantic quality gate.",
    )
    parser.add_argument(
        "--output-dir", type=Path, default=None,
        help="Optional non-existent or empty directory for isolated run artifacts and summaries.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    dsn = os.environ.get("CHECKPOINT_DATABASE_URL", "")
    model_path = Path(os.environ.get("EMBEDDING_MODEL_PATH") or DEFAULT_EMBEDDING_DIR)
    manifest_path = Path(os.environ.get("EMBEDDING_ARTIFACT_MANIFEST") or DEFAULT_EMBEDDING_MANIFEST)
    output_dir_env = os.environ.get("EVAL_OUTPUT_DIR", "").strip()
    output_dir = args.output_dir if args.output_dir is not None else (Path(output_dir_env) if output_dir_env else None)
    gh_summary_env = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
    gh_summary = Path(gh_summary_env) if gh_summary_env else None
    exit_code, _ = run_eval_gate(
        checkpoint_database_url=dsn,
        embedding_model_path=model_path,
        embedding_manifest_path=manifest_path,
        output_dir=output_dir,
        github_step_summary=gh_summary,
    )
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
