FROM python:3.13-slim AS base
WORKDIR /srv
ENV PYTHONUNBUFFERED=1 PATH="/srv/.venv/bin:$PATH"

COPY --from=ghcr.io/astral-sh/uv:0.14.0 /uv /usr/local/bin/uv
# Dependencies change rarely, so they get their own cached layer.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-cache

RUN useradd --system --no-create-home app
USER app

FROM base AS fake-directory
COPY fake_directory/ fake_directory/
CMD ["uvicorn", "fake_directory.main:app", "--host", "0.0.0.0", "--port", "9000"]

# Last, so that it is the default target.
FROM base AS app
COPY alembic.ini ./
COPY migrations/ migrations/
COPY app/ app/
CMD ["python", "-m", "app.main"]
