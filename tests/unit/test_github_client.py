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


def _event(event_id: int, timestamp: str, before: str = "a", after: str = "b") -> dict[str, object]:
    return {
        "id": event_id,
        "before": before,
        "after": after,
        "ref": "refs/heads/main",
        "timestamp": timestamp,
        "activity_type": "push",
        "actor": {"login": "alice"},
    }


@respx.mock
async def test_activity_pages_until_an_event_older_than_since(client: GitHubClient) -> None:
    from datetime import UTC, datetime

    page2 = f"{API_URL}/repositories/123/activity?page=2"
    first = respx.get(f"{API_URL}/repos/o/r/activity").respond(
        json=[_event(3, "2026-10-15T10:00:00Z"), _event(2, "2026-10-15T09:00:00Z")],
        headers={"Link": f'<{page2}>; rel="next"'},
    )
    second = respx.get(page2).respond(
        json=[_event(1, "2026-10-14T09:00:00Z")],
        headers={"Link": f'<{API_URL}/repositories/123/activity?page=3>; rel="next"'},
    )

    events = await client.list_activity("o", "r", "main", since=datetime(2026, 10, 15, tzinfo=UTC))

    assert [e["id"] for e in events] == [3, 2, 1]
    assert first.calls.last.request.url.params["ref"] == "main"
    assert second.call_count == 1  # page 3 is not read: page 2 reached `since`


@respx.mock
async def test_etag_reads_are_scoped_per_subscription(client: GitHubClient) -> None:
    route = respx.get(f"{API_URL}/repos/o/r/commits/main").mock(
        side_effect=[
            httpx.Response(200, text="sha1", headers={"ETag": '"v1"'}),
            httpx.Response(304),
            httpx.Response(200, text="sha1", headers={"ETag": '"v1"'}),
        ]
    )

    assert await client.poll_branch_head("o", "r", "main", scope="s1") == ("sha1", True)
    assert await client.poll_branch_head("o", "r", "main", scope="s1") == ("sha1", False)
    assert route.calls[1].request.headers["If-None-Match"] == '"v1"'
    # Another subscription of the same repository has its own ETag: it sees the value.
    assert await client.poll_branch_head("o", "r", "main", scope="s2") == ("sha1", True)
    assert "If-None-Match" not in route.calls[2].request.headers


@respx.mock
async def test_graphql_errors_are_retried_then_raised(
    client: GitHubClient, sleeps: list[float]
) -> None:
    route = respx.post(f"{API_URL}/graphql").respond(
        json={"data": {"repository": None}, "errors": [{"type": "RATE_LIMITED"}]}
    )

    with pytest.raises(GitHubError, match="RATE_LIMITED"):
        await client.graphql("query { viewer { login } }", {})
    assert route.call_count == 4
    assert sleeps == [1.0, 2.0, 4.0]


@respx.mock
async def test_commit_facts_keep_pull_requests_merged_into_the_default_branch(
    client: GitHubClient,
) -> None:
    def pr(number: int, base: str, merged: str | None, merge_commit: str | None) -> object:
        return {
            "number": number,
            "title": f"PR {number}",
            "url": f"https://github.com/o/r/pull/{number}",
            "body": "body",
            "mergedAt": merged,
            "baseRefName": base,
            "mergeCommit": {"oid": merge_commit} if merge_commit else None,
            "commits": {"totalCount": 2},
            "labels": {"nodes": [{"name": "bug"}]},
        }

    sha = "c" * 40
    route = respx.post(f"{API_URL}/graphql").respond(
        json={
            "data": {
                "repository": {
                    "c0": {
                        "oid": sha,
                        "additions": 10,
                        "deletions": 3,
                        "changedFilesIfAvailable": 2,
                        "associatedPullRequests": {
                            "nodes": [
                                pr(1, "main", "2026-10-15T00:00:00Z", sha),
                                pr(2, "release", "2026-10-15T00:00:00Z", sha),
                                pr(3, "main", None, None),
                            ]
                        },
                    },
                    "c1": None,
                }
            }
        }
    )

    facts = await client.commit_facts("o", "r", [sha, "d" * 40, "not-a-sha"], "main")

    assert list(facts) == [sha]
    assert (facts[sha].additions, facts[sha].deletions, facts[sha].changed_files) == (10, 3, 2)
    assert [p.number for p in facts[sha].pull_requests] == [1]
    assert facts[sha].pull_requests[0].labels == ("bug",)
    query = route.calls.last.request.content.decode()
    assert "not-a-sha" not in query


@respx.mock
async def test_a_rate_limit_pauses_every_request_of_the_client(sleeps: list[float]) -> None:
    now = [1000.0]

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    gh = GitHubClient("t", sleep=fake_sleep, clock=lambda: now[0], max_wait=60)
    respx.get(f"{API_URL}/repositories/1").mock(
        side_effect=[
            httpx.Response(429, headers={"retry-after": "30"}),
            httpx.Response(200, json=REPO_JSON),
        ]
    )
    respx.get(f"{API_URL}/repositories/2").respond(json=REPO_JSON)
    try:
        await gh.get_repository_by_id(1)
        now[0] -= 20  # a request issued 10 s into the pause waits for the rest of it
        gh._paused_until = now[0] + 20
        await gh.get_repository_by_id(2)
    finally:
        await gh.aclose()

    assert sleeps == [30.0, 20.0]


@respx.mock
async def test_tag_refs_and_peeling(client: GitHubClient) -> None:
    respx.get(f"{API_URL}/repos/o/r/git/matching-refs/tags").respond(
        json=[{"ref": "refs/tags/v1", "object": {"sha": "t" * 40, "type": "tag"}}],
        headers={"ETag": '"x"'},
    )
    respx.get(f"{API_URL}/repos/o/r/git/tags/{'t' * 40}").respond(
        json={"object": {"sha": "c" * 40, "type": "commit"}}
    )

    refs, changed = await client.list_tag_refs("o", "r", scope="s")

    assert changed
    assert refs[0]["ref"] == "refs/tags/v1"
    assert await client.peel_tag("o", "r", "t" * 40) == "c" * 40


@respx.mock
async def test_compare(client: GitHubClient) -> None:
    respx.get(f"{API_URL}/repos/o/r/compare/a...b").respond(
        json={"status": "diverged", "ahead_by": 3, "behind_by": 1, "commits": []}
    )

    comparison = await client.compare("o", "r", "a", "b")

    assert (comparison.status, comparison.ahead_by, comparison.behind_by) == ("diverged", 3, 1)
