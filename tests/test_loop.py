import logging
import warnings
from decimal import Decimal

import httpx2
import pytest
from conftest import ENV, HEADROOM
from fake_provider import (
    Chunks,
    broken_reply,
    cited_text,
    encode,
    error_reply,
    events,
    fetch_result,
    fetch_use,
    reply,
    search_error,
    search_result,
    search_use,
    stream_error_reply,
    stream_reply,
    text,
    thinking,
    truncated_reply,
    usage,
)

from agent_research.loop import Hooks
from agent_research.models import Status

# 1000 input and 100 output tokens at 2 and 10 USD per million.
REPLY_COST = Decimal("0.003")


def paused(number: int, **options):
    url = f"https://example.com/{number}"
    blocks = [
        thinking(f"step {number}"),
        search_use(f"use_{number}", f"query {number}"),
        search_result(f"use_{number}", url),
        cited_text(f"note {number}", url),
        fetch_use(f"fetch_{number}", url),
        fetch_result(f"fetch_{number}", url),
    ]
    return reply(*blocks, stop_reason="pause_turn", **options), blocks


def test_pause_turn_resume_keeps_every_paused_block(run):
    (first, first_blocks), (second, second_blocks) = paused(1), paused(2)
    result, provider, _ = run(first, second, reply(text("done")))
    assert result.status is Status.SUCCEEDED
    messages = provider.requests[2].body["messages"]
    assert [message["role"] for message in messages] == ["user", "assistant", "assistant"]
    assert messages[1]["content"] == first_blocks
    assert messages[2]["content"] == second_blocks
    assert messages[0] == provider.requests[0].body["messages"][0]
    assert result.queries == ["query 1", "query 2"]
    assert [page.url for page in result.searched] == ["https://example.com/1", "https://example.com/2"]
    assert len({request.headers["x-session-affinity"] for request in provider.requests}) == 1
    assert result.usage.requests == 3
    assert result.cost_usd == 3 * REPLY_COST


def test_continuations_are_capped(run):
    result, provider, _ = run(*(paused(number)[0] for number in range(4)))
    assert (result.status, result.error.code) == (Status.FAILED, "too_many_continuations")
    assert len(provider.requests) == 4
    assert len(result.searched) == 4


def test_cap_stops_before_a_request(run):
    first, _ = paused(1, used=usage(100_000, 100))
    result, provider, _ = run(first, reply(text("done")), max_usd="0.60")
    assert (result.status, result.error.code) == (Status.BUDGET_EXCEEDED, "budget_exceeded")
    assert len(provider.requests) == 1
    assert result.cost_usd == Decimal("0.201")
    assert result.usage.input_tokens == 100_000
    assert [page.url for page in result.searched] == ["https://example.com/1"]


def test_cap_below_the_headroom_makes_no_request(run):
    result, provider, _ = run(reply(text("done")), max_usd="0.49")
    assert result.status is Status.BUDGET_EXCEEDED
    assert provider.requests == []
    assert result.cost_usd == 0


def test_cap_equal_to_the_headroom_allows_one_request(run):
    result, provider, _ = run(reply(text("done")), max_usd="0.50")
    assert result.status is Status.SUCCEEDED
    assert len(provider.requests) == 1


@pytest.mark.parametrize("failure", [truncated_reply, broken_reply])
def test_broken_stream_adds_headroom(run, failure):
    result, provider, delays = run(failure, reply(text("done")))
    assert result.status is Status.SUCCEEDED
    assert result.cost_usd == HEADROOM + REPLY_COST
    assert (len(provider.requests), result.usage.requests, delays) == (2, 2, [1])


def test_broken_stream_can_exhaust_the_cap(run):
    result, provider, _ = run(broken_reply, reply(text("done")), max_usd="0.75")
    assert result.status is Status.BUDGET_EXCEEDED
    assert (len(provider.requests), result.cost_usd) == (1, HEADROOM)


@pytest.mark.parametrize(
    ("status", "kind", "code", "cost"), [(429, "rate_limit_error", "rate_limited", 0), (529, "overloaded_error", "provider_error", 3)]
)
def test_retries_are_bounded(run, status, kind, code, cost):
    result, provider, delays = run(*(error_reply(status, kind) for _ in range(3)))
    assert (result.status, result.error.code) == (Status.FAILED, code)
    assert result.error.message == f"The provider returned HTTP {status} ({kind})."
    assert (len(provider.requests), delays) == (3, [1, 2])
    assert result.cost_usd == cost * HEADROOM


def test_retry_count_starts_again_for_each_continuation(run):
    busy = [error_reply(503, "api_error") for _ in range(4)]
    result, provider, _ = run(busy[0], busy[1], paused(1)[0], busy[2], busy[3], reply(text("done")), max_usd="9")
    assert result.status is Status.SUCCEEDED
    assert len(provider.requests) == 6


def test_retry_after_sets_the_delay(run):
    result, _, delays = run(error_reply(429, "rate_limit_error", **{"retry-after": "7"}), reply(text("done")))
    assert (result.status, delays) == (Status.SUCCEEDED, [7])


def test_retry_that_cannot_fit_the_deadline_stops(run):
    result, provider, delays = run(error_reply(429, "rate_limit_error", **{"retry-after": "30"}), limits={"timeout_seconds": 20})
    assert (result.error.code, len(provider.requests), delays) == ("rate_limited", 1, [])


@pytest.mark.parametrize(
    "bad_request",
    [
        error_reply(400, "invalid_request_error"),
        # Another wording of the same condition, as a gateway can send it.
        httpx2.Response(400, text="bad request: thinking block not accepted"),
        stream_error_reply("invalid_request_error"),
    ],
)
def test_http_400_gets_one_fresh_try_with_a_new_affinity(run, bad_request):
    first, _ = paused(1)
    result, provider, delays = run(first, bad_request, reply(text("done")))
    assert result.status is Status.SUCCEEDED
    assert len(provider.requests) == 3
    values = [request.headers["x-session-affinity"] for request in provider.requests]
    assert values[0] == values[1] != values[2]
    assert [message["role"] for message in provider.requests[2].body["messages"]] == ["user"]
    assert result.searched == []
    assert delays == []


def test_second_http_400_fails_the_job(run):
    result, provider, _ = run(error_reply(400, "invalid_request_error"), error_reply(400, "invalid_request_error"), reply(text("done")))
    assert (result.status, result.error.code) == (Status.FAILED, "invalid_request")
    assert len(provider.requests) == 2
    assert result.cost_usd == 0


@pytest.mark.parametrize("kind", ["overloaded_error", "api_error", "something_else"])
def test_stream_error_event_is_retried_and_costs_headroom(run, kind):
    result, provider, _ = run(stream_error_reply(kind), reply(text("done")))
    assert result.status is Status.SUCCEEDED
    assert result.cost_usd == HEADROOM + REPLY_COST
    assert len(provider.requests) == 2


def test_garbled_stream_is_retried_with_a_cap(run):
    def garbled():
        return stream_reply(b"event: message_start\ndata: not json\n\n")

    result, provider, _ = run(garbled, garbled, garbled)
    assert (result.error.code, len(provider.requests), result.cost_usd) == ("invalid_stream", 3, 3 * HEADROOM)


@pytest.mark.parametrize(
    ("response", "code"),
    [
        (error_reply(401, "authentication_error"), "auth_error"),
        (httpx2.Response(403, json={"detail": "not for this key"}), "permission_error"),
        (error_reply(404, "not_found_error"), "not_found"),
        (httpx2.Response(302, headers={"location": "https://other.example.com/v1/messages"}), "redirect_refused"),
    ],
)
def test_other_rejections_are_not_retried_or_followed(run, response, code):
    result, provider, _ = run(response, reply(text("done")))
    assert (result.status, result.error.code) == (Status.FAILED, code)
    assert len(provider.requests) == 1
    assert result.cost_usd == 0


@pytest.mark.parametrize(
    ("stop_reason", "code"),
    [
        ("refusal", "refusal"),
        ("max_tokens", "max_tokens"),
        ("tool_use", "unexpected_stop_reason"),
        ("schema_enforcement_failed", "unexpected_stop_reason"),
        ("a_future_reason", "unexpected_stop_reason"),
    ],
)
def test_stop_reason_fails_the_job(run, stop_reason, code):
    result, _, _ = run(reply(text("partial answer"), stop_reason=stop_reason))
    assert (result.status, result.error.code, result.output) == (Status.FAILED, code, None)
    assert result.cost_usd == REPLY_COST


def test_cancel_stops_before_the_first_request(run):
    result, provider, _ = run(reply(text("done")), hooks=Hooks(cancel=lambda: True))
    assert (result.status, result.error.code) == (Status.CANCELLED, "cancelled")
    assert provider.requests == []


def test_cancel_between_two_requests_keeps_the_usage(run):
    seen = []
    result, provider, _ = run(paused(1)[0], reply(text("done")), hooks=Hooks(cancel=lambda: bool(seen), progress=seen.append))
    assert result.status is Status.CANCELLED
    assert (len(provider.requests), result.usage.requests, result.cost_usd) == (1, 1, REPLY_COST)


def test_progress_reports_each_request(run):
    seen = []
    first, _ = paused(1, used=usage(searches=2, fetches=1))
    run(first, broken_reply, reply(text("done")), hooks=Hooks(progress=seen.append))
    assert [(item.requests, item.searches, item.fetches) for item in seen] == [(1, 2, 1), (2, 2, 1), (3, 2, 1)]
    assert seen[-1].cost_usd == 2 * REPLY_COST + 2 * Decimal("0.01") + HEADROOM


def test_unexpected_error_still_gives_a_result_with_usage(run):
    def broken_hook(progress):
        raise RuntimeError("words that must not show")

    result, _, _ = run(reply(text("done")), hooks=Hooks(progress=broken_hook))
    assert (result.status, result.error.code, result.error.message) == (Status.FAILED, "internal_error", "Unexpected RuntimeError.")
    assert result.cost_usd == REPLY_COST


def test_deadline_ends_a_running_stream(run):
    now = [0.0]

    def chunks():
        now[0] = 1000.0
        yield encode(events(text("late")))

    def slow():
        return stream_reply(Chunks(chunks))

    result, provider, delays = run(slow, reply(text("done")), clock=lambda: now[0])
    assert (result.status, result.error.code) == (Status.FAILED, "network_timeout")
    assert (len(provider.requests), delays, result.cost_usd) == (1, [], HEADROOM)


def test_deadline_stops_before_the_next_request(run):
    now = [0.0]

    def advance(progress):
        now[0] = 600.0

    result, provider, _ = run(paused(1)[0], reply(text("done")), clock=lambda: now[0], hooks=Hooks(progress=advance))
    assert (result.error.code, len(provider.requests)) == ("timeout", 1)


def test_logs_errors_and_results_hold_no_job_text_or_key(run, caplog):
    caplog.set_level(logging.DEBUG)
    for name in ("anthropic", "httpx2", "httpcore2"):
        logging.getLogger(name).setLevel(logging.NOTSET)
    result, _, _ = run(
        error_reply(500, "api_error"), reply(text("secret answer words")), input="secret prompt words", instructions="secret rules"
    )
    assert result.status is Status.SUCCEEDED
    assert "request 2: stop_reason=end_turn" in caplog.text
    for hidden in ("secret prompt", "secret answer", "secret rules", "provider words", ENV["RESEARCH_API_KEY"]):
        assert hidden not in caplog.text


def test_odd_blocks_put_no_page_text_in_warnings_or_stderr(run, capfd):
    words = "invented page words"
    failed = search_error("s1")
    failed["content"]["error_code"] = words
    found = search_result("s2", "https://example.com/a")
    found["content"][0]["title"] = [words]
    cited = cited_text("note", "https://example.com/a")
    cited["citations"][0] |= {"type": "a_new_citation_type", "cited_text": words}
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        result, _, _ = run(reply(failed, found, cited, stop_reason="pause_turn"), reply(text("done")))
    assert result.status is Status.SUCCEEDED
    assert [str(warning.message) for warning in caught if words in str(warning.message)] == []
    assert words not in "".join(capfd.readouterr())


def test_deadline_is_checked_on_each_chunk(run):
    now, sent = [0.0], []
    first, *rest = events(text("late"))

    def chunks():
        yield encode([first])
        sent.append("first")
        now[0] = 1000.0
        yield encode(rest)

    result, _, _ = run(lambda: stream_reply(Chunks(chunks)), clock=lambda: now[0])
    assert sent == ["first"]
    assert (result.status, result.error.code, result.output) == (Status.FAILED, "network_timeout", None)


def test_retry_after_is_capped(run):
    result, _, delays = run(error_reply(429, "rate_limit_error", **{"retry-after": "999"}), reply(text("done")))
    assert (result.status, delays) == (Status.SUCCEEDED, [30])
