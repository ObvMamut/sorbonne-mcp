FROM python:3.12-slim-bookworm

ARG APP_UID=1026
ARG APP_GID=100

COPY --from=ghcr.io/astral-sh/uv:0.10.2 /uv /usr/local/bin/uv

ENV UV_NO_CACHE=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_PYTHON_DOWNLOADS=never

WORKDIR /app

# Dependencies first: this layer is kept until the lockfile changes.
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project

COPY src ./src
RUN uv sync --frozen --no-dev --no-editable

# Everything in /app stays root-owned, so the server cannot rewrite its own code.
# Debian already has gid 100 ("users"); only create the group when the gid is free.
RUN (getent group "${APP_GID}" >/dev/null || groupadd -g "${APP_GID}" app) \
    && useradd -M -u "${APP_UID}" -g "${APP_GID}" -s /usr/sbin/nologin app
USER ${APP_UID}:${APP_GID}

ENV PATH=/app/.venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    SORBONNE_MCP_DIR=/data
EXPOSE 8790
CMD ["sh", "-c", "exec sorbonne-mcp serve --http --host 0.0.0.0 --port 8790 --url \"$SORBONNE_MCP_URL\""]
