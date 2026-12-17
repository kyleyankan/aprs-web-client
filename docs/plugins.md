# Plugins

A plugin is an add-on that reacts to what the station hears and can send messages. Six ship with
the app, and you can [write your own](#writing-a-plugin):

| Plugin | `PLUGINS=` | What it does |
|---|---|---|
| [Telegram bridge](#telegram-bridge) | `telegram` | Posts your messages and alerts in a Telegram chat; replies go back over APRS. |
| [Comeback alerts](#comeback-alerts) | `comeback` | A callsign you follow is heard again after a long silence. |
| [Digipeater watch](#digipeater-watch) | `digiwatch` | A digipeater your radios rely on has gone silent. |
| [Noise and coverage watch](#noise-and-coverage-watch) | `coverage` | A radio hears clearly less than is usual for the time of day. |
| [Daily digest](#daily-digest) | `digest` | A summary of the last 24 hours, once a day. |
| [Unusual packets](#unusual-packets) | `unusual` | A station sends something out of the ordinary: an odd path, a balloon, a record distance. |

Plugins are off until you switch them on.

## Switching a plugin on

1. Name it in `.env`, with any others separated by commas:

   ```
   PLUGINS=telegram
   ```

2. Add the plugin's own settings to `.env`. They are variables that start with the plugin's name,
   such as `TELEGRAM_CHAT_ID`.
3. Restart the app:

   ```bash
   docker compose up -d
   ```

The **Plugins** page lists every plugin the app found, whether it is running, what it reports
about itself, and the reason when one could not start.

Every plugin is marked there with what it needs of the internet:

| Mark | Meaning | Built-in plugins |
|---|---|---|
| 🌐 needs internet | Does nothing without a connection. A line says what it uses it for. | Telegram bridge |
| 🌐 uses internet | Does more with a connection, and still works without one. | Comeback alerts |
| 📻 no internet needed | Works on a station that has no internet at all. | Digipeater watch, Noise and coverage watch, Daily digest, Unusual packets |
| ❔ internet use not stated | The plugin does not say, so the app does not start it. | |

The daily digest itself needs no internet; reading it in Telegram goes through the Telegram
bridge, which does.

A plugin that fails does not take the station down: the failure is logged, counted on that page,
and the rest of the app carries on.

## Telegram bridge

Messages sent to your callsign are posted in a Telegram chat, group or channel. Reply to one there
and the reply goes back to that station as an APRS message.

**Needs internet:** the app talks to Telegram's servers. While the station is offline nothing is
posted and nothing written in the chat is received; messages still arrive in the app as usual, and
the bridge picks up again by itself when the connection is back.

```
✉️ W1AW-7 → N0CALL
Are you on tonight?
(heard on VHF)
```

### Setting it up

1. In Telegram, talk to **@BotFather**, send `/newbot` and follow it. It gives you a token that
   looks like `123456789:AA...`. Treat it as a password.
2. Put the bot where you want the messages:
   - **Just you:** open a chat with the bot and press **Start**.
   - **A group:** add the bot to the group.
   - **A channel:** add the bot as an administrator, with permission to post.
3. In `.env`, switch the plugin on with the token and no chat yet:

   ```
   PLUGINS=telegram
   TELEGRAM_BOT_TOKEN=123456789:AA...
   ```

4. Restart the app, then write anything to the bot in that chat (in a group, write `/help@yourbot`).
5. Open the **Plugins** page. The chat appears under "Other chats that wrote to the bot" with
   its id, a number such as `-1001234567890`. Add it to `.env` and restart once more:

   ```
   TELEGRAM_CHAT_ID=-1001234567890
   ```

The page then shows the bot's name, the chat, and counts of what has gone each way.

### Settings

| Variable | Default | Meaning |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | none | The bot's token from @BotFather. Required. |
| `TELEGRAM_CHAT_ID` | none | Where to post: the chat's id, or `@channelname` for a public channel. Without it nothing is posted or transmitted; the plugin only lists the chats that write to the bot. |
| `TELEGRAM_REPLIES` | `true` | `false` makes the bridge one-way: it posts, and never transmits. |
| `TELEGRAM_ALLOWED_USERS` | anyone in the chat | Telegram user ids allowed to transmit, separated by commas. |
| `TELEGRAM_ALERTS` | `plugins` | Which of the bell's alerts are posted too, separated by commas. `plugins` posts every alert a plugin raises (`comeback`, `digiwatch`, `coverage`, `digest`, `unusual`, your own). You can name kinds instead: those, or the app's own `emergency`, `watch`, `range`, `quiet`, `unheard`. `all` posts every one, `none` posts none. |
| `TELEGRAM_API_URL` | `https://api.telegram.org` | Another Bot API server, if you run your own. |

### Using it

- **Answer a station:** reply to the message the bot posted. The bot notes "📡 To W1AW-7:
  sending…", and later tells you whether the station acknowledged it.
- **Carry on:** a reply to anything in the chat about a station goes to that station: its
  message, the bot's "sending…" and "acknowledged" notes, or your own earlier message to it.
- **Start a conversation:** `/msg`. The bot asks who the message is for, then what it should
  say. `/msg CALLSIGN text` does it in one go.
- **Just type:** in a private chat with the bot, `/to` picks a station, and everything you type
  next goes to it with no reply needed. `/to off` stops it, and a restart of the app stops it too.

**Commands ask for what they need.** Telegram's "/" menu sends a command the moment you tap it,
with nothing after it. So a command sent on its own is answered with a question, "Which
station?", and your next message is the answer. In a private chat the stations you last
exchanged messages with are offered as buttons; in a group Telegram opens a reply to the
question, and only that reply counts. A question waits five minutes; `/cancel`, or any other
command, drops it. You can still type the callsign after the command to skip the question.

| Command | What it does |
|---|---|
| `/msg CALLSIGN text` | Sends a new message. |
| `/to CALLSIGN` | Plain messages go to that station from now on. `/to off` stops. Private chats only. |
| `/who CALLSIGN` | When and where a station was last heard, and on which connection. `W1AW` also finds `W1AW-9`. |
| `/status` | The transmit switch, each connection, unread messages, and who is muted or blocked. |
| `/mute CALLSIGN` | [Mutes](configuration.md#muted-and-blocked-callsigns) it: still acknowledged and kept, no longer posted in the chat. |
| `/block CALLSIGN` | Blocks it: its messages are ignored and not acknowledged. |
| `/unmute CALLSIGN` | Takes it off both lists. |
| `/cancel` | Drops a question the bot asked. |
| `/help` | Shows this in the chat. |

`/who`, `/mute`, `/block` and `/unmute` need no callsign when you send them as a reply: they act
on the station of the post you reply to, an alert included. A plain reply to an alert sends
nothing: it is taken as a remark, not a message for that station.

The commands also appear in Telegram's "/" menu. In a group, write `/msg@yourbot CALLSIGN text`,
or make the bot an administrator: Telegram only shows a bot the group's commands addressed to it
and the replies to its own messages.

What you send from Telegram is an ordinary message: it shows on the Messages page, is retried
until it is acknowledged, and follows the transmit switch in the header.

The bridge refuses, and says so in the chat, when:

- the text needs more than 3 APRS messages (67 characters each);
- the Telegram message is more than 10 minutes old, which happens when it waited while the app
  was down;
- it has no text (a photo, a sticker);
- transmit is off, or no callsign is set;
- the writer is not in `TELEGRAM_ALLOWED_USERS`. That list covers every command but `/help`, the
  ones that only look something up included.

Anything from a chat other than `TELEGRAM_CHAT_ID` is ignored.

### Before you switch replies on

- **It transmits under your callsign.** Whoever can write in the chat can put text on the air,
  and you are the licensee responsible for it. Keep the chat to yourself, list the people allowed
  in `TELEGRAM_ALLOWED_USERS`, or set `TELEGRAM_REPLIES=false`. In a channel, posts carry no
  author, so `TELEGRAM_ALLOWED_USERS` turns channel posts away.
- **Telegram sees the messages.** They pass through Telegram's servers. APRS messages are public
  on the air anyway, but they are no longer only on your own machine.
- **One reader per bot.** Telegram hands a bot's incoming messages to a single program. If
  something else uses the same bot, make a second bot for this.
- **It needs the internet.** While Telegram can't be reached, a message is tried three times and
  then dropped from the bridge. It is still on the Messages page.

## Comeback alerts

Tells you when a callsign you follow is heard again after a long silence. It is made for balloons,
which drop out of range for days and turn up anywhere in the world.

**Uses internet:** hearing a callsign from anywhere takes an APRS-IS connection. Without one the
plugin still works, for what your own radios hear.

```
PLUGINS=comeback
```

**Which callsigns:** the watch list in **Settings**, so you can add and remove them from the page
without a restart, plus any in `COMEBACK_CALLS`. `*` stands for anything: `KD2ABC*` follows every
SSID of that callsign.

**What it does:**

- It remembers when each one was last heard, by any connection. When one is heard again after
  24 hours or more of silence, an alert goes on the bell:
  "W1AW-11 is back after 3 days 5 h: last heard Dec 13 00:39 UTC, now at 40.200, -75.460
  (heard on APRS-IS)".
- The first time a followed callsign is ever heard is an alert too. The app forgets stations it
  has not heard for `STATION_RETENTION_DAYS` (30), so a return after longer than that reads as a
  first time.
- With the Telegram bridge on, the alert is posted in your chat as well (`TELEGRAM_ALERTS`).
- **It widens the APRS-IS filter.** Your APRS-IS connections normally ask for an area around you,
  which a balloon over another continent is not in. The plugin adds the followed callsigns to that
  request, so their packets arrive from anywhere. The connections log in again whenever the list
  changes. Stations heard this way show on the map and in the lists like any other.
- A pattern with fewer than 4 characters before its `*`, such as `K3*`, is followed only within
  your usual coverage and is not asked of APRS-IS: it would bring in every such station on earth.

The **Plugins** page shows who is being followed, who is silent now and for how long, who has
never been heard, and exactly what was added to the APRS-IS filter.

| Variable | Default | Meaning |
|---|---|---|
| `COMEBACK_CALLS` | none | More callsigns to follow, separated by commas. |
| `COMEBACK_WATCH_LIST` | `true` | `false` leaves the Settings watch list out. |
| `COMEBACK_AFTER_HOURS` | `24` | How long a callsign must have been silent. |
| `COMEBACK_FIRST` | `true` | `false` says nothing the first time a callsign is heard. |
| `COMEBACK_APRSIS` | `true` | `false` leaves the APRS-IS filter alone. |

The watch list has its own alert, "heard (on your watch list)", at most every half hour while a
station is being heard. That one stays on the bell; only the comeback is posted to Telegram unless
you add `watch` to `TELEGRAM_ALERTS`.

## Digipeater watch

Tells you when a digipeater your radios rely on has gone silent, and when it is back. It is the
opposite of a comeback alert. A digipeater that drops out explains a thin map before you start
suspecting your own antenna; one that everybody else still hears points at your station.

```
PLUGINS=digiwatch
```

**Which digipeaters:** the ones that repeat the most of what your radios hear, picked from the
heard log every hour (up to 5, each with at least 20 packets repeated to you this month and
last), plus any in `DIGIWATCH_CALLS`. On a new install the heard log needs a few days before
there is anything to pick.

**What counts as heard:** one of your radios received a transmission from the digipeater itself,
either its own beacon or somebody's packet it repeated and put its callsign on. Copies that came
through APRS-IS do not count.

**What it does:**

- After 6 hours without hearing one, an alert goes on the bell: "W3DIGI-1 has not been heard by
  your radios for 6 h (last on Dec 16 at 08:12 UTC)". When it is heard again: "W3DIGI-1 is back:
  your radios hear it again after 9 h".
- It says nothing while your radios hear nothing at all. That is a radio problem, and the app
  has its own warning for it.
- One that was already silent when the app started is shown on the **Plugins** page and not
  announced a second time.

| Variable | Default | Meaning |
|---|---|---|
| `DIGIWATCH_CALLS` | none | Callsigns to watch, separated by commas. |
| `DIGIWATCH_AUTO` | `true` | `false` watches only `DIGIWATCH_CALLS`. |
| `DIGIWATCH_TOP` | `5` | How many digipeaters are picked from the heard log. |
| `DIGIWATCH_AFTER_HOURS` | `6` | How long one must be silent before the alert. |

## Noise and coverage watch

Tells you when a radio hears clearly less than is usual for the time of day. Local noise, a
failing antenna or a wet feedline rarely silence a receiver: they shrink what it hears. This
plugin notices the shrinking.

```
PLUGINS=coverage
```

**How it judges:** every 15 minutes it counts, for each radio, the packets and stations heard in
the last 3 hours and how many of those stations were heard directly (not through a digipeater).
It compares them with the same 3 hours on each earlier day in the packet log, and takes the
middle value as "usual". It always compares like with like: afternoons with afternoons, nights
with nights.

**What it does:**

- Fewer than half the usual packets: "VHF is hearing less than usual: 41 packets from 9 stations
  in the last 3 h, where about 130 from 22 is usual at this time of day."
- The usual number of packets, but fewer than half the usual stations heard directly: "VHF is
  hearing fewer stations directly than usual". Digipeaters are still getting through and weaker
  direct signals are not, which is what a raised noise floor looks like.
- One alert when it drops and one when it is back to usual. Nothing in between.
- The **Plugins** page shows the current numbers for every radio, what is usual, and the farthest
  station heard directly in the window.

**When it stays quiet:** until there are 3 earlier days to compare with; for 3 hours after a
radio connects; at times of day when fewer than 20 packets are usual; and while the app's own
"gone quiet" warning is up for that radio (that one fires at a tenth of the usual level; this
plugin fires at half).

A busy event nearby raises "usual" for a few days and a quiet holiday can look like a fault.
Raise or lower `COVERAGE_BELOW_PERCENT` if it cries wolf or sleeps through trouble.

| Variable | Default | Meaning |
|---|---|---|
| `COVERAGE_WINDOW_HOURS` | `3` | How many hours are judged at a time (0.5 to 12). |
| `COVERAGE_BELOW_PERCENT` | `50` | Alert below this share of the usual level. |
| `COVERAGE_MIN_USUAL` | `20` | Packets that must be usual in the window before it is judged. |
| `COVERAGE_CONNECTIONS` | all radios | Radios to watch, by name or id, separated by commas. |
| `COVERAGE_UNITS` | miles | `km` for distances in km. |

## Daily digest

Once a day, a summary of the last 24 hours. A one-line version goes on the bell. With the
Telegram bridge on, the whole of it is posted in your chat:

```
📊 N0CALL-1 daily digest · Wed Dec 16
Heard 4,812 packets from 163 stations (+6% on the day before)
VHF 2,950 (61 stations) · LoRa 212 (9 stations) · APRS-IS 1,650 (118 stations)
New stations: 7 (W1AW-9, N0CALL-7, KD2ABC-11, W3XYZ, K2DEF-5 and 2 more)
Farthest heard directly: W3XYZ, 74 mi on VHF
Messages: 3 received, 1 sent
Transmitted 312 packets
Alerts: 2 comeback, 1 coverage
No trouble showing now.
```

```
PLUGINS=digest,telegram
```

- "Farthest heard directly" needs your station's position (the beacon position in **Settings**)
  and counts only stations a radio heard without a digipeater.
- "Trouble now" lists connections that are down and the app's own warnings (a radio gone quiet,
  nobody repeating you).
- If the app was restarting when the digest was due, it is sent when the app is back, up to 3
  hours late. It is never sent twice for one morning.

| Variable | Default | Meaning |
|---|---|---|
| `DIGEST_AT` | `08:00` | When to send it, as `HH:MM`. |
| `DIGEST_TZ` | the `TZ` variable, else UTC | The time zone `DIGEST_AT` is in, such as `America/New_York`. |
| `DIGEST_UNITS` | miles | `km` for distances in km. |

## Unusual packets

Tells you when a station sends something out of the ordinary. Most of what a radio hears is the
same few hundred stations doing the same thing every few minutes; this plugin picks out the
packet that is not like the others.

```
PLUGINS=unusual
```

**What counts as unusual:**

| Check | What sets it off | The alert reads |
|---|---|---|
| `flying` | A station above 10,000 ft or faster than 150 mph. | "W1AW-11 is at 45,000 ft and moving at 35 mph: a balloon or an aircraft" |
| `far` | A radio hears a station directly, with no digipeater, from at least 50 miles and at least a tenth farther than any other station in the last 7 days. | "W1AW was heard directly from 88 mi away, farther than any other station in the last 7 days (W3XYZ at 79 mi)" |
| `path` | A path asking for 3 hops or more, one that is not valid or went out of use long ago (`RELAY`, `WIDE`, `TRACE`), or a packet repeated 5 times or more on its way to you. | "W1AW asks for 7 hops (WIDE7-7); 2 is the usual limit" |
| `jump` | Two positions within half an hour that are 50 miles or more apart and would take over 600 mph. | "W1AW-9 jumped 138 mi in 10 min: a bad position, or two stations using one callsign" |
| `type` | A kind of packet rarely sent: raw GPS or weather-station data, a query to every station, experimental data, or (twice in a day) text that is no APRS packet at all. | "W1AW sends text that is not an APRS packet of any kind: …" |
| `broken` | Three packets from one station in a day that cannot be read. | "W1AW keeps sending packets that cannot be read (invalid uncompressed position): …" |
| `busy` | 20 packets from one station within ten minutes, heard on a radio. | "W1AW sent 20 packets in 10 min" |

**What keeps it quiet:**

- **It is news once.** A station that sends the same odd thing every half hour is announced the
  first time, and again only after it has stopped for 7 days.
- **It learns your station first.** At start it reads the packet log of the last 7 days, so
  what stations around you already do is not announced when you switch the plugin on or restart
  the app. The **Plugins** page shows how many packets it learned from.
- **One damaged packet is nothing.** Packets get damaged on the air every day, so a packet that
  cannot be read counts only when the same station keeps sending them, and a callsign that is
  itself damaged is ignored.
- **Never more than 6 alerts an hour.** What is over that is counted on the **Plugins** page and
  not announced.
- A position of 0°, 0° (a GPS with no fix) is common and is not announced.
- Muted and blocked callsigns raise no alert. Your own packets are never looked at.

It looks at what your radios hear. `UNUSUAL_APRSIS=true` adds everything that arrives from
APRS-IS, which is far more traffic and several times the alerts; the `far` and `busy` checks
stay with the radios either way. The `far` check needs your own position (Settings → My beacon).

With the Telegram bridge on, the alert is posted in your chat with the packet itself below it.

| Variable | Default | Meaning |
|---|---|---|
| `UNUSUAL_SKIP` | none | Checks to leave out, separated by commas, by the names in the table above. |
| `UNUSUAL_APRSIS` | `false` | `true` looks at packets from APRS-IS as well as the radios. |
| `UNUSUAL_DAYS` | `7` | How long an oddity from a station is remembered, and how far back the log is read at start. The log itself goes back no further than `PACKET_RETENTION_DAYS`. |
| `UNUSUAL_ALTITUDE_FT` | `10000` | `flying` from this altitude. |
| `UNUSUAL_SPEED_MPH` | `150` | `flying` from this speed. |
| `UNUSUAL_BURST` | `20` | `busy` from this many packets in ten minutes. |
| `UNUSUAL_MAX_PER_HOUR` | `6` | Never more alerts than this in an hour. |
| `UNUSUAL_UNITS` | miles | `km` for distances, speeds and altitudes in metric. |

## Writing a plugin

A plugin is a Python class in a file of its own. Put the file in the `plugins/` folder next to
`docker-compose.yml`, name the plugin in `PLUGINS=`, and restart. A file or folder whose name
starts with `_` or `.` is skipped, so helpers can sit alongside. A plugin in the folder replaces a
built-in one of the same name.

A plugin runs inside the app with everything the app can do, transmitting included. Only install
ones you trust.

This one writes every bulletin it hears to the log, and thanks anyone who sends the word "ping":

```python
# plugins/ping.py
from app.plugins import Plugin, PluginError


class Ping(Plugin):
    name = "ping"                       # goes in PLUGINS=, and prefixes the settings
    title = "Ping"
    description = "Answers 'ping', and logs bulletins."
    internet = ""                       # required: what it uses the internet for; "" = nothing

    async def start(self):
        self.answer = self.ctx.setting("answer", "pong")   # the variable PING_ANSWER
        if len(self.answer) > 67:
            raise PluginError("PING_ANSWER is longer than an APRS message")
        self.answered = 0

    async def on_message(self, m):
        if m["direction"] != "in" or not self.first_time("message", m["id"]):
            return
        if m["text"].strip().lower() == "ping":
            await self.ctx.send_message(m["source"], self.answer)
            self.answered += 1

    async def on_bulletin(self, b):
        if not b["local"] and self.first_time("bulletin", (b["id"], b["text"])):
            self.log.info("Bulletin %s from %s: %s", b["bln_id"], b["source"], b["text"])

    def status(self):
        return {"Answered": self.answered}
```

### What a plugin can define

| Attribute | What it is |
|---|---|
| `name` | The plugin's id: what goes in `PLUGINS=`, and the prefix of its settings. Lower-case letters, digits and `_`. |
| `title`, `description` | What the Plugins page calls it, and a line about what it does. |
| `internet` | **Required.** A sentence on what the plugin uses the internet for, or `""` when it uses none. The Plugins page shows the mark and the sentence, so someone running a station with no internet knows what will not work. A plugin that leaves it out is not started, and the page says why. |
| `internet_required` | Only for a plugin that uses the internet: set it to `False` when the plugin still does part of its job offline; the page then says "uses internet". |

Every method is optional.

| Method | When it is called |
|---|---|
| `async start()` | Once, as the app starts. Read settings here. Raise `PluginError("why")` to stay off with that reason on the Plugins page. Keep it quick. |
| `async run()` | A background job for as long as the app runs, such as polling a service. If it raises it is started again after a pause that grows from 5 seconds to 5 minutes. Returning ends it. |
| `async stop()` | Once, as the app shuts down. |
| `async on_<event>(data)` | For each live event of that name: see below. |
| `async on_event(event, data)` | Every event. The default calls `on_<event>`; override it to see them all. |
| `status()` | A few `{"label": value}` facts for the Plugins page. Never include secrets. |

### Events

Events are the same ones the web page receives. `data` is a dictionary; treat it as read-only.

| Event | When | Main fields |
|---|---|---|
| `message` | A message arrives, is sent, or changes | `id`, `ts`, `direction` (`in` for you, `ovh` overheard, `out` yours), `source`, `addressee`, `text`, `msgno`, `status`, `tries`, `via` |
| `bulletin` | A bulletin is heard, heard again, or one of yours changes | `id`, `source`, `bln_id`, `group`, `text`, `first_heard`, `last_heard`, `heard_count`, `local`, `via` |
| `station` | A station or object is heard or changes | `name`, `kind`, `lat`, `lon`, `symbol_table`, `symbol_code`, `comment`, `status`, `path`, `last_heard`, `heard_on` |
| `packet` | Every packet received or sent | `id`, `ts`, `direction` (`rx`, `tx`), `source`, `dest`, `path`, `info`, `ptype`, `via`, `duplicate` |
| `alert` | Something for the bell: a watched station, an emergency, a quiet radio, or one a plugin raised | `id`, `ts`, `kind`, `station`, `text` |
| `status` | Connections go up or down, transmit is switched | `mycall`, `tx_enabled`, `tx_paused`, `tncs` |
| `config` | Settings were saved | the settings |
| `object`, `object_deleted`, `bulletin_deleted` | Your own objects and bulletins change | the object or bulletin, or its `id` |

An event repeats when the thing it describes changes. A `message` event comes again when the
message is acknowledged or a second radio hears it, and a `bulletin` event each time it is heard.
To act once, ask `self.first_time(kind, id)`: it is true the first time and false after.

Times are text in ISO 8601 form, in UTC. `via` holds the ids of the connections involved, such as
`tnc1,is1`; `self.ctx.connection_names(via)` turns it into the names you gave them.

### What the app gives a plugin

| | |
|---|---|
| `self.ctx.setting("key", "default")` | The plugin's setting: the variable `<NAME>_<KEY>` from `.env`. |
| `self.ctx.flag("key", False)` | The same, read as on or off (`true`, `yes`, `on`, `1`). |
| `await self.ctx.send_message(to, text)` | Sends an APRS message as the Messages page does: queued, retried, split when long. Returns the queued messages. Raises `TxDisabled` while transmit is off and `AprsError` for text that can't be sent. |
| `await self.ctx.alert(station, text, detail="")` | Puts an alert on the bell. `station` is the callsign a click on it opens. Its kind is the plugin's name; other plugins see it as an `alert` event, which is how the Telegram bridge posts it. `text` is cut at 255 characters; `detail` is a longer version that rides along in the event (the Telegram bridge posts it instead of `text`) and is not kept. |
| `await self.ctx.add_aprsis_filter(terms)` | Asks the APRS-IS connections for more than their usual area, in [APRS-IS filter](https://www.aprs-is.net/javAPRSFilter.aspx) terms such as `b/W1AW-11`. It replaces what the plugin asked for before, and the connections log in again when it changes. |
| `await self.ctx.find_stations("W1AW*")` | The stations and objects the app knows whose name or sender matches, in the shape of the `station` event. |
| `await self.ctx.set_quiet(call, how)` | Mutes a callsign (`"mute"`), blocks it (`"block"`) or takes it off both lists (`"none"`), as the buttons on a conversation do. |
| `self.ctx.is_muted(call)` | Whether the operator has muted or blocked that callsign. A plugin that passes messages on should leave those out; the Telegram bridge does. |
| `self.ctx.mycall` | The station's callsign. |
| `self.ctx.connection_names(via)` | Connection ids as their names. |
| `self.log` | A logger; its lines appear in `docker compose logs web`. |
| `self.first_time(kind, id)` | True once per `(kind, id)`. |
| `self.ctx.station` | The running station itself, for anything else. This is the app's inside, and it can change between versions. |

### Rules of the road

- **Never block.** Everything runs on the app's one event loop, which also talks to the radio.
  Use `await asyncio.sleep()` and async libraries (`httpx` is installed); a `time.sleep()` or a
  plain `requests` call stalls the whole station.
- **Events come one at a time**, in order, per plugin. A handler that takes long delays only its
  own plugin; one that takes more than a minute is abandoned and counted as an error. A plugin
  more than 1000 events behind loses the newest ones, and the Plugins page says so.
- **Errors are contained.** An exception in a handler is logged and counted, and the next event
  is still delivered.
- **Think before transmitting.** Anything a plugin sends goes on the air under your callsign. Never
  answer automated traffic with more traffic, and act on a message once.
- **Keep secrets out of logs and `status()`.** Read them with `self.ctx.setting()`.

### Trying a plugin without a radio

Run a second copy of the app against `scripts/fake_tnc.py`, as in
[Development](development.md#testing-by-hand-without-transmitting), with your plugin in its
`plugins/` folder. For the Telegram bridge, `scripts/fake_telegram.py` stands in for Telegram:
point `TELEGRAM_API_URL` at it, then write as a person in the chat with its `/_say` address and
read what the bot posted from `/_sent`.

The plugin page is also available to programs, as `GET /api/plugins`.
