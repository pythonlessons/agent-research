"""The TOML configuration. It holds no secret: a profile names the environment variable that holds its key."""

import tomllib
from decimal import Decimal
from pathlib import Path
from typing import Annotated

from pydantic import AfterValidator, Field, ValidationError, model_validator

from .models import (
    FROM_TOML,
    MAX_USD,
    USD_PLACES,
    IntegerInToml,
    JobRefusedError,
    JobRequest,
    LimitOverrides,
    Limits,
    Strict,
    Usd,
    describe_validation,
)

# An amount that can be zero. `decimal_places` accepts `0E-999999999`, so each zero becomes a plain `0`.
Money = Annotated[Decimal, Field(ge=0, le=MAX_USD, decimal_places=USD_PLACES), AfterValidator(lambda value: value or Decimal(0))]


class Profile(Strict):
    base_url: str
    api_key_env: Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")]


class Price(Strict):
    """USD per million tokens, USD per search and the reserved worst cost of one provider request."""

    input: Money
    output: Money
    cache_write: Money
    cache_read: Money
    search_usd: Money
    headroom_usd: Usd


class McpDefaults(Strict):
    """The job fields that an MCP call can leave out."""

    profile: str | None = None
    model: str | None = None
    max_usd: Usd | None = None
    limits: LimitOverrides = LimitOverrides()


class Caller(Strict):
    """One client of the job API. `token_sha256` is the SHA-256 of its token, so the file holds no token."""

    token_sha256: Annotated[str, Field(pattern=r"\A[0-9a-f]{64}\z")]
    profiles: list[str]
    models: list[str]
    monthly_usd_cap: Money
    max_usd_per_job: Usd
    requests_per_minute: Annotated[int, Field(ge=1, le=1_000_000), IntegerInToml]
    mcp_defaults: McpDefaults = McpDefaults()

    def allows(self, request: JobRequest) -> bool:
        return request.profile in self.profiles and request.model in self.models


class Server(Strict):
    data_dir: Annotated[str, Field(min_length=1)] | None = None
    workers: Annotated[int, Field(ge=1, le=32), IntegerInToml] = 2
    retention_days: Annotated[int, Field(ge=1, le=3650), IntegerInToml] = 30
    # `/mcp` accepts these `Host` and `Origin` values only. A `:*` entry matches each port.
    # `research-api` is the name of the service on the container network of `compose.yaml`.
    allowed_hosts: list[str] = ["localhost:*", "127.0.0.1:*", "[::1]:*", "research-api:8000"]
    allowed_origins: list[str] = ["http://localhost:*", "http://127.0.0.1:*", "http://[::1]:*"]


class Config(Strict):
    profiles: dict[str, Profile]
    prices: dict[str, Price]
    defaults: Limits
    # The highest limits that a job can ask for.
    maximums: Limits
    callers: dict[str, Caller] = {}
    server: Server = Server()

    @model_validator(mode="after")
    def _one_token_for_each_caller(self):
        if len({caller.token_sha256 for caller in self.callers.values()}) != len(self.callers):
            raise ValueError("Two callers have the same token_sha256.")
        return self


def load_config(path: Path) -> Config:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"), parse_float=Decimal)
        return Config.model_validate(data, context=FROM_TOML)
    except ValidationError as e:
        raise JobRefusedError("bad_config", f"The configuration is not valid: {describe_validation(e)}") from None
    # `ValueError` covers bad TOML, bad UTF-8 and an integer above the digit limit. A huge exponent raises `ArithmeticError`.
    except (OSError, ValueError, ArithmeticError) as e:
        raise JobRefusedError("bad_config", f"The configuration cannot be read ({type(e).__name__}).") from None
