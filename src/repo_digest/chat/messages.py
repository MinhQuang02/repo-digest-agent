"""Vietnamese texts of the chat service (HTML; values are escaped here)."""

from collections.abc import Sequence
from datetime import datetime
from zoneinfo import ZoneInfo

from repo_digest.chat.updates import Sender
from repo_digest.telegram.client import escape_html


def mention(sender: Sender) -> str:
    """A clickable mention of the asker (it notifies them); plain text for an anonymous admin."""
    if sender.anonymous_admin:
        return f"<b>{escape_html(sender.name)}</b>"
    return f'<a href="tg://user?id={sender.id}">{escape_html(sender.name)}</a>'


def welcome(chat_id: int) -> str:
    return (
        "👋 Chào cả nhóm, mình là Repo Digest. Mình theo dõi các repo GitHub của nhóm, gửi "
        "bản tin thay đổi hằng ngày và trả lời câu hỏi về các repo đó khi được @mention.\n"
        f"Chat id của nhóm: <code>{chat_id}</code>.\n"
        "Admin dùng <code>/subscribe &lt;link repo&gt;</code> để bắt đầu theo dõi; gõ /help để "
        "xem hướng dẫn."
    )


def no_subscription() -> str:
    return (
        "Nhóm này chưa theo dõi repo nào nên mình chưa có gì để trả lời. Admin của nhóm có thể "
        "dùng <code>/subscribe &lt;link repo GitHub&gt;</code> để bắt đầu."
    )


def empty_question(asker: Sender) -> str:
    return (
        f"{mention(asker)}, bạn muốn hỏi gì về các repo của nhóm? Hãy @mention mình kèm câu "
        "hỏi, hoặc gõ /help."
    )


def placeholder(asker: Sender, activity: str = "🔎 Đang tìm hiểu câu hỏi của bạn…") -> str:
    return f"{mention(asker)} {escape_html(activity)}"


ACTIVITY_READING_CODE = "📖 Đang đọc mã nguồn…"
ACTIVITY_HISTORY = "🗂 Đang xem lịch sử commit…"
ACTIVITY_GITHUB = "🐙 Đang tra GitHub…"
ACTIVITY_DIGESTS = "📰 Đang xem bản tin và lịch chạy…"
ACTIVITY_MEMORY = "🧠 Đang xem lại trao đổi trước…"
ACTIVITY_WRITING = "✍️ Đang viết câu trả lời…"


def timed_out(asker: Sender, minutes: int) -> str:
    return (
        f"{mention(asker)} ⏳ Xin lỗi, vì lý do kỹ thuật (model phản hồi chậm) mình chưa trả lời "
        f"kịp trong {minutes} phút. Bạn thử hỏi lại sau ít phút nhé."
    )


def model_down(asker: Sender) -> str:
    return (
        f"{mention(asker)} ⏳ Model phân tích đang không phản hồi nên mình chưa trả lời được. "
        "Quản trị viên đã được báo; bạn thử lại sau nhé."
    )


def failure(asker: Sender) -> str:
    return (
        f"{mention(asker)} ⚠️ Mình gặp lỗi khi xử lý câu hỏi này. Quản trị viên đã được báo; "
        "bạn thử hỏi lại nhé."
    )


def busy(asker: Sender) -> str:
    return (
        f"{mention(asker)}, nhóm đang có nhiều câu hỏi chờ trả lời; bạn đợi một chút rồi hỏi "
        "lại nhé."
    )


def stale(asker: Sender) -> str:
    return (
        f"{mention(asker)}, xin lỗi, mình vừa bị gián đoạn nên bỏ lỡ câu hỏi này. Bạn hỏi lại "
        "giúp mình nhé."
    )


def not_admin() -> str:
    return "Lệnh này chỉ admin của nhóm dùng được."


def unknown_repo(repos: Sequence[str]) -> str:
    listed = ", ".join(f"<code>{escape_html(r)}</code>" for r in repos) or "(chưa có)"
    return f"Nhóm này không theo dõi repo đó. Các repo đang theo dõi: {listed}."


def subscription_status(status: str, reason: str | None) -> str:
    names = {
        "active": "đang hoạt động",
        "importing": "đang import",
        "paused": "tạm dừng",
        "failed": "import lỗi",
    }
    text = names.get(status, status)
    return f"{text}: {reason}" if reason else text


def local_time(at: datetime | None, timezone: str) -> str:
    if at is None:
        return "chưa có"
    return f"{at.astimezone(ZoneInfo(timezone)):%H:%M %d/%m/%Y}"


HELP = """\
🤖 <b>Repo Digest</b>: mình theo dõi các repo GitHub của nhóm, gửi bản tin thay đổi theo \
lịch và trả lời câu hỏi về các repo đó.

<b>Hỏi</b>: @mention mình kèm câu hỏi, hoặc trả lời (reply) một tin của mình (kể cả bản \
tin). Ví dụ: "@{bot} PR nào trong bản tin hôm nay ảnh hưởng tới API?", "@{bot} hàm X nằm ở \
đâu và làm gì?", "@{bot} bản tin hôm nay đã chạy chưa?". Mình đọc bản tin đã gửi, mã nguồn \
ở lần đồng bộ gần nhất, lịch sử commit, issue và pull request trên GitHub; chỉ trả lời về \
các repo nhóm đang theo dõi.

<b>Lệnh cho mọi thành viên</b>
/repos: các repo nhóm theo dõi, lịch và bản tin gần nhất
/status &lt;repo&gt;: tiến độ bản tin hôm nay, lần đồng bộ gần nhất
/memory: mình nhớ gì về nhóm và về bạn
/forget_me: xóa những gì mình biết về bạn
/alerts [repo]: cảnh báo tức thì (release, CI, bảo mật, PR…); admin bấm nút để bật/tắt
/watch [repo]: các quy tắc theo dõi pull request
/help: hướng dẫn này

<b>Lệnh cho admin</b>
/subscribe &lt;link repo&gt; [cron] [múi giờ]: theo dõi repo (mặc định <code>{cron}</code>, \
{timezone})
/unsubscribe &lt;repo&gt;: ngừng theo dõi (cần xác nhận)
/schedule &lt;repo&gt; &lt;cron&gt; [múi giờ]: đổi lịch bản tin
/run &lt;repo&gt;: chạy bản tin ngay
/rebaseline &lt;repo&gt;: viết lại guide dự án
/retry &lt;repo&gt;: thử lại import bị lỗi
/watch [repo] add path:src/auth/** label:security author:alice keyword:breaking: báo khi \
có PR mở hoặc merge khớp một quy tắc
/watch [repo] remove &lt;số|all&gt;: bỏ quy tắc
/forget: xóa trí nhớ của nhóm

&lt;repo&gt; là <code>owner/name</code>, <code>name</code> hoặc số id của subscription."""


def help_text(bot: str, cron: str, timezone: str) -> str:
    return HELP.format(bot=escape_html(bot), cron=escape_html(cron), timezone=escape_html(timezone))


# Commands shown in Telegram's menu for group chats (setMyCommands).
MENU = (
    ("help", "Hướng dẫn dùng bot"),
    ("repos", "Các repo nhóm đang theo dõi"),
    ("status", "Tiến độ bản tin của một repo"),
    ("memory", "Bot nhớ gì về nhóm và về bạn"),
    ("forget_me", "Xóa những gì bot biết về bạn"),
    ("alerts", "Cảnh báo tức thì: xem, bật/tắt"),
    ("watch", "Quy tắc theo dõi pull request"),
    ("subscribe", "Admin: theo dõi một repo"),
    ("unsubscribe", "Admin: ngừng theo dõi một repo"),
    ("schedule", "Admin: đổi lịch bản tin"),
    ("run", "Admin: chạy bản tin ngay"),
    ("rebaseline", "Admin: viết lại guide dự án"),
    ("retry", "Admin: thử lại import lỗi"),
    ("forget", "Admin: xóa trí nhớ của nhóm"),
)


ADMIN_HELP = """\
🛡 <b>Nhóm admin</b>: lệnh ở đây áp dụng cho mọi nhóm bot đang phục vụ; thông báo sự cố \
của worker và chat agent cũng gửi về đây. Bạn cũng có thể @mention mình để hỏi tự do về \
mọi nhóm, ví dụ "@{bot} hôm nay bản tin nào lỗi, vì sao?" (mình chỉ đọc; muốn thay đổi \
thì dùng lệnh).

<b>Theo dõi</b> (mọi thành viên nhóm admin)
/groups: các nhóm, số repo, câu hỏi 24 giờ qua
/subs [chat id]: mọi subscription, hoặc của một nhóm
/sub &lt;id&gt;: chi tiết một subscription: lịch, đồng bộ, bản tin, job
/digests: bản tin hôm nay của từng subscription
/jobs: job đang chạy, đang chờ và lỗi 24 giờ qua
/chatstats [giờ]: hỏi đáp theo nhóm (mặc định 24 giờ)
/health: GLM, quota GitHub, ổ đĩa, worker, chat
/config [lọc]: cấu hình đang dùng
/memory &lt;chat id&gt;: trí nhớ của một nhóm

<b>Điều khiển</b> (admin của nhóm admin)
/set &lt;KEY&gt; &lt;giá trị&gt;: đổi một cấu hình; /unset &lt;KEY&gt;: về mặc định
/subscribe &lt;chat id&gt; &lt;link repo&gt; [cron] [múi giờ]: theo dõi repo cho một nhóm
/unsubscribe &lt;id&gt;: ngừng theo dõi (cần xác nhận)
/schedule &lt;id&gt; &lt;cron&gt; [múi giờ]: đổi lịch bản tin
/run, /rebaseline, /retry &lt;id&gt;: chạy bản tin ngay, viết lại guide, thử lại import
/alerts &lt;id&gt;, /watch &lt;id&gt; …: cảnh báo tức thì và quy tắc theo dõi của một subscription
/forget &lt;chat id&gt;: xóa trí nhớ của một nhóm (cần xác nhận)
/announce &lt;all|chat id,…&gt; &lt;nội dung&gt;: gửi thông báo tới các nhóm (xem trước, rồi \
<code>/announce confirm</code>; <code>/announce cancel</code> để hủy)

&lt;id&gt; là số subscription (xem /subs), hoặc <code>owner/name</code> khi chỉ một nhóm \
theo dõi repo đó. Token, khóa API, URL endpoint và chat id của nhóm admin không xem hay \
đổi được từ Telegram: dùng <code>make vm-config</code>."""

# The admin group's menu (setMyCommands for that chat only).
ADMIN_MENU = (
    ("help", "Lệnh của nhóm admin"),
    ("groups", "Các nhóm bot phục vụ"),
    ("subs", "Mọi subscription"),
    ("sub", "Chi tiết một subscription"),
    ("digests", "Bản tin hôm nay"),
    ("jobs", "Job đang chạy, chờ, lỗi"),
    ("chatstats", "Thống kê hỏi đáp"),
    ("health", "Sức khỏe hệ thống"),
    ("config", "Cấu hình đang dùng"),
    ("set", "Admin: đổi một cấu hình"),
    ("unset", "Admin: đưa cấu hình về mặc định"),
    ("subscribe", "Admin: theo dõi repo cho một nhóm"),
    ("unsubscribe", "Admin: ngừng theo dõi"),
    ("schedule", "Admin: đổi lịch bản tin"),
    ("run", "Admin: chạy bản tin ngay"),
    ("rebaseline", "Admin: viết lại guide dự án"),
    ("retry", "Admin: thử lại import lỗi"),
    ("alerts", "Cảnh báo tức thì của một subscription"),
    ("watch", "Quy tắc theo dõi PR của một subscription"),
    ("forget", "Admin: xóa trí nhớ của một nhóm"),
    ("announce", "Admin: gửi thông báo tới các nhóm"),
)


def admin_question_hint() -> str:
    return (
        "Đây là nhóm admin, nhưng chưa nhóm nào theo dõi repo nên mình chưa có gì để trả lời. "
        "Gõ /help để xem các lệnh của nhóm admin."
    )


def announcement(text: str) -> str:
    """An operator's announcement as the groups see it: their text, escaped, lines kept."""
    return f"📢 <b>Thông báo từ quản trị viên</b>\n\n{escape_html(text)}"


def not_group_admin() -> str:
    return "Lệnh này chỉ admin của nhóm admin dùng được."


def admin_chat_failure(kind: str, chat_id: int, detail: str) -> str:
    return (
        f"💬 Chat agent ({escape_html(kind)}) ở nhóm <code>{chat_id}</code>: "
        f"{escape_html(detail[:800])}"
    )


# Instant alerts and watch rules (ADR 0025)

ALERT_KINDS: dict[str, tuple[str, dict[str, str]]] = {
    "release": (
        "🚀 Release mới",
        {"off": "tắt", "stable": "bản chính thức", "all": "cả pre-release"},
    ),
    "tag": ("🏷 Tag", {"off": "tắt", "changes": "khi bị xóa/dời", "all": "cả tag mới"}),
    "force_push": ("⚠️ Force-push", {"off": "tắt", "on": "bật"}),
    "ci": (
        "🧪 CI nhánh chính",
        {"off": "tắt", "failures": "khi đỏ", "changes": "khi đỏ và xanh lại"},
    ),
    "security": (
        "🛡 Bảo mật",
        {
            "off": "tắt",
            "critical": "chỉ critical",
            "high": "từ high",
            "medium": "từ medium",
            "all": "mọi mức",
        },
    ),
    "watch": ("👀 PR khớp quy tắc", {"off": "tắt", "on": "bật"}),
}
RULE_TYPES = {"path": "đường dẫn", "label": "label", "author": "tác giả", "keyword": "từ khóa"}


def alert_choice(kind: str, value: str) -> str:
    name, options = ALERT_KINDS[kind]
    return f"{name}: {options.get(value, value)}"


def alerts_panel(repo: str, settings: dict[str, str], rules: int, ci: str | None) -> str:
    lines = [
        f"🔔 <b>Cảnh báo tức thì: {escape_html(repo)}</b>",
        "Ngoài bản tin theo lịch, mình báo ngay vào nhóm khi có chuyện. Mặc định tắt hết; "
        "admin bấm một nút để chuyển sang mức kế tiếp.",
        "",
    ]
    for kind, value in settings.items():
        line = f"• {escape_html(alert_choice(kind, value))}"
        if kind == "watch":
            line += f" ({rules} quy tắc; xem /watch)" if rules else " (chưa có quy tắc; xem /watch)"
        lines.append(line)
    if ci:
        lines += ["", ci]
    return "\n".join(lines)


def alerts_pick(repos: list[str]) -> str:
    return (
        f"🔔 Nhóm theo dõi {len(repos)} repo. Chọn repo để xem và chỉnh cảnh báo tức thì, "
        "hoặc gõ <code>/alerts &lt;repo&gt;</code>."
    )


def alert_changed(kind: str, value: str) -> str:
    return f"Đã đổi: {alert_choice(kind, value)}"


def alerts_all_off(repo: str) -> str:
    return f"🔕 Đã tắt mọi cảnh báo tức thì của {repo}."


def alerts_not_admin() -> str:
    return "Chỉ admin của nhóm mới đổi được cảnh báo; bạn vẫn xem được trạng thái."


def alerts_usage() -> str:
    kinds = ", ".join(f"<code>{k}</code>" for k in ALERT_KINDS)
    return (
        "Cú pháp: <code>/alerts [repo]</code> để xem và bấm nút, hoặc "
        "<code>/alerts &lt;repo&gt; &lt;loại&gt; &lt;mức&gt;</code>, "
        f"<code>/alerts &lt;repo&gt; off</code>. Loại: {kinds}."
    )


def watch_list(repo: str, rules: list[str], on: bool) -> str:
    head = f"👀 <b>Quy tắc theo dõi PR: {escape_html(repo)}</b>"
    if not rules:
        body = "Chưa có quy tắc nào."
    else:
        body = "\n".join(
            f"{i}. <code>{escape_html(rule)}</code>" for i, rule in enumerate(rules, 1)
        )
        body += "\nCảnh báo PR khớp quy tắc: " + ("bật" if on else "tắt (bật ở /alerts)")
    return (
        f"{head}\n{body}\n\nMình báo ngay khi có pull request mới mở hoặc vừa merge khớp một "
        "quy tắc. Admin thêm: <code>/watch [repo] add path:src/auth/** label:security "
        "author:alice keyword:breaking</code>; bỏ: "
        "<code>/watch [repo] remove &lt;số|all&gt;</code>."
    )


def watch_added(repo: str, rules: list[str], turned_on: bool) -> str:
    text = f"✅ Đã thêm {len(rules)} quy tắc cho <b>{escape_html(repo)}</b>: " + ", ".join(
        f"<code>{escape_html(r)}</code>" for r in rules
    )
    if turned_on:
        text += "\nCảnh báo PR khớp quy tắc đã được bật (tắt ở /alerts)."
    return text


def watch_removed(repo: str, count: int) -> str:
    return f"🗑 Đã bỏ {count} quy tắc của <b>{escape_html(repo)}</b>."


def alerts_summary(settings: dict[str, str]) -> str:
    on = [
        f"{ALERT_KINDS[kind][0]} ({ALERT_KINDS[kind][1].get(value, value)})"
        for kind, value in settings.items()
        if kind in ALERT_KINDS and value != "off"
    ]
    if not on:
        return "🔔 Cảnh báo tức thì: tắt hết (bật ở /alerts)"
    return "🔔 Cảnh báo tức thì: " + escape_html(", ".join(on))


SECURITY_NAMES = {
    "dependabot": "Dependabot",
    "code_scanning": "code scanning",
    "secret_scanning": "secret scanning",
    "advisory": "advisory",
}


def security_summary(summary: dict[str, object] | None) -> str | None:
    """Open security alerts as the last check counted them; None if not watched."""
    if not summary:
        return None
    parts = []
    open_counts = summary.get("open") or {}
    if isinstance(open_counts, dict):
        for source, counts in open_counts.items():
            if isinstance(counts, dict) and counts:
                detail = ", ".join(
                    f"{counts[level]} {level}"
                    for level in ("critical", "high", "medium", "low")
                    if counts.get(level)
                )
                parts.append(f"{SECURITY_NAMES.get(source, source)} {detail}")
    text = "🛡 Bảo mật: " + ("; ".join(parts) + " đang mở" if parts else "không có cảnh báo mở")
    unavailable = summary.get("unavailable") or {}
    if isinstance(unavailable, dict) and unavailable:
        names = ", ".join(SECURITY_NAMES.get(str(k), str(k)) for k in unavailable)
        text += f" (không đọc được: {names}; tính năng tắt trên repo hoặc token thiếu quyền)"
    return escape_html(text)
