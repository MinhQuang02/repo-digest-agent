import httpx
import pytest
import respx

from repo_digest.chat.__main__ import check_bot
from repo_digest.config import ChatConfig, ConfigError

TOKEN = "123456:secret-bot-token"


def config(**extra: str) -> ChatConfig:
    return ChatConfig.model_validate(
        {"telegram_bot_token": TOKEN, "telegram_admin_chat_id": "-1001", **extra}
    )


@respx.mock
async def test_a_working_token_passes() -> None:
    respx.post(f"https://api.telegram.org/bot{TOKEN}/getMe").mock(
        return_value=httpx.Response(200, json={"ok": True, "result": {"id": 7}})
    )

    await check_bot(config())


@respx.mock
@pytest.mark.parametrize("code", [401, 404])
async def test_a_rejected_token_is_a_configuration_problem(code: int) -> None:
    respx.post(f"http://bot-api:8081/bot{TOKEN}/getMe").mock(
        return_value=httpx.Response(
            code, json={"ok": False, "error_code": code, "description": "Unauthorized"}
        )
    )

    with pytest.raises(ConfigError, match="TELEGRAM_BOT_TOKEN is rejected") as caught:
        await check_bot(config(telegram_api_url="http://bot-api:8081"))
    assert TOKEN not in str(caught.value)


@respx.mock
async def test_an_unreachable_telegram_is_waited_for_too() -> None:
    respx.post(f"https://api.telegram.org/bot{TOKEN}/getMe").mock(
        side_effect=httpx.ConnectError("no route")
    )

    with pytest.raises(ConfigError, match="Telegram cannot be reached") as caught:
        await check_bot(config())
    assert TOKEN not in str(caught.value)
