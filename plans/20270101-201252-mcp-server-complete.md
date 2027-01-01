## Plan Complete: MCP server over the job service

**Plan:** plans/20270101-201252-mcp-server-plan.md
**Branch:** feat/mcp-server

The service now serves `research_start`, `research_status` and `research_cancel` at `/mcp`. The review also found two faults on the task branches, and this change fixes them: a very small `max_usd` could exhaust the memory, and a schema could hold non-finite numbers. No call went to a real provider.

**Phases Completed:** 1 of 1
1. ✅ Phase 1: MCP server

**All Files Created/Modified:**
- `agent_research/`, `tests/`, `docs/`, `.project/`
- `README.md`, `CLAUDE.md`, `config.example.toml`, `pyproject.toml`, `uv.lock`

**Key Functions/Classes Added:**
- `agent_research/mcp_api.py` with the three tools

**Test Coverage:**
- Total tests written: 682 in the whole suite
- Run: `uv run --locked pytest -q -p no:cacheprovider` on macOS: 682 passed, exit 0. `ruff check` and `ruff format --check`: exit 0.
- Left to CI: the job `test` on Linux, with the image build.

Test gate: full (no Test gate declaration)

Revision cycles: 3

Phases sent back: 1

Reflection rows written: 0

**Follow-ups:**

| Title | Type | Risk | Autonomy | Evidence (`path:line`) | Dedupe key | Issue |
|---|---|---|---|---|---|---|
| The repository has no license file | decision | LOW | owner | `README.md:1` | README.md | not filed: low risk |
| Wrong tokens are rate limited only by a proxy on a public host | debt | MEDIUM | guarded | `docs/deploy-public-server.md:1` | docs/deploy-public-server.md | not filed: the public deploy page states this limit |
