"""Phase 4B: PIN directory import, validation, versioning, activation, rollback, lookup and RLS.

Real PostgreSQL with the restricted runtime role. Data: the SYNTHETIC fixture and synthetic CSV snippets only.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.exceptions import Conflict
from app.modules.address_intelligence.directory import CACHE, PinDirectory
from app.modules.address_intelligence.importer import import_csv
from tests.integration.phase2 import Harness
from tests.integration.phase4 import FIXTURE_VERSION, ensure_fixture_active, postal_fixture

__all__ = ["postal_fixture"]
HEADER_A = "circlename,regionname,divisionname,officename,pincode,officetype,delivery,district,statename\n"
HEADER_B = "officename,pincode,officeType,Deliverystatus,divisionname,regionname,circlename,Taluk,Districtname,statename\n"


def _v() -> str:
    return f"test-{uuid.uuid4().hex[:10]}"


async def test_fixture_import_dedupes_and_supports_many_offices_per_pin(harness: Harness, postal_fixture) -> None:  # type: ignore[no-untyped-def]
    async with harness.container.session_factory() as s, s.begin():
        ev = await PinDirectory(s).lookup("400050")
        health = await PinDirectory(s).health()
    assert ev.available and ev.found and len(ev.records) == 3  # the duplicate row was merged
    assert {r.state_code for r in ev.records} == {"MH"} and ev.districts == {"Mumbai"}
    assert ev.dataset_version == FIXTURE_VERSION and ev.dataset_kind == "synthetic_fixture"
    assert health["reference_available"] is True and health["production_reference_available"] is False
    assert health["active"]["kind"] == "synthetic_fixture" and health["note"]


async def test_unknown_pin_is_not_found_not_invalid(harness: Harness, postal_fixture) -> None:  # type: ignore[no-untyped-def]
    async with harness.container.session_factory() as s:
        ev = await PinDirectory(s).lookup("999999")
    assert ev.available is True and ev.found is False and ev.records == ()


async def test_both_published_layouts_and_aliases(harness: Harness) -> None:
    body = HEADER_B + "Fixture Alpha BO,744101,BO,Delivery,D,R,C,T,South Andaman,ANDAMAN & NICOBAR ISLANDS\n"
    async with harness.container.session_factory() as s, s.begin():
        rep = await import_csv(s, body.encode(), version=_v(), kind="synthetic_fixture", source="t", license="synthetic")
    assert rep.status == "staged" and rep.record_count == 1


async def test_schema_validation_and_reject_threshold(harness: Harness) -> None:
    async with harness.container.session_factory() as s, s.begin():
        missing = await import_csv(s, b"name,code\nx,1\n", version=_v(), kind="synthetic_fixture", source="t", license="synthetic")
        bad_rows = HEADER_A + "".join(f"C,R,D,Fixture O{i},0{i:05d},SO,Delivery,X,GOA\n" for i in range(10))
        too_bad = await import_csv(s, bad_rows.encode(), version=_v(), kind="synthetic_fixture", source="t", license="synthetic")
    assert missing.status == "failed" and too_bad.status == "failed" and too_bad.rejected == {"invalid_pincode": 10}
    async with harness.container.session_factory() as s, s.begin():
        with pytest.raises(Conflict):
            await PinDirectory(s).activate(missing.version)


async def test_same_file_cannot_be_imported_twice(harness: Harness, postal_fixture) -> None:  # type: ignore[no-untyped-def]
    from tests.integration.phase4 import FIXTURE_BYTES

    async with harness.container.session_factory() as s, s.begin():
        with pytest.raises(Conflict):
            await import_csv(s, FIXTURE_BYTES, version=_v(), kind="synthetic_fixture", source="t", license="synthetic")


async def test_atomic_activation_and_rollback(harness: Harness, postal_fixture) -> None:  # type: ignore[no-untyped-def]
    v2 = _v()
    body = HEADER_A + "C,R,D,Fixture Only Office,400050,SO,Delivery,Mumbai,MAHARASHTRA\n"
    sf = harness.container.session_factory
    async with sf() as s, s.begin():
        await import_csv(s, body.encode(), version=v2, kind="synthetic_fixture", source="t", license="synthetic")
    async with sf() as s, s.begin():
        await PinDirectory(s).activate(v2)
    async with sf() as s:
        assert len((await PinDirectory(s).lookup("400050")).records) == 1  # new version answers immediately
        active = (await s.execute(text("SELECT count(*) FROM postal_datasets WHERE status = 'active'"))).scalar()
    assert active == 1
    async with sf() as s, s.begin():
        back = await PinDirectory(s).rollback()
    assert back.version == FIXTURE_VERSION
    async with sf() as s:
        assert len((await PinDirectory(s).lookup("400050")).records) == 3


async def test_no_active_dataset_means_reference_unavailable(harness: Harness, owner_engine, postal_fixture) -> None:  # type: ignore[no-untyped-def]
    async with owner_engine.begin() as c:
        await c.execute(text("UPDATE postal_datasets SET status = 'retired', retired_at = now() WHERE status = 'active'"))
    CACHE.clear()
    try:
        async with harness.container.session_factory() as s:
            ev = await PinDirectory(s).lookup("400050")
            health = await PinDirectory(s).health()
        assert ev.available is False and ev.found is False and health["reference_available"] is False
    finally:
        await ensure_fixture_active(harness.container.session_factory)


async def test_runtime_role_cannot_write_reference_without_maintenance_bypass(app_database_url: str, postal_fixture) -> None:  # type: ignore[no-untyped-def]
    eng = create_async_engine(app_database_url, pool_size=1, max_overflow=0)
    try:
        async with eng.connect() as c:
            async with c.begin():
                assert (await c.execute(text("SELECT count(*) FROM postal_records WHERE pincode = '400050'"))).scalar() >= 3  # read-all
            with pytest.raises(DBAPIError, match="row-level security"):
                async with c.begin():
                    ds = (await c.execute(text("SELECT id FROM postal_datasets WHERE status = 'active'"))).scalar()
                    await c.execute(text("INSERT INTO postal_records (id, dataset_id, pincode, post_office, district, state_name, country) "
                                         "VALUES (:i, :d, '400050', 'Injected', 'Mumbai', 'MAHARASHTRA', 'IN')"), {"i": uuid.uuid4(), "d": ds})
            async with c.begin():
                n = (await c.execute(text("UPDATE postal_records SET district = 'X' WHERE pincode = '400050'"))).rowcount
            assert n == 0  # rows are invisible to UPDATE without the bypass
    finally:
        await eng.dispose()
