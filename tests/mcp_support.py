"""Helpers for the MCP tests: raw `2026-07-28` requests, and a real server on the loopback address."""

import json
import sqlite3
import threading

import uvicorn
from api_support import DEADLINE_SECONDS, TOKENS, UNFINISHED, wait_until
from mcp.types import CLIENT_CAPABILITIES_META_KEY, CLIENT_INFO_META_KEY, PROTOCOL_VERSION_META_KEY
from mcp.types.version import LATEST_MODERN_VERSION

from agent_research.api import create_app

HOST = "localhost:8000"


def envelope(method: str, params: dict | None = None) -> dict:
    meta = {
        PROTOCOL_VERSION_META_KEY: LATEST_MODERN_VERSION,
        CLIENT_INFO_META_KEY: {"name": "test-client", "version": "1"},
        CLIENT_CAPABILITIES_META_KEY: {},
    }
    return {"jsonrpc": "2.0", "id": 1, "method": method, "params": (params or {}) | {"_meta": meta}}


def headers(method: str, tool: str | None = None, caller: str | None = "alpha", **extra: str) -> dict[str, str]:
    values = {
        "Host": HOST,
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
        "MCP-Protocol-Version": LATEST_MODERN_VERSION,
        "Mcp-Method": method,
    }
    if tool:
        values["Mcp-Name"] = tool
    if caller:
        values["Authorization"] = f"Bearer {TOKENS[caller]}"
    return values | extra


def rows(api) -> list[tuple]:
    """Return `(id, caller, status)` of each stored job."""
    with sqlite3.connect(api.data_dir / "jobs.db") as db:
        return db.execute("SELECT id, caller, status FROM jobs ORDER BY created_at").fetchall()


class Mcp:
    """The tools of one running service, called over HTTP as one caller."""

    def __init__(self, client):
        self.client = client

    def rpc(self, method: str, params: dict | None = None, caller: str | None = "alpha", **extra: str):
        tool = (params or {}).get("name")
        return self.client.post("/mcp", headers=headers(method, tool, caller, **extra), json=envelope(method, params))

    def call(self, tool: str, arguments: dict, caller: str = "alpha") -> tuple[bool, str]:
        """Return the error flag and the text of one tool call."""
        response = self.rpc("tools/call", {"name": tool, "arguments": arguments}, caller)
        assert response.status_code == 200, response.text
        result = response.json()["result"]
        [content] = result["content"]
        return result.get("isError", False), content["text"]

    def ok(self, tool: str, arguments: dict, caller: str = "alpha") -> dict:
        failed, text = self.call(tool, arguments, caller)
        assert not failed, text
        return json.loads(text)

    def refused(self, tool: str, arguments: dict, caller: str = "alpha") -> str:
        failed, text = self.call(tool, arguments, caller)
        assert failed, text
        return text

    def finished(self, job_id: str, caller: str = "alpha", **arguments: object) -> dict:
        def check():
            body = self.ok("research_status", {"job_id": job_id} | arguments, caller)
            return body if body["status"] not in UNFINISHED else None

        return wait_until(check)


class LiveServer:
    """uvicorn in a thread on a free loopback port, so that a client sends real HTTP."""

    def __init__(self, service):
        config = uvicorn.Config(create_app(service), host="127.0.0.1", port=0, lifespan="on", log_config=None)
        self.server = uvicorn.Server(config)
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        wait_until(lambda: self.server.started)
        self.url = f"http://127.0.0.1:{self.server.servers[0].sockets[0].getsockname()[1]}"

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(DEADLINE_SECONDS)
        assert not self.thread.is_alive()
