FROM ghcr.io/astral-sh/uv:0.13.13@sha256:b22461f453ec935bce4a4c3f81f6a0b108868936a28d19ba268187a561bb27af AS uv
FROM python:3.15.2-slim-bookworm@sha256:498829c717b1e59fc42f0e7865eafe4e04ca0f70a3769d4ae70ba218df54507c
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 UV_PYTHON_DOWNLOADS=never UV_NO_SYNC=1
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN --mount=from=uv,source=/uv,target=/usr/local/bin/uv uv sync --locked --no-dev --no-install-project --no-cache
HEALTHCHECK --interval=30s --timeout=8s --start-period=15s --retries=3 CMD ["/app/.venv/bin/python", "-c", "import urllib.request as u; u.urlopen('http://127.0.0.1:9000/healthz', timeout=5).read()"]
COPY --chmod=0444 src/app.py src/profiles.py src/scribe_provider.py ./
USER 1000:1000
CMD ["/app/.venv/bin/uvicorn", "app:app", "--host","0.0.0.0","--port","9000","--no-access-log"]
