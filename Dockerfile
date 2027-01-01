FROM python:3.13-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.11.0 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev

FROM python:3.13-slim
RUN useradd --system --uid 10001 --no-create-home research && install -d -o research -m 700 /data
WORKDIR /app
COPY --from=build /app/.venv /app/.venv
COPY agent_research ./agent_research
ENV PATH=/app/.venv/bin:$PATH PYTHONDONTWRITEBYTECODE=1 RESEARCH_DATA_DIR=/data
USER research
VOLUME /data
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=4)"]
# The exec form makes Python process 1, so it gets SIGTERM.
ENTRYPOINT ["python", "-m", "agent_research.cli"]
CMD ["serve", "--config", "/etc/agent-research/config.toml", "--host", "0.0.0.0", "--port", "8000"]
