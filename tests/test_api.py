"""The HTTP contract: auth, the rate limit, idempotency, errors and the body limit."""

import asyncio
import contextlib
import json
import re
import threading
from collections import deque

import pytest
from api_support import REPLY_COST, TOKENS, Gate, api_config, auth, wait_until
from conftest import public_resolver
from fake_provider import MODEL, reply, text

from agent_research.api import _read_body
from agent_research.auth import RateLimiter, hash_token
from agent_research.service import MAX_BODY_BYTES, ServiceError

UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
TIME = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}Z")


def code(response) -> tuple[int, str]:
    body = response.json()
    assert list(body) == ["error"] and list(body["error"]) == ["code", "message"]
    return response.status_code, body["error"]["code"]


def test_health_needs_no_token_and_holds_no_other_data(make_api):
    response = make_api().client.get("/healthz")
    assert (response.status_code, response.json()) == (200, {"status": "ok"})


@pytest.mark.parametrize(
    "header",
    [
        None,
        "",
        "Bearer",
        "Bearer ",
        f"Basic {TOKENS['alpha']}",
        TOKENS["alpha"],
        "Bearer wrong-token",
        f"Bearer {TOKENS['alpha']}x",
        f"Bearer {TOKENS['alpha'][:-1]}",
        f"Bearer {hash_token(TOKENS['alpha'])}",
        "Bearer t\xffken",
    ],
)
def test_no_valid_token_gives_401_on_every_route(make_api, job_data, header):
    api = make_api(reply(text("done")))
    headers = {"Idempotency-Key": "k"} | ({} if header is None else {"Authorization": header.encode("latin-1")})
    for response in (
        api.client.post("/v1/jobs", headers=headers, json=job_data),
        api.client.get("/v1/jobs/some-id", headers=headers),
        api.client.post("/v1/jobs/some-id/cancel", headers=headers),
    ):
        assert code(response) == (401, "unauthorized")
        assert response.headers["www-authenticate"] == "Bearer"
    assert api.provider.requests == []


def test_every_route_but_health_needs_a_token(make_api):
    """A census of the routes, so that a new route without auth fails here."""
    api = make_api()
    routes = {(method, route.path) for route in api.client.app.routes for method in route.methods}
    jobs = {("POST", "/v1/jobs"), ("GET", "/v1/jobs/{job_id}"), ("POST", "/v1/jobs/{job_id}/cancel")}
    assert routes == {("GET", "/healthz"), ("POST", "/mcp")} | jobs
    for method, path in routes - {("GET", "/healthz")}:
        # `/mcp` checks the Host before the token.
        assert api.client.request(method, path.replace("{job_id}", "x"), headers={"Host": "localhost:8000"}).status_code == 401


def test_scheme_name_is_not_case_sensitive(make_api):
    api = make_api()
    response = api.client.get("/v1/jobs/x", headers={"Authorization": f"bearer {TOKENS['alpha']}"})
    assert code(response) == (404, "not_found")


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json", "/v1/jobs/", "/"])
def test_unknown_route_gives_the_error_shape(make_api, path):
    assert code(make_api().client.get(path, headers=auth())) == (404, "not_found")


def test_wrong_method_gives_the_error_shape(make_api):
    assert code(make_api().client.delete("/v1/jobs/x", headers=auth())) == (405, "method_not_allowed")


def test_new_job_runs_and_shows_the_full_view(make_api, job_data):
    api = make_api(reply(text("done")))
    response = api.post(job_data | {"scope": "project-7"})
    assert (response.status_code, list(response.json()), response.json()["status"]) == (202, ["id", "status"], "queued")
    assert UUID.fullmatch(response.json()["id"])
    view = api.finished(response.json()["id"])
    assert list(view) == [
        "id",
        "status",
        "scope",
        "created_at",
        "started_at",
        "finished_at",
        "progress",
        "cost_usd",
        "result",
        "error",
    ]
    assert (view["status"], view["scope"], view["cost_usd"], view["error"]) == ("succeeded", "project-7", REPLY_COST, None)
    assert view["progress"] == {"requests": 1, "searches": 0, "fetches": 0, "cost_usd": REPLY_COST}
    assert (view["result"]["status"], view["result"]["output"], view["result"]["cost_usd"]) == ("succeeded", "done", REPLY_COST)
    assert list(view["result"]) == ["status", "model", "output", "searched", "fetched", "queries", "usage", "cost_usd", "error"]
    assert all(TIME.fullmatch(view[name]) for name in ("created_at", "started_at", "finished_at"))
    assert view["created_at"] <= view["started_at"] <= view["finished_at"]


def test_repeated_key_and_body_give_the_first_job(make_api, job_data):
    api = make_api(reply(text("done")))
    first = api.submit(job_data)
    api.finished(first)
    # The same JSON value with another key order, other spacing and a default written out.
    again = json.dumps(dict(reversed(list(job_data.items()))) | {"limits": {}, "scope": None}, indent=3).encode()
    response = api.post(again)
    assert (response.status_code, response.json()) == (200, {"id": first, "status": "succeeded"})
    assert len(api.provider.requests) == 1


def test_same_key_with_another_body_is_a_conflict(make_api, job_data):
    api = make_api(reply(text("done")))
    first = api.submit(job_data)
    assert code(api.post(job_data | {"input": "Another question."})) == (409, "idempotency_conflict")
    assert code(api.post(job_data | {"max_usd": "4"})) == (409, "idempotency_conflict")
    api.finished(first)
    assert len(api.provider.requests) == 1


def test_repeat_gets_its_job_after_a_rule_change_and_a_full_cap(make_api, job_data):
    first_api = make_api(reply(text("done")))
    job_id = first_api.submit(job_data)
    first_api.finished(job_id)
    first_api.close()
    api = make_api(config=api_config(alpha={"models": [], "monthly_usd_cap": 0, "max_usd_per_job": 1}))
    response = api.post(job_data)
    assert (response.status_code, response.json()["id"]) == (200, job_id)
    assert code(api.post(job_data, key="key-2")) == (403, "not_allowed")


def two_at_once(api, job_data, keys):
    responses = []
    threads = [threading.Thread(target=lambda key=key: responses.append(api.post(job_data, key=key))) for key in keys]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
        assert not thread.is_alive()
    return sorted(responses, key=lambda response: response.status_code)


def test_concurrent_submits_with_one_key_give_one_job(make_api, job_data):
    # Both requests pass the first lookup, because each one waits in the base URL check for the other.
    both = threading.Barrier(2, timeout=5)
    calls = []

    def resolve(host, port):
        calls.append(host)
        if len(calls) <= 2:
            both.wait()
        return public_resolver(host, port)

    api = make_api(reply(text("done")), resolve=resolve)
    responses = two_at_once(api, job_data, ["same", "same"])
    assert [response.status_code for response in responses] == [200, 202]
    assert responses[0].json()["id"] == responses[1].json()["id"]
    api.finished(responses[0].json()["id"])
    assert len(api.provider.requests) == 1


@pytest.mark.parametrize("key", ["", "x" * 201, "tab\there", "k\xe9y", "del\x7f"])
def test_bad_idempotency_key_is_refused(make_api, job_data, key):
    api = make_api(reply(text("done")))
    headers = auth() | {"Idempotency-Key": key.encode("latin-1")}
    assert code(api.client.post("/v1/jobs", headers=headers, json=job_data)) == (422, "invalid_request")
    assert api.provider.requests == []


def test_missing_idempotency_key_is_refused(make_api, job_data):
    assert code(make_api().client.post("/v1/jobs", headers=auth(), json=job_data)) == (422, "invalid_request")


@pytest.mark.parametrize("key", ["x", "x" * 200, "a key with spaces ~!"])
def test_printable_idempotency_key_is_accepted(make_api, job_data, key):
    api = make_api(reply(text("done")))
    api.finished(api.submit(job_data, key=key))


def test_key_with_a_line_break_is_refused_by_the_service(make_api, job_data):
    service = make_api().service
    for key in ("key\n", "key\r\n"):
        with pytest.raises(ServiceError) as caught:
            service.submit("alpha", key, job_data)
        assert caught.value.code == "invalid_request"


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"{not json private words",
        b'"private words"',
        b"\xff\xfe private words",
        b'{"profile": "main"}',
        b'{"profile": "main", "model": "test-model", "input": "private words", "max_usd": "private words"}',
        b'{"profile": "main", "model": "test-model", "input": "x", "max_usd": 1, "private words": 1}',
        b'{"profile": "main", "model": "test-model", "input": "x", "max_usd": 1, "limits": {"private words": 1}}',
        b'{"profile": "main", "model": "test-model", "input": "\\ud800", "max_usd": 1}',
        b'{"profile": "main", "model": "test-model", "input": "x", "max_usd": 1, "output_schema": ' + b"[" * 100_000,
    ],
)
def test_invalid_body_is_refused_and_not_echoed(make_api, body):
    response = make_api().post(body)
    assert code(response) == (422, "invalid_request")
    assert "private words" not in response.text


def test_mapping_that_cannot_be_stored_is_refused(make_api, job_data):
    service = make_api().service
    with pytest.raises(ServiceError) as caught:
        service.submit("alpha", "k", job_data | {"output_schema": {"title": "\ud800"}})
    assert caught.value.code == "invalid_request"


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({"profile": "other"}, (403, "not_allowed")),
        ({"model": "other-model"}, (403, "not_allowed")),
        ({"model": "unpriced-model"}, (422, "unknown_price")),
        ({"output_schema": {"pattern": "a"}}, (422, "bad_schema")),
        ({"limits": {"max_searches": 101}}, (422, "over_maximum")),
        ({"max_usd": "10.000001"}, (422, "over_maximum")),
        ({"max_usd": "1e999999999"}, (422, "over_maximum")),
    ],
)
def test_refused_job_makes_no_job_and_no_call(make_api, job_data, change, expected):
    api = make_api(reply(text("done")))
    assert code(api.post(job_data | change)) == expected
    assert api.service._store.find("alpha", "key-1") is None
    assert api.provider.requests == []


def test_the_highest_max_usd_of_the_caller_is_accepted(make_api, job_data):
    api = make_api(reply(text("done")))
    api.finished(api.submit(job_data | {"max_usd": "10"}))


def test_tiny_max_usd_runs_no_request(make_api, job_data):
    api = make_api(reply(text("done")))
    view = api.finished(api.submit(job_data | {"max_usd": "1e-999999999"}))
    assert (view["status"], view["cost_usd"], api.provider.requests) == ("budget_exceeded", "0", [])


def test_server_fault_is_not_described_to_the_caller(make_api, job_data):
    response = make_api(env={}).post(job_data)
    assert code(response) == (503, "service_unavailable")
    assert "RESEARCH_API_KEY" not in response.text


def test_rate_limit_counts_each_caller_in_a_sliding_minute(make_api):
    now = [1000.0]
    limit = {"requests_per_minute": 3}
    api = make_api(config=api_config(alpha=limit, beta=limit), clock=lambda: now[0])

    def status(name="alpha"):
        return api.client.get("/v1/jobs/x", headers=auth(name)).status_code

    assert [status(), status(), status()] == [404, 404, 404]
    limited = api.client.get("/v1/jobs/x", headers=auth())
    assert code(limited) == (429, "rate_limited")
    assert limited.headers["retry-after"] == "60"
    assert status("beta") == 404
    now[0] += 59.5
    assert api.client.get("/v1/jobs/x", headers=auth()).headers["retry-after"] == "1"
    now[0] += 0.5
    # The refused requests did not count, so the full rate is free again.
    assert [status(), status(), status(), status()] == [404, 404, 404, 429]


def test_rate_limit_covers_submit_and_cancel(make_api, job_data):
    api = make_api(config=api_config(alpha={"requests_per_minute": 1}), clock=lambda: 0.0)
    assert api.client.get("/v1/jobs/x", headers=auth()).status_code == 404
    assert code(api.post(job_data)) == (429, "rate_limited")
    assert code(api.cancel("x")) == (429, "rate_limited")
    assert api.provider.requests == []


class SlowLength(deque):
    """Each length read waits for a second reader, so that two threads without a lock both see an empty window."""

    def __init__(self, both: threading.Barrier):
        super().__init__()
        self.both = both

    def __len__(self) -> int:
        length = super().__len__()
        with contextlib.suppress(threading.BrokenBarrierError):
            self.both.wait()
        return length


def test_two_threads_cannot_both_take_the_last_place_of_the_rate_window():
    limiter = RateLimiter(lambda: 0.0)
    limiter._times["alpha"] = SlowLength(threading.Barrier(2, timeout=0.2))
    answers = []
    threads = [threading.Thread(target=lambda: answers.append(limiter.retry_after("alpha", 1))) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)
        assert not thread.is_alive()
    assert sorted(answers, key=str) == [60, None]


def sized_body(job_data, size: int) -> bytes:
    empty = len(json.dumps(job_data | {"input": ""}).encode())
    return json.dumps(job_data | {"input": "x" * (size - empty)}).encode()


def test_body_of_exactly_one_mebibyte_is_accepted(make_api, job_data):
    api = make_api(reply(text("done")))
    body = sized_body(job_data, MAX_BODY_BYTES)
    assert len(body) == MAX_BODY_BYTES == 1024 * 1024
    api.finished(api.submit(body))


@pytest.mark.parametrize("chunked", [False, True])
def test_body_above_one_mebibyte_is_refused(make_api, job_data, chunked):
    api = make_api(reply(text("done")))
    body = sized_body(job_data, MAX_BODY_BYTES + 1)
    content = iter([body[:1000], body[1000:]]) if chunked else body
    response = api.client.post("/v1/jobs", headers=auth(**{"Idempotency-Key": "k"}), content=content)
    assert code(response) == (413, "body_too_large")
    assert api.provider.requests == []


def test_mapping_above_the_limit_is_refused(make_api, job_data):
    with pytest.raises(ServiceError) as caught:
        make_api().service.submit("alpha", "k", job_data | {"input": "x" * MAX_BODY_BYTES})
    assert caught.value.code == "body_too_large"


def test_body_read_stops_after_the_limit():
    pulled = []

    class Endless:
        async def stream(self):
            for number in range(1000):
                pulled.append(number)
                yield b"x" * 65536

    body = asyncio.run(_read_body(Endless()))
    assert (len(body), len(pulled)) == (MAX_BODY_BYTES + 1, 17)


def test_progress_is_visible_while_the_job_runs(make_api, job_data):
    second = Gate(reply(text("done")))
    api = make_api(reply(text("step"), stop_reason="pause_turn"), second)
    job_id = api.submit(job_data)
    second.wait_until_entered()
    view = api.job(job_id)
    assert (view["status"], view["finished_at"], view["result"], view["error"]) == ("running", None, None, None)
    assert view["progress"] == {"requests": 1, "searches": 0, "fetches": 0, "cost_usd": REPLY_COST}
    assert view["cost_usd"] == REPLY_COST
    second.released.set()
    assert api.finished(job_id)["progress"]["requests"] == 2


def test_job_of_another_caller_is_unknown(make_api, job_data):
    first = Gate(reply(text("done")))
    api = make_api(first, config=api_config(workers=1))
    running = api.submit(job_data, key="a")
    queued = api.submit(job_data, key="b")
    first.wait_until_entered()
    unknown = api.client.get("/v1/jobs/00000000-0000-4000-8000-000000000000", headers=auth("beta")).json()
    for job_id in (running, queued):
        for response in (api.client.get(f"/v1/jobs/{job_id}", headers=auth("beta")), api.cancel(job_id, "beta")):
            assert code(response) == (404, "not_found")
            assert response.json() == unknown
    assert (api.job(running)["status"], api.job(queued)["status"]) == ("running", "queued")
    assert api.service._store.cancel_requested(running) is False
    api.cancel(queued)


def test_idempotency_key_belongs_to_one_caller(make_api, job_data):
    api = make_api(reply(text("a")), reply(text("b")))
    first = api.submit(job_data)
    api.finished(first)
    second = api.submit(job_data | {"input": "Another question."}, name="beta")
    assert second != first
    api.finished(second, "beta")


def test_unexpected_error_gives_the_error_shape(make_api, monkeypatch, caplog):
    api = make_api()

    def broken(*args):
        raise RuntimeError("words that must not show")

    monkeypatch.setattr(api.service, "get", broken)
    response = api.client.get("/v1/jobs/x", headers=auth())
    assert code(response) == (500, "internal_error")
    assert "request failed with RuntimeError" in caplog.text
    assert "words that must not show" not in caplog.text + response.text


def test_service_answers_a_caller_that_is_not_http(make_api, job_data):
    api = make_api(reply(text("done")))
    service = api.service
    assert service.authenticate(TOKENS["beta"]) == "beta"
    done = service.submit("beta", "k", job_data | {"model": MODEL})
    assert (done.created, done.status) == (True, "queued")
    wait_until(lambda: service.get("beta", done.id).status == "succeeded")
    assert service.cancel("beta", done.id).status == "succeeded"
