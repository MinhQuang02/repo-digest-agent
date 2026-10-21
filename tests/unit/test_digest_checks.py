from datetime import UTC, datetime
from pathlib import Path

from repo_digest.digest.analysis import GroupAnalysisResult, check_analysis
from repo_digest.digest.compose import DigestDraft, DigestEntry, check_coverage, fallback_draft
from repo_digest.digest.groups import ChangeGroup
from repo_digest.guide.sections import SECTIONS, assemble
from repo_digest.guide.update import (
    GuideUpdate,
    SectionUpdate,
    check_update,
    parse_guide,
    stale_sections,
)
from tests.agents import SECTION_TEXT


def draft(entries: list[tuple[str, list[str]]], rest: list[str]) -> DigestDraft:
    return DigestDraft(
        entries=[DigestEntry(section="feature", groups=g, text=t) for t, g in entries],
        rest=rest,
        rest_hint="",
    )


def test_coverage_requires_every_group_exactly_once() -> None:
    keys = ["pr-1", "pr-2", "direct"]

    assert check_coverage(draft([("Thêm A", ["pr-1", "pr-2"])], ["direct"]), keys) == []
    problems = check_coverage(draft([("Thêm A", ["pr-1", "pr-9"])], ["pr-1"]), keys)
    assert any("missing" in p and "pr-2" in p and "direct" in p for p in problems)
    assert any("not groups" in p and "pr-9" in p for p in problems)
    assert any("more than once" in p and "pr-1" in p for p in problems)
    linked = check_coverage(draft([("Xem https://x.org", ["pr-1"])], ["pr-2", "direct"]), keys)
    assert any("no links" in p for p in linked)


def test_analysis_key_files_must_be_changed_files() -> None:
    group = ChangeGroup("pr-1", "squash", ["a" * 40], None, "a" * 40, None,
                        files=[{"path": "src/x.py", "old_path": None}])  # fmt: skip
    ok = GroupAnalysisResult(importance="high", category="feature", breaking=False,
                             summary="Thêm X.", key_files=["src/x.py"])  # fmt: skip
    assert check_analysis(ok, group) == []
    bad = ok.model_copy(update={"key_files": ["src/y.py"], "summary": "Xem https://a.b"})
    problems = check_analysis(bad, group)
    assert any("key_files" in p for p in problems)
    assert any("links" in p for p in problems)


def test_guide_round_trip_and_update_checks(tmp_path: Path) -> None:
    (tmp_path / "python").mkdir()
    (tmp_path / "python" / "app.py").write_text("print(1)\n")
    (tmp_path / "README.md").write_text("# Demo\n")
    sections = {s.name: f"Body of {s.name}." for s in SECTIONS}
    guide = assemble("o/r", "a" * 40, "glm", sections, datetime(2026, 10, 16, tzinfo=UTC))
    assert parse_guide(guide) == sections

    good = GuideUpdate(updates=[SectionUpdate(section="recent_changes", markdown=SECTION_TEXT,
                                              reason="new")])  # fmt: skip
    assert check_update(good, tmp_path) == []
    no_recent = GuideUpdate(updates=[SectionUpdate(section="overview", markdown=SECTION_TEXT,
                                                   reason="x")])  # fmt: skip
    assert any("recent_changes" in p for p in check_update(no_recent, tmp_path))
    long_text = SECTION_TEXT * 20
    too_long = GuideUpdate(
        updates=[SectionUpdate(section="recent_changes", markdown=long_text, reason="x")]
    )
    assert any("too long" in p for p in check_update(too_long, tmp_path))
    too_many = GuideUpdate(updates=[
        SectionUpdate(section=name, markdown=SECTION_TEXT, reason="x")
        for name in ("recent_changes", "overview", "architecture", "hot_spots")
    ])  # fmt: skip
    assert any("at most 2 sections" in p for p in check_update(too_many, tmp_path))


def test_stale_sections_must_be_rewritten_and_do_not_count_toward_the_cap(
    tmp_path: Path,
) -> None:
    (tmp_path / "python").mkdir()
    (tmp_path / "python" / "app.py").write_text("print(1)\n")
    (tmp_path / "README.md").write_text("# Demo\n")
    moved = SECTION_TEXT.replace("python/app.py", "experimental/router/app.py")
    sections = {s.name: SECTION_TEXT for s in SECTIONS} | {
        "overview": moved, "architecture": moved, "hot_spots": moved, "recent_changes": moved,
    }  # fmt: skip

    stale = stale_sections(tmp_path, sections)

    assert sorted(stale) == ["architecture", "hot_spots", "overview"]  # recent: always rewritten
    assert any("experimental/router/app.py" in issue for issue in stale["overview"])

    def update(*names: str) -> GuideUpdate:
        return GuideUpdate.model_validate({"updates": [
            {"section": n, "markdown": SECTION_TEXT, "reason": "x"}
            for n in ("recent_changes", *names)
        ]})  # fmt: skip

    forgot = check_update(update("overview"), tmp_path, stale)
    assert any("stale sections too (architecture, hot_spots)" in p for p in forgot)
    assert check_update(update(*stale, "module_map", "conventions"), tmp_path, stale) == []
    three = update(*stale, "module_map", "conventions", "direction")
    too_many = check_update(three, tmp_path, stale)
    assert any("at most 2 sections besides recent_changes and the stale" in p for p in too_many)


def test_fallback_draft_keeps_notable_groups_with_their_summaries() -> None:
    def analysis(importance: str, category: str, breaking: bool = False) -> dict[str, object]:
        return {"importance": importance, "category": category, "breaking": breaking,
                "summary": f"{importance} {category}"}  # fmt: skip

    fallback = fallback_draft({
        "pr-1": analysis("medium", "fix"),
        "pr-2": analysis("high", "refactor"),
        "pr-3": analysis("medium", "performance"),
        "pr-4": analysis("low", "feature"),
        "pr-5": analysis("medium", "other", breaking=True),
        "pr-6": analysis("medium", "feature") | {"summary": "x" * 400},
    })  # fmt: skip

    assert [(e.section, e.groups) for e in fallback.entries] == [
        ("feature", ["pr-2"]), ("fix", ["pr-1"]), ("breaking", ["pr-5"]), ("feature", ["pr-6"]),
    ]  # fmt: skip
    assert fallback.rest == ["pr-3", "pr-4"]
    assert len(fallback.entries[-1].text) == 400  # the whole summary, never cut
    coverage = check_coverage(fallback, [f"pr-{i}" for i in range(1, 7)])
    assert [p for p in coverage if "characters" not in p] == []  # every group exactly once


def test_cut_off_or_overlong_texts_are_sent_back_to_be_rewritten() -> None:
    from repo_digest.digest.text import looks_cut

    assert looks_cut("fix crash khi đặt --fp4-gemm-backend marlin (dense linear chuyển sang")
    assert looks_cut("tối ưu hiệu năng PD/")
    assert looks_cut("thêm flag `--grpc-port")
    assert not looks_cut("Thêm flag --grpc-port (experimental) cho router.")
    assert not looks_cut("CI, test, refactor")

    cut = DigestDraft(
        entries=[DigestEntry(section="feature", groups=["a"], text="Thêm backend (mới cho")],
        rest=["b"],
        rest_hint="tài liệu, deps/",
    )
    problems = check_coverage(cut, ["a", "b"])
    assert any("entry 1 looks cut off" in p for p in problems)
    assert any("rest_hint looks cut off" in p for p in problems)

    long = draft([("x" * 351 + ".", ["a"])], ["b"])
    [problem] = check_coverage(long, ["a", "b"])
    assert "rewrite it shorter as complete sentences; never cut it off" in problem
    assert check_coverage(draft([("x" * 349 + ".", ["a"])], ["b"]), ["a", "b"]) == []


def test_analysis_summaries_are_complete_and_bounded() -> None:
    group = ChangeGroup(key="pr-1", style="squash", commits=["a" * 40], base=None, head=None,
                        prefilter=None, files=[{"path": "x.py"}])  # fmt: skip

    def result(summary: str) -> GroupAnalysisResult:
        return GroupAnalysisResult(importance="high", category="fix", breaking=False,
                                   summary=summary, key_files=["x.py"])  # fmt: skip

    assert check_analysis(result("Sửa lỗi crash khi tải model."), group) == []
    assert any("cut off" in p for p in check_analysis(result("Sửa lỗi crash khi (dùng"), group))
    assert any("more than 400" in p for p in check_analysis(result("x" * 401 + "."), group))
