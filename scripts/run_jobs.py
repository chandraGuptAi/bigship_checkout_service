"""Run the job worker: ``python -m scripts.run_jobs`` (loop) or ``--once`` (process what is due and exit)."""

from __future__ import annotations

import asyncio
import sys

from app.core.config import get_settings
from app.core.dependencies import Container
from app.workers.jobs import run_due_jobs


async def main(once: bool) -> None:
    c = Container.build(get_settings())
    try:
        while True:
            n = await run_due_jobs(c)
            if once:
                print(f"handled {n} job(s)")  # noqa: T201
                return
            await asyncio.sleep(1 if n else 30)
    finally:
        await c.close()


if __name__ == "__main__":
    asyncio.run(main("--once" in sys.argv))
