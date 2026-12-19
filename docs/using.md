# Using the app

How to do the everyday things: read the map, send a message, check in to a net, post a bulletin,
put an object on the map. It assumes the app is running and your callsign is set, as in
[Getting started](getting-started.md).

The pictures come from a copy of the app running against the simulator that ships with it. Its
callsign is `N0TEST-1` and the stations named `SIM…` are made up.

For a description of every control on every page, see the [user guide](user-guide.md).

## Around the screen

![The header: callsign, the tabs, the bell, Sources, Beacon now, the TX switch and the connection status](images/using/header.png)

| Part | What it does |
| --- | --- |
| **Your callsign** | Top left. It reads `N0CALL` until you set one. Click it to open your own station on the Stations page. |
| **The tabs** | The pages of the app. A red number on **Messages** or **Bulletins** counts what you have not read yet. When the window is too narrow for all of them, the ones that do not fit move into a **More** menu at the end of the row. |
| **The bell** | Alerts: watched callsigns, new stations nearby, emergencies, and warnings about your own station. |
| **Sources** | Shown when you have more than one connection. Limits every page to the connections you tick. |
| **Beacon now** | Sends your position beacon straight away, after showing you the packet. See [Your own beacon](#your-own-beacon). |
| **TX** | The master transmit switch. Click it and nothing more is sent until you turn it back on. |
| **The dot** | Green: connections up. Red: none connected. Amber: one is down, or something needs a look. |

**Callsigns are links.** Wherever the app shows a callsign or an object's name as such (in the
packet log and inspector, a message thread, the bulletins, the weather and stats tables, the
station panel on the map, a digipeater in a path), it is underlined with dots: click it to open
that station on the [Stations](#stations) page, and use the browser's Back button to return.
Clicking an alert does the same. Path aliases such as `WIDE1-1`, groups and services are not links,
and a call heard only in paths or messages has no page of its own: you get a note and stay where
you are. On a phone, a tap on a packet row still opens the packet.

## The map

Everything heard with a position: stations, objects and items.

![The map with one station selected: its details on the left, its track drawn on the map](images/using/map.jpg)

- **Click a marker**, or a name in the list, to see its details: position and grid square, speed
  and heading, comment, the path its packet took, the radio or software it uses, and its recent
  packets. **Message** starts a conversation with it.
- **Hover a marker** to trace the route its last packet took to reach you.
- **The list on the left** can be searched, and the tick boxes show or hide stations, objects,
  weather stations and digipeaters.
- **Last heard**, under Layers, sets how long ago a station or object may have been heard and
  still be shown, on the map and in the list: from 30 minutes to everything, 3 hours unless you
  change it. Anything silent for longer drops off by itself, which is how an object that is no
  longer being sent (a weather warning that has ended, for one) leaves the map. Your own objects
  always stay. The choice is remembered by the browser.
- **Fit all** zooms to everything in the list.
- **Layers**, at the top left of the map, holds the basemap, the dark map, **Last heard**, the
  **Tracks** slider (where things have been, from 15 minutes back to 7 days), **Links** between
  stations and **Heard from**, which shows where your radio really hears from.
- Lines and shaded shapes are drawn by objects that describe an area: a weather watch, a road
  closure, the wind radii of a storm.

**Right-click the map** (long-press on a phone) to place an object at that spot or copy its
coordinates:

<img src="images/using/map-menu.jpg" alt="The menu from a right-click on the map: Place object here, Copy coordinates" width="440">

## Send a message

1. Open **Messages**.
2. Type the callsign, with its SSID, in **New message to callsign…** and click **Open**. To answer
   someone, click their conversation in the list.
3. Type the message in the box at the bottom and click **Send**.

![A conversation with SIM1: two messages sent and acknowledged, and three received](images/using/message-thread.png)

Your messages are on the right, the other station's on the left. The mark under each message you
send says what happened to it:

| Mark | Meaning |
| --- | --- |
| `⏳ queued` | Waiting to be sent, for example while TX is off |
| `⏳ try 1`, `⏳ try 2` … | Sent that many times, no acknowledgement yet |
| `✓ acked` | The other station acknowledged it |
| `✗ no ack` | Never acknowledged; the app has stopped trying |
| `stopped` | You stopped the retries |
| `sent` | Sent once, with no acknowledgement expected, as for a group message |

A message that is not acknowledged is sent again after 30 seconds, then at longer intervals, five
times in all (both numbers can be changed in `.env`). While it is waiting, **stop** ends the
retries:

<img src="images/using/message-retry.png" alt="A sent message marked try 2, with a stop link" width="208">

Afterwards, **resend** starts again from the beginning:

<img src="images/using/message-stopped.png" alt="A sent message marked stopped, with a resend link" width="224">

Good to know:

- **One APRS message holds 67 characters.** The counter beside Send keeps track. A longer message
  is split into several.
- **The buttons above the box** are your canned replies. Click one to put it in the box. Change
  them in Settings, under Messages.
- **The box beside Send** chooses the digipeater path for this message. With more than one
  connection that can transmit, a second box chooses which one it goes out on.
- **Never heard:** if your station has never heard the callsign you typed, the conversation says
  so and lists the SSIDs of that callsign it has heard. A message to the wrong SSID is not
  delivered.
- **Incoming messages** are acknowledged for you. The Messages tab shows a red count until you
  open the conversation, and your browser shows a notification if you allowed it and the page is
  in the background.
- **Show overheard traffic** lists messages between other stations.
- **Mute** and **Block**, at the top of a conversation, deal with a sender you would rather not
  hear from. Muted: their messages are still acknowledged and kept, without notifications or an
  unread count. Blocked: their messages are ignored, with nothing acknowledged or kept. The same
  buttons undo it, and [Settings](configuration.md#muted-and-blocked-callsigns) has both lists.

A message that is never acknowledged usually did not reach the other station, or its
acknowledgement did not reach you. [Troubleshooting](troubleshooting.md#messages-are-never-acknowledged)
has what to check.

## Nets, groups and bots

APRS has robots you use by sending them an ordinary message: weather forecasts, repeater lookups,
text messages and email, and servers that pass a message to everyone in a group. Click
**Groups & services** under the new-message box for the list:

<img src="images/using/services-list.png" alt="The Groups and services list: groups and nets, weather and information, lookups" width="376">

Pick one and the app opens a conversation with it. Above the message box you get a short
description, a link to the bot's own documentation, and buttons that fill in a command:

![A conversation with WXBOT: a description of the bot, command buttons, and a command in the box with its blank selected](images/using/service-bot.png)

Words in `<angle brackets>` are blanks. The first one is selected, ready to type over, and the app
will not send while a blank is left.

**To message a group or check in to a net,** go through the group's server, not the group's own
name. Open **Announcement groups** (ANSRVR) and use **Message a group**, which fills in `CQ`, a
blank for the group's name and a blank for your text. Sending to a group also joins it for 12
hours, and the other members' messages then reach you from their own callsigns.
[Join the #APRSThursday net](#join-the-aprsthursday-net) below follows one net from start to
finish.

If you address a message to a name with no digit in it, such as a group's name, the app does not
send it. It points out that the name does not look like a callsign (every amateur callsign
contains a digit) and offers **Message the group through ANSRVR**, which carries over what you
typed. If it really is a station, say so there and send again.

These bots live on the internet side of APRS and are run by volunteers. Your message reaches them
when an iGate hears you by radio, or directly if you have an APRS-IS connection that transmits. Any
of them may be offline.

## Join the #APRSThursday net

#APRSThursday is a weekly, worldwide check-in net held entirely by APRS message. It runs every
Thursday from 00:00 to 23:59 UTC, and you can check in at any time in that window. In the United
States it starts on Wednesday evening: 7 pm Eastern, or 8 pm during daylight saving time. The net
is managed by Michael, KC8OWL.

The net is a group named `HOTG` on the ANSRVR announcement server. You check in by sending ANSRVR
one message that starts `CQ HOTG`. It is passed to every station that checked in during the last
12 hours, and for the next 12 hours their check-ins are passed to you.

### What you need

- Your callsign set, and **TX ON**.
- A route to the internet side of APRS, where ANSRVR lives. Either of these works:
  - an iGate within radio range that hears you and passes messages both ways, or
  - an APRS-IS connection with your passcode and **Transmit** ticked
    ([Getting started](getting-started.md#aprs-is-optional)).

### Check in

1. Open **Messages**.
2. Click **Groups & services**, then **Announcement groups** (ANSRVR).
3. Click **#APRSThursday check-in**. The box fills with `CQ HOTG <message>`, with the blank
   selected.
4. Type your greeting over the blank. Where you are is a good start.
5. Click **Send**.

![The ANSRVR conversation with the check-in buttons, and a check-in typed in the box](images/using/aprsthursday-checkin.png)

Keep the whole message, `CQ HOTG` included, within 67 characters. The counter beside Send shows the
count. A longer message is split into several, and only the first would start with `CQ HOTG`.

With more than one connection that transmits, the box beside Send picks which one carries the
check-in.

### What comes back

![After a check-in: the message acknowledged, and three stations' check-ins, each in its own conversation](images/using/aprsthursday-traffic.png)

The stations in this picture are the simulator's. On a Thursday the list fills with real callsigns.

- **`✓ acked`** under your message means ANSRVR received it.
- **Other stations' check-ins** arrive as ordinary messages from each station's own callsign, with
  `N:HOTG` in front of the text. Each sender gets its own conversation in the list, and the app
  acknowledges each message for you.
- **A reply typed in one of those conversations goes to that station alone.** To speak to the whole
  net again, send another `CQ HOTG` message to ANSRVR.
- **Notices from the server itself,** such as the answer to a command, arrive in the ANSRVR
  conversation.
- **To see that yours got through,** look for it under
  [Recent check-ins](https://aprs.to/events/aprs_thursday_checkins.php) on the net's site.
  Check-ins are public.

### When you stop watching

The net asks you to leave the group when you stop monitoring, so that its traffic is no longer
sent to you. This matters most by radio: every relayed check-in is transmitted to you on your
local channel by an iGate, and your station acknowledges it on the air.

- **Leave:** in the ANSRVR conversation, click **Leave a group** and type `HOTG` over the blank, so
  the message reads `U HOTG`. Wait until your check-in shows `✓ acked` first.
- **Stay without checking in again:** click **Stay joined quietly** and type `HOTG`, which sends
  `K HOTG`. It keeps you in the group for another 12 hours without a message to everyone.
- **Do nothing:** your place in the group lapses 12 hours after your last message to it.

If you have an APRS-IS connection that transmits, choose **APRS-IS only** in the box beside Send
before you check in. The check-in then goes over the internet, and the app answers each relayed
message on the connection it arrived on.

### Other ways to take part

- **Be counted without joining the group:** open a conversation with `APRSPH` and send `HOTG`
  followed by your text, with no `CQ`. The check-in is counted in the net's log, but it is not
  passed on to the group and you are not joined to it.
- **If you type `HOTG` as the callsign,** the app does not send the message, because `HOTG` is a
  group and not a station. **Message the group through ANSRVR** moves what you typed into a
  `CQ HOTG` message to ANSRVR, ready to send.

![A conversation opened with HOTG: the app explains that it is the net's group and offers to send through ANSRVR](images/using/aprsthursday-hotg.png)

The net's own pages have more: [About #APRSThursday](https://aprs.to/v/aprs_thursday) and the
[event page](https://aprsph.net/aprsthursday/).

## Bulletins

A bulletin is a short notice to everyone in range, repeated on a schedule. The **Bulletins** tab
shows what has been heard on the left and yours on the right.

![The Bulletins page: bulletins, announcements and group bulletins heard, and the form to post one](images/using/bulletins.png)

### Reading them

| Section | What it is |
| --- | --- |
| **Bulletins** (`BLN0` to `BLN9`) | Short-lived news for everyone |
| **Announcements** (`BLNA` to `BLNZ`) | Longer-lived notices for everyone |
| **Group bulletins** (`BLN1WX` and the like) | For people following that group |

The **Heard** column shows when each was last heard and how many times. **Within** sets how far
back to look.

To follow a group, click its name with the star (☆). Once you follow any group, only the groups you
follow are shown and counted in the red number on the tab.

### Posting one

Fill in **Post a bulletin** on the right:

<img src="images/using/bulletin-post.png" alt="The Post a bulletin form: kind, line, text, how often, how many times, path and connection" width="362">

1. **Kind:** a bulletin, an announcement, or a group bulletin. A group bulletin also asks for the
   group's name, up to five letters and digits.
2. **Line:** bulletins have lines 0 to 9, read in order, so a longer notice can span several
   lines. Sending the same line again replaces it.
3. **Text:** up to 67 characters.
4. **Every (min)** and **Times:** how often to repeat it, and how many times. Leave Times empty
   to repeat it until you stop it.
5. Click **Transmit**.

Your bulletins are listed under **My bulletins**, each with how often it goes out, how many
repeats are left and when it was last sent. **Edit** puts it back in the form, **Stop** ends the
repeats and **Delete** removes it from the list.

Use bulletins for news that matters for a few hours and announcements for notices that stay true
for days. Both take airtime from everyone on the channel each time they repeat.

## Objects

An object is something you put on everyone's map: an aid station, a net's meeting place, a road
closure. The **Objects** tab creates and manages yours.

<img src="images/using/object-new.png" alt="The New object form: name, position, symbol, area, comment, how often, path and connection" width="362">

1. **Name:** up to nine characters.
2. **Position:** type it, or click **Pick on map** and then click the spot. You can also start from
   the map: right-click it and choose **Place object here**.
3. **Symbol:** pick one from the grid.
4. **Area** (optional): a circle, ellipse, box, triangle or line that the map draws at the
   position, with a size and color you choose.
5. **Comment:** up to 43 characters.
6. **Every (min)** and **Times:** how often to send it again. Leave Times empty to keep sending
   until you kill it.
7. Click **Save & transmit**.

Your objects are listed under **My objects**:

![The My objects list with one object and the buttons Map, Edit, Kill and Delete](images/using/objects.png)

| Button | What it does |
| --- | --- |
| **Map** | Shows the object on the map |
| **Edit** | Puts it back in the form. Change the position to move it, then save. |
| **Kill** | Tells other stations the object is gone. The kill is sent three times. |
| **Delete** | Removes it from your list only. Other stations keep showing it until it ages out, so kill it first. |

## Your own beacon

Your position beacon goes out by itself on the schedule you set. To send one now, click
**Beacon now** in the header (the 📶 button on a phone). It shows the exact packet and asks before
it transmits, then sends your saved beacon on the connections you chose for it. It works with the
timed beacon switched off too, as long as a position is set, and the next timed beacon is counted
from the one you just sent.

The **Beacon now** button in Settings, under My beacon, sends what is in the form instead, saved or
not. [Getting started](getting-started.md#3-your-beacon) covers setting it up.

## Stations

One page for everything the app keeps about one station, object or item. Open it from the
**Stations** tab, with **Details** in the station panel on the map, or by clicking any callsign or
object name in the app (your own callsign, top left, opens yours).

- **The list** on the left finds stations by callsign (`W1AW*` and `W1AW-?` match every SSID), or
  by words in the comment, status or device. Narrow it to stations, objects and items, weather
  stations, ones with telemetry, ones moving, or yours (any SSID of your callsign, and your
  objects), and choose how far back to look and how to sort. If a callsign you type is not in the
  list, **Look up** finds it among everything kept.
- **The details** on the right show what the station is, where it is and how far from you, its
  path and device, when it was first and last heard, how many of its packets are in the log and on
  which connection, its other SSIDs, and the objects and items it sends. Click a callsign to open
  that one.
- **Track** draws where it has been over 6 hours, 24 hours or 7 days, with the distance traveled.
  Scroll the page over the map as usual; hold Ctrl (⌘ on a Mac) and scroll to zoom it.
- **Charts** shows its weather and telemetry over the same choice of times.
- **Messages** lists every message to or from it that is kept, yours and overheard, with a link to
  your conversation. **Bulletins** and **Alerts** follow when there are any.
- **Packets** shows its newest 50. Click one to inspect it.
- **Watch** adds it to the watched callsigns in Settings, so you get an alert when it is heard.
  **Mute** quiets it, as in Messages; a blocked station shows **Unblock** instead, which asks
  first.
- **Sources** applies to the list and to the overheard messages, bulletins and packets shown.

The page shows what the app still keeps. Packets, and so tracks and charts, go back
`PACKET_RETENTION_DAYS` (7 days by default); a station not heard for `STATION_RETENTION_DAYS` (30)
is forgotten, an object after `OBJECT_RETENTION_DAYS` (7), and overheard messages after
`OVERHEARD_RETENTION_DAYS` (14). See [Configuration](configuration.md).

## Packets

A live log of everything received and sent. Arrows show the direction: down for received, up for
sent.

![The Packets page, filtered to one station, with one packet opened in the inspector on the right](images/using/packets.png)

- **Filter** narrows the list to a callsign, a packet type or any text.
- **Pause** holds the list still while you read.
- **Click a row** to inspect it: the raw packet, the decoded fields, the radio or software that
  sent it, each hop of the path and whether it was used, and the route with its length.
  **Show route on map** draws that route. Click the sender's or a digipeater's callsign instead to
  open it on the Stations page.

## Weather

The **Weather** tab lists every weather station heard, nearest first.

![The Weather page: a table of weather stations with temperature, humidity, pressure, wind and rain](images/using/weather.png)

Click a station's name to open it on the [Stations](#stations) page, with its current readings and
graphs from 6 hours to 7 days. Click its marker on the map for the same readings and graphs of the
last 24 hours:

<img src="images/using/weather-station.png" alt="A weather station's details: current readings, then temperature, wind and pressure graphs" width="300">

The **Units** box picks miles, °F, mph and inches, or kilometers, °C, km/h and mm. It also sets the
distance unit on every other page, and it is remembered in that browser.

## Stats

How busy the channel is and how your station is doing.

![The top of the Stats page: connection, channel use, airtime, packets heard and sent, and two charts](images/using/stats.png)

- **The boxes along the top** give the last 24 hours at a glance: connections, how full the radio
  channel is, your own share of airtime, packets heard and sent, and how many of your messages
  were acknowledged. **Window** changes the period.
- **Who hears me** lists the digipeaters and iGates that passed your packets on. It is the best
  check that you are getting out.
- **Heard by radio** shows what each radio received and what it missed, by distance.
- **Health** shows each connection, how long it has been up and what it has received.

The [user guide](user-guide.md#stats) explains each section.

## Alerts and warnings

The bell collects alerts. A red number on it counts the new ones.

<img src="images/using/alerts.png" alt="The Alerts list open under the bell, with one alert" width="348">

You choose what to be told about in Settings, under Alerts: callsigns on your watch list, any new
station within a distance, and emergency beacons. Click an alert to open its station on the
Stations page; a warning about your own station opens Stats.

The app also watches your own station and warns you when a connection is up but something is
wrong: a radio has gone quiet, or nobody is repeating you.

![A warning strip under the header: Nobody is repeating you](images/using/warning.png)

**Details** opens the Stats page. **Hide** puts the warning away until the problem clears and
comes back. [When something needs a look](user-guide.md#when-something-needs-a-look) explains when
each warning appears.

## More than one connection

With several connections, such as two radios, or a radio and APRS-IS, the app listens on all of
them and handles a packet heard on more than one only once.

Each message and bulletin then says where it came from: "heard on VHF", or "heard on VHF, APRS-IS"
when more than one connection heard it. Your own messages say which connection sent them.

**Sources** limits every page to the connections you tick:

<img src="images/using/sources.png" alt="The Sources menu with two connections, TNC and APRS-IS, and Show all" width="228">

Messages sent to you, and your own, always show, whichever connection heard them.

When more than one connection can transmit, the forms for messages, bulletins, objects and your
beacon each get a **Send on** choice: all of them, or just one.

## Stopping all transmissions

Click **TX ON** in the header. It changes to **TX OFF** and nothing more is sent: no beacon,
messages, acknowledgements, objects or bulletins. What was queued waits. Click it again, and
confirm, to carry on.

## On a phone

Open the same address on a phone. The tabs move to the bottom, and **More** holds Stations,
Packets, Weather, Stats, Settings, Plugins and Offline maps.

<p>
<img src="images/using/phone-map.jpg" alt="The map on a phone, with the tabs along the bottom" width="300">
<img src="images/using/phone-messages.png" alt="A conversation on a phone" width="300">
</p>

- On the map, the station list is a drawer: tap the bar at the bottom of the map to pull it up.
  **Layers** opens the map options.
- Long-press the map for the menu that a right-click gives on a computer.
- In Messages, **Back** returns from a conversation to the list.

## A screen that is left on

**Display mode**, under Layers, shows only the map, full screen. Add `#display` to the address
(`http://your-server:8000/#display`) to open straight into it. Press Esc, or **Exit**, to leave.
