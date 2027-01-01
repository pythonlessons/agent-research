"""Helpers for the job API tests: a caller configuration, a gated reply and a client of one running service."""

import threading
import time
import tomllib
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal

from conftest import CONFIG_TOML
from fake_provider import MODEL
from starlette.testclient import TestClient

from agent_research.auth import hash_token
from agent_research.config import Config

TOKENS = {"alpha": "alpha-test-token", "beta": "beta-test-token"}
# 1000 input and 100 output tokens at 2 and 10 USD per million.
REPLY_COST = "0.003"
UNFINISHED = {"queued", "running"}
DEADLINE_SECONDS = 10


def caller_toml(name: str, **fields: object) -> str:
    values = {
        "token_sha256": hash_token(TOKENS[name]),
        "profiles": ["main"],
        "models": [MODEL, "unpriced-model"],
        "monthly_usd_cap": 100,
        "max_usd_per_job": 10,
        "requests_per_minute": 1000,
    } | fields
    lines = [f"{key} = {value!r}" if isinstance(value, str | list) else f"{key} = {value}" for key, value in values.items()]
    return f"\n[callers.{name}]\n" + "\n".join(lines) + "\n"


def api_config(*, workers: int = 2, retention_days: int = 30, **callers: dict) -> Config:
    text = CONFIG_TOML + f"\n[server]\nworkers = {workers}\nretention_days = {retention_days}\n"
    text += "".join(caller_toml(name, **callers.get(name, {})) for name in TOKENS)
    return Config.model_validate(tomllib.loads(text, parse_float=Decimal))


def auth(name: str = "alpha", **headers: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {TOKENS[name]}"} | headers


class Moment:
    """A wall clock that a test sets."""

    def __init__(self, *parts: int):
        self.value = datetime(*(parts or (2027, 1, 15, 12)), tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.value


class Gate:
    """A reply that waits until the test releases it."""

    def __init__(self, reply: Callable):
        self.reply = reply
        self.entered, self.released = threading.Event(), threading.Event()

    def __call__(self):
        self.entered.set()
        assert self.released.wait(DEADLINE_SECONDS)
        return self.reply()

    def wait_until_entered(self) -> None:
        assert self.entered.wait(DEADLINE_SECONDS)


def wait_until(check: Callable[[], object]) -> object:
    deadline = time.monotonic() + DEADLINE_SECONDS
    while not (value := check()):
        assert time.monotonic() < deadline, "the condition did not become true in time"
        time.sleep(0.005)
    return value


class Api:
    def __init__(self, client: TestClient, service, provider, data_dir):
        self.client, self.service, self.provider, self.data_dir = client, service, provider, data_dir

    def post(self, body: object, key: str = "key-1", name: str = "alpha"):
        options = {"content": body} if isinstance(body, bytes) else {"json": body}
        return self.client.post("/v1/jobs", headers=auth(name, **{"Idempotency-Key": key}), **options)

    def submit(self, body: object, key: str = "key-1", name: str = "alpha") -> str:
        response = self.post(body, key, name)
        assert response.status_code == 202, response.text
        return response.json()["id"]

    def job(self, job_id: str, name: str = "alpha") -> dict:
        response = self.client.get(f"/v1/jobs/{job_id}", headers=auth(name))
        assert response.status_code == 200, response.text
        return response.json()

    def cancel(self, job_id: str, name: str = "alpha"):
        return self.client.post(f"/v1/jobs/{job_id}/cancel", headers=auth(name))

    def finished(self, job_id: str, name: str = "alpha") -> dict:
        def check():
            view = self.job(job_id, name)
            return view if view["status"] not in UNFINISHED else None

        return wait_until(check)
