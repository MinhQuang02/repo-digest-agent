import pytest

from repo_digest.config import ApiConfig, ChatConfig, ConfigError, WorkerConfig, config_from_rows

ROWS = {
    "GITHUB_TOKEN": "github_pat_secret",
    "TELEGRAM_BOT_TOKEN": "123:telegram-secret",
    "TELEGRAM_ADMIN_CHAT_ID": "-1001",
    "GLM_API_KEY": "glm-secret",
    "SOMETHING_ELSE": "ignored",
}


def test_keys_are_case_insensitive_and_unknown_keys_ignored() -> None:
    config = config_from_rows(WorkerConfig, {k.lower(): v for k, v in ROWS.items()})

    assert config.telegram_admin_chat_id == -1001
    assert config.github_token.get_secret_value() == "github_pat_secret"
    assert config.import_model_default == "glm"
    assert config.max_concurrent_jobs == 2


def test_api_config_takes_only_its_keys() -> None:
    config = config_from_rows(ApiConfig, ROWS)

    assert set(type(config).model_fields) == {
        "github_token",
        "telegram_bot_token",
        "telegram_api_url",
        "import_model_default",
        "api_username",
        "api_password",
    }


def test_api_config_keys_match_the_api_view() -> None:
    from repo_digest.config import API_CONFIG_KEYS

    assert {k.lower() for k in API_CONFIG_KEYS} == set(ApiConfig.model_fields)


def test_missing_keys_are_named_without_values() -> None:
    with pytest.raises(ConfigError) as exc_info:
        config_from_rows(WorkerConfig, {"GITHUB_TOKEN": "github_pat_secret"})

    message = str(exc_info.value)
    assert "TELEGRAM_BOT_TOKEN (missing)" in message
    assert "TELEGRAM_ADMIN_CHAT_ID (missing)" in message
    assert "github_pat_secret" not in message


def test_invalid_values_are_reported_without_echoing_them() -> None:
    rows = {**ROWS, "TELEGRAM_ADMIN_CHAT_ID": "not-a-number-secret", "MAX_CONCURRENT_JOBS": "0"}

    with pytest.raises(ConfigError) as exc_info:
        config_from_rows(WorkerConfig, rows)

    message = str(exc_info.value)
    assert "TELEGRAM_ADMIN_CHAT_ID" in message
    assert "MAX_CONCURRENT_JOBS" in message
    assert "not-a-number-secret" not in message


def test_secrets_do_not_appear_in_repr() -> None:
    config = config_from_rows(WorkerConfig, ROWS)

    assert "telegram-secret" not in repr(config)
    assert "glm-secret" not in repr(config)


def test_chat_configuration_defaults_and_its_github_token() -> None:
    rows = {"TELEGRAM_BOT_TOKEN": "123:abc", "TELEGRAM_ADMIN_CHAT_ID": "-5", "GITHUB_TOKEN": "gh"}
    config = config_from_rows(ChatConfig, rows)

    assert config.chat_answer_timeout_seconds == 600
    assert (config.chat_concurrency, config.chat_max_queued_per_chat) == (3, 20)
    assert config.chat_enabled
    assert config.question_github_token is not None
    assert config.question_github_token.get_secret_value() == "gh"
    own = config_from_rows(
        ChatConfig, rows | {"CHAT_GITHUB_TOKEN": "chat", "CHAT_ENABLED": "false"}
    )
    assert own.question_github_token is not None
    assert own.question_github_token.get_secret_value() == "chat"
    assert not own.chat_enabled
    with pytest.raises(ConfigError, match="CHAT_ANSWER_TIMEOUT_SECONDS"):
        config_from_rows(ChatConfig, rows | {"CHAT_ANSWER_TIMEOUT_SECONDS": "0"})
