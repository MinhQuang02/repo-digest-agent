from pathlib import Path

import pytest

from repo_digest.gitmirror.mirror import (
    DiskSpaceError,
    GitError,
    GitLimits,
    Mirror,
    ObjectUnavailableError,
    auth_env,
)
from tests.gitrepo import Origin


@pytest.fixture
def origin(tmp_path: Path) -> Origin:
    repo = Origin(tmp_path / "origin")
    repo.commit("initial", {"README.md": "hello\n", "src/app.py": "print(1)\n"})
    return repo


@pytest.fixture
def mirror(tmp_path: Path, origin: Origin) -> Mirror:
    return Mirror(tmp_path / "subscriptions" / "1" / "mirror.git", origin.url, GitLimits(),
                  protocols="file")  # fmt: skip


async def test_clone_is_bare_blobless_and_configured(mirror: Mirror, origin: Origin) -> None:
    await mirror.clone("main")

    assert mirror.exists()
    assert (mirror.path / "objects" / "info" / "commit-graph").exists() or any(
        (mirror.path / "objects" / "info").glob("commit-graphs*")
    )
    config = (mirror.path / "config").read_text()
    assert "partialclonefilter = blob:none" in config
    assert "auto = 0" in config
    assert await mirror.rev_list(origin.head()) == [origin.head()]
    assert not list(mirror.path.parent.glob("*.tmp-*"))


async def test_a_token_reaches_git_only_through_its_environment(
    tmp_path: Path, origin: Origin
) -> None:
    token = "github_pat_never_stored"
    mirror = Mirror(tmp_path / "m.git", origin.url, GitLimits(), protocols="file", token=token)

    await mirror.clone("main")
    await mirror.ensure_url()

    env = auth_env(token)
    assert env["GIT_CONFIG_KEY_0"] == "http.https://github.com/.extraHeader"
    assert env["GIT_CONFIG_VALUE_0"].startswith("Authorization: Basic ")
    assert token not in env["GIT_CONFIG_VALUE_0"]  # base64 of x-access-token:<token>
    stored = "".join(p.read_text(errors="replace") for p in mirror.path.rglob("*") if p.is_file()
                     and p.suffix not in (".pack", ".idx"))  # fmt: skip
    assert token not in stored
    assert "extraHeader" not in (mirror.path / "config").read_text()
    assert token not in mirror.url


async def test_clone_refuses_when_disk_is_short(tmp_path: Path, origin: Origin) -> None:
    mirror = Mirror(tmp_path / "m.git", origin.url, GitLimits(), protocols="file",
                    min_free_bytes=2**62)  # fmt: skip

    with pytest.raises(DiskSpaceError, match="free"):
        await mirror.clone("main")
    assert not mirror.exists()


async def test_fetch_by_sha_and_history(mirror: Mirror, origin: Origin) -> None:
    await mirror.clone("main")
    base = origin.head()
    first = origin.commit("feat: one", {"src/app.py": "print(2)\n"})
    second = origin.commit("fix: two", {"src/util.py": "x = 1\n"})

    await mirror.fetch(second, "refs/digest/head")

    assert await mirror.rev_list(second, f"^{base}") == [first, second]
    assert await mirror.is_ancestor(base, second)
    assert not await mirror.is_ancestor(second, base)
    info = (await mirror.commits([first, second]))[second]
    assert info.parents == (first,)
    assert info.subject == "fix: two"
    assert info.author_email == "alice@example.com"


async def test_force_pushed_commits_can_be_fetched_and_pinned(
    mirror: Mirror, origin: Origin
) -> None:
    await mirror.clone("main")
    base = origin.head()
    temporary = origin.commit("wip: temporary", {"src/app.py": "print('wip')\n"})
    origin.reset(base)
    replacement = origin.commit("feat: final", {"src/app.py": "print('final')\n"})

    await mirror.fetch(replacement, "refs/digest/head")
    await mirror.fetch(temporary, f"refs/digest/pinned/{temporary}")

    assert await mirror.rev_list(temporary, f"^{replacement}") == [temporary]
    changes = await mirror.changes(base, temporary)
    assert [(c.raw.path, c.additions, c.deletions) for c in changes] == [("src/app.py", 1, 1)]


async def test_unknown_sha_is_reported_as_unavailable(mirror: Mirror) -> None:
    await mirror.clone("main")

    with pytest.raises(ObjectUnavailableError):
        await mirror.fetch("1" * 40, "refs/digest/pinned/x")


async def test_changes_detect_renames_binaries_and_deletions(
    mirror: Mirror, origin: Origin
) -> None:
    body = "".join(f"line {i}\n" for i in range(50))
    base = origin.commit("prepare", {"docs/guide.md": body, "old.txt": "bye\n"})
    head = origin.commit(
        "change",
        {
            "docs/guide.md": None,
            "docs/manual.md": body + "one more\n",
            "old.txt": None,
            "logo.png": b"\x89PNG\r\n\x1a\n\x00\x01\x02",
            "README.md": "hello\nworld\n",
        },
    )
    await mirror.clone("main")

    raw = await mirror.raw_changes(base, head)  # trees only
    assert {c.status for c in raw} == {"A", "D", "M"}
    wanted = {oid for c in raw for oid in (c.old_blob, c.new_blob)}
    fetched = await mirror.prefetch_trees([f"{base}^{{tree}}", f"{head}^{{tree}}"], wanted)
    assert fetched == len(wanted - {"0" * 40})
    assert not await mirror.missing_blobs([f"{head}^{{tree}}"]) & wanted

    changes = {c.raw.path: c for c in await mirror.changes(base, head)}
    assert changes["docs/manual.md"].raw.status == "R"
    assert changes["docs/manual.md"].raw.old_path == "docs/guide.md"
    assert (changes["docs/manual.md"].additions, changes["docs/manual.md"].deletions) == (1, 0)
    assert changes["logo.png"].additions is None
    assert changes["old.txt"].raw.status == "D"
    assert (changes["README.md"].additions, changes["README.md"].deletions) == (1, 0)
    sizes = await mirror.blob_sizes([changes["README.md"].raw.new_blob])
    assert sizes == {changes["README.md"].raw.new_blob: len("hello\nworld\n")}
    patch = await mirror.patch(base, head, ["README.md"])
    assert "+world" in patch


async def test_missing_blobs_are_listed_without_fetching(mirror: Mirror, origin: Origin) -> None:
    head = origin.commit("more", {"src/app.py": "print(3)\n"})
    await mirror.clone("main")
    raw = await mirror.raw_changes(origin.head("HEAD~1"), head)
    tree = f"{head}^{{tree}}"

    assert raw[0].new_blob in await mirror.missing_blobs([tree])
    assert raw[0].new_blob in await mirror.missing_blobs([tree])  # listing did not fetch
    assert await mirror.prefetch_trees([tree], [raw[0].new_blob]) == 1
    assert raw[0].new_blob not in await mirror.missing_blobs([tree])
    assert await mirror.has_commit(head)
    assert not await mirror.has_commit("2" * 40)


async def test_root_commit_diff_against_empty_tree(mirror: Mirror, origin: Origin) -> None:
    await mirror.clone("main")
    root = origin.head()
    await mirror.prefetch_trees([f"{root}^{{tree}}"])

    changes = await mirror.changes(None, root)

    assert sorted(c.raw.path for c in changes) == ["README.md", "src/app.py"]
    assert all(c.raw.status == "A" for c in changes)


async def test_submodule_pointer_changes(mirror: Mirror, origin: Origin) -> None:
    origin.git("update-index", "--add", "--cacheinfo", f"160000,{'a' * 40},vendor/lib")
    head = origin.commit("add submodule")
    await mirror.clone("main")

    raw = await mirror.raw_changes(origin.head("HEAD~1"), head)

    assert [(c.path, c.is_submodule, c.new_blob) for c in raw] == [("vendor/lib", True, "a" * 40)]


async def test_linguist_attributes_at_a_commit(mirror: Mirror, origin: Origin) -> None:
    head = origin.commit(
        "attributes",
        {
            ".gitattributes": "gen/** linguist-generated\nthird/** linguist-vendored=true\n",
            "gen/api.py": "x\n",
            "third/lib.js": "y\n",
        },
    )
    await mirror.clone("main")

    attrs = await mirror.attributes(
        head, ["gen/api.py", "third/lib.js", "src/app.py"],
        ["linguist-generated", "linguist-vendored"],
    )  # fmt: skip

    assert attrs == {"gen/api.py": {"linguist-generated"}, "third/lib.js": {"linguist-vendored"}}


async def test_snapshot_extracts_the_tree(tmp_path: Path, mirror: Mirror, origin: Origin) -> None:
    head = origin.commit("more", {"src/pkg/mod.py": "VALUE = 1\n"})
    await mirror.clone("main")

    await mirror.snapshot(head, tmp_path / "ws")

    assert (tmp_path / "ws" / "src" / "pkg" / "mod.py").read_text() == "VALUE = 1\n"
    assert (tmp_path / "ws" / "README.md").exists()


async def test_merge_commits_and_first_parent_history(mirror: Mirror, origin: Origin) -> None:
    base = origin.head()
    origin.git("checkout", "--quiet", "-b", "feature")
    side = origin.commit("feat: side", {"src/side.py": "s = 1\n"})
    origin.git("checkout", "--quiet", "main")
    origin.commit("fix: main", {"README.md": "hi\n"})
    merge = origin.merge("feature", "Merge pull request #7 from feature")
    await mirror.clone("main")

    mainline = await mirror.rev_list(merge, f"^{base}", first_parent=True)
    everything = await mirror.rev_list(merge, f"^{base}")

    assert mainline[-1] == merge
    assert side not in mainline
    assert set(everything) == set(mainline) | {side}
    assert len((await mirror.commits([merge]))[merge].parents) == 2


async def test_remote_tags_are_peeled(mirror: Mirror, origin: Origin) -> None:
    head = origin.head()
    origin.git("tag", "light", head)
    origin.git("tag", "-a", "v1", "-m", "v1", head)
    await mirror.clone("main")

    tags = await mirror.remote_tags()

    assert tags["light"] == (head, head)
    assert tags["v1"][1] == head
    assert tags["v1"][0] != head  # the annotated tag object


async def test_arguments_that_could_be_options_are_refused(mirror: Mirror) -> None:
    await mirror.clone("main")

    with pytest.raises(GitError, match="unexpected git argument"):
        await mirror.fetch("--upload-pack=touch /tmp/x", "refs/digest/x")
    with pytest.raises(GitError, match="unexpected git argument"):
        await mirror.rev_list("--all")
    with pytest.raises(GitError, match="unexpected git argument"):
        await mirror.update_ref("refs/heads/main", "1" * 40)
    assert not await mirror.has_commit("-p")
