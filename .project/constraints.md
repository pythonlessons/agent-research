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

## Major

- The SDK retries nothing (`max_retries=0`). `loop.py` owns each retry, and each retry has a bound.
- Money is `Decimal`.
- Page text is untrusted data.
- Tests make no paid call.
- The field names of the job request and the job result are a contract.
