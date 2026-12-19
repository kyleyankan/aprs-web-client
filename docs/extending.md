# Extending the app

This guide is for anyone changing aprs-web-client itself: adding a page, a setting, an API route, a
table or an alert. It explains how the pieces fit, gives a recipe for each common change, and lists
the traps that are easy to fall into.

**To add a feature without touching the app, write a plugin.** Plugins live in their own folder,
survive updates, and use a supported API. See [Writing a plugin](plugins.md#writing-a-plugin).
Change the app when the feature needs a new page, a new route, a new table or a change to how
packets are handled.

Setup, the simulators and the code layout are in [Development](development.md).

## The safety rules

The app transmits on amateur radio under the operator's callsign.

- **Never point a development copy at a TNC that is on the air.** Use `scripts/fake_tnc.py`, or the
  stub TNC in the tests. Every start with a beacon set up transmits a beacon, and the dev image
  restarts on every saved `.py` file.
- **Every transmission goes through `AprsStation.transmit()`.** It checks the transmit switch and the
  callsign first. Never call a client's `send_packet` yourself.
- **Run one uvicorn worker.** The process owns the TNC connections; a second worker would open them
  again and transmit everything twice.
- **A throwaway copy inherits `.env`.** Compose loads `.env` into both containers, and a fresh
  database takes its TNC and callsign from it. Override `MYCALL`, `TNC_HOST`, `TNC_PORT` and
  `PLUGINS`, or keep `.env` out of the container (see [Trying a whole copy](#trying-a-whole-copy)).

## How it fits together

```
KISS TNC ─┐                                  ┌─> PostgreSQL (one commit per packet)
          ├─> AprsStation.handle_packet() ───┤
APRS-IS ──┘     parse, store, alert          └─> EventHub.broadcast(event, data)
                                                      ├─> plugins (PluginManager.publish)
                                                      └─> browsers over /ws ─> app.js
Browser ─> /api/... (routes.py) ─> AprsStation methods ─> transmit() ─> every connection allowed to send
Other programs ─> /api/v1/... (v1.py, read-only)        Prometheus ─> /metrics
```

**One process.** `create_app()` in `app/main.py` builds everything at start-up, in this order:
the `AprsStation`, the tile manager, the plugin manager (added to the event hub's listeners), then
`station.load()`, `plugins.start()` and `station.connect()`. Plugins therefore start before the first
connection opens. On SQLite (tests, quick runs) the tables come from `Base.metadata.create_all`; on
PostgreSQL they come only from Alembic, which runs at every container start.

**The engine is `app/services/station.py`.** It keeps one client per enabled connection
(`tnc.py` for KISS, `aprsis.py` for APRS-IS). Each received frame goes to `handle_packet()`, which
parses it, takes a lock (one packet at a time), opens **one** database session, stores the packet and
everything it carries (`_apply()`: stations, positions, weather, telemetry, messages, bulletins,
alerts), commits once, and only then broadcasts the events it collected and sends any acks or
replies. The TNC reader waits for `handle_packet()`, so anything slow in it delays the next packet.

**The scheduler** runs `tick()` every 2 seconds, under a lock: beacon, status, message retries,
objects and bulletins (only while transmitting is set up and not paused), then the hourly prune, the
5-minute health check and a slice of the heard log.

**Two kinds of settings.**

| | Where | Read as | Changed by |
| --- | --- | --- | --- |
| Environment | `Settings` in `app/core/config.py`, from `.env` | `station.settings.x` | editing `.env`, then `docker compose up -d` |
| Station settings | `StationConfig` in `app/services/station_config.py`, stored as `cfg.<field>` rows in `app_settings` | `station.cfg.x` | the Settings page (`PUT /api/config`), applied live |

`.env` only seeds the station settings of a new database. After the first save on the Settings page,
the stored values win.

**Events.** `EventHub.broadcast(event, data)` (`app/services/hub.py`) first calls the in-process
listeners (the plugins) synchronously, then sends `{"type": event, "data": data}` to every browser.
The events are `status`, `station`, `message`, `bulletin`, `bulletin_deleted`, `object`,
`object_deleted`, `packet`, `alert`, `config`, `tile_job` and `tile_prefetch`.

**Three APIs.**

| Address | Module | Promise |
| --- | --- | --- |
| `/api/...` | `app/api/routes.py` | The page's own API. No key, no promise: it changes with the page. Some routes transmit. |
| `/api/v1/...` | `app/api/v1.py` | Read-only, for other programs. Addresses and field names stay as they are; only additions. Optional `API_KEY`. See [API](api.md). |
| `/metrics` | `app/api/metrics.py` | Prometheus text. See [Metrics](metrics.md). |

**The front end** is `app/static/index.html` (all markup up front: header, tabs, one
`<section class="view" id="view-NAME">` per page), `app/static/js/app.js` (one module, run top to
bottom, ending in `init()`), `map.js` (a hand-written canvas map, `MapView`), `symbols.js` (APRS
symbols drawn as emoji) and `app/static/css/app.css`. There is no build step and nothing is loaded
from other sites. On each WebSocket connect the page reloads everything (`loadAll()`); after that,
one `switch` in `connectWs()` handles live events.

**Plugins** are classes under `app/plugins/` (built in) or `plugins/` (the operator's own). They
should use the app only through `from app.plugins import ...` (API 2.0); `ctx.station` still hands
over the whole station for older plugins, unsupported and marked on the Plugins page. See
[Writing a plugin](plugins.md#writing-a-plugin).

## Where things are

| To change | Look in |
| --- | --- |
| How a packet is understood | `app/services/aprs.py` (`parse`, never raises), `devices.py` |
| What happens when a packet arrives | `AprsStation.handle_packet`, `_apply`, `_on_message`, `_check_alerts` |
| Beacons, retries, objects, bulletins | `AprsStation.tick` and its `_tick_*` methods |
| Health warnings ("quiet", "not repeated") | `AprsStation._check_health` |
| What is deleted and when | `AprsStation._prune`, `app/services/heard.py` `prune` |
| Tables | `app/models/aprs.py`, migrations in `alembic/versions/` |
| Request and response shapes | `app/api/schemas.py` |
| Stats page numbers | `app/services/stats.py` (all counting in SQL) |
| Heard log | `app/services/heard.py` |
| What plugins can call | `app/plugins/base.py`, `_queries.py`, `_store.py`, `_helpers.py`, `_types.py` |
| Settings page | `#cfg-form` in `index.html`, `cfgFields` in `app.js` |
| Stations page | the `// stations page` section of `app.js` (`stpSelect`, `renderStp*`, `stMap`); `GET /api/stations/{name}/overview` and `/messages` in `routes.py`. Its facts and charts share `stationRows()` and `stationChartsHtml()` with the map's station panel |
| Callsign links | `callLink(name)` (a name known to be a station), `callOrText(value)` (an addressee that may be a group or service), `pathLinks(path)`, `textCallLinks(prose)`, near the top of `app.js`; one capture-phase click handler (`openStationPage`) opens them |

## Recipes

Every recipe ends the same way: run the checks (see [Checking your work](#checking-your-work)).

### Add a station setting (Settings page)

1. Add a field with a default and limits to `StationConfig` in `app/services/station_config.py`. Use
   `bool`, `int`, `str` (or a `Literal` of strings) or `float | None`: `merged()` converts only those
   types back from the stored text. For any other type, add a branch to `merged()`.
2. Use it as `self.cfg.<field>` in the station. Never keep a copy: `update_config()` replaces `cfg`
   whole. If a change must act at once, compare old and new in `update_config()`, as it does for the
   beacon fields.
3. No migration is needed; it is stored as a `cfg.<field>` row.
4. In `index.html`, add the control inside `#cfg-form` with a `<p class="hint">` that explains it.
   Copy the "Away message" control.
5. In `app.js`, add `field: ["#cfg-field", conv]` to `cfgFields`: `null` for a checkbox, `Number` for
   a number, `(v) => (v === "" ? null : Number(v))` for an optional number (`float | None`),
   `(v) => v.trim()` for text. Save, Discard, the dirty check and the `config` event then
   work with no further changes. Don't start the name with `beacon_l` (those are formatted as
   coordinates).
6. A distance is stored in km and shown in miles: copy how `alert_range_km` uses `readKm`, `fillKm`
   and the `u-dist` label.
7. Plugins already receive every station setting in the `config` event (only connection passcodes
   are removed), but the docs tell them not to rely on it. To make it a supported read, add it to the
   plugin API (see [Change the plugin API](#change-the-plugin-api)). If the new setting is secret,
   strip it in `_without_passcodes()` in `app/plugins/manager.py`.

Tests: extend `test_round_trip_through_storage_rows` and `test_validation` in
`tests/services/test_station_config.py`, and add a bad value to the list in
`test_config_get_put_validates_and_persists` (`tests/api/test_integration.py`).

### Add an environment setting

1. Add a typed field with a default and a comment to `Settings` in `app/core/config.py`. The variable
   is the field name in capitals.
2. Read it as `self.settings.x` in the station or `station.settings.x` in a route.
3. Document it in `.env.example` and in the table in `docs/configuration.md`.
4. Compose passes all of `.env` to the app, so `docker-compose.yml` needs no change. The app reads it
   at start, and the container gets it when it is created: run `docker compose up -d` to pick up a
   change (`docker compose restart` keeps the old values).

Tests: pass the value explicitly to `Settings(...)`. `Settings` still reads `.env` and the process
environment for anything you leave out, so pass every field your test depends on.

### Add a route to the page's API

1. Put it in the matching section of `app/api/routes.py` (the router already has the `/api` prefix).
   A new router module must be included in `create_app()` before the static mount at `/`, or the
   static files hide it. FastAPI tries routes in the order they are declared: a fixed path such as
   `/stations/satellites` must come above `/stations/{name}`, or that route takes it and answers 404.
   The station routes take `{name:path}` because object and item names may contain `/`, so the
   plain `/stations/{name:path}` is added last (`router.add_api_route` after the telemetry route);
   put a new `/stations/{name:path}/...` route above it.
2. Take dependencies through the aliases `SessionDep`, `StationDep`, `TilesDep`, `PluginsDep`. Bound
   every query option: `Annotated[int, Query(ge=1, le=500)]`.
3. Reads can query the session directly and return a `schemas.*Out` model via `response_model`.
4. Anything that writes, transmits or must reach the browsers and plugins belongs in an
   `AprsStation` method: it opens its own session, commits, then broadcasts. The route calls it and
   maps errors with `_tx_error` (`TxDisabled` → 403, anything else it is given, such as `AprsError`
   or `ValueError`, → 422). Copy `send_message` and `cancel_message`. If the method transmits at once
   rather than queuing, also catch `TncNotConnected` and answer 503, as the beacon route does.
5. Raise `HTTPException(404, "Plain words")`: the page shows `detail` as the error text.
6. Call it from the page with `await api("/api/thing", { method: "POST", body: {...} })`.

Tests: an async test taking the `env` fixture from `tests/api/test_integration.py`; copy
`test_stats_endpoint`.

### Add to the read-only API (`/api/v1`)

1. Only add. Never rename, remove or retype a path, option or field; that would need an
   `/api/v2`.
2. Keep it GET-only, with no writes and no transmitting. Routes on the v1 router get the API key and
   CORS handling automatically.
3. Reuse the option types `Since`, `Via` and `Limit`, filter connections in SQL with `_heard_on()`,
   and return lists with `_page(items, total=...)`.
4. Times are `.isoformat()` with `+00:00`; internal row ids are never exposed.
5. A field added to `schemas.StationOut` also appears in `/api/stations`, the `station` event, the
   plugin API's station dict and `/api/v1/stations`. For plugins that is an API addition: bump
   `API_VERSION` (minor) and list it in "Plugin API changes" in `docs/plugins.md` (no test reminds
   you). A new time field comes out of `/api/v1/stations` ending in `Z`: add its name to the tuple
   in `_station_out()` in `app/api/v1.py`, which rewrites times to `+00:00`.
6. List a new endpoint in the module docstring, the index's `endpoints`, `docs/api.md` and
   `docs/api-handoff.md`.
7. Never return `station.config_state()` or `cfg.model_dump()` (they hold the APRS-IS passcodes),
   or `Settings` (it holds `API_KEY` and, in `DATABASE_URL`, the database password).

Tests: extend `test_v1_api_lists_what_was_heard`; assert the `+00:00` form, that `id` is absent, 422
for a bad option and 405 for POST.

### Add a table or column

1. Change `app/models/aprs.py` and export new classes from `app/models/__init__.py`. Use
   `UTCDateTime` (from `app.core.db`) for every time and give every string a length.
2. Write a **new** revision in `alembic/versions/`, named `<revision>_<slug>.py`, with
   `down_revision` set to the current head (`alembic heads`). Copy `b8f3d16c4e07_plugin_data.py` for a
   table or `a6d2f08b47c1_heard_relay_distance.py` for a column. Write times as
   `sa.DateTime(timezone=True)`. A `NOT NULL` column on an existing table needs a `server_default`.
   Never edit a revision that has been applied anywhere.
3. Update `tests/test_migrations.py`: it pins the head. Give the plugin-data tests their own
   constant (`PLUGIN_DATA = "b8f3d16c4e07"`) in place of `HEAD`, set `HEAD` to your revision and
   `BEFORE` to its `down_revision`, rename the chain test, and add tests for yours the same way
   (SQLite upgrade and inspect, PostgreSQL SQL compared with the model, downgrade).
4. If the table grows with traffic, delete old rows in `_prune()`, deleting child rows explicitly
   (SQLite does not enforce `ON DELETE CASCADE`).
5. Try it on a real PostgreSQL: `alembic upgrade head`, `alembic downgrade -1`, `alembic upgrade head`
   (see [Trying a whole copy](#trying-a-whole-copy)).

The rest of the suite builds its tables with `create_all` and never runs a migration, so a missing or
wrong revision passes every other test and fails only when the container starts on PostgreSQL.

### Add a job that runs on a timer

1. Write `async def _tick_foo(self, now: datetime) -> None` on `AprsStation`. Open its own session,
   collect events, commit, then broadcast (copy `_tick_bulletins`).
2. Decide how often it runs with a time kept in `__init__` (copy `_last_health` and
   `HEALTH_CHECK_S`).
3. Call it from `tick()`. If it transmits, put it inside the `if self.tx_configured and not
   self.tx_paused:` block, send only through `self.transmit()`, and catch `TncNotConnected` and
   `TxDisabled` to try again later.
4. Wrap other work in `try`/`except` with `log.exception`, like `_track_heard`: an exception skips the
   rest of that tick, including the prune and the health check.
5. Run CPU-heavy work in `await asyncio.to_thread(...)` (as `heard.py` does). Never call `tick()`,
   `beacon_now()`, `update_config()`, `set_quiet()` or `send_message()` from inside a tick job: they
   all take the tick lock, which is not re-entrant, and the scheduler would stop for good. To queue a
   message from a job, add the `Message` row in the job's own session as `send_message` does; the
   next tick sends it.

Tests: call the method directly on the `env` fixture's station after seeding rows
(`async with station.sm() as s: s.add_all(...); await s.commit()`); copy the `_check_health` tests.

### Push a new event to the browser

1. After the session commits, `await self.hub.broadcast("my_event", payload)`. The payload must be a
   JSON-ready dict; use `dump(schemas.XOut, row)` for a row. Inside `handle_packet`'s `_apply` chain,
   append to `events` instead; they are sent after the commit.
2. Add `case "my_event": onMyEvent(data); break;` to the switch in `connectWs()` in `app.js`.
   Unknown types are ignored silently, so a typo fails without an error.
3. Add the matching initial fetch to `loadAll()`: events sent while a page was disconnected are lost.
4. Plugins receive every dict event too. List it in the events table in `docs/plugins.md`, bump
   `API_VERSION` (minor) and add a line to "Plugin API changes" there.
5. Keep events small: `broadcast()` waits up to 5 seconds for each browser.

Tests: collect events with
`station.hub.listeners.append(lambda kind, data: seen.append((kind, data)))`.

### Add an alert kind

1. For an alert raised by a packet with a position (position, object or item), add
   `(kind, text, cooldown_seconds)` to `found` in `_check_alerts()`; `_apply()` calls it only for
   those. For another packet type, add an `Alert` row and an `("alert", ...)` event in that type's
   branch of `_apply()`. Elsewhere, call `await self.raise_alert(kind, station, text)` from outside
   any open session; it has no cooldown, so keep your own. A plugin calls `ctx.alert(...)`.
2. Keep the kind to 12 characters of `[a-z0-9_-]`: it is stored in 12 characters and used as a CSS
   class.
3. Add an emoji for it to `ALERT_ICON` in `app.js` (unknown kinds, including those of the
   operator's own plugins, show a bell). If it is about a connection rather than a station, add it to
   `HEALTH_ALERTS` so a click opens Stats; any other kind opens its `station` on the Stations page
   (`openStationPage`), so pass a real station or object name.
4. A distance in the text is in km: convert it in `alertText()`, as range alerts are.
5. If the app raises it (not a plugin), add it to `APP_ALERTS` in `app/plugins/telegram.py`;
   otherwise the Telegram bridge treats it as a plugin's alert and posts it under the default
   `TELEGRAM_ALERTS=plugins`. List it with the app's own kinds in the `TELEGRAM_ALERTS` setting in
   `docs/plugins.md`.

Tests: copy `test_alerts_watch_range_emergency`.

### Add a page

1. In `index.html`, add the tab **inside `#tabs-more`**:
   `<button class="tab" data-view="NAME" role="tab"><span class="ico">EMOJI</span>Label</button>`.
   The phone bar holds exactly four primary tabs and More; on a desktop the tabs in `#tabs-more`
   show inline and spill into More from the right when the row is full. Keep the label to letters,
   digits and spaces.
2. Add `<section class="view" id="view-NAME"><div class="page"><div class="card">…</div></div></section>`
   inside `<main>`. Copy `view-plugins` (one card) or `view-offline` (columns).
3. In `showView()`, add the page's load hook. For a page that refreshes, declare its timer next to
   `pluginsTimer`, then clear and start it like the Plugins page does.
4. Write `loadName()` in its own `// ----- name` section: fetch with `api()`, render with a template,
   and pass every server string through `esc()`. Show a callsign or object name with
   `callLink(name)` (it escapes for you), so it opens on the Stations page like everywhere else.
5. Follow the Sources filter (every page does): filter rows with `viaMatch(row.via)` or
   `viaMatch(station.heard_on)`, or pass `sourcesParam()` to a route that takes `via`, and re-render
   the page from `setSources()`.
6. Reuse `.page`, `.cols`, `.card`, `.form`, `.pill`, `.hint`, `.empty`. New colors must be CSS
   variables defined in both the light and the dark block of `app.css`.
7. Tabs and badges must be in `index.html` at load: click handlers and the header fitting are set up
   once.

### Add a map layer or option

1. Add a toggle inside `#map-opts` in `index.html`. It appears in the phone Layers pop-out by itself.
2. In `map.js`, add state in the constructor, a setter that calls `this.redraw()`, and a `_drawFoo(t)`
   method modeled on `_drawLinks`; call it in `_draw()` at the right depth.
3. In `app.js`, copy the Links block: restore the toggle from `localStorage`, save it on change, and
   fetch only while the map is shown. Follow the Sources filter with `sourcesParam()` if it should.
4. Remember the choice per browser in `localStorage`; don't add it to `StationConfig`.
5. The Stations page draws its track on a second `MapView` (`stMap`, made with
   `wheelNeedsKey: true` so the wheel scrolls the page and Ctrl or ⌘ zooms). It copies the main
   map's basemap and dark setting in `loadStpTrack`; copy a new display option there too if it
   applies.

### Change the plugin API

The API is a promise to plugin authors. `tests/plugins/test_api_contract.py` pins it and
`tests/plugins/test_docs.py` checks `docs/plugins.md` against it.

1. Add calls to `PluginContext` in `app/plugins/base.py` (queries go in `_queries.py`, records in
   `_types.py`, pure helpers in `_helpers.py`), and export new names in `app/plugins/__init__.py`.
2. Return the dataclasses from `_types.py` or plain values, never ORM rows or app objects.
3. Update, together: the snapshot in `test_api_contract.py`, `API_VERSION` (minor for an addition,
   major for a removal or change), the tables and the "Plugin API changes" list in `docs/plugins.md`.
   The contract test pins exports, calls and records, not the keys of events or of the station dict:
   new keys there are additions too, and no test reminds you.
4. Built-in plugins may import only `app.plugins`; the contract test enforces it.

## Writing safe code here

- **Escape everything from the air.** Callsigns, comments, statuses, message text, telemetry names
  and paths come from strangers. In the page, wrap them in `esc()` inside every `innerHTML` template.
  Text that goes into a `data-tip` attribute is read back by the browser and set as HTML, so it needs
  `esc()` twice: once for the HTML inside the tooltip and once for the attribute. `toast()`,
  `notify()` and `askConfirm()` use plain text and are safe.
- **Show callsigns with `callLink()`, not a new click handler.** One capture-phase listener opens
  every `[data-call-link]` on the Stations page and stops the click there, so a row or card around
  it never sees that click. For an addressee or path entry that may be an alias, group or service,
  use `callOrText()` or `pathLinks()`; for server-written prose such as a packet's `how`, use
  `textCallLinks()`. Pass raw values: they escape for you.
- **Slice strings to their column length** (`name[:16]`, `text[:255]`) and clean packet text with
  `aprs.clean_text`. SQLite accepts too-long strings and NUL bytes; PostgreSQL rejects them, so the
  tests won't catch it.
- **Use the aware UTC time from `app.core.db.utcnow()`** and `UTCDateTime` columns. Comparing a naive
  time with a column value raises `TypeError`. Use `time.monotonic()` for cooldowns.
- **Reassign JSON columns, don't change them in place** (`st.weather = {**st.weather, ...}`), or the
  change is not saved.
- **Don't block the event loop.** `ruff`'s `ASYNC` rules catch the obvious cases; move CPU work to
  `asyncio.to_thread`.
- **Don't widen what leaves the process.** `GET /api/config` and the `config` event carry APRS-IS
  passcodes on purpose (the Settings page edits them); `Settings` holds `API_KEY` and the database
  password. Never put them in `/api/v1`, `/metrics`, logs or plugin data.
- **Tighten a setting's limits with care.** If one stored `cfg.*` value fails validation, `merged()`
  falls back to the `.env` values for **every** station setting, which can reset a station's callsign
  and connections at its next start.
- **No CDN, no build.** No web fonts, no scripts or styles from other sites, no npm packages. A new
  module is a plain file in `app/static/js/` imported with a relative path.
- **Never use the browser's `confirm()`;** use `await askConfirm(...)`.
- **Mind top-level order in `app.js`.** It runs top to bottom; a function called at load that uses a
  `let` declared further down throws and stops the rest of the page. Put start-up calls in `init()`.
- **Units:** the server, the API and `/metrics` are metric. The page converts distances to miles by
  default (`fmtDist`, `fillKm`, `readKm`); plugin text uses `format_distance()`.
- **Spelling:** American ("center", "color") in code, docs and the page.

## Checking your work

Without starting the stack (the tests use SQLite and a stub TNC):

```bash
docker compose run --rm --no-deps -T web sh -c 'ruff check . && ruff format --check . && mypy app/ && pytest -q'
```

This needs `docker-compose.override.yml` (a copy of `docker-compose.dev.yml`); the production image
has no tests or tools. When several runs share the folder at once, keep their caches apart:
`ruff check --no-cache .`, `mypy --cache-dir=/tmp/mypy app/`, `pytest -p no:cacheprovider`.

One file or test: `docker compose run --rm --no-deps web pytest tests/api/test_integration.py -k stats -q`.

`plugins/` is git-ignored, so `ruff check .` skips the operator's plugins. Check one by its file name:
`docker compose run --rm --no-deps -T web sh -c 'ruff check plugins/NAME.py && ruff format --check plugins/NAME.py && mypy plugins/NAME.py'`.

For the page there are no JavaScript tests. On the host (the image has no Node), `node --check` each
changed file in `app/static/js/` (it does not follow imports); a whole copy (below) shows the
result. Look at it on a desktop, below 1150 px wide, and at phone width
(375 px), in light and dark.

**Test helpers** (there is no `conftest.py`; import them):

| Helper | From | What it does |
| --- | --- | --- |
| `env` fixture | `tests/api/test_integration.py` | The whole app on SQLite with a stub TNC; yields `(client, stub, station)` |
| `TncStub` | same | `send(source, info)`, `send_path(...)` to inject packets; `next_tx()` returns what the app transmitted |
| `eventually(check)` | same | Polls an async check for up to 5 s; use it instead of `sleep` |
| `no_tx(stub, wait)` | same | Asserts nothing was transmitted |
| `IsStub` | same | A minimal APRS-IS server |
| `start` fixture, `Run` | `tests/plugins/test_station_watch.py` | Runs the app with chosen plugins and settings: `async with start("digest", DIGEST_AT="08:00") as r:`; a second call restarts on the same database |
| `FakeTelegram` | `scripts/fake_telegram.py` | A local Telegram Bot API; tests swap it in through `TelegramPlugin.transport` |

To reuse a fixture in another module, assign it at module level (`start = station_watch.start`).
The `start` fixture loads built-in plugins only and connects one radio. To test a plugin of your own,
build it in `app/plugins/` with tests in `tests/plugins/` (the operator's `plugins/` folder is not in
git). For two radios, start a second `TncStub` and add it to `tncs` with `PUT /api/config`.

### Trying a whole copy

For anything tests can't show (the page, a migration on PostgreSQL, a plugin over hours), run a
throwaway copy with PostgreSQL and the simulators, on its own network and port, with `.env` kept
out:

```bash
docker build --target dev -t aprs-web-dev .
docker network create aprs-test
docker run -d --rm --name aprs-test-db --network aprs-test -e POSTGRES_PASSWORD=test -e POSTGRES_DB=app_db postgres:16-alpine
docker run -d --rm --name aprs-test-tnc --network aprs-test aprs-web-dev python scripts/fake_tnc.py --port 8011 --mycall N0TEST-1
docker run -d --rm --name aprs-test-is --network aprs-test aprs-web-dev python scripts/fake_aprsis.py --port 14580
docker run -d --rm --name aprs-test-tg --network aprs-test -p 127.0.0.1:8081:8081 aprs-web-dev python scripts/fake_telegram.py --port 8081
```

Wait until `docker exec aprs-test-db pg_isready -h localhost -U postgres -d app_db` answers (over
TCP, which passes only once the real server is up), then start the app on port 8010. Its command runs
every migration on the fresh database first:

```bash
docker run -d --rm --name aprs-test-web --network aprs-test -p 127.0.0.1:8010:8000 -e DATABASE_URL=postgresql+asyncpg://postgres:test@aprs-test-db:5432/app_db -e MYCALL=N0TEST-1 -e TNC_HOST=aprs-test-tnc -e TNC_PORT=8011 -e TILES_DIR=/tmp/tiles -e TILE_AUTOCACHE=false -e PLUGINS=telegram -e TELEGRAM_API_URL=http://aprs-test-tg:8081 -e TELEGRAM_BOT_TOKEN=123456:TEST-ONLY -e TELEGRAM_CHAT_ID=-1001 aprs-web-dev
```

- The image holds the code as it was when built. To run the code in your folder with hot reload,
  add `-v "$PWD":/app` **and** mount an empty file over `/app/.env`
  (`-v /path/outside/repo/empty.env:/app/.env:ro`); otherwise the mount brings the real `.env` back.
- To try a plugin, put it in `plugins/`, rebuild the image or mount the folder as above, and set
  `-e PLUGINS=<its name>`. For a second radio, start another simulator
  (`docker run -d --rm --name aprs-test-tnc2 --network aprs-test aprs-web-dev python scripts/fake_tnc.py --port 8012 --mycall N0TEST-1`)
  and add it as a KISS connection on the Settings page.
- APRS-IS has no environment variable: add it on the Settings page (host `aprs-test-is`, port 14580,
  passcode `-1` for receive only).
- Talk to the Telegram bridge with `curl -X POST localhost:8081/_say -H 'content-type: application/json' -d '{"chat_id": -1001, "text": "/status"}'`
  and read its answers with `curl localhost:8081/_sent`.
- Open `http://localhost:8010`. Never load a live database dump into it: its stored connections would
  point it at the real TNC.
- Remove it all afterwards:

```bash
docker rm -f aprs-test-web aprs-test-tnc aprs-test-is aprs-test-tg aprs-test-db
```

```bash
docker network rm aprs-test
```

Keep the `aprs-web-dev` image to start the next copy faster, or remove it with
`docker image rm aprs-web-dev`.

## Before you call it done

- `ruff`, `ruff format`, `mypy` and `pytest` pass in the container; `node --check` passes for any
  changed script.
- New settings are in `.env.example` and `docs/configuration.md`. A new page gets a section in
  `docs/user-guide.md` (which describes every page); add a how-to to `docs/using.md` only if it
  changes an everyday task.
- A model change has a new migration and `tests/test_migrations.py` covers it.
- No real callsigns, locations, hostnames or keys in code, tests or docs: use `N0TEST`, `W1AW` and
  made-up places.
