"""Vietnamese texts sent to subscription chats and to the admin channel (HTML)."""

from datetime import datetime
from zoneinfo import ZoneInfo

from repo_digest.telegram.client import escape_html


def local_time(at: datetime, timezone: str) -> str:
    return f"{at.astimezone(ZoneInfo(timezone)):%H:%M %d/%m/%Y} ({escape_html(timezone)})"


def subscription_confirmed(repo: str, branch: str, cron: str, timezone: str) -> str:
    return (
        f"🔔 Đã đăng ký theo dõi <b>{escape_html(repo)}</b> "
        f"(nhánh <code>{escape_html(branch)}</code>).\n"
        f"Lịch bản tin: <code>{escape_html(cron)}</code> ({escape_html(timezone)}).\n"
        "Đang import dự án; khi xong sẽ báo giờ gửi bản tin đầu tiên."
    )


def chat_moved_here(repo: str, cron: str, timezone: str) -> str:
    return (
        f"🔔 Bản tin của <b>{escape_html(repo)}</b> từ nay được gửi vào nhóm này.\n"
        f"Lịch: <code>{escape_html(cron)}</code> ({escape_html(timezone)})."
    )


def import_ready(repo: str, first_digest_at: datetime, timezone: str) -> str:
    return (
        f"✅ <b>{escape_html(repo)}</b> đã sẵn sàng. "
        f"Bản tin đầu tiên lúc {local_time(first_digest_at, timezone)}."
    )


def import_failed(repo: str, reason: str) -> str:
    return (
        f"❌ Import <b>{escape_html(repo)}</b> thất bại: {escape_html(reason)}\n"
        "Quản trị viên đã được báo."
    )


def admin_import_failed(subscription_id: int, repo: str, reason: str) -> str:
    return (
        f"❌ Import thất bại: subscription #{subscription_id} <b>{escape_html(repo)}</b>\n"
        f"{escape_html(reason)}"
    )


def admin_paused(subscription_id: int, repo: str, reason: str) -> str:
    return (
        f"⏸ Tạm dừng subscription #{subscription_id} <b>{escape_html(repo)}</b>: "
        f"{escape_html(reason)}"
    )


def admin_resumed(subscription_id: int, repo: str) -> str:
    return f"▶️ Đã tự bật lại subscription #{subscription_id} <b>{escape_html(repo)}</b>."


def admin_job_failed(subscription_id: int, kind: str, error: str) -> str:
    return (
        f"⚠️ Job <code>{escape_html(kind)}</code> của subscription #{subscription_id} "
        f"thất bại sau các lần thử lại:\n{escape_html(error[:1500])}"
    )


def admin_note(text: str) -> str:
    return f"📝 {escape_html(text)}"


def admin_heartbeat(by_status: dict[str, int], failed_jobs_24h: int, runs_24h: int) -> str:
    statuses = ", ".join(f"{status}: {count}" for status, count in sorted(by_status.items()))
    return (
        "💓 Repo Digest vẫn chạy.\n"
        f"Subscription: {escape_html(statuses or 'không có')}\n"
        f"24 giờ qua: {runs_24h} lượt chạy, {failed_jobs_24h} job thất bại."
    )


def admin_limitations(subscription_id: int, repo: str, items: list[str]) -> str:
    lines = "\n".join(f"• {escape_html(item)}" for item in items[:10])
    return (
        f"⚠️ Không lấy được một phần dữ liệu của subscription #{subscription_id} "
        f"<b>{escape_html(repo)}</b>:\n{lines}"
    )


def admin_cross_checks(subscription_id: int, repo: str, verdict: str, items: list[str]) -> str:
    title = "giữ bản tin lại" if verdict == "hold" else "cảnh báo"
    lines = "\n".join(f"• {escape_html(item)}" for item in items[:10])
    return (
        f"🔎 Kiểm chứng chéo ({title}) của subscription #{subscription_id} "
        f"<b>{escape_html(repo)}</b>:\n{lines}"
    )


def digest_late(repo: str) -> str:
    return (
        f"⏳ Bản tin của <b>{escape_html(repo)}</b> sẽ đến muộn hơn thường lệ: bước phân tích "
        "đang được thử lại để bản tin đầy đủ và chính xác. Quản trị viên đã được báo."
    )


def model_down(repo: str) -> str:
    return (
        f"⏳ Bản tin của <b>{escape_html(repo)}</b> sẽ đến muộn: model phân tích đang không "
        "phản hồi. Hệ thống tự thử lại và gửi bản tin khi model hoạt động lại; nếu model vẫn "
        "lỗi, bản tin sẽ được gửi không kèm phần phân tích."
    )


def digest_delayed(repo: str) -> str:
    return (
        f"⏳ Bản tin của <b>{escape_html(repo)}</b> đang bị hoãn: dữ liệu từ GitHub chưa khớp "
        "khi kiểm tra chéo. Bản tin sẽ được gửi ngay khi kiểm tra đạt; quản trị viên đã được báo."
    )
