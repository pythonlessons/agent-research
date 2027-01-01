"""Run queued jobs in a bounded thread pool and record their outcome."""

import logging
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import httpx2

from .config import Config
from .loop import Hooks, prepare_job, run_job
from .models import JobError, JobRefusedError, JobRequest, JobStatus
from .providers import Resolver
from .store import Store, timestamp

logger = logging.getLogger(__name__)

# These refusals describe the request. Every other one describes the server, and its text can name a variable or a host.
_REQUEST_REFUSALS = frozenset({"unknown_price", "bad_schema", "over_maximum"})


def refusal_for_caller(error: JobRefusedError) -> JobError:
    if error.code in _REQUEST_REFUSALS:
        return JobError(code=error.code, message=str(error))
    logger.error("the configuration of the server refuses a job: code=%s", error.code)
    return JobError(code="service_unavailable", message="The service cannot run this job. Ask its operator.")


class Runner:
    def __init__(
        self,
        config: Config,
        store: Store,
        *,
        env: Mapping[str, str],
        resolve: Resolver,
        transport: httpx2.BaseTransport | None,
        now: Callable[[], datetime],
    ):
        self._config, self._store, self._env, self._resolve = config, store, env, resolve
        self._transport, self._now = transport, now
        self._pool = ThreadPoolExecutor(max_workers=config.server.workers, thread_name_prefix="job")
        self.stopping = False

    def enqueue(self, job_id: str) -> None:
        if not self.stopping:
            self._pool.submit(self._run, job_id)

    def stop(self) -> None:
        """Start no more jobs. A signal handler calls this, so it only sets a flag."""
        self.stopping = True

    def close(self) -> None:
        """Wait for the running jobs. The queued jobs stay queued in the store."""
        self.stop()
        self._pool.shutdown(wait=True, cancel_futures=True)

    def _run(self, job_id: str) -> None:
        try:
            self._execute(job_id)
        except Exception as e:
            # The error text can hold job text.
            logger.error("job %s crashed with %s", job_id, type(e).__name__)
            error = JobError(code="internal_error", message=f"Unexpected {type(e).__name__}.")
            try:
                self._store.finish(job_id, JobStatus.FAILED, timestamp(self._now()), crashed=True, error=error)
            except Exception as second:
                logger.error("job %s stays running until the next start: %s", job_id, type(second).__name__)

    def _execute(self, job_id: str) -> None:
        if self.stopping or (row := self._store.claim(job_id, timestamp(self._now()))) is None:
            return
        request = JobRequest.model_validate_json(row["request"])
        # The configuration can have changed since the submit, for example to revoke a caller.
        caller = self._config.callers.get(row["caller"])
        try:
            if caller is None or not caller.allows(request):
                error = JobError(code="not_allowed", message="The caller is not allowed to use this profile or model.")
            else:
                job = prepare_job(request, self._config, env=self._env, resolve=self._resolve)
                error = None
        except JobRefusedError as e:
            error = refusal_for_caller(e)
        if error:
            self._store.finish(job_id, JobStatus.FAILED, timestamp(self._now()), error=error)
            return
        self._store.set_headroom(job_id, job.price.headroom_usd)
        logger.info("job %s started: caller=%s", job_id, row["caller"])
        hooks = Hooks(
            cancel=lambda: self._store.cancel_requested(job_id),
            progress=lambda progress: self._store.save_progress(job_id, progress),
        )
        result = run_job(job, hooks=hooks, transport=self._transport)
        self._store.finish(
            job_id,
            JobStatus(result.status),
            timestamp(self._now()),
            cost=result.cost_usd,
            crashed=result.error is not None and result.error.code == "internal_error",
            result=result.model_dump_json(),
            error=result.error,
        )
        logger.info("job %s finished: caller=%s status=%s cost_usd=%s", job_id, row["caller"], result.status, result.cost_usd)
