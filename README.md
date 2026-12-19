# aprs-web-client

A self-hosted APRS client that runs in your browser. It connects to one or more KISS TNCs over TCP
(Direwolf, a soundmodem, a hardware TNC behind a serial-to-TCP bridge) and, optionally, to APRS-IS.
It shows what it hears on a map, handles messages and bulletins, and lets you send your own beacon,
objects, messages and bulletins.

Everything it needs is served from your own machine. There is no build step, no CDN and no account.
Once the containers are built and your map tiles are saved, it works with no internet connection.

![The map, with stations, an area object and storm wind radii](docs/images/map.jpg)

## What it does

- **Map** of stations, objects and items, with tracks, course vectors, area objects, weather-watch
  polygons, storm wind radii, clustering when zoomed out, and offline map tiles.
- **Messages** with acks, retries, reply-acks, group messages, canned replies, an away auto-reply,
  and a list of APRS bots (weather, repeaters, SMS, email and more) with fill-in templates.
- **Bulletins**, announcements and group bulletins: read what's heard, post your own on a schedule.
- **Objects**: create, move, re-beacon and kill your own, including area objects.
- **Stations**: a page per station, object or item with its track, weather and telemetry
  charts, messages, bulletins, alerts and packets.
- **Packets**: a live log with an aprs.fi-style inspector (decoded fields, device, each hop of the
  path, route on the map).
- **Weather** and **telemetry** decoding with graphs.
- **Stats**: channel use, your share of airtime, who hears you, top stations and digipeaters.
- **Several connections at once**: any number of TNCs plus APRS-IS, with a filter to view each
  separately and a choice of which one to transmit on.
- **Phone layout**, a light and dark theme, and browser notifications.
- **A read-only API** for dashboards, displays and scripts.

[Using the app](docs/using.md) shows the everyday jobs step by step, and the
[user guide](docs/user-guide.md) covers every page.

## Requirements

- A machine that runs Docker with the Compose plugin: a Linux server, a Raspberry Pi 4 or newer
  (64-bit OS), a Mac or a Windows PC. About 1 GB of free memory and 2 GB of disk, plus space for
  map tiles.
- A KISS TNC reachable over TCP. [Direwolf](https://github.com/wb2osz/direwolf) on the same machine
  works with the defaults. You can also try the app with no radio at all, using the simulator.
- An amateur radio licence and callsign if you want to transmit. Receiving needs neither.

## Quick start

```bash
git clone git@github.com:kyleyankan/aprs-web-client.git
```

```bash
cd aprs-web-client
```

```bash
cp .env.example .env
```

Edit `.env` and set at least these three:

| Setting | What to put |
| --- | --- |
| `MYCALL` | Your own callsign, with an SSID if you use one. Leave it as `N0CALL` to receive only; you can also set it later on the Settings page. |
| `TNC_HOST`, `TNC_PORT` | Where your TNC listens. The defaults reach Direwolf on the same machine. |
| `POSTGRES_PASSWORD` | Any password of your choosing for the app's own database. |

Then start it:

```bash
docker compose up -d --build
```

Open <http://localhost:8000> (or `http://<that machine's address>:8000` from another device).
The first build takes a few minutes.

[Getting started](docs/getting-started.md) walks through the whole install with pictures: deploying
it, connecting the TNC, setting your callsign and beacon, and saving map tiles for offline use.
[Using the app](docs/using.md) then shows how to send messages, post bulletins and place objects.

> **There is no login.** Anyone who can open the page can transmit under your callsign. Keep it on
> your home network or behind a VPN, and never expose the port to the internet. See
> [Running it on a server](docs/server-deployment.md#keeping-it-private).

### Try it without a radio

The repository includes a simulated TNC with a handful of fake stations, objects, bulletins,
weather and a storm. It needs only Python 3 and nothing goes on air:

```bash
python3 scripts/fake_tnc.py --mycall N0TEST-1 --lat 39.8 --lon -98.6
```

Put the callsign you give the app in place of `N0TEST-1`. With the default `.env`, the app connects
to it on port 8001. Stop the simulator before you connect
a real TNC on the same port.

## Documentation

| Guide | What's in it |
| --- | --- |
| [Getting started](docs/getting-started.md) | Deploying it, connecting a TNC, your callsign and beacon, the transmit switch, with pictures |
| [Using the app](docs/using.md) | Step by step with pictures: the map, messages, nets and bots, the #APRSThursday net, bulletins, objects, packets, weather, alerts |
| [User guide](docs/user-guide.md) | Reference for every page of the app |
| [Configuration](docs/configuration.md) | `.env` settings, the Settings page, connections, APRS-IS |
| [Offline maps](docs/offline-maps.md) | Saving map tiles, sources, your own tiles |
| [Running it on a server](docs/server-deployment.md) | Data folders, updating, backups, keeping it private |
| [Plugins](docs/plugins.md) | Add-ons: the Telegram bridge that posts your messages in a chat and sends replies back over APRS, alerts when a balloon you follow is heard again, when a digipeater goes silent, a radio hears less than usual or a station sends something out of the ordinary, a daily digest, and how to write your own |
| [API](docs/api.md) | The read-only API for other programs: stations, objects, messages, bulletins, packets, and the heat map as a picture |
| [Metrics](docs/metrics.md) | The `/metrics` page for Prometheus and Grafana: what it holds, how to scrape it, a ready-made dashboard, queries and alerts |
| [API handoff](docs/api-handoff.md) | A briefing for whoever builds the next tool on that API: sample answers, recipes, pitfalls |
| [Troubleshooting](docs/troubleshooting.md) | Common problems and how to check them |
| [Development](docs/development.md) | Code layout, tests, migrations |
| [Extending the app](docs/extending.md) | How the app fits together, and recipes for changing it |

## Limits to know about

- It does not digipeat and it is not an iGate: nothing is relayed between RF and APRS-IS.
- Symbols are drawn with emoji from your device's font, not the classic APRS symbol sheet. A symbol
  with no emoji match shows its symbol character in a disc.
- The built-in map sources (USGS National Map) have the most detail in the United States. Elsewhere,
  add your own tiles or a tile source you're licensed to use.
- Run one copy per TNC. Two copies on the same TNC would each transmit, so everything goes out twice.
- Outgoing packets use the experimental destination `APZWEB`. Change `APRS_TOCALL` if you have your own.

## Status

This is a personal project, shared as-is. It is used daily on a live station, but it has no
releases or support, and the bot list and map sources depend on services run by other people.
