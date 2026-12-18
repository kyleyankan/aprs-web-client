"""The Telegram bridge, end to end: a test TNC on one side, a fake Telegram on the other."""

import asyncio
import logging
import socket
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from app.core.config import Settings
from app.main import create_app
from app.plugins.telegram import TelegramPlugin
from app.services import aprs
from scripts.fake_telegram import FakeTelegram
from tests.api.test_integration import TncStub, eventually

TOKEN = "123456:TEST-ONLY-not-a-real-token"
CHAT = -1001


class Bridge:
    def __init__(self, client: httpx.AsyncClient, stub: TncStub, fake: FakeTelegram) -> None:
        self.client, self.stub, self.fake = client, stub, fake

    def posted(self) -> list[str]:
        return [m["text"] for m in self.fake.sent]

    async def until_posted(self, count: int, wait: float = 5) -> list[dict[str, Any]]:
        async def enough() -> bool:
            return len(self.fake.sent) >= count

        await eventually(enough, wait)
        return self.fake.sent

    async def plugin(self) -> dict[str, Any]:
        plugins = (await self.client.get("/api/plugins")).json()["plugins"]
        return next(p for p in plugins if p["name"] == "telegram")

    async def nothing_transmitted(self) -> None:
        await asyncio.sleep(0.3)
        assert self.stub.received.empty()


Start = Callable[..., Any]


@pytest.fixture
async def start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Start]:
    """start(TELEGRAM_...=value) runs the app with the plugin on and gives a Bridge."""
    for key in ("BOT_TOKEN", "CHAT_ID", "REPLIES", "ALLOWED_USERS", "API_URL", "ALERTS"):
        monkeypatch.delenv(f"TELEGRAM_{key}", raising=False)
    monkeypatch.delenv("COMEBACK_CALLS", raising=False)

    @asynccontextmanager
    async def run(
        fake: FakeTelegram | None = None, plugins: str = "telegram", **env: str
    ) -> AsyncIterator[Bridge]:
        fake = fake or FakeTelegram(TOKEN, max_wait=0.2)
        for key, value in {"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_CHAT_ID": str(CHAT), **env}.items():
            monkeypatch.setenv(key, value)
        monkeypatch.setattr(TelegramPlugin, "transport", httpx.ASGITransport(app=fake.app))
        stub = TncStub()
        server = await asyncio.start_server(stub.handle, "127.0.0.1", 0)
        settings = Settings(
            mycall="N0TEST-5",
            tnc_host="127.0.0.1",
            tnc_port=server.sockets[0].getsockname()[1],
            tnc_reconnect_seconds=0.2,
            database_url=f"sqlite+aiosqlite:///{tmp_path / 'test.db'}",
            message_retry_seconds=1,
            message_max_tries=2,
            tiles_dir=str(tmp_path / "tiles"),
            tile_autocache=False,
            plugins=plugins,
            plugins_dir=str(tmp_path / "no-plugins"),
        )
        app: FastAPI = create_app(settings)
        async with app.router.lifespan_context(app):
            await asyncio.wait_for(stub.connected.wait(), 5)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                yield Bridge(client, stub, fake)
        server.close()

    yield run


async def test_message_goes_to_telegram_and_a_reply_comes_back(start: Start) -> None:
    async with start() as b:
        await b.stub.send("W1AW-7", ":N0TEST-5 :Are you on tonight?{42")
        assert (await b.stub.next_tx()).type == "ack"
        post = (await b.until_posted(1))[0]
        assert str(post["chat"]["id"]) == str(CHAT)
        assert post["text"] == "✉️ W1AW-7 → N0TEST-5\nAre you on tonight?\n(heard on TNC)"
        # A retry of the same message is acknowledged again but posted once.
        await b.stub.send("W1AW-7", ":N0TEST-5 :Are you on tonight?{42")
        assert (await b.stub.next_tx()).type == "ack"

        # Someone in the chat replies to the post: it goes out as an APRS message to the sender.
        asked = b.fake.say(CHAT, "Yes, 8 pm", reply_to=post["message_id"])
        tx = await b.stub.next_tx()
        assert (tx.type, tx.source, tx.addressee, tx.text) == ("message", "N0TEST-5", "W1AW-7", "Yes, 8 pm")
        sent = await b.until_posted(2)
        assert sent[1]["text"] == "📡 To W1AW-7: sending…" and sent[1]["reply_to"] == asked
        assert len(sent) == 2  # the retry above posted nothing

        # The other station acknowledges: the chat is told, under the reply that asked for it.
        await b.stub.send("W1AW-7", aprs.encode_ack("N0TEST-5", tx.msgno or ""))
        sent = await b.until_posted(3)
        assert sent[2]["text"] == "✓ W1AW-7 acknowledged it." and sent[2]["reply_to"] == asked

        # A reply to our own "sending" note carries on with the same station.
        b.fake.say(CHAT, "73", reply_to=sent[1]["message_id"])
        again = await b.stub.next_tx()
        assert (again.addressee, again.text) == ("W1AW-7", "73")
        assert (await b.until_posted(4))[3]["text"] == "📡 To W1AW-7: sending…"

        state = await b.plugin()
        assert state["state"] == "running" and state["error"] == "" and state["errors"] == 0
        assert state["status"]["Bot"] == "@fake_aprs_bot" and state["status"]["Chat"] == str(CHAT)
        assert state["status"]["Posted to Telegram"] == 1 and state["status"]["Sent over APRS"] == 2
        assert TOKEN not in (await b.client.get("/api/plugins")).text
        # The messages are ordinary ones: they show in the app's own list too.
        texts = [m["text"] for m in (await b.client.get("/api/messages")).json() if m["direction"] == "out"]
        assert texts == ["Yes, 8 pm", "73"]


async def test_msg_command_and_no_ack(start: Start) -> None:
    async with start() as b:
        asked = b.fake.say(CHAT, "/msg@fake_aprs_bot w3xyz-9 Meet at the EOC")
        tx = await b.stub.next_tx()
        assert (tx.addressee, tx.text) == ("W3XYZ-9", "Meet at the EOC")
        assert (await b.until_posted(1))[0]["text"] == "📡 To W3XYZ-9: sending…"
        # Nobody acknowledges: after the retries the chat hears about that too.  The second try
        # is due after 1 s and giving up 2 s after it, but each waits for the station's next
        # 2 s tick, so this can take a little over 6 s.
        sent = await b.until_posted(2, wait=15)
        assert (
            sent[1]["text"] == "✗ No acknowledgement from W3XYZ-9 after 2 tries."
            and sent[1]["reply_to"] == asked
        )

        b.fake.say(CHAT, "/msg not-a-callsign-at-all hello")
        assert (await b.until_posted(3))[2][
            "text"
        ] == "NOT-A-CALLSIGN-AT-ALL is not a callsign. /msg starts again."
        b.fake.say(CHAT, "/help")
        assert "Reply to anything here about a station" in (await b.until_posted(4))[3]["text"]


async def test_what_is_never_transmitted(start: Start) -> None:
    async with start() as b:
        await b.stub.send("W1AW", ":N0TEST-5 :Ping{7")
        assert (await b.stub.next_tx()).type == "ack"
        post = (await b.until_posted(1))[0]["message_id"]

        b.fake.say(-555, "/msg W1AW from a stranger's chat", title="Elsewhere")  # not our chat
        b.fake.say(CHAT, "just chatting")  # not a reply, not a command
        b.fake.say(CHAT, "/weather")  # another bot's command
        b.fake.say(CHAT, "a reply to nothing of ours", reply_to=999)
        b.fake.say(CHAT, "word " * 60, reply_to=post)  # 300 characters: five APRS messages
        b.fake.say(CHAT, "Stale", reply_to=post, age_s=3600)  # sat unread for an hour
        b.fake.say(CHAT, "", reply_to=post)  # a photo or sticker: no text
        sent = await b.until_posted(4)
        await b.nothing_transmitted()
        assert [m["text"].split(":")[0] for m in sent[1:]] == ["Not sent", "Not sent", "Not sent"]
        assert "too long" in sent[1]["text"] and "take 5" in sent[1]["text"]
        assert "too old" in sent[2]["text"] and "only text" in sent[3]["text"]
        assert len(b.fake.sent) == 4
        seen = (await b.plugin())["status"]["Other chats that wrote to the bot"]
        assert seen == "-555 (Elsewhere)"

        # Transmit switched off in the app: the chat is told why, and nothing goes out.
        assert (await b.client.post("/api/tx", json={"enabled": False})).status_code == 200
        b.fake.say(CHAT, "Pong", reply_to=post)
        assert (await b.until_posted(5))[4]["text"].startswith("Not sent: ")
        await b.nothing_transmitted()


async def test_only_listed_users_may_transmit(start: Start) -> None:
    async with start(TELEGRAM_ALLOWED_USERS="42, 43") as b:
        b.fake.say(CHAT, "/msg W1AW hello", user_id=7)
        assert "may transmit" in (await b.until_posted(1))[0]["text"]
        b.fake.say(CHAT, "/msg W1AW hello", user_id=None)  # a channel post has no author
        await b.until_posted(2)
        await b.nothing_transmitted()
        b.fake.say(CHAT, "/msg W1AW hello", user_id=43)
        assert (await b.stub.next_tx()).text == "hello"
        assert (await b.plugin())["status"]["Who may transmit"] == "42, 43"


async def test_channel_posts_work_when_anyone_in_the_chat_may_transmit(start: Start) -> None:
    async with start() as b:
        b.fake.say(CHAT, "/msg W1AW from the channel", user_id=None)
        assert (await b.stub.next_tx()).text == "from the channel"


async def test_replies_off_only_posts(start: Start) -> None:
    async with start(TELEGRAM_REPLIES="false") as b:
        await b.stub.send("W1AW", ":N0TEST-5 :Ping{7")
        assert (await b.stub.next_tx()).type == "ack"
        post = (await b.until_posted(1))[0]["message_id"]
        b.fake.say(CHAT, "Pong", reply_to=post)
        await b.nothing_transmitted()
        assert b.fake.polls == 0 and len(b.fake.sent) == 1  # it never even asks Telegram for messages
        assert (await b.plugin())["status"]["Replies"] == "off"


async def test_without_a_chat_it_only_reports_who_wrote(start: Start) -> None:
    async with start(TELEGRAM_CHAT_ID="") as b:
        await b.stub.send("W1AW", ":N0TEST-5 :Ping{7")
        assert (await b.stub.next_tx()).type == "ack"
        b.fake.say(-1002003, "/msg W1AW hello", title="Shack")

        async def seen() -> bool:
            return "Other chats that wrote to the bot" in (await b.plugin())["status"]

        await eventually(seen)
        status = (await b.plugin())["status"]
        assert status["Other chats that wrote to the bot"] == "-1002003 (Shack)"
        assert status["Chat"].startswith("not set")
        await b.nothing_transmitted()
        assert b.fake.sent == []


async def test_missing_or_wrong_token(start: Start, caplog: pytest.LogCaptureFixture) -> None:
    async with start(TELEGRAM_BOT_TOKEN="") as b:
        state = await b.plugin()
        assert state["state"] == "failed" and "TELEGRAM_BOT_TOKEN" in state["error"]
    caplog.set_level(logging.INFO)
    wrong = FakeTelegram("a-different-token", max_wait=0.2)
    async with start(wrong) as b:

        async def refused() -> bool:
            return "Problem" in (await b.plugin())["status"]

        await eventually(refused)
        state = await b.plugin()
        assert state["status"]["Problem"] == "Telegram does not accept TELEGRAM_BOT_TOKEN"
        await b.stub.send("W1AW", ":N0TEST-5 :Ping{7")  # the station carries on regardless
        assert (await b.stub.next_tx()).type == "ack"
        await asyncio.sleep(0.3)
    assert TOKEN not in caplog.text  # the token is part of every request address: never logged


def test_token_is_removed_from_error_text() -> None:
    plugin = TelegramPlugin.__new__(TelegramPlugin)
    plugin.token = TOKEN
    assert plugin._clean(f"ConnectError: https://api.telegram.org/bot{TOKEN}/getMe") == (
        "ConnectError: https://api.telegram.org/bot***/getMe"
    )


async def test_alerts_are_posted_too(start: Start) -> None:
    async with start(plugins="telegram,comeback", COMEBACK_CALLS="W1AW-11") as b:
        await b.stub.send("W1AW-11", "!4007.40N/07525.93W-Balloon")
        post = (await b.until_posted(1))[0]
        assert post["text"] == (
            "🔔 W1AW-11 heard for the first time, or the first in a long while, "
            "now at 40.123, -75.432 (heard on TNC)"
        )
        assert (await b.plugin())["status"]["Alerts posted too"] == "plugins (1 so far)"
        b.fake.say(CHAT, "nice", reply_to=post["message_id"])  # a reply to an alert sends nothing
        await b.nothing_transmitted()
        assert len(b.fake.sent) == 1
        # A command as a reply to it knows which station the alert was about.
        b.fake.say(CHAT, "/who", reply_to=post["message_id"])
        who = (await b.until_posted(2))[1]["text"]
        assert who.startswith("W1AW-11: heard just now on TNC, at 40.123, -75.432") and "Balloon" in who


async def test_alerts_can_be_left_out_or_all_be_posted(start: Start) -> None:
    async with start(plugins="telegram,comeback", COMEBACK_CALLS="W1AW-11", TELEGRAM_ALERTS="none") as b:
        await b.stub.send("W1AW-11", "!4007.40N/07525.93W-Balloon")

        async def raised() -> bool:
            return bool((await b.client.get("/api/alerts")).json())

        await eventually(raised)
        await asyncio.sleep(0.3)
        assert b.fake.sent == [] and "Alerts posted too" not in (await b.plugin())["status"]
    async with start(TELEGRAM_ALERTS="all") as b:
        cfg = (await b.client.get("/api/config")).json() | {"watch_calls": "W3XYZ"}
        assert (await b.client.put("/api/config", json=cfg)).status_code == 200
        await b.stub.send("W3XYZ", "!4007.40N/07525.93W-Hello")
        assert (await b.until_posted(1))[0]["text"] == "🔔 W3XYZ heard (on your watch list)"


async def test_muted_callsigns_are_not_posted(start: Start) -> None:
    async with start() as b:
        cfg = (await b.client.get("/api/config")).json() | {"mute_calls": "W1AW*"}
        assert (await b.client.put("/api/config", json=cfg)).status_code == 200
        await b.stub.send("W1AW-7", ":N0TEST-5 :ping{11")
        await b.stub.send("W3OK", ":N0TEST-5 :Hello{12")
        posts = await b.until_posted(1)
        await asyncio.sleep(0.3)
        assert [p["text"].splitlines()[0] for p in b.fake.sent] == ["✉️ W3OK → N0TEST-5"], posts


async def test_a_reply_to_anything_about_a_station_reaches_it(start: Start) -> None:
    fake = FakeTelegram(TOKEN, max_wait=0.2)
    async with start(fake) as b:
        await b.stub.send("W1AW-7", ":N0TEST-5 :Hello{1")
        assert (await b.stub.next_tx()).type == "ack"
        post = (await b.until_posted(1))[0]
        mine = b.fake.say(CHAT, "First", reply_to=post["message_id"])
        first = await b.stub.next_tx()
        assert (first.addressee, first.text) == ("W1AW-7", "First")
        await b.until_posted(2)
        # A reply to my own earlier message carries on with the same station...
        b.fake.say(CHAT, "Second", reply_to=mine)
        second = await b.stub.next_tx()
        assert (second.addressee, second.text) == ("W1AW-7", "Second")
        # ...and so does a reply to the note that it was acknowledged.
        await b.stub.send("W1AW-7", aprs.encode_ack("N0TEST-5", first.msgno or ""))

        async def noted() -> bool:
            return any(m["text"] == "✓ W1AW-7 acknowledged it." for m in b.fake.sent)

        await eventually(noted)
        note = next(m for m in b.fake.sent if m["text"].startswith("✓"))
        b.fake.say(CHAT, "Third", reply_to=note["message_id"])
        third = await b.stub.next_tx()
        assert (third.addressee, third.text) == ("W1AW-7", "Third")
        await b.stub.send("W1AW-7", aprs.encode_ack("N0TEST-5", second.msgno or ""))
        await b.stub.send("W1AW-7", aprs.encode_ack("N0TEST-5", third.msgno or ""))

        async def all_acknowledged() -> bool:
            return sum(m["text"].startswith("✓") for m in b.fake.sent) == 3

        await eventually(all_acknowledged)  # nothing is left to retry after the restart
        posts = {m["text"].split()[0]: m["message_id"] for m in b.fake.sent}

    # After a restart the bridge remembers nothing, and reads the station off the post itself.
    async with start(fake) as b:
        for text, key in (("From the message", "✉️"), ("From my note", "📡"), ("From the ack", "✓")):
            b.fake.say(CHAT, text, reply_to=posts[key])
            tx = await b.stub.next_tx()
            assert (tx.addressee, tx.text) == ("W1AW-7", text)
        b.fake.say(CHAT, "to the help text", reply_to=999)  # not about any station
        await b.nothing_transmitted()


async def test_commands(start: Start) -> None:
    async with start(TELEGRAM_ALLOWED_USERS="7") as b:

        async def menu() -> bool:
            return bool(b.fake.commands)

        await eventually(menu)
        assert [c["command"] for c in b.fake.commands] == [
            "msg", "to", "who", "status", "mute", "block", "unmute", "cancel", "help"
        ]  # fmt: skip

        async def reply_to(text: str, **how: Any) -> str:
            before = len(b.fake.sent)
            b.fake.say(CHAT, text, **how)
            return str((await b.until_posted(before + 1))[before]["text"])

        await b.stub.send("W1AW-7", "!4007.40N/07525.93W-Portable")
        await b.stub.send("W1AW-7", ":N0TEST-5 :ping{1")
        assert (await b.stub.next_tx()).type == "ack"
        post = (await b.until_posted(1))[0]["message_id"]

        status = await reply_to("/status")
        assert status.splitlines()[:3] == ["N0TEST-5: transmit on", "TNC: connected", "Unread messages: 1"]
        assert await reply_to("/who w1aw") == "W1AW-7: heard just now on TNC, at 40.123, -75.432\n   Portable"
        assert await reply_to("/heard k9nope") == "K9NOPE has not been heard, or not for a long while."

        # Someone not on the list may not change anything or look anything up.
        assert (await reply_to("/mute", reply_to=post, user_id=8)).startswith("Not done: you are not on")
        assert (await b.client.get("/api/config")).json()["mute_calls"] == ""

        # /mute as a reply to the station's message: later ones are acked but not posted.
        assert (await reply_to("/mute", reply_to=post)).startswith("🔇 W1AW-7 is muted")
        assert (await b.client.get("/api/config")).json()["mute_calls"] == "W1AW-7"
        await b.stub.send("W1AW-7", ":N0TEST-5 :ping{2")
        assert (await b.stub.next_tx()).type == "ack"
        assert "Muted: W1AW-7" in await reply_to("/status")
        assert await reply_to("/unmute w1aw-7") == "W1AW-7 is no longer muted or blocked."
        assert (await reply_to("/block k9bad*")).startswith("🚫 K9BAD* is blocked")
        cfg = (await b.client.get("/api/config")).json()
        assert (cfg["mute_calls"], cfg["block_calls"]) == ("", "K9BAD*")
        assert "wildcard rule" in await reply_to("/unblock k9bad-7")
        assert await reply_to("/unmute K9BAD*") == "K9BAD* is no longer muted or blocked."
        assert await reply_to("/unmute") == "Nobody is muted or blocked."
        assert await reply_to("/mute k9bad!") == "K9BAD! is not a callsign. /mute starts again."
        assert await reply_to("/block n0test-5") == "That is this station."
        assert all("ping" not in m["text"] or m["message_id"] == post for m in b.fake.sent)
        await b.nothing_transmitted()


async def test_to_sends_plain_messages_in_a_private_chat(start: Start) -> None:
    async with start() as b:

        async def reply_to(text: str, **how: Any) -> str:
            before = len(b.fake.sent)
            b.fake.say(CHAT, text, **how)
            return str((await b.until_posted(before + 1))[before]["text"])

        assert (await reply_to("/to w1aw-7")).startswith("/to works only in a private chat")
        b.fake.say(CHAT, "hello group")
        await b.nothing_transmitted()

        private = {"chat_type": "private"}
        assert await reply_to("/to", **private) == "Which station should what you type here go to?"
        assert await reply_to("/cancel", **private) == "Stopped."
        said = await reply_to("/to w1aw-7", **private)
        assert said == "What you type here now goes to W1AW-7 over APRS. /to off stops that."
        assert (await b.plugin())["status"]["Plain messages go to"] == "W1AW-7"
        assert await reply_to("On my way", **private) == "📡 To W1AW-7: sending…"
        tx = await b.stub.next_tx()
        assert (tx.addressee, tx.text) == ("W1AW-7", "On my way")
        await b.stub.send("W1AW-7", aprs.encode_ack("N0TEST-5", tx.msgno or ""))
        # Asked again while it is on: the question says where things go, and offers "off".
        asked = await reply_to("/to", **private)
        assert (
            asked == "Which station should what you type here go to? It goes to W1AW-7 now; off stops that."
        )
        question = next(m for m in b.fake.sent if m["text"] == asked)
        assert question["reply_markup"]["keyboard"] == [[{"text": "W1AW-7"}, {"text": "off"}]]
        assert await reply_to("off", **private) == "Plain messages no longer go anywhere."
        done = next(m for m in b.fake.sent if m["text"] == "Plain messages no longer go anywhere.")
        assert done["reply_markup"] == {"remove_keyboard": True}  # the buttons are taken away again
        assert "Reply to anything here" in await reply_to("Anyone there?", **private)
        await b.nothing_transmitted()


async def test_a_command_without_its_callsign_or_text_is_answered_with_a_question(start: Start) -> None:
    """Telegram's "/" menu sends the bare command the moment it is tapped."""
    async with start() as b:

        async def say(text: str, **how: Any) -> dict[str, Any]:
            before = len(b.fake.sent)
            b.fake.say(CHAT, text, **how)
            return dict((await b.until_posted(before + 1))[before])

        private = {"chat_type": "private"}
        for call, n in (("W1AW-7", 1), ("W3OK", 2)):
            await b.stub.send(call, f":N0TEST-5 :Hi{{{n}")
            assert (await b.stub.next_tx()).type == "ack"
        await b.until_posted(2)

        # A private chat: the stations last heard from are buttons, and the next message answers.
        q = await say("/msg", **private)
        assert q["text"] == "Who is the message for?"
        assert q["reply_markup"]["keyboard"] == [[{"text": "W3OK"}, {"text": "W1AW-7"}]]
        assert q["reply_markup"]["input_field_placeholder"] == "Callsign"
        q = await say("W3OK", **private)  # what tapping the button sends
        assert q["text"] == "What should I send to W3OK?"
        assert q["reply_markup"] == {
            "force_reply": True, "selective": True, "input_field_placeholder": "Message for W3OK"
        }  # fmt: skip
        await b.nothing_transmitted()
        assert (await say("See you at 8", **private))["text"] == "📡 To W3OK: sending…"
        tx = await b.stub.next_tx()
        assert (tx.addressee, tx.text) == ("W3OK", "See you at 8")
        await b.stub.send("W3OK", aprs.encode_ack("N0TEST-5", tx.msgno or ""))
        await say("and nothing more", **private)  # the question is over: this is just chatter (help)
        await b.nothing_transmitted()

        # Callsign and text in one answer; a typed callsign that was not on a button.
        await say("/msg", **private)
        assert (await say("k9new-5 Welcome", **private))["text"] == "📡 To K9NEW-5: sending…"
        tx = await b.stub.next_tx()
        assert (tx.addressee, tx.text) == ("K9NEW-5", "Welcome")
        await b.stub.send("K9NEW-5", aprs.encode_ack("N0TEST-5", tx.msgno or ""))

        # /who and /mute ask too; another command, or /cancel, drops the question.
        q = await say("/who", **private)
        assert q["text"] == "Which station?" and q["reply_markup"]["keyboard"][0][0] == {"text": "K9NEW-5"}
        assert (await say("w1aw-7", **private))["text"].startswith("W1AW-7 has not been heard")
        q = await say("/mute", **private)
        assert q["text"] == "Which callsign should I mute?"
        assert q["reply_markup"]["keyboard"] == [[{"text": "W3OK"}, {"text": "W1AW-7"}]]  # senders only
        assert (await say("/status", **private))["text"].startswith("N0TEST-5: transmit on")
        await say("W1AW-7", **private)  # no longer an answer
        assert (await b.client.get("/api/config")).json()["mute_calls"] == ""
        await say("/block", **private)
        assert (await say("W1AW-7", **private))["text"].startswith("🚫 W1AW-7 is blocked")
        q = await say("/unmute", **private)
        assert q["reply_markup"]["keyboard"] == [[{"text": "W1AW-7"}]]
        assert (await say("/cancel", **private))["text"] == "Stopped."
        assert (await say("/cancel", **private))["text"] == "There was nothing to stop."
        assert (await b.client.get("/api/config")).json()["block_calls"] == "W1AW-7"

        # In a group the question opens a reply, and only a reply to it counts as the answer.
        q = await say("/msg")
        assert q["text"] == "Who is the message for?" and q["reply_markup"]["force_reply"] is True
        b.fake.say(CHAT, "W3OK")  # someone's chatter, not a reply to the question
        await b.nothing_transmitted()
        q = await say("/msg")
        q = await say("W3OK", reply_to=q["message_id"])
        assert q["text"] == "What should I send to W3OK?"
        b.fake.say(CHAT, "From the group", reply_to=q["message_id"])
        tx = await b.stub.next_tx()
        assert (tx.addressee, tx.text) == ("W3OK", "From the group")
        await b.stub.send("W3OK", aprs.encode_ack("N0TEST-5", tx.msgno or ""))
        await asyncio.sleep(0.3)
        # Someone else's reply to a question is not an answer to it.
        q = await say("/msg")
        b.fake.say(CHAT, "W3OK hijacked", reply_to=q["message_id"], user_id=8)
        await b.nothing_transmitted()


async def test_a_callsign_too_long_for_an_aprs_message_is_refused(start: Start) -> None:
    """The bridge takes a callsign of up to nine characters plus an SSID, but an APRS message
    can be addressed to nine characters in all."""
    async with start() as b:

        async def reply_to(text: str, **how: Any) -> str:
            before = len(b.fake.sent)
            b.fake.say(CHAT, text, **how)
            return str((await b.until_posted(before + 1))[before]["text"])

        assert await reply_to("/msg w1awxyz-10 hello") == "Not sent: addressee must be 1-9 characters"
        await b.nothing_transmitted()
        # Nothing was queued either, so nothing is left behind to be tried later.
        assert (await b.client.get("/api/messages")).json() == []
        assert (await b.plugin())["status"]["Sent over APRS"] == 0

        # The same through /to: every plain message to it is refused.
        private = {"chat_type": "private"}
        await reply_to("/to w1awxyz-10", **private)
        said = await reply_to("hello again", **private)
        assert said == "Not sent: addressee must be 1-9 characters"
        await b.nothing_transmitted()
        assert (await b.client.get("/api/messages")).json() == []

        # Nine characters go out, and the refusals have not stopped the station sending.
        assert await reply_to("/msg w1awxy-10 hello") == "📡 To W1AWXY-10: sending…"
        tx = await b.stub.next_tx()
        assert (tx.addressee, tx.text) == ("W1AWXY-10", "hello")
        state = await b.plugin()
        assert state["status"]["Sent over APRS"] == 1 and state["errors"] == 0


async def test_status_and_who_say_how_the_station_is_set_up_now(start: Start) -> None:
    async with start() as b:

        async def reply_to(text: str, **how: Any) -> str:
            before = len(b.fake.sent)
            b.fake.say(CHAT, text, **how)
            return str((await b.until_posted(before + 1))[before]["text"])

        async def save(**changes: Any) -> None:
            cfg = (await b.client.get("/api/config")).json() | changes
            answer = await b.client.put("/api/config", json=cfg)
            assert answer.status_code == 200, answer.text

        async def switch_tx(on: bool) -> None:
            assert (await b.client.post("/api/tx", json={"enabled": on})).status_code == 200

        def unused_port() -> int:
            with socket.socket() as s:
                s.bind(("127.0.0.1", 0))
                return int(s.getsockname()[1])

        await b.stub.send("W1AW-7", "!4007.40N/07525.93W-Portable")

        async def heard() -> bool:
            return (await b.client.get("/api/stations/W1AW-7")).status_code == 200

        await eventually(heard)
        # A second connection that is switched on but has nothing to connect to, and one that
        # is switched off.
        radio = (await b.client.get("/api/config")).json()["tncs"][0]
        internet = {"id": "is1", "kind": "aprsis", "name": "APRS-IS", "host": "127.0.0.1"}
        spare = {"id": "spare", "name": "Spare radio", "host": "127.0.0.1", "enabled": False}
        await save(
            tncs=[radio, internet | {"port": unused_port()}, spare | {"port": unused_port()}],
            mute_calls="w3loud*\nK9LOUD",
            block_calls="K9BAD",
        )
        private = {"chat_type": "private"}
        await reply_to("/to w1aw-7", **private)
        assert (await reply_to("/status", **private)).splitlines() == [
            "N0TEST-5: transmit on",
            "TNC: connected",
            "APRS-IS: NOT connected",
            "Unread messages: 0",
            "Muted: W3LOUD*, K9LOUD",
            "Blocked: K9BAD",
            "Plain messages here go to W1AW-7",
        ]
        # /unmute with no callsign offers both lists.
        await reply_to("/unmute", **private)
        assert b.fake.sent[-1]["reply_markup"]["keyboard"] == [
            [{"text": "W3LOUD*"}, {"text": "K9LOUD"}, {"text": "K9BAD"}]
        ]
        assert await reply_to("/cancel", **private) == "Stopped."

        # /who gives the distance once this station has a position of its own.
        assert await reply_to("/who w1aw") == "W1AW-7: heard just now on TNC, at 40.123, -75.432\n   Portable"
        await save(beacon_lat=40.0, beacon_lon=-75.0)
        assert await reply_to("/who w1aw") == (
            "W1AW-7: heard just now on TNC, at 40.123, -75.432 (24 mi from you)\n   Portable"
        )

        # The transmit switch, and a station with no callsign set.
        await switch_tx(False)
        assert (await reply_to("/status")).splitlines()[0] == "N0TEST-5: transmit paused"
        await save(mycall="N0CALL")
        assert (await reply_to("/status")).splitlines()[0] == "N0CALL: transmit paused"
        await switch_tx(True)
        assert (await reply_to("/status")).splitlines()[0] == "N0CALL: transmit off (no callsign set)"
        assert (await reply_to("/msg w1aw hello")).startswith("Not sent: ")
        await b.nothing_transmitted()
