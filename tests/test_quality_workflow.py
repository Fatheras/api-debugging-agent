"""Offline tests for scripts/verify.sh and .github/workflows/quality.yml."""

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import textwrap

import pytest
import yaml

pytestmark = pytest.mark.offline

ROOT = Path(__file__).resolve().parents[1]
VERIFY_SCRIPT = ROOT / "scripts" / "verify.sh"
QUALITY_WORKFLOW = ROOT / ".github" / "workflows" / "quality.yml"
DEPLOYMENT_WORKFLOW = ROOT / ".github" / "workflows" / "deployment.yml"
COMPOSE_FILE = ROOT / "compose.yaml"
ZERO_SHA = "0" * 40
TEST_DB_URL = "postgresql://checkpoint:synthetic-local-pass@127.0.0.1:55432/checkpoint_probe"


def _clean_env(bin_dir: Path, **extra: str) -> dict[str, str]:
    # Build from an explicit allowlist so inherited VERIFY_DIFF_* (or cloud)
    # variables cannot leak into subprocesses unless a test passes them.
    env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '/usr/bin:/bin')}",
        "HOME": os.environ.get("HOME", "/tmp"),
        "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Test User",
        "GIT_AUTHOR_EMAIL": "test@example.invalid",
        "GIT_COMMITTER_NAME": "Test User",
        "GIT_COMMITTER_EMAIL": "test@example.invalid",
    }
    env.update(extra)
    return env


def _write_fail_fast_stubs(bin_dir: Path) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    for tool in ("pnpm", "uv", "git"):
        script = bin_dir / tool
        script.write_text(
            textwrap.dedent(
                f"""\
                #!/usr/bin/env bash
                set -euo pipefail
                printf 'unexpected tool invocation: %s %s\\n' "{tool}" "$*" >&2
                exit 99
                """
            ),
            encoding="utf-8",
        )
        script.chmod(script.stat().st_mode | stat.S_IXUSR)


def _write_stub_tools(bin_dir: Path, log_path: Path, fail_match: str = "") -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    for tool in ("pnpm", "uv"):
        script = bin_dir / tool
        script.write_text(
            textwrap.dedent(
                f"""\
                #!/usr/bin/env bash
                set -euo pipefail
                printf '%s|%s|%s\\n' "$PWD" "{tool}" "$*" >> {str(log_path)!r}
                if [[ -n {fail_match!r} && "{tool} $*" == *{fail_match!r}* ]]; then
                  printf 'simulated failure: %s %s\\n' "{tool}" "$*" >&2
                  exit 42
                fi
                """
            ),
            encoding="utf-8",
        )
        script.chmod(script.stat().st_mode | stat.S_IXUSR)


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(repo),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Test User",
        "GIT_AUTHOR_EMAIL": "test@example.invalid",
        "GIT_COMMITTER_NAME": "Test User",
        "GIT_COMMITTER_EMAIL": "test@example.invalid",
    }
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        env=env,
        text=True,
        capture_output=True,
        check=check,
    )


def _init_temp_repo(tmp_path: Path, *, first_file_content: str = "clean\n") -> tuple[Path, Path, Path]:
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    script_copy = repo / "scripts" / "verify.sh"
    shutil.copy2(VERIFY_SCRIPT, script_copy)
    script_copy.chmod(script_copy.stat().st_mode | stat.S_IXUSR)

    bin_dir = tmp_path / "bin"
    log_path = tmp_path / "calls.log"
    _write_stub_tools(bin_dir, log_path)

    _git(repo, "init", "-b", "main")
    (repo / "README.md").write_text(first_file_content, encoding="utf-8")
    _git(repo, "add", "README.md", "scripts/verify.sh")
    _git(repo, "commit", "-m", "initial commit")
    return repo, bin_dir, log_path


def test_verify_script_is_executable_and_reports_usage(tmp_path):
    assert VERIFY_SCRIPT.is_file()
    mode = VERIFY_SCRIPT.stat().st_mode
    assert mode & stat.S_IXUSR

    fail_bin = tmp_path / "fail-bin"
    _write_fail_fast_stubs(fail_bin)
    env = _clean_env(fail_bin)
    for var in ("VERIFY_DIFF_MODE", "VERIFY_DIFF_BASE", "VERIFY_DIFF_HEAD"):
        assert var not in env

    result = subprocess.run(
        [str(VERIFY_SCRIPT), "--help"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0
    assert "Usage: verify.sh" in result.stdout
    assert "offline" in result.stdout
    assert "integration" in result.stdout
    assert "eval" in result.stdout
    assert "browser" in result.stdout
    assert "all" in result.stdout
    assert "E2E_ALLOW_RESET=1" in result.stdout
    assert "pnpm --dir web test:e2e" in result.stdout
    assert "read-only" in result.stdout
    assert "temporary databases and test roles" in result.stdout
    assert "disposable instance" in result.stdout
    assert "--diff-base" in result.stdout
    assert "unexpected tool invocation:" not in result.stderr


@pytest.mark.parametrize(
    "args",
    [
        [],
        ["unknown-mode"],
        ["--unknown-flag", "offline"],
        ["--diff-base"],
        ["--diff-base", "HEAD", "integration"],
        ["--diff-head", "HEAD", "integration"],
        ["--diff-mode", "merge-base", "integration"],
        ["--diff-base", "HEAD", "eval"],
        ["--diff-head", "HEAD", "eval"],
        ["--diff-mode", "merge-base", "eval"],
        ["--diff-base", "HEAD", "browser"],
        ["--diff-head", "HEAD", "browser"],
        ["--diff-mode", "merge-base", "browser"],
        ["--diff-head", "HEAD", "offline"],
        ["--diff-mode", "bogus", "offline"],
        ["--diff-mode", "worktree", "--diff-base", "HEAD", "offline"],
        ["--diff-head", "HEAD", "all"],
        ["--diff-mode", "bogus", "all"],
        ["--diff-mode", "worktree", "--diff-base", "HEAD", "all"],
        ["offline", "extra"],
        ["integration", "extra"],
        ["eval", "extra"],
        ["browser", "extra"],
        ["all", "extra"],
    ],
)
def test_verify_script_rejects_invalid_invocations(tmp_path, args):
    fail_bin = tmp_path / "fail-bin"
    _write_fail_fast_stubs(fail_bin)
    env = _clean_env(fail_bin)
    for var in ("VERIFY_DIFF_MODE", "VERIFY_DIFF_BASE", "VERIFY_DIFF_HEAD"):
        assert var not in env

    result = subprocess.run(
        [str(VERIFY_SCRIPT), *args],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 2
    assert "ERROR:" in result.stderr
    assert "unexpected tool invocation:" not in result.stderr


@pytest.mark.parametrize("ci_mode", ["merge-base", "push"])
def test_verify_script_arg_validation_isolated_from_inherited_ci_env(tmp_path, monkeypatch, ci_mode):
    # Generate revisions in a temporary repo so this test never depends on historical commits.
    repo, stub_bin, _log_path = _init_temp_repo(tmp_path)
    base_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    (repo / "change.txt").write_text("clean\n", encoding="utf-8")
    _git(repo, "add", "change.txt")
    _git(repo, "commit", "-m", "second commit")
    head_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()

    monkeypatch.setenv("VERIFY_DIFF_MODE", ci_mode)
    monkeypatch.setenv("VERIFY_DIFF_BASE", base_sha)
    monkeypatch.setenv("VERIFY_DIFF_HEAD", head_sha)

    fail_bin = tmp_path / "fail-bin"
    _write_fail_fast_stubs(fail_bin)
    env = _clean_env(fail_bin)
    for var in ("VERIFY_DIFF_MODE", "VERIFY_DIFF_BASE", "VERIFY_DIFF_HEAD"):
        assert var not in env

    for args in (
        ["--diff-head", "HEAD", "offline"],
        ["--diff-mode", "worktree", "--diff-base", "HEAD", "offline"],
        ["--diff-base", "HEAD", "integration"],
        ["--diff-base", "HEAD", "eval"],
        ["--diff-base", "HEAD", "browser"],
        ["--diff-head", "HEAD", "all"],
        ["--diff-mode", "worktree", "--diff-base", "HEAD", "all"],
    ):
        result = subprocess.run(
            [str(VERIFY_SCRIPT), *args],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 2, f"mode={ci_mode} args={args} stderr={result.stderr}"
        assert "ERROR:" in result.stderr
        assert "unexpected tool invocation:" not in result.stderr

    # Confirm the explicit clean-env helper also prevents accidental CI range
    # inheritance during ordinary worktree verification.
    worktree_env = _clean_env(stub_bin)
    run = subprocess.run(
        [str(repo / "scripts" / "verify.sh"), "offline"],
        cwd=tmp_path,
        env=worktree_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert run.returncode == 0, run.stderr + run.stdout
    assert "Mode: worktree" in run.stdout


def test_verify_cleans_temp_dir_on_success_and_failure(tmp_path):
    repo, bin_dir, _log_path = _init_temp_repo(tmp_path)
    base_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    (repo / "clean.txt").write_text("clean\n", encoding="utf-8")
    _git(repo, "add", "clean.txt")
    _git(repo, "commit", "-m", "clean committed change")
    clean_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()

    _git(repo, "checkout", "-b", "bad-branch", base_sha)
    (repo / "bad.txt").write_text("trailing   \n", encoding="utf-8")
    _git(repo, "add", "bad.txt")
    _git(repo, "commit", "-m", "bad committed change")
    bad_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()

    _git(repo, "checkout", "main")
    isolated_tmp = tmp_path / "isolated-tmp"
    isolated_tmp.mkdir()
    unrelated_file = isolated_tmp / "unrelated.txt"
    unrelated_file.write_text("keep me\n", encoding="utf-8")
    unrelated_dir = isolated_tmp / "api-debugger-verify.PREEXIST"
    unrelated_dir.mkdir()
    expected_entries = [unrelated_dir.name, unrelated_file.name]

    def run_in_tmp(*args: str, **extra_env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(repo / "scripts" / "verify.sh"), *args],
            cwd=tmp_path,
            env=_clean_env(bin_dir, TMPDIR=str(isolated_tmp), **extra_env),
            capture_output=True,
            text=True,
            check=False,
        )

    # 1. Successful clean working-tree check.
    res_clean_wt = run_in_tmp("offline")
    assert res_clean_wt.returncode == 0, res_clean_wt.stderr + res_clean_wt.stdout
    assert sorted(p.name for p in isolated_tmp.iterdir()) == expected_entries

    # 2. Successful committed-range check.
    res_clean_range = run_in_tmp("--diff-base", base_sha, "--diff-head", clean_sha, "offline")
    assert res_clean_range.returncode == 0, res_clean_range.stderr + res_clean_range.stdout
    assert sorted(p.name for p in isolated_tmp.iterdir()) == expected_entries

    # 3a. Failed working-tree whitespace check.
    (repo / "dirty.txt").write_text("bad  \n", encoding="utf-8")
    res_bad_wt = run_in_tmp("offline")
    assert res_bad_wt.returncode != 0
    assert "trailing whitespace" in res_bad_wt.stderr
    assert sorted(p.name for p in isolated_tmp.iterdir()) == expected_entries
    (repo / "dirty.txt").unlink()

    # 3b. Failed committed-range whitespace check.
    res_bad_range = run_in_tmp("--diff-base", base_sha, "--diff-head", bad_sha, "offline")
    assert res_bad_range.returncode != 0
    assert "trailing whitespace" in res_bad_range.stdout + res_bad_range.stderr
    assert sorted(p.name for p in isolated_tmp.iterdir()) == expected_entries

    # 4. Invalid/unavailable comparison base.
    res_invalid = run_in_tmp("--diff-base", "does-not-exist", "offline")
    assert res_invalid.returncode != 0
    assert "ERROR:" in res_invalid.stderr
    assert sorted(p.name for p in isolated_tmp.iterdir()) == expected_entries

    # Unrelated files and matching-prefix directories stay untouched.
    assert unrelated_file.read_text(encoding="utf-8") == "keep me\n"
    assert unrelated_dir.is_dir()


def test_verify_offline_runs_expected_order_from_another_cwd(tmp_path):
    bin_dir = tmp_path / "bin"
    log_path = tmp_path / "calls.log"
    _write_stub_tools(bin_dir, log_path)
    other_cwd = tmp_path / "elsewhere"
    other_cwd.mkdir()

    result = subprocess.run(
        [str(VERIFY_SCRIPT), "offline"],
        cwd=other_cwd,
        env=_clean_env(bin_dir),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr + result.stdout

    calls = log_path.read_text(encoding="utf-8").splitlines()
    expected_root = str(ROOT.resolve())
    assert calls == [
        f"{expected_root}|pnpm|--dir web build",
        f"{expected_root}|uv|run --offline --no-sync --frozen python -m api_debugger.cli preflight --component lab --mode deterministic",
        f"{expected_root}|uv|run --offline --no-sync --frozen python -m api_debugger.cli eval-validate",
        f"{expected_root}|uv|run --offline --no-sync --frozen pytest -q -ra --tb=short -m offline",
        f"{expected_root}|uv|run --offline --no-sync --frozen pyright --project pyrightconfig.json",
        f"{expected_root}|uv|run --offline --no-sync --frozen pyright src/api_debugger/config.py src/api_debugger/investigation_trial.py tests/integration/test_reference_repairs.py",
    ]


@pytest.mark.parametrize(
    "fail_match",
    [
        "pnpm --dir web build",
        "preflight --component lab --mode deterministic",
        "eval-validate",
        "pytest -q -ra --tb=short -m offline",
        "pyright --project pyrightconfig.json",
        "pyright src/api_debugger/config.py",
    ],
)
def test_verify_offline_propagates_step_failures(tmp_path, fail_match):
    bin_dir = tmp_path / "bin"
    log_path = tmp_path / "calls.log"
    _write_stub_tools(bin_dir, log_path, fail_match=fail_match)

    result = subprocess.run(
        [str(VERIFY_SCRIPT), "offline"],
        cwd=tmp_path,
        env=_clean_env(bin_dir),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 42
    assert "simulated failure:" in result.stderr
    assert "Offline verification completed successfully." not in result.stdout


def test_verify_git_whitespace_worktree_and_clean_tree_notice(tmp_path):
    repo, bin_dir, _log_path = _init_temp_repo(tmp_path)
    before_head = _git(repo, "rev-parse", "HEAD").stdout.strip()

    clean_run = subprocess.run(
        [str(repo / "scripts" / "verify.sh"), "offline"],
        cwd=tmp_path,
        env=_clean_env(bin_dir),
        capture_output=True,
        text=True,
        check=False,
    )
    assert clean_run.returncode == 0, clean_run.stderr + clean_run.stdout
    assert "no unstaged, staged, or untracked changes to inspect" in clean_run.stdout
    assert "--diff-base" in clean_run.stdout

    # Unstaged whitespace error fails.
    (repo / "README.md").write_text("trailing   \n", encoding="utf-8")
    unstaged_run = subprocess.run(
        [str(repo / "scripts" / "verify.sh"), "offline"],
        cwd=tmp_path,
        env=_clean_env(bin_dir),
        capture_output=True,
        text=True,
        check=False,
    )
    assert unstaged_run.returncode != 0
    assert "trailing whitespace" in unstaged_run.stdout + unstaged_run.stderr

    # Staged whitespace error fails.
    _git(repo, "add", "README.md")
    staged_run = subprocess.run(
        [str(repo / "scripts" / "verify.sh"), "offline"],
        cwd=tmp_path,
        env=_clean_env(bin_dir),
        capture_output=True,
        text=True,
        check=False,
    )
    assert staged_run.returncode != 0
    assert "trailing whitespace" in staged_run.stdout + staged_run.stderr

    # Reset fixture working tree cleanly, then test untracked text (bad),
    # untracked binary (ok), and untracked symlink (skipped).
    _git(repo, "reset", "--hard", "HEAD")
    (repo / "space name.txt").write_text("bad untracked  \n", encoding="utf-8")
    (repo / "binary.dat").write_bytes(b"\x00\x01  \n")
    (repo / "link.txt").symlink_to("README.md")
    untracked_run = subprocess.run(
        [str(repo / "scripts" / "verify.sh"), "offline"],
        cwd=tmp_path,
        env=_clean_env(bin_dir),
        capture_output=True,
        text=True,
        check=False,
    )
    assert untracked_run.returncode != 0
    assert "space name.txt" in untracked_run.stderr
    assert "trailing whitespace" in untracked_run.stderr

    # Read-only guarantee: HEAD unchanged and untracked files were not staged.
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == before_head
    assert _git(repo, "diff", "--cached", "--name-only").stdout.strip() == ""

    # Removing only the bad untracked file allows clean binary + symlink to pass.
    (repo / "space name.txt").unlink()
    ok_untracked = subprocess.run(
        [str(repo / "scripts" / "verify.sh"), "offline"],
        cwd=tmp_path,
        env=_clean_env(bin_dir),
        capture_output=True,
        text=True,
        check=False,
    )
    assert ok_untracked.returncode == 0, ok_untracked.stderr + ok_untracked.stdout
    assert "untracked: 2" in ok_untracked.stdout
    assert "Skipping symlink" in ok_untracked.stdout


def test_verify_git_whitespace_committed_ranges_and_merge_base(tmp_path):
    repo, bin_dir, _log_path = _init_temp_repo(tmp_path)
    base_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()

    # Branch with a committed whitespace defect.
    _git(repo, "checkout", "-b", "feature")
    (repo / "bad.txt").write_text("line with space  \n", encoding="utf-8")
    _git(repo, "add", "bad.txt")
    _git(repo, "commit", "-m", "add bad whitespace")
    feature_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()

    # Advance main with unrelated commit containing bad whitespace so merge-base
    # checks only the feature changes when feature is clean.
    _git(repo, "checkout", "main")
    (repo / "main_only.txt").write_text("main bad  \n", encoding="utf-8")
    _git(repo, "add", "main_only.txt")
    _git(repo, "commit", "-m", "advance main")
    main_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()

    # Feature commit fails in both range and merge-base modes.
    bad_range = subprocess.run(
        [str(repo / "scripts" / "verify.sh"), "--diff-base", base_sha, "--diff-head", feature_sha, "offline"],
        cwd=tmp_path,
        env=_clean_env(bin_dir),
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad_range.returncode != 0
    assert "trailing whitespace" in bad_range.stdout + bad_range.stderr

    bad_pr = subprocess.run(
        [str(repo / "scripts" / "verify.sh"), "offline"],
        cwd=tmp_path,
        env=_clean_env(
            bin_dir,
            VERIFY_DIFF_MODE="merge-base",
            VERIFY_DIFF_BASE=main_sha,
            VERIFY_DIFF_HEAD=feature_sha,
        ),
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad_pr.returncode != 0
    assert "bad.txt" in bad_pr.stdout + bad_pr.stderr
    assert "main_only.txt" not in bad_pr.stdout + bad_pr.stderr

    # A clean branch off base_sha passes merge-base even though main_sha has whitespace errors.
    _git(repo, "checkout", "-b", "clean-pr", base_sha)
    (repo / "good.txt").write_text("clean line\n", encoding="utf-8")
    _git(repo, "add", "good.txt")
    _git(repo, "commit", "-m", "clean change")
    clean_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()

    clean_pr = subprocess.run(
        [str(repo / "scripts" / "verify.sh"), "offline"],
        cwd=tmp_path,
        env=_clean_env(
            bin_dir,
            VERIFY_DIFF_MODE="merge-base",
            VERIFY_DIFF_BASE=main_sha,
            VERIFY_DIFF_HEAD=clean_sha,
        ),
        capture_output=True,
        text=True,
        check=False,
    )
    assert clean_pr.returncode == 0, clean_pr.stderr + clean_pr.stdout
    assert "Mode: merge-base" in clean_pr.stdout
    assert "Changed files in range: 1" in clean_pr.stdout

    # Invalid / missing / empty / all-zero bases fail explicitly.
    for extra_env in (
        {"VERIFY_DIFF_BASE": ""},
        {"VERIFY_DIFF_BASE": "does-not-exist"},
        {"VERIFY_DIFF_BASE": "HEAD^{tree}"},
        {"VERIFY_DIFF_BASE": "-invalid"},
        {"VERIFY_DIFF_BASE": ZERO_SHA},
        {"VERIFY_DIFF_MODE": "merge-base"},
        {"VERIFY_DIFF_MODE": "push", "VERIFY_DIFF_BASE": ZERO_SHA, "VERIFY_DIFF_HEAD": main_sha},
        {"VERIFY_DIFF_MODE": "push", "VERIFY_DIFF_BASE": base_sha, "VERIFY_DIFF_HEAD": ZERO_SHA},
    ):
        bad = subprocess.run(
            [str(repo / "scripts" / "verify.sh"), "offline"],
            cwd=tmp_path,
            env=_clean_env(bin_dir, **extra_env),
            capture_output=True,
            text=True,
            check=False,
        )
        assert bad.returncode != 0, f"expected failure for {extra_env}"
        assert "ERROR:" in bad.stderr


def test_verify_push_initial_root_commit_checks_empty_tree(tmp_path):
    clean_repo, bin_dir, _ = _init_temp_repo(tmp_path / "clean", first_file_content="ok\n")
    clean_root = _git(clean_repo, "rev-parse", "HEAD").stdout.strip()
    ok = subprocess.run(
        [str(clean_repo / "scripts" / "verify.sh"), "offline"],
        cwd=tmp_path,
        env=_clean_env(bin_dir, VERIFY_DIFF_MODE="push", VERIFY_DIFF_BASE=ZERO_SHA, VERIFY_DIFF_HEAD=clean_root),
        capture_output=True,
        text=True,
        check=False,
    )
    assert ok.returncode == 0, ok.stderr + ok.stdout
    assert "initial root commit" in ok.stdout

    bad_repo, bad_bin, _ = _init_temp_repo(tmp_path / "bad", first_file_content="bad  \n")
    bad_root = _git(bad_repo, "rev-parse", "HEAD").stdout.strip()
    fail = subprocess.run(
        [str(bad_repo / "scripts" / "verify.sh"), "offline"],
        cwd=tmp_path,
        env=_clean_env(bad_bin, VERIFY_DIFF_MODE="push", VERIFY_DIFF_BASE=ZERO_SHA, VERIFY_DIFF_HEAD=bad_root),
        capture_output=True,
        text=True,
        check=False,
    )
    assert fail.returncode != 0
    assert "trailing whitespace" in fail.stdout + fail.stderr


def test_verify_integration_requires_explicit_env_settings(tmp_path):
    fail_bin = tmp_path / "fail-bin"
    _write_fail_fast_stubs(fail_bin)

    for extra_env in (
        {},
        {"CHECKPOINT_DATABASE_URL": ""},
        {"CHECKPOINT_DATABASE_URL": TEST_DB_URL, "EMBEDDING_MODEL_PATH": ""},
        {"CHECKPOINT_DATABASE_URL": TEST_DB_URL, "EMBEDDING_ARTIFACT_MANIFEST": ""},
    ):
        result = subprocess.run(
            [str(VERIFY_SCRIPT), "integration"],
            cwd=tmp_path,
            env=_clean_env(fail_bin, **extra_env),
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 1, f"extra_env={extra_env} out={result.stdout} err={result.stderr}"
        assert "ERROR:" in result.stderr
        assert "synthetic-local-pass" not in result.stdout + result.stderr
        assert "unexpected tool invocation:" not in result.stderr


def test_verify_integration_runs_expected_order_and_isolates_env(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_path = tmp_path / "calls.log"
    env_dump_path = tmp_path / "pytest-env.json"

    pnpm_stub = bin_dir / "pnpm"
    pnpm_stub.write_text(
        textwrap.dedent(
            f"""\
            #!/usr/bin/env bash
            set -euo pipefail
            printf '%s|pnpm|%s\\n' "$PWD" "$*" >> {str(log_path)!r}
            """
        ),
        encoding="utf-8",
    )
    pnpm_stub.chmod(pnpm_stub.stat().st_mode | stat.S_IXUSR)

    uv_stub = bin_dir / "uv"
    uv_stub.write_text(
        textwrap.dedent(
            f"""\
            #!/usr/bin/env bash
            set -euo pipefail
            if [[ "$*" == *"# check_integration_database"* ]]; then
              printf '%s|uv|check_integration_database\\n' "$PWD" >> {str(log_path)!r}
              exit 0
            fi
            if [[ "$*" == *"# check_embedding_cache"* ]]; then
              printf '%s|uv|check_embedding_cache\\n' "$PWD" >> {str(log_path)!r}
              exit 0
            fi
            printf '%s|uv|%s\\n' "$PWD" "$*" >> {str(log_path)!r}
            if [[ "$*" == *"pytest -q -ra --tb=short -m integration"* ]]; then
              {sys.executable!r} -c 'import json, os, sys; open(sys.argv[1], "w").write(json.dumps(dict(os.environ)))' {str(env_dump_path)!r}
            fi
            """
        ),
        encoding="utf-8",
    )
    uv_stub.chmod(uv_stub.stat().st_mode | stat.S_IXUSR)

    other_cwd = tmp_path / "elsewhere"
    other_cwd.mkdir()
    isolated_tmp = tmp_path / "isolated-tmp"
    isolated_tmp.mkdir()
    unrelated_file = isolated_tmp / "keep.txt"
    unrelated_file.write_text("preserve\n", encoding="utf-8")

    # Relative caller paths should resolve against other_cwd, not repo root.
    rel_model = other_cwd / "model"
    rel_manifest = other_cwd / "manifest.json"
    result = subprocess.run(
        [str(VERIFY_SCRIPT), "integration"],
        cwd=other_cwd,
        env=_clean_env(
            bin_dir,
            TMPDIR=str(isolated_tmp),
            CHECKPOINT_DATABASE_URL=TEST_DB_URL,
            EMBEDDING_MODEL_PATH="model",
            EMBEDDING_ARTIFACT_MANIFEST="manifest.json",
            DATABASE_URL="postgresql://evil:pass@remote.invalid/prod",
            OPERATOR_DATABASE_URL="postgresql://evil:pass@remote.invalid/prod",
            CORPUS_DATABASE_URL="postgresql://evil:pass@remote.invalid/prod",
            CORPUS_READ_DATABASE_URL="postgresql://evil:pass@remote.invalid/prod",
            EVAL_DATABASE_URL="postgresql://evil:pass@remote.invalid/prod",
            PGHOST="remote.invalid",
            PGPASSWORD="leaked-pg-password",
            GOOGLE_CLOUD_PROJECT="leaked-project",
            AGENT_MODE="live",
            VERIFY_DIFF_MODE="merge-base",
            VERIFY_DIFF_BASE="deadbeef",
            database_url="postgresql://lowercase:pass@remote.invalid/prod",
        ),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr + result.stdout
    assert "Integration verification completed successfully." in result.stdout
    assert "synthetic-local-pass" not in result.stdout + result.stderr

    expected_root = str(ROOT.resolve())
    assert log_path.read_text(encoding="utf-8").splitlines() == [
        f"{expected_root}|uv|check_integration_database",
        f"{expected_root}|uv|check_embedding_cache",
        f"{expected_root}|pnpm|--dir web build",
        f"{expected_root}|uv|run --offline --no-sync --frozen pytest -q -ra --tb=short -m integration",
    ]

    pytest_env = json.loads(env_dump_path.read_text(encoding="utf-8"))
    assert pytest_env["CHECKPOINT_DATABASE_URL"] == TEST_DB_URL
    assert pytest_env["EMBEDDING_MODEL_PATH"] == str(rel_model)
    assert pytest_env["EMBEDDING_ARTIFACT_MANIFEST"] == str(rel_manifest)
    assert pytest_env["HF_HUB_OFFLINE"] == "1"
    assert pytest_env["HF_HUB_DISABLE_TELEMETRY"] == "1"
    assert pytest_env["UV_OFFLINE"] == "1"
    for leaked in (
        "DATABASE_URL",
        "database_url",
        "OPERATOR_DATABASE_URL",
        "CORPUS_DATABASE_URL",
        "CORPUS_READ_DATABASE_URL",
        "EVAL_DATABASE_URL",
        "PGHOST",
        "PGPASSWORD",
        "GOOGLE_CLOUD_PROJECT",
        "AGENT_MODE",
        "VERIFY_DIFF_MODE",
        "VERIFY_DIFF_BASE",
    ):
        assert leaked not in pytest_env
    assert [p.name for p in isolated_tmp.iterdir()] == ["keep.txt"]


@pytest.mark.parametrize(
    "fail_step",
    [
        "check_integration_database",
        "check_embedding_cache",
        "pnpm --dir web build",
        "pytest -q -ra --tb=short -m integration",
    ],
)
def test_verify_integration_propagates_step_failures(tmp_path, fail_step):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_path = tmp_path / "calls.log"
    isolated_tmp = tmp_path / "isolated-tmp"
    isolated_tmp.mkdir()
    (isolated_tmp / "keep.txt").write_text("preserve\n", encoding="utf-8")

    pnpm_stub = bin_dir / "pnpm"
    pnpm_stub.write_text(
        textwrap.dedent(
            f"""\
            #!/usr/bin/env bash
            set -euo pipefail
            printf 'pnpm %s\\n' "$*" >> {str(log_path)!r}
            if [[ "pnpm $*" == *{fail_step!r}* ]]; then
              printf 'simulated failure: pnpm\\n' >&2
              exit 42
            fi
            """
        ),
        encoding="utf-8",
    )
    pnpm_stub.chmod(pnpm_stub.stat().st_mode | stat.S_IXUSR)

    uv_stub = bin_dir / "uv"
    uv_stub.write_text(
        textwrap.dedent(
            f"""\
            #!/usr/bin/env bash
            set -euo pipefail
            step="$*"
            if [[ "$*" == *"# check_integration_database"* ]]; then
              step="check_integration_database"
            elif [[ "$*" == *"# check_embedding_cache"* ]]; then
              step="check_embedding_cache"
            fi
            printf 'uv %s\\n' "$step" >> {str(log_path)!r}
            if [[ "$step" == *{fail_step!r}* ]]; then
              printf 'simulated failure: %s\\n' "$step" >&2
              exit 42
            fi
            """
        ),
        encoding="utf-8",
    )
    uv_stub.chmod(uv_stub.stat().st_mode | stat.S_IXUSR)

    result = subprocess.run(
        [str(VERIFY_SCRIPT), "integration"],
        cwd=tmp_path,
        env=_clean_env(bin_dir, TMPDIR=str(isolated_tmp), CHECKPOINT_DATABASE_URL=TEST_DB_URL),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 42
    assert "simulated failure:" in result.stderr
    assert "Integration verification completed successfully." not in result.stdout
    calls = log_path.read_text(encoding="utf-8").splitlines()
    if fail_step == "check_integration_database":
        assert calls == ["uv check_integration_database"]
    elif fail_step == "check_embedding_cache":
        assert calls == ["uv check_integration_database", "uv check_embedding_cache"]
    assert [p.name for p in isolated_tmp.iterdir()] == ["keep.txt"]


@pytest.mark.parametrize("mode", ["offline", "integration"])
def test_verify_strips_inherited_pytest_env_overrides(tmp_path, mode):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_path = tmp_path / "calls.log"
    env_dump_path = tmp_path / "pytest-env.json"

    pnpm_stub = bin_dir / "pnpm"
    pnpm_stub.write_text(
        textwrap.dedent(
            f"""\
            #!/usr/bin/env bash
            set -euo pipefail
            printf 'pnpm %s\\n' "$*" >> {str(log_path)!r}
            """
        ),
        encoding="utf-8",
    )
    pnpm_stub.chmod(pnpm_stub.stat().st_mode | stat.S_IXUSR)

    uv_stub = bin_dir / "uv"
    uv_stub.write_text(
        textwrap.dedent(
            f"""\
            #!/usr/bin/env bash
            set -euo pipefail
            if [[ "$*" == *"# check_integration_database"* || "$*" == *"# check_embedding_cache"* ]]; then
              exit 0
            fi
            printf 'uv %s\\n' "$*" >> {str(log_path)!r}
            if [[ "$*" == *"pytest -q -ra --tb=short -m {mode}"* ]]; then
              {sys.executable!r} -c 'import json, os, sys; open(sys.argv[1], "w").write(json.dumps(dict(os.environ)))' {str(env_dump_path)!r}
            fi
            """
        ),
        encoding="utf-8",
    )
    uv_stub.chmod(uv_stub.stat().st_mode | stat.S_IXUSR)

    extra = {
        "PYTEST_ADDOPTS": "--collect-only -k test_structured_output_single_request",
        "pytest_addopts": "--collect-only",
        "PYTEST_PLUGINS": "synthetic_injected_plugin",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
    }
    if mode == "integration":
        extra["CHECKPOINT_DATABASE_URL"] = TEST_DB_URL

    result = subprocess.run(
        [str(VERIFY_SCRIPT), mode],
        cwd=tmp_path,
        env=_clean_env(bin_dir, **extra),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr + result.stdout
    calls = log_path.read_text(encoding="utf-8").splitlines()
    assert f"uv run --offline --no-sync --frozen pytest -q -ra --tb=short -m {mode}" in calls

    pytest_env = json.loads(env_dump_path.read_text(encoding="utf-8"))
    for blocked in (
        "PYTEST_ADDOPTS",
        "pytest_addopts",
        "PYTEST_PLUGINS",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD",
    ):
        assert blocked not in pytest_env


def _write_real_precheck_uv_shim(
    bin_dir: Path,
    mock_site: Path,
    connect_log: Path,
    *,
    stub_db_ok: bool,
) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    mock_site.mkdir(parents=True, exist_ok=True)
    (mock_site / "sitecustomize.py").write_text(
        textwrap.dedent(
            f"""\
            import socket
            from pathlib import Path
            import psycopg

            CONNECT_LOG = Path({str(connect_log)!r})

            def _forbidden(*args, **kwargs):
                raise AssertionError("offline test attempted networking")

            socket.socket = _forbidden
            socket.create_connection = _forbidden
            socket.getaddrinfo = _forbidden

            def _mock_connect(conninfo, *args, **kwargs):
                with CONNECT_LOG.open("a", encoding="utf-8") as handle:
                    handle.write("connect\\n")
                raise psycopg.OperationalError("connection failed: CANARY_SECRET in driver error")

            psycopg.connect = _mock_connect
            """
        ),
        encoding="utf-8",
    )

    pnpm_stub = bin_dir / "pnpm"
    pnpm_stub.write_text(
        textwrap.dedent(
            """\
            #!/usr/bin/env bash
            set -euo pipefail
            printf 'unexpected pnpm invocation\\n' >&2
            exit 98
            """
        ),
        encoding="utf-8",
    )
    pnpm_stub.chmod(pnpm_stub.stat().st_mode | stat.S_IXUSR)

    uv_stub = bin_dir / "uv"
    db_branch = (
        'if [[ "$*" == *"# check_integration_database"* ]]; then exit 0; fi\n'
        if stub_db_ok
        else ""
    )
    uv_stub.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        + db_branch
        + 'if [[ "$1" == "run" && "$*" == *" python -c "* ]]; then\n'
        '  shift 5\n'
        f'  exec env PYTHONPATH={str(mock_site)!r}"${{PYTHONPATH:+:$PYTHONPATH}}" {sys.executable!r} "$@"\n'
        "fi\n"
        'printf "unexpected uv invocation: %s\\n" "$*" >&2\n'
        "exit 99\n",
        encoding="utf-8",
    )
    uv_stub.chmod(uv_stub.stat().st_mode | stat.S_IXUSR)


def test_verify_integration_rejects_unsafe_and_unavailable_databases(tmp_path):
    bin_dir = tmp_path / "bin"
    mock_site = tmp_path / "mock-site"
    connect_log = tmp_path / "connect-calls.log"
    _write_real_precheck_uv_shim(bin_dir, mock_site, connect_log, stub_db_ok=False)

    # All invalid/non-loopback/override URLs must fail validation before psycopg.connect.
    invalid_urls = [
        "postgresql://user:CANARY_SECRET@db.example.invalid:5432/checkpoint_probe",
        "postgresql://user:CANARY_SECRET@127.0.0.1:55432/checkpoint_probe?hostaddr=10.0.0.1",
        "postgresql://user:CANARY_SECRET@127.0.0.1:55432/checkpoint_probe?service=prod",
        "postgresql://:CANARY_SECRET@127.0.0.1:55432/checkpoint_probe",
        "postgresql://user:CANARY_SECRET@127.0.0.1:55432/",
        "http://127.0.0.1:55432/checkpoint_probe",
    ]
    for bad_url in invalid_urls:
        result = subprocess.run(
            [str(VERIFY_SCRIPT), "integration"],
            cwd=tmp_path,
            env=_clean_env(bin_dir, CHECKPOINT_DATABASE_URL=bad_url),
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 1, f"url={bad_url} out={result.stdout} err={result.stderr}"
        assert "ERROR:" in result.stderr
        assert "CANARY_SECRET" not in result.stdout + result.stderr
        assert not connect_log.exists(), f"psycopg.connect called for invalid URL: {bad_url}"
        assert "unexpected pnpm invocation" not in result.stderr
        assert "unexpected uv invocation" not in result.stderr
        assert "offline test attempted networking" not in result.stderr

    # A valid loopback URL reaches mocked psycopg.connect and sanitizes OperationalError.
    valid_url = "postgresql://checkpoint:CANARY_SECRET@127.0.0.1:55432/checkpoint_probe"
    unavailable = subprocess.run(
        [str(VERIFY_SCRIPT), "integration"],
        cwd=tmp_path,
        env=_clean_env(bin_dir, CHECKPOINT_DATABASE_URL=valid_url),
        capture_output=True,
        text=True,
        check=False,
    )
    assert unavailable.returncode == 1, unavailable.stdout + unavailable.stderr
    assert "Could not connect to CHECKPOINT_DATABASE_URL" in unavailable.stderr
    assert "CANARY_SECRET" not in unavailable.stdout + unavailable.stderr
    assert connect_log.read_text(encoding="utf-8").splitlines() == ["connect"]
    assert "unexpected pnpm invocation" not in unavailable.stderr
    assert "unexpected uv invocation" not in unavailable.stderr
    assert "offline test attempted networking" not in unavailable.stderr


def test_verify_integration_rejects_missing_and_corrupt_embedding_cache(tmp_path):
    bin_dir = tmp_path / "bin"
    mock_site = tmp_path / "mock-site"
    connect_log = tmp_path / "connect-calls.log"
    _write_real_precheck_uv_shim(bin_dir, mock_site, connect_log, stub_db_ok=True)

    payload = b"synthetic-model-weights"
    model_dir = tmp_path / "model"
    model_dir.mkdir()
    manifest_path = tmp_path / "embedding-manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "model": "synthetic/model",
                "repository": "synthetic/repo",
                "revision": "a" * 40,
                "files": {"weights.bin": hashlib.sha256(payload).hexdigest()},
            }
        ),
        encoding="utf-8",
    )

    # 1. Missing file fails before web build and pytest.
    missing = subprocess.run(
        [str(VERIFY_SCRIPT), "integration"],
        cwd=tmp_path,
        env=_clean_env(
            bin_dir,
            CHECKPOINT_DATABASE_URL=TEST_DB_URL,
            EMBEDDING_MODEL_PATH=str(model_dir),
            EMBEDDING_ARTIFACT_MANIFEST=str(manifest_path),
        ),
        capture_output=True,
        text=True,
        check=False,
    )
    assert missing.returncode == 1
    assert "Embedding cache verification failed" in missing.stderr
    assert "unexpected pnpm invocation" not in missing.stderr
    assert "unexpected uv invocation" not in missing.stderr

    # 2. Corrupted file fails before web build and pytest.
    (model_dir / "weights.bin").write_bytes(b"corrupted-model-weights")
    corrupt = subprocess.run(
        [str(VERIFY_SCRIPT), "integration"],
        cwd=tmp_path,
        env=_clean_env(
            bin_dir,
            CHECKPOINT_DATABASE_URL=TEST_DB_URL,
            EMBEDDING_MODEL_PATH=str(model_dir),
            EMBEDDING_ARTIFACT_MANIFEST=str(manifest_path),
        ),
        capture_output=True,
        text=True,
        check=False,
    )
    assert corrupt.returncode == 1
    assert "Embedding cache verification failed" in corrupt.stderr
    assert "unexpected pnpm invocation" not in corrupt.stderr
    assert "unexpected uv invocation" not in corrupt.stderr

    # 3. Matching synthetic file passes integrity check and advances to web build stub.
    (model_dir / "weights.bin").write_bytes(payload)
    valid = subprocess.run(
        [str(VERIFY_SCRIPT), "integration"],
        cwd=tmp_path,
        env=_clean_env(
            bin_dir,
            CHECKPOINT_DATABASE_URL=TEST_DB_URL,
            EMBEDDING_MODEL_PATH=str(model_dir),
            EMBEDDING_ARTIFACT_MANIFEST=str(manifest_path),
        ),
        capture_output=True,
        text=True,
        check=False,
    )
    assert valid.returncode == 98
    assert "Embedding cache ready:" in valid.stdout
    assert "unexpected pnpm invocation" in valid.stderr


def test_quality_workflow_uses_pinned_actions_min_permissions_and_shared_script():
    quality_text = QUALITY_WORKFLOW.read_text(encoding="utf-8")
    deployment_text = DEPLOYMENT_WORKFLOW.read_text(encoding="utf-8")
    deployment_workflow = yaml.safe_load(deployment_text)
    compose_data = yaml.safe_load(COMPOSE_FILE.read_text(encoding="utf-8"))
    workflow = yaml.safe_load(quality_text)

    # PyYAML 1.1 loads bare `on:` as boolean True.
    triggers = workflow.get("on", workflow.get(True))
    assert set(triggers.keys()) == {"pull_request", "push"}
    assert triggers["push"] == {"branches": ["main"]}

    assert workflow["permissions"] == {"contents": "read"}
    assert workflow["defaults"] == {"run": {"shell": "bash"}}
    assert "env" not in workflow

    assert list(workflow["jobs"].keys()) == [
        "build-and-offline-quality",
        "integration-quality",
        "evaluation-quality",
        "browser-quality",
    ]

    # All four jobs stay independently executable (no `needs:` dependency) with read-only permissions.
    cache_pins: set[str] = set()
    for job_id, job in workflow["jobs"].items():
        assert job["runs-on"] == "ubuntu-24.04"
        assert isinstance(job["timeout-minutes"], int) and 0 < job["timeout-minutes"] <= 30
        assert "permissions" not in job
        assert "needs" not in job
        assert "continue-on-error" not in job
        assert "E2E_ALLOW_RESET" not in (job.get("env") or {})
        for step in job["steps"]:
            assert "continue-on-error" not in step
            if "uses" in step:
                ref = step["uses"]
                assert re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+@[0-9a-f]{40}", ref), ref
                if ref.startswith("actions/cache@"):
                    cache_pins.add(ref)
                else:
                    assert ref in deployment_text, f"action pin {ref} should reuse deployment.yml"
            if job_id != "browser-quality":
                assert "E2E_ALLOW_RESET" not in (step.get("env") or {})
    assert len(cache_pins) == 1

    offline_job = workflow["jobs"]["build-and-offline-quality"]
    assert "services" not in offline_job
    offline_steps = offline_job["steps"]
    offline_checkout = next(step for step in offline_steps if step.get("uses", "").startswith("actions/checkout@"))
    assert offline_checkout["with"]["persist-credentials"] is False
    assert offline_checkout["with"]["fetch-depth"] == 0
    offline_runs = "\n".join(step["run"] for step in offline_steps if "run" in step)
    assert "uv python install 3.13.18" in offline_runs
    assert "uv sync --frozen" in offline_runs
    assert "npm install --global pnpm@12.23.0" in offline_runs
    assert "pnpm --dir web install --frozen-lockfile" in offline_runs
    assert offline_steps[-1]["run"] == "./scripts/verify.sh offline"
    assert set(offline_steps[-1]["env"].keys()) == {"VERIFY_DIFF_MODE", "VERIFY_DIFF_BASE", "VERIFY_DIFF_HEAD"}

    int_job = workflow["jobs"]["integration-quality"]
    assert list(int_job["services"].keys()) == ["postgres"]
    pg = int_job["services"]["postgres"]
    assert pg["image"] == compose_data["services"]["postgres"]["image"]
    assert pg["image"].startswith("pgvector/pgvector:pg16@sha256:")
    assert pg["env"]["POSTGRES_USER"] == "checkpoint"
    assert pg["env"]["POSTGRES_DB"] == "checkpoint_probe"
    assert pg["env"]["POSTGRES_PASSWORD"] == "checkpoint-ci-disposable"
    assert pg["ports"] == ["127.0.0.1:55432:5432"]
    for flag in ("--health-cmd", "pg_isready", "--health-interval", "--health-timeout", "--health-retries"):
        assert flag in pg["options"]

    int_steps = int_job["steps"]
    int_checkout = next(step for step in int_steps if step.get("uses", "").startswith("actions/checkout@"))
    assert int_checkout["with"]["persist-credentials"] is False
    int_runs = "\n".join(step["run"] for step in int_steps if "run" in step)
    assert "uv python install 3.13.18" in int_runs
    assert "uv sync --frozen" in int_runs
    assert "npm install --global pnpm@12.23.0" in int_runs
    assert "pnpm --dir web install --frozen-lockfile" in int_runs

    cache_step = next(step for step in int_steps if step.get("uses", "").startswith("actions/cache@"))
    assert cache_step["id"] == "embedding-cache"
    assert cache_step["with"]["path"] == ".cache/embedding-model"
    assert "hashFiles('knowledge/embedding-manifest.json')" in cache_step["with"]["key"]
    assert "restore-keys" not in cache_step["with"]

    bootstrap_step = next(step for step in int_steps if "scripts/cache_embedding_model.py" in step.get("run", ""))
    assert bootstrap_step["if"] == "steps.embedding-cache.outputs.cache-hit != 'true'"
    assert "rm -rf -- .cache/embedding-model/.cache" in bootstrap_step["run"]

    verify_step = int_steps[-1]
    assert verify_step["run"] == "./scripts/verify.sh integration"
    assert verify_step["env"] == {
        "CHECKPOINT_DATABASE_URL": "postgresql://checkpoint:checkpoint-ci-disposable@127.0.0.1:55432/checkpoint_probe",
        "EMBEDDING_ARTIFACT_MANIFEST": "knowledge/embedding-manifest.json",
        "EMBEDDING_MODEL_PATH": ".cache/embedding-model",
    }

    eval_job = workflow["jobs"]["evaluation-quality"]
    assert list(eval_job["services"].keys()) == ["postgres"]
    eval_pg = eval_job["services"]["postgres"]
    assert eval_pg["image"] == compose_data["services"]["postgres"]["image"]
    assert eval_pg["image"].startswith("pgvector/pgvector:pg16@sha256:")
    assert eval_pg["env"] == {
        "POSTGRES_USER": "checkpoint",
        "POSTGRES_PASSWORD": "checkpoint-ci-disposable",
        "POSTGRES_DB": "checkpoint_probe",
    }
    assert eval_pg["ports"] == ["127.0.0.1:55432:5432"]
    for flag in ("--health-cmd", "pg_isready", "--health-interval", "--health-timeout", "--health-retries"):
        assert flag in eval_pg["options"]

    eval_steps = eval_job["steps"]
    assert not any(step.get("uses", "").startswith("actions/setup-node@") for step in eval_steps)
    eval_checkout = next(step for step in eval_steps if step.get("uses", "").startswith("actions/checkout@"))
    assert eval_checkout["with"]["persist-credentials"] is False
    eval_runs = "\n".join(step["run"] for step in eval_steps if "run" in step)
    assert "uv python install 3.13.18" in eval_runs
    assert "uv sync --frozen" in eval_runs
    assert "pnpm" not in eval_runs
    eval_cache = next(step for step in eval_steps if step.get("uses", "").startswith("actions/cache@"))
    assert eval_cache["id"] == "embedding-cache"
    assert eval_cache["with"]["path"] == ".cache/embedding-model"
    assert "hashFiles('knowledge/embedding-manifest.json')" in eval_cache["with"]["key"]
    assert "restore-keys" not in eval_cache["with"]
    eval_bootstrap = next(step for step in eval_steps if "scripts/cache_embedding_model.py" in step.get("run", ""))
    assert eval_bootstrap["if"] == "steps.embedding-cache.outputs.cache-hit != 'true'"
    assert "rm -rf -- .cache/embedding-model/.cache" in eval_bootstrap["run"]
    eval_verify = eval_steps[-1]
    assert eval_verify["run"] == "./scripts/verify.sh eval"
    assert eval_verify["env"] == {
        "CHECKPOINT_DATABASE_URL": "postgresql://checkpoint:checkpoint-ci-disposable@127.0.0.1:55432/checkpoint_probe",
        "EMBEDDING_ARTIFACT_MANIFEST": "knowledge/embedding-manifest.json",
        "EMBEDDING_MODEL_PATH": ".cache/embedding-model",
    }

    browser_job = workflow["jobs"]["browser-quality"]
    assert browser_job["name"] == "Browser acceptance quality"
    assert 20 <= browser_job["timeout-minutes"] <= 30
    assert "services" not in browser_job
    browser_steps = browser_job["steps"]
    browser_checkout = next(step for step in browser_steps if step.get("uses", "").startswith("actions/checkout@"))
    assert browser_checkout["with"]["persist-credentials"] is False
    browser_uv = next(step for step in browser_steps if step.get("uses", "").startswith("astral-sh/setup-uv@"))
    assert browser_uv["with"]["version"] == "0.13.8"
    browser_node = next(step for step in browser_steps if step.get("uses", "").startswith("actions/setup-node@"))
    assert browser_node["with"]["node-version"] == "24"
    browser_runs = "\n".join(step["run"] for step in browser_steps if "run" in step)
    assert "uv python install 3.13.18" in browser_runs
    assert "uv sync --frozen" in browser_runs
    assert "npm install --global pnpm@12.23.0" in browser_runs
    assert "pnpm --dir web install --frozen-lockfile" in browser_runs

    pw_steps = [step for step in browser_steps if "playwright" in step.get("run", "")]
    assert len(pw_steps) == 1
    assert pw_steps[0]["run"] == "pnpm --dir web exec playwright install --with-deps chromium"

    browser_cache = next(step for step in browser_steps if step.get("uses", "").startswith("actions/cache@"))
    assert browser_cache["id"] == "embedding-cache"
    assert browser_cache["with"]["path"] == ".cache/embedding-model"
    assert "hashFiles('knowledge/embedding-manifest.json')" in browser_cache["with"]["key"]
    assert "restore-keys" not in browser_cache["with"]
    browser_bootstrap = next(step for step in browser_steps if "scripts/cache_embedding_model.py" in step.get("run", ""))
    assert browser_bootstrap["if"] == "steps.embedding-cache.outputs.cache-hit != 'true'"
    assert "rm -rf -- .cache/embedding-model/.cache" in browser_bootstrap["run"]

    # Explicit reset authorization is scoped solely to the final browser verification step.
    reset_steps = [step for step in browser_steps if "E2E_ALLOW_RESET" in (step.get("env") or {})]
    browser_verify = browser_steps[-1]
    assert reset_steps == [browser_verify]
    assert browser_verify["run"] == "./scripts/verify.sh browser"
    assert browser_verify["env"] == {"E2E_ALLOW_RESET": "1"}

    # Preserve clear separation from deployment.yml.
    deployment_triggers = deployment_workflow.get("on", deployment_workflow.get(True))
    assert "workflow_dispatch" in deployment_triggers
    assert "workflow_dispatch" not in triggers
    assert "browser-quality" not in deployment_workflow["jobs"]
    assert "./scripts/verify.sh" not in deployment_text
    assert deployment_workflow["name"] != workflow["name"]

    # No duplicated test/type/demo commands, secrets, cloud variables, provider settings,
    # artifact uploads, publishing/deployment actions, or Docker CLI calls.
    for forbidden in (
        "secrets.",
        "vars.",
        "id-token",
        "packages:",
        "deployments:",
        "pull_request_target",
        "workflow_dispatch",
        "terraform",
        "helm ",
        "infra/",
        "deploy/chart",
        "google-github-actions/",
        "pytest",
        "pyright",
        "eval-validate",
        "preflight",
        "docker ",
        "demo.sh",
        "test:e2e",
        "capture-media",
        "typecheck:e2e",
        "AGENT_MODE",
        "GOOGLE_",
        "GEMINI_",
        "VERTEX_",
        "E2E_BASE_URL",
        "E2E_CAPTURE_SCREENSHOTS",
        "state.json",
        "browser-evidence",
        "playwright-report",
        "--live",
        "upload-artifact",
        "download-artifact",
        "continue-on-error",
        "verify.sh all",
    ):
        assert forbidden not in quality_text


def test_verify_eval_requires_env_and_isolates_inherited_settings(tmp_path):
    fail_bin = tmp_path / "fail-bin"
    _write_fail_fast_stubs(fail_bin)
    for extra_env in (
        {},
        {"CHECKPOINT_DATABASE_URL": ""},
        {"CHECKPOINT_DATABASE_URL": TEST_DB_URL, "EMBEDDING_MODEL_PATH": ""},
        {"CHECKPOINT_DATABASE_URL": TEST_DB_URL, "EMBEDDING_ARTIFACT_MANIFEST": ""},
        {"CHECKPOINT_DATABASE_URL": TEST_DB_URL, "EVAL_OUTPUT_DIR": ""},
    ):
        result = subprocess.run(
            [str(VERIFY_SCRIPT), "eval"],
            cwd=tmp_path,
            env=_clean_env(fail_bin, **extra_env),
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 1, f"extra_env={extra_env} err={result.stderr}"
        assert "ERROR:" in result.stderr
        assert "synthetic-local-pass" not in result.stdout + result.stderr
        assert "unexpected tool invocation:" not in result.stderr

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    env_dump = tmp_path / "eval-env.json"
    uv_stub = bin_dir / "uv"
    uv_stub.write_text(
        textwrap.dedent(
            f"""\
            #!/usr/bin/env bash
            set -euo pipefail
            {sys.executable!r} -c 'import json, os, sys; open(sys.argv[1], "w").write(json.dumps({{"argv": sys.argv[2:], "env": dict(os.environ)}}))' {str(env_dump)!r} "$@"
            """
        ),
        encoding="utf-8",
    )
    uv_stub.chmod(uv_stub.stat().st_mode | stat.S_IXUSR)

    caller = tmp_path / "caller"
    caller.mkdir()
    result = subprocess.run(
        [str(VERIFY_SCRIPT), "eval"],
        cwd=caller,
        env=_clean_env(
            bin_dir,
            CHECKPOINT_DATABASE_URL=TEST_DB_URL,
            EMBEDDING_MODEL_PATH="rel-model",
            EMBEDDING_ARTIFACT_MANIFEST="rel-manifest.json",
            EVAL_OUTPUT_DIR="rel-out",
            DATABASE_URL="postgresql://evil:pass@remote.invalid/prod",
            OPERATOR_DATABASE_URL="postgresql://evil:pass@remote.invalid/prod",
            CORPUS_DATABASE_URL="postgresql://evil:pass@remote.invalid/prod",
            EVAL_DATABASE_URL="postgresql://evil:pass@remote.invalid/prod",
            GOOGLE_CLOUD_PROJECT="leaked-project",
            AGENT_MODE="live",
            PYTEST_ADDOPTS="--collect-only",
            GITHUB_STEP_SUMMARY=str(tmp_path / "gh-summary.md"),
        ),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr + result.stdout
    captured = json.loads(env_dump.read_text(encoding="utf-8"))
    assert captured["argv"] == ["run", "--offline", "--no-sync", "--frozen", "python", "scripts/run_eval_gate.py"]
    env = captured["env"]
    assert env["CHECKPOINT_DATABASE_URL"] == TEST_DB_URL
    assert env["EMBEDDING_MODEL_PATH"] == str(caller / "rel-model")
    assert env["EMBEDDING_ARTIFACT_MANIFEST"] == str(caller / "rel-manifest.json")
    assert env["EVAL_OUTPUT_DIR"] == str(caller / "rel-out")
    assert env["GITHUB_STEP_SUMMARY"] == str(tmp_path / "gh-summary.md")
    assert env["LANGGRAPH_STRICT_MSGPACK"] == "true"
    assert env["UV_OFFLINE"] == "1"
    for leaked in (
        "DATABASE_URL", "OPERATOR_DATABASE_URL", "CORPUS_DATABASE_URL",
        "EVAL_DATABASE_URL", "GOOGLE_CLOUD_PROJECT", "AGENT_MODE", "PYTEST_ADDOPTS",
    ):
        assert leaked not in env


READY_DEMO_STATUS = textwrap.dedent(
    """\
    Status: ready
      project:    api-debugger-managed-demo
      volume:     present (api-debugger-managed-demo_checkpoint-postgres)
      ownership:  passed
      ports:      passed
      postgres:   running=true, db=passed
      corpus:     0bd8bf4ab425...
      seed:       seq=1, event_type=customer.created
      mcp:        running=true, check=passed
      api:        running=true, ready=passed
      console_ui: passed
      worker:     running=true, ready=passed
      url:        http://127.0.0.1:8000/
      token:      jq -er '.app_operator_credential' '.cache/managed-demo/state.json'
    """
)


def _write_exec(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(body), encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def _setup_browser_fixture(
    tmp_path: Path,
    *,
    demo_mode: str = "ready",
    fail_match: str = "",
    node_check_exit: int = 0,
    node_check_stderr: str = "",
    include_playwright: bool = True,
    up_exit: int = 0,
    up_outcome: str = "started_from_absent",
    down_exit: int = 0,
    signal_self_on_e2e: bool = False,
    omit_tools: tuple[str, ...] = (),
) -> tuple[Path, Path, Path, Path, Path]:
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    script_copy = repo / "scripts" / "verify.sh"
    shutil.copy2(VERIFY_SCRIPT, script_copy)
    script_copy.chmod(script_copy.stat().st_mode | stat.S_IXUSR)

    if include_playwright:
        (repo / "web" / "node_modules" / "@playwright" / "test").mkdir(parents=True)
        _write_exec(
            repo / "web" / "node_modules" / ".bin" / "playwright",
            """\
            #!/usr/bin/env bash
            exit 0
            """,
        )

    _git(repo, "init", "-b", "main")
    (repo / "README.md").write_text("clean\n", encoding="utf-8")
    _git(repo, "add", "README.md", "scripts/verify.sh")
    _git(repo, "commit", "-m", "initial commit")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_path = tmp_path / "calls.log"
    env_dump_dir = tmp_path / "envs"
    env_dump_dir.mkdir()
    marker_file = tmp_path / "demo_started"
    sig_marker = tmp_path / "e2e_started"
    ready_status_file = tmp_path / "ready-status.txt"
    ready_status_file.write_text(READY_DEMO_STATUS, encoding="utf-8")

    demo_script = repo / "scripts" / "demo.sh"
    _write_exec(
        demo_script,
        f"""\
        #!/usr/bin/env bash
        set -euo pipefail
        cmd="${{1:-}}"
        printf '%s|demo.sh|%s\\n' "$PWD" "$*" >> {str(log_path)!r}
        {sys.executable!r} -c 'import json, os, sys; open(sys.argv[1], "w").write(json.dumps(dict(os.environ)))' {str(env_dump_dir)!r}"/demo-${{cmd}}.json"
        case "$cmd" in
          status)
            if [[ {demo_mode!r} == "ready" ]]; then
              cat {str(ready_status_file)!r}
              exit 0
            elif [[ {demo_mode!r} == "absent" ]]; then
              if [[ -f {str(marker_file)!r} ]]; then
                cat {str(ready_status_file)!r}
                exit 0
              fi
              printf 'Status: absent\\n'
              exit 3
            elif [[ {demo_mode!r} == "stale_image" ]]; then
              printf 'Status: unhealthy\\n  worker:     running=true, ready=worker_image_mismatch\\n'
              exit 1
            elif [[ {demo_mode!r} == "ownership_conflict" ]]; then
              printf 'Status: unhealthy\\n  ownership: failed (Conflicting container)\\n'
              exit 1
            elif [[ {demo_mode!r} == "stopped" ]]; then
              printf 'Status: stopped\\n  ownership:  passed\\n'
              exit 1
            elif [[ {demo_mode!r} == "missing_line" ]]; then
              printf 'Status: ready\\n  project:    api-debugger-managed-demo\\n'
              exit 0
            fi
            exit 1
            ;;
          up)
            if [[ -n {up_outcome!r} && -n "${{DEMO_STARTUP_OUTCOME_FILE:-}}" && -f "$DEMO_STARTUP_OUTCOME_FILE" && ! -L "$DEMO_STARTUP_OUTCOME_FILE" ]]; then
              printf '%s\\n' {up_outcome!r} > "$DEMO_STARTUP_OUTCOME_FILE"
            fi
            if (( {up_exit} != 0 )); then
              printf 'simulated failure: demo.sh up\\n' >&2
              exit {up_exit}
            fi
            : > {str(marker_file)!r}
            exit 0
            ;;
          down)
            rm -f {str(marker_file)!r}
            if (( {down_exit} != 0 )); then
              printf 'simulated failure: demo.sh down\\n' >&2
              exit {down_exit}
            fi
            printf 'stub:demo.sh down complete\\n'
            exit 0
            ;;
          *)
            printf 'unexpected demo.sh command: %s\\n' "$cmd" >&2
            exit 97
            ;;
        esac
        """,
    )

    for tool in ("jq", "curl", "docker", "flock"):
        if tool in omit_tools:
            continue
        _write_exec(
            bin_dir / tool,
            """\
            #!/usr/bin/env bash
            exit 0
            """,
        )

    if "pnpm" not in omit_tools:
        _write_exec(
            bin_dir / "pnpm",
            f"""\
            #!/usr/bin/env bash
            set -euo pipefail
            printf '%s|pnpm|%s\\n' "$PWD" "$*" >> {str(log_path)!r}
            if [[ "$*" == *"test:e2e:reset"* ]]; then
              {sys.executable!r} -c 'import json, os, sys; open(sys.argv[1], "w").write(json.dumps(dict(os.environ)))' {str(env_dump_dir / "e2e.json")!r}
              if [[ {str(signal_self_on_e2e)!r} == "True" ]]; then
                : > {str(sig_marker)!r}
                sleep 10
              fi
            fi
            if [[ -n {fail_match!r} && "pnpm $*" == *{fail_match!r}* ]]; then
              printf 'simulated failure: pnpm %s\\n' "$*" >&2
              exit 42
            fi
            """,
        )

    if "node" not in omit_tools:
        _write_exec(
            bin_dir / "node",
            f"""\
            #!/usr/bin/env bash
            set -euo pipefail
            if [[ "$*" == *"// check_browser_prerequisites"* ]]; then
              printf '%s|node|check_browser_prerequisites\\n' "$PWD" >> {str(log_path)!r}
              if (( {node_check_exit} != 0 )); then
                printf '%s\\n' {node_check_stderr!r} >&2
                exit {node_check_exit}
              fi
              printf 'Chromium prerequisite ready.\\n'
              exit 0
            fi
            printf '%s|node|%s\\n' "$PWD" "$*" >> {str(log_path)!r}
            {sys.executable!r} -c 'import json, os, sys; open(sys.argv[1], "w").write(json.dumps(dict(os.environ)))' {str(env_dump_dir / "recorder.json")!r}
            if [[ -n {fail_match!r} && "node $*" == *{fail_match!r}* ]]; then
              printf 'simulated failure: node %s\\n' "$*" >&2
              exit 42
            fi
            """,
        )

    if "uv" not in omit_tools:
        _write_exec(
            bin_dir / "uv",
            f"""\
            #!/usr/bin/env bash
            set -euo pipefail
            step="$*"
            if [[ "$*" == *"# check_integration_database"* ]]; then
              step="check_integration_database"
            elif [[ "$*" == *"# check_embedding_cache"* ]]; then
              step="check_embedding_cache"
            elif [[ "$*" == *"pytest -q -ra --tb=short -m offline"* ]]; then
              {sys.executable!r} -c 'import json, os, sys; open(sys.argv[1], "w").write(json.dumps(dict(os.environ)))' {str(env_dump_dir / "offline-pytest.json")!r}
            elif [[ "$*" == *"pytest -q -ra --tb=short -m integration"* ]]; then
              {sys.executable!r} -c 'import json, os, sys; open(sys.argv[1], "w").write(json.dumps(dict(os.environ)))' {str(env_dump_dir / "integration-pytest.json")!r}
            elif [[ "$*" == *"scripts/run_eval_gate.py"* ]]; then
              {sys.executable!r} -c 'import json, os, sys; open(sys.argv[1], "w").write(json.dumps(dict(os.environ)))' {str(env_dump_dir / "eval.json")!r}
            fi
            printf '%s|uv|%s\\n' "$PWD" "$step" >> {str(log_path)!r}
            if [[ -n {fail_match!r} && "uv $step" == *{fail_match!r}* ]]; then
              printf 'simulated failure: uv %s\\n' "$step" >&2
              exit 42
            fi
            """,
        )

    return repo, bin_dir, log_path, env_dump_dir, sig_marker


def _minimal_path_env(bin_dir: Path, **extra: str) -> dict[str, str]:
    # Omit system PATH fallback when testing missing tools, keeping only bash/coreutils via explicit path.
    env = _clean_env(bin_dir, **extra)
    return env


@pytest.mark.parametrize("mode", ["browser", "all"])
@pytest.mark.parametrize("reset_val", [None, "", "0", "true", "yes", " 1", "1 "])
def test_verify_browser_and_all_refuse_without_explicit_reset_authorization(tmp_path, mode, reset_val):
    fail_bin = tmp_path / "fail-bin"
    _write_fail_fast_stubs(fail_bin)
    for extra_tool in ("node", "jq", "curl", "docker", "flock"):
        _write_exec(
            fail_bin / extra_tool,
            f"""\
            #!/usr/bin/env bash
            printf 'unexpected tool invocation: {extra_tool} %s\\n' "$*" >&2
            exit 99
            """,
        )
    extra = {"CHECKPOINT_DATABASE_URL": TEST_DB_URL}
    if reset_val is not None:
        extra["E2E_ALLOW_RESET"] = reset_val

    result = subprocess.run(
        [str(VERIFY_SCRIPT), mode],
        cwd=tmp_path,
        env=_clean_env(fail_bin, **extra),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "E2E_ALLOW_RESET=1" in result.stderr
    assert "Refusing destructive managed-demo verification" in result.stderr
    assert "synthetic-local-pass" not in result.stdout + result.stderr
    assert "unexpected tool invocation:" not in result.stderr


@pytest.mark.parametrize("mode", ["browser", "all"])
@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "http://localhost:8000",
        "http://127.0.0.1:55432",
        "https://127.0.0.1:8000",
        "http://127.0.0.1:8000/api",
        "http://127.0.0.1:8000?x=1",
        "http://127.0.0.1:8000#frag",
        "http://user:CANARY_SECRET@127.0.0.1:8000",
    ],
)
def test_verify_browser_and_all_reject_unsafe_e2e_base_url(tmp_path, mode, bad_url):
    fail_bin = tmp_path / "fail-bin"
    _write_fail_fast_stubs(fail_bin)
    result = subprocess.run(
        [str(VERIFY_SCRIPT), mode],
        cwd=tmp_path,
        env=_clean_env(
            fail_bin,
            CHECKPOINT_DATABASE_URL=TEST_DB_URL,
            E2E_ALLOW_RESET="1",
            E2E_BASE_URL=bad_url,
        ),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "Refusing non-managed-demo target URL" in result.stderr
    assert "CANARY_SECRET" not in result.stdout + result.stderr
    assert "unexpected tool invocation:" not in result.stderr


def test_verify_browser_dispatches_expected_commands_and_reuses_ready_demo(tmp_path):
    repo, bin_dir, log_path, env_dump_dir, _ = _setup_browser_fixture(tmp_path, demo_mode="ready")
    other_cwd = tmp_path / "elsewhere"
    other_cwd.mkdir()

    result = subprocess.run(
        [str(repo / "scripts" / "verify.sh"), "browser"],
        cwd=other_cwd,
        env=_clean_env(
            bin_dir,
            E2E_ALLOW_RESET="1",
            E2E_BASE_URL="http://127.0.0.1:8000/",
            E2E_CAPTURE_SCREENSHOTS="1",
            CHECKPOINT_DATABASE_URL=TEST_DB_URL,
            DATABASE_URL="postgresql://evil:pass@remote.invalid/prod",
            EVAL_DATABASE_URL="postgresql://evil:pass@remote.invalid/prod",
            GOOGLE_CLOUD_PROJECT="leaked-project",
            AGENT_MODE="live",
            COMPOSE_PROJECT_NAME="foreign-project",
            VERIFY_DIFF_MODE="merge-base",
            VERIFY_DIFF_BASE="deadbeef",
        ),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Browser verification completed successfully." in result.stdout
    assert "Reusing pre-existing ready managed demo" in result.stdout
    assert "synthetic-local-pass" not in result.stdout + result.stderr

    root = str(repo.resolve())
    assert log_path.read_text(encoding="utf-8").splitlines() == [
        f"{root}/web|node|check_browser_prerequisites",
        f"{root}|pnpm|--dir web typecheck:e2e",
        f"{root}|node|--test web/e2e/capture-media.test.mjs",
        f"{root}|demo.sh|status",
        f"{root}|pnpm|--dir web test:e2e:reset",
    ]

    e2e_env = json.loads((env_dump_dir / "e2e.json").read_text(encoding="utf-8"))
    demo_env = json.loads((env_dump_dir / "demo-status.json").read_text(encoding="utf-8"))
    assert e2e_env["E2E_ALLOW_RESET"] == "1"
    assert e2e_env["E2E_BASE_URL"] == "http://127.0.0.1:8000"
    for leaked in (
        "CHECKPOINT_DATABASE_URL",
        "DATABASE_URL",
        "EVAL_DATABASE_URL",
        "GOOGLE_CLOUD_PROJECT",
        "AGENT_MODE",
        "COMPOSE_PROJECT_NAME",
        "VERIFY_DIFF_MODE",
        "VERIFY_DIFF_BASE",
        "E2E_CAPTURE_SCREENSHOTS",
    ):
        assert leaked not in e2e_env
        assert leaked not in demo_env
    assert "E2E_ALLOW_RESET" not in demo_env


def test_verify_browser_starts_absent_demo_and_cleans_up_on_success_failure_and_teardown_error(tmp_path):
    # 1. Success path starts absent demo, tears it down, and reports success only after teardown completes.
    ok_dir = tmp_path / "ok"
    repo, bin_dir, log_path, _, _ = _setup_browser_fixture(ok_dir, demo_mode="absent")
    res = subprocess.run(
        [str(repo / "scripts" / "verify.sh"), "browser"],
        cwd=ok_dir,
        env=_clean_env(bin_dir, E2E_ALLOW_RESET="1"),
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert res.stdout.index("stub:demo.sh down complete") < res.stdout.index("Browser verification completed successfully.")
    root = str(repo.resolve())
    assert log_path.read_text(encoding="utf-8").splitlines() == [
        f"{root}/web|node|check_browser_prerequisites",
        f"{root}|pnpm|--dir web typecheck:e2e",
        f"{root}|node|--test web/e2e/capture-media.test.mjs",
        f"{root}|demo.sh|status",
        f"{root}|demo.sh|up",
        f"{root}|demo.sh|status",
        f"{root}|pnpm|--dir web test:e2e:reset",
        f"{root}|demo.sh|down",
    ]

    # 2. Playwright failure propagates exit 42 and still tears down the demo it started once.
    fail_dir = tmp_path / "fail"
    repo_f, bin_f, log_f, _, _ = _setup_browser_fixture(
        fail_dir, demo_mode="absent", fail_match="test:e2e:reset"
    )
    res_f = subprocess.run(
        [str(repo_f / "scripts" / "verify.sh"), "browser"],
        cwd=fail_dir,
        env=_clean_env(bin_f, E2E_ALLOW_RESET="1"),
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_f.returncode == 42, res_f.stdout + res_f.stderr
    assert "Browser verification completed successfully." not in res_f.stdout
    calls_f = log_f.read_text(encoding="utf-8").splitlines()
    assert calls_f.count(f"{repo_f.resolve()}|demo.sh|down") == 1
    assert calls_f[-2:] == [
        f"{repo_f.resolve()}|pnpm|--dir web test:e2e:reset",
        f"{repo_f.resolve()}|demo.sh|down",
    ]

    # 3. Teardown failure after passing tests must fail nonzero without printing success or retrying teardown.
    td_dir = tmp_path / "teardown-fail"
    repo_t, bin_t, log_t, _, _ = _setup_browser_fixture(td_dir, demo_mode="absent", down_exit=7)
    res_t = subprocess.run(
        [str(repo_t / "scripts" / "verify.sh"), "browser"],
        cwd=td_dir,
        env=_clean_env(bin_t, E2E_ALLOW_RESET="1"),
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_t.returncode == 1, res_t.stdout + res_t.stderr
    assert "ERROR: Failed to stop managed demo started by verify.sh" in res_t.stderr
    assert "Browser verification completed successfully." not in res_t.stdout
    calls_t = log_t.read_text(encoding="utf-8").splitlines()
    assert calls_t.count(f"{repo_t.resolve()}|demo.sh|down") == 1
    assert calls_t[-1] == f"{repo_t.resolve()}|demo.sh|down"

    # 4. Playwright failure followed by teardown failure preserves exit 42 and both diagnostics.
    both_dir = tmp_path / "both-fail"
    repo_b, bin_b, log_b, _, _ = _setup_browser_fixture(
        both_dir, demo_mode="absent", fail_match="test:e2e:reset", down_exit=7
    )
    res_b = subprocess.run(
        [str(repo_b / "scripts" / "verify.sh"), "browser"],
        cwd=both_dir,
        env=_clean_env(bin_b, E2E_ALLOW_RESET="1"),
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_b.returncode == 42, res_b.stdout + res_b.stderr
    assert "simulated failure: pnpm --dir web test:e2e:reset" in res_b.stderr
    assert "simulated failure: demo.sh down" in res_b.stderr
    assert "ERROR: Failed to stop managed demo started by verify.sh" in res_b.stderr
    assert "Browser verification completed successfully." not in res_b.stdout
    calls_b = log_b.read_text(encoding="utf-8").splitlines()
    assert calls_b.count(f"{repo_b.resolve()}|demo.sh|down") == 1


@pytest.mark.parametrize(
    ("up_outcome", "expected_note"),
    [
        ("", "before ownership was established"),
        ("starting_from_absent", "partially created resources intact"),
    ],
)
def test_verify_browser_does_not_teardown_on_failed_startup(tmp_path, up_outcome, expected_note):
    repo, bin_dir, log_path, _, _ = _setup_browser_fixture(
        tmp_path, demo_mode="absent", up_exit=42, up_outcome=up_outcome
    )
    res = subprocess.run(
        [str(repo / "scripts" / "verify.sh"), "browser"],
        cwd=tmp_path,
        env=_clean_env(bin_dir, E2E_ALLOW_RESET="1"),
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 42, res.stdout + res.stderr
    assert expected_note in res.stderr
    assert "Browser verification completed successfully." not in res.stdout
    calls = log_path.read_text(encoding="utf-8").splitlines()
    assert not any("|demo.sh|down" in c for c in calls)
    assert not any("test:e2e:reset" in c for c in calls)


@pytest.mark.parametrize("up_outcome", ["reused_existing", "preexisting_resources", ""])
def test_verify_browser_leaves_concurrent_or_unowned_demo_running(tmp_path, up_outcome):
    repo, bin_dir, log_path, _, _ = _setup_browser_fixture(
        tmp_path, demo_mode="absent", up_exit=0, up_outcome=up_outcome
    )
    res = subprocess.run(
        [str(repo / "scripts" / "verify.sh"), "browser"],
        cwd=tmp_path,
        env=_clean_env(
            bin_dir,
            E2E_ALLOW_RESET="1",
            DEMO_STARTUP_OUTCOME_FILE=str(tmp_path / "inherited-outcome.txt"),
        ),
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert "leaving it running after verification" in res.stdout
    assert "Browser verification completed successfully." in res.stdout
    calls = log_path.read_text(encoding="utf-8").splitlines()
    assert not any("|demo.sh|down" in c for c in calls)
    assert not (tmp_path / "inherited-outcome.txt").exists()


def test_verify_all_teardown_failure_suppresses_all_success_messages_and_runs_once(tmp_path):
    repo, bin_dir, log_path, _, _ = _setup_browser_fixture(
        tmp_path, demo_mode="absent", up_outcome="started_from_absent", down_exit=7
    )
    res = subprocess.run(
        [str(repo / "scripts" / "verify.sh"), "all"],
        cwd=tmp_path,
        env=_clean_env(bin_dir, E2E_ALLOW_RESET="1", CHECKPOINT_DATABASE_URL=TEST_DB_URL),
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 1, res.stdout + res.stderr
    assert "ERROR: Failed to stop managed demo started by verify.sh" in res.stderr
    assert "ERROR: Verification stage 'browser' failed (exit 1)." in res.stderr
    assert "Browser verification completed successfully." not in res.stdout
    assert "All verification stages completed successfully" not in res.stdout
    calls = log_path.read_text(encoding="utf-8").splitlines()
    assert calls.count(f"{repo.resolve()}|demo.sh|down") == 1


def test_verify_browser_requires_uv_even_with_ready_demo(tmp_path):
    repo, bin_dir, log_path, _, _ = _setup_browser_fixture(
        tmp_path, demo_mode="ready", omit_tools=("uv",)
    )
    tiny_bin = tmp_path / "tiny-bin"
    tiny_bin.mkdir()
    for cmd in ("bash", "env", "dirname", "pwd", "cat", "rm", "mktemp", "git"):
        resolved = shutil.which(cmd)
        if resolved:
            os.symlink(resolved, tiny_bin / cmd)
    env = _clean_env(bin_dir, E2E_ALLOW_RESET="1")
    env["PATH"] = f"{bin_dir}{os.pathsep}{tiny_bin}"
    res = subprocess.run(
        ["bash", str(repo / "scripts" / "verify.sh"), "browser"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 1, res.stdout + res.stderr
    assert "Required tool not found on PATH: uv" in res.stderr
    assert not log_path.exists()


def test_verify_browser_cleans_up_started_demo_on_sigterm(tmp_path):
    import signal
    import time

    repo, bin_dir, log_path, _, sig_marker = _setup_browser_fixture(
        tmp_path, demo_mode="absent", signal_self_on_e2e=True
    )
    proc = subprocess.Popen(
        [str(repo / "scripts" / "verify.sh"), "browser"],
        cwd=tmp_path,
        env=_clean_env(bin_dir, E2E_ALLOW_RESET="1"),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and not sig_marker.exists():
        time.sleep(0.05)
    assert sig_marker.exists(), "verify.sh did not reach Playwright stub"
    proc.send_signal(signal.SIGTERM)
    out, err = proc.communicate(timeout=15)
    assert proc.returncode == 143, out + err
    calls = log_path.read_text(encoding="utf-8").splitlines()
    assert calls[-1] == f"{repo.resolve()}|demo.sh|down"


@pytest.mark.parametrize(
    ("demo_mode", "expected_hint"),
    [
        ("stale_image", "./scripts/demo.sh reset"),
        ("ownership_conflict", "conflicting or foreign resource"),
        ("stopped", "./scripts/demo.sh up"),
        ("missing_line", "did not satisfy required readiness checks"),
    ],
)
def test_verify_browser_fails_closed_on_unusable_demo_status(tmp_path, demo_mode, expected_hint):
    repo, bin_dir, log_path, _, _ = _setup_browser_fixture(tmp_path, demo_mode=demo_mode)
    res = subprocess.run(
        [str(repo / "scripts" / "verify.sh"), "browser"],
        cwd=tmp_path,
        env=_clean_env(bin_dir, E2E_ALLOW_RESET="1"),
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 1, res.stdout + res.stderr
    assert expected_hint in res.stderr
    calls = log_path.read_text(encoding="utf-8").splitlines()
    assert not any("|demo.sh|up" in c or "|demo.sh|down" in c or "|demo.sh|reset" in c for c in calls)
    assert not any("test:e2e:reset" in c for c in calls)


@pytest.mark.parametrize(
    ("include_playwright", "node_exit", "node_stderr", "expected_msg"),
    [
        (False, 0, "", "pnpm --dir web install --frozen-lockfile"),
        (True, 10, "MISSING_CHROMIUM_BINARY", "pnpm --dir web exec playwright install chromium"),
        (True, 12, "MISSING_CHROMIUM_LIBS", "libnspr4 libnss3 libasound2t64"),
    ],
)
def test_verify_browser_reports_missing_prerequisites_before_demo(
    tmp_path, include_playwright, node_exit, node_stderr, expected_msg
):
    repo, bin_dir, log_path, _, _ = _setup_browser_fixture(
        tmp_path,
        demo_mode="ready",
        include_playwright=include_playwright,
        node_check_exit=node_exit,
        node_check_stderr=node_stderr,
    )
    res = subprocess.run(
        [str(repo / "scripts" / "verify.sh"), "browser"],
        cwd=tmp_path,
        env=_clean_env(bin_dir, E2E_ALLOW_RESET="1"),
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 1, res.stdout + res.stderr
    assert expected_msg in res.stderr
    calls = log_path.read_text(encoding="utf-8").splitlines() if log_path.exists() else []
    assert not any("|demo.sh|" in c or "test:e2e:reset" in c for c in calls)


@pytest.mark.parametrize("fail_match", ["pnpm --dir web typecheck:e2e", "node --test web/e2e/capture-media.test.mjs"])
def test_verify_browser_stops_before_demo_on_typecheck_or_recorder_failure(tmp_path, fail_match):
    repo, bin_dir, log_path, _, _ = _setup_browser_fixture(tmp_path, demo_mode="ready", fail_match=fail_match)
    res = subprocess.run(
        [str(repo / "scripts" / "verify.sh"), "browser"],
        cwd=tmp_path,
        env=_clean_env(bin_dir, E2E_ALLOW_RESET="1"),
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 42, res.stdout + res.stderr
    calls = log_path.read_text(encoding="utf-8").splitlines()
    assert not any("|demo.sh|" in c or "test:e2e:reset" in c for c in calls)


def test_verify_all_runs_four_stages_in_order_and_isolates_env(tmp_path):
    repo, bin_dir, log_path, env_dump_dir, _ = _setup_browser_fixture(tmp_path, demo_mode="ready")
    base_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    (repo / "change.txt").write_text("clean\n", encoding="utf-8")
    _git(repo, "add", "change.txt")
    _git(repo, "commit", "-m", "clean change")
    head_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()

    caller = tmp_path / "caller"
    caller.mkdir()
    res = subprocess.run(
        [str(repo / "scripts" / "verify.sh"), "--diff-base", base_sha, "--diff-head", head_sha, "all"],
        cwd=caller,
        env=_clean_env(
            bin_dir,
            E2E_ALLOW_RESET="1",
            E2E_BASE_URL="http://127.0.0.1:8000",
            CHECKPOINT_DATABASE_URL=TEST_DB_URL,
            EMBEDDING_MODEL_PATH="rel-model",
            EMBEDDING_ARTIFACT_MANIFEST="rel-manifest.json",
            EVAL_OUTPUT_DIR="rel-out",
            DATABASE_URL="postgresql://evil:pass@remote.invalid/prod",
            EVAL_DATABASE_URL="postgresql://evil:pass@remote.invalid/prod",
            GOOGLE_CLOUD_PROJECT="leaked-project",
            AGENT_MODE="live",
            COMPOSE_PROJECT_NAME="foreign",
            E2E_CAPTURE_SCREENSHOTS="1",
            PYTEST_ADDOPTS="--collect-only",
        ),
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert "All verification stages completed successfully (offline, integration, eval, browser)." in res.stdout
    assert "Mode: range" in res.stdout
    assert "synthetic-local-pass" not in res.stdout + res.stderr

    root = str(repo.resolve())
    assert log_path.read_text(encoding="utf-8").splitlines() == [
        f"{root}|pnpm|--dir web build",
        f"{root}|uv|run --offline --no-sync --frozen python -m api_debugger.cli preflight --component lab --mode deterministic",
        f"{root}|uv|run --offline --no-sync --frozen python -m api_debugger.cli eval-validate",
        f"{root}|uv|run --offline --no-sync --frozen pytest -q -ra --tb=short -m offline",
        f"{root}|uv|run --offline --no-sync --frozen pyright --project pyrightconfig.json",
        f"{root}|uv|run --offline --no-sync --frozen pyright src/api_debugger/config.py src/api_debugger/investigation_trial.py tests/integration/test_reference_repairs.py",
        f"{root}|uv|check_integration_database",
        f"{root}|uv|check_embedding_cache",
        f"{root}|pnpm|--dir web build",
        f"{root}|uv|run --offline --no-sync --frozen pytest -q -ra --tb=short -m integration",
        f"{root}|uv|run --offline --no-sync --frozen python scripts/run_eval_gate.py",
        f"{root}/web|node|check_browser_prerequisites",
        f"{root}|pnpm|--dir web typecheck:e2e",
        f"{root}|node|--test web/e2e/capture-media.test.mjs",
        f"{root}|demo.sh|status",
        f"{root}|pnpm|--dir web test:e2e:reset",
    ]

    offline_env = json.loads((env_dump_dir / "offline-pytest.json").read_text(encoding="utf-8"))
    integration_env = json.loads((env_dump_dir / "integration-pytest.json").read_text(encoding="utf-8"))
    eval_env = json.loads((env_dump_dir / "eval.json").read_text(encoding="utf-8"))
    e2e_env = json.loads((env_dump_dir / "e2e.json").read_text(encoding="utf-8"))

    assert integration_env["CHECKPOINT_DATABASE_URL"] == TEST_DB_URL
    assert eval_env["CHECKPOINT_DATABASE_URL"] == TEST_DB_URL
    assert eval_env["EVAL_OUTPUT_DIR"] == str(caller / "rel-out")
    assert eval_env["EMBEDDING_MODEL_PATH"] == str(caller / "rel-model")
    assert eval_env["EMBEDDING_ARTIFACT_MANIFEST"] == str(caller / "rel-manifest.json")
    assert integration_env["EMBEDDING_MODEL_PATH"] == str(caller / "rel-model")
    assert e2e_env["E2E_ALLOW_RESET"] == "1"
    assert e2e_env["E2E_BASE_URL"] == "http://127.0.0.1:8000"

    assert "CHECKPOINT_DATABASE_URL" not in offline_env
    assert "CHECKPOINT_DATABASE_URL" not in e2e_env
    for leaked in (
        "DATABASE_URL", "EVAL_DATABASE_URL", "GOOGLE_CLOUD_PROJECT",
        "AGENT_MODE", "COMPOSE_PROJECT_NAME", "E2E_CAPTURE_SCREENSHOTS", "PYTEST_ADDOPTS",
    ):
        assert leaked not in offline_env
        assert leaked not in integration_env
        assert leaked not in eval_env
        assert leaked not in e2e_env


@pytest.mark.parametrize(
    ("fail_match", "expected_stage", "forbidden_substring"),
    [
        ("uv run --offline --no-sync --frozen python -m api_debugger.cli eval-validate", "offline", "check_integration_database"),
        ("uv run --offline --no-sync --frozen pytest -q -ra --tb=short -m integration", "integration", "run_eval_gate.py"),
        ("uv run --offline --no-sync --frozen python scripts/run_eval_gate.py", "eval", "check_browser_prerequisites"),
        ("pnpm --dir web test:e2e:reset", "browser", "All verification stages completed successfully"),
    ],
)
def test_verify_all_fails_fast_at_each_stage(tmp_path, fail_match, expected_stage, forbidden_substring):
    repo, bin_dir, log_path, _, _ = _setup_browser_fixture(tmp_path, demo_mode="ready", fail_match=fail_match)
    res = subprocess.run(
        [str(repo / "scripts" / "verify.sh"), "all"],
        cwd=tmp_path,
        env=_clean_env(bin_dir, E2E_ALLOW_RESET="1", CHECKPOINT_DATABASE_URL=TEST_DB_URL),
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 42, res.stdout + res.stderr
    assert f"ERROR: Verification stage '{expected_stage}' failed (exit 42)." in res.stderr
    assert "All verification stages completed successfully" not in res.stdout
    calls = log_path.read_text(encoding="utf-8")
    if expected_stage != "browser":
        assert forbidden_substring not in calls


def test_verify_all_requires_database_url_and_tools_before_stage_one(tmp_path):
    fail_bin = tmp_path / "fail-bin"
    _write_fail_fast_stubs(fail_bin)
    res_no_db = subprocess.run(
        [str(VERIFY_SCRIPT), "all"],
        cwd=tmp_path,
        env=_clean_env(fail_bin, E2E_ALLOW_RESET="1"),
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_no_db.returncode == 1
    assert "CHECKPOINT_DATABASE_URL must be set" in res_no_db.stderr
    assert "unexpected tool invocation:" not in res_no_db.stderr

    # Missing required tool ('node') fails before running stage 1 ('pnpm --dir web build').
    repo, bin_dir, log_path, _, _ = _setup_browser_fixture(
        tmp_path / "missing-tool", demo_mode="ready", omit_tools=("node",)
    )
    env = _clean_env(bin_dir, E2E_ALLOW_RESET="1", CHECKPOINT_DATABASE_URL=TEST_DB_URL)
    # Symlink only bash/coreutils utilities needed by verify.sh so host node is not found.
    tiny_bin = tmp_path / "tiny-bin"
    tiny_bin.mkdir()
    for cmd in ("bash", "env", "dirname", "pwd", "cat", "rm", "mktemp", "git", "jq"):
        resolved = shutil.which(cmd)
        if resolved:
            os.symlink(resolved, tiny_bin / cmd)
    env["PATH"] = f"{bin_dir}{os.pathsep}{tiny_bin}"
    res_no_node = subprocess.run(
        ["bash", str(repo / "scripts" / "verify.sh"), "all"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_no_node.returncode == 1, res_no_node.stdout + res_no_node.stderr
    assert "Required tool not found on PATH: node" in res_no_node.stderr
    assert not log_path.exists()
