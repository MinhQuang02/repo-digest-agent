"""Model clients for agent runs (ADR 0010, P0 report §3).

GLM 5.3 is reached through the gateway's Anthropic format by default, where
reasoning is opt-in (ADR 0013); the OpenAI format stays selectable, with
reasoning set explicitly since it is unbounded there. Every request streams, so
the client's read timeout is the longest silence between chunks: a stalled
request is abandoned after ``LLM_IDLE_TIMEOUT_SECONDS`` and retried by the SDK.
Output is capped per request.
Opus 5.5 uses the Anthropic API with an explicit effort, prompt caching and the
server-side refusal fallback.

``probe_model`` tells a dead endpoint from a bad answer: one tiny request with a
hard time limit.
"""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Literal

import anthropic
import openai
import structlog
from anthropic import AsyncAnthropic
from openai import AsyncOpenAI
from pydantic_ai.direct import model_request_stream
from pydantic_ai.messages import ModelRequest
from pydantic_ai.models import Model
from pydantic_ai.models.anthropic import AnthropicModel, AnthropicModelSettings
from pydantic_ai.models.openai import OpenAIChatModel, OpenAIChatModelSettings
from pydantic_ai.providers.anthropic import AnthropicProvider
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.settings import ModelSettings

from repo_digest.config import WorkerConfig

log = structlog.get_logger(__name__)

ModelKind = Literal["glm", "opus"]
PROBE_PROMPT = "Reply with the single word OK."


class ModelUnavailableError(RuntimeError):
    """The model's endpoint or key is not configured."""


class ModelDownError(RuntimeError):
    """The model endpoint does not answer: it refuses, fails or stays silent."""


async def probe_model(
    model: Model,
    settings: ModelSettings,
    *,
    time_limit: float,
    attempts: int = 2,
    pause: float = 15.0,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    """Raise ``ModelDownError`` unless the model answers one tiny request.

    Each try is bounded by ``time_limit`` whatever the client's own retries do, so a
    silent endpoint is found in minutes rather than after every agent run of a
    digest has timed out. Any answer counts, whatever its content.
    """
    error = ""
    for attempt in range(1, attempts + 1):
        try:
            async with asyncio.timeout(time_limit):
                async with model_request_stream(
                    model,
                    [ModelRequest.user_text_prompt(PROBE_PROMPT)],
                    model_settings={**settings, "max_tokens": 64},
                ) as stream:
                    async for _ in stream:
                        pass
            return
        except TimeoutError:
            error = f"no answer within {time_limit:.0f} s"
        except Exception as exc:
            error = f"{type(exc).__name__}: {str(exc)[:200]}"
        log.warning("model.probe_failed", attempt=attempt, error=error)
        if attempt < attempts:
            await sleep(pause)
    raise ModelDownError(error)


async def check_model(model: Model, settings: ModelSettings, config: WorkerConfig) -> None:
    """``probe_model`` with the configured timeout, attempts and pause."""
    await probe_model(
        model,
        settings,
        time_limit=config.llm_idle_timeout_seconds,
        attempts=config.model_probe_attempts,
        pause=config.model_probe_pause_seconds,
    )


def build_model(kind: str, config: WorkerConfig) -> tuple[Model, ModelSettings, str]:
    """Model, settings and a label (``glm z-ai/glm-5.3``) for one kind of run."""
    idle = config.llm_idle_timeout_seconds
    if kind == "opus":
        if config.anthropic_api_key is None:
            raise ModelUnavailableError("ANTHROPIC_API_KEY is not configured")
        client = AsyncAnthropic(
            api_key=config.anthropic_api_key.get_secret_value(),
            timeout=anthropic.Timeout(connect=10.0, read=idle, write=60.0, pool=60.0),
            max_retries=4,
        )
        opus_settings: AnthropicModelSettings = {
            "max_tokens": 64_000,
            "anthropic_effort": config.opus_effort,
            "anthropic_cache": True,
            # Server-side refusal fallback, routed by refusal category (ADR 0010).
            "anthropic_betas": ["server-side-fallback-2026-07-01"],
            "extra_body": {"fallbacks": "default"},
        }
        model = AnthropicModel(
            config.opus_model_id, provider=AnthropicProvider(anthropic_client=client)
        )
        return model, opus_settings, f"opus {config.opus_model_id}"
    if kind != "glm":
        raise ModelUnavailableError(f"unknown model {kind!r}")
    if not config.glm_base_url or config.glm_api_key is None:
        raise ModelUnavailableError("GLM_BASE_URL and GLM_API_KEY are not configured")
    base = config.glm_base_url.rstrip("/").removesuffix("/v1")
    key = config.glm_api_key.get_secret_value()
    label = f"glm {config.glm_model_id}"
    if config.glm_api_format == "anthropic":
        glm_client = AsyncAnthropic(
            base_url=base,
            api_key=key,
            timeout=anthropic.Timeout(connect=10.0, read=idle, write=60.0, pool=60.0),
            max_retries=4,
        )
        anthropic_settings: AnthropicModelSettings = {"max_tokens": config.glm_max_tokens}
        provider = AnthropicProvider(anthropic_client=glm_client)
        return AnthropicModel(config.glm_model_id, provider=provider), anthropic_settings, label
    openai_settings: OpenAIChatModelSettings = {"max_tokens": config.glm_max_tokens}
    if config.glm_reasoning == "low":
        openai_settings["extra_body"] = {"reasoning_effort": "low"}
    elif config.glm_reasoning == "disabled":
        # Rejected by some backends behind the gateway (P0 report §3).
        openai_settings["extra_body"] = {"thinking": {"type": "disabled"}}
    openai_client = AsyncOpenAI(
        base_url=f"{base}/v1",
        api_key=key,
        timeout=openai.Timeout(connect=10.0, read=idle, write=60.0, pool=60.0),
        max_retries=4,
    )
    glm = OpenAIChatModel(config.glm_model_id, provider=OpenAIProvider(openai_client=openai_client))
    return glm, openai_settings, label
