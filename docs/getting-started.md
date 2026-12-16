# Getting started

This guide takes you from nothing to a working station: the app running in Docker, connected to
your TNC and sending your beacon. It has three parts:

1. [Deploy it](#part-1-deploy-it): install, start, open the page.
2. [Configure it](#part-2-configure-it): connections, callsign, beacon, transmit.
3. [Check that it works](#part-3-check-that-it-works): hear, be heard, save a map.

Allow about 20 minutes, most of it the first build.

The pictures come from a copy of the app running against the simulator that ships with it. Its
callsign is `N0TEST-1` and the stations named `SIM…` are made up. Yours will show your own callsign
and whatever your radio hears.

## Part 1: Deploy it

### What you need

- **A machine that runs Docker** with the Compose plugin: a Linux server, a Raspberry Pi 4 or newer
  (64-bit OS), a Mac or a Windows PC. About 1 GB of free memory and 2 GB of disk, plus space for map
  tiles.
- **A KISS TNC reachable over TCP.** [Direwolf](https://github.com/wb2osz/direwolf) is the usual
  choice. With no radio yet, use the [simulator](#no-radio-yet-use-the-simulator).
- **An amateur radio license and callsign** if you want to transmit. Receiving needs neither.

### 1. Install Docker

- **Linux and Raspberry Pi OS (64-bit):** install Docker Engine from
  [docs.docker.com/engine/install](https://docs.docker.com/engine/install/). Add yourself to the
  `docker` group, or put `sudo` in front of the commands below.
- **macOS and Windows:** install Docker Desktop.

This should print a version number:

```bash
docker compose version
```

### 2. Get the code

```bash
git clone git@github.com:kyleyankan/aprs-web-client.git
```

```bash
cd aprs-web-client
```

### 3. Create your `.env` file

`.env` holds the settings the containers start with. Copy the example:

```bash
cp .env.example .env
```

Open `.env` in an editor. Only one line has to change before the first start:

| Setting | What to put |
| --- | --- |
| `POSTGRES_PASSWORD` | Any password you choose. It protects the app's own database. |

Two more are worth a look:

| Setting | When to change it |
| --- | --- |
| `TNC_HOST`, `TNC_PORT` | Your TNC is on another machine, or not on port 8001. The starting values reach Direwolf on the same machine. |
| `WEB_PORT` | Something else on the machine already uses port 8000. |

Leave `MYCALL` as `N0CALL` for now. You set your callsign in the browser in Part 2, and the app
only receives until you do.

### 4. Get a TNC listening

The app speaks KISS over TCP. Anything that offers that will work.

**Direwolf** has its KISS TCP port on by default (`KISSPORT 8001` in `direwolf.conf`).

- **Direwolf on the same machine as Docker:** nothing to change. `TNC_HOST=host.docker.internal`
  means "the machine running Docker".
- **Direwolf or another TNC elsewhere on your network:** set `TNC_HOST` to its IP address.

#### No radio yet? Use the simulator

The repository includes a simulated TNC with a handful of made-up stations, objects, bulletins,
weather and a storm. It needs only Python 3, and nothing goes on the air:

```bash
python3 scripts/fake_tnc.py --mycall N0TEST-1 --lat 39.8 --lon -98.6
```

Put the callsign you will give the app in place of `N0TEST-1`, and your own latitude and longitude,
so the made-up stations appear around you and can message you. Stop the simulator before you
connect a real TNC on the same port.

### 5. Start it

```bash
docker compose up -d --build
```

The first build takes a few minutes. Then check that both containers are up:

```bash
docker compose ps
```

You should see `web` and `db` listed as running, with `db` marked healthy. If `web` is missing or
restarting, read its log:

```bash
docker compose logs -f web
```

### 6. Open the page

Go to <http://localhost:8000>. From a phone or another computer, use the machine's address in
place of `localhost`, for example `http://192.168.1.50:8000`.

![The app the first time it opens: callsign N0CALL, a note that transmit is disabled, and a green dot beside the TNC address](images/getting-started/first-open.jpg)

What to look for:

- **Top left:** the callsign, `N0CALL` until you set yours.
- **The colored strip:** "Transmit is disabled until you set your callsign in Settings." The app
  already receives.
- **Top right:** a green dot and the TNC's address mean the TNC is connected. A red dot and
  "TNC offline" mean it is not; Part 2 covers that.
- **The map:** it opens on the whole United States. **Fit all**, above the station list, zooms to
  what has been heard. Stations appear within a minute or two on a busy channel.

### On a server that stays on

The steps above are a complete install on a server too. Three things matter more there.

> **There is no login.** Anyone who can open the page can read your messages, change your settings
> and transmit under your callsign. Keep it on your home network or behind a VPN, and never forward
> the port from your router.

**Keep the data in a folder you choose.** By default the database lives in a Docker volume. To keep
the database and the map tiles in a plain folder that is easy to back up, add these lines to `.env`
before the first start:

```
COMPOSE_FILE=docker-compose.yml:docker-compose.server.yml
COMPOSE_PROJECT_NAME=aprs-web-client
DATA_DIR=/srv/aprs-web-client
```

Then use the install script in place of step 5. It creates the folders, checks that the port is
free, builds the image and starts everything:

```bash
sudo bash deploy/install.sh
```

**Update with the update script.** It backs up the database, rebuilds, restarts the app and waits
until it answers:

```bash
git pull
```

```bash
sudo bash deploy/update.sh
```

Both containers restart by themselves after a reboot, as long as Docker starts on boot.
[Running it on a server](server-deployment.md) has the details: backups, moving to another machine,
Raspberry Pi notes.

## Part 2: Configure it

Everything in this part is on the **Settings** page. Changes take effect when you save. Nothing
needs restarting.

### 1. Connections

On the Settings page, **Connections** is in the left column, under Station. A new install has one
connection, the TNC from your `.env` file.

<img src="images/getting-started/connections.png" alt="The Connections section with one KISS TNC, connected, and the result of the Test button" width="360">

- **Host / IP, Port, Ch:** where the TNC listens, and its KISS channel (0 unless your TNC has
  several radio channels).
- **Test** tries the address and says what happened. "is accepting connections" is what you want.
- **The line beside Test** shows the state: how long it has been connected and how many packets
  have come in and gone out.
- **Transmit:** untick it to make a connection receive-only.
- **Warn below, Band, Believable range** can stay as they are. [Configuration](configuration.md#connections)
  explains them.

**+ Add KISS TNC** adds another radio. The app listens on all of them at once.

#### APRS-IS (optional)

**+ Add APRS-IS** connects to the internet side of APRS, so you also see stations that an iGate
heard and your radio did not.

<img src="images/getting-started/aprs-is.png" alt="A new APRS-IS connection: server rotate.aprs2.net, port 14580, passcode -1, Transmit unticked" width="350">

- **Server:** `rotate.aprs2.net` picks a server anywhere. `noam.aprs2.net`, `euro.aprs2.net` and the
  other regional names pick one near you.
- **Passcode:** `-1` receives only. To send your own packets to APRS-IS as well, enter the APRS-IS
  passcode for your callsign and tick **Transmit**.
- **Range, or filter:** leave it empty for everything within 31 miles (50 km) of your beacon
  position, or type a different distance.

The app is not an iGate: nothing is relayed between APRS-IS and your radio.

### 2. Your callsign

Under **Station**, type your callsign with an SSID if you use one.

<img src="images/getting-started/station.png" alt="The Station section with a callsign and the digipeater path WIDE1-1,WIDE2-1" width="360">

**Digipeater path** is the path used for everything you send unless you choose another one for a
single message, object or bulletin. `WIDE1-1,WIDE2-1` is the usual choice. Leave it empty to send
direct, with no digipeaters.

### 3. Your beacon

**My beacon**, in the middle column, is what tells other stations where you are.

<img src="images/getting-started/beacon.png" alt="The My beacon section: position, symbol, comment, path, interval and a preview of the packet" width="360">

1. Tick **Beacon my position**.
2. Set the position: type the latitude and longitude, use **Pick on map**, or use
   **Use this device's location**.
3. Pick a **symbol**. The house suits a home station.
4. Write a **comment** of up to 43 characters, such as the frequency you monitor.
5. Choose how often to send it: 10, 20, 30 or 60 minutes. 30 minutes suits a station that does
   not move.

**Preview** shows the exact packet that will be sent. **Beacon now** sends what is in the form
straight away, saved or not, so you can try a setting first.

**Send beacon and status on** chooses which connection the beacon goes out on. It shows a choice
when more than one of your connections can transmit.

### 4. Save

> **Saving your callsign puts you on the air.** Transmit turns on, and if the beacon is ticked the
> first one is sent at once. Have the radio on the right frequency with its antenna connected, or
> read [step 5](#5-the-transmit-switch) first.

Click **Save settings** at the bottom of the page. When a change is one that matters, the app says
what saving will do and asks first:

<img src="images/getting-started/save-confirm.png" alt="A confirmation box: Saving will change your callsign from N0CALL to N0TEST-1. Continue?" width="468">

After saving, your callsign is at the top left and the "transmit is disabled" strip is gone.

What you save here is stored in the app's database and wins over `.env` from then on.

### 5. The transmit switch

The **TX** button in the header is the master switch for everything the app sends.

![The header with TX ON in red](images/getting-started/tx-on.png)

- **TX ON** (red): the app transmits your beacon, messages, acknowledgements, objects and bulletins.
- **Click it** and transmitting stops immediately:

![The header with TX OFF, and a strip saying nothing will be sent](images/getting-started/tx-off.png)

While TX is off, nothing at all is sent. Messages, objects and bulletins you had queued wait, and
carry on when you turn it back on. Turning it on asks you to confirm first.

### 6. The rest of the Settings page

None of this is needed to get going:

| Section | What it holds |
| --- | --- |
| **Station** | A status beacon (a line of text sent on its own schedule), and whether to answer APRS queries |
| **Messages** | Canned replies, the group names you listen to, bulletin groups to follow, an away auto-reply |
| **Alerts** | A watch list of callsigns, an alert when a new station appears within a distance, emergency alerts, a sound |
| **Muted and blocked callsigns** | Senders whose messages should not notify you, or should be ignored altogether |
| **Units** | Miles or kilometers, °F or °C, for this browser |
| **Map clutter** | Patterns for stations to hide from the map |

[Configuration](configuration.md) describes every setting.

### Settings page or `.env`?

| Use | For |
| --- | --- |
| **The Settings page** | Everything about your station: callsign, path, connections, beacon, messages, alerts. Takes effect on save. |
| **The `.env` file** | How the containers run: the web port, the database password, how long history is kept, map defaults, an API key. Also the starting values of a new install. |

After changing `.env`, apply it with:

```bash
docker compose up -d
```

These are the `.env` settings most people touch. [Configuration](configuration.md#the-env-file)
lists them all.

| Setting | Starting value | Meaning |
| --- | --- | --- |
| `WEB_PORT` | `8000` | The port the page is served on |
| `POSTGRES_PASSWORD` | `change-me` | The database password. Set it before the first start. |
| `PACKET_RETENTION_DAYS` | `7` | How long the packet log, tracks and graphs are kept |
| `STATION_RETENTION_DAYS` | `30` | A station not heard for this many days is forgotten |
| `MAP_DEFAULT_LAT`, `MAP_DEFAULT_LON`, `MAP_DEFAULT_ZOOM` | `39.8`, `-98.6`, `4` | Where the map opens the first time |
| `API_KEY` | empty | If set, other programs must send it to read the [API](api.md) and [`/metrics`](metrics.md) |

## Part 3: Check that it works

### Are you hearing anything?

Open **Map** or **Packets**. On a busy channel, stations appear within a minute or two. The
connection's line in Settings counts what has come in.

If the dot at the top right is not green, or nothing arrives, see
[Troubleshooting](troubleshooting.md#the-tnc-shows-as-not-connected).

### Is anyone hearing you?

1. Click **Beacon now** in the header.
2. Open **Packets**. Your own packet is at the top of the list, with an up arrow (⬆) for sent.
3. If a digipeater in range repeats it, your radio hears the copy. Open **Stats** and look at
   **Who hears me**, which lists the digipeaters and iGates that passed your packets on.

When you have sent six or more packets by radio in six hours and none came back, the app warns
that nobody is repeating you. That points at transmit power, the antenna or the path.

With the simulator this warning is expected. The simulator answers messages, but it never repeats
what you send.

### Send a message

[Using the app](using.md#send-a-message) walks through it. With the simulator running, `SIM1`,
`SIM2-9`, `SIM3-7` and `SIMWX` all acknowledge a message and echo it back.

### Save a map for offline use

While the machine is online, every map tile you look at is saved, so the places you have viewed
keep working without internet. To save a whole area ahead of time, open **Offline maps**:

![The Offline maps page: an area to download on the left, what is stored on the right](images/getting-started/offline-maps.png)

1. On the Map tab, pan and zoom to the area you want.
2. On the Offline maps tab, click **Use current map view**.
3. Choose the zoom levels. The page says how many tiles that is and about how much space.
4. Click **Download**.

[Offline maps](offline-maps.md) covers map sources, the dark map and using your own tiles.

## Day to day

Stop the app, and start it again:

```bash
docker compose stop
```

```bash
docker compose up -d
```

Watch what it is doing:

```bash
docker compose logs -f web
```

Stations heard, messages, settings and saved tiles are all kept between restarts. For updating and
backups, see [Running it on a server](server-deployment.md).

## Where next

- [Using the app](using.md): messages, bulletins, objects and the rest, step by step.
- [Configuration](configuration.md): every setting.
- [Troubleshooting](troubleshooting.md): when something is not working.
