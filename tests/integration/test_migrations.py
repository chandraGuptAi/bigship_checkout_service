from alembic.config import Config
from alembic.script import ScriptDirectory

from tests.conftest import ROOT
from tests.integration.conftest import run_alembic


def _head() -> str:
    return ScriptDirectory.from_config(Config(str(ROOT / "alembic.ini"))).get_current_head() or ""


async def test_downgrade_to_base_and_upgrade_again(migrated_db: str) -> None:
    down = run_alembic(migrated_db, "downgrade", "base")
    assert down.returncode == 0, down.stderr
    up = run_alembic(migrated_db, "upgrade", "head")
    assert up.returncode == 0, up.stderr
    current = run_alembic(migrated_db, "current")
    assert f"{_head()} (head)" in current.stdout and _head() >= "0003"


async def test_models_and_migrations_have_no_drift(migrated_db: str) -> None:
    check = run_alembic(migrated_db, "check")
    assert check.returncode == 0, check.stdout + check.stderr
