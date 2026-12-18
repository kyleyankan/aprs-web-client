# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview
- **What it is:** aprs-web-client, a self-hosted APRS client (KISS TNCs over TCP plus optional APRS-IS) with a browser UI. User documentation is in `README.md` and `docs/`.
- **Stack:** Python 3.12+, FastAPI, SQLAlchemy 2 (async), PostgreSQL, Docker Compose. Front end is plain ES modules in `app/static/` with no build step and no CDN.
- **Architecture:** Two containers (`web`, `db`) managed via `docker-compose.yml`. For local dev, copy `docker-compose.dev.yml` to `docker-compose.override.yml` (git-ignored) to get the dev image with hot reload.
- **Read before changing code:** `docs/extending.md` (how the app fits together, recipes for pages, settings, routes, tables, events and alerts, and the traps). For a feature that can be a plugin, write a plugin instead: `docs/plugins.md`, section "Writing a plugin". If `handoff/aprs-web-client-handoff.md` exists (git-ignored, private), read it too: it describes the live station and its rules.

## Common Commands
All application commands should be executed inside the container unless specified otherwise.

**If `.env` points at a TNC that is on the air (as on the owner's laptop), never `up` the stack or `exec` into it**: `web` connects to whatever TNC `.env` names and sends a beacon if one is set up. Use the `docker compose run --rm --no-deps -T web ...` checks below, or a throwaway copy ("Trying a whole copy" in `docs/extending.md`).

### Container Lifecycle
- **Start stack (detached):** `docker compose up -d`
- **Rebuild & start:** `docker compose up -d --build`
- **Stop stack:** `docker compose down`
- **View web logs:** `docker compose logs -f web`

### Testing & Quality
- **All checks without starting the stack:** `docker compose run --rm --no-deps -T web sh -c 'ruff check . && ruff format --check . && mypy app/ && pytest -q'` (tests use SQLite and a stub TNC; needs the dev override)
- **Run full test suite:** `docker compose exec web pytest`
- **Run specific test file:** `docker compose run --rm --no-deps -T web pytest tests/plugins/test_store.py -q`
- **Lint & format (Ruff):** `docker compose exec web ruff check . && docker compose exec web ruff format --check .`
- **Type check (Mypy):** `docker compose exec web mypy app/`
- **Page scripts (on the host; the image has no Node):** `node --check` each changed file in `app/static/js/` (no JavaScript tests; check the page in a throwaway copy, see `docs/extending.md`)
- **The operator's plugins:** `plugins/` is git-ignored, so `ruff check .` skips it; check a plugin by file name (`ruff check plugins/NAME.py`, `mypy plugins/NAME.py`)
- **Shared runs:** when several runs use the folder at once, use `ruff check --no-cache .`, `ruff format --no-cache --check .`, `mypy --cache-dir=/tmp/mypy app/`, `pytest -p no:cacheprovider`

### Database & Migrations
- **Apply migrations:** `docker compose exec web alembic upgrade head` (also runs automatically when the container starts)
- **Create migration:** `docker compose exec web alembic revision --autogenerate -m "description"`
- **DB Shell:** `docker compose exec db psql -U postgres -d app_db`

## Code Structure
- `app/` — Main application source code
  - `api/` — `routes.py` (the page's own `/api/...`, no promise), `v1.py` (read-only `/api/v1`, additions only), `metrics.py`, `schemas.py`
  - `core/` — Settings from `.env` (`config.py`) and database setup (`db.py`: `UTCDateTime`, `utcnow`)
  - `models/` — ORM database models
  - `services/` — `station.py` is the engine (receive, store, transmit, scheduler, alerts, health); `station_config.py` is the Settings page's model; `aprs.py` parses and encodes
  - `plugins/` — Plugin API 2.0 (`base.py`, `_queries.py`, `_store.py`, `_helpers.py`, `_types.py`), the manager, and the six built-in plugins (see `docs/plugins.md`)
  - `static/` — `index.html`, `js/app.js` (the whole page), `js/map.js` (canvas map), `js/symbols.js`, `css/app.css`
- `tests/` — Pytest suite (mirrors `app/` structure)
- `Dockerfile` — Multi-stage build for dev and production
- `docker-compose.yml` — Service definitions (`web`, `db`)
- `docker-compose.basemap.yml` — Optional renderer for the "Simple" street map (see `docs/offline-maps.md`)
- `plugins/` — The operator's own plugins, loaded at startup (git-ignored except its README)
- `scripts/` — Simulated TNC, APRS-IS server and Telegram for testing without a radio, and `build_basemap.sh` for the Simple map's data
- `deploy/` — Server install and update scripts, and the Grafana dashboard for `/metrics`
- `docs/` — User documentation

## Coding Standards & Rules
- **Environment:** Never install packages directly on the host machine. Add a minor-pinned line to `requirements.txt` (runtime) or `requirements-dev.txt` (tests and tools) and rebuild the container (`docker compose up -d --build web`).
- **Async/Sync:** Use `async def` for I/O-bound endpoints; keep CPU-bound or blocking calls out of the main event loop.
- **Type Hints:** All new functions and methods must include full Python type annotations.
- **Database:** Never modify existing applied migration files; always generate a new revision.
- **Secrets:** Never hardcode credentials or commit `.env` files. Reference variables via Pydantic `BaseSettings` or `os.environ` and document new keys in `.env.example`.
- **Migrations:** a model change needs a new revision whose `down_revision` is the current head, and an update to `tests/test_migrations.py` (it pins the head). Tests build tables with `create_all`, so nothing else catches a missing migration.
- **Plugin API:** built-in plugins import only `app.plugins`. Changing the API means updating `tests/plugins/test_api_contract.py`, `API_VERSION` and `docs/plugins.md` together; `tests/plugins/test_docs.py` checks the docs against the code.
- **`/api/v1`:** only additions; never rename or remove a path or field. Never expose `config_state()` or `cfg.model_dump()` (APRS-IS passcodes) or `Settings` (`API_KEY`, and the database password in `DATABASE_URL`).
- **Front end:** no build step, no CDN, no web fonts. Wrap every string from the air in `esc()` in `innerHTML` templates (twice inside `data-tip`). Never use `confirm()`; use `askConfirm()`. New pages go inside `#tabs-more`.
- **Data rules:** slice strings to their column length (PostgreSQL rejects too-long strings; SQLite doesn't). Use `utcnow()` and `UTCDateTime`. Reassign JSON columns instead of changing them in place.
- **Units and words:** server, API and `/metrics` stay metric; the page, alerts and Telegram show miles. American spelling. No real callsigns, locations or hosts in code, tests or docs (use `N0TEST`, `W1AW`).

## Workflow for Changes
1. Make code changes locally (bind-mounted into `/app` inside the `web` container).
2. Verify hot-reload or restart the service if config/dependencies changed.
3. Run `ruff` and `pytest` inside the container before considering a task complete.

## Safety
- The app transmits on amateur radio. Never test against a TNC that is on the air: run a separate instance against `scripts/fake_tnc.py` (see "Trying a whole copy" in `docs/extending.md`).
- Run a single uvicorn worker; the process owns the TNC connections.
- Every transmission goes through `AprsStation.transmit()`, which checks the transmit switch and callsign. Never call a client's `send_packet` directly.
- The dev image restarts on every saved `.py` file, and every start sends a beacon if one is set up. A throwaway copy inherits `.env` (compose `env_file`, and a fresh database seeds its TNC and callsign from it): override `MYCALL`, `TNC_HOST`, `TNC_PORT`, `PLUGINS`, or keep `.env` out (see "Trying a whole copy" in `docs/extending.md`).
- Commit, push or deploy only when asked. Commits go on `main`.
