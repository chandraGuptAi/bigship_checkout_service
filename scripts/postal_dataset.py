"""Manage PIN directory datasets (import is staged; activation and rollback are separate, atomic steps).

    python -m scripts.postal_dataset import PATH --version V --kind official|synthetic_fixture \
        --source "data.gov.in All India Pincode Directory" --license "Government Open Data License - India" \
        [--source-url URL] [--effective-date YYYY-MM-DD] [--activate]
    python -m scripts.postal_dataset activate VERSION
    python -m scripts.postal_dataset rollback
    python -m scripts.postal_dataset health

Prints counts and metadata only, never row content. Only import files whose licence permits this use
(docs/PIN_DATASET_MANAGEMENT.md).
"""

from __future__ import annotations

import argparse
import asyncio
import json
from dataclasses import asdict
from datetime import date
from pathlib import Path

from app.core.config import get_settings
from app.core.dependencies import Container
from app.modules.address_intelligence.directory import PinDirectory
from app.modules.address_intelligence.importer import import_csv


async def main(a: argparse.Namespace) -> None:
    c = Container.build(get_settings())
    try:
        async with c.session_factory() as s, s.begin():
            d = PinDirectory(s)
            if a.command == "import":
                data = await asyncio.to_thread(Path(a.path).read_bytes)
                report = await import_csv(s, data, version=a.version, kind=a.kind, source=a.source, license=a.license, source_url=a.source_url,
                                          effective_date=date.fromisoformat(a.effective_date) if a.effective_date else None)
                out: dict[str, object] = asdict(report)
                if a.activate and report.status == "staged":
                    await s.flush()
                    out["activated"] = (await d.activate(a.version)).version
            elif a.command == "activate":
                out = {"activated": (await d.activate(a.version)).version}
            elif a.command == "rollback":
                out = {"activated": (await d.rollback()).version}
            else:
                out = await d.health()
        print(json.dumps(out, indent=1, default=str))
    finally:
        await c.close()


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="command", required=True)
    imp = sub.add_parser("import")
    imp.add_argument("path")
    imp.add_argument("--version", required=True)
    imp.add_argument("--kind", required=True, choices=("official", "synthetic_fixture"))
    imp.add_argument("--source", required=True)
    imp.add_argument("--license", required=True)
    imp.add_argument("--source-url")
    imp.add_argument("--effective-date")
    imp.add_argument("--activate", action="store_true")
    act = sub.add_parser("activate")
    act.add_argument("version")
    sub.add_parser("rollback")
    sub.add_parser("health")
    asyncio.run(main(p.parse_args()))
