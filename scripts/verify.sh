#!/usr/bin/env bash
set -euo pipefail
umask 077

VERIFY_TMP_DIR=""
VERIFY_REPO_ROOT=""
DEMO_STARTED_BY_VERIFY=0
DEMO_CLEANUP_DONE=0
DEMO_STARTUP_OUTCOME_FILE=""
CURRENT_STAGE=""
readonly DEMO_EXPECTED_URL="http://127.0.0.1:8000"

cleanup_started_demo() {
  local rc=$1
  if (( ! DEMO_STARTED_BY_VERIFY || DEMO_CLEANUP_DONE )); then
    return "$rc"
  fi
  DEMO_CLEANUP_DONE=1
  printf '\n==> Tear down managed demo started by this verification run\n'
  if [[ -n $VERIFY_REPO_ROOT && -x "${VERIFY_REPO_ROOT}/scripts/demo.sh" ]]; then
    if ! run_isolated_env "${VERIFY_REPO_ROOT}/scripts/demo.sh" down; then
      printf 'ERROR: Failed to stop managed demo started by verify.sh; inspect with ./scripts/demo.sh status.\n' >&2
      if (( rc == 0 )); then
        return 1
      fi
    fi
  else
    printf 'ERROR: Managed demo script is unavailable for teardown; inspect with ./scripts/demo.sh status.\n' >&2
    if (( rc == 0 )); then
      return 1
    fi
  fi
  return "$rc"
}

cleanup() {
  local rc=$?
  trap - EXIT INT TERM
  set +e
  if (( DEMO_STARTED_BY_VERIFY && ! DEMO_CLEANUP_DONE )); then
    cleanup_started_demo "$rc"
    rc=$?
  fi
  if [[ -n $VERIFY_TMP_DIR && -d $VERIFY_TMP_DIR ]]; then
    rm -rf -- "$VERIFY_TMP_DIR"
  fi
  if (( rc != 0 )) && [[ -n $CURRENT_STAGE ]]; then
    printf "ERROR: Verification stage '%s' failed (exit %s).\n" "$CURRENT_STAGE" "$rc" >&2
  fi
  exit "$rc"
}

handle_signal() {
  local sig=$1
  case $sig in
    INT) exit 130 ;;
    TERM) exit 143 ;;
    *) exit 1 ;;
  esac
}

trap cleanup EXIT
trap 'handle_signal INT' INT
trap 'handle_signal TERM' TERM

ensure_temp_dir() {
  if [[ -z $VERIFY_TMP_DIR ]]; then
    VERIFY_TMP_DIR=$(mktemp -d "${TMPDIR:-/tmp}/api-debugger-verify.XXXXXXXX")
  fi
}

usage() {
  cat <<'EOF'
Usage: verify.sh [--diff-base <rev>] [--diff-head <rev>] [--diff-mode <mode>] offline
       verify.sh integration
       verify.sh eval
       E2E_ALLOW_RESET=1 verify.sh browser
       E2E_ALLOW_RESET=1 verify.sh [--diff-base <rev>] [--diff-head <rev>] [--diff-mode <mode>] all
       verify.sh -h | --help

Run shared repository verification checks from the repository root without
installing packages, downloading models or browsers, or managing QA databases.

Modes:
  offline              Build the web console, run deterministic preflight,
                       validate the evaluation manifest, run pytest (-m offline),
                       run configured and explicit Pyright checks, and verify
                       Git whitespace integrity. Requires no Docker, PostgreSQL,
                       browser, cloud credentials, or network access once
                       dependencies are installed.
  integration          Verify CHECKPOINT_DATABASE_URL points to an already
                       running disposable loopback PostgreSQL 16 instance with
                       pgvector and required test privileges using read-only
                       prerequisite checks, verify local embedding cache
                       checksums without downloading, build the web console,
                       and run pytest (-m integration) in an isolated
                       environment. Integration test fixtures create,
                       initialize, and drop temporary databases and test roles
                       inside that disposable instance; verify.sh does not run
                       migrations on existing corpus or evaluation databases
                       and does not start, stop, or remove Docker projects or
                       volumes.
  eval                 Verify CHECKPOINT_DATABASE_URL points to an already
                       running disposable loopback PostgreSQL 16 instance with
                       pgvector and CREATEDB privilege, verify local embedding
                       cache checksums without downloading, create fresh
                       uniquely named corpus and evaluation databases, run all
                       three deterministic stub splits (--stub, --apply against
                       only the newly created evaluation database), enforce
                       semantic checks via scripts/check_eval.py --mode semantic
                       and the documented hybrid retrieval Recall@5 threshold,
                       write sanitized JSON and Markdown summaries in a fresh
                       directory, and drop only databases created by the run.
                       Existing corpus and evaluation databases are never
                       modified, reused, or dropped.
  browser              DESTRUCTIVE (isolated managed demo only; requires
                       E2E_ALLOW_RESET=1): require uv, Node.js, pnpm, jq, curl,
                       docker, and flock; verify Playwright and Chromium
                       prerequisites without installing or downloading them; run
                       E2E TypeScript checks and recorder regression tests
                       (web/e2e/capture-media.test.mjs); verify or start the
                       isolated api-debugger-managed-demo stack (loopback
                       http://127.0.0.1:8000 only; never touches QA port 55432);
                       and run the full Playwright acceptance suite via
                       pnpm --dir web test:e2e:reset. Note that scripts/demo.sh
                       reset and up also use uv and, on cold or incomplete
                       environments, may prepare the Python environment,
                       download checksummed embedding artifacts, or rebuild the
                       demo Docker image. Pre-existing ready demos and
                       concurrently started demos are left running; only a demo
                       confirmed created from an absent state under demo.sh's
                       lock is stopped via ./scripts/demo.sh down (before final
                       success is reported). For a non-destructive smoke check,
                       run: pnpm --dir web test:e2e
  all                  DESTRUCTIVE (isolated managed demo only; requires
                       E2E_ALLOW_RESET=1): check diff options, authorization,
                       target URL, CHECKPOINT_DATABASE_URL presence (full URL
                       validation, connectivity, and PostgreSQL privilege checks
                       run in integration and eval), relative paths, and
                       required tools upfront, then run offline, integration,
                       eval, and browser in sequence, failing fast on the first
                       unsuccessful stage.

Options (offline and all modes):
  --diff-base <rev>    Compare committed changes from <rev> to --diff-head
                       (defaults to HEAD). May also be set via VERIFY_DIFF_BASE.
  --diff-head <rev>    Target commit for committed-range whitespace checks
                       (defaults to HEAD). May also be set via VERIFY_DIFF_HEAD.
  --diff-mode <mode>   Whitespace mode: worktree (default without --diff-base),
                       range (default with --diff-base), merge-base, or push.
                       May also be set via VERIFY_DIFF_MODE.
  -h, --help           Show this help message and exit.

Environment (browser and all modes):
  E2E_ALLOW_RESET=1    Explicitly authorize resetting only the recognized
                       api-debugger-managed-demo database during browser tests.
  E2E_BASE_URL         Optional; if set, must equal http://127.0.0.1:8000.
EOF
}

die() {
  printf 'ERROR: %s\n' "$*" >&2
  exit 1
}

usage_error() {
  printf 'ERROR: %s\n\n' "$*" >&2
  usage >&2
  exit 2
}

require_tool() {
  command -v "$1" >/dev/null 2>&1 || die "Required tool not found on PATH: $1"
}

run_step() {
  local label=$1
  shift
  printf '\n==> %s\n' "$label"
  "$@"
}

is_all_zero_sha() {
  [[ $1 =~ ^(0{40}|0{64})$ ]]
}

validate_rev_syntax() {
  local name=$1
  local value=$2
  [[ -n $value ]] || die "Missing ${name}: value must not be empty."
  [[ $value != -* ]] || die "Invalid ${name}: revision must not begin with '-'."
}

resolve_commit() {
  local name=$1
  local rev=$2
  local resolved
  if ! resolved=$(git --no-pager rev-parse --verify "${rev}^{commit}" 2>/dev/null); then
    die "Invalid or unavailable ${name} commit in local Git history."
  fi
  printf '%s' "$resolved"
}

count_nul_entries() {
  local file=$1
  local count=0
  local _entry
  while IFS= read -r -d '' _entry; do
    count=$((count + 1))
  done <"$file"
  printf '%s' "$count"
}

check_git_whitespace_worktree() {
  local failed=0
  local unstaged_file staged_file untracked_file
  local unstaged_count staged_count untracked_count
  local entry output rc

  # Allocate directly in the parent shell (not via command substitution) so the EXIT trap removes it.
  ensure_temp_dir
  unstaged_file="${VERIFY_TMP_DIR}/unstaged.z"
  staged_file="${VERIFY_TMP_DIR}/staged.z"
  untracked_file="${VERIFY_TMP_DIR}/untracked.z"

  git --no-pager diff --name-only -z >"$unstaged_file"
  git --no-pager diff --cached --name-only -z >"$staged_file"
  git --no-pager ls-files --others --exclude-standard -z >"$untracked_file"

  unstaged_count=$(count_nul_entries "$unstaged_file")
  staged_count=$(count_nul_entries "$staged_file")
  untracked_count=$(count_nul_entries "$untracked_file")

  printf 'Mode: worktree (unstaged: %s, staged: %s, untracked: %s)\n' \
    "$unstaged_count" "$staged_count" "$untracked_count"

  if (( unstaged_count == 0 && staged_count == 0 && untracked_count == 0 )); then
    printf 'Note: Working tree has no unstaged, staged, or untracked changes to inspect.\n'
    printf 'Pass --diff-base <rev> (or set VERIFY_DIFF_BASE) to check committed changes.\n'
    return 0
  fi

  if (( unstaged_count > 0 )); then
    if ! git --no-pager diff --check; then
      failed=1
    fi
  fi

  if (( staged_count > 0 )); then
    if ! git --no-pager diff --cached --check; then
      failed=1
    fi
  fi

  if (( untracked_count > 0 )); then
    while IFS= read -r -d '' entry; do
      if [[ -L $entry ]]; then
        printf 'Skipping symlink during untracked whitespace check: %s\n' "$entry"
        continue
      fi
      if [[ ! -f $entry ]]; then
        continue
      fi
      rc=0
      output=$(git --no-pager diff --no-index --check -- /dev/null "$entry" 2>&1) || rc=$?
      if (( rc != 0 && rc != 1 )) || [[ -n $output ]]; then
        if [[ -n $output ]]; then
          printf '%s\n' "$output" >&2
        else
          printf 'Whitespace check failed for untracked file (exit %s): %s\n' "$rc" "$entry" >&2
        fi
        failed=1
      fi
    done <"$untracked_file"
  fi

  (( failed == 0 )) || die "Git whitespace checks failed."
}

check_git_whitespace_range() {
  local diff_mode=$1
  local base_set=$2
  local base_raw=$3
  local head_set=$4
  local head_raw=$5
  local base_commit head_commit compare_commit changed_file changed_count empty_tree

  if (( ! base_set )); then
    die "Missing comparison base for diff mode '${diff_mode}'. Pass --diff-base <rev> or set VERIFY_DIFF_BASE."
  fi
  validate_rev_syntax "comparison base" "$base_raw"

  if (( head_set )); then
    validate_rev_syntax "comparison head" "$head_raw"
  else
    head_raw="HEAD"
  fi

  if is_all_zero_sha "$head_raw"; then
    die "Invalid comparison head: all-zero SHA is not a commit."
  fi
  head_commit=$(resolve_commit "comparison head" "$head_raw")

  if [[ $diff_mode == push ]] && is_all_zero_sha "$base_raw"; then
    if git --no-pager rev-parse --verify --quiet "${head_commit}^1" >/dev/null; then
      die "All-zero push base SHA received for non-root commit ${head_commit:0:12}; cannot determine push comparison range without guessing."
    fi
    empty_tree=$(git --no-pager hash-object -t tree /dev/null)
    compare_commit=$empty_tree
    printf 'Mode: push initial root commit (empty-tree..%s)\n' "${head_commit:0:12}"
  else
    if is_all_zero_sha "$base_raw"; then
      die "Invalid comparison base: all-zero SHA is not a valid commit."
    fi
    base_commit=$(resolve_commit "comparison base" "$base_raw")
    if [[ $diff_mode == merge-base ]]; then
      if ! compare_commit=$(git --no-pager merge-base "$base_commit" "$head_commit" 2>/dev/null); then
        die "Could not compute merge base between ${base_commit:0:12} and ${head_commit:0:12}; ensure full Git history is available."
      fi
      printf 'Mode: merge-base (%s...%s -> %s..%s)\n' \
        "${base_commit:0:12}" "${head_commit:0:12}" "${compare_commit:0:12}" "${head_commit:0:12}"
    else
      compare_commit=$base_commit
      printf 'Mode: %s (%s..%s)\n' "$diff_mode" "${compare_commit:0:12}" "${head_commit:0:12}"
    fi
  fi

  ensure_temp_dir
  changed_file="${VERIFY_TMP_DIR}/changed.z"
  git --no-pager diff --name-only -z "$compare_commit" "$head_commit" -- >"$changed_file"
  changed_count=$(count_nul_entries "$changed_file")
  printf 'Changed files in range: %s\n' "$changed_count"

  if (( changed_count == 0 )); then
    printf 'Note: Resolved committed range contains 0 changed files.\n'
  fi

  git --no-pager diff --check "$compare_commit" "$head_commit" -- || \
    die "Git whitespace checks failed for committed range."

  if [[ $diff_mode != push ]]; then
    if [[ -n $(git --no-pager status --porcelain=v1 --untracked-files=normal) ]]; then
      printf 'Note: Working tree has uncommitted or untracked changes not included in the committed-range check.\n'
    fi
  fi
}

check_git_whitespace() {
  local diff_mode=$1
  local base_set=$2
  local base_raw=$3
  local head_set=$4
  local head_raw=$5

  git --no-pager rev-parse --is-inside-work-tree >/dev/null 2>&1 || \
    die "Repository root is not a Git working tree."

  if [[ $diff_mode == worktree ]]; then
    check_git_whitespace_worktree
  else
    check_git_whitespace_range "$diff_mode" "$base_set" "$base_raw" "$head_set" "$head_raw"
  fi
}

run_offline() {
  local diff_mode=$1
  local base_set=$2
  local base_raw=$3
  local head_set=$4
  local head_raw=$5

  require_tool pnpm
  require_tool uv
  require_tool git

  run_step "Build web console" \
    pnpm --dir web build

  run_step "Deterministic preflight" \
    uv run --offline --no-sync --frozen python -m api_debugger.cli \
      preflight --component lab --mode deterministic

  run_step "Evaluation manifest validation" \
    uv run --offline --no-sync --frozen python -m api_debugger.cli \
      eval-validate

  run_step "Offline test suite" \
    run_isolated_env \
      UV_OFFLINE=1 \
      uv run --offline --no-sync --frozen pytest -q -ra --tb=short -m offline

  run_step "Pyright (configured project)" \
    uv run --offline --no-sync --frozen pyright --project pyrightconfig.json

  run_step "Pyright (explicit runtime and reference test files)" \
    uv run --offline --no-sync --frozen pyright \
      src/api_debugger/config.py \
      src/api_debugger/investigation_trial.py \
      tests/integration/test_reference_repairs.py

  run_step "Git whitespace checks" \
    check_git_whitespace "$diff_mode" "$base_set" "$base_raw" "$head_set" "$head_raw"

  printf '\nOffline verification completed successfully.\n'
}

run_isolated_env() {
  local -a env_args=()
  local var upper
  while IFS= read -r var; do
    upper=${var^^}
    case $upper in
      DATABASE_*|OPERATOR_*|CORPUS_*|EVAL_*|ARTIFACT_*|EMBEDDING_*|POSTGRES_*|WEB_DIST_DIR|APP_*|MCP_*|INVESTIGATION_*|CHECKPOINT_*|COMPOSE_*|DEMO_*|PG*|GOOGLE_*|GEMINI_*|VERTEX_*|AGENT_*|LIVE_SETTINGS|PROBE_*|MAX_*|VERIFY_DIFF_*|E2E_*|PYTEST_ADDOPTS|PYTEST_PLUGINS|PYTEST_DISABLE_PLUGIN_AUTOLOAD)
        env_args+=(-u "$var")
        ;;
    esac
  done < <(compgen -e)
  env ${env_args[@]+"${env_args[@]}"} "$@"
}

check_integration_database() {
  local db_check_script
  read -r -d '' db_check_script <<'PY' || true
# check_integration_database
import os
from urllib.parse import urlsplit

import psycopg
from psycopg.conninfo import conninfo_to_dict
from pydantic import SecretStr

from api_debugger.config import validate_postgres_url

dsn = os.environ.get("CHECKPOINT_DATABASE_URL", "")
if not dsn:
    raise SystemExit("ERROR: CHECKPOINT_DATABASE_URL must be set to a disposable loopback PostgreSQL 16 URL.")
try:
    parsed = urlsplit(dsn)
    params = conninfo_to_dict(dsn)
    if parsed.scheme not in ("postgres", "postgresql"):
        raise ValueError("unsupported scheme")
    validate_postgres_url(SecretStr(dsn))
except Exception:
    raise SystemExit(
        "ERROR: CHECKPOINT_DATABASE_URL must be a valid postgres:// or postgresql:// URL "
        "targeting an explicit loopback host, user, and database without hostaddr or service."
    )

host = params["host"].lower()
port = params.get("port") or "5432"
dbname = params["dbname"]
target = f"[{host}]:{port}/{dbname}" if ":" in host else f"{host}:{port}/{dbname}"

try:
    with psycopg.connect(dsn, connect_timeout=3, autocommit=True) as conn:
        conn.execute("SET statement_timeout = '3000ms'")
        conn.execute("SET default_transaction_read_only = on")
        row = conn.execute(
            """
            SELECT current_database(),
                   current_setting('server_version'),
                   current_setting('server_version_num')::int,
                   has_database_privilege(current_user, current_database(), 'CONNECT'),
                   has_database_privilege(current_user, current_database(), 'CREATE'),
                   (SELECT rolcreatedb OR rolsuper FROM pg_roles WHERE rolname = current_user),
                   (SELECT rolcreaterole OR rolsuper FROM pg_roles WHERE rolname = current_user),
                   (SELECT default_version FROM pg_available_extensions WHERE name = 'vector')
            """
        ).fetchone()
except Exception:
    raise SystemExit("ERROR: Could not connect to CHECKPOINT_DATABASE_URL or query PostgreSQL prerequisites.")

if row is None:
    raise SystemExit("ERROR: PostgreSQL prerequisite query returned no result.")

current_db, version_text, version_num, can_connect, can_create, can_createdb, can_createrole, vector_version = row
if version_num // 10000 != 16:
    raise SystemExit(f"ERROR: PostgreSQL major version 16 is required (found {version_text}).")
if not vector_version:
    raise SystemExit("ERROR: pgvector extension ('vector') is not available in the target PostgreSQL instance.")
if not (can_connect and can_create and can_createdb and can_createrole):
    raise SystemExit(
        "ERROR: Target PostgreSQL role lacks required disposable test privileges "
        "(CONNECT, CREATE, CREATEDB, CREATEROLE)."
    )

print(f"Database ready: {target} (db={current_db}, PostgreSQL {version_text}, pgvector {vector_version})")
PY

  run_isolated_env \
    CHECKPOINT_DATABASE_URL="$CHECKPOINT_DATABASE_URL" \
    UV_OFFLINE=1 \
    uv run --offline --no-sync --frozen python -c "$db_check_script"
}

check_embedding_cache() {
  local model_path=$1
  local manifest_path=$2
  local embed_check_script
  read -r -d '' embed_check_script <<'PY' || true
# check_embedding_cache
import os
from pathlib import Path

from api_debugger.cached_embedding import cached_artifact

model_path = Path(os.environ["EMBEDDING_MODEL_PATH"])
manifest_path = Path(os.environ["EMBEDDING_ARTIFACT_MANIFEST"])
try:
    root, manifest = cached_artifact(model_path, manifest_path)
except Exception:
    raise SystemExit(
        "ERROR: Embedding cache verification failed. Provision pinned artifacts explicitly with "
        "scripts/cache_embedding_model.py or verify EMBEDDING_MODEL_PATH and EMBEDDING_ARTIFACT_MANIFEST."
    )

print(
    f"Embedding cache ready: {manifest.model} revision {manifest.revision} "
    f"({len(manifest.files)} files verified at {root})"
)
PY

  run_isolated_env \
    EMBEDDING_MODEL_PATH="$model_path" \
    EMBEDDING_ARTIFACT_MANIFEST="$manifest_path" \
    HF_HUB_OFFLINE=1 \
    HF_HUB_DISABLE_TELEMETRY=1 \
    UV_OFFLINE=1 \
    uv run --offline --no-sync --frozen python -c "$embed_check_script"
}

run_integration() {
  local model_path=$1
  local manifest_path=$2

  require_tool pnpm
  require_tool uv

  if [[ -z ${CHECKPOINT_DATABASE_URL+x} || -z $CHECKPOINT_DATABASE_URL ]]; then
    die "CHECKPOINT_DATABASE_URL must be set to an already running disposable loopback PostgreSQL 16 URL."
  fi

  run_step "Verify disposable PostgreSQL 16 and pgvector (read-only)" \
    check_integration_database

  run_step "Verify pinned embedding cache integrity" \
    check_embedding_cache "$model_path" "$manifest_path"

  run_step "Build web console" \
    pnpm --dir web build

  run_step "Integration test suite" \
    run_isolated_env \
      CHECKPOINT_DATABASE_URL="$CHECKPOINT_DATABASE_URL" \
      EMBEDDING_MODEL_PATH="$model_path" \
      EMBEDDING_ARTIFACT_MANIFEST="$manifest_path" \
      HF_HUB_OFFLINE=1 \
      HF_HUB_DISABLE_TELEMETRY=1 \
      UV_OFFLINE=1 \
      uv run --offline --no-sync --frozen pytest -q -ra --tb=short -m integration

  printf '\nIntegration verification completed successfully.\n'
}

run_eval() {
  local model_path=$1
  local manifest_path=$2
  local output_dir=$3

  require_tool uv

  if [[ -z ${CHECKPOINT_DATABASE_URL+x} || -z $CHECKPOINT_DATABASE_URL ]]; then
    die "CHECKPOINT_DATABASE_URL must be set to an already running disposable loopback PostgreSQL 16 URL."
  fi

  local -a env_overrides=(
    CHECKPOINT_DATABASE_URL="$CHECKPOINT_DATABASE_URL"
    EMBEDDING_MODEL_PATH="$model_path"
    EMBEDDING_ARTIFACT_MANIFEST="$manifest_path"
    HF_HUB_OFFLINE=1
    HF_HUB_DISABLE_TELEMETRY=1
    UV_OFFLINE=1
    LANGGRAPH_STRICT_MSGPACK=true
  )
  if [[ -n $output_dir ]]; then
    env_overrides+=(EVAL_OUTPUT_DIR="$output_dir")
  fi

  run_isolated_env \
    "${env_overrides[@]}" \
    uv run --offline --no-sync --frozen python scripts/run_eval_gate.py
}

validate_e2e_env() {
  local mode_label=$1
  if [[ -z ${E2E_ALLOW_RESET+x} || $E2E_ALLOW_RESET != "1" ]]; then
    die "Refusing destructive managed-demo verification in '${mode_label}' mode without E2E_ALLOW_RESET=1. Run 'E2E_ALLOW_RESET=1 ./scripts/verify.sh ${mode_label}' to explicitly authorize resetting only api-debugger-managed-demo, or run 'pnpm --dir web test:e2e' for a non-destructive smoke check."
  fi
  if [[ -n ${E2E_BASE_URL+x} ]]; then
    case $E2E_BASE_URL in
      http://127.0.0.1:8000|http://127.0.0.1:8000/)
        ;;
      *)
        die "Refusing non-managed-demo target URL in E2E_BASE_URL. Expected http://127.0.0.1:8000 (loopback HTTP port 8000)."
        ;;
    esac
  fi
}

check_browser_prerequisites() {
  if [[ ! -d "${VERIFY_REPO_ROOT}/web/node_modules/@playwright/test" || ! -x "${VERIFY_REPO_ROOT}/web/node_modules/.bin/playwright" ]]; then
    die "Missing frontend Playwright dependencies in web/node_modules. Run 'pnpm --dir web install --frozen-lockfile' explicitly."
  fi

  local check_script output="" rc=0
  read -r -d '' check_script <<'JS' || true
// check_browser_prerequisites
import fs from "node:fs";
import { chromium } from "@playwright/test";

const executable = chromium.executablePath();
if (!executable || !fs.existsSync(executable)) {
  process.stderr.write("MISSING_CHROMIUM_BINARY\n");
  process.exit(10);
}
try {
  fs.accessSync(executable, fs.constants.X_OK);
} catch {
  process.stderr.write("CHROMIUM_NOT_EXECUTABLE\n");
  process.exit(11);
}
let browser;
try {
  browser = await chromium.launch({ headless: true });
} catch (err) {
  const msg = err instanceof Error ? err.message : String(err);
  if (/error while loading shared libraries|libnspr4|libnss3|libasound|libgbm|Host system is missing dependencies/i.test(msg)) {
    process.stderr.write("MISSING_CHROMIUM_LIBS\n");
    process.exit(12);
  }
  process.stderr.write("CHROMIUM_LAUNCH_FAILED\n");
  process.exit(13);
} finally {
  if (browser) {
    await browser.close().catch(() => undefined);
  }
}
process.stdout.write("Chromium prerequisite ready.\n");
JS

  output=$(
    cd -- "${VERIFY_REPO_ROOT}/web"
    run_isolated_env node --input-type=module -e "$check_script" 2>&1
  ) || rc=$?
  if (( rc != 0 )); then
    case $output in
      *MISSING_CHROMIUM_BINARY*)
        die "Playwright Chromium binary is missing. Install it explicitly with: pnpm --dir web exec playwright install chromium"
        ;;
      *CHROMIUM_NOT_EXECUTABLE*)
        die "Playwright Chromium binary is not executable. Reinstall it explicitly with: pnpm --dir web exec playwright install chromium"
        ;;
      *MISSING_CHROMIUM_LIBS*)
        die "Playwright Chromium is missing required system libraries. On Ubuntu 24.04/WSL, install explicitly with: sudo apt-get update && sudo apt-get install -y libnspr4 libnss3 libasound2t64 (or sudo ./web/node_modules/.bin/playwright install-deps chromium)."
        ;;
      *)
        die "Playwright Chromium failed to launch cleanly. Verify Chromium installation (pnpm --dir web exec playwright install chromium) and system libraries (see docs/demo.md)."
        ;;
    esac
  fi
  printf '%s\n' "$output"
}

verify_managed_demo_status_ready() {
  local status_output=$1
  local line
  local -a required_lines=(
    "Status: ready"
    "project:    api-debugger-managed-demo"
    "ownership:  passed"
    "ports:      passed"
    "postgres:   running=true, db=passed"
    "mcp:        running=true, check=passed"
    "api:        running=true, ready=passed"
    "console_ui: passed"
    "worker:     running=true, ready=passed"
  )
  for line in "${required_lines[@]}"; do
    if [[ $status_output != *"$line"* ]]; then
      printf '%s\n' "$status_output" >&2
      die "Managed demo status did not satisfy required readiness checks (missing '${line}'). Inspect with './scripts/demo.sh status'."
    fi
  done
}

print_demo_recovery_guidance() {
  local status_output=$1
  printf '%s\n' "$status_output" >&2
  if [[ $status_output == *worker_image_mismatch* ]]; then
    printf 'Recovery: Existing managed demo containers do not match the current api-debugger:managed-demo image. Inspect with ./scripts/demo.sh status, confirm no active work remains, and run ./scripts/demo.sh reset manually if appropriate.\n' >&2
  elif [[ $status_output == *"ownership: failed"* || $status_output == *"ports: failed"* || $status_output == *Conflicting* ]]; then
    printf 'Recovery: Resolve the conflicting or foreign resource manually. Do not run broad Docker cleanup or stop QA PostgreSQL resources on port 55432.\n' >&2
  elif [[ $status_output == *"Status: stopped"* ]]; then
    printf 'Recovery: Existing managed demo is stopped and was not auto-started. Start it explicitly with ./scripts/demo.sh up, or inspect and run ./scripts/demo.sh reset manually if image/state is stale.\n' >&2
  else
    printf 'Recovery: Inspect with ./scripts/demo.sh status and see docs/demo.md#managed-demo-lifecycle-and-troubleshooting.\n' >&2
  fi
}

ensure_managed_demo_ready() {
  local demo_script="${VERIFY_REPO_ROOT}/scripts/demo.sh"
  [[ -x $demo_script ]] || die "Managed demo script is missing or not executable: ${demo_script}"

  local status_out="" status_rc=0
  status_out=$(run_isolated_env "$demo_script" status 2>&1) || status_rc=$?

  if (( status_rc == 0 )); then
    verify_managed_demo_status_ready "$status_out"
    printf 'Reusing pre-existing ready managed demo (will remain running after verification).\n'
    return 0
  fi

  if (( status_rc == 3 )); then
    printf 'Managed demo is absent; attempting isolated startup with ./scripts/demo.sh up.\n'
    ensure_temp_dir
    DEMO_STARTUP_OUTCOME_FILE=$(mktemp "${VERIFY_TMP_DIR}/demo-startup.XXXXXX")
    local up_rc=0
    run_isolated_env \
      DEMO_STARTUP_OUTCOME_FILE="$DEMO_STARTUP_OUTCOME_FILE" \
      "$demo_script" up || up_rc=$?
    local outcome=""
    if [[ -f $DEMO_STARTUP_OUTCOME_FILE && ! -L $DEMO_STARTUP_OUTCOME_FILE ]]; then
      outcome=$(cat -- "$DEMO_STARTUP_OUTCOME_FILE" 2>/dev/null || true)
    fi
    if (( up_rc != 0 )); then
      if [[ $outcome == "starting_from_absent" ]]; then
        printf 'Note: Managed demo startup failed after beginning from an absent state; leaving any partially created resources intact for inspection. Inspect with ./scripts/demo.sh status.\n' >&2
      else
        printf 'Note: Managed demo startup failed before ownership was established; not running ./scripts/demo.sh down.\n' >&2
      fi
      exit "$up_rc"
    fi
    if [[ $outcome == "started_from_absent" ]]; then
      DEMO_STARTED_BY_VERIFY=1
      printf 'Managed demo started from an absent state by this run (will stop via ./scripts/demo.sh down after verification).\n'
    elif [[ $outcome == "reused_existing" ]]; then
      printf 'Managed demo already existed or became ready concurrently; leaving it running after verification.\n'
    elif [[ $outcome == "preexisting_resources" ]]; then
      printf 'Managed demo used pre-existing resources; leaving it running after verification.\n'
    else
      printf 'Managed demo startup ownership was not confirmed as created by this run; leaving it running after verification.\n'
    fi
    status_out=""
    status_rc=0
    status_out=$(run_isolated_env "$demo_script" status 2>&1) || status_rc=$?
    if (( status_rc != 0 )); then
      print_demo_recovery_guidance "$status_out"
      die "Managed demo failed readiness verification after startup (status exit ${status_rc})."
    fi
    verify_managed_demo_status_ready "$status_out"
    return 0
  fi

  print_demo_recovery_guidance "$status_out"
  die "Managed demo is not in a reusable ready state (status exit ${status_rc}). Refusing to auto-reset or overwrite pre-existing resources."
}

run_browser() {
  local mode_label=${1:-browser}
  validate_e2e_env "$mode_label"

  require_tool uv
  require_tool pnpm
  require_tool node
  require_tool jq
  require_tool curl
  require_tool docker
  require_tool flock

  run_step "Verify Playwright and Chromium prerequisites" \
    check_browser_prerequisites

  run_step "E2E TypeScript check" \
    run_isolated_env pnpm --dir web typecheck:e2e

  run_step "Recorder regression tests" \
    run_isolated_env node --test web/e2e/capture-media.test.mjs

  run_step "Verify or start isolated managed demo" \
    ensure_managed_demo_ready

  run_step "Playwright browser acceptance suite" \
    run_isolated_env \
      E2E_ALLOW_RESET=1 \
      E2E_BASE_URL="$DEMO_EXPECTED_URL" \
      pnpm --dir web test:e2e:reset

  # Complete required teardown before announcing success so teardown failures
  # exit nonzero without printing a false success message.
  cleanup_started_demo 0

  printf '\nBrowser verification completed successfully.\n'
}

run_all() {
  local diff_mode=$1
  local base_set=$2
  local base_raw=$3
  local head_set=$4
  local head_raw=$5
  local model_path=$6
  local manifest_path=$7
  local eval_output_dir=$8

  require_tool pnpm
  require_tool uv
  require_tool git
  require_tool node
  require_tool jq
  require_tool curl
  require_tool docker
  require_tool flock

  CURRENT_STAGE="offline"
  printf '\n==== Stage 1/4: offline ====\n'
  run_offline "$diff_mode" "$base_set" "$base_raw" "$head_set" "$head_raw"

  CURRENT_STAGE="integration"
  printf '\n==== Stage 2/4: integration ====\n'
  run_integration "$model_path" "$manifest_path"

  CURRENT_STAGE="eval"
  printf '\n==== Stage 3/4: eval ====\n'
  run_eval "$model_path" "$manifest_path" "$eval_output_dir"

  CURRENT_STAGE="browser"
  printf '\n==== Stage 4/4: browser ====\n'
  run_browser "all"

  CURRENT_STAGE=""
  printf '\nAll verification stages completed successfully (offline, integration, eval, browser).\n'
}

resolve_service_paths() {
  local mode=$1
  local orig_pwd=$2
  local repo_root=$3

  if [[ -n ${EMBEDDING_MODEL_PATH+x} ]]; then
    [[ -n $EMBEDDING_MODEL_PATH ]] || die "EMBEDDING_MODEL_PATH must not be empty."
    if [[ $EMBEDDING_MODEL_PATH == /* ]]; then
      RESOLVED_MODEL_PATH=$EMBEDDING_MODEL_PATH
    else
      RESOLVED_MODEL_PATH="${orig_pwd}/${EMBEDDING_MODEL_PATH}"
    fi
  else
    RESOLVED_MODEL_PATH="${repo_root}/.cache/embedding-model"
  fi

  if [[ -n ${EMBEDDING_ARTIFACT_MANIFEST+x} ]]; then
    [[ -n $EMBEDDING_ARTIFACT_MANIFEST ]] || die "EMBEDDING_ARTIFACT_MANIFEST must not be empty."
    if [[ $EMBEDDING_ARTIFACT_MANIFEST == /* ]]; then
      RESOLVED_MANIFEST_PATH=$EMBEDDING_ARTIFACT_MANIFEST
    else
      RESOLVED_MANIFEST_PATH="${orig_pwd}/${EMBEDDING_ARTIFACT_MANIFEST}"
    fi
  else
    RESOLVED_MANIFEST_PATH="${repo_root}/knowledge/embedding-manifest.json"
  fi

  RESOLVED_EVAL_OUTPUT_DIR=""
  if [[ ( $mode == eval || $mode == all ) && -n ${EVAL_OUTPUT_DIR+x} ]]; then
    [[ -n $EVAL_OUTPUT_DIR ]] || die "EVAL_OUTPUT_DIR must not be empty."
    if [[ $EVAL_OUTPUT_DIR == /* ]]; then
      RESOLVED_EVAL_OUTPUT_DIR=$EVAL_OUTPUT_DIR
    else
      RESOLVED_EVAL_OUTPUT_DIR="${orig_pwd}/${EVAL_OUTPUT_DIR}"
    fi
  fi
}

validate_diff_options() {
  local diff_mode_set=$1
  local diff_mode=$2
  local diff_base_set=$3
  local diff_head_set=$4

  if (( ! diff_mode_set )); then
    if (( diff_base_set )); then
      RESOLVED_DIFF_MODE="range"
    else
      RESOLVED_DIFF_MODE="worktree"
    fi
  else
    RESOLVED_DIFF_MODE=$diff_mode
  fi

  case $RESOLVED_DIFF_MODE in
    worktree)
      if (( diff_base_set )); then
        usage_error "--diff-mode worktree cannot be combined with --diff-base or VERIFY_DIFF_BASE."
      fi
      if (( diff_head_set )); then
        usage_error "--diff-head or VERIFY_DIFF_HEAD requires --diff-base or VERIFY_DIFF_BASE."
      fi
      ;;
    range|merge-base|push)
      ;;
    *)
      if [[ $RESOLVED_DIFF_MODE =~ ^[A-Za-z0-9_-]{1,32}$ ]]; then
        usage_error "Unsupported diff mode '${RESOLVED_DIFF_MODE}'. Expected: worktree, range, merge-base, or push."
      fi
      usage_error "Unsupported diff mode. Expected: worktree, range, merge-base, or push."
      ;;
  esac
}

main() {
  local mode=""
  local diff_cli_set=0
  local diff_base_set=0
  local diff_base=""
  local diff_head_set=0
  local diff_head=""
  local diff_mode_set=0
  local diff_mode=""

  if [[ -n ${VERIFY_DIFF_BASE+x} ]]; then
    diff_base_set=1
    diff_base=$VERIFY_DIFF_BASE
  fi
  if [[ -n ${VERIFY_DIFF_HEAD+x} ]]; then
    diff_head_set=1
    diff_head=$VERIFY_DIFF_HEAD
  fi
  if [[ -n ${VERIFY_DIFF_MODE+x} ]]; then
    diff_mode_set=1
    diff_mode=$VERIFY_DIFF_MODE
  fi

  while (( $# > 0 )); do
    case $1 in
      -h|--help)
        usage
        exit 0
        ;;
      --diff-base)
        (( $# >= 2 )) || usage_error "--diff-base requires a revision argument."
        diff_cli_set=1
        diff_base_set=1
        diff_base=$2
        shift 2
        ;;
      --diff-head)
        (( $# >= 2 )) || usage_error "--diff-head requires a revision argument."
        diff_cli_set=1
        diff_head_set=1
        diff_head=$2
        shift 2
        ;;
      --diff-mode)
        (( $# >= 2 )) || usage_error "--diff-mode requires a mode argument."
        diff_cli_set=1
        diff_mode_set=1
        diff_mode=$2
        shift 2
        ;;
      --)
        shift
        break
        ;;
      -*)
        usage_error "Unknown option."
        ;;
      *)
        [[ -z $mode ]] || usage_error "Expected a single mode argument."
        mode=$1
        shift
        ;;
    esac
  done

  while (( $# > 0 )); do
    [[ -z $mode ]] || usage_error "Expected a single mode argument."
    mode=$1
    shift
  done

  [[ -n $mode ]] || usage_error "Missing mode argument."

  if [[ $mode != offline && $mode != integration && $mode != eval && $mode != browser && $mode != all ]]; then
    if [[ $mode =~ ^[A-Za-z0-9_.-]{1,32}$ ]]; then
      usage_error "Unsupported mode '${mode}' (supported: offline, integration, eval, browser, all)."
    fi
    usage_error "Unsupported mode (supported: offline, integration, eval, browser, all)."
  fi

  local orig_pwd repo_root
  orig_pwd=$(pwd -P)
  repo_root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
  VERIFY_REPO_ROOT=$repo_root

  local RESOLVED_MODEL_PATH="" RESOLVED_MANIFEST_PATH="" RESOLVED_EVAL_OUTPUT_DIR="" RESOLVED_DIFF_MODE=""

  case $mode in
    offline)
      validate_diff_options "$diff_mode_set" "$diff_mode" "$diff_base_set" "$diff_head_set"
      cd -- "$repo_root"
      printf 'Running verification mode: %s\n' "$mode"
      run_offline "$RESOLVED_DIFF_MODE" "$diff_base_set" "$diff_base" "$diff_head_set" "$diff_head"
      ;;
    integration|eval)
      if (( diff_cli_set )); then
        usage_error "--diff-base, --diff-head, and --diff-mode are only supported in offline and all modes."
      fi
      resolve_service_paths "$mode" "$orig_pwd" "$repo_root"
      cd -- "$repo_root"
      printf 'Running verification mode: %s\n' "$mode"
      if [[ $mode == integration ]]; then
        run_integration "$RESOLVED_MODEL_PATH" "$RESOLVED_MANIFEST_PATH"
      else
        run_eval "$RESOLVED_MODEL_PATH" "$RESOLVED_MANIFEST_PATH" "$RESOLVED_EVAL_OUTPUT_DIR"
      fi
      ;;
    browser)
      if (( diff_cli_set )); then
        usage_error "--diff-base, --diff-head, and --diff-mode are only supported in offline and all modes."
      fi
      validate_e2e_env "browser"
      cd -- "$repo_root"
      printf 'Running verification mode: %s\n' "$mode"
      run_browser "browser"
      ;;
    all)
      validate_diff_options "$diff_mode_set" "$diff_mode" "$diff_base_set" "$diff_head_set"
      validate_e2e_env "all"
      if [[ -z ${CHECKPOINT_DATABASE_URL+x} || -z $CHECKPOINT_DATABASE_URL ]]; then
        die "CHECKPOINT_DATABASE_URL must be set to an already running disposable loopback PostgreSQL 16 URL."
      fi
      resolve_service_paths "all" "$orig_pwd" "$repo_root"
      cd -- "$repo_root"
      printf 'Running verification mode: %s\n' "$mode"
      run_all \
        "$RESOLVED_DIFF_MODE" "$diff_base_set" "$diff_base" "$diff_head_set" "$diff_head" \
        "$RESOLVED_MODEL_PATH" "$RESOLVED_MANIFEST_PATH" "$RESOLVED_EVAL_OUTPUT_DIR"
      ;;
  esac
}

main "$@"
