from typing import Any

import httpx
from pydantic import BaseModel

from tests.unit.test_api_auth import LOGIN, app_with_login


async def openapi() -> dict[str, Any]:
    transport = httpx.ASGITransport(app=app_with_login())
    async with httpx.AsyncClient(transport=transport, base_url="http://test", auth=LOGIN) as client:
        spec: dict[str, Any] = (await client.get("/openapi.json")).json()
        assert (await client.get("/docs")).status_code == 200
    return spec


async def test_every_endpoint_is_documented_for_trying_out() -> None:
    spec = await openapi()

    assert "Trying it out" in spec["info"]["description"]
    for path, operations in spec["paths"].items():
        for method, operation in operations.items():
            name = f"{method.upper()} {path}"
            assert operation.get("summary"), name
            assert operation.get("description"), name
            if "{subscription_id}" in path:
                assert "404" in operation["responses"], name
            body = operation.get("requestBody", {}).get("content", {}).get("application/json")
            if body is not None:
                assert body.get("examples"), f"{name} has no ready-made request examples"


async def test_request_examples_are_valid_bodies() -> None:
    from repo_digest.api.schemas import RebaselineRequest, SubscriptionCreate, SubscriptionPatch

    spec = await openapi()
    models: dict[tuple[str, str], type[BaseModel]] = {
        ("post", "/subscriptions"): SubscriptionCreate,
        ("patch", "/subscriptions/{subscription_id}"): SubscriptionPatch,
        ("post", "/subscriptions/{subscription_id}/rebaseline"): RebaselineRequest,
    }
    for (method, path), model in models.items():
        content = spec["paths"][path][method]["requestBody"]["content"]["application/json"]
        for example in content["examples"].values():
            model.model_validate(example["value"])


async def test_swagger_offers_basic_authentication() -> None:
    spec = await openapi()

    assert spec["components"]["securitySchemes"]["HTTPBasic"]["scheme"] == "basic"
    assert "basic authentication" in spec["info"]["description"]
    for path, operations in spec["paths"].items():
        for method, operation in operations.items():
            protected = {"HTTPBasic": []} in operation.get("security", [])
            assert protected == (path != "/healthz"), f"{method.upper()} {path}"
