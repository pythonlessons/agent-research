"""The `/mcp` endpoint: bearer token, Host and Origin, rate limit, body limit, caller identity and a real SDK client."""

import json
import threading

import anyio
import httpx2
import pytest
from api_support import DEADLINE_SECONDS, TOKENS, api_config, auth, wait_until
from conftest import ENV, public_resolver
from fake_provider import MODEL, FakeProvider, reply, text
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import MCPError
from mcp.types.version import LATEST_MODERN_VERSION
from mcp_support import LiveServer, Mcp, envelope, headers, rows

from agent_research.config import Config
from agent_research.service import MAX_BODY_BYTES, Service


@pytest.fixture
def start(make_api):
    def _start(*replies, **options):
        api = make_api(*replies, **options)
        return api, Mcp(api.client)

    return _start


@pytest.fixture
def live(tmp_path):
    """A real server on a loopback port. Its lifespan starts and closes the service."""
    servers = []

    def _live(*replies, config=None):
        provider = FakeProvider(*replies)
        service = Service(config or api_config(), tmp_path / "data", env=ENV, resolve=public_resolver, transport=provider)
        servers.append(LiveServer(service))
        return servers[-1].url, service

    yield _live
    for server in servers:
        server.stop()


def with_server(**settings: object) -> Config:
    config = api_config()
    return config.model_copy(update={"server": type(config.server).model_validate(config.server.model_dump() | settings)})


def test_the_http_api_has_the_same_paths_as_before(start):
    api, _ = start()
    assert api.client.get("/healthz").json() == {"status": "ok"}
    assert api.client.get("/mcp/", headers=auth()).status_code == 404


@pytest.mark.parametrize("authorization", [None, "", "Bearer", "Bearer unknown-token", "Basic dXNlcjpwYXNz", f"Token {TOKENS['alpha']}"])
def test_a_call_without_a_valid_token_is_refused(start, authorization):
    api, mcp = start()
    extra = {} if authorization is None else {"Authorization": authorization}
    response = mcp.rpc("tools/call", {"name": "research_start", "arguments": {"input": "x"}}, None, **extra)
    assert response.status_code == 401 and response.headers["WWW-Authenticate"] == "Bearer"
    assert response.json()["error"]["code"] == "unauthorized"
    assert api.provider.requests == []


def test_auth_comes_before_the_body(start):
    api, _ = start()
    big = b"x" * (2 * MAX_BODY_BYTES)
    assert api.client.post("/mcp", headers=headers("tools/list", caller=None), content=big).status_code == 401
    assert api.client.post("/mcp", headers=headers("tools/list"), content=big).status_code == 413


def test_a_body_at_the_limit_is_read(start):
    api, _ = start()
    body = json.dumps(envelope("tools/list")).encode()
    at_limit = body + b" " * (MAX_BODY_BYTES - len(body))
    assert api.client.post("/mcp", headers=headers("tools/list"), content=at_limit).status_code == 200
    assert api.client.post("/mcp", headers=headers("tools/list"), content=at_limit + b" ").status_code == 413

    def chunks():
        yield at_limit
        yield b" "

    assert api.client.post("/mcp", headers=headers("tools/list"), content=chunks()).status_code == 413


def test_the_rate_limit_counts_each_request_once(start):
    _, mcp = start(config=api_config(alpha={"requests_per_minute": 2}))
    assert [mcp.rpc("tools/list").status_code for _ in range(2)] == [200, 200]
    refused = mcp.rpc("tools/list")
    assert refused.status_code == 429 and refused.json()["error"]["code"] == "rate_limited"
    assert int(refused.headers["Retry-After"]) >= 1
    assert mcp.rpc("tools/list", caller="beta").status_code == 200


def test_mcp_and_http_share_one_rate_limit(start):
    api, mcp = start(config=api_config(alpha={"requests_per_minute": 1}))
    assert mcp.rpc("tools/list").status_code == 200
    assert api.client.get("/v1/jobs/x", headers=auth()).status_code == 429


@pytest.mark.parametrize("caller", ["alpha", None])
@pytest.mark.parametrize(
    ("name", "value", "status"),
    [
        ("Host", "gateway.example.com", 421),
        ("Host", "localhost.example.com:8000", 421),
        ("Origin", "https://gateway.example.com", 403),
        ("Origin", "http://localhost.example.com:8000", 403),
        ("Origin", "null", 403),
    ],
)
def test_a_foreign_host_or_origin_is_refused(start, caller, name, value, status):
    api, mcp = start()
    call = {"name": "research_start", "arguments": {"profile": "main", "model": MODEL, "input": "x", "max_usd": 1}}
    assert mcp.rpc("tools/call", call, caller, **{name: value}).status_code == status
    assert rows(api) == [] and api.provider.requests == []


@pytest.mark.parametrize("host", ["localhost:8000", "127.0.0.1:9000", "[::1]:8000", "research-api:8000"])
def test_the_default_hosts_are_local_and_the_container_network(start, host):
    _, mcp = start()
    assert mcp.rpc("tools/list", Host=host).status_code == 200


def test_a_local_origin_is_allowed(start):
    _, mcp = start()
    assert mcp.rpc("tools/list", Origin="http://localhost:3000").status_code == 200


def test_the_configuration_replaces_the_allowed_hosts_and_origins(start):
    config = with_server(allowed_hosts=["gateway.example.com"], allowed_origins=["https://app.example.com"])
    _, mcp = start(config=config)
    assert mcp.rpc("tools/list", Host="gateway.example.com", Origin="https://app.example.com").status_code == 200
    assert mcp.rpc("tools/list", Host="localhost:8000").status_code == 421
    assert mcp.rpc("tools/list", Host="gateway.example.com", Origin="http://localhost:3000").status_code == 403


def test_the_endpoint_takes_only_post(start):
    api, _ = start()
    for method in ("GET", "DELETE", "PUT"):
        response = api.client.request(method, "/mcp", headers=headers("tools/list"))
        assert response.status_code == 405 and response.headers["Allow"] == "POST"


def test_a_client_of_the_previous_protocol_needs_no_session(start):
    api, _ = start()
    old = headers("tools/list", **{"MCP-Protocol-Version": "2025-11-25"})
    response = api.client.post("/mcp", headers=old, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert response.status_code == 200 and "mcp-session-id" not in response.headers
    assert len(response.json()["result"]["tools"]) == 3


def test_a_request_keeps_its_caller_while_another_request_runs(live, monkeypatch):
    """The token of alpha is checked, then a whole call of beta runs, then the body of alpha arrives."""
    url, service = live(reply(text("one")), reply(text("two")), config=api_config(workers=1))
    alpha_checked, beta_done = threading.Event(), threading.Event()
    authenticate = service.authenticate

    def checked(token):
        caller = authenticate(token)
        if caller == "alpha":
            alpha_checked.set()
        return caller

    monkeypatch.setattr(service, "authenticate", checked)

    def call(caller, arguments, content=None):
        message = envelope("tools/call", {"name": "research_start", "arguments": arguments})
        body = json.dumps(message).encode()
        response = httpx2.post(
            f"{url}/mcp",
            headers=headers("tools/call", "research_start", caller),
            content=content(body) if content else body,
            trust_env=False,
            timeout=DEADLINE_SECONDS,
        )
        assert response.status_code == 200, response.text
        return json.loads(response.json()["result"]["content"][0]["text"])["id"]

    def held(body):
        yield body[:10]
        assert beta_done.wait(DEADLINE_SECONDS)
        yield body[10:]

    job = {"profile": "main", "model": MODEL, "input": "x", "max_usd": 1}
    ids = {}
    thread = threading.Thread(target=lambda: ids.update(alpha=call("alpha", job, held)))
    thread.start()
    assert alpha_checked.wait(DEADLINE_SECONDS)
    ids["beta"] = call("beta", job)
    beta_done.set()
    thread.join(DEADLINE_SECONDS)
    for caller, other in (("alpha", "beta"), ("beta", "alpha")):
        assert service.get(caller, ids[caller]).id == ids[caller]
        with pytest.raises(Exception, match="no job with this id"):
            service.get(other, ids[caller])


@pytest.mark.parametrize("mode", ["auto", "legacy"])
def test_the_sdk_client_lists_and_calls_the_tools(live, mode):
    url, service = live(reply(text("the answer")))

    async def session(token: str) -> list:
        bearer = {"Authorization": f"Bearer {token}"}
        async with (
            httpx2.AsyncClient(headers=bearer, trust_env=False, timeout=DEADLINE_SECONDS) as http,
            Client(streamable_http_client(f"{url}/mcp", http_client=http), mode=mode) as client,
        ):
            # `auto` speaks the current revision, and `legacy` starts with the `initialize` handshake of an earlier one.
            assert (client.protocol_version == LATEST_MODERN_VERSION) is (mode == "auto")
            names = [tool.name for tool in (await client.list_tools()).tools]
            arguments = {"profile": "main", "model": MODEL, "input": "x", "max_usd": 1}
            started = await client.call_tool("research_start", arguments)
            job_id = json.loads(started.content[0].text)["id"]
            await anyio.to_thread.run_sync(wait_until, lambda: service.get("alpha", job_id).result)
            read = await client.call_tool("research_status", {"job_id": job_id})
            cancelled = await client.call_tool("research_cancel", {"job_id": job_id})
            return [names, json.loads(read.content[0].text), json.loads(cancelled.content[0].text)]

    names, read, cancelled = anyio.run(session, TOKENS["alpha"])
    assert names == ["research_start", "research_status", "research_cancel"]
    assert read["result"]["output"] == "the answer" and cancelled["status"] == "succeeded"
    with pytest.RaisesGroup(MCPError, flatten_subgroups=True):
        anyio.run(session, "unknown-token")
