# ADR 1 — Compare adaptive and fixed evidence collection

**Decision.** The runtime worker uses the adaptive LangGraph workflow. It
lets Gemini choose its next authorized observation, ask for missing intent,
or propose a typed patch within the run budgets. The evaluation's fixed
workflow prefetches context, a standard observation, and versioned docs.
In the Phase 6 comparison it could also request follow-up evidence. Both
workflows share the provider mode, fixture, scope, budget settings, patch
policy, and verifier for each paired comparison.

**Trade-off.** Prefetch gives a repeatable starting set and spends context
even when a clarification would suffice. Adaptive selection can defer that
cost, but its tool sequence and input growth vary by run. Keep deterministic
and blind-search baselines to measure what model-driven selection adds.
The held-out results establish no advantage in verified resolution for either
live workflow.

[Graph and fixed prefetch](../../src/api_debugger/investigation.py) ·
[Evaluation runner](../../src/api_debugger/evaluation_run.py) ·
[Measured comparison](../evaluation.md)

[ADR 2 — MCP boundaries](0002-mcp-boundaries.md) ·
[ADR 3 — Retrieval](0003-versioned-hybrid-retrieval.md) ·
[ADR 4 — Approval and verification](0004-approval-and-verification.md)
