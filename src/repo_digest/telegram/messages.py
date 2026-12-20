"""Vietnamese texts sent to subscription chats and to the admin channel (HTML)."""

from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from repo_digest.telegram.client import escape_html


def local_time(at: datetime, timezone: str) -> str:
    return f"{at.astimezone(ZoneInfo(timezone)):%H:%M %d/%m/%Y} ({escape_html(timezone)})"


def subscription_confirmed(
    repo: str, branch: str, cron: str, timezone: str, *, private: bool = False
) -> str:
    text = (
        f"🔔 Đã đăng ký theo dõi <b>{escape_html(repo)}</b> "
        f"(nhánh <code>{escape_html(branch)}</code>).\n"
        f"Lịch bản tin: <code>{escape_html(cron)}</code> ({escape_html(timezone)}).\n"
        "Đang import dự án; khi xong sẽ báo giờ gửi bản tin đầu tiên."
    )
    if private:
        text += (
            "\n🔒 Đây là repo private: bản tin, cảnh báo và câu trả lời về code của nó sẽ "
            "hiện cho mọi thành viên nhóm này."
        )
    return text + "\nCảnh báo tức thì (release, CI, bảo mật…) đang tắt; bật bằng /alerts."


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


# Instant alerts (ADR 0025): one message per subscription and sync, lines built by code.

MAX_ALERT_LINES = 12
SECURITY_SOURCES = {
    "dependabot": "Dependabot",
    "code_scanning": "Code scanning",
    "secret_scanning": "Secret scanning",
    "advisory": "Advisory",
}
SEVERITY = {"critical": "critical", "high": "high", "medium": "medium", "low": "low"}


def repo_url(repo: str, url: str | None) -> str | None:
    """``url`` if it points into the repository on github.com (links built by code may
    only go there), else None."""
    if url and url.lower().startswith(f"https://github.com/{repo.lower()}/"):
        return url
    return None


def _link(text: str, url: str | None) -> str:
    return f'<a href="{escape_html(url)}">{text}</a>' if url else text


def _commit(repo: str, sha: str) -> str:
    return _link(f"<code>{sha[:7]}</code>", f"https://github.com/{repo}/commit/{sha}")


def alert_release(repo: str, tag: str, url: str | None, prerelease: bool) -> str:
    label = _link(f"<b>{escape_html(tag)}</b>", repo_url(repo, url))
    return f"🚀 Release mới {label}" + (" (pre-release)" if prerelease else "")


def alert_tag(repo: str, change: str, name: str, old: str | None, new: str | None) -> str:
    tag = f"<code>{escape_html(name)}</code>"
    if change == "deleted":
        return f"🗑 Tag {tag} bị xóa" + (f" (từng ở {_commit(repo, old)})" if old else "")
    if change == "moved" and old and new:
        return f"🔀 Tag {tag} bị dời: {_commit(repo, old)} → {_commit(repo, new)}"
    return f"🏷 Tag mới {tag}" + (f" ở {_commit(repo, new)}" if new else "")


def alert_force_push(repo: str, branch: str, removed: int | None, actor: str | None) -> str:
    gone = f" bỏ {removed} commit khỏi nhánh" if removed else ""
    who = f" (bởi {escape_html(actor)})" if actor else ""
    return f"⚠️ Force-push trên <code>{escape_html(branch)}</code>{gone}{who}"


def alert_ci(
    repo: str, branch: str, event: str, sha: str, failing: list[dict[str, str | None]]
) -> str:
    where = f"nhánh <code>{escape_html(branch)}</code>"
    if event == "recovered":
        return f"✅ CI {where} xanh lại ở {_commit(repo, sha)}"
    checks = ", ".join(
        _link(escape_html(str(f["name"])), repo_url(repo, f.get("url"))) for f in failing
    )
    return f"❌ CI {where} đỏ ở {_commit(repo, sha)}" + (f": {checks}" if checks else "")


def alert_security(
    repo: str, source: str, severity: str, title: str, detail: str | None, url: str | None
) -> str:
    level = (
        ""
        if source == "secret_scanning"
        else f" <b>{escape_html(SEVERITY.get(severity, severity))}</b>"
    )
    what = _link(escape_html(title[:160]), repo_url(repo, url))
    extra = f" ({escape_html(detail[:80])})" if detail and source != "advisory" else ""
    return f"🛡 {SECURITY_SOURCES.get(source, source)}{level}: {what}{extra}"


def alert_watch(
    repo: str, number: int, title: str, url: str | None, author: str | None, event: str,
    rules: list[str],
) -> str:  # fmt: skip
    pull = _link(f"#{number}", repo_url(repo, url))
    state = "vừa merge" if event == "merged" else "mới mở"
    who = f" của {escape_html(author)}" if author else ""
    matched = ", ".join(f"<code>{escape_html(r)}</code>" for r in rules[:3])
    return f"👀 PR {pull} {state}{who}: {escape_html(title[:160])} · khớp {matched}"


def alert_message(repo: str, lines: list[str]) -> str:
    shown = lines[:MAX_ALERT_LINES]
    text = f"🔔 <b>{escape_html(repo)}</b>\n" + "\n".join(f"• {line}" for line in shown)
    if len(lines) > len(shown):
        text += f"\n• … và {len(lines) - len(shown)} cảnh báo khác (hỏi mình để xem chi tiết)"
    return text + "\n<i>Chỉnh cảnh báo: /alerts</i>"


def ci_status(repo: str, branch: str, ci: dict[str, Any] | None) -> str | None:
    """One line on the default branch's CI for status replies; None if never read."""
    if not ci:
        return None
    state = ci.get("state")
    where = f"CI <code>{escape_html(branch)}</code>"
    sha = str(ci.get("sha") or "")
    if state == "passing":
        return f"✅ {where}: xanh ở {_commit(repo, sha)}"
    if state == "failing":
        failing = ci.get("failing") or []
        names = ", ".join(escape_html(str(f["name"])) for f in failing if isinstance(f, dict))
        return f"❌ {where}: đỏ ở {_commit(repo, sha)}" + (f" ({names})" if names else "")
    if state == "pending":
        return f"⏳ {where}: đang chạy"
    if state == "unavailable":
        return f"❔ {where}: không đọc được"
    return f"➖ {where}: chưa có CI"
