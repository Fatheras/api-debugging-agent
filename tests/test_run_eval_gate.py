"""Offline unit tests for scripts/run_eval_gate.py (Stage 2.3C.2).

Uses synthetic fixtures, temporary directories, and mocked PostgreSQL/subprocess
boundaries. Requires no Docker, PostgreSQL, network access, embedding weights,
cloud credentials, or live model providers.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import signal
import subprocess
import sys
from typing import Any

import psycopg
import pytest

pytestmark = pytest.mark.offline

ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = ROOT / "scripts" / "run_eval_gate.py"
_SPEC = importlib.util.spec_from_file_location("run_eval_gate", SCRIPT_PATH)
assert _SPEC is not None and _SPEC.loader is not None
gate = importlib.util.module_from_spec(_SPEC)
sys.modules["run_eval_gate"] = gate
_SPEC.loader.exec_module(gate)

SYNTH_REV = "a" * 40
SYNTH_SNAP = "b" * 64
SAFE_DSN = "postgresql://checkpoint:CANARY_DB_PW@127.0.0.1:55432/checkpoint_probe"


def _target() -> Any:
    return gate.DatabaseTarget(
        dsn=SAFE_DSN,
        display_target="127.0.0.1:55432/checkpoint_probe",
        admin_dbname="checkpoint_probe",
        system_identifier="1234567890",
        server_version="16.16",
        vector_version="0.8.7",
    )


def _passing_summary(*, hybrid_recall: float = 1.0, meets: bool = True) -> dict[str, Any]:
    return {
        "status": "passed",
        "counts": {
            "unique_cases": 36, "smoke_attempts": 72, "scored_attempts": 144,
            "total_persisted_verified_repairs": 64,
        },
        "human_review_coverage": {"reviewed_attempts": 0, "total_attempts": 144},
        "workflows": {
            wf: {
                "supported_repairs": {"persisted_approved_repairs": {"numerator": 18 if wf != "blind" else 10, "denominator": 18}},
                "no_change": {"expected_outcome_matches": {"numerator": 18 if wf != "blind" else 6, "denominator": 18}},
                "false_resolutions": {"numerator": 0, "denominator": 36},
                "speculative_proposals": {"total_speculative_proposals": 19 if wf == "blind" else 0},
                "resources": {"model_attempts": 124 if wf == "adaptive" else (39 if wf == "fixed" else 0), "mcp_attempts": 0},
            }
            for wf in ("adaptive", "fixed", "deterministic", "blind")
        },
        "retrieval": {
            "configurations": [{
                "answerable_queries": 28,
                "total_queries": 34,
                "methods": {
                    "hybrid": {"recall_at_5": hybrid_recall, "meets_recall_target": meets},
                    "keyword_only": {"recall_at_5": 0.9642857, "meets_recall_target": True},
                },
            }],
        },
    }


def _patch_happy_boundaries(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    recorded_calls: list[tuple[list[str], dict[str, str], Path | None]],
    fail_on_label: str | None = None,
    index_payload: dict[str, Any] | None = None,
    checker_rc: int = 0,
    checker_payload: dict[str, Any] | None = None,
    summary_payload: dict[str, Any] | None = None,
    skip_write_summary: bool = False,
    cleanup_map: dict[str, str] | None = None,
    fail_create_role: str | None = None,
) -> list[Any]:
    created: list[Any] = []
    monkeypatch.setattr(gate, "verify_prerequisites", lambda _dsn: _target())
    monkeypatch.setattr(gate, "verify_embedding_cache", lambda _m, _mf: (tmp_path / "model", "c" * 40, 7))
    monkeypatch.setattr(gate, "_git_metadata", lambda _cwd: (SYNTH_REV, True))

    def fake_create(
        _target_obj: Any,
        role: str,
        *,
        owned_dbs: list[Any] | None = None,
        pending_dbs: dict[str, Any] | None = None,
        on_registered: Any = None,
    ) -> Any:
        if fail_create_role == role:
            raise gate.GateError("database_create_failed", f"Failed to create disposable {role} database.")
        name = gate.allocate_database_name(role, "checkpoint_probe")
        db = gate.OwnedDatabase(name=name, oid=10000 + len(created), role=role)
        created.append(db)
        if owned_dbs is not None:
            owned_dbs.append(db)
        if pending_dbs is not None:
            pending_dbs.pop(name, None)
        if on_registered is not None:
            on_registered(db)
        return db

    monkeypatch.setattr(gate, "create_owned_database", fake_create)
    monkeypatch.setattr(gate, "enable_pgvector", lambda _t, _db: None)

    def fake_cleanup(_t: Any, owned: list[Any]) -> dict[str, str]:
        if cleanup_map is not None:
            return cleanup_map
        return {db.name: "dropped" for db in owned}

    monkeypatch.setattr(gate, "cleanup_owned_databases", fake_cleanup)

    def fake_run(cmd: list[str], cwd: Any, env: dict[str, str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        stdout_f = kwargs.get("stdout")
        recorded_calls.append((list(cmd), dict(env), Path(stdout_f.name) if stdout_f is not None else None))
        label = " ".join(cmd)
        if fail_on_label and fail_on_label in label:
            if stdout_f is None:
                return subprocess.CompletedProcess(cmd, 7, stdout="", stderr="CANARY_DB_PW raw err")
            kwargs["stderr"].write("CANARY_DB_PW raw err")
            return subprocess.CompletedProcess(cmd, 7)
        if "docs-index" in label:
            payload = index_payload if index_payload is not None else {"status": "passed", "snapshot_id": SYNTH_SNAP}
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")
        if "check_eval.py" in label:
            if not skip_write_summary:
                j_idx = cmd.index("--summary-json") + 1
                m_idx = cmd.index("--summary-md") + 1
                Path(cmd[j_idx]).write_text(
                    json.dumps(summary_payload if summary_payload is not None else _passing_summary()),
                    encoding="utf-8",
                )
                Path(cmd[m_idx]).write_text("# Summary\n", encoding="utf-8")
            payload = checker_payload if checker_payload is not None else {
                "status": "passed",
                "integrity_status": "passed",
                "semantic_status": "passed",
                "semantic_correctness_verified": True,
                "reports": {"json": "written", "markdown": "written"},
                "failures": [],
            }
            return subprocess.CompletedProcess(cmd, checker_rc, stdout=json.dumps(payload), stderr="")
        if stdout_f is not None:
            stdout_f.write("{}\n")
            return subprocess.CompletedProcess(cmd, 0)
        return subprocess.CompletedProcess(cmd, 0, stdout='{"status":"passed"}\n', stderr="")

    monkeypatch.setattr(gate.subprocess, "run", fake_run)
    return created


def test_unsafe_database_urls_and_cli_help() -> None:
    parser = gate.build_parser()
    assert "--output-dir" in parser.format_help()
    for bad in (
        "",
        "postgresql://user:CANARY_PW@remote.invalid:5432/db",
        "postgresql://user:CANARY_PW@127.0.0.1:55432/db?hostaddr=10.0.0.1",
        "postgresql://user:CANARY_PW@127.0.0.1:55432/db?service=prod",
        "http://127.0.0.1:55432/db",
        "postgresql://:CANARY_PW@127.0.0.1:55432/db",
        "postgresql://user:CANARY_PW@127.0.0.1:55432/",
    ):
        with pytest.raises(gate.GateError) as exc:
            gate.validate_database_url(bad)
        assert "CANARY_PW" not in exc.value.safe_message


def test_unique_db_allocation_and_reserved_protection() -> None:
    seen = {gate.allocate_database_name("corpus", "checkpoint_probe") for _ in range(10)}
    seen.update(gate.allocate_database_name("matrix", "checkpoint_probe") for _ in range(10))
    assert len(seen) == 20
    for name in seen:
        assert gate.DISPOSABLE_DB_RE.fullmatch(name)
        assert name not in gate.RESERVED_DB_NAMES


def test_cleanup_owned_databases_checks_cluster_and_oid(monkeypatch: pytest.MonkeyPatch) -> None:
    executed: list[str] = []

    class FakeConn:
        def __init__(self, sys_id: str, oid_by_name: dict[str, int]) -> None:
            self.sys_id = sys_id
            self.oid_by_name = oid_by_name

        def __enter__(self) -> "FakeConn":
            return self

        def __exit__(self, *_args: Any) -> None:
            return None

        def execute(self, query: Any, params: Any = None) -> Any:
            text = str(query)
            executed.append(text)
            if "pg_control_system" in text:
                return _Cursor((self.sys_id,))
            if "SELECT oid::bigint" in text:
                oid = self.oid_by_name.get(params[0])
                return _Cursor((oid,) if oid is not None else None)
            if "pg_terminate_backend" in text or "DROP DATABASE" in text:
                return _Cursor(None)
            raise AssertionError(f"Unexpected query: {text}")

    class _Cursor:
        def __init__(self, row: Any) -> None:
            self._row = row

        def fetchone(self) -> Any:
            return self._row

    target = _target()
    owned = [
        gate.OwnedDatabase(name="api_dbg_eval_corpus_0123456789abcdef", oid=101, role="corpus"),
        gate.OwnedDatabase(name="api_dbg_eval_matrix_0123456789abcdef", oid=202, role="matrix"),
        # Preserve the historical evaluation database.
        gate.OwnedDatabase(name="portfolio_eval", oid=303, role="matrix"),
    ]

    # Cluster mismatch skips everything.
    monkeypatch.setattr(gate.psycopg, "connect", lambda *_a, **_k: FakeConn("999999", {}))
    assert gate.cleanup_owned_databases(target, owned) == {
        owned[2].name: "skipped_cluster_mismatch",
        owned[1].name: "skipped_cluster_mismatch",
        owned[0].name: "skipped_cluster_mismatch",
    }
    assert not any("DROP DATABASE" in q for q in executed)

    # Matching cluster drops only exact matching OID and refuses reserved name & OID mismatch.
    executed.clear()
    monkeypatch.setattr(
        gate.psycopg,
        "connect",
        lambda *_a, **_k: FakeConn("1234567890", {owned[0].name: 101, owned[1].name: 999, owned[2].name: 303}),
    )
    res = gate.cleanup_owned_databases(target, owned)
    assert res == {
        "portfolio_eval": "skipped_unsafe_name",
        owned[1].name: "skipped_oid_mismatch",
        owned[0].name: "dropped",
    }
    assert sum("DROP DATABASE" in q for q in executed) == 1


def test_full_happy_path_uses_stub_apply_isolated_env_and_writes_summary(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    calls: list[tuple[list[str], dict[str, str], Path | None]] = []
    created = _patch_happy_boundaries(monkeypatch, tmp_path, recorded_calls=calls)
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "leaked-proj")
    monkeypatch.setenv("AGENT_MODE", "live")
    monkeypatch.setenv("DATABASE_URL", "postgresql://bad:BAD@remote/db")

    out_dir = tmp_path / "run-out"
    gh_summary = tmp_path / "gh-summary.md"
    code, state = gate.run_eval_gate(
        checkpoint_database_url=SAFE_DSN,
        embedding_model_path=tmp_path / "model",
        embedding_manifest_path=tmp_path / "manifest.json",
        output_dir=out_dir,
        github_step_summary=gh_summary,
    )
    assert code == 0
    assert len(created) == 2
    assert created[0].role == "corpus" and created[1].role == "matrix"
    assert state.cleanup_status == {created[0].name: "dropped", created[1].name: "dropped"}

    # Exact stub-only splits and caps, separate smoke and scored files, no --live.
    cmd_strings = [" ".join(cmd) for cmd, _, _ in calls]
    for split, n in (("development", 18), ("validation", 6), ("held-out", 12)):
        assert any(f"eval-smoke --stub --split {split} --max-runs {2 * n}" in s for s in cmd_strings)
        assert any(f"eval-run --stub --apply --split {split} --trials 1 --max-runs {4 * n}" in s for s in cmd_strings)
    assert not any("--live" in s for s in cmd_strings)
    assert any(f"--mode semantic --expected-revision {SYNTH_REV} --expected-snapshot {SYNTH_SNAP}" in s for s in cmd_strings)

    # Child environments exclude inherited cloud/provider/DB vars and separate corpus vs eval DBs.
    for cmd, env, _ in calls:
        assert "GOOGLE_CLOUD_PROJECT" not in env
        assert "AGENT_MODE" not in env
        assert "DATABASE_URL" not in env
        assert env["LANGGRAPH_STRICT_MSGPACK"] == "true"
        assert env["UV_OFFLINE"] == "1"
        if "eval-run" in cmd:
            assert created[0].name in env["CORPUS_READ_DATABASE_URL"]
            assert created[1].name in env["EVAL_DATABASE_URL"]
            assert "OPERATOR_DATABASE_URL" not in env
            assert "CORPUS_DATABASE_URL" not in env

    # Separate directories for artifacts vs summaries; no leaked DB password.
    assert (out_dir / "artifacts" / "development.smoke.json").is_file()
    assert (out_dir / "artifacts" / "held-out.scored.json").is_file()
    assert (out_dir / "summaries" / "summary.json").is_file()
    assert (out_dir / "summaries" / "summary.md").is_file()
    out_text = capsys.readouterr().out
    assert "CANARY_DB_PW" not in out_text
    assert SAFE_DSN not in out_text
    summary_md = gh_summary.read_text(encoding="utf-8")
    assert "PASSED" in summary_md
    assert "CANARY_DB_PW" not in summary_md
    assert "clean committed revision" in summary_md


@pytest.mark.parametrize(
    ("kwargs", "expected_criterion"),
    [
        ({"fail_create_role": "corpus"}, "database_create_failed"),
        ({"fail_on_label": "db-migrate --include-corpus"}, "corpus_migration_failed"),
        ({"fail_on_label": "docs-index"}, "corpus_index_failed"),
        ({"index_payload": {"status": "failed", "snapshot_id": "bad"}}, "corpus_index_failed"),
        ({"fail_on_label": "db-migrate"}, "eval_migration_failed"),
        ({"fail_on_label": "eval-smoke --stub --split development"}, "eval_smoke_failed"),
        ({"fail_on_label": "eval-run --stub --apply --split validation"}, "eval_run_failed"),
        (
            {
                "checker_rc": 1,
                "checker_payload": {
                    "status": "failed", "integrity_status": "passed",
                    "semantic_status": "failed", "semantic_correctness_verified": False,
                    "failures": [{"criterion": "unexpected_sequence", "split": "development", "case_id": "evt-missing-update-fanout", "workflow": "adaptive"}],
                },
            },
            "semantic_check_failed",
        ),
        ({"skip_write_summary": True}, "summary_generation_failed"),
        ({"summary_payload": _passing_summary(hybrid_recall=0.80, meets=False)}, "retrieval_recall_below_target"),
        ({"cleanup_map": {"api_dbg_eval_corpus_0000000000000000": "drop_failed"}}, "cleanup_failed"),
    ],
)
def test_failure_propagation_cleanup_and_failed_step_summary(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    capsys: pytest.CaptureFixture[str], kwargs: dict[str, Any], expected_criterion: str,
) -> None:
    calls: list[tuple[list[str], dict[str, str], Path | None]] = []
    # Match db-migrate without --include-corpus cleanly for eval migration failure test.
    if kwargs.get("fail_on_label") == "db-migrate":
        _patch_happy_boundaries(monkeypatch, tmp_path, recorded_calls=calls)
        orig_run = gate.subprocess.run

        def fail_eval_migrate(cmd: list[str], cwd: Any, env: dict[str, str], **kw: Any) -> Any:
            if "db-migrate" in cmd and "--include-corpus" not in cmd:
                return subprocess.CompletedProcess(cmd, 9, stdout="", stderr="CANARY_DB_PW")
            return orig_run(cmd, cwd=cwd, env=env, **kw)

        monkeypatch.setattr(gate.subprocess, "run", fail_eval_migrate)
    else:
        _patch_happy_boundaries(monkeypatch, tmp_path, recorded_calls=calls, **kwargs)

    gh_summary = tmp_path / "gh-summary.md"
    code, state = gate.run_eval_gate(
        checkpoint_database_url=SAFE_DSN,
        embedding_model_path=tmp_path / "model",
        embedding_manifest_path=tmp_path / "manifest.json",
        output_dir=tmp_path / "out",
        github_step_summary=gh_summary,
    )
    assert code == 1
    assert state.failure_criterion == expected_criterion
    captured = capsys.readouterr()
    assert "CANARY_DB_PW" not in captured.out + captured.err
    assert "completed successfully" not in captured.out
    summary_md = gh_summary.read_text(encoding="utf-8")
    assert "FAILED" in summary_md
    assert "PASSED" not in summary_md
    assert expected_criterion in summary_md
    if expected_criterion == "semantic_check_failed":
        assert "`unexpected_sequence`" in summary_md


def test_output_dir_rejects_non_empty_symlink_and_repo_source_dirs(tmp_path: Path) -> None:
    non_empty = tmp_path / "non-empty"
    non_empty.mkdir()
    (non_empty / "keep.txt").write_text("KEEP", encoding="utf-8")
    with pytest.raises(gate.GateError):
        gate.allocate_run_directories(non_empty)
    assert (non_empty / "keep.txt").read_text(encoding="utf-8") == "KEEP"

    link = tmp_path / "link-out"
    link.symlink_to(tmp_path / "target")
    with pytest.raises(gate.GateError):
        gate.allocate_run_directories(link)

    with pytest.raises(gate.GateError):
        gate.allocate_run_directories(ROOT / "src" / "bad-out")


def test_default_output_dir_uses_evaluations_cache(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    assert gate.DEFAULT_EVALUATIONS_DIR == ROOT / ".cache" / "evaluations"
    target_root = tmp_path / "evaluations"
    monkeypatch.setattr(gate, "DEFAULT_EVALUATIONS_DIR", target_root)
    run_dir, artifacts_dir, summaries_dir, logs_dir = gate.allocate_run_directories(None)
    assert run_dir.parent == target_root
    assert run_dir.name.startswith("eval-gate-")
    assert (run_dir.stat().st_mode & 0o777) == 0o700
    assert (artifacts_dir, summaries_dir, logs_dir) == (
        run_dir / "artifacts", run_dir / "summaries", run_dir / "logs",
    )
    for child in (artifacts_dir, summaries_dir, logs_dir):
        assert child.is_dir()
        assert (child.stat().st_mode & 0o777) == 0o700


class _MockCursor:
    def __init__(self, row: Any) -> None:
        self._row = row

    def fetchone(self) -> Any:
        return self._row


class _MockCreateConn:
    def __init__(
        self,
        *,
        oid_row: Any = (42001,),
        on_create: Any = None,
        on_oid: Any = None,
        on_exit: Any = None,
        executed: list[str] | None = None,
        sys_id: str = "1234567890",
        oid_by_name: dict[str, int] | None = None,
    ) -> None:
        self._oid_row = oid_row
        self._on_create = on_create
        self._on_oid = on_oid
        self._on_exit = on_exit
        self._executed = executed if executed is not None else []
        self._sys_id = sys_id
        self._oid_by_name = oid_by_name if oid_by_name is not None else {}

    def __enter__(self) -> "_MockCreateConn":
        return self

    def __exit__(self, *_args: Any) -> None:
        if self._on_exit is not None:
            self._on_exit()

    def execute(self, query: Any, params: Any = None) -> _MockCursor:
        text = query.as_string() if hasattr(query, "as_string") else str(query)
        self._executed.append(text)
        if "CREATE DATABASE" in text:
            if self._on_create is not None:
                self._on_create(text)
            return _MockCursor(None)
        if "SELECT oid::bigint" in text:
            if self._on_oid is not None:
                self._on_oid(params[0])
            if params is not None and params[0] in self._oid_by_name:
                return _MockCursor((self._oid_by_name[params[0]],))
            return _MockCursor(self._oid_row)
        if "pg_control_system" in text:
            return _MockCursor((self._sys_id,))
        if "pg_terminate_backend" in text or "DROP DATABASE" in text:
            return _MockCursor(None)
        raise AssertionError(f"Unexpected query: {text}")


def test_create_owned_database_registers_before_exit_and_cleans_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executed: list[str] = []
    owned: list[Any] = []
    pending: dict[str, Any] = {}
    registered_inside: list[Any] = []
    snapshot_at_exit: list[tuple[list[Any], dict[str, Any]]] = []
    prev_sigint = signal.getsignal(signal.SIGINT)
    prev_sigterm = signal.getsignal(signal.SIGTERM)
    target = _target()

    oid_map: dict[str, int] = {}

    def on_create(text: str) -> None:
        # Pending identity must already be recorded before CREATE DATABASE finishes.
        assert len(pending) == 1
        assert next(iter(pending.values())).stage == "create_outcome_uncertain"
        assert "CREATE DATABASE" in text

    def on_exit() -> None:
        # Ownership must be registered and pending cleared BEFORE leaving the connection context.
        snapshot_at_exit.append((list(owned), dict(pending)))

    def fake_connect(*_args: Any, **_kwargs: Any) -> _MockCreateConn:
        return _MockCreateConn(
            oid_row=(50123,),
            on_create=on_create,
            on_exit=on_exit,
            executed=executed,
            oid_by_name=oid_map,
        )

    monkeypatch.setattr(gate.psycopg, "connect", fake_connect)
    db = gate.create_owned_database(
        target,
        "corpus",
        owned_dbs=owned,
        pending_dbs=pending,
        on_registered=registered_inside.append,
    )
    assert db == gate.OwnedDatabase(name=db.name, oid=50123, role="corpus")
    assert snapshot_at_exit == [([db], {})]
    assert registered_inside == [db]
    assert pending == {}
    assert signal.getsignal(signal.SIGINT) is prev_sigint
    assert signal.getsignal(signal.SIGTERM) is prev_sigterm

    oid_map[db.name] = db.oid
    executed.clear()
    assert gate.cleanup_owned_databases(target, owned) == {db.name: "dropped"}
    assert sum("DROP DATABASE" in q for q in executed) == 1


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
def test_create_owned_database_defers_signal_until_after_registration(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    sig: signal.Signals,
) -> None:
    prev_sigint = signal.getsignal(signal.SIGINT)
    prev_sigterm = signal.getsignal(signal.SIGTERM)
    target = _target()
    owned: list[Any] = []
    pending: dict[str, Any] = {}
    snapshot_at_exit: list[tuple[list[Any], dict[str, Any]]] = []
    fired = False

    def on_create(_text: str) -> None:
        nonlocal fired
        fired = True
        signal.raise_signal(sig)

    def on_exit() -> None:
        snapshot_at_exit.append((list(owned), dict(pending)))

    monkeypatch.setattr(
        gate.psycopg,
        "connect",
        lambda *_a, **_k: _MockCreateConn(oid_row=(60101,), on_create=on_create, on_exit=on_exit),
    )
    with pytest.raises(KeyboardInterrupt, match=sig.name):
        gate.create_owned_database(target, "corpus", owned_dbs=owned, pending_dbs=pending)

    assert fired
    assert len(owned) == 1 and owned[0].oid == 60101
    assert pending == {}
    assert snapshot_at_exit == [(list(owned), {})]
    assert signal.getsignal(signal.SIGINT) is prev_sigint
    assert signal.getsignal(signal.SIGTERM) is prev_sigterm

    # Also verify run_eval_gate cleans up the registered DB, exits 130, and writes FAILED summary.
    real_create = gate.create_owned_database
    calls: list[tuple[list[str], dict[str, str], Path | None]] = []
    _patch_happy_boundaries(monkeypatch, tmp_path, recorded_calls=calls)
    monkeypatch.setattr(gate, "create_owned_database", real_create)
    executed: list[str] = []
    oid_map: dict[str, int] = {}
    raised_once = False

    def gate_on_create(text: str) -> None:
        nonlocal raised_once
        if not raised_once:
            raised_once = True
            signal.raise_signal(sig)
        _ = text

    def gate_on_oid(name: str) -> None:
        oid_map[name] = 60202

    monkeypatch.setattr(
        gate.psycopg,
        "connect",
        lambda *_a, **_k: _MockCreateConn(
            oid_row=(60202,),
            on_create=gate_on_create,
            on_oid=gate_on_oid,
            executed=executed,
            oid_by_name=oid_map,
        ),
    )
    cleaned: list[list[Any]] = []

    def tracking_cleanup(_t: Any, dbs: list[Any]) -> dict[str, str]:
        cleaned.append(list(dbs))
        return {d.name: "dropped" for d in dbs}

    monkeypatch.setattr(gate, "cleanup_owned_databases", tracking_cleanup)
    gh_summary = tmp_path / "gh-summary.md"
    code, state = gate.run_eval_gate(
        checkpoint_database_url=SAFE_DSN,
        embedding_model_path=tmp_path / "model",
        embedding_manifest_path=tmp_path / "manifest.json",
        output_dir=tmp_path / "out",
        github_step_summary=gh_summary,
    )
    assert code == 130
    assert state.failure_criterion == "interrupted"
    assert len(state.owned_dbs) == 1 and state.owned_dbs[0].oid == 60202
    assert cleaned == [state.owned_dbs]
    assert state.pending_dbs == {}
    summary_md = gh_summary.read_text(encoding="utf-8")
    assert "FAILED" in summary_md and "PASSED" not in summary_md
    assert "CANARY_DB_PW" not in capsys.readouterr().err


def test_direct_interrupt_during_oid_lookup_records_unresolved_without_drop(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    real_create = gate.create_owned_database
    calls: list[tuple[list[str], dict[str, str], Path | None]] = []
    _patch_happy_boundaries(monkeypatch, tmp_path, recorded_calls=calls)
    monkeypatch.setattr(gate, "create_owned_database", real_create)
    cleaned: list[list[Any]] = []

    def tracking_cleanup(_t: Any, dbs: list[Any]) -> dict[str, str]:
        cleaned.append(list(dbs))
        return {d.name: "dropped" for d in dbs}

    monkeypatch.setattr(gate, "cleanup_owned_databases", tracking_cleanup)

    def interrupt_oid(_name: str) -> None:
        raise KeyboardInterrupt("injected before registration")

    monkeypatch.setattr(
        gate.psycopg,
        "connect",
        lambda *_a, **_k: _MockCreateConn(on_oid=interrupt_oid),
    )
    gh_summary = tmp_path / "gh-summary.md"
    code, state = gate.run_eval_gate(
        checkpoint_database_url=SAFE_DSN,
        embedding_model_path=tmp_path / "model",
        embedding_manifest_path=tmp_path / "manifest.json",
        output_dir=tmp_path / "out",
        github_step_summary=gh_summary,
    )
    assert code == 130
    assert state.failure_criterion == "interrupted"
    assert state.owned_dbs == []
    assert cleaned == []
    assert len(state.pending_dbs) == 1
    entry = next(iter(state.pending_dbs.values()))
    assert entry.role == "corpus"
    assert entry.stage == "oid_capture_failed"
    assert entry.cluster_system_identifier == "1234567890"
    err = capsys.readouterr().err
    assert "UNRESOLVED_DB:" in err
    assert entry.name in err
    assert "1234567890" in err
    assert "not dropped automatically" in err
    assert "SELECT system_identifier FROM pg_control_system();" in err
    assert "CANARY_DB_PW" not in err
    summary_md = gh_summary.read_text(encoding="utf-8")
    assert "FAILED" in summary_md and "PASSED" not in summary_md
    assert entry.name in summary_md
    assert "oid_capture_failed" in summary_md


@pytest.mark.parametrize("oid_row", [None, (True,), (0,), ("bad",)])
def test_create_owned_database_oid_validation_failure_keeps_pending(
    monkeypatch: pytest.MonkeyPatch,
    oid_row: Any,
) -> None:
    owned: list[Any] = []
    pending: dict[str, Any] = {}
    monkeypatch.setattr(gate.psycopg, "connect", lambda *_a, **_k: _MockCreateConn(oid_row=oid_row))
    with pytest.raises(gate.GateError) as exc:
        gate.create_owned_database(_target(), "corpus", owned_dbs=owned, pending_dbs=pending)
    assert exc.value.criterion == "database_ownership_unconfirmed"
    assert owned == []
    assert len(pending) == 1
    entry = next(iter(pending.values()))
    assert entry.stage == "oid_capture_failed"
    assert entry.cluster_system_identifier == "1234567890"


def test_create_owned_database_oid_query_exception_redacts_and_keeps_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owned: list[Any] = []
    pending: dict[str, Any] = {}

    def fail_oid(_name: str) -> None:
        raise psycopg.OperationalError("CANARY_DB_PW connection dropped")

    monkeypatch.setattr(gate.psycopg, "connect", lambda *_a, **_k: _MockCreateConn(on_oid=fail_oid))
    with pytest.raises(gate.GateError) as exc:
        gate.create_owned_database(_target(), "corpus", owned_dbs=owned, pending_dbs=pending)
    assert exc.value.criterion == "database_ownership_unconfirmed"
    assert "CANARY_DB_PW" not in exc.value.safe_message
    assert owned == []
    assert len(pending) == 1
    assert next(iter(pending.values())).stage == "oid_capture_failed"


def test_create_owned_database_connection_failures_across_phases(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target = _target()

    # 1. Pre-connect failure: CREATE DATABASE never issued -> no unresolved pending DB.
    owned: list[Any] = []
    pending: dict[str, Any] = {}

    def fail_connect(*_a: Any, **_k: Any) -> Any:
        raise psycopg.OperationalError("CANARY_DB_PW connect refused")

    monkeypatch.setattr(gate.psycopg, "connect", fail_connect)
    with pytest.raises(gate.GateError) as exc:
        gate.create_owned_database(target, "corpus", owned_dbs=owned, pending_dbs=pending)
    assert exc.value.criterion == "database_create_failed"
    assert "CANARY_DB_PW" not in exc.value.safe_message
    assert owned == []
    assert pending == {}

    # 2. Failure during CREATE DATABASE: outcome uncertain -> pending DB recorded, never dropped.
    def fail_create(_text: str) -> None:
        raise psycopg.OperationalError("CANARY_DB_PW socket lost")

    monkeypatch.setattr(gate.psycopg, "connect", lambda *_a, **_k: _MockCreateConn(on_create=fail_create))
    with pytest.raises(gate.GateError) as exc:
        gate.create_owned_database(target, "corpus", owned_dbs=owned, pending_dbs=pending)
    assert exc.value.criterion == "database_create_failed"
    assert "CANARY_DB_PW" not in exc.value.safe_message
    assert owned == []
    assert len(pending) == 1
    assert next(iter(pending.values())).stage == "create_outcome_uncertain"

    # 3. Teardown failure after registration inside connection context: owned DB kept & cleaned up.
    real_create = gate.create_owned_database
    calls: list[tuple[list[str], dict[str, str], Path | None]] = []
    _patch_happy_boundaries(monkeypatch, tmp_path, recorded_calls=calls)
    monkeypatch.setattr(gate, "create_owned_database", real_create)
    cleaned: list[list[Any]] = []

    def tracking_cleanup(_t: Any, dbs: list[Any]) -> dict[str, str]:
        cleaned.append(list(dbs))
        return {d.name: "dropped" for d in dbs}

    monkeypatch.setattr(gate, "cleanup_owned_databases", tracking_cleanup)

    def fail_exit() -> None:
        raise psycopg.OperationalError("CANARY_DB_PW close error")

    monkeypatch.setattr(
        gate.psycopg,
        "connect",
        lambda *_a, **_k: _MockCreateConn(oid_row=(70111,), on_exit=fail_exit),
    )
    gh_summary = tmp_path / "gh-summary.md"
    code, state = gate.run_eval_gate(
        checkpoint_database_url=SAFE_DSN,
        embedding_model_path=tmp_path / "model",
        embedding_manifest_path=tmp_path / "manifest.json",
        output_dir=tmp_path / "out",
        github_step_summary=gh_summary,
    )
    assert code == 1
    assert state.failure_criterion == "database_create_failed"
    assert len(state.owned_dbs) == 1 and state.owned_dbs[0].oid == 70111
    assert state.pending_dbs == {}
    assert cleaned == [state.owned_dbs]
    err = capsys.readouterr().err
    assert "CANARY_DB_PW" not in err
    assert "UNRESOLVED_DB:" not in err
    summary_md = gh_summary.read_text(encoding="utf-8")
    assert "FAILED" in summary_md and "PASSED" not in summary_md


def test_second_database_oid_failure_cleans_first_and_reports_unresolved(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    real_create = gate.create_owned_database
    real_cleanup = gate.cleanup_owned_databases
    calls: list[tuple[list[str], dict[str, str], Path | None]] = []
    _patch_happy_boundaries(monkeypatch, tmp_path, recorded_calls=calls)
    monkeypatch.setattr(gate, "create_owned_database", real_create)
    monkeypatch.setattr(gate, "cleanup_owned_databases", real_cleanup)
    executed: list[str] = []
    oid_map: dict[str, int] = {}
    attempt = 0

    def fake_connect(*_a: Any, **_k: Any) -> _MockCreateConn:
        nonlocal attempt
        attempt += 1
        if attempt == 1:
            def oid_first(name: str) -> None:
                oid_map[name] = 80101

            return _MockCreateConn(oid_row=(80101,), on_oid=oid_first, executed=executed, oid_by_name=oid_map)
        if attempt == 2:
            def fail_second_oid(_name: str) -> None:
                raise psycopg.OperationalError("CANARY_DB_PW second oid failed")

            return _MockCreateConn(on_oid=fail_second_oid, executed=executed)
        # Cleanup connection for corpus DB only.
        return _MockCreateConn(executed=executed, oid_by_name=oid_map)

    monkeypatch.setattr(gate.psycopg, "connect", fake_connect)
    gh_summary = tmp_path / "gh-summary.md"
    code, state = gate.run_eval_gate(
        checkpoint_database_url=SAFE_DSN,
        embedding_model_path=tmp_path / "model",
        embedding_manifest_path=tmp_path / "manifest.json",
        output_dir=tmp_path / "out",
        github_step_summary=gh_summary,
    )
    assert code == 1
    assert state.failure_criterion == "database_ownership_unconfirmed"
    assert state.corpus_db is not None
    assert state.eval_db is None
    assert state.cleanup_status == {state.corpus_db.name: "dropped"}
    assert len(state.pending_dbs) == 1
    unresolved = next(iter(state.pending_dbs.values()))
    assert unresolved.role == "matrix"
    assert unresolved.stage == "oid_capture_failed"
    drops = [q for q in executed if "DROP DATABASE" in q]
    assert len(drops) == 1
    assert state.corpus_db.name in drops[0]
    assert unresolved.name not in drops[0]
    err = capsys.readouterr().err
    assert "CANARY_DB_PW" not in err
    assert unresolved.name in err
    assert state.corpus_db.name not in err
    summary_md = gh_summary.read_text(encoding="utf-8")
    assert "FAILED" in summary_md and "PASSED" not in summary_md
    assert f"`{state.corpus_db.name}`=dropped" in summary_md
    assert f"`{unresolved.name}`" in summary_md
    assert "oid_capture_failed" in summary_md


def test_unconfirmed_ownership_diagnostics_redact_unsafe_identities(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    unsafe_entries = [
        gate.PendingDatabase(
            name="portfolio_eval",
            role="matrix",
            cluster_system_identifier="1234567890",
            stage="oid_capture_failed",
        ),
        gate.PendingDatabase(
            name="checkpoint_probe",
            role="corpus",
            cluster_system_identifier="CANARY_DB_PW; DROP",
            stage="bogus_stage",
        ),
        gate.PendingDatabase(
            name="api_dbg_eval_matrix_0123456789abcdef",
            role="matrix",
            cluster_system_identifier="bad_sys_id",
            stage="create_outcome_uncertain",
        ),
    ]
    lines = gate.format_unresolved_database_diagnostics(unsafe_entries, admin_dbname="checkpoint_probe")
    joined = "\n".join(lines)
    assert "portfolio_eval" not in joined
    assert "checkpoint_probe" not in joined
    assert "CANARY_DB_PW" not in joined
    assert "bogus_stage" not in joined
    assert "DROP DATABASE" not in joined
    assert joined.count("redacted_unsafe_name") == 2
    assert "Manual recovery withheld" in joined

    # Even if every step succeeds, a leftover pending DB forces nonzero exit and FAILED summary.
    calls: list[tuple[list[str], dict[str, str], Path | None]] = []
    _patch_happy_boundaries(monkeypatch, tmp_path, recorded_calls=calls)

    def create_with_stray_pending(
        _t: Any,
        role: str,
        *,
        owned_dbs: list[Any] | None = None,
        pending_dbs: dict[str, Any] | None = None,
        on_registered: Any = None,
    ) -> Any:
        name = gate.allocate_database_name(role, "checkpoint_probe")
        db = gate.OwnedDatabase(name=name, oid=90101 if role == "corpus" else 90102, role=role)
        if owned_dbs is not None:
            owned_dbs.append(db)
        if on_registered is not None:
            on_registered(db)
        if role == "matrix" and pending_dbs is not None:
            stray = gate.allocate_database_name("matrix", "checkpoint_probe")
            pending_dbs[stray] = gate.PendingDatabase(
                name=stray,
                role="matrix",
                cluster_system_identifier="1234567890",
                stage="oid_capture_failed",
            )
        return db

    monkeypatch.setattr(gate, "create_owned_database", create_with_stray_pending)
    gh_summary = tmp_path / "gh-summary.md"
    code, state = gate.run_eval_gate(
        checkpoint_database_url=SAFE_DSN,
        embedding_model_path=tmp_path / "model",
        embedding_manifest_path=tmp_path / "manifest.json",
        output_dir=tmp_path / "out",
        github_step_summary=gh_summary,
    )
    assert code == 1
    assert state.failure_criterion == "database_ownership_unconfirmed"
    summary_md = gh_summary.read_text(encoding="utf-8")
    assert "FAILED" in summary_md and "PASSED" not in summary_md
    assert "Unresolved disposable databases" in summary_md


def test_second_database_deferred_sigterm_cleans_both_databases(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    real_create = gate.create_owned_database
    real_cleanup = gate.cleanup_owned_databases
    calls: list[tuple[list[str], dict[str, str], Path | None]] = []
    _patch_happy_boundaries(monkeypatch, tmp_path, recorded_calls=calls)
    monkeypatch.setattr(gate, "create_owned_database", real_create)
    monkeypatch.setattr(gate, "cleanup_owned_databases", real_cleanup)
    executed: list[str] = []
    oid_map: dict[str, int] = {}
    attempt = 0

    def fake_connect(*_a: Any, **_k: Any) -> _MockCreateConn:
        nonlocal attempt
        attempt += 1
        if attempt == 1:
            return _MockCreateConn(
                oid_row=(81101,),
                on_oid=lambda name: oid_map.__setitem__(name, 81101),
                executed=executed,
                oid_by_name=oid_map,
            )
        if attempt == 2:
            return _MockCreateConn(
                oid_row=(81102,),
                on_create=lambda _text: signal.raise_signal(signal.SIGTERM),
                on_oid=lambda name: oid_map.__setitem__(name, 81102),
                executed=executed,
                oid_by_name=oid_map,
            )
        return _MockCreateConn(executed=executed, oid_by_name=oid_map)

    monkeypatch.setattr(gate.psycopg, "connect", fake_connect)
    gh_summary = tmp_path / "gh-summary.md"
    code, state = gate.run_eval_gate(
        checkpoint_database_url=SAFE_DSN,
        embedding_model_path=tmp_path / "model",
        embedding_manifest_path=tmp_path / "manifest.json",
        output_dir=tmp_path / "out",
        github_step_summary=gh_summary,
    )
    assert code == 130
    assert state.failure_criterion == "interrupted"
    assert state.corpus_db is not None and state.eval_db is not None
    assert state.pending_dbs == {}
    assert state.cleanup_status == {state.corpus_db.name: "dropped", state.eval_db.name: "dropped"}
    summary_md = gh_summary.read_text(encoding="utf-8")
    assert "FAILED" in summary_md and "PASSED" not in summary_md
