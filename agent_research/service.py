"""The job service: every rule of the job API.

A transport, HTTP or MCP, only calls `authenticate`, `submit`, `submit_with_defaults`, `get` and `cancel`.
"""

import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx2
from pydantic import ValidationError

from .auth import RateLimiter, find_caller
from .config import Config, Server
from .loop import prepare_job
from .models import JobError, JobProgress, JobRefusedError, JobRequest, JobResult, JobStatus, JobView, describe_validation
from .providers import Resolver, resolve_host
from .runner import Runner, refusal_for_caller
from .store import CapExceededError, Store, timestamp

logger = logging.getLogger(__name__)

MAX_BODY_BYTES = 1024 * 1024
PURGE_INTERVAL_SECONDS = 3600
_IDEMPOTENCY_KEY = re.compile(r"[\x20-\x7e]{1,200}")


class ServiceError(Exception):
    """A refused call. ``code`` is part of the API. The message holds no token, key or job text."""

    def __init__(self, code: str, message: str, *, retry_after: int | None = None):
        super().__init__(message)
        self.code = code
        self.retry_after = retry_after


@dataclass(frozen=True, slots=True)
class Submitted:
    id: str
    status: JobStatus
    idempotency_key: str
    max_usd: Decimal
    created: bool


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _parse(payload: bytes | Mapping[str, Any]) -> tuple[JobRequest, str]:
    """Return the request and the JSON text to store."""
    too_large = ServiceError("body_too_large", f"The request is larger than {MAX_BODY_BYTES} bytes.")
    if isinstance(payload, bytes) and len(payload) > MAX_BODY_BYTES:
        raise too_large
    try:
        request = JobRequest.model_validate_json(payload) if isinstance(payload, bytes) else JobRequest.model_validate(payload)
        stored = request.model_dump_json()
    except ValidationError as e:
        raise ServiceError("invalid_request", f"The request is not valid: {describe_validation(e)}") from None
    except (ValueError, RecursionError):
        raise ServiceError("invalid_request", "The request cannot be stored as JSON.") from None
    if not isinstance(payload, bytes) and len(stored.encode()) > MAX_BODY_BYTES:
        raise too_large
    return request, stored


def _digest(request: JobRequest) -> str:
    """One hash for one request, whatever the key order and the spacing of its JSON."""
    # A later field with a default does not change the hash of a stored job.
    canonical = json.dumps(request.model_dump(mode="json", exclude_defaults=True), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def _submitted(row: sqlite3.Row, *, created: bool) -> Submitted:
    return Submitted(row["id"], JobStatus(row["status"]), row["idempotency_key"], Decimal(row["reserved_usd"]), created)


def _replay(row: sqlite3.Row, digest: str) -> Submitted:
    if row["request_hash"] != digest:
        raise ServiceError("idempotency_conflict", "The Idempotency-Key belongs to a job with another body.")
    return _submitted(row, created=False)


def _view(row: sqlite3.Row) -> JobView:
    status = JobStatus(row["status"])
    spent = Decimal(row["progress_usd"])
    return JobView(
        id=row["id"],
        status=status,
        scope=row["scope"],
        created_at=row["created_at"],
        started_at=row["started_at"],
        finished_at=row["finished_at"],
        progress=JobProgress(requests=row["requests"], searches=row["searches"], fetches=row["fetches"], cost_usd=spent),
        cost_usd=spent if status in (JobStatus.QUEUED, JobStatus.RUNNING) else Decimal(row["charged_usd"]),
        result=None if row["result"] is None else JobResult.model_validate_json(row["result"]),
        error=None if row["error_code"] is None else JobError(code=row["error_code"], message=row["error_message"]),
    )


def _found(row: sqlite3.Row | None) -> JobView:
    if row is None:
        # The same answer for an unknown job and a job of another caller.
        raise ServiceError("not_found", "There is no job with this id.")
    return _view(row)


class Service:
    def __init__(
        self,
        config: Config,
        data_dir: Path,
        *,
        env: Mapping[str, str] = os.environ,
        resolve: Resolver = resolve_host,
        transport: httpx2.BaseTransport | None = None,
        now: Callable[[], datetime] = _utc_now,
        clock: Callable[[], float] = time.monotonic,
    ):
        """Open the store. Raise `OSError` or `sqlite3.Error` when the data directory cannot be used."""
        self._config, self._env, self._resolve, self._now = config, env, resolve, now
        self._store = Store(data_dir)
        self._runner = Runner(config, self._store, env=env, resolve=resolve, transport=transport, now=now)
        self._limiter = RateLimiter(clock)
        self._closed = threading.Event()
        self._purger = threading.Thread(target=self._purge_regularly, name="purge", daemon=True)

    @property
    def server_settings(self) -> Server:
        return self._config.server

    def start(self) -> None:
        """Settle the jobs of the last run, purge old content and start the queued jobs."""
        for job_id in self._store.running_ids():
            # It can have sent requests that no reply reported, so it never runs again.
            error = JobError(code="interrupted", message="The service stopped while the job ran.")
            self._store.finish(job_id, JobStatus.INTERRUPTED, timestamp(self._now()), crashed=True, error=error)
            logger.warning("job %s interrupted by a restart", job_id)
        self.purge()
        for job_id in self._store.queued_ids():
            self._runner.enqueue(job_id)
        self._purger.start()

    def stop_intake(self) -> None:
        """Accept no new job and start no queued job. Safe in a signal handler."""
        self._runner.stop()

    def close(self) -> None:
        """Wait for the running jobs, then release the data directory."""
        self._runner.close()
        self._closed.set()
        if self._purger.is_alive():
            self._purger.join()
        self._store.close()

    def authenticate(self, token: str | None) -> str:
        """Return the caller name of ``token`` and count one request against its rate limit."""
        if (caller := find_caller(token or "", self._config.callers)) is None:
            raise ServiceError("unauthorized", "The request needs a valid bearer token.")
        if wait := self._limiter.retry_after(caller, self._config.callers[caller].requests_per_minute):
            raise ServiceError("rate_limited", "The caller sent too many requests.", retry_after=wait)
        return caller

    def submit(self, caller: str, idempotency_key: str, payload: bytes | Mapping[str, Any]) -> Submitted:
        """Queue a job once for each key of a caller. ``payload`` is a job request as JSON bytes or as a mapping."""
        if not _IDEMPOTENCY_KEY.fullmatch(idempotency_key):
            raise ServiceError("invalid_request", "Idempotency-Key must be 1 to 200 printable ASCII characters.")
        request, stored = _parse(payload)
        digest = _digest(request)
        # A repeat gets its job even when a later configuration would refuse it.
        if existing := self._store.find(caller, idempotency_key):
            return _replay(existing, digest)
        rules = self._config.callers[caller]
        if not rules.allows(request):
            raise ServiceError("not_allowed", "The caller is not allowed to use this profile or model.")
        if request.max_usd > rules.max_usd_per_job:
            raise ServiceError("over_maximum", "max_usd is above the maximum of one job of this caller.")
        try:
            job = prepare_job(request, self._config, env=self._env, resolve=self._resolve)
        except JobRefusedError as e:
            error = refusal_for_caller(e)
            raise ServiceError(error.code, error.message) from None
        if self._runner.stopping:
            raise ServiceError("shutting_down", "The service is stopping. Send the request again later.")
        now = self._now()
        record = {
            "id": str(uuid4()),
            "caller": caller,
            "idempotency_key": idempotency_key,
            "request_hash": digest,
            "status": JobStatus.QUEUED,
            "scope": request.scope,
            "request": stored,
            "created_at": timestamp(now),
            "reserved_usd": str(request.max_usd),
            "headroom_usd": str(job.price.headroom_usd),
        }
        month_start = timestamp(now.astimezone(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0))
        try:
            row, created = self._store.reserve(record, cap=rules.monthly_usd_cap, month_start=month_start)
        except CapExceededError:
            raise ServiceError("monthly_cap", "The job would pass the monthly cap of the caller.") from None
        if not created:
            return _replay(row, digest)
        logger.info("job %s accepted: caller=%s body_chars=%d", row["id"], caller, len(stored))
        self._runner.enqueue(row["id"])
        return _submitted(row, created=True)

    def submit_with_defaults(self, caller: str, idempotency_key: object, fields: Mapping[str, Any]) -> Submitted:
        """`submit` for a call that can leave out fields of the caller block `mcp_defaults`, and the idempotency key."""
        if idempotency_key is None:
            idempotency_key = uuid4().hex
        elif not isinstance(idempotency_key, str):
            raise ServiceError("invalid_request", "idempotency_key must be a string.")
        given = {name: value for name, value in fields.items() if value is not None}
        merged = self._config.callers[caller].mcp_defaults.model_dump(exclude_unset=True) | given
        if missing := [name for name in ("profile", "model", "max_usd") if name not in merged]:
            raise ServiceError("invalid_request", f"Give {', '.join(missing)}. The caller has no default for it.")
        return self.submit(caller, idempotency_key, merged)

    def get(self, caller: str, job_id: str) -> JobView:
        return _found(self._store.get(caller, job_id))

    def cancel(self, caller: str, job_id: str) -> JobView:
        """Cancel a queued job, or stop a running job before its next request. A finished job does not change."""
        error = JobError(code="cancelled", message="The job was cancelled.")
        view = _found(self._store.cancel(caller, job_id, timestamp(self._now()), error))
        logger.info("job %s cancel asked: caller=%s status=%s", view.id, caller, view.status)
        return view

    def purge(self) -> None:
        """Remove the content of jobs that finished before the retention time."""
        before = self._now() - timedelta(days=self._config.server.retention_days)
        if count := self._store.purge(timestamp(before)):
            logger.info("purged the content of %d jobs", count)

    def _purge_regularly(self) -> None:
        while not self._closed.wait(PURGE_INTERVAL_SECONDS):
            try:
                self.purge()
            except Exception as e:
                logger.error("purge failed with %s", type(e).__name__)
