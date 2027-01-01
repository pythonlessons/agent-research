# Constraints

## Critical

1. The repository holds no secret. The configuration names the environment variable of each key.
2. Outbound calls go only to the configured base URLs. The URL is https, its host is public, and no redirect is followed.
3. The code contains no prompt. A caller sends all instructions with its job.
4. Logs and error messages hold no prompt text, page text, output text or key. They hold counts, lengths and codes.
5. A request holds no `metadata`, no beta header and no `cache_control` at its root.
6. `searched` and `fetched` come only from tool result blocks.
7. The service checks the run cap before each provider request. A model with no price is refused.
8. A job with a limit above `maximums` is refused before any call.

9. Each read and change of a job is scoped to its caller. A foreign job answers like an unknown one.
10. The monthly cap check and the reservation run in one `BEGIN IMMEDIATE` transaction.
11. A job that was `running` when the process stopped never runs again.
12. The configuration holds only the SHA-256 of a caller token.
13. `/mcp` checks `Host`, `Origin` and the bearer token before it reads a body.
14. The caller name of an MCP call comes from its own request, never from a shared variable.
15. Each number of a job request and of the configuration has bounds. An amount of USD uses `Usd` or `Money`.

## Major

- The SDK retries nothing (`max_retries=0`). `loop.py` owns each retry, and each retry has a bound.
- Money is `Decimal`.
- One process and one uvicorn worker own the data directory.
- Rules of the job API live in `service.py`. Route handlers and MCP tools hold no rule.
- No unexpected exception leaves an MCP tool handler, because the SDK would log its text.
- Page text is untrusted data.
- Tests make no paid call.
- The field names of the job request and the job result are a contract.
