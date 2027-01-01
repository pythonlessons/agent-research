# agent-research

agent-research runs Claude web research jobs. It has an HTTP job API, an MCP server, and a command that runs one job from a file.

A caller writes the instructions and the output schema. Only the service keeps the provider key. No prompt is built into the service.

## Quick start

You need [uv](https://docs.astral.sh/uv/) and Python 3.13.

```bash
uv sync --locked
cp config.example.toml config.toml
export RESEARCH_API_KEY="your key"
uv run python -m agent_research.cli run job.json --config config.toml --out results
```

Before you run it, set `base_url` and the prices in `config.toml`. Each run calls the provider and costs money.

A small `job.json`:

```json
{
  "profile": "anthropic",
  "model": "claude-sonnet-5-6",
  "input": "Your research question.",
  "max_usd": "2.00"
}
```

## Job API

Start the API on the loopback address:

```bash
uv run python -m agent_research.cli token
uv run python -m agent_research.cli serve --config config.toml
```

`token` prints a new token and its `token_sha256` line, one time. Put the line into a `[callers.<name>]` table of the configuration. Give the token to the caller. `serve` needs `server.data_dir` in the configuration, or the variable `RESEARCH_DATA_DIR`. The options are `--host` (default `127.0.0.1`) and `--port` (default `8000`).

The service speaks plain HTTP. Do not publish it without TLS. For containers, see [docs/deploy-home.md](docs/deploy-home.md) and [docs/deploy-public-server.md](docs/deploy-public-server.md).

### Endpoints

Each endpoint but `/healthz` needs `Authorization: Bearer <token>`.

| Endpoint | Reply |
|---|---|
| `GET /healthz` | 200 `{"status":"ok"}` |
| `POST /v1/jobs` | 202 `{"id","status"}` for a new job, 200 for a repeat |
| `GET /v1/jobs/{id}` | 200 with the job view |
| `POST /v1/jobs/{id}/cancel` | 200 with the job view |

`POST /v1/jobs` also needs the header `Idempotency-Key`, which holds 1 to 200 printable ASCII characters. The body is a job request. A caller gets one job for each key. The same key with the same body gives the first job. The same key with another body gives 409. Two bodies are the same when they hold the same request. Key order, spacing and a default value that is written out make no difference.

A caller sees only its own jobs. A job of another caller gives 404, like an unknown id.

### Job view

| Field | Meaning |
|---|---|
| `id` | A UUID |
| `status` | `queued`, `running`, `succeeded`, `failed`, `cancelled`, `budget_exceeded` or `interrupted` |
| `scope` | The `scope` of the request, or null |
| `created_at`, `started_at`, `finished_at` | RFC 3339 UTC, or null |
| `progress` | `{requests, searches, fetches, cost_usd}`, updated after each provider request |
| `cost_usd` | The amount charged to the caller so far, as a decimal string |
| `result` | The result of the next sections, or null |
| `error` | `{code, message}`, or null |

### Cancel

A queued job that is cancelled never starts. A running job stops before its next provider request. If the current request ends the job, the job keeps its normal status. A cancel of a finished job changes nothing.

### Errors

An error has the body `{"error":{"code","message"}}`.

| HTTP | Code | Cause |
|---|---|---|
| 401 | `unauthorized` | No token, or an unknown token |
| 402 | `monthly_cap` | The job would pass the monthly cap of the caller |
| 403 | `not_allowed` | The caller cannot use this profile or model |
| 404 | `not_found` | An unknown job, a job of another caller, or an unknown path |
| 405 | `method_not_allowed` | The path does not accept this method |
| 409 | `idempotency_conflict` | The key belongs to a job with another body |
| 413 | `body_too_large` | The body is above 1 MiB |
| 422 | `invalid_request`, `over_maximum`, `unknown_price`, `bad_schema` | The request is not valid, or `max_usd` or a limit is too high |
| 429 | `rate_limited` | Too many requests. `Retry-After` gives the seconds to wait |
| 500 | `internal_error` | An unexpected error |
| 503 | `service_unavailable` | The server configuration cannot run the job, for example a key is missing |
| 503 | `shutting_down` | The service stops and takes no new job |

### Money

Each caller has `max_usd_per_job` and `monthly_usd_cap`. The service accepts a job when this sum is not above the monthly cap:

- The charged cost of the jobs of the caller that finished in the current UTC month.
- `max_usd` of each queued or running job of the caller.
- `max_usd` of the new job.

The check and the reservation run in one database write transaction. A finished job is charged its real cost, which can be above `max_usd` (see the limits of the cost cap). An interrupted job, and a job that crashed, are charged the saved cost plus `headroom_usd` of the model.

### Stop and restart

- On SIGTERM or SIGINT, the service takes no new job and starts no queued job. Running jobs finish.
- A queued job stays queued. It runs after the next start.
- If the process stopped inside a job, the next start marks that job `interrupted`. The job never runs again.
- A queued job of a caller that the configuration no longer allows fails with `not_allowed`.
- One data directory has one process. A second process does not start.

### Retention and logs

The service removes the request, the scope and the result of a finished job after `server.retention_days` days (default 30). It does this at the start and then each hour. The id, caller, status, cost, times, error and idempotency key stay.

Logs hold job ids, caller names, counts, lengths, statuses, costs and error codes. They hold no input, instructions, output, page text, token or key. The service writes no access log.

## MCP server

`serve` also answers MCP over Streamable HTTP at `/mcp`, with the same tokens, caps and rate limits. The tools are `research_start`, `research_status` and `research_cancel`. To add it to Claude Code:

```bash
claude mcp add --transport http --scope user research http://127.0.0.1:8000/mcp --header "Authorization: Bearer <token>"
```

The command stores the token as plain text. Read [docs/mcp.md](docs/mcp.md) first.

## Configuration

The configuration is a TOML file with no secret in it. See `config.example.toml`.

| Table | Fields |
|---|---|
| `profiles.<name>` | `base_url`, `api_key_env` |
| `prices.<model>` | `input`, `output`, `cache_write`, `cache_read` (USD per million tokens), `search_usd`, `headroom_usd` |
| `defaults` | `max_searches`, `max_fetches`, `page_tokens`, `max_tokens`, `timeout_seconds` |
| `maximums` | The same five fields. A job that asks for more gets a refusal and no provider call |
| `server` | `data_dir`, `workers` (jobs at the same time, default 2, at most 32), `retention_days` (default 30), `allowed_hosts` and `allowed_origins` of `/mcp` |
| `callers.<name>` | `token_sha256`, `profiles`, `models`, `monthly_usd_cap`, `max_usd_per_job`, `requests_per_minute`, `mcp_defaults` |

Each amount of USD is at most 1000000000, with at most 6 decimal places. `requests_per_minute` is at most 1000000. An integer field takes a TOML integer only, so `2.0` is refused.

Each field of a caller is required, except `mcp_defaults`. Two callers cannot have the same token. `requests_per_minute` counts each request of the caller in the last 60 seconds, also a read. A request that gets 429 does not count. A restart clears the count.

The base URL must use https. Its host must resolve to public addresses only. The service follows no redirect. It ignores the proxy variables of the environment.

## Job request

| Field | Required | Meaning |
|---|---|---|
| `profile` | yes | A profile of the configuration |
| `model` | yes | A model with a price in the configuration |
| `input` | yes | The user message |
| `max_usd` | yes | The run cap. Above 0, at most 1000000000, with at most 6 decimal places |
| `instructions` | no | The system prompt |
| `output_schema` | no | A JSON Schema object for the output. Without it, the output is free text |
| `effort` | no | `low`, `medium` or `high` |
| `limits` | no | Any field of `defaults`. A limit of 0 for searches or fetches removes that tool |
| `blocked_domains` | no | Domains that the web tools must not use |
| `scope` | no | An opaque string. The job API stores it and returns it in the job view |

The service rejects an unknown field.

`output_schema` supports these keywords: `type`, `properties`, `required`, `additionalProperties`, `items`, `minItems`, `enum`, `const`, `anyOf`, `allOf`, `$ref`, `$defs` and `definitions`. It also accepts `title`, `description`, `default`, `examples`, `format` and `$schema`, which assert nothing. The service refuses another keyword and a recursive schema before any call. Only the root can hold `$schema`. With each `$ref` expanded, a schema can hold at most 2000 subschemas and 32 levels. A `$ref` name holds only letters, digits, `_`, `.` and `-`. It refuses `pattern`, because a hostile regex can run for a very long time after a paid request. It refuses `NaN`, `Infinity` and a number that is too large for JSON. The provider can refuse more than this, for example an object without `"additionalProperties": false`.

## Result

| Field | Meaning |
|---|---|
| `status` | `succeeded`, `failed`, `cancelled`, `budget_exceeded` or `interrupted` |
| `model` | The model of the request |
| `output` | The parsed JSON, the answer text, or null |
| `searched` | `{url, title, page_age}` of each search result |
| `fetched` | `{url}` of each fetched page |
| `queries` | The search queries that the model wrote |
| `usage` | `input_tokens` (uncached), `output_tokens`, `cache_write_tokens`, `cache_read_tokens`, `web_search_requests`, `web_fetch_requests`, `requests` |
| `cost_usd` | A decimal string |
| `error` | `{code, message}`, or null for `succeeded` |

`searched` and `fetched` come only from tool result blocks of the last attempt. `queries` holds the queries of each attempt. A URL that appears only in the text of the model is not in them. The service does not check quotes or claims.

Without a schema, `output` is the text that follows the last tool block.

Error codes: `auth_error`, `permission_error`, `not_found`, `request_too_large`, `invalid_request`, `rate_limited`, `provider_error`, `redirect_refused`, `network_error`, `network_timeout`, `invalid_stream`, `timeout`, `refusal`, `max_tokens`, `unexpected_stop_reason`, `too_many_continuations`, `no_output`, `invalid_output`, `schema_violation`, `budget_exceeded`, `cancelled`, `interrupted` and `internal_error`.

## The `run` command

| Exit status | Meaning |
|---|---|
| 0 | The result is `succeeded` |
| 1 | The command wrote a result with another status |
| 2 | The command refused the job. It made no provider call and wrote no result |

A run that the command does not refuse writes a new file `<job id>.json`. Only the owner can read it. The command never overwrites a file.

The first SIGINT or SIGTERM stops the job before the next request. The current request finishes first. The command then writes a result with the status `interrupted`. If the current request ends the job, the result keeps its normal status. A second signal stops the process at once, and the command writes no result.

## Retries

The service sends a request again after HTTP 429, HTTP 5xx, a network error, a timeout or a broken stream. One request gets at most 2 retries. A retry passes the same checks as a first request.

HTTP 400 starts one new attempt from the first message, with another `x-session-affinity` value. This attempt can use only the searches and fetches that the job has not counted.

`max_uses` limits the uses in one turn. A continuation counts the earlier uses. A retried broken request can repeat searches that no usage reports.

## Limits of the cost cap

Before each request, the service checks that `cost_usd + headroom_usd` is not more than `max_usd`. The cap is not exact:

- One request can cost more than `headroom_usd`. The real cost can then exceed `max_usd`.
- A failed request can report a part of its usage, or none. The service charges the larger of `headroom_usd` and the price of the reported part.
- Usage that no reply reports can still exceed this bound, in one request or in several.
- A retried broken request can repeat searches that no usage reports.
- `cost_usd` uses the prices of your configuration. It is not the invoice of the provider.

Choose `headroom_usd` for the most expensive single request that your limits allow.

## Other limits

- The address check of the base URL runs before the job. The connection resolves the host again, so the check does not stop DNS rebinding.
- Page text and search titles are untrusted data. The service returns them as data only.

## Development

```bash
uv run pytest -q
uv run ruff check .
uv run ruff format --check .
```

The tests use a fake provider below the real SDK client. They make no paid call.
