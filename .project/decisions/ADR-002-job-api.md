# ADR-002 — The job API is one process with SQLite (2027-01-01)

## Context

A research job runs for minutes and costs money. Several callers need separate jobs and separate spend limits. The service must fit on one small host.

## Decision

1. FastAPI and one uvicorn process serve the API. A thread pool runs the jobs.
2. SQLite in WAL mode stores the jobs. A lock file gives the data directory to one process.
3. `service.py` holds each rule. HTTP is a thin layer, so that MCP can use the same calls.
4. A caller token is 32 random bytes. The configuration holds its SHA-256.
5. A submit with a known idempotency key returns its job before the caller rules run. A later rule change does not hide a job.
6. A finished job counts in the month of its end time. An open job counts with `max_usd` in each month.
7. The service stores `headroom_usd` with each job, so that a restart can charge a job after a price change.
8. A queued job runs only when its caller is still allowed to use its profile and model.
9. FastAPI telemetry is off, because spans can hold request data.
10. `output_schema` no longer accepts `pattern`. A hostile regex can run for a very long time after a paid request.

## Consequences

- The service does not scale to a second process.
- The rate limit counts are in memory. A restart clears them.
- A job that runs longer than the stop grace period of the container becomes `interrupted`.
- The idempotency key and the request hash stay after the purge of the content.
- A caller that used `pattern` gets `bad_schema`.
