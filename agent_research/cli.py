"""The command `python -m agent_research.cli run job.json --config config.toml --out <dir>`.

Exit status 0 means `succeeded`, 1 means that a result file holds another status, 2 means that no provider call was made.
"""

import argparse
import logging
import os
import signal
import sys
import tempfile
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import httpx2
from pydantic import ValidationError

from .config import load_config
from .loop import Hooks, prepare_job, run_job
from .models import JobRefusedError, JobRequest, JobResult, Status, describe_validation
from .providers import Resolver, resolve_host


def _load_job(path: Path) -> JobRequest:
    try:
        return JobRequest.model_validate_json(path.read_text(encoding="utf-8"))
    except ValidationError as e:
        raise JobRefusedError("bad_job", f"The job file is not valid: {describe_validation(e)}") from None
    except (OSError, UnicodeDecodeError) as e:
        raise JobRefusedError("bad_job", f"The job file cannot be read ({type(e).__name__}).") from None


def _check_out_dir(out: Path) -> None:
    """Fail before a paid call when no result file could be written."""
    try:
        out.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryFile(dir=out):
            pass
    except OSError as e:
        raise JobRefusedError("bad_out", f"The output directory cannot be written ({type(e).__name__}).") from None


def new_job_id() -> str:
    return uuid4().hex


def _write_result(out: Path, result: JobResult) -> Path:
    """Write a new owner-only file. `O_EXCL` makes an existing file an error, so no result is overwritten."""
    text = result.model_dump_json(indent=2) + "\n"
    path = out / f"{new_job_id()}.json"
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as file:
        # The umask can remove owner bits from the mode of `os.open`.
        os.fchmod(descriptor, 0o600)
        file.write(text)
    return path


@contextmanager
def _stop_signals() -> Iterator[Callable[[], bool]]:
    """Turn the first SIGINT or SIGTERM into a flag. A second signal gets the previous handler and stops the process at once."""
    stopped = threading.Event()
    previous = {}

    def restore() -> None:
        for number, handler in previous.items():
            signal.signal(number, handler)

    def handle(number: int, frame: object) -> None:
        stopped.set()
        restore()

    for number in (signal.SIGINT, signal.SIGTERM):
        previous[number] = signal.signal(number, handle)
    try:
        yield stopped.is_set
    finally:
        restore()


def main(
    argv: Sequence[str] | None = None,
    *,
    env: Mapping[str, str] = os.environ,
    resolve: Resolver = resolve_host,
    transport: httpx2.BaseTransport | None = None,
) -> int:
    parser = argparse.ArgumentParser(prog="agent_research.cli")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="run one job from a JSON file")
    run.add_argument("job", type=Path)
    run.add_argument("--config", type=Path, required=True)
    run.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    with _stop_signals() as interrupted:
        try:
            job = prepare_job(_load_job(args.job), load_config(args.config), env=env, resolve=resolve)
            _check_out_dir(args.out)
        except JobRefusedError as e:
            print(f"refused ({e.code}): {e}", file=sys.stderr)
            return 2
        result = run_job(job, hooks=Hooks(interrupted=interrupted), transport=transport)
        path = _write_result(args.out, result)
    print(f"{result.status} {path}")
    return 0 if result.status is Status.SUCCEEDED else 1


if __name__ == "__main__":
    sys.exit(main())
