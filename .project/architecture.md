# Architecture

One Python package, `agent_research`, with the commands `run`, `serve` and `token`.

| Module | Responsibility |
|---|---|
| `cli.py` | The commands. `run` reads the files, handles stop signals and writes the result file |
| `server.py` | One uvicorn process. A stop signal stops the intake of jobs at once |
| `api.py` | HTTP only: routes, body read limit, error replies, the `/mcp` route and the lifespan |
| `mcp_api.py` | MCP only: Host, Origin and token checks, the three tools, the size of a reply |
| `service.py` | The rules of the job API: `authenticate`, `submit`, `submit_with_defaults`, `get`, `cancel`, purge, restart |
| `runner.py` | Bounded thread pool that runs queued jobs and records their outcome |
| `store.py` | SQLite (WAL) and the data directory lock. The only module with SQL |
| `auth.py` | Caller tokens and the request rate |
| `config.py` | Load the TOML configuration |
| `models.py` | The job request, the job result and the refusal error |
| `loop.py` | Prepare and run one job: tool loop, continuations, retries, run cap |
| `providers.py` | Base URL rule, key, SDK client, deadline, error classes. The only module that sends a request |
| `sources.py` | Pages and queries from tool result blocks |
| `cost.py` | Usage and cost |
| `schema.py` | Keyword allowlist and size limits of `output_schema`, then validation with `jsonschema` |

## Flow

1. `prepare_job` checks the profile, the price, the schema, the key and the base URL. It raises `JobRefusedError` before any call.
2. `run_job` sends requests until the model ends its turn or a check stops the job.
3. `run_job` returns a `JobResult` for every status.

## Job API flow

1. `authenticate(token)` returns the caller name and counts the request.
2. `submit` parses the request, returns the job of a known key, checks the caller rules and calls `prepare_job`.
3. `Store.reserve` checks the key and the monthly cap and inserts the job in one write transaction.
4. `Runner` claims a queued job, calls `run_job` and charges the caller.
5. At the start, a job that is still `running` becomes `interrupted`.

## MCP flow

1. `McpEndpoint` checks `Host` and `Origin`, then calls `authenticate` once for the HTTP request.
2. The SDK session manager reads the body, at most 1 MiB, and calls the tool handler.
3. The handler reads the caller name from the ASGI scope of its request and calls the service in a thread.

## Interfaces for transports

- `prepare_job(request, config, *, env, resolve)` returns a `PreparedJob`.
- `run_job(job, *, hooks, transport, sleep, clock)` returns a `JobResult`.
- `Hooks(cancel, interrupted, progress)` holds the callables of the caller. `progress` gets `Progress(requests, searches, fetches, cost_usd)`.
- `Service.authenticate(token)`, `submit(caller, idempotency_key, payload)`, `submit_with_defaults(caller, idempotency_key, fields)`, `get(caller, job_id)` and `cancel(caller, job_id)` are the only calls that a transport needs. They raise `ServiceError` with a `code`.
- The HTTP API and MCP call the same `Service` object.
