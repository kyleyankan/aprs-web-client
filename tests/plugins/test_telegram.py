"""The Telegram bridge, end to end: a test TNC on one side, a fake Telegram on the other."""

import asyncio
import logging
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

    async def until_posted(self, count: int) -> list[dict[str, Any]]:
        async def enough() -> bool:
            return len(self.fake.sent) >= count

        await eventually(enough)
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
        # Nobody acknowledges: after the retries the chat hears about that too.
        sent = await b.until_posted(2)
        assert (
            sent[1]["text"] == "✗ No acknowledgement from W3XYZ-9 after 2 tries."
            and sent[1]["reply_to"] == asked
        )

        b.fake.say(CHAT, "/msg nobody")
        assert (await b.until_posted(3))[2]["text"] == "Use: /msg CALLSIGN text"
        b.fake.say(CHAT, "/help")
        assert "Reply to a message" in (await b.until_posted(4))[3]["text"]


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
        assert (await b.plugin())["status"]["Alerts posted too"] == "comeback (1 so far)"
        b.fake.say(CHAT, "nice", reply_to=post["message_id"])  # a reply to an alert sends nothing
        await b.nothing_transmitted()
        assert len(b.fake.sent) == 1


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
