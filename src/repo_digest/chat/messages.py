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
/help: hướng dẫn này

<b>Lệnh cho admin</b>
/subscribe &lt;link repo&gt; [cron] [múi giờ]: theo dõi repo (mặc định <code>{cron}</code>, \
{timezone})
/unsubscribe &lt;repo&gt;: ngừng theo dõi (cần xác nhận)
/schedule &lt;repo&gt; &lt;cron&gt; [múi giờ]: đổi lịch bản tin
/run &lt;repo&gt;: chạy bản tin ngay
/rebaseline &lt;repo&gt;: viết lại guide dự án
/retry &lt;repo&gt;: thử lại import bị lỗi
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
