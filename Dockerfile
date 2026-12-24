FROM ghcr.io/astral-sh/uv:0.11-python3.13-trixie-slim
WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --locked --no-dev --no-install-project
COPY src src
COPY scenarios scenarios
RUN uv sync --locked --no-dev
RUN useradd --create-home caretaker
USER caretaker
ENTRYPOINT ["/app/.venv/bin/caretaker"]
