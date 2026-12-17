# Configuration

There are two places to configure the app:

- **The Settings page**, for everything about your station. Changes apply immediately and are stored
  in the database.
- **The `.env` file**, for how the containers run and for the starting values of a new install.
  Changing it needs `docker compose up -d` to take effect.

Where both cover the same thing (callsign, path, the first TNC), the Settings page wins once you
have saved it.

## The Settings page

### Station

- **Callsign:** 1 to 6 letters and digits with an optional SSID of 0 to 15. `N0CALL` turns
  transmitting off.
- **Default path:** the digipeater path used unless a message, object, bulletin or the beacon sets
  its own. `WIDE1-1,WIDE2-1` is the common default; leave it empty to send direct.

### Connections

Add as many as you need. A packet heard on more than one connection is handled once, and the
**Sources** menu in the header limits every page to the connections you tick.

**KISS TNC:** a name, host, port and KISS channel (0 unless your TNC has several radio channels).
Untick **Transmit** to make a connection receive-only.

**Warn below** is the fewest packets an hour you expect that radio to hear at any time of day.
Below it, the app warns that the radio has gone quiet. Left at 0, the radio is only compared with
what it heard itself over the last week (see [When something needs a look](user-guide.md#when-something-needs-a-look)).

**Band** and **Believable range** are used by the record of what each radio hears (see
[Where your radio hears from](user-guide.md#where-your-radio-hears-from)).

- **Band:** what the radio receives, **Packet** (AX.25, such as 1200 baud on VHF) or **LoRa**. A
  packet reported by an iGate counts as missed only for a radio on the band it was sent on.
  **Auto** means LoRa if the connection's name contains "LoRa", otherwise Packet.
- **Believable range:** the furthest this radio can plausibly hear, 93 miles (150 km) unless you
  change it. A station heard from further away was most likely relayed by something that left no
  mark, so it is set aside, and packets sent from beyond the range are not counted as missed.
  Changing it re-sorts what is already counted; nothing is lost.

**APRS-IS:** the internet side of APRS.

- **Host:** `rotate.aprs2.net` picks a server anywhere; `noam.aprs2.net`, `euro.aprs2.net`,
  `asia.aprs2.net`, `soam.aprs2.net` and `aunz.aprs2.net` pick one in a region.
- **Passcode:** `-1` receives only. To send, enter the APRS-IS passcode for your callsign. The app
  never shows it in its status feed.
- **Range, or filter:** leave empty for everything within 31 miles (50 km) of your beacon position,
  type a number for a different radius, or write a full server filter such as
  `r/40.1/-75.3/100 t/m`. A distance inside a filter is always km, whatever units you chose.

Nothing is relayed between APRS-IS and RF. With **Transmit** on and a valid passcode, your own
packets are also sent to APRS-IS.

If the same callsign and SSID is logged in to APRS-IS from more than one program, servers only pass
on the packets that entered through themselves, and you will see some of that station's packets and
not others. Give each program its own SSID.

### My beacon

Position, symbol, comment, interval (5 minutes to 24 hours) and path. Optional extras:

- **PHG:** your transmitter power, antenna height and gain, so others can estimate your range. It
  takes 7 of the comment's 43 characters.
- **Status beacon:** a separate line of text sent on its own interval.
- **Send on:** all transmitting connections, or just one.

### Messages

- **Canned replies:** one per line; they appear as buttons above the compose box.
- **Groups to listen to:** messages addressed to these names (CQ, QST, ALL by default) show as group
  conversations. Group messages are not acknowledged or retried.
- **Bulletin groups to follow:** which group bulletins to show; empty shows every group.
- **Away auto-reply:** a short text sent once an hour per station that messages you.
- **Answer queries:** reply to `?APRSP`, `?APRSS`, `?APRST`, `?PING?`, `?APRSD` and `?APRS?`.

### Alerts

- **Watch list:** callsigns or patterns (`W1AW`, `N0CALL-*`) to be told about when heard.
- **Within a distance:** alert when any new station appears inside it. 0 turns it off.
- **Emergency:** alert on Mic-E Emergency status.

Alerts show under the bell in the header and as browser notifications if you allow them.
A radio going quiet, and nobody repeating you, are reported the same way without any setting.

### Muted and blocked callsigns

Two lists of callsigns or patterns (`N0CALL-7`, `N0CALL-*`), one per line, for a sender you would
rather not hear from. Both can also be set with the **Mute** and **Block** buttons at the top of a
conversation.

- **Muted:** their messages are acknowledged and kept, but arrive already read: no notification,
  no unread count, no post to Telegram, no away reply, and no watch-list or distance alert. Their
  conversation is dimmed and sinks to the bottom of the list.
- **Blocked:** their messages, queries and bulletins are ignored. Nothing is acknowledged,
  answered or kept, so this station transmits nothing on their account. Their own radio will retry
  each message a few times before it gives up. What they sent before the block stays in the list.

Neither changes what you can send, hides the station from the map (see Map clutter for that), or
stops an emergency alert.

### Units

Miles or kilometres for every distance in the app, together with °F or °C, mph or km/h and inches
or mm for weather. Miles are the starting choice. The same box is on the Weather page.

The choice is kept in the browser, so each device can have its own. It changes what you see and
type, nothing else: distances in Settings are still stored in whole km (100 miles is kept as
161 km), and the `.env` file, the [API](api.md) and [`/metrics`](metrics.md) stay metric.

### Map clutter

**Hide rules** are name or sender patterns, one per line, with `*` as a wildcard (`WORK*`). Hidden
stations are still recorded; tick **Hidden** on the map to see them.

## The `.env` file

Copy `.env.example` to `.env`. Never commit `.env`; it holds your database password.

### Station (starting values)

| Setting | Default | Meaning |
| --- | --- | --- |
| `MYCALL` | `N0CALL` | Callsign and SSID. Transmitting is off while it is `N0CALL`. |
| `APRS_PATH` | `WIDE1-1,WIDE2-1` | Default digipeater path. |
| `APRS_TOCALL` | `APZWEB` | Destination address on outgoing packets (`APZ…` is the experimental range). |
| `TNC_HOST` | `host.docker.internal` | The first TNC's host. This value means "the machine running Docker". |
| `TNC_PORT` | `8001` | The first TNC's KISS TCP port. |
| `TNC_KISS_PORT` | `0` | KISS channel number. |

### Behaviour

| Setting | Default | Meaning |
| --- | --- | --- |
| `MESSAGE_RETRY_SECONDS` | `30` | First retry delay for an unacknowledged message; later retries wait longer. |
| `MESSAGE_MAX_TRIES` | `5` | Attempts before a message is marked failed. |
| `PACKET_RETENTION_DAYS` | `7` | How long the packet log, tracks and graphs are kept. |
| `STATION_RETENTION_DAYS` | `30` | A station not heard for this many days is forgotten. `0` keeps them forever. |
| `OBJECT_RETENTION_DAYS` | `7` | The same for objects and items. |
| `OVERHEARD_RETENTION_DAYS` | `14` | How long messages between other stations, and other stations' bulletins, are kept. |
| `HEARD_RETENTION_DAYS` | `0` | How long the counts of what each radio heard are kept. They are stored by month, so whole months are dropped. `0` keeps them forever. |
| `AIRTIME_BAUD` | `1200` | Used to estimate airtime on the Stats page. |
| `AIRTIME_TXDELAY_MS` | `300` | Key-up delay added to each packet in that estimate. |

### Map

| Setting | Default | Meaning |
| --- | --- | --- |
| `MAP_DEFAULT_LAT`, `MAP_DEFAULT_LON`, `MAP_DEFAULT_ZOOM` | `39.8`, `-98.6`, `4` | Where the map opens the first time. |
| `TILE_AUTOCACHE` | `true` | Save every tile you view while online. |
| `TILE_PREFETCH_DEPTH` | `2` | Extra zoom levels saved around what you view. `-1` turns it off. |
| `MBTILES_PATH` | empty | A raster MBTiles file of your own, e.g. `/tiles/region.mbtiles`. |
| `TILE_CUSTOM_URL` | empty | A tile source you are licensed to download from, as `https://…/{z}/{x}/{y}.png`. |
| `TILE_CUSTOM_NAME`, `TILE_CUSTOM_ATTRIBUTION`, `TILE_CUSTOM_MAXZOOM` | | Its label, credit line and deepest zoom. |
| `BASEMAP_DIR` | `./tiles/basemap` | Where the map data for the [simple street map](offline-maps.md#a-simple-street-map) is kept. |

### API for other programs

| Setting | Default | Meaning |
| --- | --- | --- |
| `API_KEY` | empty | If set, every `/api/v1` request must carry it, and so must Prometheus when it reads [`/metrics`](metrics.md). See [API](api.md#who-can-read-it). |
| `API_CORS_ORIGINS` | empty | Other sites whose pages may read `/api/v1` from a browser: origins separated by commas, or `*`. |

### Plugins

| Setting | Default | Meaning |
| --- | --- | --- |
| `PLUGINS` | empty | Add-ons to switch on, by name, separated by commas, such as `telegram`. See [Plugins](plugins.md). |
| `PLUGINS_DIR` | `plugins` | The folder your own plugins are loaded from. |
| `TELEGRAM_...` | | The Telegram bridge's settings: see [Plugins](plugins.md#settings). |
| `COMEBACK_...` | | The comeback alerts' settings: see [Plugins](plugins.md#comeback-alerts). |
| `DIGIWATCH_...` | | The digipeater watch's settings: see [Plugins](plugins.md#digipeater-watch). |
| `COVERAGE_...` | | The noise and coverage watch's settings: see [Plugins](plugins.md#noise-and-coverage-watch). |
| `DIGEST_...` | | The daily digest's settings: see [Plugins](plugins.md#daily-digest). |
| `UNUSUAL_...` | | The unusual-packet alerts' settings: see [Plugins](plugins.md#unusual-packets). |

### Containers

| Setting | Default | Meaning |
| --- | --- | --- |
| `WEB_PORT` | `8000` | The port the web page is served on. |
| `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB` | `postgres`, `change-me`, `app_db` | The app's own database. Set the password before the first start. |
| `COMPOSE_FILE`, `DATA_DIR` | unset | Used to keep data in a folder you choose. See [Running it on a server](server-deployment.md). |
