"""Model clients for agent runs (ADR 0010, P0 report §3).

GLM 5.3 is reached through the gateway's Anthropic format by default, where
reasoning is opt-in (ADR 0013); the OpenAI format stays selectable, with
reasoning set explicitly since it is unbounded there. Every request streams, so
the client's read timeout is the longest silence between chunks: a stalled
request is abandoned after ``LLM_IDLE_TIMEOUT_SECONDS`` and retried by the SDK.
Output is capped per request.
Opus 5.5 uses the Anthropic API with an explicit effort, prompt caching and the
server-side refusal fallback.
"""

from typing import Literal

import anthropic
import openai
from anthropic import AsyncAnthropic
from openai import AsyncOpenAI
from pydantic_ai.models import Model
from pydantic_ai.models.anthropic import AnthropicModel, AnthropicModelSettings
from pydantic_ai.models.openai import OpenAIChatModel, OpenAIChatModelSettings
from pydantic_ai.providers.anthropic import AnthropicProvider
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.settings import ModelSettings

from repo_digest.config import WorkerConfig

ModelKind = Literal["glm", "opus"]


class ModelUnavailableError(RuntimeError):
    """The model's endpoint or key is not configured."""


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
