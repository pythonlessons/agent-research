# MCP server

`serve` also answers MCP over Streamable HTTP at `/mcp`. It uses the same jobs, tokens, caps and rate limits as the [job API](../README.md#job-api).

## Server setup

There is nothing to turn on. Each `[callers.<name>]` token works on `/mcp`.

Optionally, give a caller defaults for the MCP tools:

```toml
[callers.example.mcp_defaults]
profile = "anthropic"
model = "claude-sonnet-5-6"
max_usd = 1.00
limits = { max_searches = 5, max_fetches = 5 }
```

- Each field is optional. Without a default, the call must give `profile`, `model` and `max_usd`.
- An argument of a call wins over the default. A `limits` argument replaces the whole default `limits`.
- The caller rules also apply to a default. A default model must be in `models`, and a default `max_usd` must not be above `max_usd_per_job`.

The endpoint accepts only known `Host` and `Origin` values:

| Setting | Default |
|---|---|
| `server.allowed_hosts` | `localhost:*`, `127.0.0.1:*`, `[::1]:*`, `research-api:8000` |
| `server.allowed_origins` | `http://localhost:*`, `http://127.0.0.1:*`, `http://[::1]:*` |

- `research-api:8000` is the address of the service on the shared network of `compose.yaml`.
- A list in the configuration replaces the default list. Add each local value that you still need.
- A `:*` entry matches each port. A value without a port needs its own entry.
- A refused `Host` gets HTTP 421. A refused `Origin` gets HTTP 403. A request without `Origin` passes this check. The server log holds the refused value.

## Authorization

`/mcp` takes a static bearer token in the `Authorization` header. It is not the OAuth 2.1 flow of the MCP specification, which is optional there. The server publishes no OAuth metadata.

A client that cannot send a custom header cannot connect. A browser client cannot connect either, because the server answers no CORS preflight request.

## Add the server to Claude Code

**WARNING:** The command writes the token as plain text into the settings of Claude Code. The token also stays in your shell history. Never use `--scope project`. It writes the token into `.mcp.json` of the repository.

1. Start the service as in the [README](../README.md#job-api), or as in [deploy-home.md](deploy-home.md). The container publishes no port by default. To reach it from this host, also do [Reach it from the host](deploy-home.md#reach-it-from-the-host).

   Check: `curl http://127.0.0.1:8000/healthz` returns `{"status":"ok"}`.

2. Add the server for all your projects. Put your token in place of `<token>`.

   ```bash
   claude mcp add --transport http --scope user research http://127.0.0.1:8000/mcp --header "Authorization: Bearer <token>"
   ```

3. Check the connection.

   ```bash
   claude mcp list
   ```

   Check: the line of `research` shows that it is connected. If not, make sure that the token and the URL are correct.

4. To remove the server, run `claude mcp remove research --scope user`.

## Tools

**WARNING:** Put no private data into `input` or `instructions`. Web search and web fetch can send it to other servers. The result text comes from web pages and can carry prompt injection to the agent that reads it.

| Tool | Arguments | Reply |
|---|---|---|
| `research_start` | The fields of a [job request](../README.md#job-request) and `idempotency_key`. Only `input` is always required | `id`, `status`, `idempotency_key`, `max_usd` |
| `research_status` | `job_id`, `full_sources` (default false) | The job view without `scope`, and the result |
| `research_cancel` | `job_id` | `id`, `status`, `cost_usd` |

Each new `research_start` spends money. It returns at once, and the job runs for minutes.

**To repeat a start safely**, give your own `idempotency_key` and use it again. Without it, the server makes a new key, so a second call makes a second job. The key is shared with the `Idempotency-Key` of the job API. If the defaults of the caller change between two calls, the repeat can get `idempotency_conflict`.

### The status reply

- The result holds `model`, `output`, `counts` and `searched`.
- By default, `searched` holds at most 20 URLs. With `full_sources`, it holds `{url, title, page_age}` of each page, and the reply also holds `fetched` and `queries`.
- The reply is at most 60,000 bytes. A longer `output` is cut at 48,000 bytes, or at 24,000 bytes with `full_sources`. Then the lists take the room that stays.
- The field `cut` says what did not fit: `output_chars`, or the number of entries of a list.
- A cut structured output is the start of its JSON text.
- The job API returns the full result: `GET /v1/jobs/{id}`.
- The output, URLs, titles and queries are untrusted web content.

### Errors

A refused call is a tool result with `isError` and the text `<code>: <message>`. The codes are those of the [job API](../README.md#errors). An unknown tool is a JSON-RPC error.

Some refusals are HTTP errors, not tool results: 401 `unauthorized`, 429 `rate_limited`, 413 for a body above 1 MiB, 421 for the `Host`, 403 for the `Origin` and 405 for the method. `/mcp` takes only `POST`.

Each HTTP request that passes the `Host`, `Origin` and token checks counts against `requests_per_minute`. The requests that connect a client and list the tools count too.

## Protocol

The server uses the official Python SDK `mcp`. It serves the MCP revision `2026-07-28` and the earlier revisions of the SDK, which start with `initialize`. It is stateless: it makes no session id. It offers no task extension, so a client reads the status with `research_status`.

## On a public host

Do all steps of [deploy-public-server.md](deploy-public-server.md) first. For `/mcp`, also do these steps.

**WARNING:** Never publish `/mcp` without TLS. Each person on the path can read the token and spend your money.

1. Add the public host name to `server.allowed_hosts`. Without it, each request through the proxy gets HTTP 421.

   ```toml
   [server]
   allowed_hosts = ["research.example.com", "research-api:8000"]
   ```

2. Make the proxy send the `Host` of the client, or add the value that the proxy sends.
3. Give each client its own caller, with its own token, `monthly_usd_cap`, `max_usd_per_job` and `requests_per_minute`.
4. Make the service again, so that it reads the configuration.
5. Check from another host:

   ```bash
   curl -i -X POST https://<your host name>/mcp
   ```

   Check: the reply is HTTP 401. HTTP 421 means that the host name is not in `allowed_hosts`.
