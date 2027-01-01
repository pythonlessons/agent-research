from conftest import BASE_URL, ENV
from fake_provider import MODEL, reply, text


def test_request_holds_exactly_these_fields(run):
    _, provider, _ = run(reply(text("done")))
    [sent] = provider.requests
    assert sent.url == f"{BASE_URL}/v1/messages"
    assert sent.body == {
        "model": MODEL,
        "max_tokens": 2000,
        "stream": True,
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": "Research the invented topic.", "cache_control": {"type": "ephemeral"}}]}
        ],
        "tools": [
            {"type": "web_search_20260209", "name": "web_search", "max_uses": 5, "allowed_callers": ["direct"]},
            {"type": "web_fetch_20260209", "name": "web_fetch", "max_uses": 3, "max_content_tokens": 4000, "allowed_callers": ["direct"]},
        ],
    }
    assert sent.headers["x-api-key"] == ENV["RESEARCH_API_KEY"]
    assert "authorization" not in sent.headers and "anthropic-beta" not in sent.headers


def test_request_holds_no_metadata_and_no_root_cache_control(run):
    _, provider, _ = run(reply(text("done")), instructions="Invented instructions.", effort="low")
    body = provider.requests[0].body
    assert "metadata" not in body
    assert "cache_control" not in body


def test_request_optional_fields(run):
    schema = {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"], "additionalProperties": False}
    _, provider, _ = run(
        reply(text('{"a": "b"}')),
        instructions="Invented instructions.",
        effort="high",
        output_schema=schema,
        blocked_domains=["blocked.example.com"],
    )
    body = provider.requests[0].body
    assert body["system"] == "Invented instructions."
    assert body["output_config"] == {"format": {"type": "json_schema", "schema": schema}, "effort": "high"}
    assert [tool["blocked_domains"] for tool in body["tools"]] == [["blocked.example.com"]] * 2


def test_request_omits_a_tool_with_limit_zero(run):
    _, provider, _ = run(reply(text("done")), limits={"max_searches": 0})
    assert [tool["name"] for tool in provider.requests[0].body["tools"]] == ["web_fetch"]
    _, provider, _ = run(reply(text("done")), limits={"max_searches": 0, "max_fetches": 0})
    assert "tools" not in provider.requests[0].body


def test_each_job_gets_its_own_affinity_value(run):
    first = run(reply(text("done")))[1].requests[0].headers["x-session-affinity"]
    assert run(reply(text("done")))[1].requests[0].headers["x-session-affinity"] != first
