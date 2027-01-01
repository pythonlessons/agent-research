"""The real server process: SIGTERM, a kill and a restart, and what uvicorn writes to its log.

A case starts one or two server processes, so it takes some seconds. Most of that time is the import of the provider SDK.
"""

import json
import signal
import socket
import sqlite3
import subprocess
import sys
from pathlib import Path

import httpx2
import pytest
from api_support import REPLY_COST, TOKENS, auth, caller_toml, wait_until
from conftest import CONFIG_TOML
from fake_provider import MODEL

HARNESS = Path(__file__).parent / "serve_scripted.py"


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def job(word: str) -> dict:
    return {"profile": "main", "model": MODEL, "input": f"{word} private-input", "max_usd": "5"}


class Server:
    def __init__(self, control: Path):
        self.control, self.port = control, free_port()
        config = control / "config.toml"
        config.write_text(CONFIG_TOML + "\n[server]\nworkers = 1\n" + caller_toml("alpha"))
        self.log = control / f"server-{self.port}.log"
        with self.log.open("w") as output:
            self.process = subprocess.Popen(
                [sys.executable, str(HARNESS), str(self.port), str(config), str(control)], stdout=output, stderr=subprocess.STDOUT
            )
        self.client = httpx2.Client(base_url=f"http://127.0.0.1:{self.port}", trust_env=False, timeout=10)
        wait_until(self.healthy)

    def healthy(self) -> bool:
        assert self.process.poll() is None, self.log.read_text()
        try:
            return self.client.get("/healthz").json() == {"status": "ok"}
        except httpx2.TransportError:
            return False

    def submit(self, word: str) -> str:
        response = self.client.post("/v1/jobs", headers=auth(**{"Idempotency-Key": f"private-key-{word}"}), json=job(word))
        assert response.status_code == 202, response.text
        return response.json()["id"]

    def job(self, job_id: str) -> dict:
        return self.client.get(f"/v1/jobs/{job_id}", headers=auth()).json()

    def requests(self) -> list[str]:
        path = self.control / "requests"
        return path.read_text().split() if path.exists() else []

    def row(self, job_id: str) -> tuple:
        with sqlite3.connect(self.control / "data" / "jobs.db") as db:
            return db.execute("SELECT status, charged_usd FROM jobs WHERE id = ?", (job_id,)).fetchone()

    def refuses_connections(self) -> bool:
        try:
            socket.create_connection(("127.0.0.1", self.port), timeout=1).close()
        except ConnectionRefusedError:
            return True
        return False

    def stop(self) -> None:
        self.client.close()
        if self.process.poll() is None:
            self.process.kill()
        self.process.wait(timeout=10)


@pytest.fixture
def start_server(tmp_path):
    servers = []

    def _start():
        servers.append(Server(tmp_path))
        return servers[-1]

    yield _start
    for server in servers:
        server.stop()


def assert_no_private_text(log: str) -> None:
    for hidden in ("private-input", "private-answer", "private-key", TOKENS["alpha"], "test-key-value", "private-header"):
        assert hidden not in log


def test_sigterm_finishes_the_running_job_and_starts_no_other(start_server, tmp_path):
    server = start_server()
    running, queued = server.submit("block"), server.submit("plain")
    wait_until(lambda: len(server.requests()) == 2)
    body = json.dumps(job("late")).encode()
    head = (
        "POST /v1/jobs HTTP/1.1\r\nHost: test\r\n"
        f"Authorization: Bearer {TOKENS['alpha']}\r\nIdempotency-Key: private-key-late\r\nContent-Length: {len(body)}\r\n\r\n"
    )
    # A request that is not complete keeps the server in its connection wait, before the application shutdown.
    with socket.create_connection(("127.0.0.1", server.port), timeout=10) as late:
        late.sendall(head.encode() + body[:10])
        server.process.send_signal(signal.SIGTERM)
        wait_until(server.refuses_connections)
        (tmp_path / "release").touch()
        wait_until(lambda: server.row(running)[0] == "succeeded")
        late.sendall(body[10:])
        answer = b"".join(iter(lambda: late.recv(4096), b""))
    assert answer.startswith(b"HTTP/1.1 503 ") and b'"shutting_down"' in answer
    assert server.process.wait(timeout=15) in (0, -signal.SIGTERM)
    assert (server.row(running), server.row(queued)[0]) == (("succeeded", "0.006"), "queued")
    assert server.requests() == ["block", "block"]
    assert_no_private_text(server.log.read_text())


def test_killed_server_restarts_and_does_not_run_the_job_again(start_server, tmp_path):
    first = start_server()
    running, queued = first.submit("block"), first.submit("plain")
    wait_until(lambda: len(first.requests()) == 2)
    assert first.job(running)["progress"]["cost_usd"] == REPLY_COST
    first.process.kill()
    first.process.wait(timeout=10)
    server = start_server()
    wait_until(lambda: server.job(queued)["status"] == "succeeded")
    view = server.job(running)
    assert (view["status"], view["cost_usd"], view["result"]) == ("interrupted", "0.503", None)
    assert server.requests() == ["block", "block", "plain"]
    log = server.log.read_text()
    assert f"job {running} interrupted by a restart" in log
    assert_no_private_text(log + first.log.read_text())


def test_server_log_and_errors_hold_no_request_text(start_server):
    server = start_server()
    responses = [
        server.client.get("/v1/jobs/x", headers={"Authorization": "Bearer private-header"}),
        server.client.post("/v1/jobs", headers=auth(**{"Idempotency-Key": "private-key"}), content=b'{"private-input"'),
        server.client.post("/v1/jobs", headers=auth(**{"Idempotency-Key": "private-key"}), content=b"private-input" * 100_000),
    ]
    assert [response.status_code for response in responses] == [401, 422, 413]
    assert all("private" not in response.text for response in responses)
    assert "server" not in server.client.get("/healthz").headers
    # A request that is not HTTP makes uvicorn write its own warning.
    with socket.create_connection(("127.0.0.1", server.port), timeout=10) as broken:
        broken.sendall(b"private-input private-header\r\n\r\n")
        broken.recv(4096)
    # A client that goes away inside its body leaves no job and no text in the log.
    head = (
        f"POST /v1/jobs HTTP/1.1\r\nHost: test\r\nAuthorization: Bearer {TOKENS['alpha']}\r\n"
        "Idempotency-Key: private-key\r\nContent-Length: 100\r\n\r\nprivate-input"
    )
    with socket.create_connection(("127.0.0.1", server.port), timeout=10) as gone:
        gone.sendall(head.encode())
    wait_until(lambda: "request failed with ClientDisconnect" in server.log.read_text())
    assert server.healthy() and server.requests() == []
    server.process.send_signal(signal.SIGTERM)
    server.process.wait(timeout=15)
    log = server.log.read_text()
    assert "Invalid HTTP request received." in log
    # No access log, which would hold the address of each client.
    assert "/healthz" not in log and "/v1/jobs" not in log
    assert_no_private_text(log)
