# Named Phase 8 live webhook smoke profile.
# Preserves the published Phase 6 total token, cost, and attempt limits while
# setting a measured per-request serialized input ceiling (64,000 bytes) after
# bounding model-facing search_docs and read_evidence payloads.
# Source from the repository root before starting the live worker:
#   source scripts/profile-live-webhook-smoke.sh

if [[ -z "${GOOGLE_CLOUD_PROJECT:-}" ]] && command -v gcloud >/dev/null 2>&1; then
  GOOGLE_CLOUD_PROJECT="$(gcloud config get-value project 2>/dev/null || true)"
fi
: "${GOOGLE_CLOUD_PROJECT:?export GOOGLE_CLOUD_PROJECT before sourcing this profile}"
export GOOGLE_CLOUD_PROJECT

export AGENT_MODE=live
export AGENT_MODEL_ID=gemini-3.8-flash
export GOOGLE_CLOUD_LOCATION=global
export AGENT_MODEL_API_VERSION=v1
export PROBE_INPUT_USD_PER_MILLION=0.75
export PROBE_OUTPUT_USD_PER_MILLION=3.75
export PROBE_PRICING_REVISION=vertex-gemini-3.8-flash-global-2026-11-29
export MAX_MODEL_TURNS=15
export MAX_TOOL_CALLS=25
export MAX_TRIALS=3
export MAX_LAB_HTTP_REQUESTS=100
export MAX_ATTEMPTS_PER_REQUEST=3
export MAX_ACTIVE_SECONDS=300
export MAX_RUN_TOKENS=300000
export MAX_MODEL_OUTPUT_TOKENS=4096
export MAX_ESTIMATED_RUN_COST=0.30
export PROBE_INPUT_TOKEN_ALLOWANCE=64000
export PROBE_REQUEST_TIMEOUT_SECONDS=30
export ARTIFACT_BACKEND=local
export LANGGRAPH_STRICT_MSGPACK=true
