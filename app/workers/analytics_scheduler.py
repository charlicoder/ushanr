"""
app/workers/analytics_scheduler.py
──────────────────────────────────
Nightly periodic scheduler for Customer & Gift Voucher Analytics.

Runs every night at `ANALYTICS_SYNC_HOUR:ANALYTICS_SYNC_MINUTE` in
`ANALYTICS_SYNC_TIMEZONE` (default 01:00 Asia/Kuwait), configured via `.env`.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone

from app.core.config import get_settings
from app.core.database import get_session_factory
from app.core.logging import get_logger
from app.services.customer_analytics_service import (
    compute_next_run_at,
    sync_gift_voucher_analytics,
)

logger = get_logger(__name__)


async def run_analytics_sync_once(
    *,
    trigger_type: str = "scheduled",
    triggered_by: str = "nightly_scheduler",
) -> None:
    factory = get_session_factory()
    async with factory() as db:
        await sync_gift_voucher_analytics(
            db,
            trigger_type=trigger_type,
            triggered_by=triggered_by,
        )


async def run_analytics_scheduler_forever() -> None:
    """Sleep until the next configured nightly time (default 1:00 AM) and run sync."""
    settings = get_settings()
    logger.info(
        "analytics_nightly_scheduler_started",
        hour=settings.ANALYTICS_SYNC_HOUR,
        minute=settings.ANALYTICS_SYNC_MINUTE,
        timezone=settings.ANALYTICS_SYNC_TIMEZONE,
    )
    while True:
        try:
            next_run = compute_next_run_at()
            now_utc = datetime.now(timezone.utc)
            sleep_seconds = max(1.0, (next_run.astimezone(timezone.utc) - now_utc).total_seconds())
            logger.info(
                "analytics_nightly_scheduler_sleeping",
                next_run_at=next_run.isoformat(),
                sleep_seconds=round(sleep_seconds),
            )
            await asyncio.sleep(sleep_seconds)
            await run_analytics_sync_once(
                trigger_type="scheduled",
                triggered_by="nightly_scheduler",
            )
        except asyncio.CancelledError:
            logger.info("analytics_nightly_scheduler_stopped")
            raise
        except Exception as exc:
            logger.error("analytics_nightly_scheduler_error", error=str(exc))
            # Avoid tight retry loop on persistent failure; retry in 15 minutes
            await asyncio.sleep(900)
