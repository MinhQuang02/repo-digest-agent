import pytest

from repo_digest.tracking.noise import (
    DEFAULT_CI_GLOBS,
    DEFAULT_TEST_GLOBS,
    classify,
    matches_any,
    parse_globs,
)


@pytest.mark.parametrize(
    ("path", "attributes", "binary", "size", "expected"),
    [
        ("python/sglang/srt/server.py", (), False, 1000, None),
        ("uv.lock", (), False, 10, "lockfile"),
        ("web/package-lock.json", (), False, 10, "lockfile"),
        ("third_party/flash/attn.cu", (), False, 10, "vendored"),
        ("src/vendor/lib.go", (), False, 10, "vendored"),
        ("src/x.py", ("linguist-vendored",), False, 10, "vendored"),
        ("src/api_pb2.py", (), False, 10, "generated"),
        ("dist/app.min.js", (), False, 10, "generated"),
        ("src/schema.py", ("linguist-generated",), False, 10, "generated"),
        ("docs/logo.png", (), True, 10, "binary"),
        ("data/table.csv", (), False, 5_000_000, "large"),
    ],
)
def test_classify(
    path: str, attributes: tuple[str, ...], binary: bool, size: int, expected: str | None
) -> None:
    assert classify(path, attributes=attributes, binary=binary, size=size, max_bytes=1_000_000) == (
        expected
    )


@pytest.mark.parametrize(
    ("path", "ci", "tests"),
    [
        (".github/workflows/ci.yml", True, False),
        ("docker/Dockerfile.rocm", True, False),
        ("Dockerfile", True, False),
        ("test/srt/test_server.py", False, True),
        ("python/sglang/test/runners.py", False, True),
        ("python/sglang/srt/models/llama_test.py", False, True),
        ("web/app.spec.ts", False, True),
        ("python/sglang/srt/server.py", False, False),
        ("docs/testing.md", False, False),
    ],
)
def test_default_globs(path: str, ci: bool, tests: bool) -> None:
    assert matches_any(path, DEFAULT_CI_GLOBS) is ci
    assert matches_any(path, DEFAULT_TEST_GLOBS) is tests


def test_single_star_stays_within_a_directory() -> None:
    assert matches_any("a/b.py", ["a/*.py"])
    assert not matches_any("a/b/c.py", ["a/*.py"])
    assert matches_any("a/b/c.py", ["a/**"])


def test_parse_globs() -> None:
    assert parse_globs(" .github/** , tests/**,, ") == (".github/**", "tests/**")
