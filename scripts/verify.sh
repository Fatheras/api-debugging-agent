#!/usr/bin/env bash
set -euo pipefail
umask 077

VERIFY_TMP_DIR=""

cleanup() {
  if [[ -n $VERIFY_TMP_DIR && -d $VERIFY_TMP_DIR ]]; then
    rm -rf -- "$VERIFY_TMP_DIR"
  fi
}
trap cleanup EXIT

ensure_temp_dir() {
  if [[ -z $VERIFY_TMP_DIR ]]; then
    VERIFY_TMP_DIR=$(mktemp -d "${TMPDIR:-/tmp}/api-debugger-verify.XXXXXXXX")
  fi
}

usage() {
  cat <<'EOF'
Usage: verify.sh [--diff-base <rev>] [--diff-head <rev>] [--diff-mode <mode>] offline
       verify.sh -h | --help

Run shared repository verification checks from the repository root without
installing or upgrading dependencies.

Modes:
  offline              Build the web console, run deterministic preflight,
                       validate the evaluation manifest, run pytest (-m offline),
                       run configured and explicit Pyright checks, and verify
                       Git whitespace integrity.

Options:
  --diff-base <rev>    Compare committed changes from <rev> to --diff-head
                       (defaults to HEAD). May also be set via VERIFY_DIFF_BASE.
  --diff-head <rev>    Target commit for committed-range whitespace checks
                       (defaults to HEAD). May also be set via VERIFY_DIFF_HEAD.
  --diff-mode <mode>   Whitespace mode: worktree (default without --diff-base),
                       range (default with --diff-base), merge-base, or push.
                       May also be set via VERIFY_DIFF_MODE.
  -h, --help           Show this help message and exit.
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

main() {
  local mode=""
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
        diff_base_set=1
        diff_base=$2
        shift 2
        ;;
      --diff-head)
        (( $# >= 2 )) || usage_error "--diff-head requires a revision argument."
        diff_head_set=1
        diff_head=$2
        shift 2
        ;;
      --diff-mode)
        (( $# >= 2 )) || usage_error "--diff-mode requires a mode argument."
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

  if [[ $mode != offline ]]; then
    if [[ $mode =~ ^[A-Za-z0-9_.-]{1,32}$ ]]; then
      usage_error "Unsupported mode '${mode}' (currently supported: offline)."
    fi
    usage_error "Unsupported mode (currently supported: offline)."
  fi

  if (( ! diff_mode_set )); then
    if (( diff_base_set )); then
      diff_mode="range"
    else
      diff_mode="worktree"
    fi
  fi

  case $diff_mode in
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
      if [[ $diff_mode =~ ^[A-Za-z0-9_-]{1,32}$ ]]; then
        usage_error "Unsupported diff mode '${diff_mode}'. Expected: worktree, range, merge-base, or push."
      fi
      usage_error "Unsupported diff mode. Expected: worktree, range, merge-base, or push."
      ;;
  esac

  local repo_root
  repo_root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
  cd -- "$repo_root"

  printf 'Running verification mode: %s\n' "$mode"
  run_offline "$diff_mode" "$diff_base_set" "$diff_base" "$diff_head_set" "$diff_head"
}

main "$@"
