"""The chat agent's tools: read-only and bound to the group's scope (architecture §13.2).
The admin group's agent also has ``ADMIN_TOOLS`` (§13.8)."""

from repo_digest.chat.tools.admin import ADMIN_TOOLS
from repo_digest.chat.tools.code import find_symbol, list_dir, read_file, read_guide, search_code
from repo_digest.chat.tools.digests import (
    change_analysis,
    digest_status,
    list_digests,
    list_repos,
    pending_changes,
    read_digest,
)
from repo_digest.chat.tools.github import (
    github_checks,
    github_commits,
    github_file,
    github_issue,
    github_list,
    github_pull,
    github_search,
)
from repo_digest.chat.tools.history import blame, get_diff, git_log, show_commit
from repo_digest.chat.tools.memory import search_chat_history

TOOLS = (
    list_repos, digest_status, list_digests, read_digest, change_analysis, pending_changes,
    read_guide, list_dir, read_file, search_code, find_symbol,
    git_log, show_commit, get_diff, blame,
    github_search, github_issue, github_pull, github_list, github_file, github_commits,
    github_checks, search_chat_history,
)  # fmt: skip

__all__ = ["ADMIN_TOOLS", "TOOLS"]
