# syntax=docker/dockerfile:1
# ChronosGraph remote MCP pilot (Issue #386). Build from the repository root:
#   docker build -f docker/remote/Dockerfile --build-arg MODEL_REVISION=<sha> -t chronos-remote .
# Provenance contract: full source commit + pinned base digest + uv.lock + MODEL_REVISION.

FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS builder
ARG UV_VERSION=0.12.19
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
RUN pip install --no-cache-dir "uv==${UV_VERSION}"
WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
COPY src ./src
RUN uv sync --frozen --no-dev --extra remote --no-editable

FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS model
ARG MODEL_REVISION
RUN test -n "$MODEL_REVISION" || (echo "MODEL_REVISION build argument is required" >&2; exit 1)
COPY --from=builder /app/.venv /app/.venv
COPY docker/remote/download_model.py /tmp/download_model.py
RUN /app/.venv/bin/python /tmp/download_model.py "$MODEL_REVISION" /opt/models/ruri-v3-310m

FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
ARG MODEL_REVISION
RUN test -n "$MODEL_REVISION" || (echo "MODEL_REVISION build argument is required" >&2; exit 1)
RUN groupadd --gid 10001 chronos \
    && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin chronos \
    && mkdir -p /data /run/chronos/credentials \
    && chown 10001:10001 /data
COPY --from=builder /app/.venv /app/.venv
COPY --from=model /opt/models/ruri-v3-310m /opt/models/ruri-v3-310m
# REMOTE_CREDENTIALS_FILE is the path of a hash-only registry, not a secret value.
#trivy:ignore:DS-0031
ENV PATH=/app/.venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/tmp \
    XDG_CACHE_HOME=/tmp/.cache \
    HF_HUB_OFFLINE=1 \
    TRANSFORMERS_OFFLINE=1 \
    REMOTE_ENABLED=true \
    REMOTE_HOST=0.0.0.0 \
    REMOTE_PORT=8765 \
    STORAGE_BACKEND=sqlite \
    CACHE_BACKEND=inmemory \
    EMBEDDING_PROVIDER=local-model \
    LOCAL_MODEL_NAME=/opt/models/ruri-v3-310m \
    EMBEDDING_DIMENSION=768 \
    REMOTE_MODEL_REVISION=${MODEL_REVISION} \
    SQLITE_DB_PATH=/data/memories.db \
    REMOTE_CREDENTIALS_FILE=/run/chronos/credentials/registry.json
USER 10001:10001
# LifecycleManager writes its relative lock file (.lifecycle.lock) in the working directory.
WORKDIR /data
VOLUME ["/data"]
EXPOSE 8765
HEALTHCHECK --interval=30s --timeout=5s --start-period=120s --retries=3 \
    CMD ["python", "-c", "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8765/readyz', timeout=4).status == 200 else 1)"]
ENTRYPOINT ["context-store-remote"]
