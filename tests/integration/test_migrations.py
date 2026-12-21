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


async def test_0007_downgrade_and_upgrade_preserve_existing_data(migrated_db: str, owner_engine) -> None:  # type: ignore[no-untyped-def]
    """0007 only adds tables: rolling it back and forward again leaves every earlier table's rows untouched."""
    from sqlalchemy import text

    tables = ("merchants", "stores", "customer_addresses", "usage_records", "postal_datasets", "postal_records", "audit_logs")

    async def counts() -> dict[str, int]:
        async with owner_engine.connect() as c:
            return {t: int((await c.execute(text(f"SELECT count(*) FROM {t}"))).scalar() or 0) for t in tables}  # noqa: S608

    before = await counts()
    down = run_alembic(migrated_db, "downgrade", "0006")
    assert down.returncode == 0, down.stderr
    async with owner_engine.connect() as c:
        gone = (await c.execute(text("SELECT count(*) FROM pg_class WHERE relkind = 'r' AND relname IN ('address_scoring_rules', "
                                     "'address_assessments', 'address_assessment_reasons', 'address_reviews', 'address_review_actions')"))).scalar()
        fns = (await c.execute(text("SELECT count(*) FROM pg_proc WHERE proname LIKE 'bsc\_ai\_%'"))).scalar()
    assert gone == 0 and fns == 0
    assert await counts() == before
    up = run_alembic(migrated_db, "upgrade", "head")
    assert up.returncode == 0, up.stderr
    assert await counts() == before
    async with owner_engine.connect() as c:
        dropped = (await c.execute(text("SELECT count(*) FROM pg_class WHERE relkind = 'r' AND relname IN "
                                        "('address_scoring_rules', 'plugin_heartbeats', 'entitlements')"))).scalar()
    assert dropped == 0  # removed again by 0012
