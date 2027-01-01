"""The only module that talks to a provider: the base URL rule, the key, the SDK client and the error classes."""

import ipaddress
import logging
import re
import socket
import warnings
from collections.abc import Callable, Iterator, Mapping
from typing import Any

import anthropic
import httpx2

from .models import JobRefusedError

STALL_SECONDS = 300
RETRY_AFTER_CAP_SECONDS = 30

Resolver = Callable[[str, int], list[str]]

# NAT64 addresses hold an IPv4 address, which can be a private one.
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_TOKEN = re.compile(r"[a-z_]{1,64}")
# An `error` event inside a stream arrives on an HTTP 200 reply, so only its type names the status.
_STREAM_ERROR_STATUS = {
    "invalid_request_error": 400,
    "authentication_error": 401,
    "permission_error": 403,
    "not_found_error": 404,
    "request_too_large": 413,
    "rate_limit_error": 429,
    "api_error": 500,
    "timeout_error": 504,
    "overloaded_error": 529,
}
_STATUS_CODES = {
    400: "invalid_request",
    401: "auth_error",
    403: "permission_error",
    404: "not_found",
    413: "request_too_large",
    429: "rate_limited",
}
# The debug lines of these libraries hold the request body.
_QUIET_LOGGERS = ("anthropic", "httpx2", "httpcore2")


class ProviderError(Exception):
    """A failed request. ``unknown_cost`` is true when the provider can bill work that the request did not report in full.

    ``partial`` is the part of the reply that arrived, for its usage.
    """

    def __init__(self, code: str, message: str, *, retryable: bool = False, unknown_cost: bool = False, retry_after: int | None = None):
        super().__init__(message)
        self.code = code
        self.retryable = retryable
        self.unknown_cost = unknown_cost
        self.retry_after = retry_after
        self.partial: anthropic.types.Message | None = None


def safe_token(value: object) -> str:
    """Return ``value`` when it is a short snake_case token that a message can show, else "unknown"."""
    return value if isinstance(value, str) and _TOKEN.fullmatch(value) else "unknown"


def resolve_host(host: str, port: int) -> list[str]:
    return [info[4][0] for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)]


def _is_public(address: str) -> bool:
    ip = ipaddress.ip_address(address.partition("%")[0])
    if ip.version == 6 and ip in _NAT64:
        ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return ip.is_global and not ip.is_multicast


def check_base_url(base_url: str, resolve: Resolver = resolve_host) -> None:
    """Refuse a base URL that is not https or whose host does not resolve to public addresses only."""
    if not (base_url.isascii() and base_url.isprintable()) or " " in base_url or "\\" in base_url:
        raise JobRefusedError("bad_base_url", "The base URL holds a space, a backslash or a character that is not printable ASCII.")
    try:
        # The client parses the URL with the same class, so the check and the connection see the same host.
        url = httpx2.URL(base_url)
        if url.scheme != "https" or not url.host or url.userinfo or url.query or url.fragment:
            raise JobRefusedError("bad_base_url", "The base URL must be https with a host and no user, query or fragment.")
        addresses = resolve(url.host, url.port or 443)
        public = bool(addresses) and all(map(_is_public, addresses))
    except (httpx2.InvalidURL, OSError, ValueError):
        raise JobRefusedError("bad_base_url", "The base URL cannot be parsed or its host cannot be resolved.") from None
    if not public:
        raise JobRefusedError("bad_base_url", "The host of the base URL must resolve to public addresses only.")


def read_api_key(env_name: str, env: Mapping[str, str]) -> str:
    if not (key := env.get(env_name, "")):
        raise JobRefusedError("missing_key", f"The environment variable {env_name} holds no key.")
    # The HTTP library quotes a rejected header value in its error, so a bad key must stop here.
    if not (key.isascii() and key.isprintable()) or " " in key:
        raise JobRefusedError("missing_key", f"The environment variable {env_name} holds a space or a character that is not allowed.")
    return key


class _DeadlineStream(httpx2.SyncByteStream):
    """End a reply at the job deadline. The SDK drops ping events, so only the byte stream sees a stream that sends nothing else."""

    def __init__(self, stream: httpx2.SyncByteStream, deadline: float, clock: Callable[[], float]):
        self._stream, self._deadline, self._clock = stream, deadline, clock

    def __iter__(self) -> Iterator[bytes]:
        for chunk in self._stream:
            if self._clock() >= self._deadline:
                raise httpx2.ReadTimeout("The job deadline passed.")
            yield chunk

    def close(self) -> None:
        self._stream.close()


class _DeadlineTransport(httpx2.BaseTransport):
    def __init__(self, inner: httpx2.BaseTransport, deadline: float, clock: Callable[[], float]):
        self._inner, self._deadline, self._clock = inner, deadline, clock

    def handle_request(self, request: httpx2.Request) -> httpx2.Response:
        response = self._inner.handle_request(request)
        response.stream = _DeadlineStream(response.stream, self._deadline, self._clock)
        return response

    def close(self) -> None:
        self._inner.close()


def _status_error(error: anthropic.APIStatusError) -> ProviderError:
    kind = error.type if isinstance(error.type, str) and _TOKEN.fullmatch(error.type) else None
    status = error.status_code if error.status_code >= 300 else _STREAM_ERROR_STATUS.get(kind, 500)
    code = "redirect_refused" if 300 <= status < 400 else _STATUS_CODES.get(status, "provider_error")
    value = error.response.headers.get("retry-after", "")
    retry_after = min(int(value), RETRY_AFTER_CAP_SECONDS) if value.isascii() and value.isdigit() and len(value) <= 6 else None
    return ProviderError(
        code,
        f"The provider returned HTTP {status}{f' ({kind})' if kind else ''}.",
        retryable=status == 429 or status >= 500,
        # A 4xx reply status rejects the request before any work.
        unknown_cost=error.status_code < 300 or error.status_code >= 500,
        retry_after=retry_after,
    )


class ProviderClient:
    """One SDK client for one job. It retries nothing and follows no redirect."""

    def __init__(
        self, base_url: str, api_key: str, *, deadline: float, clock: Callable[[], float], transport: httpx2.BaseTransport | None = None
    ):
        for name in _QUIET_LOGGERS:
            logging.getLogger(name).setLevel(logging.WARNING)
        # The SDK dumps reply blocks, and the warning for an unexpected value quotes it, which can be page text.
        warnings.filterwarnings("ignore", message="Pydantic serializer warnings", category=UserWarning)
        guarded = _DeadlineTransport(transport or httpx2.HTTPTransport(trust_env=False), deadline, clock)
        self._client = anthropic.Anthropic(
            api_key=api_key,
            base_url=base_url,
            max_retries=0,
            http_client=anthropic.DefaultHttpxClient(transport=guarded, follow_redirects=False, trust_env=False),
            # Gateways read `x-api-key`, which the API also accepts. The SDK alone sends a bearer header.
            default_headers={"X-Api-Key": api_key, "Authorization": anthropic.Omit()},
        )

    def close(self) -> None:
        self._client.close()

    def send(self, body: dict[str, Any], *, affinity: str, timeout: float) -> anthropic.types.Message:
        """Stream one request and return the complete message. Every failure is a `ProviderError` with no provider text."""
        limits = httpx2.Timeout(timeout, read=min(timeout, STALL_SECONDS))
        partial = None
        try:
            with self._client.messages.stream(**body, extra_headers={"x-session-affinity": affinity}, timeout=limits) as stream:
                complete = False
                for event in stream:
                    if event.type == "message_start":
                        # The SDK updates this object while the stream runs.
                        partial = stream.current_message_snapshot
                    complete = complete or event.type == "message_stop"
                if complete:
                    return stream.get_final_message()
            failure = ProviderError("network_error", "The stream ended before the reply was complete.", retryable=True, unknown_cost=True)
        except anthropic.APIStatusError as e:
            failure = _status_error(e)
        except anthropic.APITimeoutError:
            failure = ProviderError("network_timeout", "The request timed out.", retryable=True, unknown_cost=True)
        except anthropic.APIConnectionError:
            failure = ProviderError("network_error", "The connection to the provider failed.", retryable=True, unknown_cost=True)
        except Exception as e:
            # The SDK raises plain errors for a garbled stream, and their text can quote the reply.
            failure = ProviderError("invalid_stream", f"The reply cannot be read ({type(e).__name__}).", retryable=True, unknown_cost=True)
        failure.partial = partial
        raise failure from None
