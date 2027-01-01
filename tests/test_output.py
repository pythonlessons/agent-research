from decimal import Decimal

import pytest
from fake_provider import (
    encode,
    events,
    fetch_result,
    fetch_use,
    reply,
    search_error,
    search_result,
    search_use,
    stream_reply,
    text,
    thinking,
    usage,
)

from agent_research.models import Status

SCHEMA = {
    "type": "object",
    "properties": {"names": {"type": "array", "items": {"$ref": "#/$defs/name"}, "minItems": 1}},
    "required": ["names"],
    "additionalProperties": False,
    "$defs": {"name": {"type": "string"}},
}


def test_url_in_model_text_only_is_not_searched(run):
    result, _, _ = run(
        reply(
            search_use("s1", "invented query"),
            search_result("s1", "https://example.com/found#model words"),
            fetch_use("f1", "https://example.com/asked"),
            fetch_result("f1", "https://example.com/fetched"),
            text("See https://example.com/made-up for more."),
        )
    )
    assert [page.model_dump() for page in result.searched] == [
        {"url": "https://example.com/found", "title": "Title https://example.com/found#model words", "page_age": "2 days"}
    ]
    assert [page.url for page in result.fetched] == ["https://example.com/fetched"]
    assert result.queries == ["invented query"]


def test_tool_error_and_unusable_urls_name_no_page(run):
    result, _, _ = run(
        reply(
            search_error("s1"),
            search_result("s2", "javascript:alert(1)", "https://example.com/a b", "https://example.com/a\nb", "https://example.com/ok"),
            search_result("s3", "https://example.com/ok"),
            text("done"),
        )
    )
    assert result.status is Status.SUCCEEDED
    assert [page.url for page in result.searched] == ["https://example.com/ok"]


def test_free_text_output_is_the_text_after_the_last_tool_block(run):
    result, _, _ = run(
        reply(
            text("I will search."),
            search_use("s1", "q"),
            search_result("s1", "https://example.com/a"),
            text("First. "),
            thinking("t"),
            text("Second."),
        )
    )
    assert result.output == "First. Second."


def test_reply_with_no_answer_text_fails(run):
    result, _, _ = run(reply(text("I will search."), search_use("s1", "q"), search_result("s1", "https://example.com/a")))
    assert (result.status, result.error.code) == (Status.FAILED, "no_output")


def test_schema_output_comes_from_the_last_text_block(run):
    result, _, _ = run(reply(text("Not JSON."), text('{"names": ["a"]}')), output_schema=SCHEMA)
    assert (result.status, result.output) == (Status.SUCCEEDED, {"names": ["a"]})


@pytest.mark.parametrize(
    ("answer", "code", "keyword"),
    [
        ('{"names": [1]}', "schema_violation", "type"),
        ('{"names": []}', "schema_violation", "minItems"),
        ("{}", "schema_violation", "required"),
        ('{"names": ["a"], "private words": 1}', "schema_violation", "additionalProperties"),
        ("[]", "schema_violation", "type"),
        ('{"names": ["a"]', "invalid_output", None),
        ('{"names": NaN}', "invalid_output", None),
    ],
)
def test_schema_violation_fails_the_job(run, answer, code, keyword):
    result, _, _ = run(reply(text(answer)), output_schema=SCHEMA)
    assert (result.status, result.error.code, result.output) == (Status.FAILED, code, None)
    assert keyword is None or keyword in result.error.message
    assert "private words" not in result.error.message


def test_cost_counts_every_price(run):
    used = usage(1_000_000, 100_000, cache_write=200_000, cache_read=300_000, searches=3, fetches=2)
    result, _, _ = run(reply(text("done"), used=used), max_usd="100")
    assert result.cost_usd == Decimal("2.00") + Decimal("1.00") + Decimal("0.50") + Decimal("0.03") + Decimal("0.03")
    assert result.usage.model_dump() == {
        "input_tokens": 1_000_000,
        "output_tokens": 100_000,
        "cache_write_tokens": 200_000,
        "cache_read_tokens": 300_000,
        "web_search_requests": 3,
        "web_fetch_requests": 2,
        "requests": 1,
    }


def test_cost_is_written_as_a_plain_decimal_string(run):
    result, _, _ = run(reply(text("done"), used=usage(1, 0)))
    assert '"cost_usd":"0.000002"' in result.model_dump_json()


def test_reply_without_token_counts_costs_the_headroom(run):
    result, _, _ = run(reply(text("done"), used={"input_tokens": None, "output_tokens": None}))
    assert (result.status, result.cost_usd) == (Status.SUCCEEDED, Decimal("0.50"))


def test_lone_surrogate_does_not_lose_the_result(run):
    schema = {"type": "object", "properties": {"a": {"type": "string"}}}
    found = search_result("s1", "https://example.com/a")
    found["content"][0] |= {"title": "t\ud800", "page_age": "p\ud800"}
    items = events(search_use("s1", "unused"), found, text('{"a": "x\\ud800y"}'))
    # A gateway can send the whole tool input in the start event, where no partial JSON parser reads it.
    items[1]["content_block"]["input"] = {"query": "q\ud800"}
    del items[2]
    result, _, _ = run(lambda: stream_reply(encode(items)), output_schema=schema)
    assert (result.output, result.queries) == ({"a": "x?y"}, ["q?"])
    assert [(page.title, page.page_age) for page in result.searched] == [("t?", "p?")]
    assert result.model_dump_json()


@pytest.mark.parametrize(("depth", "status"), [(100, Status.SUCCEEDED), (101, Status.FAILED), (300, Status.FAILED), (5000, Status.FAILED)])
def test_deeply_nested_output_still_gives_a_result(run, depth, status):
    result, _, _ = run(reply(text("[" * depth + "]" * depth)), output_schema={"type": "array"})
    assert (result.status, result.cost_usd) == (status, Decimal("0.003"))
    assert result.model_dump_json()
