# Development

## Setting up

The default compose file runs the production image. For development, copy the dev override into
place; it runs the dev image with your source folder mounted and hot reload on:

```bash
cp docker-compose.dev.yml docker-compose.override.yml
```

```bash
docker compose up -d --build
```

`docker-compose.override.yml` is ignored by git, so it stays local to you.

Do not install Python packages on your own machine. Add them to `requirements.txt` (or
`requirements-dev.txt`) and rebuild:

```bash
docker compose up -d --build web
```

## Checks

Run these before calling a change done:

```bash
docker compose exec web ruff check .
```

```bash
docker compose exec web ruff format --check .
```

```bash
docker compose exec web mypy app/
```

```bash
docker compose exec web pytest
```

The tests use SQLite and a stub TNC, so they need neither the database container nor a radio. You
can run them without starting the stack:

```bash
docker compose run --rm --no-deps web pytest
```

## Testing by hand without transmitting

Never test against a TNC that is on the air. Run a second copy against the simulator instead:

```bash
python3 scripts/fake_tnc.py --port 8011 --mycall N0TEST-1
```

`scripts/fake_tnc.py` produces fixed, mobile and Mic-E stations, objects, an item, bulletins of each
kind, weather, telemetry, area and multiline objects and a storm, and it acknowledges messages.
`scripts/fake_aprsis.py` does the same for an APRS-IS connection. Both use only the standard library.
`scripts/fake_telegram.py` stands in for Telegram when trying the [Telegram bridge](plugins.md#telegram-bridge).

## Database changes

Models are in `app/models/`. After changing one, generate a migration:

```bash
docker compose exec web alembic revision --autogenerate -m "describe the change"
```

Never edit a migration that has already been applied anywhere; add a new one. Migrations run
automatically when the container starts.

## Layout

| Path | What it is |
| --- | --- |
| `app/services/kiss.py`, `ax25.py` | KISS framing and AX.25 UI frames (standard library only) |
| `app/services/aprs.py` | APRS parsing and encoding: positions (plain, compressed, Mic-E), objects, items, messages, bulletins, status, weather, telemetry, queries, PHG, area, multiline and storm data |
| `app/services/devices.py` | Identifies the sending radio or software from the tocall or Mic-E code |
| `app/services/tnc.py`, `aprsis.py` | The KISS-over-TCP and APRS-IS connections. Each reconnects, and each notices a link that died without a word: TCP keepalive on KISS, a 90-second read limit on APRS-IS |
| `app/services/station.py` | The engine: stores what is heard, acks, retries, beacons, alerts, and pushes events to the browser |
| `app/services/station_config.py` | The settings model behind the Settings page |
| `app/services/packet_info.py`, `stats.py` | The packet inspector and the Stats page |
| `app/services/tiles.py`, `tilecache.py` | Serving, saving and bulk-downloading map tiles |
| `app/services/metrics.py` | The counts and the text behind `/metrics` for Prometheus |
| `app/api/` | The page's own API (`/api/…`), the read-only API for other programs (`/api/v1/…`, in `v1.py`), the metrics page (`/metrics`, in `metrics.py`), tile server (`/tiles/…`) and WebSocket (`/ws`) |
| `app/models/` | Database models |
| `app/static/` | The front end: plain ES modules, no build step, no CDN. The map is a hand-written canvas renderer. |
| `alembic/versions/` | Database migrations |
| `deploy/` | Install and update scripts for a server |
| `tests/` | The test suite |

The API is described at `/docs` on a running instance.

## Things to keep in mind

To change the app itself (a page, a setting, a route, a table, an alert), read [Extending the app](extending.md): how the pieces fit, a recipe for each, and the traps.


- Run a single worker. The process owns the connections to the TNCs; two workers would both transmit.
- The front end must work offline: no fonts, scripts or styles from other sites.
- All new Python code is fully type-annotated; `mypy` runs in strict mode.
- Never commit `.env`. New settings go in `app/core/config.py` and are documented in `.env.example`.
