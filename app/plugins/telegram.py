"""Telegram bridge: APRS messages for this station go to a Telegram chat, and a reply written
there goes back out as an APRS message.

Settings (environment variables):

    TELEGRAM_BOT_TOKEN      the bot's token from @BotFather (a secret)
    TELEGRAM_CHAT_ID        the chat, group or channel to post in: a number, or @channelname
    TELEGRAM_REPLIES        "false" to only post, never transmit (default: true)
    TELEGRAM_ALLOWED_USERS  Telegram user ids allowed to transmit, separated by commas
                            (default: anyone who can write in the chat)
    TELEGRAM_ALERTS         which of the app's alerts to post too, separated by commas: "plugins"
                            (every alert a plugin raises: comeback, digest, coverage,
                            digiwatch, your own), a kind by name (those, or the app's own:
                            emergency, watch, range, quiet, unheard), "all", or "none"
                            (default: plugins)
    TELEGRAM_API_URL        another Bot API server (default: https://api.telegram.org)

With a token but no chat id, the plugin only watches for chats that write to the bot and shows
their ids on the Plugins page, which is how you find the number to put in TELEGRAM_CHAT_ID.

In the chat: a reply to anything about a station (its message, the bridge's notes on a message
sent to it, your own earlier message to it) goes to that station.  Commands:
/msg, /to, /who, /status, /mute, /block, /unmute, /cancel, /help.  A command sent without its
callsign or text, as Telegram's "/" menu sends it, is answered with a question.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any, ClassVar, NamedTuple

import httpx
from sqlalchemy import func, select

from app.models import Message
from app.plugins.base import Plugin, PluginError
from app.services import aprs
from app.services.packet_info import haversine_km
from app.services.station import TxDisabled
from app.services.tnc import TncNotConnected

POLL_S = 25  # how long Telegram holds a getUpdates call open
MAX_AGE_S = 600  # a Telegram message older than this is not transmitted (it waited while we were down)
MAX_PARTS = 3  # the most APRS messages one Telegram message may turn into
SEND_TRIES = 3
TRACK = 200  # sent messages we still report an acknowledgement for

APP_ALERTS = {"emergency", "watch", "range", "quiet", "unheard"}  # raised by the app, not a plugin
REMEMBER = 500  # posts in the chat we remember the station of, for replies
ASK_S = 300  # how long a question we asked waits for its answer
SUGGEST = 6  # callsigns offered as buttons under a question

_CALL = re.compile(r"^[A-Z0-9]{1,9}(-[A-Z0-9]{1,2})?$")
_PATTERN = re.compile(r"^[A-Z0-9*-]{1,12}$")  # a callsign, or one with * as a wildcard
# The first line of what we post names the station it is about, which is how a reply finds the
# station to answer even after a restart has emptied the bridge's memory of the chat.
_ABOUT = re.compile(
    r"^(?:✉️ (?P<src>\S+) → \S+"
    r"|📡 To (?P<to>[A-Z0-9-]+):"
    r"|[✓✗] (?P<ack>[A-Z0-9-]+) (?:acknowledged|rejected) it"
    r"|✗ No acknowledgement from (?P<noack>[A-Z0-9-]+) )"
)
_COMMAND = re.compile(r"^/(?P<cmd>[a-z]+)(?:@\w+)?(?:\s+(?P<rest>.*))?$", re.DOTALL)
# What the bot answers to, with the line Telegram shows for each in its "/" menu.
COMMANDS = {
    "msg": "Send a message: I ask who to, then what",
    "to": "Pick a station; what you type next goes to it",
    "who": "When and where a station was last heard",
    "status": "Connections, the transmit switch and unread messages",
    "mute": "Stop posting a station's messages here",
    "block": "Ignore a station's messages altogether",
    "unmute": "Take a station off the muted and blocked lists",
    "cancel": "Stop a question I asked",
    "help": "What I can do",
}
ALIASES = {"heard": "who", "unblock": "unmute"}
HELP = (
    "Reply to anything here about a station to message it over APRS: its message, my notes "
    "about one you sent, or your own earlier message.\n"
    "/msg: send a new message. I ask who to and what; or write /msg CALLSIGN text in one go.\n"
    "/to: pick a station, and what you type next goes to it with no reply needed; /to off "
    "stops. Private chats only.\n"
    "/who: when and where a station was last heard.\n"
    "/status: connections, the transmit switch, unread messages.\n"
    "/mute, /block, /unmute: I ask which callsign, or send one as a reply to that station's "
    "message. A callsign can follow any of these commands directly.\n"
    "/who and /mute also work as a reply to an alert; a plain reply to an alert sends nothing.\n"
    "/cancel stops a question I asked.\n"
    f"APRS carries {aprs.MAX_MESSAGE_TEXT} characters per message; longer text is split, up to "
    f"{MAX_PARTS} messages."
)


class Asking(NamedTuple):
    """A question the bot put to someone, waiting for their next message."""

    cmd: str  # the command the answer completes
    prefix: str  # what of it we already have (the callsign, when asking for the text)
    prompt: int  # the Telegram message that asked
    until: float  # time.monotonic() after which the answer is no longer expected
    keyboard: bool  # buttons were shown, to be taken away again


def ago(when: datetime) -> str:
    minutes = int((datetime.now(UTC) - when).total_seconds() // 60)
    if minutes < 1:
        return "just now"
    if minutes < 90:
        return f"{minutes} min ago"
    return f"{minutes // 60} h ago" if minutes < 48 * 60 else f"{minutes // 1440} days ago"


class TelegramError(RuntimeError):
    def __init__(self, text: str, code: int = 0, retry_after: float = 0) -> None:
        super().__init__(text)
        self.code = code
        self.retry_after = retry_after


class TelegramPlugin(Plugin):
    name = "telegram"
    title = "Telegram bridge"
    description = "Posts messages sent to you in a Telegram chat; reply there to answer over APRS."
    internet = (
        "Talks to Telegram's servers. While the station has no internet nothing is posted to the "
        "chat and nothing written there is received; messages still arrive in the app as usual."
    )

    # Tests swap this for a transport that talks to an in-process fake instead of the internet.
    transport: ClassVar[httpx.AsyncBaseTransport | None] = None

    async def start(self) -> None:
        self.token = self.ctx.setting("bot_token")
        if not self.token:
            raise PluginError("set TELEGRAM_BOT_TOKEN to your bot's token from @BotFather")
        self.chat = self.ctx.setting("chat_id")
        self.replies = self.ctx.flag("replies", True)
        self.alert_kinds = {
            k for k in re.split(r"[,\s]+", self.ctx.setting("alerts", "plugins").lower()) if k
        }
        self.alert_kinds.discard("none")
        try:
            self.allowed = {int(u) for u in self.ctx.setting("allowed_users").split(",") if u.strip()}
        except ValueError as exc:
            raise PluginError("TELEGRAM_ALLOWED_USERS must be numbers separated by commas") from exc
        base = self.ctx.setting("api_url", "https://api.telegram.org").rstrip("/")
        # httpx logs every request's address at INFO, and for a bot the address holds the token.
        logging.getLogger("httpx").setLevel(logging.WARNING)
        self.http = httpx.AsyncClient(
            base_url=f"{base}/bot{self.token}/",
            timeout=httpx.Timeout(POLL_S + 15, connect=10),
            transport=self.transport,
        )
        self.bot = ""
        self.offset: int | None = None  # the next Telegram update we want
        self.forwarded = 0
        self.alerts_posted = 0
        self.transmitted = 0
        self.problem = ""
        self.seen_chats: OrderedDict[str, str] = OrderedDict()  # chats that wrote to the bot but aren't ours
        # APRS message row id -> (chat id, Telegram message id) of the request that caused it.
        self.pending: OrderedDict[int, tuple[Any, int]] = OrderedDict()
        # Telegram message id -> the station that post is about, so a reply to it finds the station.
        self.about: OrderedDict[int, str] = OrderedDict()
        self.current = ""  # /to CALLSIGN: where plain messages in a private chat go
        self.alert_posts: set[int] = set()  # alerts we posted: a plain reply to one sends nothing
        self.asking: dict[tuple[Any, Any], Asking] = {}  # (chat id, user id) -> our open question

    async def stop(self) -> None:
        await self.http.aclose()

    def status(self) -> dict[str, Any]:
        out: dict[str, Any] = {"Bot": f"@{self.bot}" if self.bot else "not reached yet"}
        if self.chat:
            out["Chat"] = self.chat
            out["Posted to Telegram"] = self.forwarded
            if self.alert_kinds:
                out["Alerts posted too"] = (
                    f"{', '.join(sorted(self.alert_kinds))} ({self.alerts_posted} so far)"
                )
            out["Replies"] = "sent over APRS" if self.replies else "off"
            if self.replies:
                out["Sent over APRS"] = self.transmitted
                if self.current:
                    out["Plain messages go to"] = self.current
                out["Who may transmit"] = (
                    ", ".join(str(u) for u in sorted(self.allowed)) if self.allowed else "anyone in the chat"
                )
        else:
            out["Chat"] = "not set: write to the bot, then put the id shown here in TELEGRAM_CHAT_ID"
        if self.seen_chats:
            out["Other chats that wrote to the bot"] = "; ".join(
                f"{i} ({t})" for i, t in self.seen_chats.items()
            )
        if self.problem:
            out["Problem"] = self.problem
        return out

    # ----------------------------------------------------------- Telegram API
    def _clean(self, text: str) -> str:
        """Error text with the token taken out: it is part of every request address."""
        return text.replace(self.token, "***")

    async def _api(self, method: str, **params: Any) -> Any:
        try:
            resp = await self.http.post(method, json=params)
            body = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise TelegramError(
                self._clean(f"Telegram could not be reached: {type(exc).__name__}: {exc}")
            ) from None
        if not isinstance(body, dict) or not body.get("ok"):
            body = body if isinstance(body, dict) else {}
            retry = float((body.get("parameters") or {}).get("retry_after") or 0)
            raise TelegramError(
                self._clean(f"Telegram refused {method}: {body.get('description') or resp.status_code}"),
                int(body.get("error_code") or resp.status_code),
                retry,
            )
        return body["result"]

    async def _post(
        self, chat: Any, text: str, reply_to: int | None = None, markup: dict[str, Any] | None = None
    ) -> dict[str, Any] | None:
        """Send text to a chat, trying a few times.  None when it could not be sent."""
        params: dict[str, Any] = {
            "chat_id": chat,
            "text": text,
            "link_preview_options": {"is_disabled": True},
        }
        if markup:
            params["reply_markup"] = markup
        if reply_to is not None:
            params["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
        for attempt in range(SEND_TRIES):
            try:
                result: dict[str, Any] = await self._api("sendMessage", **params)
                self.problem = ""
                return result
            except TelegramError as exc:
                self.problem = str(exc)
                if 400 <= exc.code < 500 and exc.code != 429:
                    break  # wrong chat, bot removed, bad token: trying again won't help
                if attempt < SEND_TRIES - 1:
                    await asyncio.sleep(min(exc.retry_after or 2 * (attempt + 1), 15))
        self.log.warning("Could not post to Telegram: %s", self.problem)
        return None

    # ------------------------------------------------------- APRS -> Telegram
    async def on_message(self, m: dict[str, Any]) -> None:
        if m["direction"] == "out":
            await self._report_outcome(m)
            return
        if m["direction"] != "in" or not self.chat or self.ctx.is_muted(m["source"]):
            return  # muted and blocked senders stay out of the chat too
        if not self.first_time("message", m["id"]):
            return
        heard = self.ctx.connection_names(m.get("via"))
        text = f"✉️ {m['source']} → {m['addressee']}\n{m['text']}" + (f"\n(heard on {heard})" if heard else "")
        posted = await self._post(self.chat, text)
        if posted is not None:
            self.forwarded += 1
            self._remember(posted, m["source"])

    async def on_alert(self, a: dict[str, Any]) -> None:
        """An alert from the bell (a watched callsign back on the air, an emergency)."""
        kind = str(a.get("kind") or "")
        wanted = {kind, "all"} & self.alert_kinds or (
            "plugins" in self.alert_kinds and kind not in APP_ALERTS
        )
        if not self.chat or not wanted or not self.first_time("alert", a["id"]):
            return
        # A plugin may send a longer version along for us (the daily digest does).
        posted = await self._post(self.chat, str(a.get("detail") or f"🔔 {a['text']}"))
        if posted is not None:
            self.alerts_posted += 1
            self._remember(posted, str(a.get("station") or ""))
            self.alert_posts.add(int(posted.get("message_id") or 0))
            if len(self.alert_posts) > REMEMBER:
                self.alert_posts = set(sorted(self.alert_posts)[-REMEMBER // 2 :])

    def _remember(self, posted: dict[str, Any] | None, call: str) -> None:
        """Note which station a post in the chat is about."""
        call = call.upper()
        if posted is None or not _CALL.match(call) or call == self.ctx.mycall:
            return
        self.about[int(posted.get("message_id") or 0)] = call
        while len(self.about) > REMEMBER:
            self.about.popitem(last=False)

    def _station_of(self, post: dict[str, Any]) -> str:
        """The station a post in the chat is about, or ""."""
        known = self.about.get(int(post.get("message_id") or 0))
        if known:
            return known
        found = _ABOUT.match(post.get("text") or "")
        call = next((g for g in found.groups() if g), "") if found else ""
        return call if _CALL.match(call) else ""

    async def _report_outcome(self, m: dict[str, Any]) -> None:
        """Tell the chat how a message it asked for ended: acknowledged or not."""
        if m["id"] not in self.pending or m["status"] == "pending":
            return
        chat, reply_to = self.pending.pop(m["id"])  # "sent" (a group message, no ack expected) ends it too
        outcome = {
            "acked": f"✓ {m['addressee']} acknowledged it.",
            "rejected": f"✗ {m['addressee']} rejected it.",
            "failed": f"✗ No acknowledgement from {m['addressee']} after {m['tries']} tries.",
            "cancelled": "Stopped before it was acknowledged.",
        }.get(m["status"])
        if outcome:
            self._remember(await self._post(chat, outcome, reply_to), m["addressee"])

    # ------------------------------------------------------- Telegram -> APRS
    async def run(self) -> None:
        pause = 5.0
        while True:
            try:
                if not self.bot:
                    me = await self._api("getMe")
                    self.bot = str(me.get("username") or me.get("first_name") or "bot")
                    self.log.info(
                        "Telegram bot @%s is connected%s", self.bot, "" if self.chat else "; no chat set yet"
                    )
                    if self.chat and self.replies:
                        # The "/" menu in the chat.  Nothing depends on it.
                        menu = [{"command": c, "description": d} for c, d in COMMANDS.items()]
                        with contextlib.suppress(TelegramError):
                            await self._api("setMyCommands", commands=menu)
                if self.chat and not self.replies:
                    self.problem = ""
                    return  # only posting: nothing to listen for
                await self._poll()
                self.problem, pause = "", 5.0
            except TelegramError as exc:
                # Expected trouble (no internet, a bad token) is retried here, quietly, instead
                # of being reported as a crash each time.
                if exc.code == 409:
                    self.problem = (
                        "another program is reading this bot's messages; a bot can have only one reader"
                    )
                elif exc.code in (401, 404):
                    self.problem = "Telegram does not accept TELEGRAM_BOT_TOKEN"
                else:
                    self.problem = str(exc)
                self.log.warning("Telegram: %s; trying again in %.0f s", self.problem, pause)
                await asyncio.sleep(exc.retry_after or pause)
                pause = min(pause * 2, 300.0)

    async def _poll(self) -> None:
        """One long wait for new Telegram messages, and handling whatever came."""
        params: dict[str, Any] = {"timeout": POLL_S, "allowed_updates": ["message", "channel_post"]}
        if self.offset is not None:
            params["offset"] = self.offset
        for update in await self._api("getUpdates", **params):
            # Move on before handling it, so a failure can never make us transmit it twice.
            self.offset = int(update["update_id"]) + 1
            post = update.get("message") or update.get("channel_post")
            if isinstance(post, dict):
                await self._incoming(post)

    def _is_our_chat(self, chat: dict[str, Any]) -> bool:
        if str(chat.get("id")) == self.chat:
            return True
        username = chat.get("username")
        return bool(username) and self.chat.lower() == f"@{username}".lower()

    async def _incoming(self, post: dict[str, Any]) -> None:
        chat = post.get("chat") or {}
        sender = post.get("from") or {}
        if not self._is_our_chat(chat):
            ident = str(chat.get("id"))
            if ident not in self.seen_chats:
                self.log.info("A Telegram chat that is not TELEGRAM_CHAT_ID wrote to the bot: id %s", ident)
            self.seen_chats[ident] = str(
                chat.get("title") or chat.get("username") or chat.get("type") or "chat"
            )[:40]
            while len(self.seen_chats) > 5:
                self.seen_chats.popitem(last=False)
            return
        if sender.get("is_bot") or not self.replies:
            return
        chat_id, msg_id = chat["id"], int(post["message_id"])
        private = chat.get("type") == "private"

        key = (chat_id, sender.get("id"))
        # Whatever they write next ends a question we asked them, answered or not.
        asked = self.asking.pop(key, None)
        if asked is not None and time.monotonic() > asked.until:
            asked = None
        buttons_up = asked is not None and asked.keyboard

        async def answer(text: str, about: str = "") -> None:
            nonlocal buttons_up
            markup = {"remove_keyboard": True} if buttons_up else None  # take our buttons away again
            buttons_up = False
            self._remember(await self._post(chat_id, text, msg_id, markup), about)

        async def ask(
            cmd: str, prefix: str, question: str, hint: str, options: list[str] | None = None
        ) -> None:
            """Put a question; their next message completes ``cmd``.  In a private chat the
            options are buttons to tap.  Elsewhere Telegram opens a reply to the question,
            which is the only thing a bot in a group is sure to be shown."""
            markup: dict[str, Any]
            if private and options:
                rows = [options[i : i + 3] for i in range(0, len(options), 3)]
                markup = {
                    "keyboard": [[{"text": o} for o in row] for row in rows],
                    "one_time_keyboard": True,
                    "resize_keyboard": True,
                    "input_field_placeholder": hint,
                }
            else:
                markup = {"force_reply": True, "selective": True, "input_field_placeholder": hint}
            posted = await self._post(chat_id, question, msg_id, markup)
            if posted is not None:
                # Buttons from an earlier question may still be up (typed, not tapped, answer).
                shown = bool(private and options) or buttons_up
                self.asking[key] = Asking(
                    cmd, prefix, int(posted.get("message_id") or 0), time.monotonic() + ASK_S, shown
                )
                while len(self.asking) > 50:
                    self.asking.pop(next(iter(self.asking)))

        text = (post.get("text") or "").strip()
        replied = post.get("reply_to_message") or {}
        about = self._station_of(replied) if replied else ""
        command = _COMMAND.match(text) if text.startswith("/") else None
        cmd = ALIASES.get(command["cmd"], command["cmd"]) if command else ""
        rest = (command["rest"] or "").strip() if command else ""
        if cmd in ("start", "help"):
            await answer(HELP)
            return
        if cmd == "cancel":
            await answer("Stopped." if asked else "There was nothing to stop.")
            return
        if cmd and cmd not in COMMANDS:
            return  # someone else's command
        if asked is not None and not cmd and text:
            # The answer to our question: a reply to it, or in a private chat simply what they
            # wrote next.
            to_question = int(replied.get("message_id") or 0) == asked.prompt
            if to_question or (private and not replied):
                cmd, rest, about = asked.cmd, f"{asked.prefix} {text}".strip(), ""
        # Without a command, the station is the one the replied-to post is about, or the one
        # chosen with /to.
        # A plain reply to an alert is a remark about it, not a message for that station.
        remark = not cmd and int(replied.get("message_id") or 0) in self.alert_posts
        target = ("" if remark else about) or (self.current if private else "")
        if not cmd and not target:
            if private and not replied:
                await answer(HELP)
            return  # chatter in a group, or a reply to something that is not about a station
        if self.allowed and sender.get("id") not in self.allowed:
            await answer(
                "Not sent: you are not on this bridge's list of people who may transmit."
                if cmd in ("", "msg")
                else "Not done: you are not on this bridge's list of people who may use it."
            )
            return
        if cmd == "msg":
            target, _, text = rest.partition(" ")
            target, text = target.upper() or about, text.strip()
            if not target:
                await ask("msg", "", "Who is the message for?", "Callsign", await self._recent())
                return
            if not _CALL.match(target):
                await answer(f"{target} is not a callsign. /msg starts again.")
                return
            if not text:
                await ask("msg", target, f"What should I send to {target}?", f"Message for {target}")
                return
        elif cmd:
            await self._command(cmd, rest, about, private, answer, ask)
            return
        if not text:
            await answer("Not sent: only text can go over APRS.")
            return
        if time.time() - float(post.get("date") or 0) > MAX_AGE_S:
            await answer("Not sent: this arrived while the bridge was offline and is now too old.")
            return
        parts = aprs.split_text(text)
        if len(parts) > MAX_PARTS:
            await answer(
                f"Not sent: too long. APRS carries {aprs.MAX_MESSAGE_TEXT} characters per message "
                f"and this would take {len(parts)}; the most is {MAX_PARTS}."
            )
            return
        try:
            sent = await self.ctx.send_message(target, text)
        except (TxDisabled, TncNotConnected, aprs.AprsError) as exc:
            await answer(f"Not sent: {exc}")
            return
        self.transmitted += len(sent)
        for m in sent:
            self.pending[m["id"]] = (chat_id, msg_id)
        while len(self.pending) > TRACK:
            self.pending.popitem(last=False)
        self._remember(post, target)  # a reply to your own message carries on with that station
        note = "" if len(sent) == 1 else f" in {len(sent)} messages"
        await answer(f"📡 To {target}: sending{note}…", target)

    # --------------------------------------------------------------- commands
    async def _command(
        self,
        cmd: str,
        rest: str,
        about: str,
        private: bool,
        answer: Callable[..., Awaitable[None]],
        ask: Callable[..., Awaitable[None]],
    ) -> None:
        """Everything but /msg.  ``about`` is the station of the post this one replies to."""
        arg = rest.split()[0].upper() if rest else ""
        if cmd == "status":
            await answer(await self._status_text())
            return
        if cmd == "to":
            if not private:
                await answer(
                    "/to works only in a private chat with me. Here, reply to a message or use /msg."
                )
            elif arg in ("OFF", "NONE", "STOP"):
                self.current = ""
                await answer("Plain messages no longer go anywhere.")
            elif not (arg or about):
                now = f" It goes to {self.current} now; off stops that." if self.current else ""
                options = await self._recent() + (["off"] if self.current else [])
                await ask(
                    "to", "", f"Which station should what you type here go to?{now}", "Callsign", options
                )
            elif not _CALL.match(arg or about):
                await answer(f"{arg or about} is not a callsign. /to starts again.")
            else:
                self.current = arg or about
                await answer(
                    f"What you type here now goes to {self.current} over APRS. /to off stops that.",
                    self.current,
                )
            return
        call = arg or about
        if not call:
            cfg = self.ctx.station.cfg
            if cmd == "unmute":
                listed = [*cfg.mute_calls.splitlines(), *cfg.block_calls.splitlines()]
                if not listed:
                    await answer("Nobody is muted or blocked.")
                    return
                await ask(cmd, "", "Which callsign should come off the lists?", "Callsign", listed[:9])
            elif cmd == "who":
                await ask(cmd, "", "Which station?", "Callsign", await self._recent())
            else:
                senders = [c for c in await self._recent(incoming=True) if not self.ctx.is_muted(c)]
                await ask(cmd, "", f"Which callsign should I {cmd}?", "Callsign", senders)
            return
        if not _PATTERN.match(call):
            await answer(f"{call} is not a callsign. /{cmd} starts again.")
            return
        if cmd == "who":
            await answer(await self._who_text(call), call)
            return
        if call == self.ctx.mycall:
            await answer("That is this station.")
            return
        try:
            await self.ctx.set_quiet(call, {"mute": "mute", "block": "block"}.get(cmd, "none"))
        except ValueError:
            await answer(f"Not done: {call} is not a callsign the lists accept.")
            return
        if cmd == "mute":
            await answer(
                f"🔇 {call} is muted: its messages are still acknowledged and kept, but no longer "
                f"posted here. /unmute {call} undoes it."
            )
        elif cmd == "block":
            await answer(
                f"🚫 {call} is blocked: its messages are ignored and not acknowledged. "
                f"/unmute {call} undoes it."
            )
        elif self.ctx.is_muted(call):
            await answer(f"{call} is off the lists, but a wildcard rule in Settings still covers it.")
        else:
            await answer(f"{call} is no longer muted or blocked.")

    async def _recent(self, incoming: bool = False) -> list[str]:
        """The stations messages were last exchanged with (or only received from), newest first:
        the callsigns offered as buttons under a question."""
        station = self.ctx.station
        directions = ("in",) if incoming else ("in", "out")
        async with station.sm() as s:
            q = select(Message.direction, Message.source, Message.addressee)
            q = q.where(Message.direction.in_(directions)).order_by(Message.ts.desc()).limit(300)
            rows = (await s.execute(q)).all()
        calls: list[str] = []
        for direction, source, addressee in rows:
            call = (addressee if direction == "out" else source).upper()
            known = call in calls or call == station.mycall or call in station.cfg.groups
            if _CALL.match(call) and not known:
                calls.append(call)
        return calls[:SUGGEST]

    async def _status_text(self) -> str:
        station = self.ctx.station
        st = station.status()
        switch = "on" if st["tx_enabled"] else "paused" if st["tx_paused"] else "off (no callsign set)"
        lines = [f"{st['mycall']}: transmit {switch}"]
        for t in st["tncs"]:
            if t["enabled"]:
                lines.append(f"{t['name']}: {'connected' if t['connected'] else 'NOT connected'}")
        async with station.sm() as s:
            unread = select(func.count()).where(Message.direction == "in", Message.read.is_(False))
            lines.append(f"Unread messages: {(await s.execute(unread)).scalar_one()}")
        for label, patterns in (("Muted", station.cfg.mute_calls), ("Blocked", station.cfg.block_calls)):
            if patterns:
                lines.append(f"{label}: {', '.join(patterns.splitlines())}")
        if self.current:
            lines.append(f"Plain messages here go to {self.current}")
        return "\n".join(lines)

    async def _who_text(self, call: str) -> str:
        # "W1AW" also finds W1AW-9 and the like.
        patterns = [call] if "-" in call or "*" in call else [call, f"{call}-*"]
        found = await self.ctx.find_stations(*patterns)
        if not found:
            return f"{call} has not been heard, or not for a long while."
        found.sort(key=lambda st: st["last_heard"], reverse=True)
        cfg = self.ctx.station.cfg
        lines = []
        for st in found[:5]:
            when = datetime.fromisoformat(st["last_heard"])
            line = f"{st['name']}: heard {ago(when if when.tzinfo else when.replace(tzinfo=UTC))}"
            on = self.ctx.connection_names(",".join(st.get("heard_on") or {}))
            line += f" on {on}" if on else ""
            if st.get("lat") is not None and st.get("lon") is not None:
                line += f", at {st['lat']:.3f}, {st['lon']:.3f}"
                if cfg.beacon_lat is not None and cfg.beacon_lon is not None:
                    km = haversine_km(cfg.beacon_lat, cfg.beacon_lon, st["lat"], st["lon"])
                    line += f" ({km * 0.621371:.0f} mi from you)"
            if st.get("comment"):
                line += f"\n   {st['comment'][:80]}"
            lines.append(line)
        if len(found) > 5:
            lines.append(f"… and {len(found) - 5} more")
        return "\n".join(lines)
