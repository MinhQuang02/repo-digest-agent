"""Rendering a digest as Telegram HTML messages (architecture §12).

The model never writes markup: it returns schema output, and this module turns it
into HTML, escaping ``&``, ``<`` and ``>`` and allowing links only to the
subscribed repository on GitHub. A digest fits in at most three messages of 4096
characters: messages are split on item boundaries, and when three are not enough
the least important items are folded into the "other changes" line.
"""

from dataclasses import dataclass, field, replace

from repo_digest.telegram.client import escape_html

MAX_MESSAGE = 4096
MAX_MESSAGES = 3
MAX_TAGS_SHOWN = 20
# Keep every line far below a message: a line cut in the middle of its markup
# would make Telegram refuse the whole message.
MAX_LINKS_PER_ITEM = 8
MAX_LIMITATIONS_CHARS = 1500
SECTIONS = (
    ("breaking", "💥", "Breaking / bảo mật / API"),
    ("feature", "✨", "Tính năng mới"),
    ("fix", "🐛", "Sửa lỗi đáng kể"),
)
# Folded first when the digest must shrink: the end of the least important section.
FOLD_ORDER = ("fix", "feature", "breaking")


@dataclass(frozen=True)
class Link:
    label: str
    url: str


@dataclass(frozen=True)
class Item:
    section: str  # breaking, feature or fix
    text: str  # plain text, written by the model
    links: tuple[Link, ...] = ()
    groups: int = 1  # change groups this line covers


@dataclass
class DigestView:
    repo: str  # owner/name
    date: str  # local date of the run, dd/mm/yyyy
    branch: str
    changes: int  # pull-request groups
    commits: int
    compare_url: str | None
    rewrites: list[str] = field(default_factory=list)  # history-rewrite warnings
    releases: list[Link] = field(default_factory=list)
    tags: list[Link] = field(default_factory=list)
    tag_changes: list[str] = field(default_factory=list)  # deleted or moved tags
    items: list[Item] = field(default_factory=list)
    rest: int = 0  # changes only counted
    rest_hint: str = ""
    unanalysed: int = 0  # changes the model could not analyse (among the counted ones)
    limitations: list[str] = field(default_factory=list)
    ci_failing_sha: str | None = None  # the default branch's CI is red at this commit
    ci_failing: list[str] = field(default_factory=list)  # its failing checks


def render(view: DigestView) -> list[str]:
    """The digest's messages: at most three, each at most 4096 characters."""
    _check_links(view)
    current = view
    while True:
        messages = _pack(_blocks(current))
        if len(messages) <= MAX_MESSAGES or not current.items:
            return messages[:MAX_MESSAGES]
        current = _fold_one(current)


def _fold_one(view: DigestView) -> DigestView:
    """Move the least important item into the "other changes" count."""
    for section in FOLD_ORDER:
        indexes = [i for i, item in enumerate(view.items) if item.section == section]
        if indexes:
            folded = view.items[indexes[-1]]
            items = view.items[: indexes[-1]] + view.items[indexes[-1] + 1 :]
            return replace(view, items=items, rest=view.rest + folded.groups)
    return view


def _blocks(view: DigestView) -> list[list[str]]:
    header = f"📰 <b>{escape_html(view.repo)}</b> · {escape_html(view.date)}"
    compare = f' · <a href="{view.compare_url}">so sánh</a>' if view.compare_url else ""
    if view.changes == 0:
        summary = "Không có commit hay thay đổi gì mới."
    elif not view.items and view.unanalysed:
        # Never "nothing notable" when part of it was not looked at.
        summary = (
            f"{view.changes} thay đổi ({view.commits} commit), chưa phân tích được hết nội dung"
            f"{compare}"
        )
    elif not view.items:
        summary = (
            f"{view.changes} thay đổi ({view.commits} commit), nhưng không có gì đáng chú ý"
            f"{compare}"
        )
    else:
        summary = f"{view.changes} thay đổi ({view.commits} commit){compare}"
    blocks = [[header, summary]]
    if view.rewrites:
        title = f"⚠️ <b>Lịch sử nhánh {escape_html(view.branch)} bị viết lại</b>"
        blocks.append([title, *(f"• {escape_html(line)}" for line in view.rewrites)])
    if view.releases or view.tags or view.tag_changes:
        lines = []
        shown = [*view.releases, *view.tags]
        if shown:
            links = ", ".join(_link(link) for link in shown[:MAX_TAGS_SHOWN])
            more = len(shown) - MAX_TAGS_SHOWN
            lines.append(
                f"🏷 <b>Release/tag mới</b>: {links}" + (f" và {more} tag khác" if more > 0 else "")
            )
        if view.tag_changes:
            lines.append("🏷 Tag bị xóa/di chuyển: " + escape_html(", ".join(view.tag_changes)))
        blocks.append(lines)
    for section, emoji, title in SECTIONS:
        items = [item for item in view.items if item.section == section]
        if items:
            blocks.append([f"{emoji} <b>{title}</b>", *(_item(item) for item in items)])
    if view.items and view.rest:
        hint = f" ({escape_html(view.rest_hint)})" if view.rest_hint else ""
        link = f' · <a href="{view.compare_url}">xem tất cả</a>' if view.compare_url else ""
        blocks.append([f"➕ Còn {view.rest} thay đổi khác{hint}{link}"])
    if view.ci_failing_sha:
        sha = view.ci_failing_sha
        commit = f'<a href="https://github.com/{view.repo}/commit/{sha}"><code>{sha[:7]}</code></a>'
        checks = escape_html(", ".join(view.ci_failing[:5]))
        blocks.append(
            [
                f"❌ <b>CI nhánh {escape_html(view.branch)} đang đỏ</b> ở {commit}"
                + (f": {checks}" if checks else "")
            ]
        )
    if view.limitations:
        text = "; ".join(view.limitations)
        if len(text) > MAX_LIMITATIONS_CHARS:
            text = text[: MAX_LIMITATIONS_CHARS - 1] + "…"
        blocks.append([f"ℹ️ Giới hạn của lần review này: {escape_html(text)}"])
    return blocks


def _item(item: Item) -> str:
    links = ", ".join(_link(link) for link in item.links[:MAX_LINKS_PER_ITEM])
    if len(item.links) > MAX_LINKS_PER_ITEM:
        links += f" +{len(item.links) - MAX_LINKS_PER_ITEM}"
    return f"• {escape_html(item.text.strip())}" + (f" ({links})" if links else "")


def _link(link: Link) -> str:
    return f'<a href="{escape_html(link.url)}">{escape_html(link.label)}</a>'


def _pack(blocks: list[list[str]]) -> list[str]:
    """Join blocks into messages, splitting only between blocks or, if needed, lines."""
    messages: list[str] = []
    current = ""
    for block in blocks:
        text = "\n".join(block)
        candidate = f"{current}\n\n{text}" if current else text
        if len(candidate) <= MAX_MESSAGE:
            current = candidate
            continue
        if current:
            messages.append(current)
        current = ""
        for line in block if len(text) > MAX_MESSAGE else [text]:
            line = line[:MAX_MESSAGE]
            candidate = f"{current}\n{line}" if current else line
            if len(candidate) <= MAX_MESSAGE:
                current = candidate
            else:
                messages.append(current)
                current = line
    if current:
        messages.append(current)
    return messages


def _check_links(view: DigestView) -> None:
    prefix = f"https://github.com/{view.repo}/"
    urls = [view.compare_url] if view.compare_url else []
    urls += [link.url for link in [*view.releases, *view.tags]]
    urls += [link.url for item in view.items for link in item.links]
    for url in urls:
        if not url.startswith(prefix) or any(c in url for c in '"<> '):
            raise ValueError(f"link outside the repository: {url!r}")
