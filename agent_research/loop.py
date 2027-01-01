"""One research job: the server tool loop, its continuations and retries, and the run cap."""

import json
import logging
import math
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

import httpx2

from .config import Config, Price
from .cost import Ledger
from .models import JobError, JobRefusedError, JobRequest, JobResult, Limits, Progress, Status
from .providers import ProviderClient, ProviderError, Resolver, check_base_url, read_api_key, resolve_host, safe_token
from .schema import SchemaError, check_schema, violation
from .sources import collect_sources, utf8_safe

logger = logging.getLogger(__name__)

MAX_RETRIES = 2
RETRY_DELAY_SECONDS = 1
MIN_CONTINUATIONS = 3
# The server tool loop pauses after this many iterations, so more tool uses need more continuations.
SERVER_LOOP_ITERATIONS = 10
# A result cannot be serialized past about 250 levels.
MAX_OUTPUT_DEPTH = 100


@dataclass(frozen=True, slots=True)
class PreparedJob:
    """A job that passed every check that needs no provider call."""

    request: JobRequest
    limits: Limits
    price: Price
    base_url: str
    api_key: str = field(repr=False)


def _never() -> bool:
    return False


def _ignore(progress: Progress) -> None:
    pass


@dataclass(frozen=True, slots=True)
class Hooks:
    """``cancel`` and ``interrupted`` run before each request. ``progress`` runs after each request."""

    cancel: Callable[[], bool] = _never
    interrupted: Callable[[], bool] = _never
    progress: Callable[[Progress], None] = _ignore


class _Stop(Exception):
    def __init__(self, code: str, message: str, status: Status = Status.FAILED):
        super().__init__(message)
        self.status = status
        self.error = JobError(code=code, message=message)


def prepare_job(request: JobRequest, config: Config, *, env: Mapping[str, str], resolve: Resolver = resolve_host) -> PreparedJob:
    """Check the job against the configuration and the environment; raise `JobRefusedError` before any call."""
    if (profile := config.profiles.get(request.profile)) is None:
        raise JobRefusedError("unknown_profile", "The configuration has no profile with the name in the job.")
    if (price := config.prices.get(request.model)) is None:
        raise JobRefusedError("unknown_price", "The configuration has no price for the model of the job.")
    if request.output_schema is not None:
        try:
            check_schema(request.output_schema)
        except (SchemaError, RecursionError) as e:
            raise JobRefusedError("bad_schema", str(e) if isinstance(e, SchemaError) else "output_schema is nested too deeply.") from None
    # The SDK adds these headers to every request, and they can hold a beta header.
    if env.get("ANTHROPIC_CUSTOM_HEADERS"):
        raise JobRefusedError("bad_environment", "Unset ANTHROPIC_CUSTOM_HEADERS. This service sends its own headers only.")
    api_key = read_api_key(profile.api_key_env, env)
    check_base_url(profile.base_url, resolve)
    limits = Limits.model_validate(config.defaults.model_dump() | request.limits.model_dump(exclude_none=True))
    if above := [name for name, value in limits if value > getattr(config.maximums, name)]:
        raise JobRefusedError("over_maximum", f"The job limits are above the maximums of the configuration: {', '.join(above)}.")
    return PreparedJob(request, limits, price, profile.base_url, api_key)


def _request_body(request: JobRequest, limits: Limits, *, searches: int = 0, fetches: int = 0) -> dict[str, Any]:
    """Build the request. ``searches`` and ``fetches`` are the tool uses that the job spent before a fresh try."""
    blocked = {"blocked_domains": request.blocked_domains} if request.blocked_domains else {}
    tools = []
    if (max_searches := limits.max_searches - searches) > 0:
        tools.append(
            {"type": "web_search_20260209", "name": "web_search", "max_uses": max_searches, "allowed_callers": ["direct"], **blocked}
        )
    if (max_fetches := limits.max_fetches - fetches) > 0:
        tools.append(
            {
                "type": "web_fetch_20260209",
                "name": "web_fetch",
                "max_uses": max_fetches,
                "max_content_tokens": limits.page_tokens,
                "allowed_callers": ["direct"],
                **blocked,
            }
        )
    output_config: dict[str, Any] = {}
    if request.output_schema is not None:
        output_config["format"] = {"type": "json_schema", "schema": request.output_schema}
    if request.effort:
        output_config["effort"] = request.effort
    optional = {"system": request.instructions, "tools": tools, "output_config": output_config}
    return {"model": request.model, "max_tokens": limits.max_tokens, **{name: value for name, value in optional.items() if value}}


def _finite(value: str) -> float:
    """Parse a JSON number or constant. NaN and infinity are not JSON, and `1e999` overflows to infinity."""
    if not math.isfinite(number := float(value)):
        raise ValueError("A number is not finite.")
    return number


def _too_deep(value: object) -> bool:
    level = [value]
    for _ in range(MAX_OUTPUT_DEPTH + 1):
        containers = [item.values() if isinstance(item, dict) else item for item in level if isinstance(item, dict | list)]
        if not containers:
            return False
        level = [child for container in containers for child in container]
    return True


def _read_output(blocks: list[dict[str, Any]], schema: dict[str, Any] | None) -> Any:
    """Return the parsed JSON of the last text block, or without a schema the text that follows the last tool block."""
    if schema is None:
        answer: list[str] = []
        for block in reversed(blocks):
            if block.get("type") == "text":
                answer.append(block.get("text", ""))
            elif block.get("type") not in ("thinking", "redacted_thinking"):
                break
        if not (text := "".join(reversed(answer))):
            raise _Stop("no_output", "The reply holds no answer text.")
        return text
    texts = [block.get("text", "") for block in blocks if block.get("type") == "text"]
    try:
        output = json.loads(texts[-1] if texts else "", parse_float=_finite, parse_constant=_finite)
        if _too_deep(output):
            raise ValueError("The output is nested too deeply.")
        failed = violation(output, schema)
    except (ValueError, RecursionError):
        raise _Stop("invalid_output", "The reply is not valid JSON or is nested too deeply.") from None
    if failed:
        raise _Stop("schema_violation", f"The output does not match output_schema (keyword {failed}).")
    return output


class _Job:
    def __init__(self, job: PreparedJob, hooks: Hooks, *, sleep: Callable[[float], None], clock: Callable[[], float]):
        self.job, self.hooks, self.sleep, self.clock = job, hooks, sleep, clock
        self.deadline = clock() + job.limits.timeout_seconds
        self.ledger = Ledger(job.price)
        self.blocks: list[dict[str, Any]] = []
        self.earlier_queries: list[str] = []

    def _check_before_request(self) -> None:
        if self.hooks.interrupted():
            raise _Stop("interrupted", "The process was stopped.", Status.INTERRUPTED)
        if self.hooks.cancel():
            raise _Stop("cancelled", "The job was cancelled.", Status.CANCELLED)
        if self.clock() >= self.deadline:
            raise _Stop("timeout", "The job passed its timeout.")
        if not self.ledger.allows_request(self.job.request.max_usd):
            raise _Stop("budget_exceeded", "One more request could pass max_usd.", Status.BUDGET_EXCEEDED)

    def _back_off(self, error: ProviderError, retries: int) -> None:
        delay = error.retry_after if error.retry_after is not None else RETRY_DELAY_SECONDS * 2**retries
        if delay >= self.deadline - self.clock():
            raise _Stop(error.code, str(error))
        self.sleep(delay)

    def converse(self, client: ProviderClient) -> None:
        """Send the request and each continuation until the model ends its turn. `self.blocks` holds the content of the attempt."""
        limits = self.job.limits
        body = _request_body(self.job.request, limits)
        # The only cache marker of the request: a server tool loop reads its prefix again.
        first = {"role": "user", "content": [{"type": "text", "text": self.job.request.input, "cache_control": {"type": "ephemeral"}}]}
        max_continuations = max(MIN_CONTINUATIONS, (limits.max_searches + limits.max_fetches) // SERVER_LOOP_ITERATIONS + 2)
        messages, affinity, retries, fresh_try_used = [first], str(uuid4()), 0, False
        while True:
            self._check_before_request()
            self.ledger.usage.requests += 1
            try:
                reply = client.send(body | {"messages": messages}, affinity=affinity, timeout=self.deadline - self.clock())
            except ProviderError as e:
                logger.warning("request %d failed: code=%s", self.ledger.usage.requests, e.code)
                if e.unknown_cost:
                    self.ledger.add_unreported(e.partial)
                self.hooks.progress(self.ledger.progress())
                if e.code == "invalid_request" and not fresh_try_used:
                    # A gateway keeps one account for one affinity value, and another account cannot read paused blocks.
                    self.earlier_queries += collect_sources(self.blocks).queries
                    messages, affinity, retries, fresh_try_used, self.blocks = [first], str(uuid4()), 0, True, []
                    used = self.ledger.usage
                    body = _request_body(self.job.request, limits, searches=used.web_search_requests, fetches=used.web_fetch_requests)
                    continue
                if not e.retryable or retries >= MAX_RETRIES:
                    raise _Stop(e.code, str(e)) from None
                self._back_off(e, retries)
                retries += 1
                continue
            retries = 0
            self.ledger.add_reply(reply)
            content = [block.to_dict(mode="json") for block in reply.content]
            self.blocks += content
            stop_reason = safe_token(reply.stop_reason)
            logger.info("request %d: stop_reason=%s blocks=%d", self.ledger.usage.requests, stop_reason, len(content))
            self.hooks.progress(self.ledger.progress())
            if stop_reason != "pause_turn":
                break
            # `messages` holds the first message and one message for each continuation.
            if len(messages) > max_continuations:
                raise _Stop("too_many_continuations", f"The reply was still paused after {max_continuations} continuations.")
            messages = [*messages, {"role": "assistant", "content": content}]
        if stop_reason in ("refusal", "max_tokens"):
            raise _Stop(stop_reason, f"The reply ended with stop_reason {stop_reason}.")
        if stop_reason != "end_turn":
            raise _Stop("unexpected_stop_reason", f"The reply ended with stop_reason {stop_reason}.")

    def result(self, status: Status, output: Any, error: JobError | None) -> JobResult:
        sources = collect_sources(self.blocks)
        return JobResult(
            status=status,
            model=self.job.request.model,
            output=utf8_safe(output),
            searched=sources.searched,
            fetched=sources.fetched,
            queries=self.earlier_queries + sources.queries,
            usage=self.ledger.usage,
            cost_usd=self.ledger.cost_usd,
            error=error,
        )


def run_job(
    job: PreparedJob,
    *,
    hooks: Hooks | None = None,
    transport: httpx2.BaseTransport | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> JobResult:
    """Run the job and return a result. For each status, it holds the usage so far."""
    run = _Job(job, hooks or Hooks(), sleep=sleep, clock=clock)
    output, error, status = None, None, Status.SUCCEEDED
    try:
        client = ProviderClient(job.base_url, job.api_key, deadline=run.deadline, clock=clock, transport=transport)
        try:
            run.converse(client)
            output = _read_output(run.blocks, job.request.output_schema)
        finally:
            client.close()
    except _Stop as stop:
        status, error = stop.status, stop.error
    except Exception as e:
        # Money can be spent at this point, so a result must record it. The error text can hold job text.
        logger.error("job failed with %s", type(e).__name__)
        status, error = Status.FAILED, JobError(code="internal_error", message=f"Unexpected {type(e).__name__}.")
    logger.info("job done: status=%s requests=%d cost_usd=%s", status, run.ledger.usage.requests, run.ledger.cost_usd)
    return run.result(status, output, error)
