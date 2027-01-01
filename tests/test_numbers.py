"""Each number of a request and of the configuration is bounded, so that no later formatting of it can grow."""

import json
import sqlite3
import tomllib
from decimal import Decimal

import pytest
from api_support import Gate, api_config, caller_toml
from conftest import CONFIG_TOML
from fake_provider import MODEL, reply, text
from mcp_support import Mcp, envelope, headers, rows

from agent_research.config import Caller, McpDefaults, Price, load_config
from agent_research.models import JobRefusedError, JobRequest, Limits

# The `5000` values have a short plain text, so a server without the bound cannot harm the test run with them.
BAD_MAX_USD = [
    "1e-999999999",
    "1E+999999999",
    "0E-999999999",
    "0E+999999999",
    "1e-5000",
    "1E+5000",
    "-0",
    "0",
    "-1",
    "NaN",
    "Infinity",
    "0.0000001",
    "1.0000001",
    "1000000001",
    "1e-9999999999999999999",
    "1e9999999999999999999",
]


def job(max_usd: object) -> dict:
    return {"profile": "main", "model": MODEL, "input": "x", "max_usd": max_usd}


@pytest.mark.parametrize("value", BAD_MAX_USD)
def test_a_bad_max_usd_stores_no_job_over_http(make_api, value):
    api = make_api()
    response = api.post(job(value))
    assert (response.status_code, response.json()["error"]["code"]) == (422, "invalid_request")
    assert rows(api) == [] and api.provider.requests == []


@pytest.mark.parametrize("value", BAD_MAX_USD)
def test_a_bad_max_usd_stores_no_job_over_mcp(make_api, value):
    api = make_api()
    assert Mcp(api.client).refused("research_start", job(value)).startswith("invalid_request: ")
    assert rows(api) == [] and api.provider.requests == []


@pytest.mark.parametrize("number", [b"1e-999999999", b"1e999999999", b"0e-999999999", b"1e-7"])
def test_a_bad_max_usd_written_as_a_json_number_stores_no_job(make_api, number):
    api = make_api()
    response = api.post(b'{"profile":"main","model":"test-model","input":"x","max_usd":' + number + b"}")
    assert (response.status_code, response.json()["error"]["code"]) == (422, "invalid_request")
    assert rows(api) == []


# Trailing zeros are no decimal places, and they make no text longer than the input.
@pytest.mark.parametrize("value", ["0.000001", "2.0000000", "1E+3", "1000000000"])
def test_max_usd_at_a_bound_is_read_as_written(value):
    assert str(JobRequest.model_validate(job(value)).max_usd) == value


PRICE = {"input": 1, "output": 1, "cache_write": 1, "cache_read": 1, "search_usd": 1, "headroom_usd": 1}
CALLER = {
    "token_sha256": "0" * 8 * 8,
    "profiles": [],
    "models": [],
    "monthly_usd_cap": 1,
    "max_usd_per_job": 1,
    "requests_per_minute": 1,
}
MAY_BE_ZERO = [(Price, PRICE, name) for name in ("input", "output", "cache_write", "cache_read", "search_usd")]
MAY_BE_ZERO.append((Caller, CALLER, "monthly_usd_cap"))
ABOVE_ZERO = [(Price, PRICE, "headroom_usd"), (Caller, CALLER, "max_usd_per_job"), (McpDefaults, {}, "max_usd")]


@pytest.mark.parametrize(("model", "fields", "name"), MAY_BE_ZERO + ABOVE_ZERO)
@pytest.mark.parametrize("value", ["1e-999999999", "1E+999999999", "0.0000001", "-1", "NaN", "Infinity", "1000000001"])
def test_a_bad_amount_of_the_configuration_is_refused(model, fields, name, value):
    with pytest.raises(ValueError, match=name):
        model.model_validate(fields | {name: Decimal(value)})


@pytest.mark.parametrize(("model", "fields", "name"), ABOVE_ZERO)
@pytest.mark.parametrize("value", ["0", "-0", "0E-999999999"])
def test_an_amount_that_must_be_above_zero_refuses_zero(model, fields, name, value):
    with pytest.raises(ValueError, match=name):
        model.model_validate(fields | {name: Decimal(value)})


@pytest.mark.parametrize(("model", "fields", "name"), MAY_BE_ZERO)
@pytest.mark.parametrize("value", ["0", "-0", "-0.00", "0E+999999999", "0E-999999999"])
def test_each_form_of_zero_becomes_a_plain_zero(model, fields, name, value):
    assert str(getattr(model.model_validate(fields | {name: Decimal(value)}), name)) == "0"


def test_the_request_rate_of_a_caller_has_a_maximum():
    assert Caller.model_validate(CALLER | {"requests_per_minute": 1_000_000}).requests_per_minute == 1_000_000
    with pytest.raises(ValueError, match="requests_per_minute"):
        Caller.model_validate(CALLER | {"requests_per_minute": 1_000_001})


@pytest.mark.parametrize("number", ["9" * 5000, "1e9999999999999999999"], ids=["huge integer", "huge exponent"])
def test_a_configuration_with_a_number_that_cannot_be_read_is_refused(tmp_path, number):
    """The TOML reader itself raises for these, before the model checks a bound."""
    path = tmp_path / "config.toml"
    text = CONFIG_TOML + caller_toml("alpha", monthly_usd_cap=7)
    assert "monthly_usd_cap = 7" in text
    path.write_text(text.replace("monthly_usd_cap = 7", f"monthly_usd_cap = {number}"))
    with pytest.raises(JobRefusedError, match="cannot be read"):
        load_config(path)


def test_a_row_with_an_amount_of_an_older_build_does_not_break_a_read(make_api):
    """An older build stored any positive `max_usd`. `1E-5000` is safe to format, if a read ever formats it."""
    gate = Gate(reply(text("first")))
    api = make_api(gate, config=api_config(workers=1))
    api.submit(job("5"), key="running")
    old = api.submit(job("5"), key="old")
    with sqlite3.connect(api.data_dir / "jobs.db") as db:
        # The stored hash of an older build belongs to the old value, not to the request that this test sends.
        change = """UPDATE jobs SET request_hash = 'of-the-old-value', reserved_usd = '1E-5000',
                    request = replace(request, '"max_usd":"5"', '"max_usd":"1E-5000"') WHERE id = ?"""
        db.execute(change, (old,))
        assert "1E-5000" in db.execute("SELECT request FROM jobs WHERE id = ?", (old,)).fetchone()[0]
    mcp = Mcp(api.client)
    assert mcp.ok("research_status", {"job_id": old})["status"] == "queued"
    assert api.job(old)["status"] == "queued"
    # The old value is refused before the stored job is read, and another value does not match it.
    assert mcp.refused("research_start", job("1E-5000") | {"idempotency_key": "old"}).startswith("invalid_request: ")
    assert mcp.refused("research_start", job("5") | {"idempotency_key": "old"}).startswith("idempotency_conflict: ")
    gate.released.set()
    # The queued old job fails in the runner, and it sends no request.
    assert api.finished(old)["error"]["code"] == "internal_error"
    assert len(api.provider.requests) == 1


@pytest.mark.parametrize("keyword", ["const", "enum", "default", "examples"])
@pytest.mark.parametrize("number", ["NaN", "Infinity", "-Infinity", "1e999999999"])
@pytest.mark.parametrize("transport", ["http", "mcp"])
def test_a_schema_with_a_number_that_json_cannot_hold_stores_no_job(make_api, keyword, number, transport):
    api = make_api()
    value = f"[{number}]" if keyword in ("enum", "examples") else number
    fields = f'"profile":"main","model":"{MODEL}","input":"x","max_usd":"5","output_schema":{{"{keyword}":{value}}}'
    if transport == "http":
        response = api.post(f"{{{fields}}}".encode())
        assert (response.status_code, response.json()["error"]["code"]) == (422, "bad_schema")
    else:
        message = json.dumps(envelope("tools/call", {"name": "research_start", "arguments": {}}))
        body = message.replace('"arguments": {}', f'"arguments": {{{fields}}}')
        assert body != message
        response = api.client.post("/mcp", headers=headers("tools/call", "research_start"), content=body.encode())
        assert response.json()["result"]["content"][0]["text"].startswith("bad_schema: ")
    assert rows(api) == [] and api.provider.requests == []


INTEGER_FIELDS = [
    *(f"{table}.{name}" for table in ("defaults", "maximums", "callers.alpha.mcp_defaults.limits") for name in Limits.model_fields),
    "callers.alpha.requests_per_minute",
    "server.workers",
    "server.retention_days",
]


def config_file(tmp_path, field: str, toml_value: str):
    """Write a configuration that is valid, except that `field` holds `toml_value`."""
    data = tomllib.loads(CONFIG_TOML + caller_toml("alpha"))
    *tables, name = field.split(".")
    table = data
    for part in tables:
        table = table.setdefault(part, {})
    table[name] = "REPLACED"
    path = tmp_path / "config.toml"
    path.write_text(toml_of(data).replace('"REPLACED"', toml_value))
    return path


def toml_of(data: dict, prefix: str = "") -> str:
    plain = "".join(f"{key} = {json.dumps(value)}\n" for key, value in data.items() if not isinstance(value, dict))
    nested = "".join(toml_of(value, f"{prefix}{json.dumps(key)}.") for key, value in data.items() if isinstance(value, dict))
    return (f"[{prefix.removesuffix('.')}]\n" if prefix and plain else "") + plain + nested


@pytest.mark.parametrize("field", INTEGER_FIELDS)
# Each of these is refused fast. A float such as `1e999999999` would take minutes to convert on a build without the check.
@pytest.mark.parametrize("value", ["2.0", "1e5000", '"2"', "true"])
def test_an_integer_field_of_the_file_takes_a_toml_integer_only(tmp_path, field, value):
    assert load_config(config_file(tmp_path, field, "2"))
    with pytest.raises(JobRefusedError, match=f"{field}.*valid integer"):
        load_config(config_file(tmp_path, field, value))


def test_a_request_still_takes_a_limit_as_text_or_as_a_whole_float():
    limits = JobRequest.model_validate(job("5") | {"limits": {"max_searches": "2", "max_fetches": 3.0}}).limits
    assert (limits.max_searches, limits.max_fetches) == (2, 3)
