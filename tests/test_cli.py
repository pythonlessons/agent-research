import json
import os
import signal
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import ENV, public_resolver
from fake_provider import FakeProvider, reply, search_result, text

from agent_research import cli

ROOT = Path(__file__).parent.parent


@pytest.fixture
def run_cli(tmp_path, config_path, job_path):
    out = tmp_path / "results"

    def _run(*replies, env=ENV, out_dir=out, job=job_path):
        provider = FakeProvider(*replies)
        argv = ["run", str(job), "--config", str(config_path), "--out", str(out_dir)]
        code = cli.main(argv, env=env, resolve=public_resolver, transport=provider)
        assert provider.violations == []
        return code, provider

    return _run, out


def read_results(out: Path) -> list[dict]:
    return [json.loads(path.read_text()) for path in sorted(out.iterdir())]


def test_run_writes_an_owner_only_result_file(run_cli, capsys):
    run, out = run_cli
    previous = os.umask(0o277)
    try:
        out.mkdir(mode=0o700)
        out.chmod(0o700)
        code, _ = run(reply(text("done")))
    finally:
        os.umask(previous)
    [path] = out.iterdir()
    assert code == 0
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert capsys.readouterr().out == f"succeeded {path}\n"
    result = read_results(out)[0]
    assert list(result) == ["status", "model", "output", "searched", "fetched", "queries", "usage", "cost_usd", "error"]
    assert (result["output"], result["cost_usd"], result["error"]) == ("done", "0.003", None)


def test_second_run_writes_a_new_file(run_cli):
    run, out = run_cli
    run(reply(text("first")))
    [first] = out.iterdir()
    before = first.read_text()
    run(reply(text("second")))
    assert len(list(out.iterdir())) == 2
    assert first.read_text() == before


def test_existing_file_is_never_overwritten(run_cli, monkeypatch):
    run, out = run_cli
    out.mkdir()
    (out / "taken.json").write_text("kept")
    monkeypatch.setattr(cli, "new_job_id", lambda: "taken")
    with pytest.raises(FileExistsError):
        run(reply(text("done")))
    assert (out / "taken.json").read_text() == "kept"


def test_failed_job_writes_a_result_and_exits_1(run_cli):
    run, out = run_cli
    code, _ = run(reply(text("no"), stop_reason="refusal"))
    assert code == 1
    assert read_results(out)[0]["error"]["code"] == "refusal"


@pytest.mark.parametrize(
    "content",
    [
        b"{not json",
        b'{"profile": "main"}',
        b'{"profile": "main", "model": "test-model", "input": "private words", "max_usd": "x"}',
        b'{"profile": "main", "model": "unpriced-model", "input": "private words", "max_usd": 1}',
        b'{"profile": "main", "model": "test-model", "input": "x", "max_usd": 1, "private words": 1}',
        b'{"profile": "main", "model": "test-model", "input": "x", "max_usd": 1, "limits": {"private words": 1}}',
        b'{"profile": "main", "model": "test-model", "input": "x", "max_usd": 1, "output_schema": {"private words": 1}}',
        b"\xff\xfe",
        None,
    ],
)
def test_bad_job_file_stops_before_a_call(run_cli, tmp_path, capsys, content):
    run, out = run_cli
    job = tmp_path / "bad.json"
    if content is not None:
        job.write_bytes(content)
    code, provider = run(reply(text("done")), job=job)
    assert (code, provider.requests) == (2, [])
    assert not out.exists()
    error = capsys.readouterr().err
    assert error.startswith("refused (") and "private words" not in error


def test_missing_key_stops_before_a_call(run_cli):
    run, out = run_cli
    code, provider = run(reply(text("done")), env={})
    assert (code, provider.requests, out.exists()) == (2, [], False)


def test_unwritable_out_directory_stops_before_a_call(run_cli, tmp_path):
    run, _ = run_cli
    blocker = tmp_path / "file"
    blocker.write_text("x")
    code, provider = run(reply(text("done")), out_dir=blocker)
    assert (code, provider.requests) == (2, [])


@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM])
def test_stop_signal_between_requests_writes_a_partial_result(run_cli, number):
    run, out = run_cli
    before = {name: signal.getsignal(name) for name in (signal.SIGINT, signal.SIGTERM)}
    seen = []
    paused = reply(search_result("s1", "https://example.com/a"), stop_reason="pause_turn")

    def stopped():
        os.kill(os.getpid(), number)
        seen.append(signal.getsignal(number))
        return paused()

    code, provider = run(stopped, reply(text("done")))
    [result] = read_results(out)
    assert (code, len(provider.requests)) == (1, 1)
    assert (result["status"], result["error"]["code"]) == ("interrupted", "interrupted")
    assert (result["usage"]["requests"], result["usage"]["input_tokens"], result["cost_usd"]) == (1, 1000, "0.003")
    assert [page["url"] for page in result["searched"]] == ["https://example.com/a"]
    # After the first signal, a second one gets the previous handler.
    assert seen == [before[number]]
    assert {name: signal.getsignal(name) for name in before} == before


def test_module_entry_point_refuses_a_missing_job(tmp_path, config_path):
    command = [
        sys.executable,
        "-m",
        "agent_research.cli",
        "run",
        str(tmp_path / "no.json"),
        "--config",
        str(config_path),
        "--out",
        str(tmp_path),
    ]
    done = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, timeout=60, env={"PATH": os.defpath})
    assert done.returncode == 2
    assert "refused (bad_job)" in done.stderr
