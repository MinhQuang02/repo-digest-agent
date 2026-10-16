import asyncio
from collections.abc import AsyncIterator

import pytest
from pydantic_ai.messages import ModelMessage
from pydantic_ai.models.function import AgentInfo, DeltaToolCalls, FunctionModel

from repo_digest.agent.models import ModelDownError, probe_model


def model(behaviour: str, calls: list[int]) -> FunctionModel:
    async def stream(
        messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[str | DeltaToolCalls]:
        calls.append(1)
        if behaviour == "refuse":
            raise ConnectionError("connection refused")
        if behaviour == "hang":
            await asyncio.sleep(3600)
        if behaviour == "flaky" and len(calls) == 1:
            raise ConnectionError("blip")
        yield "OK"

    return FunctionModel(stream_function=stream)


async def no_sleep(_: float) -> None:
    return None


async def test_an_answering_model_passes() -> None:
    calls: list[int] = []
    await probe_model(model("answer", calls), {}, time_limit=1, sleep=no_sleep)
    assert len(calls) == 1


async def test_a_short_blip_is_tried_again() -> None:
    calls: list[int] = []
    await probe_model(model("flaky", calls), {}, time_limit=1, sleep=no_sleep)
    assert len(calls) == 2


async def test_a_refusing_model_is_down_after_every_try() -> None:
    calls: list[int] = []
    with pytest.raises(ModelDownError, match="ConnectionError: connection refused"):
        await probe_model(model("refuse", calls), {}, time_limit=1, attempts=3, sleep=no_sleep)
    assert len(calls) == 3


async def test_a_silent_model_is_down_after_the_time_limit() -> None:
    calls: list[int] = []
    with pytest.raises(ModelDownError, match="no answer within"):
        await probe_model(model("hang", calls), {}, time_limit=0.05, sleep=no_sleep)
    assert len(calls) == 2
