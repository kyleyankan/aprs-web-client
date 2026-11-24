# Getting started

This walks through a first install on one machine, from nothing to a working station. It assumes
you have followed the [quick start](../README.md#quick-start) far enough to have a `.env` file.

## 1. Install Docker

You need Docker with the Compose plugin (`docker compose version` should print a version).

- **Linux and Raspberry Pi OS (64-bit):** install Docker Engine from
  [docs.docker.com/engine/install](https://docs.docker.com/engine/install/). Add yourself to the
  `docker` group or prefix the commands below with `sudo`.
- **macOS and Windows:** install Docker Desktop.

## 2. Get a TNC listening on TCP

The app speaks KISS over TCP. Anything that offers that will work.

**Direwolf** is the usual choice. Its KISS TCP port is on by default (`KISSPORT 8001` in
`direwolf.conf`). If Direwolf runs on the same machine as Docker, the default
`TNC_HOST=host.docker.internal` and `TNC_PORT=8001` reach it with no changes. If the TNC is another
device on your network, set `TNC_HOST` to its IP address.

No radio yet? Run the simulator instead and come back to this step later:

```bash
python3 scripts/fake_tnc.py --mycall N0CALL-1 --lat 39.8 --lon -98.6
```

Use your own callsign and location in place of the examples, so the fake stations appear around you
and can message you.

## 3. Start the app

```bash
docker compose up -d --build
```

Check that both containers are running:

```bash
docker compose ps
```

Then open <http://localhost:8000>. From a phone or another computer, use the machine's address in
place of `localhost`.

## 4. Check the connection

The dot at the top right is green when the TNC is connected. If it's red, open **Settings**, check
the host and port under **Connections**, and use **Test connection**. Saving reconnects straight
away; nothing needs restarting.

Within a minute or two on a busy channel, stations start appearing on the map and in the
**Packets** tab.

## 5. Set up your station

Open **Settings**:

1. **Station:** enter your callsign and SSID. While it reads `N0CALL` the app only receives.
2. **My beacon:** set your position (type it, pick it on the map, or use your device's location),
   choose a symbol and a comment, and pick an interval. **Beacon now** sends one immediately, even
   before you save, so you can check it.
3. **Save.**

Settings saved here are stored in the app's database and take priority over `.env`, which only
supplies the starting values.

The large **TX** button in the header is a master switch. While it's off, nothing is transmitted:
no beacon, no acks, no messages.

## 6. Send a message

Open **Messages**, type a callsign in the box at the top left and press **Open**. Type the message
and send it. The bubble shows each attempt ("try 1", "try 2") and changes to "✓ acked" when the
other station acknowledges it. A message that is never acknowledged is retried a few times and then
marked "✗ no ack"; **stop** cancels the retries early and **resend** tries again.

With the simulator running, `SIM1`, `SIM2-9`, `SIM3-7` and `SIMWX` all acknowledge and echo what you
send them.

## 7. Save a map for offline use

Pick a basemap at the top left of the map, pan to your area, then open **Offline maps** and
download it. See [Offline maps](offline-maps.md).

## Stopping and starting

```bash
docker compose stop
```

```bash
docker compose up -d
```

Your data (stations heard, messages, settings, saved tiles) is kept between restarts. To update to
a newer version, see [Updating](server-deployment.md#updating).
