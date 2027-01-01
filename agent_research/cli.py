"""The commands of `python -m agent_research.cli`.

- `run job.json --config config.toml --out <dir>` runs one job from a file. Exit status 0 means `succeeded`, 1 means that a result
  file holds another status, 2 means that no provider call was made.
- `serve --config config.toml` runs the job API. Exit status 2 means that it refused the configuration or the data.
- `token` prints a new caller token and the line for the configuration.
"""

import argparse
import logging
import os
import signal
import sqlite3
import sys
import tempfile
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import httpx2
from pydantic import ValidationError

from .auth import hash_token, new_token
from .config import load_config
from .loop import Hooks, prepare_job, run_job
from .models import JobRefusedError, JobRequest, JobResult, Status, describe_validation
from .providers import Resolver, resolve_host
from .server import run_server
from .service import Service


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
    serve = commands.add_parser("serve", help="run the job API")
    serve.add_argument("--config", type=Path, required=True)
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    commands.add_parser("token", help="print a new caller token and its line for the configuration")
    args = parser.parse_args(argv)
    if args.command == "token":
        token = new_token()
        print(f'token: {token}\ntoken_sha256 = "{hash_token(token)}"')
        return 0
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        if args.command == "serve":
            _serve(args, env=env, resolve=resolve, transport=transport)
            return 0
        return _run(args, env=env, resolve=resolve, transport=transport)
    except JobRefusedError as e:
        print(f"refused ({e.code}): {e}", file=sys.stderr)
        return 2


def _serve(args: argparse.Namespace, *, env: Mapping[str, str], resolve: Resolver, transport: httpx2.BaseTransport | None) -> None:
    config = load_config(args.config)
    if not (data_dir := env.get("RESEARCH_DATA_DIR") or config.server.data_dir):
        raise JobRefusedError("bad_data_dir", "Set server.data_dir in the configuration or the variable RESEARCH_DATA_DIR.")
    try:
        service = Service(config, Path(data_dir), env=env, resolve=resolve, transport=transport)
    except (OSError, sqlite3.Error) as e:
        raise JobRefusedError("bad_data_dir", f"The data directory cannot be used ({type(e).__name__}).") from None
    run_server(service, host=args.host, port=args.port)


def _run(args: argparse.Namespace, *, env: Mapping[str, str], resolve: Resolver, transport: httpx2.BaseTransport | None) -> int:
    with _stop_signals() as interrupted:
        job = prepare_job(_load_job(args.job), load_config(args.config), env=env, resolve=resolve)
        _check_out_dir(args.out)
        result = run_job(job, hooks=Hooks(interrupted=interrupted), transport=transport)
        path = _write_result(args.out, result)
    print(f"{result.status} {path}")
    return 0 if result.status is Status.SUCCEEDED else 1


if __name__ == "__main__":
    sys.exit(main())
