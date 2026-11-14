# Manual Phase 0 Gemini/MCP probe

Round-trip live result: **passed**, as reported by the operator in
[compatibility.md](compatibility.md). Automated implementation checks used stub
transports. The structured-output live result is recorded separately below.

Use CPython 3.13.18 and `uv sync --frozen`. The probe uses Google Cloud ADC,
`google-genai` GenerateContent, and your existing verified model/project/location/
API-version settings. It starts its own synthetic customer API and official MCP
Streamable HTTP server on ephemeral loopback ports. No separate service is needed.

Run the following in Bash from the repository. Keep your existing four target
settings exported (do not source `.env.example` over your real target settings).
If needed, establish ADC first with `gcloud auth application-default login`.
The pricing prompts require the current applicable USD rates for your chosen
model, including thought/output pricing. They are operator estimates, not a
provider billing cap. The revision identifies the source/date of those rates.

```bash
# Require the existing target configuration; no model or API-version fallback.
: "${AGENT_MODEL_ID:?export your verified model ID}"
: "${GOOGLE_CLOUD_PROJECT:?export your Google Cloud project}"
: "${GOOGLE_CLOUD_LOCATION:?export the verified location}"
: "${AGENT_MODEL_API_VERSION:?export the verified API version}"
export AGENT_MODEL_ID GOOGLE_CLOUD_PROJECT GOOGLE_CLOUD_LOCATION AGENT_MODEL_API_VERSION
unset GOOGLE_API_KEY GEMINI_API_KEY
export LANGGRAPH_STRICT_MSGPACK=true
export APP_EXPOSURE_MODE=private ARTIFACT_BACKEND=local
export MAX_MODEL_TURNS=2 MAX_TOOL_CALLS=1 MAX_TRIALS=1
export MAX_LAB_HTTP_REQUESTS=1 MAX_ATTEMPTS_PER_REQUEST=1
export MAX_RUN_TOKENS=40000 MAX_MODEL_OUTPUT_TOKENS=1024
export MAX_ACTIVE_SECONDS=120 MAX_ESTIMATED_RUN_COST=0.50
export PROBE_REQUEST_TIMEOUT_SECONDS=20 PROBE_INPUT_TOKEN_ALLOWANCE=16000
read -r -p 'Current input USD per million tokens: ' PROBE_INPUT_USD_PER_MILLION
read -r -p 'Current output USD per million tokens: ' PROBE_OUTPUT_USD_PER_MILLION
read -r -p 'Pricing source/revision/date: ' PROBE_PRICING_REVISION
export PROBE_INPUT_USD_PER_MILLION PROBE_OUTPUT_USD_PER_MILLION PROBE_PRICING_REVISION
uv run --frozen python -m api_debugger.cli preflight --component worker --mode live --live-probe
```

If using the implementation session's temporary tool installation, first export
`PATH=/tmp/api-debugger-tools:$PATH`, `UV_CACHE_DIR=/tmp/api-debugger-uv-cache`,
and `UV_PYTHON_INSTALL_DIR=/tmp/api-debugger-python`. Ensure `UV_OFFLINE` is unset
for initial installation; uv itself may run offline once dependencies are installed.

The probe reserves two input/output allowances and their estimated USD cost before
allowing an experiment, and reserves each attempt before dispatch. It refuses
insufficient time, token, or cost allowances. Serialized UTF-8 history and config
size are checked against the input allowance before each send. This is a deliberately
conservative size estimate for this tiny text/tool probe, not a provider tokenizer.
Reported over-allowance usage stops continuation. Reservations are retained on
success, failure, or unknown outcome; there is no local retry or refund.

Hard limits are two physical GenerateContent requests, one MCP tool invocation,
and one lab HTTP request, even when environment ceilings are larger. SDK retries,
automatic function execution, and automatic response continuation are disabled.
Turn one requests the discovered no-argument diagnostic tool. The original ordered
model content is serialized into a versioned JSON envelope with tagged base64 bytes
and reloaded into the pinned SDK types. Turn two includes that content, the call ID
when present, and the actual MCP structured result. A final answer passes only if
it includes the observed first customer ID; the answer/transcript/signatures are
not printed. This checks observed-value grounding, not general diagnosis quality.

The CLI prints sanitized check statuses and counters. A failure prints only a
safe `probe_failed` classification; it does not dump provider errors, ADC values,
model output, or tool arguments. Plain preflight remains offline, even in live mode.
An unsuccessful manual run may consume reserved/provider resources; rerunning is
a new manual experiment with fresh limits.

Durable accounting is **pending**. Reservations are process-local and do not
survive a crash or prevent a second process from spending. There is no database
checkpoint/restart claim, price verification, or provider-account billing guarantee.
The broader multiple-call/schema/structured-final-report Phase 0 probes remain open.

## Structured-output probe

Structured-output live result: **not_run** until the operator runs it. Automated
verification uses the existing stub HTTP transport. The separately recorded
round-trip live success does not establish structured-output support.

Reuse the ADC, target, pricing, and timeout environment above. This selector
sends exactly one GenerateContent request, with JSON MIME type and a response
schema requiring `summary` and integer `observed_record_count`. It uses a small
synthetic observation of two customer records and a continuation marker, without
starting MCP or the HTTP lab. Strict Pydantic validation rejects coercion and
extra fields, and the reported count must equal the input observation. Failure
returns a sanitized `probe_failed` error without model output or validation text.
Retries, automatic function execution, and automatic continuation are disabled.

```bash
export MAX_MODEL_TURNS=1 MAX_ATTEMPTS_PER_REQUEST=1
uv run --frozen python -m api_debugger.cli preflight --component worker --mode live --live-probe --probe structured-output
```

The probe reserves one request's token/cost allowance through the same process-local
reservation path and checks time and input size before sending. The existing
positive worker settings remain required; keep the other environment values
above. There is no output-repair request. Durable accounting remains pending.
A selector requires `--live-probe`; plain preflight remains offline.

With no `--probe` selector, `--live-probe` still selects the two-request MCP
round trip. `--probe round-trip` selects it explicitly; restore
`MAX_MODEL_TURNS=2` before switching back to that probe.
