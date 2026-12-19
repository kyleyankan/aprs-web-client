# User guide

This page describes every page of the app. For step-by-step instructions with pictures (sending a
message, posting a bulletin, placing an object), see [Using the app](using.md).

The tabs across the top (along the bottom on a phone) are the pages of the app. The header also has:

- **The bell:** alerts from your watch list, nearby stations and emergencies, and a note when a
  radio goes quiet.
- **Sources:** shown when you have more than one connection. Tick the ones you want to look at;
  every page follows it. Messages sent to you always show, whichever connection heard them.
  With more than one connection, each message and bulletin says which ones heard it.
- **Beacon now:** sends your saved position beacon straight away. It shows the packet and asks
  first, and it needs a position set under Settings, My beacon.
- **TX:** the master transmit switch. Off means nothing at all is sent.
- **The status dot:** green when your connections are up, amber when one is down or something
  needs a look.

Callsigns and object names in the packet log and inspector, message threads, bulletins, the
weather and stats tables and the map's station panel are links (dotted underline): click one to
open that station on the [Stations](#stations) page; the browser's Back button returns. Your own
callsign, top left, opens yours. Path aliases such as `WIDE1-1`, groups and services are not
links.

### When something needs a look

A connection can be up and still not be working. The app checks every five minutes and puts a
warning in the header, under the bell and on the Stats page when:

- **A radio has gone quiet.** Any of these counts:
  - over the last three hours it heard a tenth or less of what it heard in the same hours on the
    earlier days of the last week (so a radio that is always quiet at night is not reported);
  - it has heard nothing at all for a day, after hearing at least 100 packets earlier in the week;
  - it heard fewer packets an hour than the **Warn below** number you set on the connection in
    Settings.

  The first two compare the radio with its own last week, so they stop by themselves once the
  quiet has lasted that long. **Warn below** keeps warning for as long as it lasts.
- **Nobody is repeating you:** you sent six or more packets by radio with a path in the last six
  hours and none came back from a digipeater or an iGate.

**Hide** on the warning puts it away until the problem clears and comes back.

### Pages left open

A page that stays open keeps running the version it loaded. After the app is updated it shows
**The app has been updated since this page was opened**, with a button to reload.

## Map

Everything heard with a position: stations, objects and items.

- **Click a marker** for its details: position and grid square, comment, path, device, weather or
  telemetry graphs, its recent packets, and buttons to message it, hide it, or open **Details**
  (everything kept about it, on the Stations page).
- **Hover a marker** to trace the route its last packet took to you.
- **The list on the left** (a pull-up drawer on a phone) is searchable and has an age filter and
  toggles for stations, objects, killed objects, weather stations, digipeaters and hidden ones.
- **Layers** (top left of the map) holds the basemap choice, the **Dark map** switch, the outlines of downloaded map areas,
  the saved-tile overlay, **Object areas**, and the **Tracks** slider, which draws where things have
  been from 15 minutes back to 7 days.
- The age filter above the list also decides how much is loaded: choosing a longer time fetches
  the older stations.
- **Right-click** (long-press on a phone) to place an object or copy the coordinates.
- When zoomed out, markers that would overlap fold into a count bubble. Click it to zoom in.

### Display mode

**Display mode** under Layers shows only the map, full screen, for a screen that is left on. A
small bar shows your callsign, the time, how many stations are showing and any warning. Press Esc,
or **Exit** on the bar, to leave.

Add `#display` to the app's address (`http://your-server:8000/#display`) to open straight into it.
In display mode the page reloads itself when the app is updated.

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
count in each direction, the distance and when it last carried a packet. Click a station in that
list to open it on the Stations page.

Two limits. A digipeater that puts only an alias such as `WIDE1` in the path, not its callsign,
cannot be identified, so links through it are missing. And this is not signal strength: a link is
rated by how often and how recently it worked, which also depends on how often the station sends.

### Where your radio hears from

Tick **Heard from** under Layers and pick a radio. The map is divided into squares of about 1 km
(0.6 miles), merged into bigger ones as you zoom out, and each square is coloured by the packets
that radio received from transmitters there. Hover or tap a square for the numbers and the last
station heard in it.

While the layer is on, the map underneath is dimmed and the station markers fade, so the squares
are the strongest thing on the page. Your own station, and one you select or point at, stay at
full strength.

The transmitter is whoever your radio really heard. For a packet that came straight from its
sender, that is the sender. For a relayed packet it is the digipeater, so the packet counts at the
digipeater's place and not the sender's.

| The colour shows | Meaning |
|---|---|
| **Share heard** | Of the packets known to have been sent from the square, the share this radio received |
| **How often** | How many packets it received from there |
| **How recently** | When it last received one |
| **Heat map** | Everywhere it has ever received from, as a smooth glow instead of squares |

The legend in the corner of the map gives the steps. In **Share heard**, a faint grey square
means packets were sent from there and the radio received none of them.

**Heat map** takes everything the radio has heard for as long as the counts are kept, whatever
period the other views are set to. Each place heard is a soft spot, and spots build up where they
are close together and where more packets came from, so the strongest colour is where the radio
hears the most. One packet is enough to show. The scale is relative to what is on screen and
compresses large numbers, so a busy digipeater does not hide the quiet places around it; hover or
tap for the real counts. Places the radio never heard are left out of this view.

Other programs can fetch this view as a picture: see
[Heat map picture](api.md#heat-map-picture) in the API page.

The app knows about a packet your radio did not receive in two ways:

- an iGate heard it by radio and passed it to APRS-IS, and it reached you from APRS-IS only. This
  needs an APRS-IS connection.
- a digipeater relayed it, and your radio heard the relay but not the sender.

Such a packet counts as missed only when the radio could have received it: it had heard something
in the two hours before, the packet was sent on its band (packet or LoRa), the transmitter's place
is known, and that place is within the radio's **Believable range**. Band and range are set per
connection (see [Configuration](configuration.md#connections)).

The counts are kept by month, long after the packets themselves have left the log, so the picture
fills in over time. **How far back** chooses between this month, 3 months, 12 months and
everything kept. New packets are counted within a few minutes. The first time the app runs with
this feature it counts the packet log it already has, which takes several minutes; until it is
done the Stats page says "still counting the packet log".

Limits:

- A missed packet is known only where an iGate or a digipeater heard it. Where there is neither,
  the square shows only what you received and its share reads high. An empty square means nothing
  is known, not that you cannot hear from there.
- A digipeater that puts only an alias such as `WIDE1` in the path cannot be identified, so what
  it relayed is not counted. A digipeater that leaves no mark at all is invisible: its packets
  count for the last station that did name itself.
- Which band an iGate's packet was sent on is worked out from the sending device and from which
  of your radios has heard that station before. It is sometimes wrong.
- Packets an iGate re-sends by radio from APRS-IS are left out, and so are your own.
- It is not signal strength. A square is rated by packets received, which also depends on how
  often stations there send.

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
- **Never heard:** if this station has never heard the callsign, the conversation says so and
  lists the SSIDs of that callsign it has heard. A message to the wrong SSID is not delivered.
- **Status on each message you send:** `try 1`, `try 2`… while waiting, `✓ acked` when
  acknowledged, `✗ no ack` when the retries run out. **stop** ends the retries; **resend** starts over.
- **Long messages** are split into several, each within the 67-character limit.
- **Path and connection** for a message can be changed next to the Send button.
- **Canned replies** are the buttons above the compose box (edit them in Settings).
- **Group messages:** messages to names such as CQ, QST or ALL appear as a group conversation. They
  are never acknowledged.
- **Show overheard traffic** lists messages between other stations.

### Groups and services

**Groups & services** (under the new-message box) lists APRS bots: robots you use by sending them an
ordinary message. Pick one to open a conversation with it. Above the compose box you get a short
description, a link to the bot's own documentation, and buttons that fill in a command. Words in
`<angle brackets>` are blanks to type over; the app won't send while one is left.

The list covers group servers (ANSRVR, CQSRVR, APRSPH), weather and information (WXBOT, MPAD,
9M2PJU-4, REPEAT), lookups (WHO-IS, FIND), gateways (SMS, WTSAPP, EMAIL-2, WLNK-1, NTSGTE) and
spotting (APSPOT).

**Groups and nets.** A group is reached through its server, not by its own name. To check in to
the #APRSThursday net, open **Announcement groups** (ANSRVR) and use **#APRSThursday check-in**,
which sends `CQ HOTG` and your text. The group's messages then reach you from each sender's own
callsign, starting `N:HOTG`. [Join the #APRSThursday net](using.md#join-the-aprsthursday-net) has
the whole procedure.

If you address a message to a group's name (`HOTG`), or to any name without a digit in it, the app
stops before sending and offers to send it through ANSRVR as a group message. Every amateur
callsign contains a digit, so such a name is not a station. **No, it is a station** sends it as
typed.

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

## Stations

Everything kept about one station, object or item on one page: what it is, how far it is, its
track over 6 hours to 7 days, weather and telemetry charts, every message to or from it (yours and
overheard), its bulletins, alerts and newest packets, its other SSIDs and the objects it sends.
The list on the left is searchable (`W1AW*` matches every SSID) and filters by kind and age.
**Sources** applies to the list and to the messages, bulletins and packets shown. It goes back as
far as the app keeps things: 7 days of packets, tracks and graphs by default.
**Details** in the map's station panel, or a click on any callsign, opens a station here. See
[Using the app](using.md#stations).

## Packets

A live log of everything received and sent. Click a row to inspect it: the decoded fields, the
radio or software that sent it, each hop of the path and whether it was used, the raw packet, and
**Show route on map**. Click a callsign in the row to open that station on the Stations page
instead.

## Weather

Every weather station heard, nearest first, with temperature, wind, rain, humidity and pressure.
The **Units** box picks US or metric, and it also sets miles or kilometres for every distance in
the app (the same choice is in Settings). Weather alert messages are highlighted at the top. Click
a station to open it on the Stations page, with its graphs.

## Stats

- **Packets per hour** and **radio channel use** for the last hour, with your own share of airtime.
- **Who hears me:** the digipeaters and iGates that relayed your packets, how often and how far away.
- **Heard by radio:** for one radio and period, what it received and what it did not. A chart gives
  the share of packets heard at each distance from you. The summary above it names the furthest
  transmitter heard and, when a digipeater has passed one on, the station whose packet came the
  furthest that way. **Transmitters heard** lists each station with the packets heard direct,
  heard while it was relaying, and missed, where it is and the furthest it was heard from.
  **Nearest stations never heard direct** lists stations that are on the air on that radio's band
  and that it has never received first-hand. Stations further away than the radio's believable
  range are **set aside** rather than counted. **Show on map** opens the same counts as the
  [Heard from](#where-your-radio-hears-from) layer, which also explains how a missed packet is
  recognised.
- **Misconfigured stations:** stations whose packets show a setup mistake, with what is wrong, how
  the packet reached you and when it was last heard. It flags placeholder callsigns (`NOCALL`,
  `N0CALL` and similar), positions of exactly 0°, 0°, and weather readings no sensor could produce.
- **Health:** each connection, how long it has been up, and how much it has received.
- Most active stations, busiest digipeaters, stations heard directly, longest direct contact,
  packet types and devices.

Channel use, your airtime and "heard direct" count only packets heard or sent by radio. Packets
from APRS-IS are counted as packets but take no airtime. Airtime is an estimate from packet sizes;
the TNC does not report the real figure.

## Settings

See [Configuration](configuration.md).

## Offline maps

See [Offline maps](offline-maps.md).
