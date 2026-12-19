FROM ghcr.io/astral-sh/uv:0.10.11 AS uv
FROM python:3.13-slim

COPY --from=uv /uv /usr/local/bin/uv
ENV UV_PYTHON_DOWNLOADS=never PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /service
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev && chown -R 65532:65532 /service
COPY server.py ./

USER 65532:65532
EXPOSE 8000
CMD ["/service/.venv/bin/uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log", "--no-proxy-headers"]
