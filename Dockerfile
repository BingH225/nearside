FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:0.12.10 /uv /bin/uv
# 数据仓库和时区支持
ARG DEBIAN_MIRROR=
RUN if [ -n "$DEBIAN_MIRROR" ]; then \
        sed -i "s|http://deb.debian.org|$DEBIAN_MIRROR|g" /etc/apt/sources.list.d/debian.sources; \
    fi \
    && apt-get update && apt-get install -y --no-install-recommends git tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /opt/nearside
ENV UV_PYTHON_DOWNLOADS=never \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1
COPY pyproject.toml uv.lock ./
ARG PYPI_MIRROR=
RUN export UV_HTTP_TIMEOUT=120 UV_COMPILE_BYTECODE=1; \
    if [ -z "$PYPI_MIRROR" ]; then \
        uv sync --locked --no-dev --no-cache; \
    else \
        uv export --locked --offline --no-dev --no-emit-project --no-cache > /tmp/pa-requirements.txt \
        && uv venv .venv \
        && uv pip sync --python .venv/bin/python --default-index "$PYPI_MIRROR" \
            --require-hashes --no-cache /tmp/pa-requirements.txt \
        && rm /tmp/pa-requirements.txt; \
    fi
COPY app ./app
COPY web ./web
COPY config.example.yaml ./
COPY examples/cards/wangshu.json examples/cards/twin.json ./examples/cards/

ENV PA_DATA_DIR=/data PA_CLONE_DATA_DIR=/clone-data
ENTRYPOINT ["/opt/nearside/.venv/bin/python", "-m", "app"]
CMD ["serve", "--host", "0.0.0.0"]
