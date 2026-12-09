# Troubleshooting

Start with the logs:

```bash
docker compose logs --tail 100 web
```

## The page won't load

- `docker compose ps` should show `web` and `db` as running. If `web` keeps restarting, the logs say
  why; a wrong or missing `POSTGRES_PASSWORD` in `.env` is the usual cause on a first start.
- Another program may be using the port. Set `WEB_PORT` in `.env` to a free one and run
  `docker compose up -d`.
- From another device, use the machine's address, not `localhost`, and check its firewall.

## The TNC shows as not connected

- In **Settings → Connections**, use **Test connection**. "Timed out" means the host is unreachable
  or the port is filtered; "connection refused" means nothing is listening on that port.
- Direwolf on the same machine: keep `TNC_HOST=host.docker.internal`. Direwolf must have its KISS
  TCP port enabled (`KISSPORT 8001`).
- A TNC on another device: use its IP address, and make sure it accepts connections from other
  machines, not only from itself.
- Most TNCs accept only a few KISS clients. Close other APRS programs connected to the same port.

## Connected, but nothing is heard

- Check the **Packets** tab; if it's empty, the TNC isn't decoding anything. Look at the TNC's own
  display or log, the radio's squelch and the audio level.
- Check the **Sources** menu in the header hasn't filtered everything out.
- Check the age filter on the map.

## The TNC connection was lost and came back

A KISS connection says nothing while the channel is quiet, so a link that died without a word
looks the same as a quiet radio. To tell them apart the app asks the TNC's machine, after every 30
seconds of silence, whether it is still there. If nothing answers for a minute, or the answer is
that the connection is no longer known, the app drops the link and connects again five seconds
later. The log says which it was:

- `lost: the TNC stopped answering`: the TNC's machine, or the network on the way to it, could
  not be reached.
- `lost: the TNC no longer knows this connection`: the TNC was restarted while the network was
  away, or a router between the two forgot the connection. Docker's own address translation
  counts as such a router: a system update that restarts the host's network service makes it
  forget the connections of every container on that host.
- `lost: TNC closed the connection`: the TNC closed it, usually because it was restarted.

One of these now and then is harmless. Packets the TNC received while the link was down are not
delivered afterwards. If it keeps happening, `aprs_connection_connects_total` on the
[metrics page](metrics.md) shows how often, and the times in the log usually match something on
the TNC's machine or on the network.

## A radio has gone quiet

The header shows **⚠ … quiet** when a radio that is connected hears far less than is usual for
it, or nothing at all for a day. The TNC connection is fine; the problem is before it:

- The antenna or its cable. A radio that still hears stations a street away but nothing from the
  digipeaters has usually lost its antenna.
- The audio level into the TNC. Too high or too low and packets are heard but not decoded.
- The radio's frequency, squelch (leave it open for packet) and power.
- The busiest station you used to hear may itself be off the air. The Stats page lists who you
  hear directly.

**Heard by radio** on the Stats page shows what changed: the share of packets heard at each
distance, and the nearest stations the radio no longer receives. Note that packets stop being
counted as missed once a radio has heard nothing at all for two hours, so a radio that is
completely dead shows no new misses.

If the quiet is expected, **Hide** puts the warning away.

## It won't transmit

Work down this list:

1. The callsign in Settings is not `N0CALL`.
2. The **TX** button in the header is on.
3. The connection has **Transmit** ticked.
4. The TNC's own transmit setup works (PTT, audio level). The app only hands the packet to the TNC.

A beacon also needs a position set, and **Beacon now** reports what it sent.

## Messages are never acknowledged

- The other station may not have heard you, or you may not hear its ack. Try a wider path, or check
  on the Stats page under **Who hears me** that digipeaters are relaying you.
- Messages to bots only get through if an iGate hears you, or if your APRS-IS connection can transmit.

## APRS-IS connects but receives nothing

- The default filter needs a beacon position. Set one in Settings, or enter a filter by hand.
- The status line on the connection shows the filter in use and the server's name.

## Some of a station's packets are missing on APRS-IS

If that callsign and SSID is logged in to APRS-IS from several programs at once, each server passes
on only the packets that entered through it. Which ones you see depends on the server you landed
on, shown on the connection's status line. Give each program its own SSID, or choose a different
server pool (see [Configuration](configuration.md#connections)).

## The map is blank or grey

- Pick a basemap at the top left. With none selected you get the grid only.
- Offline, only saved tiles can be drawn. Turn on **Show saved tiles** to see what you have at the
  current zoom.
- Tiles aren't being saved: the `tiles` folder must be writable by the app, which runs as user
  ID 1000. On Linux: `sudo chown -R 1000:1000 tiles`.

## An update doesn't seem to have changed anything

A page that was open during the update shows a **Reload** bar at the top; use it. Otherwise
reload the page. If it still looks old, do a hard reload (Ctrl+Shift+R, or Cmd+Shift+R on a Mac);
on a phone, close the tab and open it again.

## Everything is transmitted twice

Two copies of the app (or the app and another APRS program) are connected to the same TNC with the
same callsign. Stop one.

## Starting over

This deletes all data, including settings:

```bash
docker compose down -v
```

With `DATA_DIR` set, the data is in that folder; delete `$DATA_DIR/pgdata` to start over.
