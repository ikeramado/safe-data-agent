FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.11.0 /uv /usr/local/bin/uv

WORKDIR /app
COPY pyproject.toml uv.lock README.md LICENSE.md ./
COPY src ./src
RUN uv sync --frozen --no-dev
COPY tests/fixtures/fhvhv_2026-07_sample.parquet tests/fixtures/taxi_zone_lookup.csv tests/fixtures/SOURCES.json ./tests/fixtures/

ENV PATH="/app/.venv/bin:$PATH"
RUN useradd --create-home --uid 10001 sda
USER sda
ENTRYPOINT ["sda"]
