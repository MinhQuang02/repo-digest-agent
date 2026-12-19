import re

from repo_digest.chat.agent import answer_problems, wants_detail
from repo_digest.chat.render import MAX_MESSAGE, LinkPolicy, render_answer, split_lines, to_plain

POLICY = LinkPolicy(("sgl-project/sglang", "pallets/flask"), focus="sgl-project/sglang")
MENTION = '<a href="tg://user?id=1">Alice</a>,'


def links(html: str) -> list[str]:
    return re.findall(r'href="([^"]+)"', html)


def test_markdown_subset_is_rendered_and_everything_else_escaped() -> None:
    [html] = render_answer(
        "## Kết luận\n**Có**, hàm `run<T>()` & *mới*.\n- một\n- hai <b>x</b>",
        prefix=MENTION,
        policy=POLICY,
    )

    assert html.startswith(MENTION + "\n\n<b>Kết luận</b>\n<b>Có</b>")
    assert "<code>run&lt;T&gt;()</code> &amp; <i>mới</i>" in html
    assert "• một\n• hai &lt;b&gt;x&lt;/b&gt;" in html


def test_links_only_to_the_groups_repositories() -> None:
    [html] = render_answer(
        "[PR](https://github.com/sgl-project/sglang/pull/5) "
        "[khác](https://github.com/other/secret/pull/1) "
        "https://evil.example/x https://github.com/pallets/flask/issues/3",
        prefix="",
        policy=POLICY,
    )

    assert links(html) == [
        "https://github.com/sgl-project/sglang/pull/5",
        "https://github.com/pallets/flask/issues/3",
    ]
    assert "khác (<code>https://github.com/other/secret/pull/1</code>)" in html
    assert "<code>https://evil.example/x</code>" in html


def test_a_lookalike_repository_is_not_linked() -> None:
    [html] = render_answer(
        "https://github.com/sgl-project/sglang-evil/pull/1 "
        '[x](https://github.com/sgl-project/sglang"onclick=1)',
        prefix="",
        policy=POLICY,
    )

    assert links(html) == []


def test_issue_numbers_and_shas_link_to_the_focused_repository() -> None:
    [html] = render_answer(
        "Xem #42, pallets/flask#7, other/repo#9 và commit 1a2b3c4d (không phải deadbeef1).",
        prefix="",
        policy=POLICY,
    )

    assert links(html) == [
        "https://github.com/sgl-project/sglang/issues/42",
        "https://github.com/pallets/flask/issues/7",
        "https://github.com/sgl-project/sglang/commit/1a2b3c4d",
        "https://github.com/sgl-project/sglang/commit/deadbeef1",
    ]
    assert "other/repo#9" in html


def test_without_a_focus_bare_references_stay_text() -> None:
    [html] = render_answer("#42 và 1a2b3c4d", prefix="", policy=LinkPolicy(("a/b", "c/d")))

    assert links(html) == []


def test_in_the_admin_group_only_named_references_link() -> None:
    policy = LinkPolicy(("a/b", "c/d"), focus="a/b", bare_refs=False)

    [html] = render_answer("#3 a/b: xem c/d#42 và 1a2b3c4d", prefix="", policy=policy)

    assert links(html) == [
        "https://github.com/c/d/issues/42",
        "https://github.com/a/b/commit/1a2b3c4d",
    ]
    assert html.startswith("#3 a/b")


def test_code_blocks_are_kept_whole_and_escaped() -> None:
    [html] = render_answer(
        "Ví dụ:\n\n```python\nif a < b:\n\n    print('**x**')\n```\nXong.",
        prefix="",
        policy=POLICY,
    )

    assert "<pre><code class=\"language-python\">if a &lt; b:\n\n    print('**x**')" in html
    assert html.endswith("</code></pre>\n\nXong.")


def test_long_answers_split_on_paragraphs_into_messages_that_fit() -> None:
    paragraph = "Một đoạn giải thích khá dài về module này. " * 40
    answer = "\n\n".join([paragraph] * 5)

    parts = render_answer(answer, prefix=MENTION, policy=POLICY)

    assert 2 <= len(parts) <= 3
    assert all(len(p) <= MAX_MESSAGE for p in parts)
    assert parts[0].startswith(MENTION)
    assert sum(p.count("Một đoạn") for p in parts) == 200  # nothing lost


def test_plain_fallback_strips_markup() -> None:
    assert to_plain('<b>a</b> &lt;x&gt; <a href="u">l</a>') == "a <x> l"


def test_answer_checks() -> None:
    def problems(text: str, **kwargs: object) -> list[str]:
        options: dict[str, object] = {"soft_limit": 200, "lenient": False} | kwargs
        return answer_problems(text, policy=POLICY, prefix_chars=40, **options)  # type: ignore[arg-type]

    assert problems("Câu trả lời đầy đủ.") == []
    assert problems("  ") == ["the answer is empty: write the answer to the question"]
    assert "do not write HTML" in problems("Dùng <b>đậm</b>.")[0]
    assert problems("Ví dụ:\n```html\n<b>x</b>\n```\nXong.") == []  # HTML inside code is fine
    assert problems("Template dùng thẻ `<div>` và `</table>` để bọc bảng.") == []
    assert "looks cut off" in problems("Các bước gồm (một, hai")[0]
    assert problems("Như sau:\n```\nx = 1\n```") == []
    long = "Một câu dài. " * 30
    assert "more than 200" in problems(long)[0]
    assert problems(long, lenient=True) == []
    huge = ("Một dòng khá dài trong một đoạn. " * 4 + "\n") * 120
    assert "three Telegram messages" in problems(huge, lenient=True)[0]
    assert "a line is too long" in problems("x" * 3500 + ".", lenient=True)[0]
    # Seen live once the tools were closed: GLM's own tool-call syntax as the answer.
    fake = '<tool_call>github_search\nkind="pr"\nquery="GLM-4.5 in:title"</arg_value>/>'
    assert len(problems(fake)) == 1
    assert "tool call written as text" in problems(fake)[0]
    assert problems("Parser GLM nhận `<tool_call>` và `<arg_value>` trong output.") == []


def test_wants_detail() -> None:
    assert wants_detail("Giải thích chi tiết luồng scheduler")
    assert wants_detail("list all open PRs")
    assert not wants_detail("PR #12 làm gì?")


def test_long_command_replies_split_between_lines() -> None:
    lines = [f"• <code>KEY_{i}</code> = {'x' * 90}" for i in range(120)]

    parts = split_lines("\n".join(lines))

    assert len(parts) > 1
    assert all(len(part) <= MAX_MESSAGE for part in parts)
    assert "\n".join(parts).split("\n") == lines  # nothing lost, no line cut
