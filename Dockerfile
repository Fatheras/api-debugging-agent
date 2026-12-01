# syntax=docker/dockerfile:1

FROM node:24-bookworm-slim AS web-builder
WORKDIR /build/web
RUN npm install -g pnpm@12.23.0
COPY web/package.json web/pnpm-lock.yaml web/pnpm-workspace.yaml ./
RUN pnpm install --frozen-lockfile
COPY web/index.html web/tsconfig.json web/vite.config.ts ./
COPY web/src ./src
RUN pnpm build

FROM python:3.13.18-slim-bookworm AS python-builder
COPY --from=ghcr.io/astral-sh/uv:0.13.8 /uv /usr/local/bin/uv
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=0 \
    UV_PROJECT_ENVIRONMENT=/app/.venv
COPY .python-version pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable

FROM python:3.13.18-slim-bookworm AS runtime
WORKDIR /app
RUN groupadd --gid 10001 app \
    && useradd --uid 10001 --gid app --home-dir /tmp --no-create-home --shell /usr/sbin/nologin app

COPY --from=python-builder --chmod=0755 /app/.venv /app/.venv
COPY --from=web-builder --chmod=0755 /build/web/dist /app/web/dist
COPY --chmod=0755 deploy/postgres /app/deploy/postgres
COPY --chmod=0644 knowledge/manifest.yaml knowledge/embedding-manifest.json /app/knowledge/
COPY --chmod=0755 knowledge/corpus /app/knowledge/corpus
COPY --chmod=0755 .cache/embedding-model /app/.cache/embedding-model

ENV PATH="/app/.venv/bin:${PATH}" \
    HOME="/tmp" \
    TMPDIR="/tmp" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HF_HUB_OFFLINE=1 \
    TRANSFORMERS_OFFLINE=1 \
    WEB_DIST_DIR=/app/web/dist \
    POSTGRES_MIGRATIONS_DIR=/app/deploy/postgres \
    CORPUS_MANIFEST_PATH=/app/knowledge/manifest.yaml \
    EMBEDDING_ARTIFACT_MANIFEST=/app/knowledge/embedding-manifest.json \
    EMBEDDING_MODEL_PATH=/app/.cache/embedding-model

RUN chmod a+rx /app /app/knowledge \
    && /app/.venv/bin/python - <<'PY'
from pathlib import Path
from api_debugger.cached_embedding import cached_artifact, load_cpu_model
from api_debugger.console_api import resolve_web_dist_dir
from api_debugger.corpus_index import resolve_corpus_manifest_path
from api_debugger.corpus_sources import load_corpus
from api_debugger.execution_database import resolve_migrations_dir

root, manifest = cached_artifact(Path("/app/.cache/embedding-model"), Path("/app/knowledge/embedding-manifest.json"))
load_cpu_model(root, manifest)
docs = load_corpus(resolve_corpus_manifest_path())
assert len(docs) == 3, len(docs)
assert (resolve_migrations_dir() / "006-console-requests.sql").is_file()
assert (resolve_web_dist_dir() / "index.html").is_file()
PY

USER 10001:10001
ENTRYPOINT ["/app/.venv/bin/python", "-m", "api_debugger.cli"]
