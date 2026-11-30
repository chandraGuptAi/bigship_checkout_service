"""Phase 4 helpers: the SYNTHETIC PIN directory fixture (never official data) imported through the real importer."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.core.exceptions import Conflict
from app.modules.address_intelligence.directory import CACHE, PinDirectory
from app.modules.address_intelligence.importer import import_csv
from tests.conftest import ROOT

FIXTURE = ROOT / "tests" / "fixtures" / "postal" / "synthetic_pin_directory.csv"
FIXTURE_VERSION = "synthetic-fixture-v1"
FIXTURE_BYTES = Path(FIXTURE).read_bytes()  # read once at import time (not inside async code)


async def ensure_fixture_active(session_factory) -> None:  # type: ignore[no-untyped-def]
    """Import (once) and activate the synthetic fixture with the runtime role, exactly like the maintenance script."""
    async with session_factory() as s, s.begin():
        try:
            await import_csv(s, FIXTURE_BYTES, version=FIXTURE_VERSION, kind="synthetic_fixture",
                             source="BigShip synthetic test fixture", license="Synthetic test data (no external source)")
        except Conflict:
            pass
    async with session_factory() as s, s.begin():
        await PinDirectory(s).activate(FIXTURE_VERSION)
    CACHE.clear()


@pytest.fixture
async def postal_fixture(harness):  # type: ignore[no-untyped-def]
    await ensure_fixture_active(harness.container.session_factory)
    yield
    CACHE.clear()
