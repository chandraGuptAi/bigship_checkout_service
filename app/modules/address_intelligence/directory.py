"""PIN directory: lookup against the active dataset, health, atomic activation and rollback.

* Lookup is an indexed query on ``(dataset_id, pincode)`` with a bounded in-process cache keyed by the active
  dataset id. Activating another dataset changes the key, so stale entries are never served for long (the active
  dataset itself is re-read at most every ``ACTIVE_TTL_S``).
* No active dataset means ``available=False``: callers must treat that as "reference unavailable", never as
  "PIN invalid". A PIN missing from an available dataset is "not found in this dataset", which is also not proof
  of invalidity (datasets are incomplete and PINs are added over time).
"""

from __future__ import annotations

import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import system_context
from app.core.exceptions import Conflict, NotFound
from app.modules.address_intelligence.reference_models import PostalDataset, PostalRecord
from app.shared.address.types import PostOfficeRecord, ReferenceEvidence

ACTIVE_TTL_S = 30.0
_CACHE_MAX = 20_000


@dataclass(frozen=True, slots=True)
class ActiveDataset:
    id: uuid.UUID
    version: str
    kind: str
    source: str


class _Cache:
    def __init__(self) -> None:
        self.active: tuple[float, ActiveDataset | None] | None = None
        self.pins: OrderedDict[tuple[uuid.UUID, str], tuple[PostOfficeRecord, ...]] = OrderedDict()

    def clear(self) -> None:
        self.active = None
        self.pins.clear()


CACHE = _Cache()


class PinDirectory:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def active_dataset(self) -> ActiveDataset | None:
        now = time.monotonic()
        if CACHE.active and now - CACHE.active[0] < ACTIVE_TTL_S:
            return CACHE.active[1]
        row = await self._s.scalar(select(PostalDataset).where(PostalDataset.status == "active"))
        ds = ActiveDataset(row.id, row.version, row.kind, row.source) if row else None
        CACHE.active = (now, ds)
        return ds

    async def lookup(self, pincode: str) -> ReferenceEvidence:
        ds = await self.active_dataset()
        if ds is None:
            return ReferenceEvidence(available=False, pincode=pincode, found=False)
        key = (ds.id, pincode)
        records = CACHE.pins.get(key)
        if records is None:
            rows = (await self._s.scalars(
                select(PostalRecord).where(PostalRecord.dataset_id == ds.id, PostalRecord.pincode == pincode).order_by(PostalRecord.post_office)
            )).all()
            records = tuple(PostOfficeRecord(pincode=r.pincode, post_office=r.post_office, district=r.district, state_code=r.state_code,
                                             state_name=r.state_name, locality=r.locality, office_type=r.office_type) for r in rows)
            CACHE.pins[key] = records
            if len(CACHE.pins) > _CACHE_MAX:
                CACHE.pins.popitem(last=False)
        else:
            CACHE.pins.move_to_end(key)
        return ReferenceEvidence(available=True, pincode=pincode, found=bool(records), records=records, dataset_version=ds.version,
                                 dataset_kind=ds.kind, source=ds.source)  # type: ignore[arg-type]

    async def health(self) -> dict[str, Any]:
        rows = (await self._s.scalars(select(PostalDataset).order_by(PostalDataset.imported_at.desc()).limit(20))).all()
        active = next((r for r in rows if r.status == "active"), None)

        def view(r: PostalDataset) -> dict[str, Any]:
            return {"version": r.version, "kind": r.kind, "status": r.status, "source": r.source, "license": r.license,
                    "records": r.record_count, "pins": r.pin_count, "rejected_rows": r.rejected_count,
                    "effective_date": r.effective_date.isoformat() if r.effective_date else None,
                    "imported_at": r.imported_at.isoformat(), "activated_at": r.activated_at.isoformat() if r.activated_at else None}

        return {
            "reference_available": active is not None,
            "production_reference_available": bool(active and active.kind == "official"),
            "active": view(active) if active else None,
            "datasets": [view(r) for r in rows],
            "note": None if active and active.kind == "official" else
            "No official India Post dataset is active. Validation reports reference evidence as unavailable or test-only.",
        }

    # ------------------------------------------------------------------------------------------ maintenance
    async def activate(self, version: str) -> PostalDataset:
        """Atomically make ``version`` the active dataset (previous active -> retired). Also used for rollback."""
        async with system_context(self._s, reason="postal reference: activate dataset version"):
            target = await self._s.scalar(select(PostalDataset).where(PostalDataset.version == version).with_for_update())
            if target is None:
                raise NotFound()
            if target.status == "failed":
                raise Conflict(code="dataset_failed", message="A dataset that failed validation cannot be activated.")
            if target.status == "active":
                return target
            now = datetime.now(UTC)
            await self._s.execute(update(PostalDataset).where(PostalDataset.status == "active").values(status="retired", retired_at=now))
            await self._s.flush()
            target.status, target.activated_at, target.retired_at = "active", now, None
            await self._s.flush()
        CACHE.clear()
        return target

    async def rollback(self) -> PostalDataset:
        """Re-activate the most recently retired dataset."""
        async with system_context(self._s, reason="postal reference: roll back to previous dataset"):
            previous = await self._s.scalar(
                select(PostalDataset).where(PostalDataset.status == "retired").order_by(PostalDataset.retired_at.desc()).limit(1)
            )
        if previous is None:
            raise NotFound(message="There is no previous dataset to roll back to.")
        return await self.activate(previous.version)

    async def pin_count(self, dataset_id: uuid.UUID) -> int:
        return int(await self._s.scalar(select(func.count(func.distinct(PostalRecord.pincode))).where(PostalRecord.dataset_id == dataset_id)) or 0)
