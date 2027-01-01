"""The HTTP layer: it reads requests, calls the service and writes errors. The rules are in `service.py`.

The app also serves `/mcp`, so that both transports share one process, one lifespan and one error format.
"""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.routing import Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .auth import bearer_token
from .mcp_api import MCP_PATH, McpEndpoint
from .models import JobView
from .service import MAX_BODY_BYTES, Service, ServiceError

logger = logging.getLogger(__name__)

_STATUS = {
    "unauthorized": 401,
    "monthly_cap": 402,
    "not_allowed": 403,
    "not_found": 404,
    "idempotency_conflict": 409,
    "body_too_large": 413,
    "invalid_request": 422,
    "over_maximum": 422,
    "unknown_price": 422,
    "bad_schema": 422,
    "rate_limited": 429,
    "service_unavailable": 503,
    "shutting_down": 503,
}


def _error(status: int, code: str, message: str, headers: dict[str, str] | None = None) -> JSONResponse:
    return JSONResponse({"error": {"code": code, "message": message}}, status_code=status, headers=headers)


class _ContentFreeErrors:
    """Answer an unexpected error here. The server would log its text, which can hold job text."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started = False

        async def track(message: Message) -> None:
            nonlocal started
            started = started or message["type"] == "http.response.start"
            await send(message)

        try:
            await self.app(scope, receive, track)
        except Exception as e:
            logger.error("request failed with %s", type(e).__name__)
            if not started:
                await _error(500, "internal_error", "Unexpected error.")(scope, receive, send)


async def _read_body(request: Request) -> bytes:
    """Read the body, but stop after the first byte above the limit. The service then refuses it."""
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY_BYTES:
            break
    return bytes(body[: MAX_BODY_BYTES + 1])


def create_app(service: Service) -> FastAPI:
    mcp = McpEndpoint(service)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        service.start()
        try:
            async with mcp.sessions.run():
                yield
        finally:
            await run_in_threadpool(service.close)

    app = FastAPI(
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        redirect_slashes=False,
        # Telemetry can put request data into spans.
        telemetry={"tracing": False, "metrics": False, "logs": False},
    )
    app.add_middleware(_ContentFreeErrors)

    @app.exception_handler(ServiceError)
    async def refused(request: Request, error: ServiceError) -> JSONResponse:
        headers = {"Retry-After": str(error.retry_after)} if error.retry_after else None
        if error.code == "unauthorized":
            headers = {"WWW-Authenticate": "Bearer"}
        return _error(_STATUS[error.code], error.code, str(error), headers)

    @app.exception_handler(HTTPException)
    async def no_route(request: Request, error: HTTPException) -> JSONResponse:
        code = {404: "not_found", 405: "method_not_allowed"}.get(error.status_code, "http_error")
        return _error(error.status_code, code, str(error.detail), error.headers)

    def caller_of(request: Request) -> str:
        return service.authenticate(bearer_token(request.headers.get("authorization", "")))

    @app.get("/healthz")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/v1/jobs")
    async def submit(request: Request) -> JSONResponse:
        caller = caller_of(request)
        body = await _read_body(request)
        done = await run_in_threadpool(service.submit, caller, request.headers.get("idempotency-key", ""), body)
        return JSONResponse({"id": done.id, "status": done.status}, status_code=202 if done.created else 200)

    @app.get("/v1/jobs/{job_id}")
    def get(job_id: str, request: Request) -> JobView:
        return service.get(caller_of(request), job_id)

    @app.post("/v1/jobs/{job_id}/cancel")
    def cancel(job_id: str, request: Request) -> JobView:
        return service.cancel(caller_of(request), job_id)

    # A route and not a mount: `/mcp` is the one path, and a refusal of the service gets the error reply of this app.
    app.router.routes.append(Route(MCP_PATH, mcp, methods=["POST"]))
    return app
