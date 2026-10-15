from collections.abc import AsyncIterator

import httpx
import pytest
import respx

from repo_digest.github.client import (
    API_URL,
    GitHubClient,
    GitHubError,
    RepositoryNotFoundError,
    parse_repo_url,
)

REPO_JSON = {
    "id": 123,
    "node_id": "R_kgDOabc",
    "name": "sglang",
    "owner": {"login": "sgl-project"},
    "default_branch": "main",
    "private": False,
    "archived": False,
}


@pytest.fixture
def sleeps() -> list[float]:
    return []


@pytest.fixture
async def client(sleeps: list[float]) -> AsyncIterator[GitHubClient]:
    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    gh = GitHubClient("github_pat_test", sleep=fake_sleep, max_wait=30)
    yield gh
    await gh.aclose()


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/sgl-project/sglang",
        "https://github.com/sgl-project/sglang/",
        "https://github.com/sgl-project/sglang.git",
        "http://www.github.com/sgl-project/sglang",
        "sgl-project/sglang",
        "  sgl-project/sglang  ",
    ],
)
def test_parse_repo_url(url: str) -> None:
    assert parse_repo_url(url) == ("sgl-project", "sglang")


@pytest.mark.parametrize(
    "url",
    [
        "https://gitlab.com/a/b",
        "https://github.com/sgl-project",
        "https://github.com/a/b/tree/main",
        "a/..",
        "",
    ],
)
def test_parse_repo_url_rejects_other_urls(url: str) -> None:
    with pytest.raises(ValueError, match="not a GitHub repository URL"):
        parse_repo_url(url)


@respx.mock
async def test_get_repository(client: GitHubClient) -> None:
    route = respx.get(f"{API_URL}/repos/sgl-project/sglang").respond(json=REPO_JSON)

    repo = await client.get_repository("sgl-project", "sglang")

    assert repo.id == 123
    assert repo.full_name == "sgl-project/sglang"
    assert repo.default_branch == "main"
    assert route.calls.last.request.headers["Authorization"] == "Bearer github_pat_test"


@respx.mock
async def test_renamed_repository_redirect_is_followed(client: GitHubClient) -> None:
    respx.get(f"{API_URL}/repos/old-org/sglang").respond(
        301, headers={"Location": f"{API_URL}/repositories/123"}
    )
    respx.get(f"{API_URL}/repositories/123").respond(json=REPO_JSON)

    repo = await client.get_repository("old-org", "sglang")

    assert repo.owner == "sgl-project"


@respx.mock
async def test_missing_repository(client: GitHubClient) -> None:
    respx.get(f"{API_URL}/repos/a/b").respond(404, json={"message": "Not Found"})

    with pytest.raises(RepositoryNotFoundError):
        await client.get_repository("a", "b")


@respx.mock
async def test_server_errors_are_retried_with_backoff(
    client: GitHubClient, sleeps: list[float]
) -> None:
    respx.get(f"{API_URL}/repositories/123").mock(
        side_effect=[httpx.Response(502), httpx.Response(503), httpx.Response(200, json=REPO_JSON)]
    )

    repo = await client.get_repository_by_id(123)

    assert repo.id == 123
    assert sleeps == [1.0, 2.0]


@respx.mock
async def test_rate_limit_waits_as_instructed(client: GitHubClient, sleeps: list[float]) -> None:
    respx.get(f"{API_URL}/repositories/123").mock(
        side_effect=[
            httpx.Response(429, headers={"retry-after": "7"}),
            httpx.Response(200, json=REPO_JSON),
        ]
    )

    await client.get_repository_by_id(123)

    assert sleeps == [7.0]


@respx.mock
async def test_rate_limit_longer_than_max_wait_fails_fast(client: GitHubClient) -> None:
    respx.get(f"{API_URL}/repositories/123").respond(403, headers={"retry-after": "3600"})

    with pytest.raises(GitHubError, match="rate limit"):
        await client.get_repository_by_id(123)


@respx.mock
async def test_forbidden_without_rate_limit_is_not_retried(
    client: GitHubClient, sleeps: list[float]
) -> None:
    respx.get(f"{API_URL}/repositories/123").respond(403, json={"message": "Forbidden"})

    with pytest.raises(GitHubError, match="HTTP 403"):
        await client.get_repository_by_id(123)
    assert sleeps == []


@respx.mock
async def test_network_errors_give_a_clean_message(client: GitHubClient) -> None:
    respx.get(f"{API_URL}/repositories/123").mock(side_effect=httpx.ConnectError("boom"))

    with pytest.raises(GitHubError, match=r"unreachable \(ConnectError\)"):
        await client.get_repository_by_id(123)


@respx.mock
async def test_get_branch_head(client: GitHubClient) -> None:
    sha = "abf92826ee54076d368ec90175a239365c49a14e"
    route = respx.get(f"{API_URL}/repos/sgl-project/sglang/commits/main").respond(text=sha + "\n")

    assert await client.get_branch_head("sgl-project", "sglang", "main") == sha
    assert route.calls.last.request.headers["Accept"] == "application/vnd.github.sha"
