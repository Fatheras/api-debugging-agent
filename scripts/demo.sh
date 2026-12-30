#!/usr/bin/env bash
set -euo pipefail
umask 077

readonly DEMO_PROJECT="api-debugger-managed-demo"
readonly DEMO_IMAGE="api-debugger:managed-demo"
readonly DEMO_VOLUME="api-debugger-managed-demo_checkpoint-postgres"
readonly DEMO_NETWORK="api-debugger-managed-demo_default"
readonly DEMO_LABEL_KEY="com.api-debugger.demo.managed"
readonly DEMO_LABEL_PROJECT_KEY="com.api-debugger.demo.project"
readonly DEMO_DB_USER="checkpoint"
readonly DEMO_DB_NAME="checkpoint_probe"
readonly DEMO_RUNTIME_ROLE="app_runtime"
readonly DEMO_INTEGRATION_REF="lab-demo"
readonly DEMO_FIXTURE="events"
readonly DEMO_SCOPE="primary"
readonly DEMO_REQUIRED_VERSION="v1"
readonly DEMO_EXPECTED_EVENT="customer.updated"
readonly DEMO_INITIAL_EVENT="customer.created"
readonly DEMO_API_HOST="127.0.0.1"
readonly DEMO_API_PORT="8000"
readonly DEMO_CONSOLE_URL="http://127.0.0.1:8000/"
readonly DEMO_POLL_INTERVAL="0.2"
readonly DEMO_MIN_COMPOSE_VERSION="2.24.4"
readonly DEMO_DB_TIMEOUT_SECONDS=60
readonly DEMO_READY_TIMEOUT_SECONDS=90
readonly DEMO_STOP_TIMEOUT_SECONDS=30
readonly DEMO_STATE_SCHEMA_VERSION=1
readonly DEMO_MIN_CHECKPOINT_SCHEMA_VERSION=9

REPO_ROOT=""
STATE_DIR=""
STATE_FILE=""
LOCK_FILE=""
LOCK_FD=""

DEMO_PG_PASSWORD=""
DEMO_APP_RUNTIME_PASSWORD=""
DEMO_MCP_CREDENTIAL=""
DEMO_OPERATOR_CREDENTIAL=""
DEMO_CORPUS_SNAPSHOT_ID=""

OWNED_CONTAINER_IDS=()
OWNED_SERVICES_JSON="[]"
VOLUME_EXISTS=0
NETWORK_EXISTS=0
DEMO_VOLUME_CREATED_AT=""
DEMO_VOLUME_MOUNTPOINT=""
OWNERSHIP_ERROR=""
PORT_ISOLATION_ERROR=""
WORKER_STOP_ERROR=""

# Track prior running services during reset so refusals restore availability.
RESET_PRIOR_POSTGRES=0
RESET_PRIOR_MCP=0
RESET_PRIOR_API=0
RESET_PRIOR_WORKER=0
RESET_IN_PROGRESS=0
RESET_COMMITTED=0

cleanup() {
  local rc=$?
  if (( RESET_IN_PROGRESS && ! RESET_COMMITTED )); then
    set +e
    restore_prior_services_after_reset_abort
    set -e
  fi
  if [[ -n $LOCK_FD ]]; then
    exec {LOCK_FD}>&- || true
  fi
  exit "$rc"
}
trap cleanup EXIT

usage() {
  cat <<'EOF'
Usage: demo.sh <command>
       demo.sh -h | --help

Manage the isolated local stub webhook demo (Compose project:
api-debugger-managed-demo, image: api-debugger:managed-demo, console URL:
http://127.0.0.1:8000/).

Commands:
  up       Prepare prerequisites, build/start the isolated stub demo stack,
           initialize PostgreSQL/corpus/seed only when absent, verify readiness
           independently (including worker startup), and print access details.
           Repeated invocations and down/up preserve existing demo state.
  status   Read-only check of ownership, port isolation, PostgreSQL, MCP,
           API /health/ready, production console HTML/JS asset, and worker
           startup readiness. Never installs packages, builds images, creates
           files, starts services, or modifies state.
           Exit codes: 0 ready, 3 absent, 1 unhealthy/stopped/conflict.
  reset    DESTRUCTIVE (demo database only): discard existing demo history and
           restore a fresh broken lab-demo seed at sequence 1
           (customer.created). Verifies exclusive demo ownership, stops API
           and worker before checking app.jobs/app.operations, refuses active,
           queued, claimed, or unfinished operations, removes only the verified
           demo database volume, and restarts/verifies a fresh demo.
           Idle runs waiting for clarification or review are discarded.
  down     Stop and remove only owned demo containers and network. Preserves
           the persistent demo database volume, local credentials, image tag,
           and embedding cache.

Options:
  -h, --help   Show this help message and exit.

Requirements:
  Bash, Docker with Compose v2.24.4+, uv, jq, curl, flock.
  First startup may download Python dependencies, embedding model files, and
  Docker base layers. Subsequent startups reuse valid local caches.
  Uses AGENT_MODE=stub with scripted Gemini transport (no cloud credentials
  or paid model requests).
EOF
}

log() {
  printf '%s\n' "$*"
}

warn() {
  printf 'WARNING: %s\n' "$*" >&2
}

die() {
  printf 'ERROR: %s\n' "$(sanitize_text "$*")" >&2
  exit 1
}

usage_error() {
  printf 'ERROR: %s\n\n' "$*" >&2
  usage >&2
  exit 2
}

sanitize_text() {
  local text=$1
  local secret
  for secret in "$DEMO_PG_PASSWORD" "$DEMO_APP_RUNTIME_PASSWORD" "$DEMO_MCP_CREDENTIAL" "$DEMO_OPERATOR_CREDENTIAL"; do
    if [[ -n $secret ]]; then
      text=${text//"$secret"/<redacted>}
    fi
  done
  printf '%s' "$text"
}

require_tool() {
  command -v "$1" >/dev/null 2>&1 || die "Required tool not found on PATH: $1"
}

token_instruction() {
  local current_pwd rel_or_abs
  current_pwd=$(pwd -P)
  if [[ $current_pwd == "$REPO_ROOT" ]]; then
    rel_or_abs=".cache/managed-demo/state.json"
  else
    rel_or_abs="${STATE_FILE}"
  fi
  printf "jq -er '.app_operator_credential' '%s'" "$rel_or_abs"
}

# Execute a command in a subshell whose environment is filtered to an explicit
# safe allowlist so inherited COMPOSE_*, database, credential, port, model,
# artifact, and corpus settings cannot leak into child commands. Optional
# NAME=VALUE pairs before '--' are exported inside the subshell only (never
# passed in process argv).
run_clean_env() {
  local -a extra_env=()
  while (( $# > 0 )); do
    if [[ $1 == "--" ]]; then
      shift
      break
    fi
    if [[ $1 == *=* && ${1%%=*} =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]]; then
      extra_env+=("$1")
      shift
    else
      break
    fi
  done
  (
    local var
    while IFS= read -r var; do
      case $var in
        PATH|HOME|TMPDIR|USER|LOGNAME|TERM|LANG|LC_ALL|LC_CTYPE|XDG_RUNTIME_DIR|XDG_CACHE_HOME|DOCKER_HOST|DOCKER_CONTEXT|DOCKER_CONFIG|DOCKER_CERT_PATH|DOCKER_TLS_VERIFY|WSL_DISTRO_NAME|WSL_INTEROP)
          ;;
        *)
          unset "$var" 2>/dev/null || true
          ;;
      esac
    done < <(compgen -e)
    local kv
    for kv in "${extra_env[@]}"; do
      export "${kv?}"
    done
    "$@"
  )
}

run_docker() {
  run_clean_env -- docker "$@"
}

# Run repository-dependent uv commands anchored to REPO_ROOT so invoking
# demo.sh from another directory (even one containing another pyproject.toml)
# never selects the wrong project or reads caller-relative paths.
run_repo_uv() {
  local -a extra_env=()
  while (( $# > 0 )); do
    if [[ $1 == "--" ]]; then
      shift
      break
    fi
    if [[ $1 == *=* && ${1%%=*} =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]]; then
      extra_env+=("$1")
      shift
    else
      break
    fi
  done
  (
    cd -- "$REPO_ROOT"
    run_clean_env "${extra_env[@]}" -- "$@"
  )
}

run_compose() {
  local -a extra_env=()
  while (( $# > 0 )); do
    if [[ $1 == "--" ]]; then
      shift
      break
    fi
    if [[ $1 == *=* && ${1%%=*} =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]]; then
      extra_env+=("$1")
      shift
    else
      break
    fi
  done
  run_clean_env \
    "${extra_env[@]}" \
    -- \
    docker compose \
      --env-file /dev/null \
      --project-name "$DEMO_PROJECT" \
      --project-directory "$REPO_ROOT" \
      -f "${REPO_ROOT}/compose.yaml" \
      -f "${REPO_ROOT}/compose.smoke.yaml" \
      -f "${REPO_ROOT}/compose.demo.yaml" \
      "$@"
}

run_compose_with_runtime_env() {
  local -a env_vars=(
    "DEMO_POSTGRES_PASSWORD=${DEMO_PG_PASSWORD}"
    "APP_RUNTIME_PASSWORD=${DEMO_APP_RUNTIME_PASSWORD}"
    "MCP_SERVICE_CREDENTIAL=${DEMO_MCP_CREDENTIAL}"
    "APP_OPERATOR_CREDENTIAL=${DEMO_OPERATOR_CREDENTIAL}"
    "APP_OPERATOR_ID=local-operator"
    "CORPUS_SNAPSHOT_ID=${DEMO_CORPUS_SNAPSHOT_ID}"
  )
  run_compose "${env_vars[@]}" -- "$@"
}

run_compose_with_owner_env() {
  local owner_url="postgresql://${DEMO_DB_USER}:${DEMO_PG_PASSWORD}@postgres:5432/${DEMO_DB_NAME}"
  local -a env_vars=(
    "DEMO_POSTGRES_PASSWORD=${DEMO_PG_PASSWORD}"
    "OPERATOR_DATABASE_URL=${owner_url}"
    "CORPUS_DATABASE_URL=${owner_url}"
    "APP_RUNTIME_PASSWORD=${DEMO_APP_RUNTIME_PASSWORD}"
    "MCP_SERVICE_CREDENTIAL=${DEMO_MCP_CREDENTIAL}"
    "APP_OPERATOR_CREDENTIAL=${DEMO_OPERATOR_CREDENTIAL}"
    "APP_OPERATOR_ID=local-operator"
    "CORPUS_SNAPSHOT_ID=${DEMO_CORPUS_SNAPSHOT_ID}"
  )
  run_compose "${env_vars[@]}" -- "$@"
}

check_compose_version() {
  local raw ver
  raw=$(run_docker compose version --short 2>/dev/null) || \
    die "Docker Compose v${DEMO_MIN_COMPOSE_VERSION}+ is required (failed to query version)."
  ver=${raw#v}
  if [[ ! $ver =~ ^[0-9]+\.[0-9]+\.[0-9]+ ]]; then
    die "Could not parse Docker Compose version; v${DEMO_MIN_COMPOSE_VERSION}+ is required."
  fi
  local core=${BASH_REMATCH[0]}
  local cur_maj cur_min cur_pat req_maj req_min req_pat
  IFS=. read -r cur_maj cur_min cur_pat <<<"$core"
  IFS=. read -r req_maj req_min req_pat <<<"$DEMO_MIN_COMPOSE_VERSION"
  if (( 10#$cur_maj < 10#$req_maj )) || \
     (( 10#$cur_maj == 10#$req_maj && 10#$cur_min < 10#$req_min )) || \
     (( 10#$cur_maj == 10#$req_maj && 10#$cur_min == 10#$req_min && 10#$cur_pat < 10#$req_pat )); then
    die "Docker Compose v${DEMO_MIN_COMPOSE_VERSION}+ is required for !reset/!override merge tags (found v${core})."
  fi
}

check_docker_available() {
  run_docker version >/dev/null 2>&1 || \
    die "Docker daemon is unavailable. Start Docker (or Docker Desktop with WSL integration) and retry."
  check_compose_version
}

acquire_lock() {
  mkdir -p -- "$STATE_DIR"
  chmod 700 "$STATE_DIR"
  exec {LOCK_FD}>"$LOCK_FILE"
  chmod 600 "$LOCK_FILE"
  if ! flock -n "$LOCK_FD"; then
    die "Another managed demo lifecycle command is already running. Wait for it to finish and retry."
  fi
}

valid_secret_value() {
  [[ $1 =~ ^[A-Za-z0-9_-]{24,256}$ ]]
}

valid_snapshot_id() {
  [[ $1 =~ ^[a-f0-9]{64}$ ]]
}

load_state_file() {
  local allow_missing=${1:-0}
  DEMO_PG_PASSWORD=""
  DEMO_APP_RUNTIME_PASSWORD=""
  DEMO_MCP_CREDENTIAL=""
  DEMO_OPERATOR_CREDENTIAL=""
  DEMO_CORPUS_SNAPSHOT_ID=""

  if [[ ! -e $STATE_FILE && ! -L $STATE_FILE ]]; then
    if (( allow_missing )); then
      return 1
    fi
    die "Local demo state file is missing (${STATE_FILE})."
  fi
  if [[ -L $STATE_FILE || ! -f $STATE_FILE ]]; then
    die "Local demo state file is invalid or a symlink; refusing to continue."
  fi

  local parsed
  if ! parsed=$(jq -er \
    --arg project "$DEMO_PROJECT" \
    --argjson schema "$DEMO_STATE_SCHEMA_VERSION" \
    '
    if type != "object" then error("not_object")
    elif .schema_version != $schema then error("bad_schema")
    elif .project != $project then error("bad_project")
    else
      [
        (.postgres_owner_password // ""),
        (.app_runtime_password // ""),
        (.mcp_service_credential // ""),
        (.app_operator_credential // ""),
        (.corpus_snapshot_id // "")
      ]
      | map(if type != "string" then error("bad_type") else . end)
      | @tsv
    end
    ' "$STATE_FILE" 2>/dev/null); then
    die "Local demo state file is corrupted or incompatible; refusing to continue."
  fi

  IFS=$'\t' read -r \
    DEMO_PG_PASSWORD \
    DEMO_APP_RUNTIME_PASSWORD \
    DEMO_MCP_CREDENTIAL \
    DEMO_OPERATOR_CREDENTIAL \
    DEMO_CORPUS_SNAPSHOT_ID <<<"$parsed"

  valid_secret_value "$DEMO_PG_PASSWORD" || die "Invalid postgres credential in local demo state."
  valid_secret_value "$DEMO_APP_RUNTIME_PASSWORD" || die "Invalid runtime credential in local demo state."
  valid_secret_value "$DEMO_MCP_CREDENTIAL" || die "Invalid MCP credential in local demo state."
  valid_secret_value "$DEMO_OPERATOR_CREDENTIAL" || die "Invalid operator credential in local demo state."

  if [[ $DEMO_PG_PASSWORD == "$DEMO_APP_RUNTIME_PASSWORD" || \
        $DEMO_PG_PASSWORD == "$DEMO_MCP_CREDENTIAL" || \
        $DEMO_PG_PASSWORD == "$DEMO_OPERATOR_CREDENTIAL" || \
        $DEMO_APP_RUNTIME_PASSWORD == "$DEMO_MCP_CREDENTIAL" || \
        $DEMO_APP_RUNTIME_PASSWORD == "$DEMO_OPERATOR_CREDENTIAL" || \
        $DEMO_MCP_CREDENTIAL == "$DEMO_OPERATOR_CREDENTIAL" ]]; then
    die "Local demo credentials must be pairwise distinct."
  fi
  if [[ -n $DEMO_CORPUS_SNAPSHOT_ID ]] && ! valid_snapshot_id "$DEMO_CORPUS_SNAPSHOT_ID"; then
    die "Invalid corpus_snapshot_id in local demo state."
  fi
  return 0
}

write_state_file() {
  mkdir -p -- "$STATE_DIR"
  chmod 700 "$STATE_DIR"
  if [[ -L $STATE_FILE ]]; then
    die "Local demo state path is a symlink; refusing to overwrite."
  fi
  local tmp
  tmp=$(mktemp "${STATE_DIR}/state.json.XXXXXXXX")
  chmod 600 "$tmp"
  # shellcheck disable=SC2016
  if ! run_clean_env \
    "DEMO_PG_PASSWORD=${DEMO_PG_PASSWORD}" \
    "DEMO_APP_RUNTIME_PASSWORD=${DEMO_APP_RUNTIME_PASSWORD}" \
    "DEMO_MCP_CREDENTIAL=${DEMO_MCP_CREDENTIAL}" \
    "DEMO_OPERATOR_CREDENTIAL=${DEMO_OPERATOR_CREDENTIAL}" \
    "DEMO_CORPUS_SNAPSHOT_ID=${DEMO_CORPUS_SNAPSHOT_ID}" \
    -- \
    jq -n \
      --arg project "$DEMO_PROJECT" \
      --argjson schema "$DEMO_STATE_SCHEMA_VERSION" \
      '{
        schema_version: $schema,
        project: $project,
        postgres_owner_password: env.DEMO_PG_PASSWORD,
        app_runtime_password: env.DEMO_APP_RUNTIME_PASSWORD,
        mcp_service_credential: env.DEMO_MCP_CREDENTIAL,
        app_operator_credential: env.DEMO_OPERATOR_CREDENTIAL,
        corpus_snapshot_id: (if env.DEMO_CORPUS_SNAPSHOT_ID == "" then null else env.DEMO_CORPUS_SNAPSHOT_ID end)
      }' >"$tmp"; then
    rm -f -- "$tmp"
    die "Failed to write local demo state file."
  fi
  mv -f -- "$tmp" "$STATE_FILE"
  chmod 600 "$STATE_FILE"
}

init_state_file() {
  if [[ -e $STATE_FILE || -L $STATE_FILE ]]; then
    load_state_file 0
    return 0
  fi
  if (( VOLUME_EXISTS || ${#OWNED_CONTAINER_IDS[@]} > 0 )); then
    die "Existing demo resources were found without ${STATE_FILE}. Refusing to regenerate credentials over existing state; restore the state file or inspect manually."
  fi
  local generated
  generated=$(run_repo_uv UV_OFFLINE=1 -- uv run --project "$REPO_ROOT" --offline --no-sync --frozen python -c '
import secrets
vals = []
while len(vals) < 4:
    cand = secrets.token_urlsafe(32)
    if cand not in vals:
        vals.append(cand)
print("\t".join(vals))
' 2>/dev/null) || die "Failed to generate disposable local demo credentials."

  IFS=$'\t' read -r \
    DEMO_PG_PASSWORD \
    DEMO_APP_RUNTIME_PASSWORD \
    DEMO_MCP_CREDENTIAL \
    DEMO_OPERATOR_CREDENTIAL <<<"$generated"
  DEMO_CORPUS_SNAPSHOT_ID=""

  valid_secret_value "$DEMO_PG_PASSWORD" || die "Generated postgres credential failed validation."
  valid_secret_value "$DEMO_APP_RUNTIME_PASSWORD" || die "Generated runtime credential failed validation."
  valid_secret_value "$DEMO_MCP_CREDENTIAL" || die "Generated MCP credential failed validation."
  valid_secret_value "$DEMO_OPERATOR_CREDENTIAL" || die "Generated operator credential failed validation."

  write_state_file
}

dedupe_lines() {
  awk 'NF && !seen[$0]++'
}

# Verify exact ownership of every container, network, and volume associated
# with the managed demo project name, label, or volume name. Never touches
# unrelated Compose projects, QA, or legacy resources.
inspect_and_verify_ownership() {
  local mode=${1:-strict} # strict (die on error) or probe (return nonzero, set OWNERSHIP_ERROR)
  local err_msg=""
  OWNERSHIP_ERROR=""
  OWNED_CONTAINER_IDS=()
  OWNED_SERVICES_JSON="[]"
  VOLUME_EXISTS=0
  NETWORK_EXISTS=0
  DEMO_VOLUME_CREATED_AT=""
  DEMO_VOLUME_MOUNTPOINT=""

  local label_cids name_cids all_cids
  if ! label_cids=$(run_docker ps -a --quiet --no-trunc --filter "label=com.docker.compose.project=${DEMO_PROJECT}" 2>/dev/null); then
    err_msg="Could not list Docker containers for ownership check."
  elif ! name_cids=$(run_docker ps -a --quiet --no-trunc --filter "name=^/${DEMO_PROJECT}-" 2>/dev/null); then
    err_msg="Could not list Docker containers by demo name prefix."
  fi

  if [[ -n $err_msg ]]; then
    if [[ $mode == probe ]]; then
      OWNERSHIP_ERROR=$err_msg
      return 1
    fi
    die "$err_msg"
  fi

  all_cids=$(printf '%s\n%s\n' "$label_cids" "$name_cids" | dedupe_lines)
  local -a cid_list=()
  local line
  while IFS= read -r line; do
    [[ -n $line ]] && cid_list+=("$line")
  done <<<"$all_cids"

  local containers_json="[]"
  if (( ${#cid_list[@]} > 0 )); then
    if ! containers_json=$(run_docker inspect -- "${cid_list[@]}" 2>/dev/null); then
      err_msg="Could not inspect candidate demo containers."
    elif ! OWNED_SERVICES_JSON=$(jq -e \
      --arg project "$DEMO_PROJECT" \
      --arg label_key "$DEMO_LABEL_KEY" \
      --arg proj_label_key "$DEMO_LABEL_PROJECT_KEY" \
      --arg repo_root "$REPO_ROOT" \
      --arg demo_vol "$DEMO_VOLUME" \
      --arg expected_cfg "${REPO_ROOT}/compose.yaml,${REPO_ROOT}/compose.smoke.yaml,${REPO_ROOT}/compose.demo.yaml" \
      '
      def allowed_services: ["postgres","mcp","api","worker","db-migrate","bootstrap-role","docs-index","seed-integration"];
      if type != "array" then error("bad_inspect") else . end
      | map(
          . as $c
          | ($c.Config.Labels // {}) as $labels
          | ($labels["com.docker.compose.project"] // "") as $proj
          | ($labels["com.docker.compose.service"] // "") as $svc
          | ($labels["com.docker.compose.project.working_dir"] // "") as $wd
          | ($labels["com.docker.compose.project.config_files"] // "") as $cfg
          | ($labels[$label_key] // "") as $managed
          | ($labels[$proj_label_key] // "") as $managed_proj
          | ($labels["com.docker.compose.oneoff"] // "False") as $oneoff
          | if $proj != $project then error("foreign_project_label")
            elif $managed != "true" or $managed_proj != $project then error("missing_demo_ownership_label")
            elif ($svc | IN(allowed_services[])) | not then error("unexpected_service")
            elif $wd != $repo_root then error("working_dir_mismatch")
            elif ($cfg != "" and $cfg != $expected_cfg) then error("config_files_mismatch")
            elif (any(($c.Mounts // [])[]; .Type == "volume" and .Name == $demo_vol) and $svc != "postgres") then error("unexpected_volume_mount_service")
            elif ($svc == "postgres" and (
              ([($c.Mounts // [])[] | select(.Destination == "/var/lib/postgresql/data")] as $dm
               | ($dm | length != 1) or ($dm[0].Type != "volume") or ($dm[0].Name != $demo_vol) or ($dm[0].RW == false))
              or ([($c.Mounts // [])[] | select(.Type == "volume" and .Name == $demo_vol)] as $vm
                  | ($vm | length != 1) or ($vm[0].Destination != "/var/lib/postgresql/data"))
            )) then error("postgres_data_mount_mismatch")
            else {
              id: $c.Id,
              service: $svc,
              oneoff: ($oneoff == "True"),
              running: ($c.State.Running == true),
              status: ($c.State.Status // "unknown"),
              started_at: ($c.State.StartedAt // ""),
              image: ($c.Image // "")
            }
            end
        )
      | (map(select(.oneoff | not)) | group_by(.service) | if any(length > 1) then error("duplicate_service_container") else . end) as $_
      | .
      ' <<<"$containers_json" 2>/dev/null); then
      err_msg="Conflicting, foreign, or unlabeled container found for project ${DEMO_PROJECT}."
    fi
  fi

  if [[ -n $err_msg ]]; then
    if [[ $mode == probe ]]; then
      OWNERSHIP_ERROR=$err_msg
      return 1
    fi
    die "$err_msg"
  fi

  # Extract verified IDs for subsequent volume/network membership checks.
  while IFS= read -r line; do
    [[ -n $line ]] && OWNED_CONTAINER_IDS+=("$line")
  done < <(jq -r '.[].id' <<<"$OWNED_SERVICES_JSON")

  local owned_ids_json
  owned_ids_json=$(jq -c '[.[].id]' <<<"$OWNED_SERVICES_JSON")

  # Verify volume ownership strictly.
  local vol_by_label vol_by_name all_vols
  if ! vol_by_label=$(run_docker volume ls --quiet --filter "label=com.docker.compose.project=${DEMO_PROJECT}" 2>/dev/null); then
    err_msg="Could not list Docker volumes for ownership check."
  elif ! vol_by_name=$(run_docker volume ls --quiet --filter "name=^${DEMO_VOLUME}$" 2>/dev/null); then
    err_msg="Could not inspect Docker volumes by demo volume name."
  fi

  if [[ -n $err_msg ]]; then
    if [[ $mode == probe ]]; then
      OWNERSHIP_ERROR=$err_msg
      return 1
    fi
    die "$err_msg"
  fi

  all_vols=$(printf '%s\n%s\n' "$vol_by_label" "$vol_by_name" | dedupe_lines)
  local vol_name
  while IFS= read -r vol_name; do
    [[ -n $vol_name ]] || continue
    if [[ $vol_name != "$DEMO_VOLUME" ]]; then
      err_msg="Unexpected volume labeled for demo project ${DEMO_PROJECT}."
      break
    fi
    VOLUME_EXISTS=1
  done <<<"$all_vols"

  if [[ -z $err_msg ]] && (( VOLUME_EXISTS )); then
    local vol_json
    if ! vol_json=$(run_docker volume inspect -- "$DEMO_VOLUME" 2>/dev/null); then
      err_msg="Could not inspect demo volume metadata."
    elif ! vol_meta=$(jq -er \
      --arg name "$DEMO_VOLUME" \
      --arg project "$DEMO_PROJECT" \
      --arg label_key "$DEMO_LABEL_KEY" \
      --arg proj_label_key "$DEMO_LABEL_PROJECT_KEY" \
      '
      if type != "array" or length != 1 then error("ambiguous_volume") else .[0] end
      | (.Labels // {}) as $labels
      | if .Name != $name then error("name_mismatch")
        elif ($labels["com.docker.compose.project"] // "") != $project then error("foreign_volume_project")
        elif ($labels["com.docker.compose.volume"] // "") != "checkpoint-postgres" then error("foreign_volume_key")
        elif ($labels[$label_key] // "") != "true" or ($labels[$proj_label_key] // "") != $project then error("missing_volume_ownership_label")
        else [(.CreatedAt // ""), (.Mountpoint // "")] | .[] end
      ' <<<"$vol_json" 2>/dev/null); then
      err_msg="Demo volume ${DEMO_VOLUME} lacks verified exclusive ownership labels."
    else
      local -a vol_meta_lines=()
      mapfile -t vol_meta_lines <<<"$vol_meta"
      if (( ${#vol_meta_lines[@]} != 2 )); then
        err_msg="Demo volume ${DEMO_VOLUME} metadata was incomplete."
      else
        DEMO_VOLUME_CREATED_AT=${vol_meta_lines[0]}
        DEMO_VOLUME_MOUNTPOINT=${vol_meta_lines[1]}
      fi
      local vol_users
      if [[ -z $err_msg ]]; then
        if ! vol_users=$(run_docker ps -a --quiet --no-trunc --filter "volume=${DEMO_VOLUME}" 2>/dev/null); then
          err_msg="Could not verify containers mounting demo volume."
        else
          local uid
          while IFS= read -r uid; do
            [[ -n $uid ]] || continue
            if ! jq -e --arg uid "$uid" \
              'any(.[]; .id == $uid and .service == "postgres")' \
              <<<"$OWNED_SERVICES_JSON" >/dev/null 2>&1; then
              err_msg="Demo volume ${DEMO_VOLUME} is referenced by an unexpected or foreign container."
              break
            fi
          done <<<"$vol_users"
        fi
      fi
    fi
  elif [[ -n $(get_service_container_id "postgres") ]]; then
    err_msg="Managed PostgreSQL container exists without verified demo volume ${DEMO_VOLUME}."
  fi

  if [[ -n $err_msg ]]; then
    if [[ $mode == probe ]]; then
      OWNERSHIP_ERROR=$err_msg
      return 1
    fi
    die "$err_msg"
  fi

  # Verify network ownership strictly.
  local net_by_label net_by_name all_nets
  if ! net_by_label=$(run_docker network ls --quiet --no-trunc --filter "label=com.docker.compose.project=${DEMO_PROJECT}" 2>/dev/null); then
    err_msg="Could not list Docker networks for ownership check."
  elif ! net_by_name=$(run_docker network ls --quiet --no-trunc --filter "name=^${DEMO_NETWORK}$" 2>/dev/null); then
    err_msg="Could not inspect Docker networks by demo network name."
  fi

  if [[ -n $err_msg ]]; then
    if [[ $mode == probe ]]; then
      OWNERSHIP_ERROR=$err_msg
      return 1
    fi
    die "$err_msg"
  fi

  all_nets=$(printf '%s\n%s\n' "$net_by_label" "$net_by_name" | dedupe_lines)
  local -a net_ids=()
  while IFS= read -r line; do
    [[ -n $line ]] && net_ids+=("$line")
  done <<<"$all_nets"

  if (( ${#net_ids[@]} > 0 )); then
    NETWORK_EXISTS=1
    local net_json
    if ! net_json=$(run_docker network inspect -- "${net_ids[@]}" 2>/dev/null); then
      err_msg="Could not inspect demo network metadata."
    elif ! jq -e \
      --arg name "$DEMO_NETWORK" \
      --arg project "$DEMO_PROJECT" \
      --arg label_key "$DEMO_LABEL_KEY" \
      --arg proj_label_key "$DEMO_LABEL_PROJECT_KEY" \
      --argjson owned_ids "$owned_ids_json" \
      '
      if type != "array" or length != 1 then error("ambiguous_network") else .[0] end
      | (.Labels // {}) as $labels
      | if .Name != $name then error("name_mismatch")
        elif ($labels["com.docker.compose.project"] // "") != $project then error("foreign_network_project")
        elif ($labels["com.docker.compose.network"] // "") != "default" then error("foreign_network_key")
        elif ($labels[$label_key] // "") != "true" or ($labels[$proj_label_key] // "") != $project then error("missing_network_ownership_label")
        elif ((.Containers // {}) | keys | any(. as $cid | ($owned_ids | index($cid)) == null)) then error("foreign_network_member")
        else true end
      ' <<<"$net_json" >/dev/null 2>&1; then
      err_msg="Demo network ${DEMO_NETWORK} lacks verified exclusive ownership or contains a foreign container."
    fi
  fi

  if [[ -n $err_msg ]]; then
    if [[ $mode == probe ]]; then
      OWNERSHIP_ERROR=$err_msg
      return 1
    fi
    die "$err_msg"
  fi
  return 0
}

get_service_container_id() {
  local service=$1
  jq -r --arg svc "$service" \
    'map(select((.oneoff | not) and .service == $svc)) | .[0].id // ""' \
    <<<"$OWNED_SERVICES_JSON"
}

get_service_running() {
  local service=$1
  jq -r --arg svc "$service" \
    'map(select((.oneoff | not) and .service == $svc)) | if length == 1 and .[0].running then "true" else "false" end' \
    <<<"$OWNED_SERVICES_JSON"
}

verify_merged_compose_config() {
  local cfg_json
  if ! cfg_json=$(run_compose -- --profile bootstrap config --format json 2>/dev/null); then
    die "Could not render effective merged demo Compose configuration."
  fi
  if ! jq -e \
    --arg project "$DEMO_PROJECT" \
    --arg image "$DEMO_IMAGE" \
    --arg volume "$DEMO_VOLUME" \
    --arg api_host "$DEMO_API_HOST" \
    --argjson api_port "$DEMO_API_PORT" \
    '
    .name == $project
    and ((.services.postgres.ports // []) | length == 0)
    and ((.services.mcp.ports // []) | length == 0)
    and ((.services.api.ports // []) | length == 1)
    and (.services.api.ports[0].host_ip == $api_host)
    and ((.services.api.ports[0].published | tostring) == ($api_port | tostring))
    and (.services.api.ports[0].target == 8000)
    and (.services.api.ports[0].protocol == "tcp")
    and (.services.worker.environment.AGENT_MODE == "stub")
    and (.services.worker.environment.ARTIFACT_BACKEND == "local")
    and (.services.worker.environment.LANGGRAPH_STRICT_MSGPACK == "true")
    and (.services.api.environment.ARTIFACT_BACKEND == "local")
    and (.services.mcp.environment.ARTIFACT_BACKEND == "local")
    and (.services["db-migrate"].image == $image)
    and (.services["bootstrap-role"].image == $image)
    and (.services["docs-index"].image == $image)
    and (.services["seed-integration"].image == $image)
    and (.services.mcp.image == $image)
    and (.services.api.image == $image)
    and (.services.worker.image == $image)
    and (.volumes["checkpoint-postgres"].name == $volume)
    and ([(.services.postgres.volumes // [])[] | select(.target == "/var/lib/postgresql/data")] as $dm
         | ($dm | length == 1) and ($dm[0].type == "volume") and ($dm[0].source == "checkpoint-postgres"))
    and ([(.services.postgres.volumes // [])[] | select(.type == "volume" and .source == "checkpoint-postgres")] as $vm
         | ($vm | length == 1) and ($vm[0].target == "/var/lib/postgresql/data"))
    ' <<<"$cfg_json" >/dev/null 2>&1; then
    die "Merged demo Compose configuration violated isolation guarantees (PostgreSQL port, loopback API port, stub mode, or image tag)."
  fi
}

verify_container_port_isolation() {
  local mode=${1:-strict}
  local pg_id mcp_id api_id err=""
  PORT_ISOLATION_ERROR=""
  pg_id=$(get_service_container_id "postgres")
  mcp_id=$(get_service_container_id "mcp")
  api_id=$(get_service_container_id "api")

  if [[ -n $pg_id ]]; then
    local pg_json
    if ! pg_json=$(run_docker inspect -- "$pg_id" 2>/dev/null); then
      err="Could not inspect demo PostgreSQL port bindings."
    elif ! jq -e '
      ((.[0].NetworkSettings.Ports // {})
       | to_entries
       | map(select(.value != null and (.value | length > 0)))
       | length == 0)
      and ((.[0].HostConfig.PortBindings // {})
           | to_entries
           | map(select(.value != null and (.value | length > 0)))
           | length == 0)
    ' <<<"$pg_json" >/dev/null 2>&1; then
      err="Demo PostgreSQL must not publish any host port."
    fi
  fi

  if [[ -z $err && -n $mcp_id ]]; then
    local mcp_json
    if ! mcp_json=$(run_docker inspect -- "$mcp_id" 2>/dev/null); then
      err="Could not inspect demo MCP port bindings."
    elif ! jq -e '
      ((.[0].NetworkSettings.Ports // {})
       | to_entries
       | map(select(.value != null and (.value | length > 0)))
       | length == 0)
      and ((.[0].HostConfig.PortBindings // {})
           | to_entries
           | map(select(.value != null and (.value | length > 0)))
           | length == 0)
    ' <<<"$mcp_json" >/dev/null 2>&1; then
      err="Demo MCP must remain private without published host ports."
    fi
  fi

  if [[ -z $err && -n $api_id ]]; then
    local api_json
    if ! api_json=$(run_docker inspect -- "$api_id" 2>/dev/null); then
      err="Could not inspect demo API port bindings."
    elif ! jq -e \
      --arg host "$DEMO_API_HOST" \
      --arg port "$DEMO_API_PORT" \
      '
      (.[0].HostConfig.PortBindings // {}) as $hb
      | ($hb | to_entries | map(select(.value != null and (.value | length > 0)))) as $active
      | ($active | length == 1)
      and ($active[0].key == "8000/tcp")
      and ($active[0].value | length == 1)
      and ($active[0].value[0].HostIp == $host)
      and ($active[0].value[0].HostPort == $port)
      ' <<<"$api_json" >/dev/null 2>&1; then
      err="Demo API must publish only loopback ${DEMO_API_HOST}:${DEMO_API_PORT}->8000/tcp."
    fi
  fi

  if [[ -n $err ]]; then
    if [[ $mode == probe ]]; then
      PORT_ISOLATION_ERROR=$err
      return 1
    fi
    die "$err"
  fi
  return 0
}

check_api_port_available() {
  local owned_api_id=${1:-}
  local conflicting_ids cid
  if ! conflicting_ids=$(run_docker ps --quiet --no-trunc --filter "publish=${DEMO_API_PORT}" 2>/dev/null); then
    die "Could not check published Docker ports for port ${DEMO_API_PORT}."
  fi
  while IFS= read -r cid; do
    [[ -n $cid ]] || continue
    if [[ -n $owned_api_id && $cid == "$owned_api_id" ]]; then
      continue
    fi
    die "Host port ${DEMO_API_PORT} is already published by another container; refusing to continue or terminate it."
  done <<<"$conflicting_ids"

  if [[ -n $owned_api_id ]]; then
    verify_container_port_isolation strict
    return 0
  fi

  if command -v ss >/dev/null 2>&1; then
    local listeners
    if ! listeners=$(ss -ltnH "sport = :${DEMO_API_PORT}" 2>/dev/null); then
      die "Could not inspect host TCP listeners on port ${DEMO_API_PORT}."
    fi
    if [[ -n $listeners ]]; then
      die "Host port ${DEMO_API_PORT} is already in use by another process; free port ${DEMO_API_PORT} and retry."
    fi
  fi
}

prepare_python_env() {
  if run_repo_uv UV_OFFLINE=1 -- uv run --project "$REPO_ROOT" --offline --no-sync --frozen python -c "import api_debugger" >/dev/null 2>&1; then
    log "Python 3.13 environment ready (reusing local venv)."
    return 0
  fi
  log "Preparing pinned Python 3.13 environment with uv (first run may download packages)..."
  run_repo_uv -- uv sync --project "$REPO_ROOT" --frozen >/dev/null || \
    die "Failed to prepare Python 3.13 environment with 'uv sync --frozen'."
}

check_embedding_cache_local() {
  run_repo_uv \
    UV_OFFLINE=1 \
    HF_HUB_OFFLINE=1 \
    HF_HUB_DISABLE_TELEMETRY=1 \
    "EMBEDDING_MODEL_PATH=${REPO_ROOT}/.cache/embedding-model" \
    "EMBEDDING_ARTIFACT_MANIFEST=${REPO_ROOT}/knowledge/embedding-manifest.json" \
    -- \
    uv run --project "$REPO_ROOT" --offline --no-sync --frozen python - <<'PY' 2>/dev/null
import os
from pathlib import Path
from api_debugger.cached_embedding import cached_artifact
from api_debugger.local_checks import EmbeddingManifest

model_path = Path(os.environ["EMBEDDING_MODEL_PATH"])
manifest_path = Path(os.environ["EMBEDDING_ARTIFACT_MANIFEST"])
if not manifest_path.is_file():
    print("manifest_invalid")
    raise SystemExit(1)
try:
    manifest = EmbeddingManifest.model_validate_json(manifest_path.read_bytes())
except Exception:
    print("manifest_invalid")
    raise SystemExit(1)
if not model_path.is_dir():
    print("missing")
    raise SystemExit(2)
missing = [name for name in manifest.files if not (model_path / name).exists() and not (model_path / name).is_symlink()]
if missing:
    print("missing")
    raise SystemExit(2)
try:
    cached_artifact(model_path, manifest_path)
except Exception:
    print("corrupt")
    raise SystemExit(3)
print("ok")
PY
}

prepare_embedding_cache() {
  local status rc=0
  status=$(check_embedding_cache_local) || rc=$?
  if (( rc == 0 )) && [[ $status == "ok" ]]; then
    log "Embedding cache verified locally (skipping download)."
    return 0
  fi
  if [[ $status == "corrupt" ]]; then
    die "Embedding cache integrity check failed in .cache/embedding-model. Remove the corrupted cache directory manually if you intend to re-download."
  fi
  if [[ $status == "manifest_invalid" || ( $status != "missing" ) ]]; then
    die "Embedding manifest validation failed (knowledge/embedding-manifest.json)."
  fi
  log "Downloading pinned embedding model artifacts (first run requires network access)..."
  run_repo_uv -- uv run --project "$REPO_ROOT" --no-sync --frozen python scripts/cache_embedding_model.py >/dev/null || \
    die "Failed to download pinned embedding model artifacts."

  rc=0
  status=$(check_embedding_cache_local) || rc=$?
  if (( rc != 0 )) || [[ $status != "ok" ]]; then
    die "Downloaded embedding artifacts failed integrity verification."
  fi
  log "Embedding cache downloaded and verified."
}

get_demo_image_id() {
  run_docker image inspect --format '{{.Id}}' -- "$DEMO_IMAGE" 2>/dev/null || true
}

build_demo_image_if_needed() {
  local skip_if_all_ready=$1
  local existing_id
  existing_id=$(get_demo_image_id)
  if (( skip_if_all_ready )) && [[ -n $existing_id ]]; then
    log "All demo services are already running and ready (skipping image build)."
    return 0
  fi
  log "Building production demo image ${DEMO_IMAGE} (first run may download base layers and packages)..."
  run_compose_with_runtime_env build api || \
    die "Failed to build production demo image ${DEMO_IMAGE}."
}

wait_for_postgres_healthy() {
  local deadline=$(( $(date +%s) + DEMO_DB_TIMEOUT_SECONDS ))
  while true; do
    inspect_and_verify_ownership strict
    local pg_id
    pg_id=$(get_service_container_id "postgres")
    if [[ -n $pg_id ]]; then
      verify_container_port_isolation strict
      local state_info
      state_info=$(run_docker inspect --format '{{.State.Running}}|{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' -- "$pg_id" 2>/dev/null || true)
      if [[ $state_info == "true|healthy" ]]; then
        return 0
      fi
      if [[ $state_info == "false|"* ]]; then
        die "Demo PostgreSQL container exited before becoming healthy."
      fi
    fi
    if (( $(date +%s) >= deadline )); then
      die "Timed out waiting for demo PostgreSQL container to become healthy after ${DEMO_DB_TIMEOUT_SECONDS}s."
    fi
    sleep 1
  done
}

# Execute a read-only SQL query inside the verified demo postgres container
# without exposing PGPASSWORD in argv or error output.
psql_owner_readonly() {
  local sql_query=$1
  local pg_id
  pg_id=$(get_service_container_id "postgres")
  [[ -n $pg_id ]] || return 1
  run_clean_env "PGPASSWORD=${DEMO_PG_PASSWORD}" -- \
    docker exec -i -e PGPASSWORD -- "$pg_id" \
    psql -X -q -v ON_ERROR_STOP=1 -At -F '|' \
      -h 127.0.0.1 -U "$DEMO_DB_USER" -d "$DEMO_DB_NAME" \
      -c "SET statement_timeout = '5000ms';" \
      -c "SET default_transaction_read_only = on;" \
      -c "$sql_query" 2>/dev/null
}

psql_runtime_probe() {
  local pg_id
  pg_id=$(get_service_container_id "postgres")
  [[ -n $pg_id ]] || return 1
  run_clean_env "PGPASSWORD=${DEMO_APP_RUNTIME_PASSWORD}" -- \
    docker exec -i -e PGPASSWORD -- "$pg_id" \
    psql -X -q -v ON_ERROR_STOP=1 -At \
      -h 127.0.0.1 -U "$DEMO_RUNTIME_ROLE" -d "$DEMO_DB_NAME" \
      -c "SET statement_timeout = '3000ms';" \
      -c "SET default_transaction_read_only = on;" \
      -c "SELECT 1;" 2>/dev/null
}

# Inspect database state strictly read-only. Emits JSON on stdout.
inspect_database_state_json() {
  local pg_id
  pg_id=$(get_service_container_id "postgres")
  [[ -n $pg_id ]] || return 1
  # Split queries safely so partial/empty DBs never trigger UndefinedTable.
  local base_json
  base_json=$(psql_owner_readonly "
SELECT json_build_object(
  'database', current_database(),
  'has_vector', EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'vector'),
  'has_app_schema', EXISTS (SELECT 1 FROM information_schema.schemata WHERE schema_name = 'app'),
  'app_table_count', (SELECT count(*) FROM information_schema.tables WHERE table_schema = 'app'),
  'missing_tables', (
    SELECT COALESCE(json_agg(t.name ORDER BY t.name), '[]'::json)
    FROM (VALUES
      ('corpus_snapshots'), ('documents'), ('chunks'), ('active_corpus'),
      ('integrations'), ('integration_revisions'), ('runs'), ('proposals'),
      ('approvals'), ('operations'), ('verification_results'),
      ('investigation_threads'), ('jobs'), ('job_recoveries'),
      ('console_requests'), ('run_exports'),
      ('checkpoint_migrations'), ('checkpoints'), ('checkpoint_blobs'), ('checkpoint_writes')
    ) AS t(name)
    WHERE NOT EXISTS (
      SELECT 1 FROM information_schema.tables it
      WHERE it.table_schema = 'app' AND it.table_name = t.name
    )
  ),
  'missing_columns', (
    SELECT COALESCE(json_agg(c.tbl || '.' || c.col ORDER BY c.tbl, c.col), '[]'::json)
    FROM (VALUES
      ('runs', 'agent_backend'),
      ('runs', 'report_version'),
      ('run_exports', 'report_object_key'),
      ('investigation_threads', 'reservations'),
      ('jobs', 'recovery_error'),
      ('operations', 'verification_requests')
    ) AS c(tbl, col)
    WHERE NOT EXISTS (
      SELECT 1 FROM information_schema.columns ic
      WHERE ic.table_schema = 'app' AND ic.table_name = c.tbl AND ic.column_name = c.col
    )
  ),
  'runtime_role_ready', (
    CASE WHEN EXISTS (
      SELECT 1 FROM pg_roles
      WHERE rolname = '${DEMO_RUNTIME_ROLE}'
        AND rolcanlogin AND NOT rolsuper AND NOT rolcreatedb AND NOT rolcreaterole
    ) AND EXISTS (
      SELECT 1 FROM information_schema.schemata WHERE schema_name = 'app'
    ) THEN (
      has_database_privilege('${DEMO_RUNTIME_ROLE}', current_database(), 'CONNECT')
      AND has_schema_privilege('${DEMO_RUNTIME_ROLE}', 'app', 'USAGE')
      AND NOT has_schema_privilege('${DEMO_RUNTIME_ROLE}', 'app', 'CREATE')
      AND NOT has_schema_privilege('${DEMO_RUNTIME_ROLE}', 'public', 'CREATE')
      AND NOT EXISTS (
        SELECT 1 FROM pg_tables
        WHERE schemaname = 'app'
          AND NOT (
            has_table_privilege('${DEMO_RUNTIME_ROLE}', format('%I.%I', schemaname, tablename), 'SELECT')
            AND has_table_privilege('${DEMO_RUNTIME_ROLE}', format('%I.%I', schemaname, tablename), 'INSERT')
            AND has_table_privilege('${DEMO_RUNTIME_ROLE}', format('%I.%I', schemaname, tablename), 'UPDATE')
            AND has_table_privilege('${DEMO_RUNTIME_ROLE}', format('%I.%I', schemaname, tablename), 'DELETE')
          )
      )
    ) ELSE false END
  )
)::text;
") || return 1

  # Check database name and optional table details without failing on empty DBs.
  local parsed_meta
  parsed_meta=$(jq -er '[.database, (.missing_tables | index("checkpoint_migrations") == null), (.missing_tables | index("active_corpus") == null and index("corpus_snapshots") == null), (.missing_tables | index("integrations") == null)] | @tsv' <<<"$base_json" 2>/dev/null) || return 1
  local db_name has_cp has_corpus has_int
  IFS=$'\t' read -r db_name has_cp has_corpus has_int <<<"$parsed_meta"
  [[ $db_name == "$DEMO_DB_NAME" ]] || return 1

  local cp_ver="null"
  if [[ $has_cp == "true" ]]; then
    local cp_raw
    cp_raw=$(psql_owner_readonly "SELECT COALESCE(max(v)::text, 'null') FROM app.checkpoint_migrations;") || return 1
    if [[ $cp_raw =~ ^[0-9]+$ ]]; then
      cp_ver=$cp_raw
    fi
  fi

  local corpus_json="null"
  if [[ $has_corpus == "true" ]]; then
    corpus_json=$(psql_owner_readonly "
SELECT COALESCE((
  SELECT json_build_object(
    'snapshot_id', ac.snapshot_id,
    'document_count', cs.document_count,
    'chunk_count', cs.chunk_count
  )::text
  FROM app.active_corpus ac
  JOIN app.corpus_snapshots cs USING (snapshot_id)
  LIMIT 1
), 'null');
") || return 1
  fi

  local seed_json="null"
  if [[ $has_int == "true" ]]; then
    seed_json=$(psql_owner_readonly "
SELECT COALESCE((
  SELECT json_build_object(
    'integration_ref', integration_ref,
    'fixture', fixture,
    'authorized_scope', authorized_scope,
    'required_api_version', required_api_version,
    'expected_event', expected_event,
    'config_seq', config_seq,
    'config_revision', config_revision,
    'event_type', config->>'event_type'
  )::text
  FROM app.integrations
  WHERE integration_ref = '${DEMO_INTEGRATION_REF}'
), 'null');
") || return 1
  fi

  # Trim any trailing blank lines from SET output (psql prints nothing for SET with -At).
  base_json=$(awk 'NF {last=$0} END {print last}' <<<"$base_json")
  cp_ver=$(awk 'NF {last=$0} END {print last}' <<<"$cp_ver")
  corpus_json=$(awk 'NF {last=$0} END {print last}' <<<"$corpus_json")
  seed_json=$(awk 'NF {last=$0} END {print last}' <<<"$seed_json")
  [[ $cp_ver =~ ^([0-9]+|null)$ ]] || cp_ver="null"

  jq -n \
    --argjson base "$base_json" \
    --argjson cp_ver "$cp_ver" \
    --argjson corpus "$corpus_json" \
    --argjson seed "$seed_json" \
    '$base + {checkpoint_version: $cp_ver, corpus: $corpus, seed: $seed}'
}

validate_seed_object() {
  local db_json=$1
  jq -e \
    --arg ref "$DEMO_INTEGRATION_REF" \
    --arg fixture "$DEMO_FIXTURE" \
    --arg scope "$DEMO_SCOPE" \
    --arg req_ver "$DEMO_REQUIRED_VERSION" \
    --arg expected_event "$DEMO_EXPECTED_EVENT" \
    '
    .seed != null
    and .seed.integration_ref == $ref
    and .seed.fixture == $fixture
    and .seed.authorized_scope == $scope
    and .seed.required_api_version == $req_ver
    and .seed.expected_event == $expected_event
    and (.seed.config_seq | type == "number" and . >= 1)
    and (.seed.config_revision | type == "string" and test("^[a-f0-9]{64}$"))
    and (.seed.event_type == "customer.created" or .seed.event_type == "customer.updated")
    ' <<<"$db_json" >/dev/null 2>&1
}

validate_schema_complete() {
  local db_json=$1
  jq -e \
    --argjson min_cp "$DEMO_MIN_CHECKPOINT_SCHEMA_VERSION" \
    '
    .has_vector == true
    and .has_app_schema == true
    and (.missing_tables | length == 0)
    and (.missing_columns | length == 0)
    and (.checkpoint_version != null and .checkpoint_version >= $min_cp)
    ' <<<"$db_json" >/dev/null 2>&1
}

validate_corpus_object() {
  local db_json=$1
  jq -e '
    .corpus != null
    and (.corpus.snapshot_id | type == "string" and test("^[a-f0-9]{64}$"))
    and (.corpus.document_count | type == "number" and . > 0)
    and (.corpus.chunk_count | type == "number")
    and (.corpus.chunk_count >= .corpus.document_count)
  ' <<<"$db_json" >/dev/null 2>&1
}

run_bootstrap_step() {
  local service=$1
  (
    local step_tmp output_file err_code=""
    step_tmp=$(mktemp -d "${TMPDIR:-/tmp}/api-debugger-demo.XXXXXXXX")
    chmod 700 "$step_tmp"
    trap 'rm -rf -- "$step_tmp"' EXIT
    output_file="${step_tmp}/bootstrap-${service}.out"
    if ! run_compose_with_owner_env --profile bootstrap run --rm -T "$service" >"$output_file" 2>/dev/null; then
      err_code=$(jq -r 'if type == "object" then (.error // .code // "") else "" end' "$output_file" 2>/dev/null | head -n 1 || true)
      if [[ $err_code =~ ^[A-Za-z0-9_.-]{1,64}$ ]]; then
        die "Bootstrap step '${service}' failed (${err_code})."
      else
        die "Bootstrap step '${service}' failed."
      fi
    fi
    cat "$output_file"
  ) || exit 1
}

check_mcp_ready_once() {
  local mcp_id
  mcp_id=$(get_service_container_id "mcp")
  [[ -n $mcp_id ]] || { printf 'mcp_container_missing'; return 1; }
  local state_info
  state_info=$(run_docker inspect --format '{{.State.Running}}|{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' -- "$mcp_id" 2>/dev/null || true)
  if [[ $state_info != "true|healthy" ]]; then
    printf 'mcp_unhealthy'
    return 1
  fi
  local probe_out
  if ! probe_out=$(run_clean_env -- docker exec -i -- "$mcp_id" /app/.venv/bin/python - <<'PY' 2>/dev/null
import asyncio, json, os
from pydantic import SecretStr
from api_debugger.investigation import INVESTIGATION_TOOLS, investigation_binding
from api_debugger.schema_bridge import discover_tools, open_mcp_session

async def main() -> None:
    token = os.environ["MCP_LOCAL_TOKEN"]
    expected_snapshot = os.environ["CORPUS_SNAPSHOT_ID"]
    async with asyncio.timeout(5), open_mcp_session(
        "http://127.0.0.1:8765/mcp", 5, SecretStr(token),
    ) as session:
        catalog = await discover_tools(session, INVESTIGATION_TOOLS)
        binding = investigation_binding(catalog)
        ok = (
            binding.integration_ref == "lab-demo"
            and binding.fixture == "events"
            and binding.corpus_snapshot_id == expected_snapshot
        )
        print(json.dumps({"status": "passed" if ok else "scope_mismatch", "tool_count": len(catalog.tools)}))
        if not ok:
            raise SystemExit(1)

asyncio.run(main())
PY
  ); then
    printf 'mcp_scope_or_auth_failed'
    return 1
  fi
  if ! jq -e '.status == "passed" and (.tool_count | type == "number" and . > 0)' <<<"$probe_out" >/dev/null 2>&1; then
    printf 'mcp_scope_or_auth_failed'
    return 1
  fi
  printf 'passed'
  return 0
}

check_api_ready_once() {
  local resp code body
  if ! resp=$(curl --noproxy '*' --silent --max-time 5 --write-out '\n%{http_code}' "${DEMO_CONSOLE_URL}health/ready" 2>/dev/null); then
    printf 'api_unreachable'
    return 1
  fi
  code=${resp##*$'\n'}
  body=${resp%$'\n'*}
  if [[ $code != "200" ]]; then
    printf 'api_unready_http_%s' "$code"
    return 1
  fi
  if ! jq -e 'type == "object" and .status == "ready" and .checks.database == "passed" and .checks.mcp == "passed"' <<<"$body" >/dev/null 2>&1; then
    printf 'api_readiness_checks_failed'
    return 1
  fi
  printf 'passed'
  return 0
}

check_console_ui_once() {
  (
    local step_tmp html_hdr html_body js_hdr js_body code asset_path="" size
    step_tmp=$(mktemp -d "${TMPDIR:-/tmp}/api-debugger-demo.XXXXXXXX")
    chmod 700 "$step_tmp"
    trap 'rm -rf -- "$step_tmp"' EXIT
    html_hdr="${step_tmp}/ui-index.hdr"
    html_body="${step_tmp}/ui-index.html"
    if ! code=$(curl --noproxy '*' --silent --max-time 5 --dump-header "$html_hdr" --output "$html_body" --write-out '%{http_code}' "$DEMO_CONSOLE_URL" 2>/dev/null); then
      printf 'console_html_unreachable'
      exit 1
    fi
    if [[ $code != "200" ]]; then
      printf 'console_html_http_%s' "$code"
      exit 1
    fi
    if ! grep -iq '^content-type:.*text/html' "$html_hdr"; then
      printf 'console_html_wrong_content_type'
      exit 1
    fi
    asset_path=$(grep -Eo 'src=["'\'']/assets/[A-Za-z0-9._-]+\.js["'\'']' "$html_body" | head -n 1 | sed -E 's/^src=["'\'']([^"'\'']+)["'\'']$/\1/' || true)
    if [[ -z $asset_path || ! $asset_path =~ ^/assets/[A-Za-z0-9._-]+\.js$ ]]; then
      printf 'console_js_asset_missing'
      exit 1
    fi

    js_hdr="${step_tmp}/ui-asset.hdr"
    js_body="${step_tmp}/ui-asset.js"
    if ! code=$(curl --noproxy '*' --silent --max-time 5 --dump-header "$js_hdr" --output "$js_body" --write-out '%{http_code}' "http://${DEMO_API_HOST}:${DEMO_API_PORT}${asset_path}" 2>/dev/null); then
      printf 'console_js_asset_unreachable'
      exit 1
    fi
    if [[ $code != "200" ]]; then
      printf 'console_js_asset_http_%s' "$code"
      exit 1
    fi
    if ! grep -iqE '^content-type:.*(javascript|ecmascript)' "$js_hdr"; then
      printf 'console_js_asset_wrong_content_type'
      exit 1
    fi
    size=$(wc -c <"$js_body" | tr -d ' ')
    if (( size <= 0 )); then
      printf 'console_js_asset_empty'
      exit 1
    fi
    printf 'passed'
  )
}

check_worker_ready_once() {
  local expected_image_id=${1:-}
  local worker_id
  worker_id=$(get_service_container_id "worker")
  [[ -n $worker_id ]] || { printf 'worker_container_missing'; return 1; }

  local inspect1 meta
  if ! inspect1=$(run_docker inspect -- "$worker_id" 2>/dev/null); then
    printf 'worker_inspect_failed'
    return 1
  fi
  if ! meta=$(jq -er '
    .[0] as $c
    | ($c.Config.Env // []) as $env
    | ($c.Config.Cmd // []) as $cmd
    | [
        $c.Id,
        ($c.State.Status // ""),
        ($c.State.Running == true),
        ($c.State.Paused == true),
        ($c.State.Restarting == true),
        ($c.State.OOMKilled == true),
        ($c.State.Pid // 0),
        ($c.State.StartedAt // ""),
        ($c.RestartCount // 0),
        ($c.Image // ""),
        ($env | index("AGENT_MODE=stub") != null),
        ($env | index("ARTIFACT_BACKEND=local") != null),
        ($env | index("LANGGRAPH_STRICT_MSGPACK=true") != null),
        ($cmd | index("worker") != null)
      ]
    | @tsv
  ' <<<"$inspect1" 2>/dev/null); then
    printf 'worker_inspect_invalid'
    return 1
  fi

  local cid status running paused restarting oom pid started_at restart_count image has_stub has_local has_strict has_cmd
  IFS=$'\t' read -r cid status running paused restarting oom pid started_at restart_count image has_stub has_local has_strict has_cmd <<<"$meta"

  if [[ $running != "true" || $status != "running" || $paused == "true" || $restarting == "true" || $oom == "true" ]]; then
    printf 'worker_not_running'
    return 1
  fi
  if [[ ! $pid =~ ^[0-9]+$ ]] || (( pid <= 0 )); then
    printf 'worker_pid_missing'
    return 1
  fi
  if [[ $has_stub != "true" || $has_local != "true" || $has_strict != "true" || $has_cmd != "true" ]]; then
    printf 'worker_runtime_pin_mismatch'
    return 1
  fi
  if [[ -n $expected_image_id && $image != "$expected_image_id" ]]; then
    printf 'worker_image_mismatch'
    return 1
  fi
  if [[ -z $started_at ]]; then
    printf 'worker_started_at_missing'
    return 1
  fi

  local logs_out
  if ! logs_out=$(run_docker logs --since "$started_at" --timestamps -- "$cid" 2>/dev/null); then
    printf 'worker_logs_unavailable'
    return 1
  fi

  local log_result
  if ! log_result=$(jq -R -s -r --arg started_at "$started_at" --argjson expected_poll "$DEMO_POLL_INTERVAL" '
    def norm_ts:
      capture("^(?<base>[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2})(?:\\.(?<frac>[0-9]+))?Z$")
      | .base + "." + ((.frac // "") + "000000000")[0:9] + "Z";
    ($started_at | norm_ts) as $start_ns
    | split("\n")
    | reduce .[] as $line ({ready: false, failed: false, stopped: false, err_code: ""};
        ([$line | capture("^(?<ts>[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\\.[0-9]+)?Z) (?<msg>.*)$")] | .[0]) as $m
        | if $m == null then .
          else
            ($m.ts | norm_ts) as $ts_ns
            | if $ts_ns <= $start_ns then .
              else
                ([$m.msg | try fromjson catch null] | .[0]) as $obj
                | if ($obj | type) != "object" then .
                  elif $obj.status == "ready" and ($obj.poll_interval | type == "number") and $obj.poll_interval == $expected_poll then .ready = true
                  elif $obj.status == "failed" then
                    .failed = true
                    | .err_code = (if ($obj.error | type == "string") and ($obj.error | test("^[A-Za-z0-9_.-]{1,64}$")) then $obj.error else "" end)
                  elif $obj.status == "stopped" then .stopped = true
                  else .
                  end
              end
          end
      )
    | if .failed then "worker_failed" + (if .err_code != "" then ":" + .err_code else "" end)
      elif .stopped then "worker_stopped"
      elif .ready then "passed"
      else "worker_ready_event_missing"
      end
  ' <<<"$logs_out" 2>/dev/null); then
    printf 'worker_ready_parse_failed'
    return 1
  fi

  if [[ $log_result != "passed" ]]; then
    printf '%s' "$log_result"
    return 1
  fi

  # Re-verify the exact container instance, PID, start time, and restart count
  # did not change while inspecting its startup readiness log.
  local inspect2 meta2
  if ! inspect2=$(run_docker inspect -- "$cid" 2>/dev/null); then
    printf 'worker_recheck_failed'
    return 1
  fi
  if ! meta2=$(jq -er '[.[0].Id, (.[0].State.Running == true), (.[0].State.Paused == true), (.[0].State.Restarting == true), (.[0].State.Pid // 0), (.[0].State.StartedAt // ""), (.[0].RestartCount // 0)] | @tsv' <<<"$inspect2" 2>/dev/null); then
    printf 'worker_recheck_failed'
    return 1
  fi
  local cid2 running2 paused2 restarting2 pid2 started2 rc2
  IFS=$'\t' read -r cid2 running2 paused2 restarting2 pid2 started2 rc2 <<<"$meta2"
  if [[ $cid2 != "$cid" || $running2 != "true" || $paused2 == "true" || $restarting2 == "true" || $pid2 != "$pid" || $started2 != "$started_at" || $rc2 != "$restart_count" ]]; then
    printf 'worker_restarted_during_check'
    return 1
  fi

  printf 'passed'
  return 0
}

wait_for_full_readiness() {
  local expected_image_id=${1:-}
  local deadline=$(( $(date +%s) + DEMO_READY_TIMEOUT_SECONDS ))
  local mcp_status="pending" api_status="pending" ui_status="pending" worker_status="pending"

  while true; do
    inspect_and_verify_ownership strict
    verify_container_port_isolation strict

    mcp_status=$(check_mcp_ready_once) || true
    api_status=$(check_api_ready_once) || true
    ui_status=$(check_console_ui_once) || true
    worker_status=$(check_worker_ready_once "$expected_image_id") || true

    if [[ $mcp_status == "passed" && $api_status == "passed" && $ui_status == "passed" && $worker_status == "passed" ]]; then
      return 0
    fi
    if (( $(date +%s) >= deadline )); then
      die "Demo readiness timed out after ${DEMO_READY_TIMEOUT_SECONDS}s (mcp=${mcp_status}, api=${api_status}, ui=${ui_status}, worker=${worker_status})."
    fi
    sleep 1
  done
}

verify_existing_db_bootstrap_and_seed() {
  local db_json
  db_json=$(inspect_database_state_json) || \
    die "Could not inspect demo PostgreSQL database state."

  local has_vector
  has_vector=$(jq -r '.has_vector' <<<"$db_json")
  if [[ $has_vector != "true" ]]; then
    die "Demo PostgreSQL is missing the pgvector extension ('vector')."
  fi

  local schema_ok=0
  if validate_schema_complete "$db_json"; then
    schema_ok=1
  fi
  if (( ! schema_ok )); then
    log "Applying durable execution and corpus migrations..."
    run_bootstrap_step "db-migrate" >/dev/null
    db_json=$(inspect_database_state_json) || \
      die "Could not re-inspect demo database after migrations."
    validate_schema_complete "$db_json" || \
      die "Demo database schema remains incomplete after migrations."
  else
    log "Database schema already complete (skipping migrations)."
  fi

  local role_ok=0
  if [[ $(jq -r '.runtime_role_ready' <<<"$db_json") == "true" ]] && psql_runtime_probe >/dev/null; then
    role_ok=1
  fi
  if (( ! role_ok )); then
    log "Bootstrapping restricted runtime role ${DEMO_RUNTIME_ROLE}..."
    run_bootstrap_step "bootstrap-role" >/dev/null
    db_json=$(inspect_database_state_json) || \
      die "Could not re-inspect demo database after runtime role bootstrap."
    [[ $(jq -r '.runtime_role_ready' <<<"$db_json") == "true" ]] || \
      die "Restricted runtime role ${DEMO_RUNTIME_ROLE} failed least-privilege verification."
    psql_runtime_probe >/dev/null || \
      die "Restricted runtime role ${DEMO_RUNTIME_ROLE} could not authenticate to PostgreSQL."
  else
    log "Restricted runtime role ${DEMO_RUNTIME_ROLE} already verified (skipping bootstrap)."
  fi

  if validate_corpus_object "$db_json"; then
    local active_snap
    active_snap=$(jq -r '.corpus.snapshot_id' <<<"$db_json")
    if [[ -n $DEMO_CORPUS_SNAPSHOT_ID && $DEMO_CORPUS_SNAPSHOT_ID != "$active_snap" ]]; then
      die "Active corpus snapshot in PostgreSQL does not match local demo state; refusing to silently replace it."
    fi
    if [[ -z $DEMO_CORPUS_SNAPSHOT_ID ]]; then
      DEMO_CORPUS_SNAPSHOT_ID=$active_snap
      write_state_file
    fi
    log "Documentation corpus snapshot ${DEMO_CORPUS_SNAPSHOT_ID:0:12}... already active (skipping re-index)."
  else
    log "Indexing approved documentation corpus..."
    local index_out new_snap
    index_out=$(run_bootstrap_step "docs-index")
    if ! new_snap=$(jq -er 'select(.status == "passed") | .snapshot_id' <<<"$index_out" 2>/dev/null); then
      die "Documentation corpus indexing did not return a valid passed snapshot_id."
    fi
    valid_snapshot_id "$new_snap" || die "Documentation corpus indexing returned an invalid snapshot_id."
    DEMO_CORPUS_SNAPSHOT_ID=$new_snap
    write_state_file
  fi

  local seed_present
  seed_present=$(jq -r '.seed != null' <<<"$db_json")
  if [[ $seed_present == "true" ]]; then
    validate_seed_object "$db_json" || \
      die "Existing ${DEMO_INTEGRATION_REF} integration is incompatible with the managed demo contract; refusing to overwrite."
    local seq evt
    seq=$(jq -r '.seed.config_seq' <<<"$db_json")
    evt=$(jq -r '.seed.event_type' <<<"$db_json")
    log "Existing ${DEMO_INTEGRATION_REF} integration preserved (config_seq=${seq}, event_type=${evt})."
  else
    log "Seeding fresh ${DEMO_INTEGRATION_REF} integration (sequence 1, ${DEMO_INITIAL_EVENT})..."
    local seed_out
    seed_out=$(run_bootstrap_step "seed-integration")
    jq -e '.status == "passed" and .integration_ref == "lab-demo" and .config_seq == 1' <<<"$seed_out" >/dev/null 2>&1 || \
      die "Integration seeding returned an unexpected result."
    db_json=$(inspect_database_state_json) || \
      die "Could not re-inspect demo database after seeding."
    validate_seed_object "$db_json" || \
      die "Seeded ${DEMO_INTEGRATION_REF} integration failed validation."
  fi
}

check_running_services_already_healthy() {
  [[ -e $STATE_FILE && ! -L $STATE_FILE ]] || return 1
  load_state_file 1 || return 1
  [[ -n $DEMO_CORPUS_SNAPSHOT_ID ]] || return 1
  local existing_img
  existing_img=$(get_demo_image_id)
  [[ -n $existing_img ]] || return 1

  [[ $(get_service_running "postgres") == "true" ]] || return 1
  [[ $(get_service_running "mcp") == "true" ]] || return 1
  [[ $(get_service_running "api") == "true" ]] || return 1
  [[ $(get_service_running "worker") == "true" ]] || return 1

  verify_container_port_isolation probe >/dev/null || return 1
  local db_json
  db_json=$(inspect_database_state_json) || return 1
  validate_schema_complete "$db_json" || return 1
  [[ $(jq -r '.runtime_role_ready' <<<"$db_json") == "true" ]] || return 1
  validate_corpus_object "$db_json" || return 1
  [[ $(jq -r '.corpus.snapshot_id' <<<"$db_json") == "$DEMO_CORPUS_SNAPSHOT_ID" ]] || return 1
  validate_seed_object "$db_json" || return 1

  [[ $(check_mcp_ready_once || true) == "passed" ]] || return 1
  [[ $(check_api_ready_once || true) == "passed" ]] || return 1
  [[ $(check_console_ui_once || true) == "passed" ]] || return 1
  [[ $(check_worker_ready_once "$existing_img" || true) == "passed" ]] || return 1
  return 0
}

print_ready_summary() {
  local tok_cmd
  tok_cmd=$(token_instruction)
  cat <<EOF

Managed stub demo is READY.
  Project:          ${DEMO_PROJECT}
  Image:            ${DEMO_IMAGE}
  Backend:          AGENT_MODE=stub (scripted Gemini transport; no cloud credentials or paid inference)
  Console URL:      ${DEMO_CONSOLE_URL}
  Local token:      ${tok_cmd}
  PostgreSQL:       internal Compose network only (no host port published)
  MCP service:      private Compose network only (no host port published)

Startup checks verified:
  - Exclusive demo container, network, and volume ownership and port isolation
  - PostgreSQL health, schema, restricted runtime role, corpus snapshot, and compatible seed
  - Authenticated MCP tool catalog and pinned corpus scope
  - API GET /health/ready (database=passed, mcp=passed)
  - Production console HTML and nonempty referenced JS bundle
  - Current worker process startup readiness event (post-start, stub/local/strict msgpack)

What requires an end-to-end walkthrough (not exercised by startup checks):
  - Enqueuing a webhook run, clarification reply, candidate trial, approval,
    post-apply verification, and worker stop/recovery behavior.

Lifecycle commands:
  ./scripts/demo.sh status   # Read-only health check
  ./scripts/demo.sh down     # Stop runtime; preserve database volume and caches
  ./scripts/demo.sh reset    # Discard demo DB state; restore fresh sequence-1 seed
EOF
}

# Optionally record cmd_up's ownership outcome to an existing caller-owned
# regular file (never a symlink) so callers like scripts/verify.sh know whether
# this invocation created the stack from an absent state under lifecycle.lock.
record_startup_outcome() {
  local outcome=$1
  [[ -n ${DEMO_STARTUP_OUTCOME_FILE+x} && -n $DEMO_STARTUP_OUTCOME_FILE ]] || return 0
  if [[ -L $DEMO_STARTUP_OUTCOME_FILE || ! -f $DEMO_STARTUP_OUTCOME_FILE || ! -O $DEMO_STARTUP_OUTCOME_FILE ]]; then
    return 0
  fi
  printf '%s\n' "$outcome" >"$DEMO_STARTUP_OUTCOME_FILE" 2>/dev/null || true
}

cmd_up() {
  require_tool flock
  require_tool jq
  require_tool curl
  require_tool uv
  require_tool docker
  check_docker_available
  verify_merged_compose_config
  acquire_lock

  inspect_and_verify_ownership strict
  local api_id=""
  if [[ $(get_service_running "api") == "true" ]]; then
    api_id=$(get_service_container_id "api")
  fi
  check_api_port_available "$api_id"

  local was_absent=0
  if (( ${#OWNED_CONTAINER_IDS[@]} == 0 && VOLUME_EXISTS == 0 && NETWORK_EXISTS == 0 )); then
    was_absent=1
  fi

  local already_ready=0
  if check_running_services_already_healthy; then
    already_ready=1
  fi

  prepare_python_env
  prepare_embedding_cache
  init_state_file

  if (( already_ready )); then
    record_startup_outcome "reused_existing"
    log "Existing demo services are healthy and match the verified state (leaving running containers untouched)."
    print_ready_summary
    return 0
  fi

  if (( was_absent )); then
    record_startup_outcome "starting_from_absent"
  else
    record_startup_outcome "preexisting_resources"
  fi

  build_demo_image_if_needed 0
  local image_id
  image_id=$(get_demo_image_id)
  [[ -n $image_id ]] || die "Demo image ${DEMO_IMAGE} not found after build."

  log "Starting isolated demo PostgreSQL..."
  run_compose_with_runtime_env up -d --no-build postgres || \
    die "Failed to start demo PostgreSQL."
  wait_for_postgres_healthy

  verify_existing_db_bootstrap_and_seed

  log "Starting private MCP, API, and continuous stub worker..."
  run_compose_with_runtime_env up -d --no-build mcp api worker || \
    die "Failed to start demo runtime services."

  log "Verifying full readiness (bounded timeout ${DEMO_READY_TIMEOUT_SECONDS}s)..."
  wait_for_full_readiness "$image_id"

  print_ready_summary
  if (( was_absent )); then
    record_startup_outcome "started_from_absent"
  fi
}

cmd_status() {
  require_tool jq
  require_tool curl
  require_tool docker
  check_docker_available

  if ! inspect_and_verify_ownership probe; then
    log "Status: unhealthy"
    log "  ownership: failed (${OWNERSHIP_ERROR})"
    log "  token: $(token_instruction)"
    return 1
  fi

  if (( ${#OWNED_CONTAINER_IDS[@]} == 0 && VOLUME_EXISTS == 0 && NETWORK_EXISTS == 0 )); then
    log "Status: absent"
    log "  project: ${DEMO_PROJECT} (no containers, network, or volume present)"
    log "  next: ./scripts/demo.sh up"
    return 3
  fi

  local state_ok=0
  if [[ -e $STATE_FILE && ! -L $STATE_FILE ]]; then
    if load_state_file 1; then
      state_ok=1
    fi
  fi

  local overall_ok=1
  local port_status="passed"
  if ! verify_container_port_isolation probe; then
    port_status="failed (${PORT_ISOLATION_ERROR})"
    overall_ok=0
  fi

  local pg_running mcp_running api_running worker_running
  pg_running=$(get_service_running "postgres")
  mcp_running=$(get_service_running "mcp")
  api_running=$(get_service_running "api")
  worker_running=$(get_service_running "worker")

  local db_status="not_checked" seed_summary="unknown" corpus_summary="unknown"
  if [[ $pg_running != "true" ]]; then
    db_status="stopped"
    overall_ok=0
  elif (( ! state_ok )); then
    db_status="failed (state_file_missing_or_invalid)"
    overall_ok=0
  else
    local db_json=""
    if ! db_json=$(inspect_database_state_json); then
      db_status="failed (database_inspection_failed)"
      overall_ok=0
    elif ! validate_schema_complete "$db_json"; then
      db_status="failed (schema_incomplete)"
      overall_ok=0
    elif [[ $(jq -r '.runtime_role_ready' <<<"$db_json") != "true" ]]; then
      db_status="failed (runtime_role_invalid)"
      overall_ok=0
    elif ! validate_corpus_object "$db_json"; then
      db_status="failed (corpus_missing)"
      overall_ok=0
    elif [[ -n $DEMO_CORPUS_SNAPSHOT_ID && $(jq -r '.corpus.snapshot_id' <<<"$db_json") != "$DEMO_CORPUS_SNAPSHOT_ID" ]]; then
      db_status="failed (corpus_snapshot_mismatch)"
      overall_ok=0
    elif ! validate_seed_object "$db_json"; then
      db_status="failed (seed_incompatible)"
      overall_ok=0
    else
      db_status="passed"
      corpus_summary=$(jq -r '.corpus.snapshot_id[0:12] + "..."' <<<"$db_json")
      seed_summary=$(jq -r '"seq=" + (.seed.config_seq | tostring) + ", event_type=" + .seed.event_type' <<<"$db_json")
    fi
  fi

  local mcp_status="stopped" api_status="stopped" ui_status="stopped" worker_status="stopped"
  if [[ $mcp_running == "true" ]]; then
    mcp_status=$(check_mcp_ready_once) || overall_ok=0
  else
    overall_ok=0
  fi
  if [[ $api_running == "true" ]]; then
    api_status=$(check_api_ready_once) || overall_ok=0
    ui_status=$(check_console_ui_once) || overall_ok=0
  else
    overall_ok=0
  fi
  if [[ $worker_running == "true" ]]; then
    worker_status=$(check_worker_ready_once) || overall_ok=0
  else
    overall_ok=0
  fi

  local overall_label="ready"
  if (( ! overall_ok )); then
    if [[ $pg_running == "false" && $mcp_running == "false" && $api_running == "false" && $worker_running == "false" ]]; then
      overall_label="stopped"
    else
      overall_label="unhealthy"
    fi
  fi

  log "Status: ${overall_label}"
  log "  project:    ${DEMO_PROJECT}"
  log "  volume:     $( (( VOLUME_EXISTS )) && printf 'present (%s)' "$DEMO_VOLUME" || printf 'absent' )"
  log "  ownership:  passed"
  log "  ports:      ${port_status}"
  log "  postgres:   running=${pg_running}, db=${db_status}"
  if [[ $corpus_summary != "unknown" ]]; then
    log "  corpus:     ${corpus_summary}"
  fi
  if [[ $seed_summary != "unknown" ]]; then
    log "  seed:       ${seed_summary}"
  fi
  log "  mcp:        running=${mcp_running}, check=${mcp_status}"
  log "  api:        running=${api_running}, ready=${api_status}"
  log "  console_ui: ${ui_status}"
  log "  worker:     running=${worker_running}, ready=${worker_status}"
  log "  url:        ${DEMO_CONSOLE_URL}"
  log "  token:      $(token_instruction)"
  (( overall_ok ))
}

stop_service_gracefully() {
  local service=$1
  local timeout=${2:-$DEMO_STOP_TIMEOUT_SECONDS}
  if [[ $(get_service_running "$service") != "true" ]]; then
    return 0
  fi
  run_compose -- stop --timeout "$timeout" "$service" >/dev/null || \
    return 1
  inspect_and_verify_ownership strict
  [[ $(get_service_running "$service") == "false" ]]
}

# Stop the worker by sending SIGTERM directly to the exact verified container
# ID and observing that container instance until it exits with code 0. Never
# calls 'docker compose stop' on the worker (which escalates to SIGKILL after
# its timeout) and never auto-recovers or clears claims.
stop_worker_gracefully() {
  local timeout=${1:-$DEMO_STOP_TIMEOUT_SECONDS}
  WORKER_STOP_ERROR=""
  local worker_id
  worker_id=$(get_service_container_id "worker")
  if [[ -z $worker_id ]]; then
    return 0
  fi

  local inspect_json meta
  if ! inspect_json=$(run_docker inspect -- "$worker_id" 2>/dev/null); then
    WORKER_STOP_ERROR="Could not inspect demo worker container before shutdown."
    return 1
  fi
  if ! meta=$(jq -er '
    if type != "array" or length != 1 then error("bad_inspect") else .[0] end
    | [
        .Id,
        (.State.Status // ""),
        (.State.Running == true),
        (.State.Paused == true),
        (.State.Restarting == true),
        (.State.OOMKilled == true),
        (if (.State.ExitCode | type) == "number" then (.State.ExitCode | tostring) else "missing" end),
        (.State.Pid // 0),
        (.State.StartedAt // ""),
        (.RestartCount // 0)
      ]
    | .[]
  ' <<<"$inspect_json" 2>/dev/null); then
    WORKER_STOP_ERROR="Demo worker inspect metadata was invalid."
    return 1
  fi

  local -a fields=()
  mapfile -t fields <<<"$meta"
  if (( ${#fields[@]} != 10 )); then
    WORKER_STOP_ERROR="Demo worker inspect metadata was incomplete."
    return 1
  fi
  local initial_id status running paused restarting oom exit_code pid started_at restart_count
  initial_id=${fields[0]}
  status=${fields[1]}
  running=${fields[2]}
  paused=${fields[3]}
  restarting=${fields[4]}
  oom=${fields[5]}
  exit_code=${fields[6]}
  pid=${fields[7]}
  started_at=${fields[8]}
  restart_count=${fields[9]}

  if [[ $running == "false" ]]; then
    if [[ $status == "exited" && $oom == "false" && $exit_code == "0" ]]; then
      return 0
    fi
    WORKER_STOP_ERROR="Demo worker previously exited abnormally (status=${status}, exit_code=${exit_code}, oom_killed=${oom}); inspect logs and follow confirmed-stop recovery in docs/local-development.md if a job claim remains."
    return 1
  fi

  if [[ $status != "running" || $paused == "true" || $restarting == "true" || $oom == "true" || ! $pid =~ ^[0-9]+$ || $pid -le 0 || -z $started_at ]]; then
    WORKER_STOP_ERROR="Demo worker is in an ambiguous or unhealthy state (status=${status}, paused=${paused}, restarting=${restarting}, oom_killed=${oom})."
    return 1
  fi

  if ! run_docker kill --signal=SIGTERM -- "$initial_id" >/dev/null 2>&1; then
    WORKER_STOP_ERROR="Failed to send SIGTERM to demo worker container."
    return 1
  fi

  local deadline=$(( $(date +%s) + timeout ))
  while true; do
    if ! inspect_json=$(run_docker inspect -- "$initial_id" 2>/dev/null); then
      WORKER_STOP_ERROR="Could not observe demo worker container during shutdown."
      return 1
    fi
    if ! meta=$(jq -er '
      if type != "array" or length != 1 then error("bad_inspect") else .[0] end
      | [
          .Id,
          (.State.Status // ""),
          (.State.Running == true),
          (.State.Paused == true),
          (.State.Restarting == true),
          (.State.OOMKilled == true),
          (if (.State.ExitCode | type) == "number" then (.State.ExitCode | tostring) else "missing" end),
          (.State.Pid // 0),
          (.State.StartedAt // ""),
          (.RestartCount // 0)
        ]
      | .[]
    ' <<<"$inspect_json" 2>/dev/null); then
      WORKER_STOP_ERROR="Demo worker inspect metadata became invalid during shutdown."
      return 1
    fi

    fields=()
    mapfile -t fields <<<"$meta"
    if (( ${#fields[@]} != 10 )); then
      WORKER_STOP_ERROR="Demo worker inspect metadata became incomplete during shutdown."
      return 1
    fi
    local cur_id cur_status cur_running cur_paused cur_restarting cur_oom cur_exit cur_pid cur_started cur_rc
    cur_id=${fields[0]}
    cur_status=${fields[1]}
    cur_running=${fields[2]}
    cur_paused=${fields[3]}
    cur_restarting=${fields[4]}
    cur_oom=${fields[5]}
    cur_exit=${fields[6]}
    cur_pid=${fields[7]}
    cur_started=${fields[8]}
    cur_rc=${fields[9]}

    if [[ $cur_id != "$initial_id" || $cur_started != "$started_at" || $cur_rc != "$restart_count" || ( $cur_running == "true" && $cur_pid != "$pid" ) ]]; then
      WORKER_STOP_ERROR="Demo worker instance changed or restarted during shutdown; aborting without removing containers or volumes."
      return 1
    fi
    if [[ $cur_paused == "true" || $cur_restarting == "true" || $cur_oom == "true" ]]; then
      WORKER_STOP_ERROR="Demo worker entered an unexpected state during shutdown (paused=${cur_paused}, restarting=${cur_restarting}, oom_killed=${cur_oom})."
      return 1
    fi
    if [[ $cur_running == "false" ]]; then
      if [[ $cur_status == "exited" && $cur_exit == "0" && $cur_oom == "false" ]]; then
        inspect_and_verify_ownership strict
        [[ $(get_service_running "worker") == "false" ]] || {
          WORKER_STOP_ERROR="Demo worker appeared running again after exit."
          return 1
        }
        return 0
      fi
      if [[ $cur_exit == "137" ]]; then
        WORKER_STOP_ERROR="Demo worker terminated forcibly (exit_code=137); leaving stack intact. Check job claims and follow confirmed-stop recovery in docs/local-development.md."
      else
        WORKER_STOP_ERROR="Demo worker exited unexpectedly during shutdown (status=${cur_status}, exit_code=${cur_exit}, oom_killed=${cur_oom}); leaving stack intact."
      fi
      return 1
    fi
    if (( $(date +%s) >= deadline )); then
      WORKER_STOP_ERROR="Demo worker is still running after ${timeout}s following SIGTERM; did not send SIGKILL and left active work undisturbed."
      return 1
    fi
    sleep 1
  done
}

restore_prior_services_after_reset_abort() {
  inspect_and_verify_ownership probe >/dev/null 2>&1 || return 0
  if (( RESET_PRIOR_POSTGRES || RESET_PRIOR_MCP || RESET_PRIOR_API || RESET_PRIOR_WORKER )); then
    log "Restoring previously running demo services after aborted reset..."
    local -a svcs=()
    # Only start services that are currently stopped, and always pass --no-recreate
    # so abort cleanup can never recreate or SIGKILL a still-running worker.
    if (( RESET_PRIOR_POSTGRES )) && [[ $(get_service_running "postgres") == "false" ]]; then
      svcs+=("postgres")
    fi
    if (( RESET_PRIOR_MCP )) && [[ $(get_service_running "mcp") == "false" ]]; then
      svcs+=("mcp")
    fi
    if (( RESET_PRIOR_API )) && [[ $(get_service_running "api") == "false" ]]; then
      svcs+=("api")
    fi
    if (( RESET_PRIOR_WORKER )) && [[ $(get_service_running "worker") == "false" ]]; then
      # Only restart worker if it had exited cleanly (avoid looping a crashed/forced worker).
      local w_id w_ok="false"
      w_id=$(get_service_container_id "worker")
      if [[ -n $w_id ]]; then
        w_ok=$(run_docker inspect -- "$w_id" 2>/dev/null | jq -r 'if type == "array" and length == 1 and .[0].State.Status == "exited" and .[0].State.OOMKilled != true and .[0].State.ExitCode == 0 then "true" else "false" end' 2>/dev/null || printf 'false')
      fi
      if [[ $w_ok == "true" ]]; then
        svcs+=("worker")
      fi
    fi
    if (( ${#svcs[@]} > 0 )) && [[ -e $STATE_FILE && ! -L $STATE_FILE ]]; then
      if load_state_file 1; then
        run_compose_with_runtime_env up -d --no-build --no-recreate "${svcs[@]}" >/dev/null 2>&1 || \
          warn "Could not automatically restore all demo services; run './scripts/demo.sh status' and './scripts/demo.sh up'."
      fi
    fi
  else
    # Prior state was stopped; stop postgres if reset temporarily started it and worker is not running.
    if [[ $(get_service_running "postgres") == "true" && $(get_service_running "worker") == "false" ]]; then
      run_compose -- stop --timeout "$DEMO_STOP_TIMEOUT_SECONDS" postgres >/dev/null 2>&1 || true
    fi
  fi
}

require_single_json_line() {
  local raw=$1
  local label=$2
  local -a non_empty=()
  local line
  while IFS= read -r line; do
    if [[ $line =~ [^[:space:]] ]]; then
      non_empty+=("$line")
    fi
  done <<<"$raw"
  if (( ${#non_empty[@]} != 1 )); then
    die "Reset aborted: expected exactly one ${label} JSON response line (got ${#non_empty[@]})."
  fi
  printf '%s' "${non_empty[0]}"
}

inspect_reset_safety() {
  local table_raw table_info
  table_raw=$(psql_owner_readonly "
SELECT json_build_object(
  'database', current_database(),
  'has_app_schema', EXISTS (SELECT 1 FROM information_schema.schemata WHERE schema_name = 'app'),
  'has_jobs', EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema = 'app' AND table_name = 'jobs'),
  'has_operations', EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema = 'app' AND table_name = 'operations'),
  'has_runs', EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema = 'app' AND table_name = 'runs'),
  'has_integrations', EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema = 'app' AND table_name = 'integrations'),
  'other_app_tables', (
    SELECT count(*) FROM information_schema.tables
    WHERE table_schema = 'app'
      AND table_name NOT IN ('corpus_snapshots', 'documents', 'chunks', 'active_corpus')
  )
)::text;
") || die "Reset aborted: could not inspect demo database tables (failing closed)."

  table_info=$(require_single_json_line "$table_raw" "schema inspection")
  # Reject fractional/scientific numeric tokens (e.g. 0.0 or 1e2) before JSON parsing.
  if [[ $table_info =~ [0-9]\.[0-9] || $table_info =~ [0-9][eE][+-]?[0-9] ]]; then
    die "Reset aborted: non-integer numeric token in schema inspection response."
  fi

  local table_fields_raw
  if ! table_fields_raw=$(jq -er \
    --arg expected_db "$DEMO_DB_NAME" \
    '
    if type != "object" then error("not_object")
    elif (keys | sort) != ["database","has_app_schema","has_integrations","has_jobs","has_operations","has_runs","other_app_tables"] then error("bad_keys")
    elif .database != $expected_db then error("wrong_db")
    elif (.has_app_schema | type) != "boolean"
      or (.has_jobs | type) != "boolean"
      or (.has_operations | type) != "boolean"
      or (.has_runs | type) != "boolean"
      or (.has_integrations | type) != "boolean" then error("bad_bool")
    elif (.other_app_tables | type != "number" or (isfinite | not) or . < 0 or (floor != .) or ((tostring | test("^[0-9]+$")) | not)) then error("bad_count")
    else
      [.database, (.has_app_schema | tostring), (.has_jobs | tostring), (.has_operations | tostring), (.has_runs | tostring), (.has_integrations | tostring), (.other_app_tables | tostring)]
      | .[]
    end
    ' <<<"$table_info" 2>/dev/null); then
    die "Reset aborted: invalid database inspection response."
  fi

  local -a table_fields=()
  mapfile -t table_fields <<<"$table_fields_raw"
  if (( ${#table_fields[@]} != 7 )); then
    die "Reset aborted: incomplete database inspection response."
  fi
  local db_name has_app_schema has_jobs has_ops has_runs has_integrations other_cnt
  db_name=${table_fields[0]}
  has_app_schema=${table_fields[1]}
  has_jobs=${table_fields[2]}
  has_ops=${table_fields[3]}
  has_runs=${table_fields[4]}
  has_integrations=${table_fields[5]}
  other_cnt=${table_fields[6]}

  [[ $db_name == "$DEMO_DB_NAME" ]] || die "Reset aborted: unexpected database identity."
  [[ $other_cnt =~ ^[0-9]+$ ]] || die "Reset aborted: invalid schema table count."

  if [[ $has_app_schema == "false" ]]; then
    if [[ $has_jobs == "false" && $has_ops == "false" && $has_runs == "false" && $has_integrations == "false" && $other_cnt == "0" ]]; then
      log "Demo database has no app schema yet; safe to recreate."
      return 0
    fi
    die "Reset aborted: inconsistent schema inspection response (app schema absent but tables reported)."
  fi

  if [[ $has_jobs == "false" && $has_ops == "false" && $has_runs == "false" ]]; then
    if [[ $has_integrations == "false" && $other_cnt == "0" ]]; then
      log "Demo database is partially initialized with no job or execution tables; safe to recreate."
      return 0
    fi
    die "Reset aborted: unexpected partial database schema (missing jobs/operations/runs tables)."
  fi
  if [[ $has_jobs != "true" || $has_ops != "true" || $has_runs != "true" ]]; then
    die "Reset aborted: incomplete database execution schema (refusing to assume database is empty)."
  fi

  local counts_raw counts_json
  counts_raw=$(psql_owner_readonly "
SELECT json_build_object(
  'queued_jobs', (SELECT count(*) FROM app.jobs WHERE status = 'queued'),
  'claimed_jobs', (SELECT count(*) FROM app.jobs WHERE status = 'claimed'),
  'recovery_error_jobs', (SELECT count(*) FROM app.jobs WHERE recovery_error IS NOT NULL),
  'unfinished_operations', (SELECT count(*) FROM app.operations WHERE status IN ('pending', 'applied_pending_verification')),
  'applying_runs', (SELECT count(*) FROM app.runs WHERE status IN ('queued', 'running', 'applying')),
  'clarification_runs', (SELECT count(*) FROM app.runs WHERE status = 'clarification_required'),
  'review_runs', (SELECT count(*) FROM app.runs WHERE status = 'candidate_ready_for_review')
)::text;
") || die "Reset aborted: could not inspect app.jobs and app.operations (failing closed)."

  counts_json=$(require_single_json_line "$counts_raw" "safety count")
  if [[ $counts_json =~ [0-9]\.[0-9] || $counts_json =~ [0-9][eE][+-]?[0-9] ]]; then
    die "Reset aborted: non-integer numeric token in job/operation safety response."
  fi

  local counts_fields_raw
  if ! counts_fields_raw=$(jq -er '
    def is_nonneg_int: type == "number" and isfinite and . >= 0 and floor == . and (tostring | test("^[0-9]+$"));
    if type != "object" then error("not_object")
    elif (keys | sort) != ["applying_runs","claimed_jobs","clarification_runs","queued_jobs","recovery_error_jobs","review_runs","unfinished_operations"] then error("bad_keys")
    elif (.queued_jobs | is_nonneg_int)
      and (.claimed_jobs | is_nonneg_int)
      and (.recovery_error_jobs | is_nonneg_int)
      and (.unfinished_operations | is_nonneg_int)
      and (.applying_runs | is_nonneg_int)
      and (.clarification_runs | is_nonneg_int)
      and (.review_runs | is_nonneg_int)
    then
      [
        (.queued_jobs | tostring),
        (.claimed_jobs | tostring),
        (.recovery_error_jobs | tostring),
        (.unfinished_operations | tostring),
        (.applying_runs | tostring),
        (.clarification_runs | tostring),
        (.review_runs | tostring)
      ] | .[]
    else error("bad_count")
    end
  ' <<<"$counts_json" 2>/dev/null); then
    die "Reset aborted: invalid job/operation safety response."
  fi

  local -a count_fields=()
  mapfile -t count_fields <<<"$counts_fields_raw"
  if (( ${#count_fields[@]} != 7 )); then
    die "Reset aborted: incomplete job/operation safety response."
  fi
  local val
  for val in "${count_fields[@]}"; do
    [[ $val =~ ^[0-9]+$ ]] || die "Reset aborted: malformed job/operation safety count."
  done
  local queued claimed recovery_err unfinished_ops applying clar_runs rev_runs
  queued=${count_fields[0]}
  claimed=${count_fields[1]}
  recovery_err=${count_fields[2]}
  unfinished_ops=${count_fields[3]}
  applying=${count_fields[4]}
  clar_runs=${count_fields[5]}
  rev_runs=${count_fields[6]}

  if (( queued > 0 || claimed > 0 || recovery_err > 0 || unfinished_ops > 0 || applying > 0 )); then
    die "Reset refused: active or unresolved work remains (queued_jobs=${queued}, claimed_jobs=${claimed}, recovery_error_jobs=${recovery_err}, unfinished_operations=${unfinished_ops}, applying_runs=${applying}). Complete active runs or follow confirmed-stop recovery in docs/local-development.md before resetting."
  fi
  if (( clar_runs > 0 || rev_runs > 0 )); then
    log "Reset will discard idle waiting runs (clarification_required=${clar_runs}, candidate_ready_for_review=${rev_runs})."
  fi
}

cmd_reset() {
  require_tool flock
  require_tool jq
  require_tool curl
  require_tool uv
  require_tool docker
  check_docker_available
  verify_merged_compose_config
  acquire_lock

  inspect_and_verify_ownership strict

  if (( VOLUME_EXISTS || ${#OWNED_CONTAINER_IDS[@]} > 0 )); then
    load_state_file 0
  fi

  local api_id=""
  if [[ $(get_service_running "api") == "true" ]]; then
    api_id=$(get_service_container_id "api")
  fi
  check_api_port_available "$api_id"

  if (( VOLUME_EXISTS )); then
    [[ $(get_service_running "postgres") == "true" ]] && RESET_PRIOR_POSTGRES=1 || RESET_PRIOR_POSTGRES=0
    [[ $(get_service_running "mcp") == "true" ]] && RESET_PRIOR_MCP=1 || RESET_PRIOR_MCP=0
    [[ $(get_service_running "api") == "true" ]] && RESET_PRIOR_API=1 || RESET_PRIOR_API=0
    [[ $(get_service_running "worker") == "true" ]] && RESET_PRIOR_WORKER=1 || RESET_PRIOR_WORKER=0
    RESET_IN_PROGRESS=1
    RESET_COMMITTED=0

    # Stop API first to close the admission door before inspecting durable state.
    log "Stopping demo API to prevent new submissions or approvals during reset..."
    stop_service_gracefully "api" "$DEMO_STOP_TIMEOUT_SECONDS" || \
      die "Reset aborted: could not stop demo API cleanly."

    # Stop worker gracefully via SIGTERM without escalating to SIGKILL.
    log "Stopping demo worker gracefully (sending SIGTERM, waiting up to ${DEMO_STOP_TIMEOUT_SECONDS}s without SIGKILL)..."
    stop_worker_gracefully "$DEMO_STOP_TIMEOUT_SECONDS" || \
      die "Reset aborted: ${WORKER_STOP_ERROR}"

    # Ensure owned PostgreSQL is running so the actual database state is inspected.
    if [[ $(get_service_running "postgres") != "true" ]]; then
      log "Starting owned demo PostgreSQL temporarily for read-only reset safety check..."
      run_compose_with_runtime_env up -d --no-build postgres || \
        die "Reset aborted: could not start demo PostgreSQL for safety inspection."
      wait_for_postgres_healthy
    fi

    # Record the exact verified PostgreSQL container and backing volume identity
    # before inspecting the database, then verify they match before removal.
    inspect_and_verify_ownership strict
    local inspected_pg_id inspected_pg_started inspected_vol_created inspected_vol_mountpoint
    inspected_pg_id=$(get_service_container_id "postgres")
    [[ -n $inspected_pg_id ]] || die "Reset aborted: managed PostgreSQL container is missing."
    inspected_pg_started=$(jq -r --arg id "$inspected_pg_id" 'map(select(.id == $id)) | .[0].started_at // ""' <<<"$OWNED_SERVICES_JSON")
    inspected_vol_created=$DEMO_VOLUME_CREATED_AT
    inspected_vol_mountpoint=$DEMO_VOLUME_MOUNTPOINT
    [[ $VOLUME_EXISTS == "1" ]] || die "Reset aborted: managed demo volume disappeared before inspection."

    # Inspect actual durable job and operation state (fail closed on any error).
    inspect_reset_safety

    # Confirm admission/execution remain stopped and inspected DB/volume identity is unchanged.
    inspect_and_verify_ownership strict
    if [[ $(get_service_running "api") == "true" || $(get_service_running "worker") == "true" ]]; then
      die "Reset aborted: API or worker became active again during safety check."
    fi
    local check_pg_id check_pg_started
    check_pg_id=$(get_service_container_id "postgres")
    check_pg_started=$(jq -r --arg id "$check_pg_id" 'map(select(.id == $id)) | .[0].started_at // ""' <<<"$OWNED_SERVICES_JSON")
    if [[ $VOLUME_EXISTS != "1" || $check_pg_id != "$inspected_pg_id" || $check_pg_started != "$inspected_pg_started" || $DEMO_VOLUME_CREATED_AT != "$inspected_vol_created" || $DEMO_VOLUME_MOUNTPOINT != "$inspected_vol_mountpoint" ]]; then
      die "Reset aborted: PostgreSQL container or backing volume changed during safety check."
    fi

    # Re-verify volume ownership immediately before removal.
    RESET_COMMITTED=1
    log "Stopping owned demo services and removing verified demo containers..."
    stop_service_gracefully "mcp" "$DEMO_STOP_TIMEOUT_SECONDS" || \
      die "Reset failed while stopping demo MCP."
    stop_service_gracefully "postgres" "$DEMO_STOP_TIMEOUT_SECONDS" || \
      die "Reset failed while stopping demo PostgreSQL."
    run_compose -- down --timeout "$DEMO_STOP_TIMEOUT_SECONDS" >/dev/null || \
      die "Reset failed while removing demo containers."

    # Re-verify ownership and volume identity once more immediately before removing the single target volume.
    inspect_and_verify_ownership strict
    if (( VOLUME_EXISTS )); then
      if [[ $DEMO_VOLUME_CREATED_AT != "$inspected_vol_created" || $DEMO_VOLUME_MOUNTPOINT != "$inspected_vol_mountpoint" ]]; then
        die "Reset aborted: demo volume identity changed before removal."
      fi
      log "Removing exclusively owned demo database volume ${DEMO_VOLUME}..."
      run_docker volume rm -- "$DEMO_VOLUME" >/dev/null || \
        die "Failed to remove verified demo database volume ${DEMO_VOLUME}."
    fi
    DEMO_CORPUS_SNAPSHOT_ID=""
    write_state_file
    RESET_IN_PROGRESS=0
  elif (( ${#OWNED_CONTAINER_IDS[@]} > 0 || NETWORK_EXISTS )); then
    log "Removing leftover owned demo containers/network (no demo database volume present)..."
    stop_service_gracefully "api" "$DEMO_STOP_TIMEOUT_SECONDS" || \
      die "Reset aborted: could not stop demo API cleanly."
    stop_worker_gracefully "$DEMO_STOP_TIMEOUT_SECONDS" || \
      die "Reset aborted: ${WORKER_STOP_ERROR}"
    run_compose -- down --timeout "$DEMO_STOP_TIMEOUT_SECONDS" >/dev/null || \
      die "Reset failed while removing demo containers."
    if [[ -e $STATE_FILE && ! -L $STATE_FILE ]]; then
      load_state_file 0
      DEMO_CORPUS_SNAPSHOT_ID=""
      write_state_file
    fi
  fi

  # Now start fresh from the clean slate (reusing lock in same process).
  log "Starting fresh demo from sequence-1 seed (${DEMO_INITIAL_EVENT})..."
  inspect_and_verify_ownership strict
  check_api_port_available ""
  prepare_python_env
  prepare_embedding_cache
  init_state_file
  build_demo_image_if_needed 0
  local image_id
  image_id=$(get_demo_image_id)
  [[ -n $image_id ]] || die "Demo image ${DEMO_IMAGE} not found after build."
  run_compose_with_runtime_env up -d --no-build postgres || \
    die "Failed to start fresh demo PostgreSQL."
  wait_for_postgres_healthy
  verify_existing_db_bootstrap_and_seed
  run_compose_with_runtime_env up -d --no-build mcp api worker || \
    die "Failed to start fresh demo runtime services."
  wait_for_full_readiness "$image_id"
  print_ready_summary
}

cmd_down() {
  require_tool flock
  require_tool jq
  require_tool docker
  check_docker_available
  acquire_lock

  inspect_and_verify_ownership strict
  if (( ${#OWNED_CONTAINER_IDS[@]} == 0 && NETWORK_EXISTS == 0 )); then
    if (( VOLUME_EXISTS )); then
      log "Demo runtime is already stopped (persistent volume ${DEMO_VOLUME} preserved)."
    else
      log "Demo stack is already stopped (no resources present)."
    fi
    return 0
  fi

  # Stop API first to avoid admitting new requests during shutdown.
  if [[ $(get_service_running "api") == "true" ]]; then
    log "Stopping demo API..."
    stop_service_gracefully "api" "$DEMO_STOP_TIMEOUT_SECONDS" || \
      die "Failed to stop demo API cleanly; leaving remaining resources intact."
  fi

  # Let the worker finish any in-flight job gracefully via SIGTERM (no SIGKILL).
  if [[ -n $(get_service_container_id "worker") ]]; then
    if [[ $(get_service_running "worker") == "true" ]]; then
      log "Stopping demo worker gracefully (sending SIGTERM, waiting up to ${DEMO_STOP_TIMEOUT_SECONDS}s without SIGKILL)..."
    fi
    stop_worker_gracefully "$DEMO_STOP_TIMEOUT_SECONDS" || \
      die "${WORKER_STOP_ERROR} API has been stopped to block new work; wait for active work to finish and retry './scripts/demo.sh down'."
  fi

  # Warn (read-only) if queued or claimed jobs remain persisted in the volume.
  if [[ $(get_service_running "postgres") == "true" && -e $STATE_FILE && ! -L $STATE_FILE ]]; then
    if load_state_file 1; then
      local has_jobs_tbl
      has_jobs_tbl=$(psql_owner_readonly "SELECT EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema = 'app' AND table_name = 'jobs');" 2>/dev/null || true)
      has_jobs_tbl=$(awk 'NF {last=$0} END {print last}' <<<"$has_jobs_tbl")
      if [[ $has_jobs_tbl == "t" ]]; then
        local warn_counts
        warn_counts=$(psql_owner_readonly "SELECT count(*) FILTER (WHERE status = 'queued') || '|' || count(*) FILTER (WHERE status = 'claimed') FROM app.jobs;" 2>/dev/null || true)
        warn_counts=$(awk 'NF {last=$0} END {print last}' <<<"$warn_counts")
        if [[ $warn_counts =~ ^([0-9]+)\|([0-9]+)$ ]]; then
          local q_cnt="${BASH_REMATCH[1]}" c_cnt="${BASH_REMATCH[2]}"
          if (( q_cnt > 0 || c_cnt > 0 )); then
            warn "Preserved demo database contains queued_jobs=${q_cnt}, claimed_jobs=${c_cnt}."
          fi
        fi
      fi
    fi
  fi

  if [[ $(get_service_running "mcp") == "true" ]]; then
    stop_service_gracefully "mcp" "$DEMO_STOP_TIMEOUT_SECONDS" || \
      die "Failed to stop demo MCP cleanly."
  fi
  if [[ $(get_service_running "postgres") == "true" ]]; then
    stop_service_gracefully "postgres" "$DEMO_STOP_TIMEOUT_SECONDS" || \
      die "Failed to stop demo PostgreSQL cleanly."
  fi

  log "Removing owned demo containers and network (preserving database volume and caches)..."
  run_compose -- down --timeout "$DEMO_STOP_TIMEOUT_SECONDS" >/dev/null || \
    die "Failed to remove owned demo containers/network."

  if (( VOLUME_EXISTS )); then
    log "Demo stopped. Persistent volume ${DEMO_VOLUME} and local caches preserved."
  else
    log "Demo stopped."
  fi
}

main() {
  REPO_ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
  STATE_DIR="${REPO_ROOT}/.cache/managed-demo"
  STATE_FILE="${STATE_DIR}/state.json"
  LOCK_FILE="${STATE_DIR}/lifecycle.lock"

  if (( $# == 0 )); then
    usage_error "Missing command."
  fi
  if (( $# == 1 )) && [[ $1 == "-h" || $1 == "--help" ]]; then
    usage
    exit 0
  fi
  if (( $# != 1 )); then
    usage_error "Expected a single command (up, status, reset, or down)."
  fi

  local command=$1
  case $command in
    up)
      cmd_up
      ;;
    status)
      cmd_status
      ;;
    reset)
      cmd_reset
      ;;
    down)
      cmd_down
      ;;
    -*)
      usage_error "Unknown option."
      ;;
    *)
      if [[ $command =~ ^[A-Za-z0-9_.-]{1,32}$ ]]; then
        usage_error "Unsupported command '${command}' (expected: up, status, reset, or down)."
      fi
      usage_error "Unsupported command (expected: up, status, reset, or down)."
      ;;
  esac
}

main "$@"
