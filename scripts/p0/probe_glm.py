"""P0 probe: which API formats the GLM endpoint speaks, and whether tool calling works.

Reads GLM_BASE_URL, GLM_API_KEY and optionally GLM_MODEL_ID from the environment
or .env. For each format (OpenAI chat completions, Anthropic messages) it runs a
plain request, a single tool call round trip and a parallel tool call request.
Prints one JSON document; never prints the key.

    uv run python scripts/p0/probe_glm.py
"""

import json
import sys
import time
from pathlib import Path
from typing import Any

import httpx
from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

TOOL_DESCRIPTION = "Return the size in bytes of a file in the repository."
QUESTION = "How many bytes is README.md? Use the tool, then answer with just the number."
PARALLEL_QUESTION = "Get the sizes of README.md and setup.py with the tool, in parallel."
FAKE_SIZES = {"README.md": 1234, "setup.py": 567}


class Env(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")
    glm_base_url: str
    glm_api_key: SecretStr
    glm_model_id: str = ""


def root(base: str) -> str:
    base = base.rstrip("/")
    return base.removesuffix("/v1")


def timed_post(client: httpx.Client, url: str, body: dict[str, Any]) -> tuple[int, Any, float]:
    started = time.monotonic()
    response = client.post(url, json=body)
    elapsed = round(time.monotonic() - started, 2)
    try:
        payload: Any = response.json()
    except ValueError:
        payload = response.text[:500]
    return response.status_code, payload, elapsed


def list_models(client: httpx.Client, base: str) -> list[str]:
    response = client.get(f"{root(base)}/v1/models")
    if response.status_code != 200:
        return []
    return [m.get("id", "") for m in response.json().get("data", [])]


def probe_openai(client: httpx.Client, base: str, model: str) -> dict[str, Any]:
    url = f"{root(base)}/v1/chat/completions"
    tool = {
        "type": "function",
        "function": {
            "name": "get_file_size",
            "description": TOOL_DESCRIPTION,
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
        },
    }
    result: dict[str, Any] = {"url": url}
    status, body, secs = timed_post(
        client, url, {"model": model, "messages": [{"role": "user", "content": "Say OK."}]}
    )
    result["plain"] = {"status": status, "seconds": secs, "usage": _get(body, "usage")}
    if status != 200:
        result["plain"]["error"] = body
        return result

    messages: list[dict[str, Any]] = [{"role": "user", "content": QUESTION}]
    status, body, secs = timed_post(
        client, url, {"model": model, "messages": messages, "tools": [tool]}
    )
    message = body["choices"][0]["message"] if status == 200 else {}
    calls = message.get("tool_calls") or []
    result["tool_call"] = {"status": status, "seconds": secs, "calls": len(calls)}
    if calls:
        call = calls[0]
        args = json.loads(call["function"]["arguments"])
        messages += [
            message,
            {
                "role": "tool",
                "tool_call_id": call["id"],
                "content": str(FAKE_SIZES.get(args.get("path", ""), 0)),
            },
        ]
        status, body, secs = timed_post(
            client, url, {"model": model, "messages": messages, "tools": [tool]}
        )
        answer = body["choices"][0]["message"].get("content") if status == 200 else body
        result["tool_round_trip"] = {"status": status, "seconds": secs, "answer": answer}

    status, body, secs = timed_post(
        client,
        url,
        {
            "model": model,
            "messages": [{"role": "user", "content": PARALLEL_QUESTION}],
            "tools": [tool],
        },
    )
    calls = (body["choices"][0]["message"].get("tool_calls") or []) if status == 200 else []
    result["parallel_calls"] = {"status": status, "seconds": secs, "calls": len(calls)}
    return result


def probe_anthropic(client: httpx.Client, base: str, model: str) -> dict[str, Any]:
    url = f"{root(base)}/v1/messages"
    tool = {
        "name": "get_file_size",
        "description": TOOL_DESCRIPTION,
        "input_schema": {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        },
    }
    common = {"model": model, "max_tokens": 1024}
    result: dict[str, Any] = {"url": url}
    status, body, secs = timed_post(
        client, url, {**common, "messages": [{"role": "user", "content": "Say OK."}]}
    )
    result["plain"] = {"status": status, "seconds": secs, "usage": _get(body, "usage")}
    if status != 200:
        result["plain"]["error"] = body
        return result

    messages: list[dict[str, Any]] = [{"role": "user", "content": QUESTION}]
    status, body, secs = timed_post(client, url, {**common, "messages": messages, "tools": [tool]})
    content = body.get("content", []) if status == 200 else []
    calls = [b for b in content if b.get("type") == "tool_use"]
    result["tool_call"] = {"status": status, "seconds": secs, "calls": len(calls)}
    if calls:
        call = calls[0]
        messages += [
            {"role": "assistant", "content": content},
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": call["id"],
                        "content": str(FAKE_SIZES.get(call["input"].get("path", ""), 0)),
                    }
                ],
            },
        ]
        status, body, secs = timed_post(
            client, url, {**common, "messages": messages, "tools": [tool]}
        )
        answer = (
            [b.get("text") for b in body.get("content", []) if b.get("type") == "text"]
            if status == 200
            else body
        )
        result["tool_round_trip"] = {"status": status, "seconds": secs, "answer": answer}

    status, body, secs = timed_post(
        client,
        url,
        {**common, "messages": [{"role": "user", "content": PARALLEL_QUESTION}], "tools": [tool]},
    )
    content = body.get("content", []) if status == 200 else []
    result["parallel_calls"] = {
        "status": status,
        "seconds": secs,
        "calls": sum(1 for b in content if b.get("type") == "tool_use"),
    }
    return result


def _get(body: Any, key: str) -> Any:
    return body.get(key) if isinstance(body, dict) else None


REASONING_QUESTION = (
    "A repository has 20,000 commits and 60 merged pull requests a day. Propose, in at "
    "most five bullet points, how a daily digest agent should decide which pull requests "
    "are worth reporting."
)
# Request fields that OpenAI-compatible servers use to control reasoning.
REASONING_VARIANTS: dict[str, dict[str, Any]] = {
    "default": {},
    "reasoning_effort=low": {"reasoning_effort": "low"},
    "reasoning_effort=high": {"reasoning_effort": "high"},
    "thinking=disabled (Z.AI)": {"thinking": {"type": "disabled"}},
    "enable_thinking=false (SGLang/vLLM)": {"chat_template_kwargs": {"enable_thinking": False}},
}


def probe_reasoning_controls(
    client: httpx.Client, base: str, model: str, repeats: int
) -> dict[str, Any]:
    """Which request fields change how many reasoning tokens the model spends.

    Each variant runs `repeats` times, interleaved, because single samples are noisy.
    """
    url = f"{root(base)}/v1/chat/completions"
    results: dict[str, list[dict[str, Any]]] = {name: [] for name in REASONING_VARIANTS}
    for _ in range(repeats):
        for name, extra in REASONING_VARIANTS.items():
            body = {
                "model": model,
                "messages": [{"role": "user", "content": REASONING_QUESTION}],
                "max_tokens": 8000,
                **extra,
            }
            status, payload, secs = timed_post(client, url, body)
            usage = _get(payload, "usage") or {}
            details = usage.get("completion_tokens_details") or {}
            message = payload["choices"][0]["message"] if status == 200 else {}
            reasoning_text = message.get("reasoning_content") or message.get("reasoning") or ""
            results[name].append(
                {
                    "status": status,
                    "seconds": secs,
                    "completion_tokens": usage.get("completion_tokens"),
                    "reasoning_tokens": details.get("reasoning_tokens"),
                    "reasoning_chars": len(reasoning_text),
                    "answer_chars": len(message.get("content") or ""),
                    "error": None if status == 200 else str(payload)[:200],
                }
            )
    return results


LATENCY_PROMPT_TOKENS = (100, 10_000, 40_000, 120_000)


def probe_latency(
    client: httpx.Client, base: str, model: str, filler: str, repeats: int
) -> list[dict[str, Any]]:
    """Time to response headers and to the first streamed token, by prompt size.

    Output is capped at a few tokens with reasoning set low, so the timings show
    queueing plus prompt processing rather than generation.
    """
    url = f"{root(base)}/v1/chat/completions"
    samples = []
    for _ in range(repeats):
        for tokens in LATENCY_PROMPT_TOKENS:
            text = (filler * (tokens * 4 // len(filler) + 1))[: tokens * 4]
            body = {
                "model": model,
                "messages": [{"role": "user", "content": f"{text}\n\nReply with the word OK."}],
                "max_tokens": 16,
                "reasoning_effort": "low",
                "stream": True,
                "stream_options": {"include_usage": True},
            }
            started = time.monotonic()
            headers_at = first_token_at = None
            usage: dict[str, Any] = {}
            status = 0
            try:
                with client.stream("POST", url, json=body) as response:
                    status = response.status_code
                    headers_at = time.monotonic() - started
                    for line in response.iter_lines():
                        if not line.startswith("data: ") or line == "data: [DONE]":
                            continue
                        chunk = json.loads(line[6:])
                        if chunk.get("usage"):
                            usage = chunk["usage"]
                        if first_token_at is None and chunk.get("choices"):
                            first_token_at = time.monotonic() - started
            except httpx.HTTPError as exc:
                usage = {"error": f"{type(exc).__name__}: {exc}"}
            samples.append(
                {
                    "prompt_tokens_target": tokens,
                    "status": status,
                    "headers_s": round(headers_at, 2) if headers_at is not None else None,
                    "first_token_s": round(first_token_at, 2) if first_token_at else None,
                    "total_s": round(time.monotonic() - started, 2),
                    "prompt_tokens": usage.get("prompt_tokens"),
                    "cached_tokens": (usage.get("prompt_tokens_details") or {}).get(
                        "cached_tokens"
                    ),
                    "error": usage.get("error"),
                }
            )
            log_line = samples[-1]
            print(json.dumps(log_line), file=sys.stderr, flush=True)
    return samples


def main() -> None:
    if "--latency" in sys.argv:
        env = Env()
        key = env.glm_api_key.get_secret_value()
        # Any long, varied text works as filler; the repository README is at hand.
        filler = Path("README.md").read_text() + Path("docs/architecture.md").read_text()
        with httpx.Client(headers={"Authorization": f"Bearer {key}"}, timeout=900) as client:
            latency = probe_latency(client, env.glm_base_url, env.glm_model_id, filler, 2)
        json.dump(latency, sys.stdout, indent=2)
        sys.stdout.write("\n")
        return
    if "--reasoning" in sys.argv:
        env = Env()
        key = env.glm_api_key.get_secret_value()
        with httpx.Client(headers={"Authorization": f"Bearer {key}"}, timeout=600) as client:
            samples = probe_reasoning_controls(client, env.glm_base_url, env.glm_model_id, 3)
        json.dump(samples, sys.stdout, indent=2, ensure_ascii=False)
        sys.stdout.write("\n")
        return
    env = Env()
    key = env.glm_api_key.get_secret_value()
    headers = {
        "Authorization": f"Bearer {key}",
        "x-api-key": key,
        "anthropic-version": "2023-06-01",
    }
    with httpx.Client(headers=headers, timeout=300) as client:
        models = list_models(client, env.glm_base_url)
        model = env.glm_model_id or (models[0] if models else "")
        if not model:
            sys.exit("GLM_MODEL_ID is empty and the endpoint does not list models")
        report: dict[str, Any] = {"model": model, "listed_models": models}
        for name, probe in (("openai", probe_openai), ("anthropic", probe_anthropic)):
            try:
                report[name] = probe(client, env.glm_base_url, model)
            except (httpx.HTTPError, KeyError, IndexError, ValueError) as exc:
                report[name] = {"error": f"{type(exc).__name__}: {exc}"}
    json.dump(report, sys.stdout, indent=2, ensure_ascii=False)
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()
