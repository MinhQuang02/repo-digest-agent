import json
from collections.abc import AsyncIterator

import httpx
import pytest
import respx

from repo_digest.telegram.admin import AdminNotifier
from repo_digest.telegram.client import (
    API_URL,
    ChatMigratedError,
    ChatUnavailableError,
    TelegramClient,
    TelegramError,
    escape_html,
)

TOKEN = "123456:secret-bot-token"
BASE = f"{API_URL}/bot{TOKEN}"


@pytest.fixture
def sleeps() -> list[float]:
    return []


@pytest.fixture
async def client(sleeps: list[float]) -> AsyncIterator[TelegramClient]:
    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    tg = TelegramClient(TOKEN, sleep=fake_sleep)
    yield tg
    await tg.aclose()


def error(code: int, description: str, **parameters: int) -> httpx.Response:
    body: dict[str, object] = {"ok": False, "error_code": code, "description": description}
    if parameters:
        body["parameters"] = parameters
    return httpx.Response(code, json=body)


@respx.mock
async def test_send_message(client: TelegramClient) -> None:
    route = respx.post(f"{BASE}/sendMessage").respond(
        json={"ok": True, "result": {"message_id": 42}}
    )

    message_id = await client.send_message(-1001, "<b>hi</b>", thread_id=7)

    assert message_id == 42
    payload = json.loads(route.calls.last.request.content)
    assert payload == {
        "chat_id": -1001,
        "text": "<b>hi</b>",
        "parse_mode": "HTML",
        "link_preview_options": {"is_disabled": True},
        "message_thread_id": 7,
    }


@respx.mock
async def test_flood_control_waits_retry_after(client: TelegramClient, sleeps: list[float]) -> None:
    respx.post(f"{BASE}/sendMessage").mock(
        side_effect=[
            error(429, "Too Many Requests: retry after 3", retry_after=3),
            httpx.Response(200, json={"ok": True, "result": {"message_id": 1}}),
        ]
    )

    assert await client.send_message(-1001, "x") == 1
    assert sleeps == [3.0]


@pytest.mark.parametrize(
    ("code", "description"),
    [
        (403, "Forbidden: bot was kicked from the supergroup chat"),
        (403, "Forbidden: bot is not a member of the channel chat"),
        (400, "Bad Request: chat not found"),
        (400, "Bad Request: not enough rights to send text messages to the chat"),
        (400, "Bad Request: message thread not found"),
    ],
)
@respx.mock
async def test_unusable_chats(client: TelegramClient, code: int, description: str) -> None:
    respx.post(f"{BASE}/sendMessage").mock(return_value=error(code, description))

    with pytest.raises(ChatUnavailableError) as exc_info:
        await client.send_message(-1001, "x")
    assert exc_info.value.description == description


@respx.mock
async def test_group_upgraded_to_supergroup(client: TelegramClient) -> None:
    respx.post(f"{BASE}/sendMessage").mock(
        return_value=error(
            400,
            "Bad Request: group chat was upgraded to a supergroup chat",
            migrate_to_chat_id=-1009999,
        )
    )

    with pytest.raises(ChatMigratedError) as exc_info:
        await client.send_message(-123, "x")
    assert exc_info.value.new_chat_id == -1009999


@respx.mock
async def test_network_failures_never_expose_the_token(client: TelegramClient) -> None:
    respx.post(f"{BASE}/sendMessage").mock(
        side_effect=httpx.ConnectError(f"failed to connect to {BASE}/sendMessage")
    )

    with pytest.raises(TelegramError) as exc_info:
        await client.send_message(-1001, "x")
    assert TOKEN not in str(exc_info.value)
    assert "unreachable (ConnectError)" in str(exc_info.value)


@respx.mock
async def test_bot_status_looks_up_the_bot_once(client: TelegramClient) -> None:
    me = respx.post(f"{BASE}/getMe").respond(json={"ok": True, "result": {"id": 555}})
    member = respx.post(f"{BASE}/getChatMember").respond(
        json={"ok": True, "result": {"status": "administrator"}}
    )

    assert await client.bot_status(-1001) == "administrator"
    assert await client.bot_status(-1002) == "administrator"
    assert me.call_count == 1
    assert json.loads(member.calls.last.request.content) == {"chat_id": -1002, "user_id": 555}


@respx.mock
async def test_admin_notifier_swallows_failures(client: TelegramClient) -> None:
    respx.post(f"{BASE}/sendMessage").mock(return_value=error(400, "Bad Request: chat not found"))

    await AdminNotifier(client, -1001).notify("worker started")  # does not raise


def test_escape_html() -> None:
    assert escape_html("a < b && c > d") == "a &lt; b &amp;&amp; c &gt; d"


@respx.mock
async def test_replies_and_plain_text(client: TelegramClient) -> None:
    route = respx.post(f"{BASE}/sendMessage").respond(
        json={"ok": True, "result": {"message_id": 43}}
    )

    await client.send_message(-1001, "a <b", reply_to=9, html=False)

    payload = json.loads(route.calls.last.request.content)
    assert payload["reply_parameters"] == {"message_id": 9, "allow_sending_without_reply": True}
    assert "parse_mode" not in payload


@respx.mock
async def test_an_unchanged_edit_is_not_an_error(client: TelegramClient) -> None:
    route = respx.post(f"{BASE}/editMessageText").mock(
        side_effect=[
            httpx.Response(200, json={"ok": True, "result": True}),
            error(400, "Bad Request: message is not modified: specified new message content"),
            error(400, "Bad Request: message to edit not found"),
        ]
    )

    await client.edit_message_text(-1001, 5, "<b>x</b>")
    await client.edit_message_text(-1001, 5, "<b>x</b>")
    with pytest.raises(TelegramError, match="message to edit not found"):
        await client.edit_message_text(-1001, 5, "<b>y</b>")
    assert json.loads(route.calls[0].request.content)["parse_mode"] == "HTML"


@respx.mock
async def test_long_polling_waits_longer_than_telegram(client: TelegramClient) -> None:
    route = respx.post(f"{BASE}/getUpdates").respond(
        json={"ok": True, "result": [{"update_id": 3, "message": {}}]}
    )

    updates = await client.get_updates(3, wait=50, allowed_updates=["message"])

    assert updates == [{"update_id": 3, "message": {}}]
    request = route.calls.last.request
    assert json.loads(request.content) == {
        "timeout": 50,
        "allowed_updates": ["message"],
        "offset": 3,
    }
    assert request.extensions["timeout"]["read"] == 70.0


@respx.mock
async def test_member_status_commands_and_webhook(client: TelegramClient) -> None:
    member = respx.post(f"{BASE}/getChatMember").respond(
        json={"ok": True, "result": {"status": "creator"}}
    )
    commands = respx.post(f"{BASE}/setMyCommands").respond(json={"ok": True, "result": True})
    webhook = respx.post(f"{BASE}/deleteWebhook").respond(json={"ok": True, "result": True})
    action = respx.post(f"{BASE}/sendChatAction").respond(json={"ok": True, "result": True})

    assert await client.member_status(-1001, 42) == "creator"
    await client.set_my_commands([("help", "Hướng dẫn")])
    await client.delete_webhook()
    await client.send_chat_action(-1001, thread_id=7)

    assert json.loads(member.calls.last.request.content) == {"chat_id": -1001, "user_id": 42}
    assert json.loads(commands.calls.last.request.content) == {
        "commands": [{"command": "help", "description": "Hướng dẫn"}],
        "scope": {"type": "all_group_chats"},
    }
    assert json.loads(webhook.calls.last.request.content) == {"drop_pending_updates": False}
    assert json.loads(action.calls.last.request.content) == {
        "chat_id": -1001,
        "action": "typing",
        "message_thread_id": 7,
    }


@respx.mock
async def test_talks_to_a_configured_bot_api_server() -> None:
    route = respx.post(f"http://bot-api:8081/bot{TOKEN}/getMe").mock(
        return_value=httpx.Response(200, json={"ok": True, "result": {"id": 42}})
    )
    tg = TelegramClient(TOKEN, api_url="http://bot-api:8081/")

    assert await tg.bot_id() == 42
    assert route.called
    await tg.aclose()
