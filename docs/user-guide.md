# User guide

The tabs across the top (along the bottom on a phone) are the pages of the app. The header also has:

- **The bell:** alerts from your watch list, nearby stations and emergencies.
- **Sources:** shown when you have more than one connection. Tick the ones you want to look at;
  every page follows it.
- **TX:** the master transmit switch. Off means nothing at all is sent.
- **The status dot:** green when your connections are up.

## Map

Everything heard with a position: stations, objects and items.

- **Click a marker** for its details: position and grid square, comment, path, device, weather or
  telemetry graphs, its recent packets, and buttons to message it or hide it.
- **Hover a marker** to trace the route its last packet took to you.
- **The list on the left** (a pull-up drawer on a phone) is searchable and has an age filter and
  toggles for stations, objects, killed objects, weather stations, digipeaters and hidden ones.
- **Layers** (top left of the map) holds the basemap choice, the **Dark map** switch, the outlines of downloaded map areas,
  the saved-tile overlay, **Object areas**, and the **Tracks** slider, which draws where things have
  been from 15 minutes back to 7 days.
- **Right-click** (long-press on a phone) to place an object or copy the coordinates.
- When zoomed out, markers that would overlap fold into a count bubble. Click it to zoom in.

### Links between stations

Tick **Links** under Layers to draw a line between every pair of stations that have reached each
other by radio in the chosen time window (1 hour to 3 days).

The links are worked out from the path each packet records. A packet from A relayed by digipeater
D and heard by you shows two links: A to D, and D to you. A packet from APRS-IS shows who the
iGate heard.

| Line | Meaning |
|---|---|
| Green | Strong: the link carried several packets, one of them recently |
| Amber | Fair: it carried more than one |
| Grey dashes | Weak: it carried one packet, or none for a long while |
| Thicker | More packets |
| With an arrow | Heard one way only; the arrow points at the station that heard |

Click or hover a station to pick out its own links; its details panel lists each one with the
count in each direction, the distance and when it last carried a packet.

Two limits. A digipeater that puts only an alias such as `WIDE1` in the path, not its callsign,
cannot be identified, so links through it are missing. And this is not signal strength: a link is
rated by how often and how recently it worked, which also depends on how often the station sends.

### Shapes on the map

Some objects describe an area, and the map draws it:

- **Area objects:** circles, ellipses, boxes, triangles and lines, in the colour the sender chose.
- **Multiline objects:** the polygons and lines that internet weather servers send for watches and
  warnings.
- **Storm objects:** rings for the radius of hurricane-force (red), tropical-storm-force (orange)
  and gale-force (blue) winds.

## Messages

Conversations are listed on the left; the thread is on the right.

- **New message:** type a callsign in the box at the top left and press **Open**.
- **Status on each message you send:** `try 1`, `try 2`… while waiting, `✓ acked` when
  acknowledged, `✗ no ack` when the retries run out. **stop** ends the retries; **resend** starts over.
- **Long messages** are split into several, each within the 67-character limit.
- **Path and connection** for a message can be changed next to the Send button.
- **Canned replies** are the buttons above the compose box (edit them in Settings).
- **Group messages:** messages to names such as CQ, QST or ALL appear as a group conversation. They
  are never acknowledged.
- **Show overheard traffic** lists messages between other stations.

### Services

**Services** (next to "Show overheard traffic") lists APRS bots: robots you use by sending them an
ordinary message. Pick one to open a conversation with it. Above the compose box you get a short
description, a link to the bot's own documentation, and buttons that fill in a command. Words in
`<angle brackets>` are blanks to type over; the app won't send while one is left.

The list covers group servers (ANSRVR, CQSRVR, APRSPH), weather and information (WXBOT, MPAD,
9M2PJU-4, REPEAT), lookups (WHO-IS, FIND), gateways (SMS, WTSAPP, EMAIL-2, WLNK-1, NTSGTE) and
spotting (APSPOT).

These bots live on the internet side of APRS and are run by volunteers. Your message reaches them
if an iGate hears you on RF, or directly if you have an APRS-IS connection that transmits. Any of
them may be offline, and their commands can change; the documentation link is the authority.

## Bulletins

Three sections of what has been heard:

- **Bulletins** (`BLN0`–`BLN9`): short-lived news for everyone.
- **Announcements** (`BLNA`–`BLNZ`): longer-lived notices for everyone.
- **Group bulletins** (`BLN1WX` and the like): for people following that group. Click a group's chip
  to follow it; once you follow any, only followed groups are shown and counted.

**Post a bulletin** on the right: choose the kind, the line, the text and how often to repeat it.
Sending the same line again replaces it. Your own bulletins are listed below with Stop and Delete.

## Objects

Create and manage objects you own: a net location, an event, a hazard.

- Pick the position on the map or type it, choose a symbol, add a comment, and set how often to
  re-send it.
- **Area:** choose a shape, its height and width, and a colour to send an area object.
- **Kill** tells other stations the object is gone (sent three times). **Delete** removes it from
  your list.

## Packets

A live log of everything received and sent. Click a row to inspect it: the decoded fields, the
radio or software that sent it, each hop of the path and whether it was used, the raw packet, and
**Show route on map**.

## Weather

Every weather station heard, nearest first, with temperature, wind, rain, humidity and pressure in
US or metric units. Weather alert messages are highlighted at the top. Click a station for its
24-hour graphs.

## Stats

- **Packets per hour** and **channel use** for the last hour, with your own share of airtime.
- **Who hears me:** the digipeaters and iGates that relayed your packets, how often and how far away.
- **Misconfigured stations:** stations whose packets show a setup mistake, with what is wrong, how
  the packet reached you and when it was last heard. It flags placeholder callsigns (`NOCALL`,
  `N0CALL` and similar), positions of exactly 0°, 0°, and weather readings no sensor could produce.
- **Health:** each connection, how long it has been up, and how much it has received.
- Most active stations, busiest digipeaters, stations heard directly, longest direct contact,
  packet types and devices.

Airtime is an estimate from packet sizes; the TNC does not report the real figure.

## Settings

See [Configuration](configuration.md).

## Offline maps

See [Offline maps](offline-maps.md).
