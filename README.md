# agent-research

agent-research runs one Claude web research job from a command. A job file holds the input. The command writes a result file.

A caller writes the instructions and the output schema. Only the service keeps the provider key. No prompt is built into the service.

This first version has no HTTP server, no authentication and no database.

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
  "profile": "main",
  "model": "claude-sonnet-5-6",
  "input": "Your research question.",
  "max_usd": "2.00"
}
```

## Configuration

The configuration is a TOML file with no secret in it. See `config.example.toml`.

| Table | Fields |
|---|---|
| `profiles.<name>` | `base_url`, `api_key_env` |
| `prices.<model>` | `input`, `output`, `cache_write`, `cache_read` (USD per million tokens), `search_usd`, `headroom_usd` |
| `defaults` | `max_searches`, `max_fetches`, `page_tokens`, `max_tokens`, `timeout_seconds` |
| `maximums` | The same five fields. A job that asks for more gets a refusal and no provider call |

The base URL must use https. Its host must resolve to public addresses only. The service follows no redirect. It ignores the proxy variables of the environment.

## Job request

| Field | Required | Meaning |
|---|---|---|
| `profile` | yes | A profile of the configuration |
| `model` | yes | A model with a price in the configuration |
| `input` | yes | The user message |
| `max_usd` | yes | The run cap |
| `instructions` | no | The system prompt |
| `output_schema` | no | A JSON Schema object for the output. Without it, the output is free text |
| `effort` | no | `low`, `medium` or `high` |
| `limits` | no | Any field of `defaults`. A limit of 0 for searches or fetches removes that tool |
| `blocked_domains` | no | Domains that the web tools must not use |
| `scope` | no | An opaque string. This version does not use it |

The command rejects an unknown field.

`output_schema` supports these keywords: `type`, `properties`, `required`, `additionalProperties`, `items`, `minItems`, `enum`, `const`, `anyOf`, `allOf`, `$ref`, `$defs`, `definitions` and `pattern`. It also accepts `title`, `description`, `default`, `examples`, `format` and `$schema`, which assert nothing. The command refuses another keyword and a recursive schema before any call. Only the root can hold `$schema`. With each `$ref` expanded, a schema can hold at most 2000 subschemas and 32 levels. A `$ref` name holds only letters, digits, `_`, `.` and `-`. A `pattern` follows the Python `re` rules. For example, `^a$` also accepts `a` with one line break after it. The provider can refuse more than this, for example an object without `"additionalProperties": false`.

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

## Command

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
