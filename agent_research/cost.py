"""The usage and the cost of one job. Money is `Decimal`."""

from dataclasses import dataclass, field
from decimal import Decimal

from anthropic.types import Message

from .config import Price
from .models import Progress, Usage

_PER_MILLION = Decimal(1_000_000)


def _count(value: object) -> int:
    return value if isinstance(value, int) and value > 0 else 0


def _result_counts(message: Message | None) -> tuple[int, int]:
    """Count the searches and fetches that returned a result. A server tool error is not billed."""
    searches = fetches = 0
    for block in getattr(message, "content", None) or []:
        content = getattr(block, "content", None)
        searches += block.type == "web_search_tool_result" and isinstance(content, list)
        fetches += block.type == "web_fetch_tool_result" and getattr(content, "type", None) == "web_fetch_result"
    return searches, fetches


@dataclass(slots=True)
class Ledger:
    price: Price
    usage: Usage = field(default_factory=Usage)
    cost_usd: Decimal = Decimal(0)

    def allows_request(self, max_usd: Decimal) -> bool:
        """True while the reserved cost of one more request still fits the cap."""
        return self.cost_usd + self.price.headroom_usd <= max_usd

    def add_reply(self, message: Message) -> None:
        """Add a complete reply. A reply with no token counts costs at least the headroom."""
        # The SDK does not validate a reply, so a gateway can leave any count out.
        reported = getattr(message, "usage", None)
        if all(isinstance(getattr(reported, name, None), int) for name in ("input_tokens", "output_tokens")):
            self._add(message)
        else:
            self.add_unreported(message)

    def add_unreported(self, message: Message | None) -> None:
        """Charge a request whose usage is missing or partial: the headroom, or the price of what it reported if that is more."""
        before = self.cost_usd
        self._add(message)
        self.cost_usd = max(self.cost_usd, before + self.price.headroom_usd)

    def _add(self, message: Message | None) -> None:
        reported = getattr(message, "usage", None)
        tools = getattr(reported, "server_tool_use", None)
        if tools is None:
            searches, fetches = _result_counts(message)
        else:
            searches, fetches = (_count(getattr(tools, name, None)) for name in ("web_search_requests", "web_fetch_requests"))
        tokens = (
            (_count(getattr(reported, "input_tokens", None)), self.price.input),
            (_count(getattr(reported, "output_tokens", None)), self.price.output),
            (_count(getattr(reported, "cache_creation_input_tokens", None)), self.price.cache_write),
            (_count(getattr(reported, "cache_read_input_tokens", None)), self.price.cache_read),
        )
        self.usage.input_tokens += tokens[0][0]
        self.usage.output_tokens += tokens[1][0]
        self.usage.cache_write_tokens += tokens[2][0]
        self.usage.cache_read_tokens += tokens[3][0]
        self.usage.web_search_requests += searches
        self.usage.web_fetch_requests += fetches
        self.cost_usd += sum(count * price for count, price in tokens) / _PER_MILLION + searches * self.price.search_usd

    def progress(self) -> Progress:
        return Progress(self.usage.requests, self.usage.web_search_requests, self.usage.web_fetch_requests, self.cost_usd)
