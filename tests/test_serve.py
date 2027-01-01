"""The `token` and `serve` commands, the caller configuration and the deploy files."""

import re
import sqlite3
import tomllib
from decimal import Decimal
from pathlib import Path

import pytest
from api_support import TOKENS, api_config, caller_toml
from conftest import CONFIG_TOML, ENV, public_resolver

from agent_research import cli
from agent_research.auth import find_caller, hash_token
from agent_research.config import Config, load_config
from agent_research.store import Store

ROOT = Path(__file__).parent.parent
SERVED = CONFIG_TOML + caller_toml("alpha")


def parse(text: str) -> Config:
    return Config.model_validate(tomllib.loads(text, parse_float=Decimal))


def test_token_command_prints_a_new_token_and_its_config_line(capsys):
    tokens = []
    for _ in range(2):
        assert cli.main(["token"]) == 0
        match = re.fullmatch(r'token: ([A-Za-z0-9_-]{43})\ntoken_sha256 = "([0-9a-f]+)"\n', capsys.readouterr().out)
        assert match[2] == hash_token(match[1])
        tokens.append(match[1])
    assert tokens[0] != tokens[1]


def test_each_token_finds_its_own_caller_only():
    callers = api_config().callers
    assert {name: find_caller(token, callers) for name, token in TOKENS.items()} == {name: name for name in TOKENS}
    for token in ("", "unknown", hash_token(TOKENS["alpha"]), "n\xf6t-ascii"):
        assert find_caller(token, callers) is None


@pytest.mark.parametrize("field", ["token_sha256", "profiles", "models", "monthly_usd_cap", "max_usd_per_job", "requests_per_minute"])
def test_caller_with_a_missing_field_is_refused(field):
    broken = re.sub(rf"\n{field} = [^\n]*", "", SERVED)
    assert broken != SERVED
    with pytest.raises(ValueError, match=field):
        parse(broken)


@pytest.mark.parametrize(
    "line",
    [
        'token_sha256 = "abc"',
        f'token_sha256 = "{hash_token("x").upper()}"',
        f'token_sha256 = "{hash_token("x")}\\n"',
        "monthly_usd_cap = -1",
        "max_usd_per_job = 0",
        "requests_per_minute = 0",
    ],
)
def test_bad_caller_value_is_refused(line):
    name = line.partition(" ")[0]
    with pytest.raises(ValueError, match=name):
        parse(re.sub(rf"\n{name} = [^\n]*", lambda _: f"\n{line}", SERVED))


def test_two_callers_with_one_token_are_refused():
    with pytest.raises(ValueError, match="same token_sha256"):
        api_config(beta={"token_sha256": hash_token(TOKENS["alpha"])})


@pytest.mark.parametrize("line", ["workers = 0", "retention_days = 0", "retension_days = 1", "data_dir = ''"])
def test_bad_server_setting_is_refused(line):
    with pytest.raises(ValueError, match=line.partition(" ")[0]):
        parse(CONFIG_TOML + f"\n[server]\n{line}\n")


def serve(tmp_path, text: str | None = SERVED, env: dict | None = None) -> int:
    config = tmp_path / "config.toml"
    if text is not None:
        config.write_text(text)
    env = ENV | {"RESEARCH_DATA_DIR": str(tmp_path / "data")} if env is None else env
    return cli.main(["serve", "--config", str(config)], env=env, resolve=public_resolver)


@pytest.fixture
def served(monkeypatch):
    """Record the services that `serve` would run."""
    started = []
    monkeypatch.setattr(cli, "run_server", lambda service, **options: started.append((service, options)))
    yield started
    for service, _ in started:
        service.close()


def test_serve_listens_on_loopback_by_default(tmp_path, served):
    assert serve(tmp_path) == 0
    assert served[0][1] == {"host": "127.0.0.1", "port": 8000}
    assert (tmp_path / "data" / "jobs.db").exists()


def test_data_directory_can_come_from_the_config(tmp_path, served):
    assert serve(tmp_path, SERVED + f"\n[server]\ndata_dir = '{tmp_path / 'from-config'}'\n", env=ENV) == 0
    assert (tmp_path / "from-config" / "jobs.db").exists()


def test_environment_wins_over_the_configured_data_directory(tmp_path, served):
    assert serve(tmp_path, SERVED + f"\n[server]\ndata_dir = '{tmp_path / 'from-config'}'\n") == 0
    assert (tmp_path / "data" / "jobs.db").exists() and not (tmp_path / "from-config").exists()


@pytest.mark.parametrize(
    ("text", "env", "code"),
    [
        (None, None, "bad_config"),
        ("[profiles", None, "bad_config"),
        (SERVED + "\n[server]\nretention_days = 0\n", None, "bad_config"),
        (SERVED + caller_toml("beta", token_sha256=hash_token(TOKENS["alpha"])), None, "bad_config"),
        (SERVED, ENV, "bad_data_dir"),
    ],
)
def test_serve_does_not_start_with_a_bad_config(tmp_path, served, capsys, text, env, code):
    assert serve(tmp_path, text, env) == 2
    assert served == []
    assert capsys.readouterr().err.startswith(f"refused ({code})")


def _garbage_database(data: Path) -> None:
    data.mkdir()
    (data / "jobs.db").write_bytes(b"this is not a database " * 100)


def _database_fails_the_integrity_check(data: Path) -> None:
    """The file opens and reads, but a row breaks a rule of its table."""
    Store(data).close()
    db = sqlite3.connect(data / "jobs.db", isolation_level=None)
    db.execute("CREATE TABLE probe (x)")
    db.execute("INSERT INTO probe VALUES (NULL)")
    db.execute("PRAGMA writable_schema=ON")
    db.execute("UPDATE sqlite_master SET sql = 'CREATE TABLE probe (x NOT NULL)' WHERE name = 'probe'")
    db.close()
    db = sqlite3.connect(data / "jobs.db")
    assert db.execute("SELECT count(*) FROM jobs").fetchone() == (0,)
    db.close()


def _database_is_a_directory(data: Path) -> None:
    (data / "jobs.db").mkdir(parents=True)


def _data_directory_is_a_file(data: Path) -> None:
    data.write_text("x")


@pytest.mark.parametrize(
    "damage", [_garbage_database, _database_fails_the_integrity_check, _database_is_a_directory, _data_directory_is_a_file]
)
def test_serve_does_not_start_with_an_unusable_database(tmp_path, served, capsys, damage):
    damage(tmp_path / "data")
    assert serve(tmp_path) == 2
    assert served == []
    assert capsys.readouterr().err.startswith("refused (bad_data_dir)")


def test_serve_does_not_start_while_another_process_uses_the_data(tmp_path, served):
    assert serve(tmp_path) == 0
    assert serve(tmp_path) == 2
    assert len(served) == 1


def test_example_caller_block_is_valid():
    """The example file holds the caller block in comments, because a real hash does not belong in it."""
    text = (ROOT / "config.example.toml").read_text()
    block = text[text.index("# [callers.example]") :].split("\n\n")[0]
    uncommented = "\n".join(line.removeprefix("# ") for line in block.splitlines())
    uncommented = uncommented.replace("PASTE_THE_HASH_FROM_THE_TOKEN_COMMAND", hash_token("invented"))
    example = load_config(ROOT / "config.example.toml")
    assert example.callers == {}
    assert list(parse(text + "\n" + uncommented).callers) == ["example"]
    assert example.server.workers == 2 and example.server.retention_days == 30


def _keys(path: Path) -> list[str]:
    return [line.split(":")[0].strip() for line in path.read_text().splitlines() if ":" in line and not line.lstrip().startswith("#")]


def test_compose_file_publishes_no_port():
    keys = _keys(ROOT / "compose.yaml")
    assert "services" in keys
    assert {"ports", "network_mode"}.isdisjoint(keys)


def test_port_override_publishes_on_loopback_only():
    lines = [line.strip() for line in (ROOT / "compose.port.yaml").read_text().splitlines()]
    published = [line for line in lines if line.startswith("- ")]
    assert published == ['- "127.0.0.1:${RESEARCH_PORT:-8000}:8000"']
