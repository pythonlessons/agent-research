"""The SQLite job store. Only this module holds SQL. Money is stored as decimal text."""

import fcntl
import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from .models import JobError, JobStatus, Progress

BUSY_SECONDS = 30

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    caller TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    status TEXT NOT NULL,
    scope TEXT,
    request TEXT,
    result TEXT,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    requests INTEGER NOT NULL DEFAULT 0,
    searches INTEGER NOT NULL DEFAULT 0,
    fetches INTEGER NOT NULL DEFAULT 0,
    progress_usd TEXT NOT NULL DEFAULT '0',
    charged_usd TEXT NOT NULL DEFAULT '0',
    reserved_usd TEXT NOT NULL,
    headroom_usd TEXT NOT NULL,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    error_code TEXT,
    error_message TEXT,
    UNIQUE (caller, idempotency_key)
);
"""
_OPEN = (JobStatus.QUEUED, JobStatus.RUNNING)


class CapExceededError(Exception):
    """The reservation of a job would pass the monthly cap of its caller."""


class DataDirInUseError(OSError):
    pass


def timestamp(moment: datetime) -> str:
    """Return RFC 3339 UTC with a fixed width, so that text order is time order."""
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _lock_directory(data_dir: Path) -> int:
    """Hold the directory for this process. A second process would mark the running jobs of the first as interrupted."""
    descriptor = os.open(data_dir / "lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(descriptor)
        raise DataDirInUseError("Another process uses the data directory.") from None
    return descriptor


class Store:
    def __init__(self, data_dir: Path):
        data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._path = data_dir / "jobs.db"
        self._lock_descriptor = _lock_directory(data_dir)
        # SQLite gives its WAL files the mode of the database file.
        os.close(os.open(self._path, os.O_WRONLY | os.O_CREAT, 0o600))
        with self._connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise sqlite3.DatabaseError("The integrity check of the database failed.")
            db.execute(_SCHEMA)

    def close(self) -> None:
        os.close(self._lock_descriptor)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self._path, timeout=BUSY_SECONDS, isolation_level=None)
        try:
            db.row_factory = sqlite3.Row
            # Purged content must not stay in free pages of the file.
            db.execute("PRAGMA secure_delete=ON")
            yield db
        finally:
            db.close()

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        """One write transaction. `IMMEDIATE` takes the write lock before the first read, so a check and its write are atomic."""
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
            except BaseException:
                db.execute("ROLLBACK")
                raise
            db.execute("COMMIT")

    def _one(self, query: str, *values: object) -> sqlite3.Row | None:
        with self._connect() as db:
            return db.execute(query, values).fetchone()

    def find(self, caller: str, idempotency_key: str) -> sqlite3.Row | None:
        return self._one("SELECT * FROM jobs WHERE caller = ? AND idempotency_key = ?", caller, idempotency_key)

    def get(self, caller: str, job_id: str) -> sqlite3.Row | None:
        return self._one("SELECT * FROM jobs WHERE id = ? AND caller = ?", job_id, caller)

    def _spend(self, db: sqlite3.Connection, caller: str, month_start: str) -> Decimal:
        """The charged cost of the jobs that finished in this month, plus the reservation of each open job."""
        rows = db.execute(
            "SELECT status, reserved_usd, charged_usd FROM jobs WHERE caller = ? AND (status IN (?, ?) OR finished_at >= ?)",
            (caller, *_OPEN, month_start),
        )
        return sum((Decimal(row["reserved_usd"] if row["status"] in _OPEN else row["charged_usd"]) for row in rows), Decimal(0))

    def reserve(self, job: dict[str, str | None], *, cap: Decimal, month_start: str) -> tuple[sqlite3.Row, bool]:
        """Insert a queued job and reserve its `max_usd`, or return the job that already holds the key. The flag means new."""
        by_key = "SELECT * FROM jobs WHERE caller = ? AND idempotency_key = ?"
        key = (job["caller"], job["idempotency_key"])
        with self._write() as db:
            if existing := db.execute(by_key, key).fetchone():
                return existing, False
            if self._spend(db, job["caller"], month_start) + Decimal(job["reserved_usd"]) > cap:
                raise CapExceededError
            names = ", ".join(job)
            db.execute(f"INSERT INTO jobs ({names}) VALUES ({', '.join('?' * len(job))})", tuple(job.values()))
            return db.execute(by_key, key).fetchone(), True

    def queued_ids(self) -> list[str]:
        with self._connect() as db:
            rows = db.execute("SELECT id FROM jobs WHERE status = ? ORDER BY created_at", (JobStatus.QUEUED,))
            return [row["id"] for row in rows]

    def running_ids(self) -> list[str]:
        with self._connect() as db:
            return [row["id"] for row in db.execute("SELECT id FROM jobs WHERE status = ?", (JobStatus.RUNNING,))]

    def claim(self, job_id: str, now: str) -> sqlite3.Row | None:
        """Move a queued job to running. None means that the job is not queued, so it must not run."""
        with self._write() as db:
            changed = db.execute(
                "UPDATE jobs SET status = ?, started_at = ? WHERE id = ? AND status = ?",
                (JobStatus.RUNNING, now, job_id, JobStatus.QUEUED),
            ).rowcount
            return db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone() if changed else None

    def set_headroom(self, job_id: str, headroom: Decimal) -> None:
        with self._write() as db:
            db.execute("UPDATE jobs SET headroom_usd = ? WHERE id = ?", (str(headroom), job_id))

    def save_progress(self, job_id: str, progress: Progress) -> None:
        with self._write() as db:
            db.execute(
                "UPDATE jobs SET requests = ?, searches = ?, fetches = ?, progress_usd = ? WHERE id = ?",
                (progress.requests, progress.searches, progress.fetches, str(progress.cost_usd), job_id),
            )

    def cancel_requested(self, job_id: str) -> bool:
        return bool(self._one("SELECT cancel_requested FROM jobs WHERE id = ?", job_id)["cancel_requested"])

    def cancel(self, caller: str, job_id: str, now: str, error: JobError) -> sqlite3.Row | None:
        """Cancel a queued job, or ask a running job to stop. None means that the caller has no such job."""
        with self._write() as db:
            db.execute(
                "UPDATE jobs SET status = ?, finished_at = ?, error_code = ?, error_message = ? WHERE id = ? AND caller = ? AND status = ?",
                (JobStatus.CANCELLED, now, error.code, error.message, job_id, caller, JobStatus.QUEUED),
            )
            db.execute(
                "UPDATE jobs SET cancel_requested = 1 WHERE id = ? AND caller = ? AND status = ?", (job_id, caller, JobStatus.RUNNING)
            )
            return db.execute("SELECT * FROM jobs WHERE id = ? AND caller = ?", (job_id, caller)).fetchone()

    def finish(
        self,
        job_id: str,
        status: JobStatus,
        now: str,
        *,
        cost: Decimal = Decimal(0),
        crashed: bool = False,
        result: str | None = None,
        error: JobError | None = None,
    ) -> None:
        """End a running job and charge it. A job that crashed can have an unreported request, so it pays the headroom too."""
        with self._write() as db:
            row = db.execute(
                "SELECT progress_usd, headroom_usd FROM jobs WHERE id = ? AND status = ?", (job_id, JobStatus.RUNNING)
            ).fetchone()
            if row is None:
                return
            spent = max(cost, Decimal(row["progress_usd"]))
            charged = spent + (Decimal(row["headroom_usd"]) if crashed else 0)
            db.execute(
                "UPDATE jobs SET status = ?, finished_at = ?, progress_usd = ?, charged_usd = ?, result = ?, "
                "error_code = ?, error_message = ? WHERE id = ?",
                (status, now, str(spent), str(charged), result, error and error.code, error and error.message, job_id),
            )

    def purge(self, finished_before: str) -> int:
        """Remove the request and result content of old finished jobs. The id, caller, status, cost and times stay."""
        with self._write() as db:
            return db.execute(
                "UPDATE jobs SET request = NULL, result = NULL, scope = NULL "
                "WHERE finished_at < ? AND (request IS NOT NULL OR result IS NOT NULL OR scope IS NOT NULL)",
                (finished_before,),
            ).rowcount
