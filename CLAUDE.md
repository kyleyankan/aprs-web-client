# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview
- **What it is:** aprs-web-client, a self-hosted APRS client (KISS TNCs over TCP plus optional APRS-IS) with a browser UI. User documentation is in `README.md` and `docs/`.
- **Stack:** Python 3.12+, FastAPI, SQLAlchemy 2 (async), PostgreSQL, Docker Compose. Front end is plain ES modules in `app/static/` with no build step and no CDN.
- **Architecture:** Two containers (`web`, `db`) managed via `docker-compose.yml`. For local dev, copy `docker-compose.dev.yml` to `docker-compose.override.yml` (git-ignored) to get the dev image with hot reload.

## Common Commands
All application commands should be executed inside the running container unless specified otherwise.

### Container Lifecycle
- **Start stack (detached):** `docker compose up -d`
- **Rebuild & start:** `docker compose up -d --build`
- **Stop stack:** `docker compose down`
- **View web logs:** `docker compose logs -f web`

### Testing & Quality
- **Run full test suite:** `docker compose exec web pytest`
- **Run specific test file:** `docker compose exec web pytest tests/test_example.py`
- **Lint & format (Ruff):** `docker compose exec web ruff check . && docker compose exec web ruff format --check .`
- **Type check (Mypy):** `docker compose exec web mypy app/`

### Database & Migrations
- **Apply migrations:** `docker compose exec web alembic upgrade head` (also runs automatically when the container starts)
- **Create migration:** `docker compose exec web alembic revision --autogenerate -m "description"`
- **DB Shell:** `docker compose exec db psql -U postgres -d app_db`

## Code Structure
- `app/` — Main application source code
  - `api/` — Route handlers and request/response schemas
  - `core/` — Configuration, security, and database session setup
  - `models/` — ORM database models
  - `services/` — Business logic isolated from HTTP layer
  - `plugins/` — Plugin framework and the built-in plugins (see `docs/plugins.md`)
- `tests/` — Pytest suite (mirrors `app/` structure)
- `Dockerfile` — Multi-stage build for dev and production
- `docker-compose.yml` — Service definitions (`web`, `db`)
- `docker-compose.basemap.yml` — Optional renderer for the "Simple" street map (see `docs/offline-maps.md`)
- `plugins/` — The operator's own plugins, loaded at startup (git-ignored except its README)
- `scripts/` — Simulated TNC, APRS-IS server and Telegram for testing without a radio, and `build_basemap.sh` for the Simple map's data
- `deploy/` — Server install and update scripts, and the Grafana dashboard for `/metrics`
- `docs/` — User documentation

## Coding Standards & Rules
- **Environment:** Never install packages directly on the host machine. Update `pyproject.toml` / `requirements.txt` and rebuild the container (`docker compose up -d --build web`).
- **Async/Sync:** Use `async def` for I/O-bound endpoints; keep CPU-bound or blocking calls out of the main event loop.
- **Type Hints:** All new functions and methods must include full Python type annotations.
- **Database:** Never modify existing applied migration files; always generate a new revision.
- **Secrets:** Never hardcode credentials or commit `.env` files. Reference variables via Pydantic `BaseSettings` or `os.environ` and document new keys in `.env.example`.

## Workflow for Changes
1. Make code changes locally (bind-mounted into `/app` inside the `web` container).
2. Verify hot-reload or restart the service if config/dependencies changed.
3. Run `ruff` and `pytest` inside the container before considering a task complete.

## Safety
- The app transmits on amateur radio. Never test against a TNC that is on the air: run a separate instance against `scripts/fake_tnc.py` (see `docs/development.md`).
- Run a single uvicorn worker; the process owns the TNC connections.
