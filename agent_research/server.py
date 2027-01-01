"""Run the job API in one uvicorn process and stop it in order on SIGTERM or SIGINT."""

from types import FrameType

import uvicorn

from .api import create_app
from .service import Service

# An open connection can hold the shutdown this long. Running jobs have no such limit.
CONNECTION_GRACE_SECONDS = 30


class _Server(uvicorn.Server):
    def __init__(self, config: uvicorn.Config, service: Service):
        super().__init__(config)
        self._service = service

    def handle_exit(self, sig: int, frame: FrameType | None) -> None:
        # The application shutdown runs only after the connections close. No queued job can start in that time.
        self._service.stop_intake()
        super().handle_exit(sig, frame)


def run_server(service: Service, *, host: str, port: int) -> None:
    """Serve until a stop signal. `uvicorn.Server` starts no worker process, so the store has one owner."""
    config = uvicorn.Config(
        create_app(service),
        host=host,
        port=port,
        lifespan="on",
        log_config=None,
        access_log=False,
        server_header=False,
        proxy_headers=False,
        timeout_graceful_shutdown=CONNECTION_GRACE_SECONDS,
    )
    _Server(config, service).run()
