FROM ghcr.io/astral-sh/uv:0.9.18 AS uv
FROM python:3.13-slim
COPY --from=uv /uv /usr/local/bin/uv
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project --no-cache
COPY archive/ archive/
RUN chmod -R a+rX /app/archive
USER 65532:65532
ENV PYTHONDONTWRITEBYTECODE=1
RUN /app/.venv/bin/python -c "import archive, pathlib; pathlib.Path(archive.__file__).with_name('schema.sql').read_bytes()"
CMD ["/app/.venv/bin/uvicorn","archive.api:app","--host","0.0.0.0","--port","8080","--no-access-log"]
