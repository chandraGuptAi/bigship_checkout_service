"""Import an India Post PIN directory CSV as a new, *staged* dataset version (activation is a separate step).

Accepted layouts are the two published by data.gov.in for the "All India Pincode Directory"
(Government Open Data License - India), compared case-insensitively:

    circlename,regionname,divisionname,officename,pincode,officetype,delivery,district,statename[,latitude,longitude]
    officename,pincode,officeType,Deliverystatus,divisionname,regionname,circlename,Taluk,Districtname,statename

An optional ``locality`` column is read if present. Rules:

* Required columns must exist, otherwise the dataset is recorded as ``failed`` (schema validation).
* Each row is validated (6-digit PIN not starting with 0, non-empty office/district/state, length limits).
  Rejected rows are counted by reason; row content is never logged.
* Duplicates (same PIN + office + district, case-insensitive) are merged.
* More than ``max_reject_ratio`` rejected rows marks the dataset ``failed``.
* The file's SHA-256 is stored; importing the same file twice is refused (idempotent).
"""

from __future__ import annotations

import csv
import hashlib
import io
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date

from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import system_context
from app.core.exceptions import Conflict
from app.modules.address_intelligence.reference_models import PostalDataset, PostalRecord
from app.shared.address.normalize import clean_text, state_code

COLUMN_ALIASES = {
    "pincode": ("pincode", "pin", "pin_code"),
    "post_office": ("officename", "office_name", "post_office"),
    "office_type": ("officetype", "office_type"),
    "delivery": ("delivery", "deliverystatus", "delivery_status"),
    "district": ("district", "districtname", "district_name"),
    "state": ("statename", "state", "state_name"),
    "locality": ("locality",),
}
REQUIRED = ("pincode", "post_office", "district", "state")
_PIN = re.compile(r"^[1-9]\d{5}$")
_NA = {"", "na", "n/a", "null", "none", "-"}


@dataclass
class ImportReport:
    version: str
    status: str
    record_count: int = 0
    pin_count: int = 0
    rejected: dict[str, int] = field(default_factory=dict)
    duplicates_merged: int = 0
    checksum_sha256: str = ""


def _key(name: str) -> str:
    return re.sub(r"[\s_]+", "", name.strip().casefold())


def _pick(row: dict[str, str], columns: dict[str, str], name: str) -> str | None:
    col = columns.get(name)
    value = clean_text(row.get(col)) if col else None
    return None if value is None or value.casefold() in _NA else value


def _resolve_columns(header: list[str]) -> dict[str, str]:
    by_key = {_key(h): h for h in header}
    out: dict[str, str] = {}
    for field_name, aliases in COLUMN_ALIASES.items():
        for a in aliases:
            if _key(a) in by_key:
                out[field_name] = by_key[_key(a)]
                break
    return out


async def import_csv(
    session: AsyncSession, data: bytes, *, version: str, kind: str, source: str, license: str,
    source_url: str | None = None, effective_date: date | None = None, notes: str | None = None, max_reject_ratio: float = 0.05,
) -> ImportReport:
    if kind not in ("official", "synthetic_fixture"):
        raise ValueError("kind must be 'official' or 'synthetic_fixture'")
    checksum = hashlib.sha256(data).hexdigest()
    report = ImportReport(version=version, status="staged", checksum_sha256=checksum)
    async with system_context(session, reason="postal reference: import dataset"):
        if await session.scalar(select(PostalDataset.id).where((PostalDataset.checksum_sha256 == checksum) | (PostalDataset.version == version))):
            raise Conflict(code="dataset_already_imported", message="This file or version has already been imported.")
        dataset = PostalDataset(version=version, kind=kind, source=source, source_url=source_url, license=license, status="staged",
                                checksum_sha256=checksum, effective_date=effective_date, notes=notes)
        session.add(dataset)
        await session.flush()

        reader = csv.DictReader(io.StringIO(data.decode("utf-8-sig")))
        columns = _resolve_columns(reader.fieldnames or [])
        missing = [c for c in REQUIRED if c not in columns]
        if missing:
            dataset.status = "failed"
            dataset.notes = f"missing required columns: {', '.join(missing)}"
            report.status, report.rejected = "failed", {"missing_columns": len(missing)}
            return report

        seen: dict[tuple[str, str, str], dict[str, object]] = {}
        rejected: Counter[str] = Counter()
        total = 0
        for row in reader:
            total += 1
            pin = (_pick(row, columns, "pincode") or "").replace(" ", "")
            office, district, state = (_pick(row, columns, k) for k in ("post_office", "district", "state"))
            if not _PIN.match(pin):
                rejected["invalid_pincode"] += 1
                continue
            if not office or not district or not state:
                rejected["missing_field"] += 1
                continue
            if len(office) > 150 or len(district) > 100 or len(state) > 100:
                rejected["field_too_long"] += 1
                continue
            k = (pin, office.casefold(), district.casefold())
            if k in seen:
                report.duplicates_merged += 1
                continue
            delivery = (_pick(row, columns, "delivery") or "").casefold()
            seen[k] = {"dataset_id": dataset.id, "pincode": pin, "post_office": office, "district": district, "state_name": state,
                       "state_code": state_code(state), "office_type": (_pick(row, columns, "office_type") or None),
                       "delivery": True if delivery.startswith("deliver") else (False if delivery.startswith("non") else None),
                       "locality": _pick(row, columns, "locality"), "country": "IN"}
        records = list(seen.values())
        for i in range(0, len(records), 2_000):
            await session.execute(insert(PostalRecord), records[i:i + 2_000])
        report.rejected = dict(rejected)
        report.record_count = len(records)
        report.pin_count = len({r["pincode"] for r in records})
        dataset.record_count, dataset.pin_count, dataset.rejected_count = report.record_count, report.pin_count, sum(rejected.values())
        if total == 0 or sum(rejected.values()) > max_reject_ratio * total:
            dataset.status = report.status = "failed"
            dataset.notes = f"too many rejected rows ({sum(rejected.values())} of {total})"
        await session.flush()
    return report

