FROM ghcr.io/astral-sh/uv:0.12.3 AS uv
FROM python:3.11.15-slim
COPY --from=uv /uv /uvx /bin/
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
COPY pyproject.toml uv.lock .python-version ./
RUN uv sync --locked --no-dev
COPY server ./server
COPY web ./web
COPY report-templates ./report-templates
COPY skills ./skills
COPY migrations ./migrations
RUN mkdir -p var/reports && useradd --create-home app && chown -R app:app /app
USER app
EXPOSE 8000
CMD ["uv", "run", "--locked", "--no-dev", "uvicorn", "server.api.app:app", "--host", "0.0.0.0", "--port", "8000"]
