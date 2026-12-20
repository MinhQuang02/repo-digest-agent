from typing import Any

import pytest

from repo_digest.chat.updates import Addressed, Bot, Membership, Migration, Press, parse

BOT = Bot(777, "digest_test_bot")
GROUP = {"id": -100, "type": "group", "title": "Team"}
ALICE = {"id": 1, "is_bot": False, "first_name": "Alice", "last_name": "Ng", "username": "alice"}


def message(text: str, **fields: Any) -> dict[str, Any]:
    body: dict[str, Any] = {"message_id": 5, "date": 1_760_000_000, "chat": GROUP, "text": text}
    body["from"] = ALICE
    body.update(fields)
    return {"update_id": 1, "message": body}


def mention(offset: int, length: int, kind: str = "mention") -> dict[str, Any]:
    return {"type": kind, "offset": offset, "length": length}


def test_a_mention_addresses_the_bot_and_is_removed_from_the_text() -> None:
    event = parse(message("@Digest_Test_Bot PR #12 làm gì?", entities=[mention(0, 16)]), BOT)

    assert isinstance(event, Addressed)
    assert event.text == "PR #12 làm gì?"
    assert event.sender.name == "Alice Ng"
    assert event.sender.label == "Alice Ng (@alice)"
    assert event.command is None


def test_offsets_count_utf16_code_units() -> None:
    text = "😀 Câu hỏi @digest_test_bot về sampler?"
    offset = len("😀 Câu hỏi ".encode("utf-16-le")) // 2  # the emoji is two units

    event = parse(message(text, entities=[mention(offset, 16)]), BOT)

    assert isinstance(event, Addressed)
    assert event.text == "😀 Câu hỏi về sampler?"


def test_a_text_mention_of_the_bot_addresses_it() -> None:
    entity = {"type": "text_mention", "offset": 0, "length": 11, "user": {"id": 777}}

    event = parse(message("Repo Digest giải thích giúp", entities=[entity]), BOT)

    assert isinstance(event, Addressed)
    assert event.text == "giải thích giúp"


@pytest.mark.parametrize(
    ("text", "length", "command", "args"),
    [
        ("/help@digest_test_bot", 21, "help", ""),
        ("/status@DIGEST_TEST_BOT flask", 23, "status", "flask"),
        ("/repos", 6, "repos", ""),
        ("/schedule uv '0 9 * * *' UTC", 9, "schedule", "uv '0 9 * * *' UTC"),
        ("/custom@digest_test_bot", 23, "custom", ""),
    ],
)
def test_commands(text: str, length: int, command: str, args: str) -> None:
    event = parse(message(text, entities=[mention(0, length, "bot_command")]), BOT)

    assert isinstance(event, Addressed)
    assert (event.command, event.args) == (command, args)


def test_commands_for_other_bots_and_unknown_bare_commands_are_dropped() -> None:
    other = message("/help@other_bot", entities=[mention(0, 15, "bot_command")])
    unknown = message("/start", entities=[mention(0, 6, "bot_command")])

    assert parse(other, BOT) is None
    assert parse(unknown, BOT) is None


def test_a_reply_to_the_bot_addresses_it_without_a_mention() -> None:
    reply = {"message_id": 3, "from": {"id": 777, "is_bot": True}, "text": "📰 digest"}

    event = parse(message("dòng thứ hai nghĩa là gì?", reply_to_message=reply), BOT)

    assert isinstance(event, Addressed)
    assert (event.reply_to_bot, event.reply_to_message_id) == (True, 3)
    assert event.reply_to_text == "📰 digest"


def test_a_reply_to_another_member_is_not_addressed_and_its_quote_is_ignored() -> None:
    quoted = {"message_id": 3, "from": {"id": 2, "is_bot": False}, "text": "secret"}

    assert parse(message("đồng ý", reply_to_message=quoted), BOT) is None
    event = parse(
        message("@digest_test_bot ý bạn ấy?", reply_to_message=quoted, entities=[mention(0, 16)]),
        BOT,
    )
    assert isinstance(event, Addressed)
    assert (event.reply_to_bot, event.reply_to_text) == (False, None)


@pytest.mark.parametrize(
    "update",
    [
        message("hello everyone"),  # no mention
        message(
            "@digest_test_bot hi", entities=[mention(0, 16)], chat={"id": 1, "type": "private"}
        ),
        message(
            "@digest_test_bot hi", entities=[mention(0, 16)], **{"from": {"id": 9, "is_bot": True}}
        ),
        message(
            "@digest_test_bot hi",
            entities=[mention(0, 16)],
            sender_chat={"id": -500, "type": "channel"},
        ),
        message("@digest_test_bot hi", entities=[mention(0, 16)], is_automatic_forward=True),
        {"update_id": 2, "edited_message": message("@digest_test_bot hi")["message"]},
        {"update_id": 3, "channel_post": {"chat": {"id": -1, "type": "channel"}}},
    ],
    ids=["no-mention", "private", "bot", "channel", "forward", "edited", "channel-post"],
)
def test_dropped_updates(update: dict[str, Any]) -> None:
    assert parse(update, BOT) is None


def test_an_anonymous_admin_counts_as_a_member() -> None:
    update = message(
        "@digest_test_bot hi",
        entities=[mention(0, 16)],
        sender_chat=GROUP,
        **{"from": {"id": 1087968824, "is_bot": True, "first_name": "Group"}},
    )

    event = parse(update, BOT)

    assert isinstance(event, Addressed)
    assert event.sender.anonymous_admin
    assert event.sender.id == GROUP["id"]


def test_captions_are_read_and_topics_kept() -> None:
    update = message("", caption="@digest_test_bot ảnh này?", caption_entities=[mention(0, 16)])
    update["message"].update(message_thread_id=42, is_topic_message=True)
    del update["message"]["text"]

    event = parse(update, BOT)

    assert isinstance(event, Addressed)
    assert (event.text, event.thread_id) == ("ảnh này?", 42)


def test_a_reply_thread_outside_forum_topics_is_not_a_topic() -> None:
    update = message("@digest_test_bot hi", entities=[mention(0, 16)], message_thread_id=7)

    event = parse(update, BOT)

    assert isinstance(event, Addressed)
    assert event.thread_id is None


def test_membership_and_migrations() -> None:
    added = {
        "update_id": 4,
        "my_chat_member": {
            "chat": GROUP,
            "date": 1_760_000_000,
            "old_chat_member": {"status": "left"},
            "new_chat_member": {"status": "member"},
        },
    }
    event = parse(added, BOT)
    assert isinstance(event, Membership)
    assert event.joined
    assert not event.left

    moved = parse(message("", migrate_to_chat_id=-1009), BOT)
    assert moved == Migration(-100, -1009)
    arrived = parse(
        message("", migrate_from_chat_id=-100, chat={"id": -1009, "type": "supergroup"}), BOT
    )
    assert arrived == Migration(-100, -1009)


def test_admin_commands_are_ours_only_in_the_admin_group() -> None:
    bare = message("/set CHAT_TOOL_BUDGET 7", entities=[mention(0, 4, "bot_command")])

    assert parse(bare, BOT) is None  # another bot's command in a member group
    assert parse(bare, BOT, admin_chat=-999) is None
    event = parse(bare, BOT, admin_chat=-100)
    assert isinstance(event, Addressed)
    assert (event.command, event.args) == ("set", "CHAT_TOOL_BUDGET 7")


def test_raw_arguments_keep_their_lines() -> None:
    text = "/announce all Bảo trì\nlúc 22:00"
    event = parse(message(text, entities=[mention(0, 9, "bot_command")]), BOT, admin_chat=-100)

    assert isinstance(event, Addressed)
    assert event.args == "all Bảo trì lúc 22:00"
    assert event.raw_args == "all Bảo trì\nlúc 22:00"


def press(chat: dict[str, Any], **fields: Any) -> dict[str, Any]:
    message = {"message_id": 9, "date": 1_760_000_000, "chat": chat, "from": {"id": 777}}
    query = {"id": "q1", "from": ALICE, "data": "al:3:ci", "message": message} | fields
    return {"update_id": 2, "callback_query": query}


def test_a_button_press_in_a_group_is_a_press() -> None:
    event = parse(press(GROUP), BOT)

    assert isinstance(event, Press)
    assert (event.query_id, event.chat_id, event.message_id, event.data) == (
        "q1",
        -100,
        9,
        "al:3:ci",
    )
    assert event.sender.id == 1
    assert event.sender.name == "Alice Ng"


@pytest.mark.parametrize(
    "update",
    [
        press({"id": 1, "type": "private"}),  # private chats are never answered
        press(GROUP, data=None),
        press(GROUP, message={"message_id": 9, "date": 0, "chat": GROUP, "from": {"id": 5}}),
        press(GROUP, **{"from": {"id": 2, "is_bot": True, "first_name": "B"}}),
    ],
)
def test_presses_that_are_not_ours_are_dropped(update: dict[str, Any]) -> None:
    assert parse(update, BOT) is None
