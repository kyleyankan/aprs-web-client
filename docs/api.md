# API

The app has a read-only API for other programs: dashboards, displays, scripts, home automation.
It lists everything the station has heard. Nothing in it changes anything or transmits.

If you are building a tool on it, start with the [API handoff](api-handoff.md): what the answers
look like, recipes, and the mistakes that are easy to make. This page is the reference.

It lives under `/api/v1`. Those addresses and field names are meant to stay as they are. The other
`/api/...` addresses are what the web page itself uses; they change with the page, and some of them
transmit, so don't build on them.

Every answer is JSON unless noted. A running instance also has an interactive version of this page
at `/docs`; that page loads its viewer from the internet, so it needs a connection.

## Quick start

```bash
curl http://localhost:8000/api/v1
```

```bash
curl "http://localhost:8000/api/v1/stations?since=1h&km=25&sort=distance"
```

Use your server's address in place of `localhost:8000`.

## What it answers

| Address | Gives |
|---|---|
| `GET /api/v1` | Your callsign, connections, counts and the list of addresses |
| `GET /api/v1/stations` | Stations heard |
| `GET /api/v1/objects` | Objects and items heard |
| `GET /api/v1/stations/{name}` | One station, object or item |
| `GET /api/v1/messages` | Messages heard |
| `GET /api/v1/messages.atom` | The same messages as a feed, for a feed reader |
| `GET /api/v1/bulletins` | Bulletins, announcements and group bulletins heard |
| `GET /api/v1/links` | Which stations reached each other by radio, and how well |
| `GET /api/v1/packets` | The raw packets |
| `GET /api/v1/heard/heatmap.png` | Where a radio hears from, as a picture |

## Lists

Every list answers in the same shape, newest first:

```json
{
  "generated": "2026-11-25T18:04:11.482913+00:00",
  "count": 2,
  "total": 14,
  "items": [ ... ]
}
```

`count` is how many items are in this answer and `total` how many matched before `limit` cut the
list. Times are UTC in ISO 8601 form.

These options work on every list:

| Option | Meaning |
|---|---|
| `since` | Only what was heard since then. An age (`30m`, `6h`, `2d`, `90s`) or an ISO time (`2026-11-25T14:00:00Z`). |
| `limit` | Most items to return, 1 to 5000. The default is 500, or 200 for packets. |
| `via` | Only what was heard on these connections: their ids, separated by commas (`tnc1,is1`). `/api/v1` lists the ids. |

## Stations and objects

`/api/v1/stations` lists stations. `/api/v1/objects` lists objects and items, and leaves out killed
ones unless you ask for them. Both take:

| Option | Meaning |
|---|---|
| `near` | Measure distance from this `lat,lon`. Without it, distance is from your station's own position. |
| `km` | Only those within this many kilometres |
| `bbox` | Only those inside `west,south,east,north` |
| `q` | Name contains this text |
| `sort` | `recent` (the default), `name` or `distance` |
| `format` | `json` (the default) or `geojson` |
| `include_own` | `true` to include your own station, or the objects you send |

Stations only: `has=position`, `has=weather` or `has=telemetry`.

Objects only: `source` (only from this sending station), `kind=object` or `kind=item`, and
`include_killed=true`.

Each item:

| Field | Meaning |
|---|---|
| `name` | Callsign, or the object's name |
| `kind` | `station`, `object` or `item` |
| `source` | Who sent it. For a station this is itself; for an object, the station that announced it. |
| `lat`, `lon` | Position in decimal degrees, or `null` if none was heard |
| `distance_km` | Distance from `near`, or from your station. Left out when there is nothing to measure from. |
| `symbol_table`, `symbol_code` | The APRS symbol |
| `course`, `speed_knots`, `altitude_ft` | Motion, when reported |
| `comment`, `status` | The comment text and the last status report |
| `device` | The radio or software, when it can be told |
| `weather`, `telemetry` | The latest report, or `null` |
| `area` | A shape the object carries (area, weather polygon or storm radii), or `null` |
| `path` | The path its last packet came by |
| `heard_on` | Each connection that heard it, and when |
| `alive` | `false` once an object has been killed |
| `local` | `true` for your own station and objects |
| `packet_count`, `first_heard`, `last_heard` | How often and when |

With `format=geojson` the answer is a GeoJSON FeatureCollection of points, with the same fields as
each feature's properties. Stations with no position are left out.

```bash
curl "http://localhost:8000/api/v1/objects?since=2h&format=geojson"
```

### One station

`/api/v1/stations/{name}` gives the same fields for one station, object or item. The name is not
case-sensitive. Add `track=6h` to also get where it has been:

```json
"track": [ { "ts": "2026-11-25T17:41:02+00:00", "lat": 40.0021, "lon": -75.0103 } ]
```

A name that has not been heard answers 404.

## Messages

`/api/v1/messages` lists messages, newest first.

| Option | Meaning |
|---|---|
| `direction` | `heard` (the default: to you, and overheard between others), `in`, `overheard`, `out` (sent by you) or `all` |
| `call` | Sent by or addressed to this callsign |
| `from` | Sent by this callsign |
| `to` | Addressed to this callsign |
| `q` | Text contains this. Capitals do not matter. |

A callsign is matched whole, so `from=W1AW` leaves out `W1AW-9`. Put a `*` where anything may
stand: `from=W1AW*` takes every SSID of W1AW, `from=*-9` every station ending in -9, `to=K3*`
everything addressed to a K3 callsign. Options add up: each one narrows the list further.

```bash
curl "http://localhost:8000/api/v1/messages?to=ANSRVR&since=24h"
curl "http://localhost:8000/api/v1/messages?from=W1AW*&q=net"
```

Each item has `ts`, `direction` (`in`, `overheard` or `out`), `from`, `to`, `text`, `msgno`,
`status` and `via`.

### As a feed

`/api/v1/messages.atom` gives the same messages as an Atom feed, newest first. Paste the address
into a feed reader, or into anything else that follows feeds, and new messages turn up there as
they are heard.

It takes every option above, plus `since`, `via` and `limit`, so one address is one filtered feed:

| Address | Feed |
|---|---|
| `/api/v1/messages.atom` | Everything heard: to you, and overheard between others |
| `/api/v1/messages.atom?direction=in` | Only messages addressed to you |
| `/api/v1/messages.atom?to=ANSRVR` | What stations nearby send to the ANSRVR groups |
| `/api/v1/messages.atom?q=skywarn` | Anything that mentions Skywarn |
| `/api/v1/messages.atom?from=W1AW*&via=tnc1` | From W1AW, heard on your radio |

Each entry is titled `FROM → TO: text`, has the sender as its author, the time it was heard, and
`in`, `overheard` or `out` as its category. The feed's subtitle spells out the filter. `limit` is
100 unless you set it.

An entry keeps the same id from one request to the next and under every filter, so a reader shows
each message once. Messages leave the feed when the app forgets them: overheard messages are kept
for `OVERHEARD_RETENTION_DAYS`, 14 days unless you change it.

If you have set `API_KEY`, give the reader the address with `?key=your-key` on it. The feed leaves
the key out of the address it reports as its own.

## Bulletins

`/api/v1/bulletins` lists what has been heard, most recently heard first.

| Option | Meaning |
|---|---|
| `kind` | `bulletin` (BLN0–9), `announcement` (BLNA–Z) or `group` |
| `group` | Only this bulletin group, such as `WX` |
| `source` | Only from this station |
| `include_own` | `true` to include bulletins you send |

Each item has `kind`, `id` (such as `BLN2WX`), `line`, `group`, `from`, `text`, `first_heard`,
`last_heard`, `heard_count`, `own` and `via`. A station that sends the same line again replaces its
text, so each line appears once.

## Links

`/api/v1/links` lists the pairs of stations that have reached each other by radio, worked out from
the paths of the packets heard. It takes `hours` (how far back to look, 0.25 to 168, default 24) and
`via`. It does not take `since` or `limit`, and its list is called `links`:

```json
{
  "window_hours": 24,
  "generated": "2026-11-26T22:56:02.114+00:00",
  "count": 261,
  "unplaced": 57,
  "by_health": { "strong": 65, "fair": 88, "weak": 108 },
  "links": [ ... ]
}
```

Each link:

| Field | Meaning |
|---|---|
| `a`, `b` | The two stations, in alphabetical order |
| `a_to_b`, `b_to_a` | Packets that went each way (`a_to_b`: `b` heard `a`) |
| `packets`, `both_ways` | The total, and whether it was heard in both directions |
| `first_heard`, `last_heard` | When the link first and last carried a packet in the window |
| `health` | `strong` (6 or more packets, one recently), `fair` (2 or more) or `weak` |
| `mine` | `true` when your own station is one end |
| `a_lat`, `a_lon`, `b_lat`, `b_lon`, `km` | Positions and distance, present only when both stations have a known position |

`unplaced` counts the links missing a position. A digipeater that leaves only an alias in the path
cannot be identified, so links through it are not listed.

## Packets

`/api/v1/packets` lists the raw packets, newest first.

| Option | Meaning |
|---|---|
| `source` | Only from this callsign |
| `type` | Only this type: `position`, `object`, `item`, `message`, `bulletin`, `weather`, `telemetry`, `status` and so on |
| `direction` | `rx` (heard, the default), `tx` (sent by you) or `all` |
| `duplicates` | `true` to include the copies heard on a second connection |
| `format` | `json` (the default) or `text` |

Each item has `ts`, `direction`, `source`, `dest`, `path`, `info`, `type`, `error`, `via` and `raw`,
the packet as one line.

`format=text` answers plain text, one packet per line, the form most APRS tools read:

```bash
curl "http://localhost:8000/api/v1/packets?since=10m&format=text"
```

The packet log is kept for 7 days by default (`PACKET_RETENTION_DAYS`).

## Heat map picture

`/api/v1/heard/heatmap.png` answers a PNG picture instead of JSON: everywhere one radio has received
from, drawn like the **Heat map** view of the map's Heard from layer (see the
[user guide](user-guide.md)). Brighter means more packets, or more places close together.

```bash
curl -o heard.png "http://localhost:8000/api/v1/heard/heatmap.png"
```

With no options it shows everything the first radio has ever heard, fitted to the picture, over
the first map layer, with your own station marked.

| Option | Meaning |
|---|---|
| `conn` | Which radio: a connection id such as `tnc1` (`/api/v1` lists them). Default: the first radio. APRS-IS connections have no heat map. |
| `width`, `height` | Size in pixels, 200 to 2048. Default 1200 by 800. |
| `bbox` | Show this area: `west,south,east,north` in decimal degrees |
| `center`, `zoom` | Or put a place in the middle (`lat,lon`) at a map zoom from 1 to 16 (default 10) |
| `months` | How far back to look, in calendar months including this one. Default 0: everything kept. |
| `map` | The map underneath: a layer id from the Offline maps page (`usgs-topo`, `usgs-imagery`, `usgs-relief`, or `local` for your own tiles), or `none` for a clear background. Default: the first layer. |
| `theme` | `dark` (the default) or `light` |
| `legend` | `false` to leave out everything written on the picture: the scale, the map's credit and the note shown when nothing has been heard |
| `home` | `false` to leave out the mark at your own station |

Give `bbox` or `center`, not both (`center` is used if you give both). The picture keeps the size
you ask for, so an area of another shape gets more map around it.

`map=none&legend=false&home=false` gives the heat alone on a clear background, for laying over a
map of your own. Use `theme=light` if that map is light: the colours then run from pale to dark
instead of from dark to white.

```bash
curl -o overlay.png "http://localhost:8000/api/v1/heard/heatmap.png?bbox=-76,39.5,-74.5,40.5&map=none&legend=false&home=false"
```

The map comes from the same tiles as the map page. A tile the server does not have yet is fetched
and kept if map downloads are on; without it, that part of the picture is filled from a tile
further out, or left plain. On the dark theme a map is redrawn dark, as the page's **Dark map**
switch does; satellite imagery is only dimmed.

How long the counts are kept is set by `HEARD_RETENTION_DAYS`. A picture may be reused by your
browser or program for two minutes.

## Who can read it

By default the API is as open as the web page: anyone who can reach the app can read it, including
your messages. Keep the app on your own network, as described in
[Running it on a server](server-deployment.md#keeping-it-private).

**A key.** Set `API_KEY` in `.env` and every `/api/v1` request must carry it, as a header or in the
address:

```bash
curl -H "X-API-Key: your-key" http://localhost:8000/api/v1/stations
```

```bash
curl "http://localhost:8000/api/v1/stations?key=your-key"
```

A program that sends bearer tokens can send it that way instead (`Authorization: Bearer your-key`).

Without it the answer is 401. The key protects `/api/v1` and the [metrics page](metrics.md). The
web page and its own API stay open, so the key does not make the app safe to put on the internet.

**Web pages on other sites.** A browser will not let a page from another site read this API unless
you allow that site. Set `API_CORS_ORIGINS` to the sites that may, separated by commas, or `*` for
any:

```
API_CORS_ORIGINS=https://dash.example.org
```

Programs that are not browsers (curl, scripts, microcontrollers) are not affected by this setting.

Restart the app after changing either setting:

```bash
docker compose up -d
```

## Errors

| Code | Meaning |
|---|---|
| 401 | A key is set and the request did not carry it |
| 404 | That station has not been heard |
| 405 | You tried to change something; the API is read-only |
| 422 | An option has a value it can't use. The answer says which. |

## Live updates

The API is for asking. For a stream of events as they happen, the web page uses a WebSocket at
`/ws`; it is not part of the versioned API and can change.
