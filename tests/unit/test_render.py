import pytest

from repo_digest.telegram.render import MAX_MESSAGE, DigestView, Item, Link, render

REPO = "sgl-project/sglang"
PR = "https://github.com/sgl-project/sglang/pull/"
COMPARE = "https://github.com/sgl-project/sglang/compare/a...b"


def view(**changes: object) -> DigestView:
    base = DigestView(
        repo=REPO, date="16/10/2026", branch="main", changes=42, commits=57, compare_url=COMPARE
    )
    for key, value in changes.items():
        setattr(base, key, value)
    return base


def test_full_digest_in_priority_order() -> None:
    [message] = render(
        view(
            rewrites=["Force-push lúc 14:02 loại 2 commit (a1b2c3d, e4f5a6b)"],
            releases=[Link("v0.5.4", "https://github.com/sgl-project/sglang/releases/tag/v0.5.4")],
            items=[
                Item("fix", "Sửa rò KV cache <streaming>", (Link("#12370", PR + "12370"),)),
                Item("feature", "Hỗ trợ EAGLE-3 cho Qwen3", (Link("#12350", PR + "12350"),)),
                Item(
                    "breaking", "Đổi tên --mem-fraction & bỏ cờ cũ", (Link("#12345", PR + "12345"),)
                ),
            ],
            rest=36,
            rest_hint="CI, test, refactor…",
            limitations=["không lấy được 1 commit bị ghi đè"],
        )
    )

    lines = message.splitlines()
    assert lines[0] == "📰 <b>sgl-project/sglang</b> · 16/10/2026"
    assert lines[1] == f'42 thay đổi (57 commit) · <a href="{COMPARE}">so sánh</a>'
    order = [message.index(s) for s in ("⚠️", "🏷", "💥", "✨", "🐛", "➕", "ℹ️")]
    assert order == sorted(order)
    assert "Đổi tên --mem-fraction &amp; bỏ cờ cũ" in message
    assert "&lt;streaming&gt;" in message
    assert f'(<a href="{PR}12345">#12345</a>)' in message
    assert "➕ Còn 36 thay đổi khác (CI, test, refactor…)" in message


def test_quiet_and_empty_digests_still_show_releases_and_rewrites() -> None:
    quiet = render(view(rest=42))[0]
    assert "42 thay đổi (57 commit), nhưng không có gì đáng chú ý" in quiet
    assert "➕" not in quiet

    tag = Link("v1", "https://github.com/sgl-project/sglang/releases/tag/v1")
    empty = render(view(changes=0, commits=0, compare_url=None, tags=[tag], rewrites=["x"]))[0]
    assert "Không có commit hay thay đổi gì mới." in empty
    assert "v1</a>" in empty
    assert "⚠️" in empty


def test_links_outside_the_repository_are_refused() -> None:
    bad = Item("feature", "x", (Link("#1", "https://evil.example/pull/1"),))
    with pytest.raises(ValueError, match="outside the repository"):
        render(view(items=[bad]))
    sneaky = Item(
        "feature", "x", (Link("#1", 'https://github.com/sgl-project/sglang/" onclick="x'),)
    )
    with pytest.raises(ValueError, match="outside the repository"):
        render(view(items=[sneaky]))


def test_long_digests_split_on_items_and_fold_into_three_messages() -> None:
    text = "Một thay đổi khá dài để kiểm tra việc chia tin nhắn theo ranh giới mục. " * 3
    items = [
        Item(section, f"{text} {i}", (Link(f"#{i}", f"{PR}{i}"),))
        for i, section in enumerate(["breaking"] * 20 + ["feature"] * 80 + ["fix"] * 80)
    ]

    messages = render(view(items=items, rest=5))

    assert len(messages) == 3
    assert all(len(m) <= MAX_MESSAGE for m in messages)
    joined = "\n".join(messages)
    assert joined.count("💥") == 1
    assert all(f"#{i}<" in joined for i in range(20))  # breaking changes are kept
    assert "🐛" not in joined or joined.count("#") < 180
    shown = sum(joined.count(f">#{i}<") for i in range(180))
    assert f"➕ Còn {5 + 180 - shown} thay đổi khác" in joined
    for message in messages:  # no item line was cut in half
        assert all(line.startswith(("•", "📰", "💥", "✨", "🐛", "➕", "4")) or not line
                   for line in message.splitlines())  # fmt: skip


def test_lines_stay_short_enough_to_keep_their_markup_whole() -> None:
    links = tuple(Link(f"#{n}", f"{PR}{n}") for n in range(60))
    [message] = render(
        view(
            items=[Item("feature", "Cập nhật docs cho 60 model", links, groups=60)],
            limitations=["giới hạn rất dài " * 40] * 10,
        )
    )

    item = next(line for line in message.splitlines() if line.startswith("• "))
    assert item.count("<a ") == 8
    assert item.endswith(f'<a href="{PR}7">#7</a> +52)')
    assert len(message) < MAX_MESSAGE
    assert message.endswith("…")


def test_unanalysed_changes_are_never_called_unremarkable() -> None:
    [message] = render(view(changes=3, commits=4, rest=3, unanalysed=2))

    assert "3 thay đổi (4 commit), chưa phân tích được hết nội dung" in message
    assert "không có gì đáng chú ý" not in message
    [quiet] = render(view(changes=3, commits=4, rest=3))
    assert "nhưng không có gì đáng chú ý" in quiet
