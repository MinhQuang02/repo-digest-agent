"""Static checks of the Compose files that users and the VM run."""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2]


@pytest.mark.parametrize("name", ["compose.yaml", "compose.dev.yaml"])
def test_postgres_healthcheck_goes_over_tcp(name: str) -> None:
    # During initdb the Postgres image runs a temporary server that listens only on the
    # Unix socket; a socket check reports it ready and `migrate` then hits the restart.
    checks = re.findall(r"pg_isready[^\"\]]*", (ROOT / name).read_text(encoding="utf-8"))
    assert checks
    assert all(re.search(r"\s-h\s+127\.0\.0\.1\b", check) for check in checks), checks
