"""Offline tests for scripts/verify.sh and .github/workflows/quality.yml."""

import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import textwrap

import pytest
import yaml

pytestmark = pytest.mark.offline

ROOT = Path(__file__).resolve().parents[1]
VERIFY_SCRIPT = ROOT / "scripts" / "verify.sh"
QUALITY_WORKFLOW = ROOT / ".github" / "workflows" / "quality.yml"
DEPLOYMENT_WORKFLOW = ROOT / ".github" / "workflows" / "deployment.yml"
ZERO_SHA = "0" * 40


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
    assert "--diff-base" in result.stdout
    assert "unexpected tool invocation:" not in result.stderr


@pytest.mark.parametrize(
    "args",
    [
        [],
        ["integration"],
        ["eval"],
        ["all"],
        ["unknown-mode"],
        ["--unknown-flag", "offline"],
        ["--diff-base"],
        ["--diff-head", "HEAD", "offline"],
        ["--diff-mode", "bogus", "offline"],
        ["--diff-mode", "worktree", "--diff-base", "HEAD", "offline"],
        ["offline", "extra"],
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
    base_sha = _git(ROOT, "rev-parse", "8502e08").stdout.strip()
    head_sha = _git(ROOT, "rev-parse", "HEAD").stdout.strip()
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
        ["integration"],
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
    repo, stub_bin, _log_path = _init_temp_repo(tmp_path)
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


def test_quality_workflow_uses_pinned_actions_min_permissions_and_shared_script():
    quality_text = QUALITY_WORKFLOW.read_text(encoding="utf-8")
    deployment_text = DEPLOYMENT_WORKFLOW.read_text(encoding="utf-8")
    workflow = yaml.safe_load(quality_text)

    # PyYAML 1.1 loads bare `on:` as boolean True.
    triggers = workflow.get("on", workflow.get(True))
    assert set(triggers.keys()) == {"pull_request", "push"}
    assert triggers["push"] == {"branches": ["main"]}

    assert workflow["permissions"] == {"contents": "read"}
    assert workflow["defaults"] == {"run": {"shell": "bash"}}

    assert list(workflow["jobs"].keys()) == ["build-and-offline-quality"]
    job = workflow["jobs"]["build-and-offline-quality"]
    assert job["runs-on"] == "ubuntu-24.04"
    assert isinstance(job["timeout-minutes"], int) and 0 < job["timeout-minutes"] <= 30
    assert "permissions" not in job
    assert "services" not in job

    steps = job["steps"]
    uses_refs = [step["uses"] for step in steps if "uses" in step]
    assert uses_refs
    for ref in uses_refs:
        assert re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+@[0-9a-f]{40}", ref), ref
        assert ref in deployment_text, f"action pin {ref} should reuse deployment.yml"

    checkout = next(step for step in steps if step.get("uses", "").startswith("actions/checkout@"))
    assert checkout["with"]["persist-credentials"] is False
    assert checkout["with"]["fetch-depth"] == 0

    # Frozen provisioning and pinned tool versions are separate from verification.
    run_blocks = "\n".join(step["run"] for step in steps if "run" in step)
    assert "uv python install 3.13.18" in run_blocks
    assert "uv sync --frozen" in run_blocks
    assert "npm install --global pnpm@12.23.0" in run_blocks
    assert "pnpm --dir web install --frozen-lockfile" in run_blocks

    verify_step = steps[-1]
    assert verify_step["run"] == "./scripts/verify.sh offline"
    assert set(verify_step["env"].keys()) == {"VERIFY_DIFF_MODE", "VERIFY_DIFF_BASE", "VERIFY_DIFF_HEAD"}

    # No duplicated verification commands, secrets, cloud variables, or Docker in quality.yml.
    for forbidden in ("secrets.", "vars.", "id-token", "pytest", "pyright", "eval-validate", "preflight", "docker"):
        assert forbidden not in quality_text
