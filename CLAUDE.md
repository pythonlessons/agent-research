# agent-research

A service that runs Claude web research jobs. It has a job API and a command for one job. A later phase adds MCP.

## Public repository rules

This repository is public. Put none of these into a file, a commit message or a pull request:

- A secret, a key or a token.
- A private host name or address, or a domain name or domain data of a user.
- Result text of a live run.
- The name of a private repository or of a caller application.
- A local path of a developer machine.

Use neutral examples such as `https://gateway.example.com/api`. Tests use invented data only.

## Git

- **Merge policy:** `manual`
- **Integration branch:** `develop`. Open pull requests into it.
- **Release branch:** `main`. Only the owner promotes `develop` to `main`.

## Commands

```bash
uv sync --locked
uv run pytest -q
uv run ruff check .
uv run ruff format --check .
```

## Code

- Python 3.13. Source files target 500 lines, hard limit 800.
- Money is `Decimal`.
- No comment unless the reason is not obvious.

Read `.project/architecture.md` and `.project/constraints.md` before a change.
