"""The MCP tools over real HTTP requests: start, status, cancel, defaults, refusals and the size of a reply."""

import json
import logging
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from decimal import Decimal
from unittest.mock import MagicMock

import pytest
from api_support import REPLY_COST, Gate, api_config
from conftest import ENV
from fake_provider import MODEL, fetch_result, fetch_use, reply, search_result, search_use, text
from mcp.server import _otel
from mcp_support import Mcp, rows

from agent_research import mcp_api


@pytest.fixture
def start(make_api):
    def _start(*replies, **options):
        api = make_api(*replies, **options)
        return api, Mcp(api.client)

    return _start


@pytest.fixture(autouse=True)
def bounded_cut(monkeypatch):
    """Fail a test whose output cut does not end. The cut measures a long string once for each pass."""
    measure, passes = mcp_api._size, []

    def counted(value: object) -> int:
        if isinstance(value, str) and len(value) > 10_000:
            passes.append(value)
            assert len(passes) < 50, "the output cut does not end"
        return measure(value)

    monkeypatch.setattr(mcp_api, "_size", counted)


def job(**fields: object) -> dict:
    return {"profile": "main", "model": MODEL, "input": "Research the invented topic.", "max_usd": "5"} | fields


def test_tool_list_is_fixed_and_says_what_a_call_costs(start):
    _, mcp = start()
    listed = [mcp.rpc("tools/list").json()["result"]["tools"] for _ in range(2)]
    assert listed[0] == listed[1]
    tools = {tool["name"]: tool for tool in listed[0]}
    assert [tool["name"] for tool in listed[0]] == ["research_start", "research_status", "research_cancel"]
    schema = tools["research_start"]["inputSchema"]
    assert schema["required"] == ["input"] and schema["additionalProperties"] is False
    assert set(schema["properties"]) == {
        "profile",
        "model",
        "input",
        "instructions",
        "output_schema",
        "effort",
        "limits",
        "max_usd",
        "blocked_domains",
        "scope",
        "idempotency_key",
    }
    assert tools["research_status"]["inputSchema"]["required"] == ["job_id"]
    assert tools["research_cancel"]["inputSchema"]["required"] == ["job_id"]
    description = tools["research_start"]["description"]
    assert "spends money" in description and "minutes" in description
    assert "Set idempotency_key on the first call. Without it, each call starts a new paid job." in description
    assert "WARNING: put no private data in input or instructions" in description and "prompt injection" in description
    assert "30 seconds" in tools["research_status"]["description"] and "untrusted" in tools["research_status"]["description"]


def test_start_returns_at_once_and_status_gives_the_result(start):
    gate = Gate(reply(text("the answer")))
    api, mcp = start(gate)
    started = mcp.ok("research_start", job(max_usd=2))
    assert started == {"id": started["id"], "status": "queued", "idempotency_key": started["idempotency_key"], "max_usd": "2"}
    assert len(started["idempotency_key"]) == 32
    # The row is in the store before the tool returns its id.
    assert [(row[0], row[1]) for row in rows(api)] == [(started["id"], "alpha")]
    gate.wait_until_entered()
    running = mcp.ok("research_status", {"job_id": started["id"]})
    assert running["status"] == "running" and running["result"] is None
    gate.released.set()
    done = mcp.finished(started["id"])
    assert done["status"] == "succeeded" and done["cost_usd"] == REPLY_COST and done["error"] is None
    assert done["result"]["output"] == "the answer" and done["result"]["model"] == MODEL
    assert done["result"]["counts"] == {"searched": 0, "fetched": 0, "queries": 0}
    assert "cut" not in done
    # The HTTP API reads the same job.
    assert api.job(started["id"])["result"]["output"] == "the answer"


def test_a_started_job_outlives_a_restart(start):
    gate = Gate(reply(text("first")))
    api, mcp = start(gate, config=api_config(workers=1))
    mcp.ok("research_start", job())
    queued = mcp.ok("research_start", job(input="Second."))["id"]
    api.service.stop_intake()
    gate.released.set()
    api.close()
    assert (queued, "alpha", "queued") in rows(api)
    _, mcp = start(reply(text("second")), config=api_config(workers=1))
    assert mcp.finished(queued)["result"]["output"] == "second"


def test_the_same_key_gives_the_first_job(start):
    api, mcp = start(reply(text("once")))
    first = mcp.ok("research_start", job(idempotency_key="key-1"))
    mcp.finished(first["id"])
    again = mcp.ok("research_start", job(idempotency_key="key-1"))
    assert again == first | {"status": "succeeded"}
    assert mcp.refused("research_start", job(input="Other.", idempotency_key="key-1")).startswith("idempotency_conflict: ")
    assert len(rows(api)) == 1 and len(api.provider.requests) == 1


def test_mcp_and_http_share_the_keys_of_a_caller(start):
    api, mcp = start(reply(text("once")))
    first = api.submit(job(), key="shared")
    assert mcp.ok("research_start", job(idempotency_key="shared"))["id"] == first
    assert len(rows(api)) == 1


def test_concurrent_starts_over_both_transports_cannot_pass_the_cap(start):
    api, mcp = start(Gate(reply(text("one"))), config=api_config(alpha={"monthly_usd_cap": 5}))

    def over_mcp(number):
        return not mcp.call("research_start", job(input=f"mcp {number}"))[0]

    def over_http(number):
        return api.post(job(input=f"http {number}"), key=f"http-{number}").status_code == 202

    with ThreadPoolExecutor(8) as pool:
        accepted = [pool.submit(send, number) for number in range(4) for send in (over_mcp, over_http)]
    assert sum(future.result() for future in accepted) == 1
    assert len(rows(api)) == 1


def test_cancel_stops_a_queued_job_and_a_running_job(start):
    gate = Gate(reply(text("step"), stop_reason="pause_turn"))
    api, mcp = start(gate, config=api_config(workers=1))
    running = mcp.ok("research_start", job())["id"]
    gate.wait_until_entered()
    queued = mcp.ok("research_start", job(input="Second."))["id"]
    assert mcp.ok("research_cancel", {"job_id": queued})["status"] == "cancelled"
    assert mcp.ok("research_cancel", {"job_id": running})["status"] == "running"
    gate.released.set()
    assert mcp.finished(running)["status"] == "cancelled"
    assert len(api.provider.requests) == 1


def test_foreign_and_unknown_job_ids_give_one_answer_and_no_data(start):
    gate = Gate(reply(text("private answer")))
    api, mcp = start(gate)
    job_id = mcp.ok("research_start", job())["id"]
    gate.wait_until_entered()
    for tool in ("research_status", "research_cancel"):
        foreign = mcp.refused(tool, {"job_id": job_id}, "beta")
        assert foreign == mcp.refused(tool, {"job_id": "unknown"}, "beta") == "not_found: There is no job with this id."
    gate.released.set()
    # The refused cancel of the other caller changed nothing.
    assert mcp.finished(job_id)["status"] == "succeeded"


@pytest.mark.parametrize(
    ("fields", "rules", "code"),
    [
        ({"max_usd": "5"}, {"monthly_usd_cap": 4}, "monthly_cap"),
        ({"max_usd": "11"}, {}, "over_maximum"),
        ({"model": "other-model"}, {}, "not_allowed"),
        ({"limits": {"max_searches": 101}}, {}, "over_maximum"),
        ({"unknown": "x"}, {}, "invalid_request"),
        ({"idempotency_key": "bad\tkey"}, {}, "invalid_request"),
        ({"idempotency_key": ""}, {}, "invalid_request"),
        ({"idempotency_key": 5}, {}, "invalid_request"),
    ],
)
def test_a_refused_start_makes_no_job(start, fields, rules, code):
    api, mcp = start(config=api_config(alpha=rules))
    assert mcp.refused("research_start", job(**fields)).startswith(f"{code}: ")
    assert rows(api) == [] and api.provider.requests == []


def test_a_missing_server_key_is_named_to_no_caller(start):
    _, mcp = start(env={})
    assert mcp.refused("research_start", job()) == "service_unavailable: The service cannot run this job. Ask its operator."


def test_no_new_job_starts_after_a_stop_signal(start):
    api, mcp = start()
    api.service.stop_intake()
    assert mcp.refused("research_start", job()).startswith("shutting_down: ")
    assert rows(api) == []


def with_defaults(**defaults: object):
    config = api_config()
    callers = dict(config.callers)
    callers["alpha"] = type(callers["alpha"]).model_validate(callers["alpha"].model_dump() | {"mcp_defaults": defaults})
    return config.model_copy(update={"callers": callers})


def test_defaults_of_the_caller_fill_a_start(start):
    defaults = {"profile": "main", "model": MODEL, "max_usd": Decimal("1.50"), "limits": {"max_searches": 0, "max_fetches": 0}}
    api, mcp = start(reply(text("done")), config=with_defaults(**defaults))
    started = mcp.ok("research_start", {"input": "Only an input.", "model": None})
    assert started["max_usd"] == "1.50"
    assert mcp.finished(started["id"])["status"] == "succeeded"
    sent = api.provider.requests[0].body
    assert sent["model"] == MODEL and "tools" not in sent
    # The other caller has no defaults.
    assert mcp.refused("research_start", {"input": "x"}, "beta").startswith("invalid_request: Give profile, model, max_usd.")


def test_an_argument_wins_over_the_default(start):
    config = with_defaults(profile="missing", model="other", max_usd=Decimal("1"), limits={"max_searches": 101})
    _, mcp = start(reply(text("done")), config=config)
    started = mcp.ok("research_start", job(max_usd="3", limits={"max_searches": 1}))
    assert started["max_usd"] == "3"


@pytest.mark.parametrize("missing", ["profile", "model", "max_usd"])
def test_a_start_names_the_field_that_has_no_value(start, missing):
    api, mcp = start()
    arguments = job()
    del arguments[missing]
    assert mcp.refused("research_start", arguments) == f"invalid_request: Give {missing}. The caller has no default for it."
    assert rows(api) == []


def test_example_defaults_are_read_from_toml():
    import tomllib

    from api_support import caller_toml
    from conftest import CONFIG_TOML

    from agent_research.config import Config

    block = '[callers.alpha.mcp_defaults]\nprofile = "main"\nmax_usd = 1.00\nlimits = { max_searches = 2 }\n'
    loaded = Config.model_validate(tomllib.loads(CONFIG_TOML + caller_toml("alpha") + block, parse_float=Decimal))
    defaults = loaded.callers["alpha"].mcp_defaults
    assert (defaults.profile, defaults.model, defaults.max_usd, defaults.limits.max_searches) == ("main", None, Decimal("1.00"), 2)
    for line, field in (("maxusd = 1", "maxusd"), ("max_usd = 0", "max_usd")):
        with pytest.raises(ValueError, match=field):
            Config.model_validate(tomllib.loads(CONFIG_TOML + caller_toml("alpha") + f"[callers.alpha.mcp_defaults]\n{line}\n"))


def many_sources(count: int, width: int = 1):
    blocks = []
    for number in range(count):
        page = search_result(f"s{number}", f"https://example.com/{number}/{'p' * width}")
        blocks += [search_use(f"s{number}", f"query {number}"), page]
    return reply(*blocks, text("the answer"))


def sized(mcp, job_id: str, **arguments: object) -> dict:
    failed, body = mcp.call("research_status", {"job_id": job_id} | arguments)
    assert not failed, body
    assert len(body.encode()) <= mcp_api.MAX_REPLY_BYTES
    return json.loads(body)


def test_status_lists_few_urls_unless_asked_for_all(start):
    _, mcp = start(many_sources(30))
    job_id = mcp.ok("research_start", job())["id"]
    mcp.finished(job_id)
    short = sized(mcp, job_id)
    assert short["result"]["counts"] == {"searched": 30, "fetched": 0, "queries": 30}
    assert short["result"]["searched"] == [f"https://example.com/{number}/p" for number in range(20)]
    assert "queries" not in short["result"] and "fetched" not in short["result"]
    assert short["cut"] == {"searched": 10}
    full = sized(mcp, job_id, full_sources=True)
    assert [page["url"] for page in full["result"]["searched"]] == [f"https://example.com/{number}/p" for number in range(30)]
    assert full["result"]["queries"] == [f"query {number}" for number in range(30)] and full["result"]["fetched"] == []
    assert "cut" not in full


def test_full_source_lists_are_cut_at_the_size_limit(start):
    _, mcp = start(many_sources(60, width=2000))
    job_id = mcp.ok("research_start", job())["id"]
    mcp.finished(job_id)
    full = sized(mcp, job_id, full_sources=True)
    result = full["result"]
    assert 0 < len(result["searched"]) < 60
    # The short queries still fit after the long URLs stop.
    assert full["cut"] == {"searched": 60 - len(result["searched"])} and len(result["queries"]) == 60
    short = sized(mcp, job_id)
    assert short["cut"]["searched"] == 60 - len(short["result"]["searched"])


def fetched(*urls: str) -> list[dict]:
    return [block for number, url in enumerate(urls) for block in (fetch_use(f"f{number}", url), fetch_result(f"f{number}", url))]


def test_full_sources_hold_each_fetched_page(start):
    urls = ["https://example.com/first", "https://example.com/second"]
    _, mcp = start(reply(*fetched(*urls), text("done")))
    job_id = mcp.ok("research_start", job())["id"]
    mcp.finished(job_id)
    assert sized(mcp, job_id)["result"]["counts"]["fetched"] == 2
    assert sized(mcp, job_id, full_sources=True)["result"]["fetched"] == urls


def test_the_three_source_lists_are_cut_together(start):
    """The long fetched URLs do not fit after the pages, and the short queries fill the last bytes."""
    pages = search_result("s", *(f"https://example.com/{number}" for number in range(1000)))
    queries = [search_use(f"q{number}", "q") for number in range(100)]
    long_urls = fetched(*(f"https://example.com/{number}/{'f' * 300}" for number in range(3)))
    _, mcp = start(reply(*queries, pages, *long_urls, text("done")))
    job_id = mcp.ok("research_start", job())["id"]
    mcp.finished(job_id)
    full = sized(mcp, job_id, full_sources=True)
    result = full["result"]
    assert result["searched"] and result["queries"]
    assert full["cut"] == {"searched": 1000 - len(result["searched"]), "fetched": 3, "queries": 100 - len(result["queries"])}


@pytest.mark.parametrize(("full_sources", "limit"), [(False, 48_000), (True, 24_000)])
def test_an_output_at_the_limit_is_whole(start, full_sources, limit):
    # The two quotes of the JSON string count.
    fits = "a" * (limit - 2)
    _, mcp = start(reply(text(fits)), reply(text(fits + "a")))
    for number, cut in enumerate([None, {"output_chars": 1}]):
        job_id = mcp.ok("research_start", job(input=f"Question {number}."))["id"]
        mcp.finished(job_id)
        body = sized(mcp, job_id, full_sources=full_sources)
        assert body["result"]["output"] == fits and body.get("cut") == cut


def test_a_list_item_at_the_limit_is_kept(start):
    api, mcp = start()

    def status(query: str) -> str:
        api.provider.replies.append(reply(search_use("s", query), text("done")))
        job_id = mcp.ok("research_start", job(input=f"{len(query)} characters."))["id"]
        mcp.finished(job_id)
        return mcp.call("research_status", {"job_id": job_id, "full_sources": True})[1]

    # Only the query differs between these replies, so the empty query gives the size of all other text.
    empty = len(status("").encode())
    room_for_cut = len(',"cut":{"searched":0,"fetched":0,"queries":1}')
    largest = mcp_api.MAX_REPLY_BYTES - empty - room_for_cut - 1
    assert json.loads(status("x" * largest))["result"]["queries"] == ["x" * largest]
    assert json.loads(status("x" * (largest + 1)))["cut"] == {"queries": 1}


@pytest.mark.parametrize(
    "answer",
    # The last one has its escapes at the start, so one proportional cut is not enough.
    ["word " * 12_000, '"\\\n\x01' * 15_000, "\U0001f600é" * 30_000, "\x01" * 20_000 + "a" * 60_000],
    ids=["ascii", "escapes", "wide", "uneven"],
)
def test_a_long_output_is_cut_and_the_reply_says_how_much(start, answer):
    _, mcp = start(reply(text(answer)))
    job_id = mcp.ok("research_start", job())["id"]
    mcp.finished(job_id)
    body = sized(mcp, job_id)
    shown = body["result"]["output"]
    assert answer.startswith(shown) and len(shown) > 1000
    assert body["cut"] == {"output_chars": len(answer) - len(shown)}


def test_a_long_structured_output_is_cut_as_json_text(start):
    value = {"items": ["x" * 100] * 600}
    _, mcp = start(reply(text(json.dumps(value))))
    schema = {"type": "object", "properties": {"items": {"type": "array", "items": {"type": "string"}}}}
    job_id = mcp.ok("research_start", job(output_schema=schema))["id"]
    mcp.finished(job_id)
    body = sized(mcp, job_id)
    assert json.dumps(value, separators=(",", ":")).startswith(body["result"]["output"])
    assert body["cut"]["output_chars"] > 0


def test_full_sources_take_room_from_the_output(start):
    page = search_result("s1", "https://example.com/a")
    _, mcp = start(reply(search_use("s1", "q"), page, text("a" * 60_000)))
    job_id = mcp.ok("research_start", job())["id"]
    mcp.finished(job_id)
    assert len(sized(mcp, job_id)["result"]["output"]) > 40_000
    full = sized(mcp, job_id, full_sources=True)
    assert 20_000 < len(full["result"]["output"]) < 25_000


def test_the_cut_note_fits_when_the_lists_fill_the_reply(start):
    """Each query takes 4 bytes, so the filled lists leave less room than the `cut` note needs."""
    blocks = [search_use(f"s{number}", "q") for number in range(20_000)]
    _, mcp = start(reply(*blocks, text("done")))
    job_id = mcp.ok("research_start", job())["id"]
    mcp.finished(job_id)
    full = sized(mcp, job_id, full_sources=True)
    assert full["cut"] == {"queries": 20_000 - len(full["result"]["queries"])}


def test_the_status_does_not_repeat_the_scope(start):
    _, mcp = start(reply(text("done")))
    job_id = mcp.ok("research_start", job(scope="s" * 100_000))["id"]
    mcp.finished(job_id)
    assert "scope" not in sized(mcp, job_id)


def test_no_tool_call_makes_a_telemetry_span(start, monkeypatch):
    spans = []

    @contextmanager
    def record(**span: object):
        spans.append(span)
        yield MagicMock()

    monkeypatch.setattr(_otel, "otel_span", record)
    _, mcp = start()
    mcp.refused("research_status", {"job_id": "x"})
    assert spans == []


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("research_status", {}),
        ("research_status", {"job_id": 5}),
        ("research_status", {"job_id": "x", "full_sources": "hidden-value"}),
        ("research_status", {"job_id": "x", "hidden-name": 1}),
        ("research_cancel", {"job_id": {"hidden-value": 1}}),
    ],
)
def test_bad_arguments_are_refused_without_their_values(start, tool, arguments):
    _, mcp = start()
    message = mcp.refused(tool, arguments)
    assert message.startswith("invalid_request: ") and "hidden" not in message


def test_an_unknown_tool_is_a_protocol_error(start):
    _, mcp = start()
    response = mcp.rpc("tools/call", {"name": "hidden-tool", "arguments": {}})
    assert response.json()["error"] == {"code": -32602, "message": "Unknown tool."}


def test_an_unexpected_error_and_the_job_content_reach_no_log_or_reply(start, monkeypatch, caplog, capfd):
    caplog.set_level(logging.DEBUG)
    api, mcp = start(reply(text("hidden-answer")))
    job_id = mcp.ok("research_start", job(input="hidden-input", scope="hidden-scope", idempotency_key="hidden-key"))["id"]
    mcp.finished(job_id)

    def crash(caller, job_id):
        raise RuntimeError("hidden-crash")

    monkeypatch.setattr(api.service, "get", crash)
    message = mcp.refused("research_status", {"job_id": job_id})
    assert message == "internal_error: Unexpected error."
    mcp.refused("research_start", job(input="hidden-input", idempotency_key="hidden-key"))
    mcp.refused("research_start", {"input": "hidden-input", "hidden-field": "hidden-value"})
    seen = caplog.text + "".join(capfd.readouterr())
    assert "hidden" not in seen and ENV["RESEARCH_API_KEY"] not in seen
    assert "tool research_status failed with RuntimeError" in seen
