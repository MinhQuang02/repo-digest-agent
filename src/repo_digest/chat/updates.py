"""Telegram updates: which ones the chat service handles (architecture §13.1).

A message **addresses** the bot when it is in a group or supergroup, is not sent
by a bot (an anonymous admin, posting as the group, counts as a member), and
either mentions the bot (``@username`` or a text mention), is a command for the
bot, or replies to one of the bot's messages. Everything else is dropped on
arrival and never stored: messages that do not address the bot, private chats,
channel posts, edited messages. Only text and captions are read.

The admin group (``TELEGRAM_ADMIN_CHAT_ID``) has commands of its own (ADR 0020); a
bare one is taken as ours only there, so other groups never see them.

A press on one of the bot's inline buttons (a callback query) in a group is a
``Press``: the settings buttons of ``/alerts`` (ADR 0025).

Entity offsets count UTF-16 code units, as Telegram defines them.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

# Commands the bot answers; a bare /command (without @bot) is taken as ours.
COMMANDS = (
    "help", "repos", "status", "subscribe", "unsubscribe", "schedule", "run", "rebaseline",
    "retry", "memory", "forget", "forget_me", "alerts", "watch",
)  # fmt: skip
# Commands of the admin group only (ADR 0020); its own subscriptions keep COMMANDS.
ADMIN_COMMANDS = (
    "groups", "subs", "sub", "jobs", "digests", "chatstats", "health", "config", "set",
    "unset", "announce",
)  # fmt: skip
ALLOWED_UPDATES = ("message", "my_chat_member", "callback_query")
GROUP_TYPES = ("group", "supergroup")


@dataclass(frozen=True)
class Bot:
    id: int
    username: str


@dataclass(frozen=True)
class Sender:
    id: int
    name: str
    username: str | None
    anonymous_admin: bool = False  # posting as the group itself

    @property
    def label(self) -> str:
        return f"{self.name} (@{self.username})" if self.username else self.name


@dataclass(frozen=True)
class Addressed:
    """A message for the bot: a question or a command."""

    chat_id: int
    chat_type: str
    chat_title: str | None
    is_forum: bool
    thread_id: int | None  # forum topic; None outside topics
    message_id: int
    date: datetime
    sender: Sender
    text: str  # without the bot's mention
    command: str | None = None
    args: str = ""
    reply_to_message_id: int | None = None
    reply_to_bot: bool = False
    reply_to_text: str | None = None  # the bot's message it replies to
    raw_args: str = ""  # the arguments with their line breaks (``args`` is one line)


@dataclass(frozen=True)
class Membership:
    """The bot was added to or removed from a group."""

    chat_id: int
    chat_type: str
    chat_title: str | None
    is_forum: bool
    old_status: str
    new_status: str
    date: datetime

    @property
    def joined(self) -> bool:
        member = ("member", "administrator", "creator")
        return self.new_status in member and self.old_status not in member

    @property
    def left(self) -> bool:
        return self.new_status in ("left", "kicked")


@dataclass(frozen=True)
class Migration:
    """A group became a supergroup with a new chat id."""

    old_chat_id: int
    new_chat_id: int


@dataclass(frozen=True)
class Press:
    """A press on one of the bot's inline buttons in a group."""

    query_id: str
    chat_id: int
    message_id: int
    thread_id: int | None
    sender: Sender
    data: str
    date: datetime  # when the message with the buttons was sent


Event = Addressed | Membership | Migration | Press


def parse(update: dict[str, Any], bot: Bot, *, admin_chat: int | None = None) -> Event | None:
    """The event an update carries for the chat service, or None to drop it."""
    if member := update.get("my_chat_member"):
        return _membership(member)
    if query := update.get("callback_query"):
        return _press(query, bot)
    message = update.get("message")
    if not isinstance(message, dict):
        return None  # edited messages, channel posts, anything else
    chat = message.get("chat") or {}
    if chat.get("type") not in GROUP_TYPES:
        return None  # private chats are never answered
    if new_id := message.get("migrate_to_chat_id"):
        return Migration(int(chat["id"]), int(new_id))
    if old_id := message.get("migrate_from_chat_id"):
        return Migration(int(old_id), int(chat["id"]))
    commands = COMMANDS + ADMIN_COMMANDS if int(chat["id"]) == admin_chat else COMMANDS
    return _addressed(message, chat, bot, commands)


def _addressed(
    message: dict[str, Any], chat: dict[str, Any], bot: Bot, commands: tuple[str, ...]
) -> Addressed | None:
    sender = _sender(message, chat)
    if sender is None:
        return None
    text = message.get("text") or message.get("caption") or ""
    entities = message.get("entities") or message.get("caption_entities") or []
    mentioned = False
    command: str | None = None
    args_from = 0  # UTF-16 offset where a command's arguments start
    cut: list[tuple[int, int]] = []
    for entity in entities:
        offset, length = int(entity.get("offset", 0)), int(entity.get("length", 0))
        kind = entity.get("type")
        segment = _utf16(text, offset, length)
        if (kind == "mention" and segment.lower() == f"@{bot.username.lower()}") or (
            kind == "text_mention" and (entity.get("user") or {}).get("id") == bot.id
        ):
            mentioned = True
            cut.append((offset, length))
        elif kind == "bot_command" and offset == 0:
            name, _, target = segment[1:].partition("@")
            name = name.lower()
            if target and target.lower() != bot.username.lower():
                return None  # a command for another bot
            if target or name in commands:
                command, args_from = name, offset + length
    reply = message.get("reply_to_message") or {}
    reply_to_bot = (reply.get("from") or {}).get("id") == bot.id
    if not (mentioned or command or reply_to_bot):
        return None
    if command:
        body = _utf16(text, args_from, _utf16_len(text) - args_from)
        args = _strip_spans(body, [(o - args_from, n) for o, n in cut if o >= args_from])
    else:
        args = ""
    return Addressed(
        chat_id=int(chat["id"]),
        chat_type=str(chat["type"]),
        chat_title=chat.get("title"),
        is_forum=bool(chat.get("is_forum")),
        thread_id=message.get("message_thread_id") if message.get("is_topic_message") else None,
        message_id=int(message["message_id"]),
        date=datetime.fromtimestamp(int(message.get("date", 0)), UTC),
        sender=sender,
        text=_strip_spans(text, cut),
        command=command,
        args=" ".join(args.split()),
        reply_to_message_id=reply.get("message_id"),
        reply_to_bot=reply_to_bot,
        reply_to_text=(reply.get("text") or reply.get("caption")) if reply_to_bot else None,
        raw_args=args.strip(),
    )


def _sender(message: dict[str, Any], chat: dict[str, Any]) -> Sender | None:
    if message.get("is_automatic_forward"):
        return None  # a linked channel's post
    sender_chat = message.get("sender_chat")
    if sender_chat is not None:
        if sender_chat.get("id") != chat.get("id"):
            return None  # posted on behalf of a channel
        title = str(chat.get("title") or "Admin")
        return Sender(int(chat["id"]), f"Admin ({title})", None, anonymous_admin=True)
    user = message.get("from") or {}
    if not user or user.get("is_bot"):
        return None
    name = " ".join(p for p in (user.get("first_name"), user.get("last_name")) if p)
    return Sender(int(user["id"]), name or "?", user.get("username"))


def _press(query: dict[str, Any], bot: Bot) -> Press | None:
    message = query.get("message") or {}
    chat = message.get("chat") or {}
    user = query.get("from") or {}
    if chat.get("type") not in GROUP_TYPES or not query.get("data") or not user:
        return None
    if (message.get("from") or {}).get("id") not in (None, bot.id) or user.get("is_bot"):
        return None
    name = " ".join(p for p in (user.get("first_name"), user.get("last_name")) if p)
    return Press(
        query_id=str(query["id"]),
        chat_id=int(chat["id"]),
        message_id=int(message["message_id"]),
        thread_id=message.get("message_thread_id") if message.get("is_topic_message") else None,
        sender=Sender(int(user["id"]), name or "?", user.get("username")),
        data=str(query["data"]),
        date=datetime.fromtimestamp(int(message.get("date", 0)), UTC),
    )


def _membership(update: dict[str, Any]) -> Membership | None:
    chat = update.get("chat") or {}
    if chat.get("type") not in GROUP_TYPES:
        return None
    return Membership(
        chat_id=int(chat["id"]),
        chat_type=str(chat["type"]),
        chat_title=chat.get("title"),
        is_forum=bool(chat.get("is_forum")),
        old_status=str((update.get("old_chat_member") or {}).get("status", "left")),
        new_status=str((update.get("new_chat_member") or {}).get("status", "left")),
        date=datetime.fromtimestamp(int(update.get("date", 0)), UTC),
    )


def _utf16(text: str, offset: int, length: int) -> str:
    data = text.encode("utf-16-le")
    return data[2 * offset : 2 * (offset + length)].decode("utf-16-le", errors="replace")


def _utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _strip_spans(text: str, spans: list[tuple[int, int]]) -> str:
    """``text`` without the UTF-16 spans (the bot's mentions), whitespace normalized."""
    data = text.encode("utf-16-le")
    for offset, length in sorted(spans, reverse=True):
        data = data[: 2 * offset] + b" \x00" + data[2 * (offset + length) :]
    lines = data.decode("utf-16-le", errors="replace").splitlines()
    return "\n".join(" ".join(line.split()) for line in lines).strip()
