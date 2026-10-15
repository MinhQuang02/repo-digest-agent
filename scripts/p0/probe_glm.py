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


def main() -> None:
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
