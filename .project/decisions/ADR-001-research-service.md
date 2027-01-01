# ADR-001 — Research jobs run in their own service (2027-01-01)

## Context

Several applications can need web research with the server tools of Claude. A research call is long, costs money and needs a provider key.

## Decision

1. Research runs in its own service.
2. Each caller writes its own instructions and output schema. The code contains no prompt.
3. The service holds the provider keys. A configuration profile names the environment variable of a key.
4. Each job has a run cap, `max_usd`. Before each request, the service reserves `headroom_usd` of the model.
5. `searched` holds only URLs of tool result blocks. The text of the model never adds a URL.
6. The official `anthropic` SDK sends each request. Its own retries are off, and the job loop decides each retry.

## Consequences

- The run cap is not exact. One request can cost more than the headroom, and a broken request can report only a part of its usage, or none.
- A caller must send its instructions with each job.
- The SDK sends its own `anthropic-version` value. The service sends the key in the `x-api-key` header, which gateways read.
- `jsonschema` validates the output. An allowlist refuses each keyword that the service does not support.
- The size limits bound `$ref` expansion only. They do not bound the time of a `pattern` regex.
