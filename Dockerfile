FROM python:3.12-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# --- development: test/lint tooling; source is bind-mounted by the override file
FROM base AS dev
COPY requirements-dev.txt .
RUN pip install --no-cache-dir -r requirements-dev.txt
COPY . .
CMD ["sh", "-c", "alembic upgrade head && uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload"]

# --- production
FROM base AS prod
COPY alembic.ini .
COPY alembic ./alembic
COPY app ./app
COPY scripts ./scripts
RUN useradd --system --uid 1000 aprs && chown -R aprs /app
USER aprs
# One worker only: the process owns the single TCP connection to the TNC.
CMD ["sh", "-c", "alembic upgrade head && uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1"]
