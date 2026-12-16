"""A fake Telegram Bot API server, for trying the Telegram plugin without Telegram.

    python scripts/fake_telegram.py --port 8081

Point the app at it with TELEGRAM_API_URL=http://<host>:8081 and any TELEGRAM_BOT_TOKEN.  It
answers the few Bot API methods the plugin uses, and two extra addresses stand in for the
people in the chat:

    curl -X POST localhost:8081/_say -H 'content-type: application/json' \\
         -d '{"chat_id": -1001, "text": "Hello back", "reply_to": 1}'     # someone writes
    curl localhost:8081/_sent                                             # what the bot posted
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import time
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse


class FakeTelegram:
    """The state of the pretend service; ``app`` serves it over HTTP."""

    def __init__(self, token: str = "", max_wait: float = 25.0) -> None:
        self.token = token  # empty: any token is accepted
        self.max_wait = max_wait
        self.sent: list[dict[str, Any]] = []
        self.commands: list[dict[str, Any]] = []  # the bot's "/" menu  # what the bot posted
        self.updates: list[dict[str, Any]] = []  # waiting to be fetched by the bot
        self.polls = 0
        self._next_message = 1
        self._next_update = 1
        self._arrived = asyncio.Event()
        self.app = FastAPI(title="Fake Telegram")
        self.app.add_api_route("/bot{token}/{method}", self._method, methods=["GET", "POST"])
        self.app.add_api_route("/_say", self._say, methods=["POST"])
        self.app.add_api_route("/_sent", self._sent, methods=["GET"])

    # ------------------------------------------------------------ the people
    def say(
        self,
        chat_id: int,
        text: str,
        *,
        reply_to: int | None = None,
        user_id: int | None = 7,
        chat_type: str = "supergroup",
        title: str = "Shack",
        age_s: float = 0,
    ) -> int:
        """Someone writes in a chat.  ``reply_to`` is the id of a message the bot posted;
        ``user_id=None`` makes it a channel post, which has no author."""
        message: dict[str, Any] = {
            "message_id": self._next_message,
            "date": int(time.time() - age_s),
            "chat": {"id": chat_id, "type": "channel" if user_id is None else chat_type, "title": title},
            "text": text,
        }
        if user_id is not None:
            message["from"] = {"id": user_id, "is_bot": False, "first_name": "Op"}
        if reply_to is not None:
            original = next((m for m in self.sent if m["message_id"] == reply_to), None)
            message["reply_to_message"] = original or {"message_id": reply_to, "text": ""}
        self._next_message += 1
        key = "channel_post" if user_id is None else "message"
        self.updates.append({"update_id": self._next_update, key: message})
        self._next_update += 1
        self._arrived.set()
        return int(message["message_id"])

    async def _say(self, request: Request) -> dict[str, Any]:
        body = await request.json()
        chat_id, text = int(body.pop("chat_id")), str(body.pop("text"))
        return {"message_id": self.say(chat_id, text, **body)}

    async def _sent(self) -> list[dict[str, Any]]:
        return self.sent

    # --------------------------------------------------------------- the API
    async def _method(self, token: str, method: str, request: Request) -> JSONResponse:
        if self.token and token != self.token:
            return _error(401, "Unauthorized")
        raw = await request.body()
        params: dict[str, Any] = (await request.json()) if raw else dict(request.query_params)
        if method == "getMe":
            return _ok({"id": 1, "is_bot": True, "first_name": "Fake", "username": "fake_aprs_bot"})
        if method == "setMyCommands":
            self.commands = list(params.get("commands") or [])
            return _ok(True)
        if method == "getUpdates":
            return _ok(await self._get_updates(params))
        if method == "sendMessage":
            if "chat_id" not in params or not params.get("text"):
                return _error(400, "Bad Request: message text is empty")
            message = {
                "message_id": self._next_message,
                "date": int(time.time()),
                "chat": {"id": params["chat_id"]},
                "from": {"id": 1, "is_bot": True, "username": "fake_aprs_bot"},
                "text": params["text"],
                "reply_to": (params.get("reply_parameters") or {}).get("message_id"),
                "reply_markup": params.get("reply_markup"),
            }
            self._next_message += 1
            self.sent.append(message)
            print(f"bot -> {params['chat_id']}: {params['text']!r}", flush=True)
            return _ok(message)
        return _error(404, f"Not Found: method {method} is not part of this fake")

    async def _get_updates(self, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.polls += 1
        offset = params.get("offset")
        if offset is not None:
            self.updates = [u for u in self.updates if u["update_id"] >= int(offset)]
        if not self.updates:
            self._arrived.clear()
            wait = min(float(params.get("timeout") or 0), self.max_wait)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._arrived.wait(), wait)
        return list(self.updates)


def _ok(result: Any) -> JSONResponse:
    return JSONResponse({"ok": True, "result": result})


def _error(code: int, description: str) -> JSONResponse:
    return JSONResponse({"ok": False, "error_code": code, "description": description}, status_code=code)


if __name__ == "__main__":
    import uvicorn

    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, default=8081)
    ap.add_argument("--token", default="", help="accept only this bot token (default: any)")
    args = ap.parse_args()
    uvicorn.run(FakeTelegram(args.token).app, host="0.0.0.0", port=args.port, log_level="warning")
