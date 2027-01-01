# ADR-003 — MCP is a second transport in the API process (2027-01-01)

## Context

MCP clients need to start and read research jobs. A job runs for minutes. The job rules are in `service.py`.

## Decision

1. The API app serves MCP over Streamable HTTP at `/mcp`. There is no second process, because one process owns the data directory.
2. The official SDK `mcp` 2.4 serves the protocol, stateless and with JSON replies.
3. The code uses the low-level `Server` of the SDK, not `MCPServer`. `MCPServer` puts input values into the text of an argument error.
4. Authorization is the static bearer token of the caller. It is not OAuth, and the server publishes no OAuth metadata.
5. The `/mcp` route checks `Host`, `Origin` and the token before it reads the body. The caller name stays in the ASGI scope of the request.
6. Three tools start, read and cancel a job. The SDK has no task extension.
7. A caller can have `mcp_defaults`. `Service.submit_with_defaults` applies them, so the MCP layer holds no job rule.
8. The telemetry middleware of the SDK is removed, as FastAPI telemetry is off.

## Consequences

- A client without custom header support cannot connect.
- A status reply is at most 60,000 bytes. The job API returns the full result.
- `mcp` brings more dependencies, among them `cryptography` and `pyjwt`.
- The route uses the session manager and the `Host` check of the SDK. The dependency is limited to one minor version.
