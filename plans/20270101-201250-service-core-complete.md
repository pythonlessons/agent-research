## Plan Complete: Research service core and command line

**Plan:** plans/20270101-201250-service-core-plan.md
**Branch:** feat/service-core

The repository now runs one Claude web research job from a job file. It tracks the searched URLs, counts the usage and stops at a run cap. No call went to a real provider.

**Phases Completed:** 1 of 1
1. ✅ Phase 1: Core and command line

**All Files Created/Modified:**
- `agent_research/`, `tests/`, `pyproject.toml`, `uv.lock`, `config.example.toml`, `env.example`
- `README.md`, `CLAUDE.md`, `.project/`, `.gitignore`, `.github/workflows/ci.yml`

**Key Functions/Classes Added:**
- `prepare_job`, `run_job`, the command `python -m agent_research.cli run`

**Test Coverage:**
- Total tests written: 195
- Run: `uv run --locked pytest -q -p no:cacheprovider` on macOS: 195 passed, exit 0. `ruff check` and `ruff format --check`: exit 0.
- Left to CI: the job `test` on Linux.

Test gate: full (no Test gate declaration)

Revision cycles: 2

Phases sent back: 1

Reflection rows written: 0

**Follow-ups:**

none
