"""The TOML configuration. It holds no secret: a profile names the environment variable that holds its key."""

import tomllib
from decimal import Decimal
from pathlib import Path
from typing import Annotated

from pydantic import Field, ValidationError

from .models import JobRefusedError, Limits, Strict, describe_validation

Money = Annotated[Decimal, Field(ge=0)]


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
    headroom_usd: Annotated[Decimal, Field(gt=0)]


class Config(Strict):
    profiles: dict[str, Profile]
    prices: dict[str, Price]
    defaults: Limits
    # The highest limits that a job can ask for.
    maximums: Limits


def load_config(path: Path) -> Config:
    try:
        return Config.model_validate(tomllib.loads(path.read_text(encoding="utf-8"), parse_float=Decimal))
    except ValidationError as e:
        raise JobRefusedError("bad_config", f"The configuration is not valid: {describe_validation(e)}") from None
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        raise JobRefusedError("bad_config", f"The configuration cannot be read ({type(e).__name__}).") from None
