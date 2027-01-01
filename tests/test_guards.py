"""Guards of the HTTP layer and the service that the contract tests do not reach."""

import asyncio
import hashlib

import pytest
from api_support import api_config, auth
from fake_provider import reply, text
from fastapi import FastAPI
from fastapi.telemetry import _asgi
from starlette.requests import Request

from agent_research import api as http
from agent_research.auth import hash_token
from agent_research.models import JobRequest
from agent_research.service import MAX_BODY_BYTES


def test_no_body_is_read_before_the_token_check(make_api, job_data, monkeypatch):
    async def read(request: Request) -> bytes:
        raise RuntimeError("the body was read")

    monkeypatch.setattr(http, "_read_body", read)
    api = make_api()
    assert api.client.post("/v1/jobs", json=job_data).status_code == 401
    # With a token, the route reads the body, so the replacement is live.
    assert api.client.post("/v1/jobs", headers=auth(), json=job_data).status_code == 500


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer "}, {"Authorization": "Bearer"}])
def test_hash_of_an_empty_token_lets_no_request_in(make_api, headers):
    api = make_api(config=api_config(alpha={"token_sha256": hash_token("")}))
    assert api.client.get("/v1/jobs/x", headers=headers).status_code == 401


def run_middleware(app, scope: dict) -> tuple[list[dict], object]:
    sent = []

    async def receive() -> dict:
        return {"type": "http.request"}

    async def send(message: dict) -> None:
        sent.append(message)

    asyncio.run(http._ContentFreeErrors(app)(scope, receive, send))
    return sent, send


HTTP_SCOPE = {"type": "http", "method": "GET", "path": "/", "headers": []}


def test_middleware_passes_a_lifespan_scope_through():
    seen = []

    async def broken(scope, receive, send):
        seen.append((scope["type"], send.__name__))
        raise RuntimeError("start failed")

    # A failed start must reach the server, and no HTTP reply belongs to it.
    with pytest.raises(RuntimeError, match="start failed"):
        run_middleware(broken, {"type": "lifespan"})
    assert seen == [("lifespan", "send")]


def test_middleware_calls_a_lifespan_app_once():
    calls = []

    async def app(scope, receive, send):
        calls.append(scope["type"])

    run_middleware(app, {"type": "lifespan"})
    assert calls == ["lifespan"]


def test_middleware_sends_no_second_reply_after_the_start(caplog):
    async def half(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"part", "more_body": True})
        raise RuntimeError("words that must not show")

    sent, _ = run_middleware(half, HTTP_SCOPE)
    assert [message["type"] for message in sent] == ["http.response.start", "http.response.body"]
    assert "request failed with RuntimeError" in caplog.text and "words that must not show" not in caplog.text


def test_middleware_replies_when_the_error_comes_before_the_start():
    async def broken(scope, receive, send):
        raise RuntimeError("words")

    sent, _ = run_middleware(broken, HTTP_SCOPE)
    assert (sent[0]["type"], sent[0]["status"]) == ("http.response.start", 500)


def test_telemetry_stays_off_with_configured_providers(make_api, monkeypatch):
    configured = object()
    monkeypatch.setattr(_asgi.trace, "get_tracer_provider", lambda: configured)
    monkeypatch.setattr(_asgi.metrics, "get_meter_provider", lambda: configured)
    monkeypatch.setattr(_asgi, "get_logger_provider", lambda: configured)
    # An application with the default settings would record.
    assert FastAPI()._native_telemetry.enabled()
    assert not http.create_app(make_api().service)._native_telemetry.enabled()


def test_mapping_of_exactly_one_mebibyte_is_accepted(make_api, job_data):
    api = make_api(reply(text("done")))
    empty = len(JobRequest.model_validate(job_data | {"input": "x"}).model_dump_json().encode()) - 1
    payload = job_data | {"input": "x" * (MAX_BODY_BYTES - empty)}
    assert len(JobRequest.model_validate(payload).model_dump_json().encode()) == MAX_BODY_BYTES
    done = api.service.submit("alpha", "k", payload)
    assert api.finished(done.id)["status"] == "succeeded"


def test_stored_request_hash_covers_the_sorted_fields_that_differ_from_their_default(make_api, job_data):
    """A stored hash must stay valid when a later version adds a field with a default."""
    api = make_api(reply(text("done")))
    job_id = api.submit(job_data | {"limits": {}, "scope": None, "effort": None})
    canonical = b'{"input":"Research the invented topic.","max_usd":"5","model":"test-model","profile":"main"}'
    assert api.service._store.get("alpha", job_id)["request_hash"] == hashlib.sha256(canonical).hexdigest()
    api.finished(job_id)
