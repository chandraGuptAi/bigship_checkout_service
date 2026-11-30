from tests.integration.conftest import run_alembic


async def test_downgrade_to_base_and_upgrade_again(migrated_db: str) -> None:
    down = run_alembic(migrated_db, "downgrade", "base")
    assert down.returncode == 0, down.stderr
    up = run_alembic(migrated_db, "upgrade", "head")
    assert up.returncode == 0, up.stderr
    current = run_alembic(migrated_db, "current")
    assert "0002 (head)" in current.stdout


async def test_models_and_migrations_have_no_drift(migrated_db: str) -> None:
    check = run_alembic(migrated_db, "check")
    assert check.returncode == 0, check.stdout + check.stderr
