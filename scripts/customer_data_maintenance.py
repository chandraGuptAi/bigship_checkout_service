"""Customer-data maintenance: retention purge and KEK re-wrap (idempotent; safe to run from cron).

    python -m scripts.customer_data_maintenance purge      (includes Address Intelligence snapshot retention)
    python -m scripts.customer_data_maintenance rewrap [--merchant <uuid>]
    python -m scripts.customer_data_maintenance count-old-kek

Uses the application settings (runtime role, RLS); the jobs take a named system_context themselves.
Prints counts only, never data.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import uuid
from dataclasses import asdict

from app.core.config import get_settings
from app.core.dependencies import Container
from app.modules.address_intelligence.service import purge_expired_snapshots
from app.workers.customer_data import count_tokens_needing_rewrap, purge_expired_customer_data, rewrap_customer_data


async def main(args: argparse.Namespace) -> None:
    settings = get_settings()
    c = Container.build(settings)
    merchant = uuid.UUID(args.merchant) if args.merchant else None
    try:
        async with c.session_factory() as s, s.begin():
            if args.command == "purge":
                out = asdict(await purge_expired_customer_data(s, address_retention_days=settings.address_retention_days))
                out["assessment_snapshots_purged"] = await purge_expired_snapshots(s)
            elif args.command == "rewrap":
                out = asdict(await rewrap_customer_data(s, c.cipher, merchant_id=merchant))
            else:
                out = {"tokens_under_old_keks": await count_tokens_needing_rewrap(s, c.cipher, merchant_id=merchant)}
        print(json.dumps(out))
    finally:
        await c.close()


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("command", choices=("purge", "rewrap", "count-old-kek"))
    p.add_argument("--merchant", default=None)
    asyncio.run(main(p.parse_args()))
