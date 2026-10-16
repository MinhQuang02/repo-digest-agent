"""A Telegram Bot API stand-in for the chat service (respx).

Tests script updates (messages that mention the bot, commands, replies, the bot
being added); ``getUpdates`` returns those at or after the requested offset, as
Telegram does. Sent and edited messages are recorded with the ids Telegram would
give them.
"""

import json
from datetime import datetime
from typing import Any

import httpx
import respx

from repo_digest.telegram.client import API_URL

BOT_ID = 777
BOT_USERNAME = "repo_digest_bot"
ALICE_ID, BOB_ID = 501, 502
ALICE: dict[str, Any] = {
    "id": ALICE_ID,
    "is_bot": False,
    "first_name": "Alice",
    "username": "alice",
}
BOB: dict[str, Any] = {"id": BOB_ID, "is_bot": False, "first_name": "Bob", "username": "bob"}


class FakeTelegram:
    def __init__(self, router: respx.MockRouter, token: str) -> None:
        self.base = f"{API_URL}/bot{token}"
        self.updates: list[dict[str, Any]] = []
        self.sent: list[dict[str, Any]] = []  # sendMessage payloads, with "message_id"
        self.edits: list[dict[str, Any]] = []
        self.actions = 0
        self.statuses: dict[tuple[int, int], str] = {}  # (chat, user) -> status
        self.refuse_html = False  # every HTML message is refused once ("can't parse")
        self.next_message_id = 1000
        self.next_update_id = 1
        self.polls: list[int | None] = []  # the offset of each getUpdates
        for method, handler in {
            "getMe": self._me,
            "getUpdates": self._get_updates,
            "sendMessage": self._send,
            "editMessageText": self._edit,
            "sendChatAction": self._action,
            "getChatMember": self._member,
            "setMyCommands": self._ok,
            "deleteWebhook": self._ok,
        }.items():
            router.post(f"{self.base}/{method}").mock(side_effect=handler)

    # Scripting

    def message(
        self,
        chat_id: int,
        text: str,
        *,
        at: datetime,
        user: dict[str, Any] | None = None,
        entities: list[dict[str, Any]] | None = None,
        reply_to: dict[str, Any] | None = None,
        chat_type: str = "group",
        **extra: Any,
    ) -> int:
        """Queue a message update; returns its message id."""
        message_id = self.next_message_id
        self.next_message_id += 1
        message: dict[str, Any] = {
            "message_id": message_id,
            "date": int(at.timestamp()),
            "chat": {"id": chat_id, "type": chat_type, "title": f"Group {chat_id}"},
            "text": text,
            **extra,
        }
        if user is not None or "sender_chat" not in extra:
            message["from"] = user or ALICE
        if entities:
            message["entities"] = entities
        if reply_to is not None:
            message["reply_to_message"] = reply_to
        self._push({"message": message})
        return message_id

    def mention(self, chat_id: int, question: str, *, at: datetime, **kwargs: Any) -> int:
        """``@repo_digest_bot <question>``."""
        handle = f"@{BOT_USERNAME}"
        entity = {"type": "mention", "offset": 0, "length": len(handle)}
        return self.message(chat_id, f"{handle} {question}", at=at, entities=[entity], **kwargs)

    def command(
        self, chat_id: int, command: str, args: str = "", *, at: datetime, **kwargs: Any
    ) -> int:
        head = f"/{command}@{BOT_USERNAME}"
        entity = {"type": "bot_command", "offset": 0, "length": len(head)}
        text = f"{head} {args}".strip()
        return self.message(chat_id, text, at=at, entities=[entity], **kwargs)

    def reply_to_bot(self, message_id: int, text: str = "") -> dict[str, Any]:
        return {"message_id": message_id, "from": {"id": BOT_ID, "is_bot": True}, "text": text}

    def added(self, chat_id: int, *, at: datetime, old: str = "left", new: str = "member") -> None:
        self._push(
            {
                "my_chat_member": {
                    "chat": {"id": chat_id, "type": "group", "title": f"Group {chat_id}"},
                    "date": int(at.timestamp()),
                    "old_chat_member": {"status": old},
                    "new_chat_member": {"status": new},
                }
            }
        )

    def texts(self, chat_id: int | None = None) -> list[str]:
        """Every text the bot showed: sent messages and their last edits."""
        latest: dict[int, str] = {}
        for sent in self.sent:
            if chat_id is None or sent["chat_id"] == chat_id:
                latest[sent["message_id"]] = sent["text"]
        for edit in self.edits:
            if edit["message_id"] in latest:
                latest[edit["message_id"]] = edit["text"]
        return list(latest.values())

    def sent_to(self, chat_id: int) -> list[dict[str, Any]]:
        return [s for s in self.sent if s["chat_id"] == chat_id]

    def _push(self, body: dict[str, Any]) -> None:
        self.updates.append({"update_id": self.next_update_id, **body})
        self.next_update_id += 1

    # Routes

    def _me(self, request: httpx.Request) -> httpx.Response:
        return _ok({"id": BOT_ID, "is_bot": True, "username": BOT_USERNAME})

    def _get_updates(self, request: httpx.Request) -> httpx.Response:
        offset = json.loads(request.content).get("offset")
        self.polls.append(offset)
        pending = [u for u in self.updates if offset is None or u["update_id"] >= offset]
        return _ok(pending)

    def _send(self, request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        if self.refuse_html and payload.get("parse_mode") == "HTML":
            return httpx.Response(
                400,
                json={
                    "ok": False,
                    "error_code": 400,
                    "description": "Bad Request: can't parse entities: unexpected end tag",
                },
            )
        payload["message_id"] = self.next_message_id
        self.next_message_id += 1
        self.sent.append(payload)
        return _ok({"message_id": payload["message_id"]})

    def _edit(self, request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        if self.refuse_html and payload.get("parse_mode") == "HTML":
            return httpx.Response(
                400,
                json={"ok": False, "error_code": 400, "description": "Bad Request: can't parse"},
            )
        self.edits.append(payload)
        return _ok(True)

    def _action(self, request: httpx.Request) -> httpx.Response:
        self.actions += 1
        return _ok(True)

    def _member(self, request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        status = self.statuses.get((payload["chat_id"], payload["user_id"]), "member")
        return _ok({"status": status, "user": {"id": payload["user_id"]}})

    def _ok(self, request: httpx.Request) -> httpx.Response:
        return _ok(True)


def _ok(result: Any) -> httpx.Response:
    return httpx.Response(200, json={"ok": True, "result": result})
