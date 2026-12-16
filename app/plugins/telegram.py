"""Telegram bridge: APRS messages for this station go to a Telegram chat, and a reply written
there goes back out as an APRS message.

Settings (environment variables):

    TELEGRAM_BOT_TOKEN      the bot's token from @BotFather (a secret)
    TELEGRAM_CHAT_ID        the chat, group or channel to post in: a number, or @channelname
    TELEGRAM_REPLIES        "false" to only post, never transmit (default: true)
    TELEGRAM_ALLOWED_USERS  Telegram user ids allowed to transmit, separated by commas
                            (default: anyone who can write in the chat)
    TELEGRAM_ALERTS         which of the app's alerts to post too, by kind, separated by commas:
                            comeback, emergency, watch, range, quiet, unheard; "all"; or "none"
                            (default: comeback)
    TELEGRAM_API_URL        another Bot API server (default: https://api.telegram.org)

With a token but no chat id, the plugin only watches for chats that write to the bot and shows
their ids on the Settings page, which is how you find the number to put in TELEGRAM_CHAT_ID.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import OrderedDict
from typing import Any, ClassVar

import httpx

from app.plugins.base import Plugin, PluginError
from app.services import aprs
from app.services.station import TxDisabled
from app.services.tnc import TncNotConnected

POLL_S = 25  # how long Telegram holds a getUpdates call open
MAX_AGE_S = 600  # a Telegram message older than this is not transmitted (it waited while we were down)
MAX_PARTS = 3  # the most APRS messages one Telegram message may turn into
SEND_TRIES = 3
TRACK = 200  # sent messages we still report an acknowledgement for

_CALL = re.compile(r"^[A-Z0-9]{1,9}(-[A-Z0-9]{1,2})?$")
# The first line of what we post, which is how a reply finds the station to answer.
_HEADER = re.compile(r"^(?:✉️ (?P<src>\S+) → \S+|📡 To (?P<to>[A-Z0-9-]+):)")
_COMMAND = re.compile(r"^/(?P<cmd>[a-z]+)(?:@\w+)?(?:\s+(?P<rest>.*))?$", re.DOTALL)
HELP = (
    "Reply to a message I posted to answer that station over APRS.\n"
    "/msg CALLSIGN text: send a new message.\n"
    "APRS carries 67 characters per message; longer text is split, up to "
    f"{MAX_PARTS} messages."
)


class TelegramError(RuntimeError):
    def __init__(self, text: str, code: int = 0, retry_after: float = 0) -> None:
        super().__init__(text)
        self.code = code
        self.retry_after = retry_after


class TelegramPlugin(Plugin):
    name = "telegram"
    title = "Telegram bridge"
    description = "Posts messages sent to you in a Telegram chat; reply there to answer over APRS."

    # Tests swap this for a transport that talks to an in-process fake instead of the internet.
    transport: ClassVar[httpx.AsyncBaseTransport | None] = None

    async def start(self) -> None:
        self.token = self.ctx.setting("bot_token")
        if not self.token:
            raise PluginError("set TELEGRAM_BOT_TOKEN to your bot's token from @BotFather")
        self.chat = self.ctx.setting("chat_id")
        self.replies = self.ctx.flag("replies", True)
        self.alert_kinds = {
            k for k in re.split(r"[,\s]+", self.ctx.setting("alerts", "comeback").lower()) if k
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

    async def _post(self, chat: Any, text: str, reply_to: int | None = None) -> dict[str, Any] | None:
        """Send text to a chat, trying a few times.  None when it could not be sent."""
        params: dict[str, Any] = {
            "chat_id": chat,
            "text": text,
            "link_preview_options": {"is_disabled": True},
        }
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
        if m["direction"] != "in" or not self.chat or not self.first_time("message", m["id"]):
            return
        heard = self.ctx.connection_names(m.get("via"))
        text = f"✉️ {m['source']} → {m['addressee']}\n{m['text']}" + (f"\n(heard on {heard})" if heard else "")
        if await self._post(self.chat, text) is not None:
            self.forwarded += 1

    async def on_alert(self, a: dict[str, Any]) -> None:
        """An alert from the bell (a watched callsign back on the air, an emergency)."""
        if not self.chat or not ({a.get("kind"), "all"} & self.alert_kinds):
            return
        if self.first_time("alert", a["id"]) and await self._post(self.chat, f"🔔 {a['text']}") is not None:
            self.alerts_posted += 1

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
            await self._post(chat, outcome, reply_to)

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

        async def answer(text: str) -> None:
            await self._post(chat_id, text, msg_id)

        text = (post.get("text") or "").strip()
        replied = post.get("reply_to_message") or {}
        command = _COMMAND.match(text) if text.startswith("/") else None
        target = ""
        if command:
            cmd, rest = command["cmd"], (command["rest"] or "").strip()
            if cmd in ("start", "help"):
                await answer(HELP)
                return
            if cmd != "msg":
                return  # someone else's command
            target, _, text = rest.partition(" ")
            target = target.upper()
            if not _CALL.match(target) or not text.strip():
                await answer("Use: /msg CALLSIGN text")
                return
        elif replied:
            header = _HEADER.match(replied.get("text") or "")
            if header is None:
                return  # a reply to something that is not one of our posts
            target = header["src"] or header["to"]
        else:
            if chat.get("type") == "private":
                await answer(HELP)
            return
        if self.allowed and sender.get("id") not in self.allowed:
            await answer("Not sent: you are not on this bridge's list of people who may transmit.")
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
        note = "" if len(sent) == 1 else f" in {len(sent)} messages"
        await answer(f"📡 To {target}: sending{note}…")
