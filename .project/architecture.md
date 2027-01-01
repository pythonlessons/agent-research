# Architecture

One Python package, `agent_research`, and one command.

| Module | Responsibility |
|---|---|
| `cli.py` | Read the files, refuse a bad job, handle stop signals, write the result file |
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

## Interfaces for later phases

- `prepare_job(request, config, *, env, resolve)` returns a `PreparedJob`.
- `run_job(job, *, hooks, transport, sleep, clock)` returns a `JobResult`.
- `Hooks(cancel, interrupted, progress)` holds the callables of the caller. `progress` gets `Progress(requests, searches, fetches, cost_usd)`.

A later phase adds a FastAPI job API, SQLite and MCP in one process.
