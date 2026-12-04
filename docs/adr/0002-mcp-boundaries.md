# ADR 2 — Scope diagnostic tools through MCP

**Decision.** Use authenticated Streamable HTTP with a separate service
credential. The MCP server maps the credential to an authorized integration
and corpus scopes. Registered tools return integration context, request and
delivery observations, isolated baseline trials, document hits, and scoped
evidence. The worker discovers and validates the allowed tool schemas before
mapping them to model declarations.

**Trade-off.** A private service adds a network boundary and requires scope
and catalog checks at startup. It lets the same observations be exercised
independently of Gemini through the MCP client. Persistent config changes
are performed by the approved executor, outside the diagnostic tool surface.
Local access uses loopback or the private Compose network. GKE MCP uses an
internal service with network policy.

[MCP server](../../src/api_debugger/mcp_server.py) ·
[Client and search examples](../pagination-scenario.md#read-only-mcp-observations) ·
[Private deployment](../gcp-deployment.md)
