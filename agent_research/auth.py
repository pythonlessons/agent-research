"""Caller tokens and the request rate of each caller."""

import hashlib
import hmac
import math
import secrets
import threading
from collections import defaultdict, deque
from collections.abc import Callable, Mapping

from .config import Caller

RATE_WINDOW_SECONDS = 60


def new_token() -> str:
    return secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def bearer_token(authorization: str) -> str | None:
    """Return the token of an `Authorization` header value, or None when it is not a bearer value."""
    scheme, _, token = authorization.partition(" ")
    return token if scheme.lower() == "bearer" else None


def find_caller(token: str, callers: Mapping[str, Caller]) -> str | None:
    """Return the name of the caller of ``token``. The loop compares every hash, so the time does not depend on the match."""
    if not (token and token.isascii()):
        return None
    digest, found = hash_token(token), None
    for name, caller in callers.items():
        if hmac.compare_digest(digest, caller.token_sha256):
            found = name
    return found


class RateLimiter:
    """A sliding window of one minute for each caller. A refused request does not count."""

    def __init__(self, clock: Callable[[], float]):
        self._clock = clock
        self._times: defaultdict[str, deque[float]] = defaultdict(deque)
        # No other lock is held with this one.
        self._lock = threading.Lock()

    def retry_after(self, caller: str, limit: int) -> int | None:
        """Count one request. Return None, or the seconds to wait when the caller is at ``limit``."""
        with self._lock:
            now, times = self._clock(), self._times[caller]
            while times and times[0] <= now - RATE_WINDOW_SECONDS:
                times.popleft()
            if len(times) >= limit:
                return max(1, math.ceil(times[0] + RATE_WINDOW_SECONDS - now))
            times.append(now)
            return None
