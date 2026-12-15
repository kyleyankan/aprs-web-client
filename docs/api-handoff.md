# API handoff: building on aprs-web-client

This is a briefing for whoever, or whatever, builds the next tool on top of this station's data: a
dashboard, an e-paper display, a home-automation sensor, a script, another coding agent. It tells
you what the API promises, what the answers look like, and the mistakes that are easy to make.

The full reference, option by option, is [api.md](api.md). Read this page first.

## The short version

- **What it is.** aprs-web-client is an APRS station with a web page. It listens on one or more
  radios (KISS TNCs) and optionally on APRS-IS, and stores what it hears.
- **What you get.** A read-only JSON API under `/api/v1` listing the stations, objects, messages,
  bulletins and raw packets it has heard.
- **Where.** `http://<host>:<port>/api/v1`. The port is 8000 unless the operator changed
  `WEB_PORT`. Ask the operator for the host; it is normally on a private network.
- **Access.** Open by default. If the operator set a key, send it as an `X-API-Key` header.
- **Version.** 1.0. `GET /api/v1` reports it as `api_version`.

Start by asking the API what it is:

```bash
curl http://<host>:8000/api/v1
```

```json
{
  "name": "aprs-web-client",
  "api_version": "1.0",
  "callsign": "N0TEST-1",
  "position": { "lat": 40.0, "lon": -75.0 },
  "generated": "2026-11-26T04:00:27.673712+00:00",
  "connections": [
    { "id": "tnc1", "name": "TNC", "kind": "kiss", "connected": true }
  ],
  "counts": { "stations": 5, "objects": 5, "messages": 3, "bulletins": 3 },
  "endpoints": {
    "stations": "/api/v1/stations",
    "objects": "/api/v1/objects",
    "one station or object": "/api/v1/stations/{name}",
    "messages": "/api/v1/messages",
    "bulletins": "/api/v1/bulletins",
    "packets": "/api/v1/packets"
  }
}
```

`position` is `null` when the operator has not set the station's own location. `connections` gives
the ids you can pass as `via`.

## Rules to build by

1. **Use only `/api/v1`.** The app has other `/api/...` addresses. They belong to its web page, they
   change without notice, and several of them transmit on the air or change the station's settings.
   A tool that only reads has no reason to call them. Never send POST, PUT or DELETE to this app.
2. **You cannot transmit through this API**, by design. There is no v1 address that sends a message,
   an object or a beacon.
3. **Treat it as private data.** It includes the operator's messages. Do not forward it to outside
   services, and do not put the host or a key in anything public.
4. **Poll gently.** Nothing changes faster than the radio channel. Every 30 to 60 seconds is right
   for a display; every 10 seconds is the most that makes sense. Ask only for what changed (see
   "Asking for what is new").
5. **Expect gaps.** Fields are `null` when a station never sent them. A station can have no
   position at all.

## The shape of every list

```json
{
  "generated": "2026-11-26T04:00:27.700138+00:00",
  "count": 1,
  "total": 5,
  "items": [ ... ]
}
```

- `items` is newest first unless you ask for another order.
- `count` is the number of items in this answer; `total` is how many matched before `limit` cut it.
  If `count < total`, raise `limit` (up to 5000) or narrow the question. The packet list has no
  `total`.
- All times are UTC, ISO 8601, ending `+00:00`.

Options every list takes:

| Option | Example | Meaning |
|---|---|---|
| `since` | `since=15m`, `since=2026-11-26T04:00:00Z` | Only what was heard since then |
| `limit` | `limit=50` | Most items to return (default 500; 200 for packets) |
| `via` | `via=tnc1` | Only what that connection heard |

`/api/v1/links` is the exception: it lists pairs of stations that reached each other by radio,
under `links`, and takes `hours` in place of `since`. See [api.md](api.md#links).

## What each answer looks like

### A station: `GET /api/v1/stations`

```json
{
  "name": "SIM3-7",
  "kind": "station",
  "source": "SIM3-7",
  "lat": 39.96,
  "lon": -74.964,
  "symbol_table": "/",
  "symbol_code": "[",
  "course": 90,
  "speed_knots": 3.0,
  "altitude_ft": null,
  "comment": "Walking",
  "status": "",
  "device": "Kenwood TH-D74",
  "heard_on": { "tnc1": "2026-11-26T04:00:24.923759+00:00" },
  "weather": null,
  "telemetry": null,
  "area": null,
  "path": "WIDE1-1,WIDE2-1*",
  "alive": true,
  "local": false,
  "packet_count": 3,
  "first_heard": "2026-11-26T04:00:12.061397+00:00",
  "last_heard": "2026-11-26T04:00:24.923759+00:00",
  "distance_km": 5.4
}
```

- `distance_km` is measured from `near=lat,lon` if you give one, otherwise from the station's own
  position. It is absent when neither exists, or when this entry has no position.
- `speed_knots` is in knots and `altitude_ft` in feet, as APRS sends them.
- `symbol_table` and `symbol_code` are the two APRS symbol characters. The API does not name or
  draw symbols; bring your own table or icons.
- `path` ends its used part with `*`. An empty path means it was heard directly.

A weather station fills `weather`:

```json
{
  "wind_dir": 90.0, "wind_mph": 8.0, "gust_mph": 13.0, "temp_f": 64.0,
  "rain_1h_in": 0.0, "rain_24h_in": 0.0, "rain_midnight_in": 0.0,
  "humidity": 53.0, "pressure_mb": 1012.9,
  "ts": "2026-11-26T04:00:24.977641+00:00"
}
```

Only the readings that station sent are present. Units are US, as on the air: °F, mph, inches,
millibars.

### An object: `GET /api/v1/objects`

The same fields as a station, with `kind` of `object` or `item` and `source` naming the station that
announced it. Killed objects are left out unless you add `include_killed=true`; `alive` tells them
apart.

Some objects carry a shape in `area`:

```json
{
  "format": "area",
  "shape": "box",
  "kind": "polygon",
  "points": [[39.9, -74.85], [39.9, -74.69], [39.81, -74.69], [39.81, -74.85]],
  "color": "#2a78d6",
  "color_name": "blue",
  "style": "solid",
  "filled": true
}
```

- `points` are `[lat, lon]` pairs. Note the order: latitude first. GeoJSON wants longitude first.
- `kind` is `polygon` (closed) or `line` (open). Draw `points` as given.
- `format` says where it came from: `area` (an APRS area object), `multiline` (a weather-server
  polygon) or `storm`. A storm has `kind: "rings"`, a `rings` list (each with `label`, `nm`,
  `color` and its own `points`) and a `storm` block with the wind and pressure figures.

### A message: `GET /api/v1/messages`

```json
{
  "ts": "2026-11-26T04:00:20.146031+00:00",
  "direction": "overheard",
  "from": "SIM2-9",
  "to": "SIM1",
  "text": "Overheard test 2",
  "msgno": "102",
  "status": "received",
  "via": "tnc1"
}
```

`direction` is `in` (addressed to this station), `overheard` (between two others) or `out` (sent by
this station). The default lists `in` and `overheard`; `direction=all` adds `out`.

Filter with `from`, `to` or `call` (either one), where `*` stands for anything (`from=W1AW*`), and
with `q` for words in the text. `GET /api/v1/messages.atom` takes the same options and answers an
Atom feed instead of JSON, for anything that follows feeds.

### A bulletin: `GET /api/v1/bulletins`

```json
{
  "kind": "group",
  "id": "BLN1EVENT",
  "line": "1",
  "group": "EVENT",
  "from": "SIM2-9",
  "text": "Marathon: aid station 3 needs water",
  "first_heard": "2026-11-26T04:00:26.284740+00:00",
  "last_heard": "2026-11-26T04:00:26.284740+00:00",
  "heard_count": 1,
  "own": false,
  "via": "tnc1"
}
```

`kind` is `bulletin` (lines 0 to 9), `announcement` (lines A to Z) or `group`. A sender that repeats
a line replaces its text, so the pair of `from` and `id` identifies one bulletin. `first_heard`
resets when the text changes.

### A packet: `GET /api/v1/packets`

```json
{
  "ts": "2026-11-26T04:00:26.766258+00:00",
  "direction": "rx",
  "source": "SIM1",
  "dest": "APRS",
  "path": "WIDE1-1,WIDE2-1*",
  "info": "T#003,124,136,021,000,000,11000000",
  "type": "telemetry",
  "error": null,
  "via": "tnc1",
  "raw": "SIM1>APRS,WIDE1-1,WIDE2-1*:T#003,124,136,021,000,000,11000000"
}
```

`format=text` returns just the `raw` lines as plain text, one per line, for tools that already parse
APRS.

## Recipes

**The ten nearest stations heard in the last hour**

```bash
curl "http://<host>:8000/api/v1/stations?since=1h&has=position&sort=distance&limit=10"
```

**Everything on a map, as GeoJSON** (two requests: stations and objects)

```bash
curl "http://<host>:8000/api/v1/stations?since=2h&format=geojson"
```

```bash
curl "http://<host>:8000/api/v1/objects?since=2h&format=geojson"
```

GeoJSON answers leave out anything with no position, and have no `count` or `total`.

**Weather stations within 50 km**

```bash
curl "http://<host>:8000/api/v1/stations?has=weather&km=50&sort=distance"
```

**Where one station has been**

```bash
curl "http://<host>:8000/api/v1/stations/SIM2-9?track=6h"
```

**Messages addressed to this station today**

```bash
curl "http://<host>:8000/api/v1/messages?direction=in&since=24h"
```

**Weather-group bulletins**

```bash
curl "http://<host>:8000/api/v1/bulletins?group=WX"
```

**A live monitor line feed**

```bash
curl "http://<host>:8000/api/v1/packets?since=1m&format=text"
```

## Asking for what is new

Keep the `generated` time from each answer and send it back as `since` on the next request:

1. First request: `GET /api/v1/messages?since=1h`. Remember `generated`.
2. Each later request: `GET /api/v1/messages?since=<that generated time>`. Remember the new
   `generated`.

The time can go into the address exactly as it came. Strictly a `+` in an address should be written
`%2B`, and most HTTP libraries do that for you; the API also accepts it unencoded.

For stations and objects, `since` compares against `last_heard`, so you get every entry that was
heard again, with its current values. For bulletins it compares against `last_heard` too. An
object that has been killed drops out of the default object list; to learn about kills, ask with
`include_killed=true` and check `alive`.

There is no push in v1. The web page gets live events over a WebSocket at `/ws`, but that is not
part of the versioned API.

## Things that catch people out

- **Names are not unique across kinds forever.** A name is unique at any moment, but an object can
  reuse a name a station once had. Key on `name`, and read `kind`.
- **The station itself is hidden by default.** Add `include_own=true` to see the operator's own
  station, objects or bulletins. Those have `local: true` (`own: true` for bulletins).
- **`via` and `heard_on` use connection ids**, such as `tnc1` or `is1`, not the names shown on the
  page. `GET /api/v1` maps ids to names.
- **The same packet heard twice counts once.** When two connections hear one packet, the second
  copy is logged as a duplicate and left out of `/packets` unless you add `duplicates=true`.
- **History is uneven.** Packets and tracks are kept 7 days by default. Stations, messages and
  bulletins are kept indefinitely, so use `since` or you will get entries from weeks ago.
- **Internet-sourced data may be in there.** If the operator enabled APRS-IS, some entries were
  never on the local radio channel. Use `via` with a radio connection's id to see RF only.
- **Wrong option values are refused, not ignored.** A 422 answer names the option and the problem.
- **Callsign lookups are not case-sensitive**, but values come back in capitals.

## Access and errors

| Situation | What happens |
|---|---|
| No key configured | Every `/api/v1` request is answered |
| Key configured | Send `X-API-Key: <key>`, or add `?key=<key>`. Otherwise 401. |
| A web page on another site | The browser blocks it unless the operator listed that site in `API_CORS_ORIGINS` |
| Unknown station name | 404 |
| POST, PUT or DELETE | 405 |
| A bad option value | 422, with the reason in `detail` |

Prefer the header for a key. A key in the address ends up in logs and browser history.

## Machine-readable description

`GET /openapi.json` on a running instance describes every address and option in OpenAPI form,
suitable for generating a client. It also lists the page's own `/api/...` addresses; generate from
the `/api/v1` paths only (they carry the tag `v1`).

## Trying it without a radio

The project includes a simulator that produces stations, objects, bulletins, messages, weather and
a storm, so you can develop against realistic data with nothing on the air. See
[development.md](development.md#testing-by-hand-without-transmitting).

## What v1 does not do

- Send anything, or change settings.
- Push updates.
- Name or draw APRS symbols.
- Convert units.
- Decode a raw packet for you beyond what is already in the station and object fields.
- Page through more than 5000 items in one list.

If you need one of these, raise it with the operator; do not reach for the page's own API.
