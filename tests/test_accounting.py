"""Usage, cost and tool limits when a reply is partial or an attempt starts again."""

from decimal import Decimal
from functools import partial

import pytest
from conftest import HEADROOM
from fake_provider import (
    broken_reply,
    error_reply,
    fetch_result,
    fetch_use,
    reply,
    search_error,
    search_result,
    search_use,
    stream_error_reply,
    text,
    truncated_reply,
    usage,
)

from agent_research.models import Status

# 1000 input and 100 output tokens at 2 and 10 USD per million.
REPLY_COST = Decimal("0.003")
BIG = usage(1_000_000, 100)


def paused(**used):
    return reply(search_use("s1", "first query"), stop_reason="pause_turn", used=usage(**used))


def max_uses(request) -> list[tuple[str, int]]:
    return [(tool["name"], tool["max_uses"]) for tool in request.body.get("tools", [])]


def test_fresh_try_gets_only_the_unused_tool_uses(run):
    result, provider, _ = run(paused(searches=2, fetches=1), error_reply(400, "invalid_request_error"), reply(text("done")))
    assert result.status is Status.SUCCEEDED
    assert max_uses(provider.requests[1]) == [("web_search", 5), ("web_fetch", 3)]
    assert max_uses(provider.requests[2]) == [("web_search", 3), ("web_fetch", 2)]


@pytest.mark.parametrize(("searches", "fetches", "left"), [(5, 1, [("web_fetch", 2)]), (6, 3, []), (1, 4, [("web_search", 4)])])
def test_fresh_try_removes_a_spent_tool(run, searches, fetches, left):
    first = paused(searches=searches, fetches=fetches)
    _, provider, _ = run(first, error_reply(400, "invalid_request_error"), reply(text("done")))
    assert max_uses(provider.requests[2]) == left


def test_fresh_try_keeps_the_queries_of_the_first_attempt(run):
    second = reply(search_use("s2", "second query"), search_result("s2", "https://example.com/b"), text("done"))
    result, _, _ = run(paused(), error_reply(400, "invalid_request_error"), second)
    assert result.queries == ["first query", "second query"]


@pytest.mark.parametrize(
    ("failure", "cost"),
    [
        # `message_start` only: 1 000 000 input tokens and the 1 output token that it reports.
        (partial(broken_reply, used=BIG), Decimal("2.000010")),
        (partial(truncated_reply, used=BIG), Decimal("2.001")),
        (partial(stream_error_reply, "overloaded_error", used=BIG), Decimal("2.000010")),
    ],
)
def test_failed_stream_costs_its_reported_usage_when_that_is_above_the_headroom(run, failure, cost):
    result, _, _ = run(failure, reply(text("done")))
    assert result.cost_usd == cost + REPLY_COST
    assert result.usage.input_tokens == 1_001_000


def test_failed_stream_counts_its_search_results(run):
    blocks = (search_result("s1", "https://example.com/a"), search_error("s2"))
    result, _, _ = run(partial(truncated_reply, *blocks), reply(text("done")))
    assert result.usage.web_search_requests == 1
    assert result.cost_usd == HEADROOM + REPLY_COST


def test_search_results_are_counted_without_tool_usage(run):
    blocks = [
        search_result("s1", "https://example.com/a"),
        search_error("s2"),
        fetch_use("f1", "https://example.com/a"),
        fetch_result("f1", "https://example.com/a"),
        text("done"),
    ]
    result, _, _ = run(reply(*blocks, used={"input_tokens": 1000, "output_tokens": 100}))
    assert (result.usage.web_search_requests, result.usage.web_fetch_requests) == (1, 1)
    assert result.cost_usd == REPLY_COST + Decimal("0.01")


@pytest.mark.parametrize("used", [{"input_tokens": 1000, "output_tokens": None}, {"input_tokens": None, "output_tokens": 100}])
def test_reply_with_one_token_count_missing_costs_the_headroom_once(run, used):
    result, _, _ = run(reply(text("done"), used=used))
    assert (result.status, result.cost_usd) == (Status.SUCCEEDED, HEADROOM)
    assert result.usage.input_tokens + result.usage.output_tokens == next(filter(None, used.values()))


def test_partial_usage_above_the_headroom_is_charged(run):
    result, _, _ = run(reply(text("done"), used={"input_tokens": 1_000_000, "output_tokens": None}))
    assert (result.cost_usd, result.usage.input_tokens) == (Decimal("2"), 1_000_000)
