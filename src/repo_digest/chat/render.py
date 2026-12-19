"""Answers as Telegram HTML (architecture §13.2, ADR 0016 layer 1).

The agent writes a small markdown subset: bold, italic, inline code, fenced code
blocks, bullets, headings and links. Code converts it, escaping everything else,
so the model never writes markup. Links are allowed only to
``https://github.com/<a repository of the group>/…``; any other URL is shown as
non-clickable code text. ``#123`` and commit SHAs link to the repository the
question is about; in the admin group ``#123`` names a subscription, digest or job,
so only ``owner/name#123`` links there. The asker's mention is added by code in front. An answer is
split on paragraph boundaries (never inside a code block) into at most three
messages.
"""

import html
import re
from dataclasses import dataclass

from repo_digest.telegram.client import escape_html

MAX_MESSAGE = 4096
MAX_MESSAGES = 3

_FENCE = re.compile(r"^```([\w+#.-]*)[^\n]*\n(.*?)^```[ \t]*$", re.MULTILINE | re.DOTALL)
_INLINE = re.compile(
    r"(?P<code>`[^`\n]+`)"
    r"|(?P<link>\[(?P<label>[^\]\n]+)\]\((?P<href>[^)\s]+)\))"
    r"|(?P<bold>\*\*(?P<bold_in>[^\n]+?)\*\*|__(?P<bold_in2>[^\n]+?)__)"
    r"|(?P<italic>(?<![\w*])\*(?![\s*])(?P<it_in>[^*\n]+?)(?<!\s)\*(?![\w*])"
    r"|(?<![\w_])_(?![\s_])(?P<it_in2>[^_\n]+?)(?<!\s)_(?![\w_]))"
    r"|(?P<url>https?://[^\s<>()\[\]`\"']+[^\s<>()\[\]`\"'.,;:!?])"
    r"|(?P<ref>(?<![\w/#&;])(?:(?P<ref_repo>[\w.-]+/[\w.-]+))?#(?P<number>\d{1,7})\b)"
    r"|(?P<sha>(?<![\w/@.-])(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}(?![\w/-]))"
)
_HEADING = re.compile(r"^#{1,6}\s+(.*)$")
_BULLET = re.compile(r"^(\s*)[-*+]\s+(.*)$")
_TAG = re.compile(r"<[^>]+>")


@dataclass(frozen=True)
class LinkPolicy:
    repos: tuple[str, ...]  # owner/name of the group's repositories
    focus: str | None = None  # the repository bare #123 and SHAs refer to
    bare_refs: bool = True  # bare #123 is an issue or pull request (not in the admin group)

    def allowed(self, url: str) -> bool:
        if any(c in url for c in "\"'<> "):
            return False
        lowered = url.lower()
        return any(
            lowered == f"https://github.com/{repo.lower()}"
            or lowered.startswith(f"https://github.com/{repo.lower()}/")
            for repo in self.repos
        )

    def repo(self, name: str) -> str | None:
        return next((r for r in self.repos if r.lower() == name.lower()), None)


def render_answer(markdown: str, *, prefix: str, policy: LinkPolicy) -> list[str]:
    """The answer's messages; the first starts with ``prefix`` (the asker's mention)."""
    blocks = [
        block for kind, body in _split_blocks(markdown) for block in _render(kind, body, policy)
    ]
    return _pack([prefix, *blocks] if prefix else blocks)


def to_plain(text: str) -> str:
    """Telegram HTML as plain text, for when Telegram refuses the markup."""
    return html.unescape(_TAG.sub("", text))


def _split_blocks(markdown: str) -> list[tuple[str, str]]:
    """Fenced code blocks and paragraphs, in order."""
    blocks: list[tuple[str, str]] = []
    text = markdown.replace("\r\n", "\n").strip()
    position = 0
    for match in _FENCE.finditer(text):
        blocks += [("text", p) for p in _paragraphs(text[position : match.start()])]
        blocks.append((f"code:{match.group(1)}", match.group(2).rstrip("\n")))
        position = match.end()
    blocks += [("text", p) for p in _paragraphs(text[position:])]
    return blocks


def _paragraphs(text: str) -> list[str]:
    return [p.strip("\n") for p in re.split(r"\n\s*\n", text) if p.strip()]


def _render(kind: str, body: str, policy: LinkPolicy) -> list[str]:
    if kind.startswith("code:"):
        language = kind.removeprefix("code:")
        attr = f' class="language-{escape_html(language)}"' if language else ""
        # A block too long for one message is split on line boundaries.
        chunks, current = [], ""
        for line in body.split("\n"):
            candidate = f"{current}\n{line}" if current else line
            if current and len(escape_html(candidate)) > MAX_MESSAGE - 200:
                chunks.append(current)
                candidate = line
            current = candidate
        chunks.append(current)
        return [
            f"<pre><code{attr}>{escape_html(chunk[: MAX_MESSAGE - 200])}</code></pre>"
            for chunk in chunks
        ]
    lines = []
    for line in body.split("\n"):
        if heading := _HEADING.match(line):
            lines.append(f"<b>{_inline(heading.group(1), policy)}</b>")
        elif bullet := _BULLET.match(line):
            indent = "  " * (len(bullet.group(1)) // 2)
            lines.append(f"{indent}• {_inline(bullet.group(2), policy)}")
        else:
            lines.append(_inline(line, policy))
    return ["\n".join(lines)]


def _inline(text: str, policy: LinkPolicy) -> str:
    out = []
    position = 0
    for match in _INLINE.finditer(text):
        out.append(escape_html(text[position : match.start()]))
        out.append(_token(match, policy))
        position = match.end()
    out.append(escape_html(text[position:]))
    return "".join(out)


def _token(match: re.Match[str], policy: LinkPolicy) -> str:
    if code := match.group("code"):
        return f"<code>{escape_html(code[1:-1])}</code>"
    if match.group("link"):
        label, href = match.group("label"), match.group("href")
        if policy.allowed(href):
            return f'<a href="{escape_html(href)}">{escape_html(label)}</a>'
        return f"{escape_html(label)} (<code>{escape_html(href)}</code>)"
    if match.group("bold"):
        inner = match.group("bold_in") or match.group("bold_in2") or ""
        return f"<b>{_inline(inner, policy)}</b>"
    if match.group("italic"):
        inner = match.group("it_in") or match.group("it_in2") or ""
        return f"<i>{_inline(inner, policy)}</i>"
    if url := match.group("url"):
        if policy.allowed(url):
            return f'<a href="{escape_html(url)}">{escape_html(url)}</a>'
        return f"<code>{escape_html(url)}</code>"
    if match.group("ref"):
        named = match.group("ref_repo")
        repo = policy.repo(named) if named else policy.focus if policy.bare_refs else None
        if repo is None:
            return escape_html(match.group("ref"))
        url = f"https://github.com/{repo}/issues/{match.group('number')}"
        return f'<a href="{escape_html(url)}">{escape_html(match.group("ref"))}</a>'
    sha = match.group("sha")
    if policy.focus is None:
        return escape_html(sha)
    return f'<a href="https://github.com/{escape_html(policy.focus)}/commit/{sha}">{sha}</a>'


def _pack(blocks: list[str]) -> list[str]:
    """Join blocks into messages of at most 4096 characters, splitting only between
    blocks (a paragraph longer than a message is split between its lines)."""
    messages: list[str] = []
    current = ""
    for block in blocks:
        pieces = [block] if len(block) <= MAX_MESSAGE else split_lines(block)
        for piece in pieces:
            candidate = f"{current}\n\n{piece}" if current else piece
            if len(candidate) <= MAX_MESSAGE:
                current = candidate
            else:
                messages.append(current)
                current = piece
    if current:
        messages.append(current)
    return messages


def split_lines(block: str) -> list[str]:
    """Messages of at most 4096 characters, split between lines (also command replies)."""
    pieces, current = [], ""
    for line in block.split("\n"):
        candidate = f"{current}\n{line}" if current else line
        if current and len(candidate) > MAX_MESSAGE:
            pieces.append(current)
            candidate = line
        current = candidate
    pieces.append(current)
    return pieces
