"""Operator commands (ADR 0005). Values never appear in arguments, output or logs.

    repo-digest-manage set-config KEY     value from stdin, or a hidden prompt
    repo-digest-manage unset-config KEY
    repo-digest-manage list-config        keys and update times only
    repo-digest-manage check-config       validate the worker, api and chat configuration
    repo-digest-manage apply-env-config   write configuration keys set in the environment
    repo-digest-manage print-compose      the compose.yaml that runs this image
    repo-digest-manage print-env          a starter .env with fresh database passwords
    repo-digest-manage ensure-api-role    login role for the api service
    repo-digest-manage ensure-chat-role   login role for the chat service
    repo-digest-manage ensure-readonly-role  login role for browsing the data
    repo-digest-manage run-digest ID [--from SHA] [--wait]
                                          queue a digest now and print its outcome

`ensure-api-role` reads the role's password from API_DATABASE_PASSWORD and its name
from API_DATABASE_USER (default `repo_digest_api`); it creates the role or updates
its password, and makes it a member of `digest_api`. `ensure-readonly-role` does the
same from READONLY_DATABASE_PASSWORD and READONLY_DATABASE_USER (default
`repo_digest_readonly`) for `digest_readonly`, and skips when no password is set.
`ensure-chat-role` does the same from CHAT_DATABASE_PASSWORD and CHAT_DATABASE_USER
(default `repo_digest_chat`) for `digest_chat` (row-level security, ADR 0016), and
also skips when no password is set.

`apply-env-config` (run by the `migrate` service at every start, ADR 0023) writes every
configuration key that is set in its environment, when the table holds another value;
keys absent from the environment are left as they are. It prints the names of the keys
it wrote and of the required keys still missing, never a value.
"""

import argparse
import asyncio
import getpass
import json
import os
import re
import secrets
import sys
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import delete, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncEngine

from repo_digest.config import (
    KNOWN_KEYS,
    ConfigError,
    env_config,
    get_settings,
    load_chat_config,
    load_worker_config,
    missing_required,
    require_llm,
)
from repo_digest.scheduler.queue import enqueue
from repo_digest.storage.db import create_engine, session_factory
from repo_digest.storage.models import (
    Configuration,
    Delivery,
    Digest,
    JobKind,
    Run,
    Subscription,
    SubscriptionStatus,
)

_ROLE_NAME = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")
API_GROUP = "digest_api"
READONLY_GROUP = "digest_readonly"
CHAT_GROUP = "digest_chat"
# compose.yaml and compose.env.example: the repository root, which is /app in the image.
DEPLOY_FILES = Path(__file__).resolve().parents[2]
# Filled with fresh random values by print-env (URL-safe: they go into database URLs).
GENERATED_SECRETS = (
    "POSTGRES_PASSWORD", "API_DATABASE_PASSWORD", "CHAT_DATABASE_PASSWORD", "API_PASSWORD",
)  # fmt: skip


class UsageError(Exception):
    pass


def read_value(key: str) -> str:
    value = getpass.getpass(f"{key}: ") if sys.stdin.isatty() else sys.stdin.read()
    value = value.strip()
    if not value:
        raise UsageError(f"empty value for {key}")
    return value


def check_key(key: str) -> str:
    key = key.upper()
    if key not in KNOWN_KEYS:
        raise UsageError(f"unknown key {key}; known keys: {', '.join(sorted(KNOWN_KEYS))}")
    return key


async def set_config(engine: AsyncEngine, key: str, value: str) -> None:
    stmt = insert(Configuration).values(key=key, value=value)
    stmt = stmt.on_conflict_do_update(
        index_elements=[Configuration.key], set_={"value": value, "updated_at": text("now()")}
    )
    async with engine.begin() as conn:
        await conn.execute(stmt)


async def unset_config(engine: AsyncEngine, key: str) -> bool:
    async with engine.begin() as conn:
        result = await conn.execute(delete(Configuration).where(Configuration.key == key))
    return bool(result.rowcount)


async def list_config(engine: AsyncEngine) -> list[tuple[str, str]]:
    async with engine.connect() as conn:
        rows = await conn.execute(
            select(Configuration.key, Configuration.updated_at).order_by(Configuration.key)
        )
        return [(key, updated.isoformat(timespec="seconds")) for key, updated in rows]


async def apply_env_config(
    engine: AsyncEngine, environ: Mapping[str, str]
) -> tuple[list[str], list[str]]:
    """Write the keys set in ``environ`` whose stored value differs (so an unchanged
    restart does not make the worker reload); returns the keys written and the required
    keys still missing."""
    wanted = env_config(environ)
    async with engine.begin() as conn:
        rows = await conn.execute(select(Configuration.key, Configuration.value))
        stored = {str(key): str(value) for key, value in rows}
        written = [key for key, value in wanted.items() if stored.get(key) != value]
        for key in written:
            stmt = insert(Configuration).values(key=key, value=wanted[key])
            await conn.execute(
                stmt.on_conflict_do_update(
                    index_elements=[Configuration.key],
                    set_={"value": wanted[key], "updated_at": text("now()")},
                )
            )
    return written, missing_required([*stored, *wanted])


def deploy_file(name: str) -> str:
    path = DEPLOY_FILES / name
    if not path.is_file():
        raise UsageError(f"{name} is not part of this installation; take it from the repository")
    return path.read_text(encoding="utf-8")


def starter_env(template: str, token: Callable[[int], str] = secrets.token_hex) -> str:
    """compose.env.example with fresh values for the passwords it leaves empty."""
    lines = []
    for line in template.splitlines():
        key, sep, value = line.partition("=")
        if sep and not value and key in GENERATED_SECRETS:
            line = f"{key}={token(24)}"
        lines.append(line)
    return "\n".join(lines) + "\n"


async def ensure_login_role(engine: AsyncEngine, name: str, password: str, group: str) -> str:
    """Create or update a login role in `group`. Quoting is done by Postgres `format()`."""
    if not _ROLE_NAME.match(name):
        raise UsageError(f"invalid role name {name!r}")
    if group not in (API_GROUP, READONLY_GROUP, CHAT_GROUP):
        raise UsageError(f"unknown group role {group!r}")
    async with engine.begin() as conn:
        exists = await conn.scalar(text("SELECT 1 FROM pg_roles WHERE rolname = :n"), {"n": name})
        template = (
            "ALTER ROLE %I LOGIN PASSWORD %L" if exists else "CREATE ROLE %I LOGIN PASSWORD %L"
        )
        statement = await conn.scalar(
            text("SELECT format(CAST(:t AS text), CAST(:n AS text), CAST(:p AS text))"),
            {"t": template, "n": name, "p": password},
        )
        # exec_driver_sql: the statement is complete; no bind-parameter parsing of the password.
        await conn.exec_driver_sql(str(statement))
        grant = await conn.scalar(
            text("SELECT format('GRANT %I TO %I', CAST(:g AS text), CAST(:n AS text))"),
            {"g": group, "n": name},
        )
        await conn.exec_driver_sql(str(grant))
    return "updated" if exists else "created"


async def run_digest(engine: AsyncEngine, subscription_id: int, from_sha: str | None) -> int:
    """Queue a digest job; returns its id. ``from_sha`` overrides the range start."""
    if from_sha is not None and not re.fullmatch(r"[0-9a-f]{40}", from_sha):
        raise UsageError("--from needs a full 40-character commit SHA")
    async with session_factory(engine)() as session, session.begin():
        sub = await session.get(Subscription, subscription_id)
        if sub is None:
            raise UsageError(f"subscription {subscription_id} not found")
        if sub.status != SubscriptionStatus.ACTIVE:
            raise UsageError(f"subscription {subscription_id} is {sub.status}, not active")
        payload = {"from_sha": from_sha} if from_sha else {}
        job_id = await enqueue(
            session,
            subscription_id,
            JobKind.DIGEST,
            scheduled_at=datetime.now(UTC),
            payload=payload,
        )
    if job_id is None:
        raise UsageError("a digest is already queued for this subscription")
    return job_id


async def wait_for_run(engine: AsyncEngine, job_id: int, limit: float) -> dict[str, Any]:
    deadline = time.monotonic() + limit
    while time.monotonic() < deadline:
        async with session_factory(engine)() as session:
            run = await session.scalar(
                select(Run).where(Run.job_id == job_id, Run.finished_at.is_not(None))
            )
            if run is not None:
                digest = await session.scalar(
                    select(Digest)
                    .where(Digest.job_id == job_id)
                    .order_by(Digest.id.desc())
                    .limit(1)
                )
                texts = []
                if digest is not None:
                    texts = list(
                        await session.scalars(
                            select(Delivery.text)
                            .where(Delivery.digest_id == digest.id)
                            .order_by(Delivery.seq)
                        )
                    )
                return {
                    "result": run.result,
                    "error": run.error,
                    "details": run.details,
                    "digest": {
                        "status": digest.status,
                        "from_sha": digest.from_sha,
                        "pending_sha": digest.pending_sha,
                        "report": digest.report,
                    }
                    if digest
                    else None,
                    "messages": texts,
                }
        await asyncio.sleep(5)
    raise UsageError(f"job {job_id} did not finish within {int(limit)} s")


def summarize(report: dict[str, Any]) -> dict[str, Any]:
    """The parts of a digest worth printing (everything stays in runs and digests)."""
    details = report.get("details") or {}
    digest = report.get("digest") or {}
    collection = digest.get("report") or {}
    checks = collection.get("checks", {})
    return {
        "result": report.get("result"),
        "error": report.get("error"),
        "status": digest.get("status"),
        "kind": details.get("kind"),
        "range": f"{str(digest.get('from_sha'))[:12]}..{str(digest.get('pending_sha'))[:12]}",
        "added": collection.get("added"),
        "groups": details.get("groups"),
        "analysed": details.get("analysed"),
        "items": details.get("items"),
        "messages": details.get("messages"),
        "verdict": collection.get("verdict"),
        "checks": {
            "commit_count": checks.get("commit_count"),
            "diff_stats": {
                k: v if k != "mismatches" else v[:10]
                for k, v in checks.get("diff_stats", {}).items()
            },
            "ref_chain": checks.get("ref_chain"),
            "group_coverage": checks.get("group_coverage"),
            "warnings": checks.get("warnings"),
        },
        "delivery": details.get("delivery"),  # with whether a guide update was queued
        "texts": report.get("messages"),
    }


async def _run(args: argparse.Namespace) -> str:
    match args.command:  # no database needed
        case "print-compose":
            return deploy_file("compose.yaml").rstrip("\n")
        case "print-env":
            return starter_env(deploy_file("compose.env.example")).rstrip("\n")
    engine = create_engine(get_settings())
    try:
        match args.command:
            case "set-config":
                key = check_key(args.key)
                await set_config(engine, key, read_value(key))
                return f"{key} set"
            case "unset-config":
                key = check_key(args.key)
                return f"{key} removed" if await unset_config(engine, key) else f"{key} was not set"
            case "list-config":
                rows = await list_config(engine)
                return "\n".join(f"{key}\t{updated}" for key, updated in rows) or "(empty)"
            case "check-config":
                async with session_factory(engine)() as session:
                    worker = await load_worker_config(session)
                    await load_chat_config(session, view="configuration")
                worker.required_password()  # the api's (ADR 0019)
                require_llm(worker)
                return "configuration OK"
            case "apply-env-config":
                written, missing = await apply_env_config(engine, os.environ)
                lines = [
                    "configuration from the environment: "
                    + (", ".join(written) if written else "nothing to change")
                ]
                if missing:
                    lines.append(
                        "missing required keys: " + ", ".join(missing) + " (set them in .env "
                        "and run `docker compose up -d` again, or use set-config)"
                    )
                return "\n".join(lines)
            case "ensure-api-role":
                password = os.environ.get("API_DATABASE_PASSWORD", "")
                if not password:
                    raise UsageError("API_DATABASE_PASSWORD is not set")
                name = os.environ.get("API_DATABASE_USER", "repo_digest_api")
                return f"role {name} {await ensure_login_role(engine, name, password, API_GROUP)}"
            case "ensure-readonly-role":
                password = os.environ.get("READONLY_DATABASE_PASSWORD", "")
                if not password:
                    return "READONLY_DATABASE_PASSWORD is not set; read-only role skipped"
                name = os.environ.get("READONLY_DATABASE_USER", "repo_digest_readonly")
                status = await ensure_login_role(engine, name, password, READONLY_GROUP)
                return f"role {name} {status}"
            case "ensure-chat-role":
                password = os.environ.get("CHAT_DATABASE_PASSWORD", "")
                if not password:
                    return "CHAT_DATABASE_PASSWORD is not set; chat role skipped"
                name = os.environ.get("CHAT_DATABASE_USER", "repo_digest_chat")
                return f"role {name} {await ensure_login_role(engine, name, password, CHAT_GROUP)}"
            case "run-digest":
                job_id = await run_digest(engine, args.subscription, args.from_sha)
                if not args.wait:
                    return f"digest job {job_id} queued"
                report = await wait_for_run(engine, job_id, args.timeout)
                return json.dumps(summarize(report), indent=2, ensure_ascii=False, default=str)
            case _:
                raise UsageError(f"unknown command {args.command}")
    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(prog="repo-digest-manage", description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("set-config", "unset-config"):
        commands.add_parser(name).add_argument("key")
    for name in (
        "list-config",
        "check-config",
        "apply-env-config",
        "ensure-api-role",
        "ensure-chat-role",
        "ensure-readonly-role",
        "print-compose",
        "print-env",
    ):
        commands.add_parser(name)
    digest = commands.add_parser("run-digest")
    digest.add_argument("subscription", type=int)
    digest.add_argument("--from", dest="from_sha", help="start of the range (default: checkpoint)")
    digest.add_argument("--wait", action="store_true", help="wait for the run and print it")
    digest.add_argument("--timeout", type=float, default=1800)
    args = parser.parse_args()
    try:
        print(asyncio.run(_run(args)))  # noqa: T201 - CLI output
    except (UsageError, ConfigError) as exc:
        sys.exit(f"error: {exc}")


if __name__ == "__main__":
    main()
