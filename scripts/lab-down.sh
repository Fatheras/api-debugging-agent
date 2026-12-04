#!/usr/bin/env bash
set -euo pipefail
umask 077

usage() {
  printf 'Usage: %s PROJECT STATE_BUCKET [--apply]\n' "${0##*/}"
  printf 'Show the lab destroy plan. With --apply, review the plan and confirm interactively.\n'
}

die() {
  printf '%s\n' "$*" >&2
  exit 1
}

if [[ $# == 1 && $1 == --help ]]; then
  usage
  exit 0
fi
if [[ $# -lt 2 || $# -gt 3 || ( $# == 3 && $3 != --apply ) ]]; then
  usage >&2
  exit 2
fi

project=$1
bucket=$2
mode=${3:-}
[[ $project =~ ^[a-z][a-z0-9-]{4,28}[a-z0-9]$ ]] || die 'Provide the expected GCP project ID.'
[[ $bucket =~ ^[a-z0-9][a-z0-9._-]{1,61}[a-z0-9]$ ]] || die 'Provide the expected Terraform state bucket name.'
if [[ $mode == --apply && ! -t 0 ]]; then
  die 'Apply requires a terminal for confirmation.'
fi

repo=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
lab="$repo/infra/lab"
backend="$lab/.terraform/terraform.tfstate"

# Keep Terraform on the lab initialization and pass only the arguments below.
unset TF_DATA_DIR TF_CLI_ARGS TF_CLI_ARGS_workspace TF_CLI_ARGS_output
unset TF_CLI_ARGS_plan TF_CLI_ARGS_show TF_CLI_ARGS_apply

jq -e --arg bucket "$bucket" '
  .backend.type == "gcs" and
  .backend.config.bucket == $bucket and
  .backend.config.prefix == "lab"
' "$backend" >/dev/null || die 'Initialize infra/lab with the expected GCS bucket and lab prefix.'

tf() {
  terraform -chdir="$lab" "$@"
}

[[ $(tf workspace show) == default ]] || die 'Select the default lab workspace.'
[[ $(tf output -raw project_id) == "$project" ]] || die 'The current lab state project does not match.'

printf 'Project %s, state gs://%s/lab/default.tfstate\n' "$project" "$bucket"
plan=$(mktemp "${TMPDIR:-/tmp}/api-debugger-lab-down.XXXXXXXX")
trap 'rm -f -- "$plan"' EXIT
if ! plan_output=$(tf plan -destroy -input=false -lock-timeout=60s -no-color -out="$plan" 2>&1); then
  die "$plan_output"
fi

# Check the saved plan before exposing the apply path. An address from another
# stack or a removed resource needs explicit state review outside this script.
tf show -json "$plan" | jq -e --arg project "$project" '
  .variables.project_id.value == $project and
  ([.configuration.root_module.resources[] | select(.mode == "managed") | .address] as $lab
  | all(.resource_changes[]?;
      .change.actions as $actions
      | if $actions == ["delete"] then
          . as $resource
          | (.module_address == null)
          and ($lab | index($resource.type + "." + $resource.name) != null)
          and (.type != "google_storage_bucket" and .type != "google_artifact_registry_repository")
          and (.type != "google_project_service" or .change.before.disable_on_destroy == false)
          and ((.change.before.project // $project) == $project)
        else $actions == ["no-op"] or $actions == ["read"]
        end))
' >/dev/null || die 'The destroy plan includes a project or resource outside the expected lab scope.'

tf show -no-color "$plan"
if [[ $mode == --apply ]]; then
  confirmation="destroy $project"
  printf '\nType %s to apply this reviewed plan: ' "$confirmation"
  IFS= read -r response
  [[ $response == "$confirmation" ]] || die 'Confirmation did not match.'
  tf apply -input=false -lock-timeout=60s "$plan"
fi
