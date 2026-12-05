FROM python:3.12-slim AS builder
ARG TARGETARCH
RUN set -eux; \
    case "$TARGETARCH" in \
        amd64) arch=x86_64; digest=7035608168e106375b36d0c818d537a889c51a8625fe7f8f7cad5e62b947c368 ;; \
        arm64) arch=aarch64; digest=83b13ab184a45b7d9a3b0e4b10eaebd50ad41e66cb16dcce8e60aa7be13ae399 ;; \
        *) echo "Unsupported architecture: $TARGETARCH" >&2; exit 1 ;; \
    esac; \
    python -c 'import sys, urllib.request; urllib.request.urlretrieve(sys.argv[1], "/tmp/uv.tar.gz")' "https://github.com/astral-sh/uv/releases/download/0.11.19/uv-${arch}-unknown-linux-gnu.tar.gz"; \
    printf '%s  %s\n' "$digest" /tmp/uv.tar.gz | sha256sum --check --strict -; \
    tar -xzf /tmp/uv.tar.gz -C /usr/local/bin --strip-components=1 "uv-${arch}-unknown-linux-gnu/uv"; \
    rm /tmp/uv.tar.gz
ENV UV_PYTHON_DOWNLOADS=never

WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
COPY src/ ./src/
RUN uv sync --locked --no-dev

FROM python:3.12-slim
WORKDIR /app
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates git \
    && rm -rf /var/lib/apt/lists/*
COPY --from=builder /app/.venv ./.venv
COPY --from=builder /app/src ./src

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1

EXPOSE 8000
CMD ["uvicorn", "repo_research.api:app", "--host", "0.0.0.0", "--port", "8000"]
