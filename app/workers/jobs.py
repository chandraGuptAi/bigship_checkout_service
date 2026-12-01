"""Job worker (``python -m scripts.run_jobs``): ERP outcome checks. Idempotent: a replayed outcome changes nothing.

Each job runs in its own transaction. A job without an outcome is rescheduled with doubling backoff until
``ERP_MAX_ATTEMPTS``; an adapter error is recorded (class name only, no payload, no PII) and retried the same way.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from app.core.database import system_context, tenant_scope
from app.core.dependencies import Container
from app.modules.order_events.models import Job
from app.modules.order_events.service import ERP_JOB, ERP_MAX_ATTEMPTS, OrderEventService, claim_due

logger = logging.getLogger("app.workers.jobs")


async def run_due_jobs(c: Container, *, limit: int = 20) -> int:
    """Process due jobs once; returns how many were handled."""
    handled = 0
    async with c.session_factory() as s, s.begin(), system_context(s, reason="job worker: claim due jobs across merchants"):
        due = [(j.id, j.merchant_id) for j in await claim_due(s, limit)]
    for job_id, merchant_id in due:
        async with c.session_factory() as s, s.begin():
            await tenant_scope(s, merchant_id)
            job = await s.get(Job, job_id, with_for_update={"skip_locked": True})
            if job is None or job.status != "pending":
                continue
            await _run(c, s, job)
            handled += 1
    return handled


async def _run(c: Container, s: Any, job: Job) -> None:
    job.attempts += 1
    error = None
    try:
        done = job.kind == ERP_JOB and await _erp_check(c, s, job)
    except Exception as exc:  # noqa: BLE001  (an adapter failure must never crash the worker)
        done, error = False, type(exc).__name__
        logger.warning("job failed", extra={"kind": job.kind, "error": error})
    job.last_error = error
    if done:
        job.status = "done"
    elif job.attempts >= ERP_MAX_ATTEMPTS:
        job.status = "failed"
    else:
        job.run_at = datetime.now(UTC) + timedelta(hours=min(24, 2 ** (job.attempts - 1)))


async def _erp_check(c: Container, s: Any, job: Job) -> bool:
    store_id, order_ref = uuid.UUID(job.payload["store_id"]), job.payload["order_ref"]
    outcome = await c.erp_adapter.fetch_outcome(merchant_id=job.merchant_id, store_id=store_id, order_ref=order_ref)
    if outcome is None:
        return False
    await OrderEventService(s).ingest(merchant_id=job.merchant_id, store_id=store_id, event_id=f"erp:{outcome.event_id}"[:100],
                                      event_type=outcome.kind, order_ref=order_ref, occurred_at=outcome.occurred_at, source="erp")
    return True
