"""Run the real `serve` command with a scripted provider: `python serve_scripted.py <port> <config> <control dir>`.

The first word of the job input selects the script, and each provider request adds that word to `<control dir>/requests`.
A `block` job gets one paused reply. Its second request waits for the file `<control dir>/release`.
"""

import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

import httpx2  # noqa: E402
from conftest import ENV, public_resolver  # noqa: E402
from fake_provider import reply, text  # noqa: E402

from agent_research import cli  # noqa: E402


class Scripted(httpx2.BaseTransport):
    def __init__(self, control: Path):
        self.control = control

    def handle_request(self, request: httpx2.Request) -> httpx2.Response:
        messages = json.loads(request.read())["messages"]
        word = messages[0]["content"][0]["text"].split()[0]
        with (self.control / "requests").open("a") as log:
            log.write(f"{word}\n")
        if word == "block" and len(messages) == 1:
            return reply(text("step"), stop_reason="pause_turn")()
        deadline = time.monotonic() + 20
        while word == "block" and not (self.control / "release").exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        return reply(text("private-answer"))()


if __name__ == "__main__":
    port, config, control = sys.argv[1:]
    argv = ["serve", "--config", config, "--port", port]
    env = ENV | {"RESEARCH_DATA_DIR": os.path.join(control, "data")}
    sys.exit(cli.main(argv, env=env, resolve=public_resolver, transport=Scripted(Path(control))))
