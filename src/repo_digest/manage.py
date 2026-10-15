"""Operator commands (ADR 0005). Values never appear in arguments, output or logs.

    repo-digest-manage set-config KEY     value from stdin, or a hidden prompt
    repo-digest-manage unset-config KEY
    repo-digest-manage list-config        keys and update times only
    repo-digest-manage check-config       validate the worker configuration
    repo-digest-manage ensure-api-role    login role for the api service
    repo-digest-manage ensure-readonly-role  login role for browsing the data

`ensure-api-role` reads the role's password from API_DATABASE_PASSWORD and its name
from API_DATABASE_USER (default `repo_digest_api`); it creates the role or updates
its password, and makes it a member of `digest_api`. `ensure-readonly-role` does the
same from READONLY_DATABASE_PASSWORD and READONLY_DATABASE_USER (default
`repo_digest_readonly`) for `digest_readonly`, and skips when no password is set.
"""

import argparse
import asyncio
import getpass
import os
import re
import sys

from sqlalchemy import delete, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncEngine

from repo_digest.config import ConfigError, WorkerConfig, get_settings, load_worker_config
from repo_digest.storage.db import create_engine, session_factory
from repo_digest.storage.models import Configuration

KNOWN_KEYS = frozenset(field.upper() for field in WorkerConfig.model_fields)
_ROLE_NAME = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")
API_GROUP = "digest_api"
READONLY_GROUP = "digest_readonly"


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


async def ensure_login_role(engine: AsyncEngine, name: str, password: str, group: str) -> str:
    """Create or update a login role in `group`. Quoting is done by Postgres `format()`."""
    if not _ROLE_NAME.match(name):
        raise UsageError(f"invalid role name {name!r}")
    if group not in (API_GROUP, READONLY_GROUP):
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


async def _run(args: argparse.Namespace) -> str:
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
                    await load_worker_config(session)
                return "configuration OK"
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
            case _:
                raise UsageError(f"unknown command {args.command}")
    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(prog="repo-digest-manage", description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("set-config", "unset-config"):
        commands.add_parser(name).add_argument("key")
    for name in ("list-config", "check-config", "ensure-api-role", "ensure-readonly-role"):
        commands.add_parser(name)
    args = parser.parse_args()
    try:
        print(asyncio.run(_run(args)))  # noqa: T201 - CLI output
    except (UsageError, ConfigError) as exc:
        sys.exit(f"error: {exc}")


if __name__ == "__main__":
    main()
