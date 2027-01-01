import ipaddress
import json
from decimal import Decimal

import pytest
from fake_provider import MODEL, FakeProvider
from starlette.testclient import TestClient

from agent_research.api import create_app
from agent_research.config import Config
from agent_research.loop import Hooks, prepare_job, run_job
from agent_research.models import JobRequest
from agent_research.service import Service

PUBLIC_ADDRESS = str(ipaddress.IPv4Address(0x08080808))
ENV = {"RESEARCH_API_KEY": "test-key-value"}
HEADROOM = Decimal("0.50")
BASE_URL = "https://gateway.example.com/api"

CONFIG_TOML = f"""
[profiles.main]
base_url = "{BASE_URL}"
api_key_env = "RESEARCH_API_KEY"

[prices."{MODEL}"]
input = 2.00
output = 10.00
cache_write = 2.50
cache_read = 0.10
search_usd = 0.01
headroom_usd = 0.50

[defaults]
max_searches = 5
max_fetches = 3
page_tokens = 4000
max_tokens = 2000
timeout_seconds = 600

[maximums]
max_searches = 100
max_fetches = 100
page_tokens = 10000
max_tokens = 10000
timeout_seconds = 3600
"""


def public_resolver(host: str, port: int) -> list[str]:
    return [PUBLIC_ADDRESS]


@pytest.fixture
def config_path(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(CONFIG_TOML)
    return path


@pytest.fixture
def config():
    import tomllib

    return Config.model_validate(tomllib.loads(CONFIG_TOML, parse_float=Decimal))


@pytest.fixture
def job_data():
    return {"profile": "main", "model": MODEL, "input": "Research the invented topic.", "max_usd": "5"}


@pytest.fixture
def job_path(tmp_path, job_data):
    path = tmp_path / "job.json"
    path.write_text(json.dumps(job_data))
    return path


@pytest.fixture
def run(config, job_data):
    """Run one job against scripted replies. Return the result, the fake and the recorded delays."""

    def _run(*replies, hooks: Hooks | None = None, clock=None, **overrides):
        provider, delays = FakeProvider(*replies), []
        job = prepare_job(JobRequest.model_validate(job_data | overrides), config, env=ENV, resolve=public_resolver)
        options = {"clock": clock} if clock else {}
        result = run_job(job, hooks=hooks, transport=provider, sleep=delays.append, **options)
        assert provider.violations == []
        return result, provider, delays

    return _run


@pytest.fixture
def make_api(tmp_path):
    """Start a service on the shared data directory. Each call after `close` is a restart."""
    # `api_support` imports this module.
    from api_support import Api, Gate, api_config

    started, gates = [], []

    def _make(*replies, config=None, env=ENV, resolve=public_resolver, **options):
        gates.extend(reply for reply in replies if isinstance(reply, Gate))
        provider = FakeProvider(*replies)
        service = Service(config or api_config(), tmp_path / "data", env=env, resolve=resolve, transport=provider, **options)
        client = TestClient(create_app(service), raise_server_exceptions=False)
        client.__enter__()
        api = Api(client, service, provider, tmp_path / "data")
        open_client = {"open": True}

        def close():
            if open_client.pop("open", False):
                client.__exit__(None, None, None)
                assert provider.violations == []

        api.close = close
        started.append(api)
        return api

    yield _make
    for gate in gates:
        gate.released.set()
    for api in started:
        api.close()
