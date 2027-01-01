import ipaddress
import json
import socket
import tomllib
from decimal import Decimal
from pathlib import Path

import pytest
from conftest import CONFIG_TOML, ENV, PUBLIC_ADDRESS, public_resolver
from fake_provider import MODEL

from agent_research.config import Config, load_config
from agent_research.loop import prepare_job
from agent_research.models import JobRefusedError, JobRequest
from agent_research.providers import check_base_url, resolve_host

LOOPBACK = str(ipaddress.IPv4Address(0x7F000001))
PRIVATE = str(ipaddress.IPv4Address(0x0A000001))
METADATA = str(ipaddress.IPv4Address(0xA9FEA9FE))
LOOPBACK_V6 = str(ipaddress.IPv6Address(1))
LINK_LOCAL_V6 = f"{ipaddress.IPv6Address((0xFE80 << 112) + 1)}%en0"
UNIQUE_LOCAL_V6 = str(ipaddress.IPv6Address((0xFD << 120) + 1))
MULTICAST = str(ipaddress.IPv4Address(0xE0000001))
MAPPED_LOOPBACK = f"::ffff:{LOOPBACK}"
NAT64_PRIVATE = str(ipaddress.IPv6Address((0x0064FF9B << 96) + 0x0A000001))


def refusal(job_data, config, *, env=ENV, resolve=public_resolver, **overrides) -> str:
    with pytest.raises(JobRefusedError) as caught:
        prepare_job(JobRequest.model_validate(job_data | overrides), config, env=env, resolve=resolve)
    return caught.value.code


def test_unknown_price_and_profile_are_refused(job_data, config):
    assert refusal(job_data, config, model="unpriced-model") == "unknown_price"
    assert refusal(job_data, config, profile="other") == "unknown_profile"


@pytest.mark.parametrize("key", ["", "with space", "key\n", "kéy", "a\x00b"])
def test_bad_key_is_refused_and_not_shown(job_data, config, key):
    with pytest.raises(JobRefusedError) as caught:
        prepare_job(JobRequest.model_validate(job_data), config, env={"RESEARCH_API_KEY": key}, resolve=public_resolver)
    assert caught.value.code == "missing_key"
    assert not key or key not in str(caught.value)


def test_missing_key_is_refused(job_data, config):
    assert refusal(job_data, config, env={}) == "missing_key"


def test_custom_sdk_headers_are_refused(job_data, config):
    assert refusal(job_data, config, env=ENV | {"ANTHROPIC_CUSTOM_HEADERS": "anthropic-beta: x"}) == "bad_environment"


def test_prepared_job_hides_the_key_and_merges_the_limits(job_data, config):
    job = prepare_job(JobRequest.model_validate(job_data | {"limits": {"max_searches": 0}}), config, env=ENV, resolve=public_resolver)
    assert ENV["RESEARCH_API_KEY"] not in repr(job)
    assert (job.limits.max_searches, job.limits.max_fetches) == (0, 3)


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "object", "properties": {"a": {"type": "integer", "minimum": 1}}},
        {"type": "thing"},
        {"$ref": "#/$defs/missing"},
        {"$ref": "https://example.com/schema.json"},
        {"$ref": "#/$defs/a", "$defs": {"a": {"type": "object", "properties": {"next": {"$ref": "#/$defs/a"}}}}},
        {"$ref": "#/definitions/a", "definitions": []},
        {"required": [["a"]]},
        {"items": [{"type": "string"}]},
        {"anyOf": {"type": "string"}},
        {"pattern": "("},
        {"enum": "a"},
    ],
)
def test_uncheckable_schema_is_refused(job_data, config, schema):
    assert refusal(job_data, config, output_schema=schema) == "bad_schema"


@pytest.mark.parametrize(
    "url",
    [
        "http://gateway.example.com",
        "ftp://gateway.example.com",
        "gateway.example.com",
        "https://",
        "https://user:pass@gateway.example.com",
        "https://gateway.example.com/?a=1",
        "https://gateway.example.com/#a",
        "https://gateway.example.com /api",
        "https://gateway.example.com\\@other.example.com",
        "https://gateway.example.com/api\n",
        "https://gateway.example.com:port",
    ],
)
def test_base_url_shape_is_refused(url):
    with pytest.raises(JobRefusedError):
        check_base_url(url, public_resolver)


@pytest.mark.parametrize(
    "address", [LOOPBACK, PRIVATE, METADATA, MULTICAST, LOOPBACK_V6, LINK_LOCAL_V6, UNIQUE_LOCAL_V6, MAPPED_LOOPBACK, NAT64_PRIVATE]
)
def test_base_url_with_a_non_public_address_is_refused(address):
    with pytest.raises(JobRefusedError, match="public"):
        check_base_url("https://gateway.example.com", lambda host, port: [PUBLIC_ADDRESS, address])


@pytest.mark.parametrize("host", [LOOPBACK, f"[{LOOPBACK_V6}]"])
def test_base_url_with_an_address_literal_is_checked(host):
    with pytest.raises(JobRefusedError):
        check_base_url(f"https://{host}/api", resolve_host)


def test_base_url_that_does_not_resolve_is_refused():
    def failing(host, port):
        raise OSError("no such host")

    for resolve in (failing, lambda host, port: []):
        with pytest.raises(JobRefusedError):
            check_base_url("https://gateway.example.com", resolve)


def test_public_base_url_passes():
    seen = []
    check_base_url("https://gateway.example.com:8443/api", lambda host, port: seen.append((host, port)) or [PUBLIC_ADDRESS])
    assert seen == [("gateway.example.com", 8443)]


def test_example_config_loads():
    config = load_config(Path(__file__).parent.parent / "config.example.toml")
    assert config.prices and config.profiles
    assert all(price.headroom_usd == Decimal("0.50") for price in config.prices.values())


@pytest.mark.parametrize(
    "broken",
    [
        'api_key_env = "not a name"',
        'api_key = "placeholder-secret-value"',
        'api_key_env = "placeholder-secret-value"',
    ],
)
def test_config_error_shows_no_value(tmp_path, broken):
    path = tmp_path / "config.toml"
    path.write_text(CONFIG_TOML.replace('api_key_env = "RESEARCH_API_KEY"', broken))
    with pytest.raises(JobRefusedError) as caught:
        load_config(path)
    assert caught.value.code == "bad_config"
    assert "profiles.main" in str(caught.value) and "placeholder-secret-value" not in str(caught.value)


def test_zero_headroom_is_refused():
    data = tomllib.loads(CONFIG_TOML.replace("headroom_usd = 0.50", "headroom_usd = 0"), parse_float=Decimal)
    with pytest.raises(ValueError):
        Config.model_validate(data)


@pytest.mark.parametrize(
    "change", [{"input": ""}, {"max_usd": 0}, {"max_usd": "NaN"}, {"effort": "max"}, {"max_use": 1}, {"limits": {"max_tokens": 0}}]
)
def test_bad_job_values_are_rejected(job_data, change):
    with pytest.raises(ValueError):
        JobRequest.model_validate_json(json.dumps(job_data | change))


def test_every_resolved_address_is_checked(monkeypatch):
    addresses = [PUBLIC_ADDRESS, PUBLIC_ADDRESS, PRIVATE]
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: [(None, None, None, "", (address, 443)) for address in addresses])
    assert resolve_host("gateway.example.com", 443) == addresses
    with pytest.raises(JobRefusedError, match="public"):
        check_base_url("https://gateway.example.com")


@pytest.mark.parametrize("field", ["input", "output", "cache_write", "cache_read", "search_usd"])
def test_negative_price_is_refused(field):
    data = tomllib.loads(CONFIG_TOML, parse_float=Decimal)
    data["prices"][MODEL][field] = Decimal("-0.01")
    with pytest.raises(ValueError, match=field):
        Config.model_validate(data)


@pytest.mark.parametrize("field", ["max_searches", "max_fetches", "page_tokens", "max_tokens", "timeout_seconds"])
def test_job_above_a_maximum_is_refused(job_data, config, field):
    highest = getattr(config.maximums, field)
    prepare_job(JobRequest.model_validate(job_data | {"limits": {field: highest}}), config, env=ENV, resolve=public_resolver)
    assert refusal(job_data, config, limits={field: highest + 1}) == "over_maximum"


def test_default_above_a_maximum_is_refused(job_data, config):
    low = config.model_copy(update={"maximums": config.maximums.model_copy(update={"max_searches": 1})})
    assert refusal(job_data, low) == "over_maximum"
