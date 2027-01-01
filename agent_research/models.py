"""The job request and the job result. Later callers depend on these field names."""

from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, PlainSerializer, ValidationError, field_serializer

UseCount = Annotated[int, Field(ge=0, le=1000)]
TokenCount = Annotated[int, Field(ge=1, le=10_000_000)]
Seconds = Annotated[int, Field(ge=1, le=86_400)]
PlainDecimal = Annotated[Decimal, PlainSerializer(lambda value: f"{value:f}", return_type=str)]


class JobRefusedError(Exception):
    """A job that stops before any provider call. The message holds no key and no text of the job."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def describe_validation(error: ValidationError) -> str:
    """Return the field paths and reasons of ``error`` with no input value, which can be prompt text or a key."""
    lines = []
    for item in error.errors(include_input=False, include_url=False, include_context=False):
        # The name of an unknown field is text of the file.
        path = (*item["loc"][:-1], "(unknown field)") if item["type"] == "extra_forbidden" else item["loc"]
        lines.append(f"{'.'.join(map(str, path)) or 'file'}: {item['msg']}")
    return "; ".join(lines)


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Limits(Strict):
    max_searches: UseCount
    max_fetches: UseCount
    page_tokens: TokenCount
    max_tokens: TokenCount
    timeout_seconds: Seconds


class LimitOverrides(Strict):
    max_searches: UseCount | None = None
    max_fetches: UseCount | None = None
    page_tokens: TokenCount | None = None
    max_tokens: TokenCount | None = None
    timeout_seconds: Seconds | None = None


class JobRequest(Strict):
    profile: str
    model: str
    input: Annotated[str, Field(min_length=1)]
    instructions: str | None = None
    output_schema: dict[str, Any] | None = None
    effort: Literal["low", "medium", "high"] | None = None
    limits: LimitOverrides = LimitOverrides()
    max_usd: Annotated[Decimal, Field(gt=0)]
    blocked_domains: list[Annotated[str, Field(min_length=1)]] | None = None
    scope: str | None = None


class Status(StrEnum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    BUDGET_EXCEEDED = "budget_exceeded"
    INTERRUPTED = "interrupted"


class SearchedPage(Strict):
    url: str
    title: str
    page_age: str | None


class FetchedPage(Strict):
    url: str


class Usage(BaseModel):
    input_tokens: int = 0
    output_tokens: int = 0
    cache_write_tokens: int = 0
    cache_read_tokens: int = 0
    web_search_requests: int = 0
    web_fetch_requests: int = 0
    requests: int = 0


class JobError(Strict):
    code: str
    message: str


class JobResult(Strict):
    status: Status
    model: str
    output: JsonValue
    searched: list[SearchedPage]
    fetched: list[FetchedPage]
    queries: list[str]
    usage: Usage
    cost_usd: Decimal
    error: JobError | None

    @field_serializer("cost_usd")
    def _plain_decimal(self, value: Decimal) -> str:
        return f"{value:f}"


class JobStatus(StrEnum):
    """The status of a job of the job API. The final values are those of `Status`."""

    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    BUDGET_EXCEEDED = "budget_exceeded"
    INTERRUPTED = "interrupted"


class JobProgress(Strict):
    requests: int
    searches: int
    fetches: int
    cost_usd: PlainDecimal


class JobView(Strict):
    """One job as its caller sees it. `cost_usd` is the amount charged to the caller so far."""

    id: str
    status: JobStatus
    scope: str | None
    created_at: str
    started_at: str | None
    finished_at: str | None
    progress: JobProgress
    cost_usd: PlainDecimal
    result: JobResult | None
    error: JobError | None


@dataclass(frozen=True, slots=True)
class Progress:
    requests: int
    searches: int
    fetches: int
    cost_usd: Decimal
