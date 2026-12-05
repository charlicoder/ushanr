"""
app/api/v1/endpoints/analytics.py
─────────────────────────────────
Customer & Gift Voucher Analytics API in ushanr.

Endpoints:
  GET  /api/v1/analytics/customers/gift-vouchers/  — Aggregated analytics (7d, 15d, 30d, custom)
  POST /api/v1/analytics/customers/sync/           — Manual admin sync from ushbooknpay
  GET  /api/v1/analytics/customers/sync-status/    — Latest sync run & nightly schedule config
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.database import get_db
from app.core.security import (
    _fetch_codenames_from_ushauth,
    _request_app_token,
    authenticate_token,
    bearer_scheme,
)
from app.models.customer_analytics import AnalyticsSyncRun
from app.services.customer_analytics_service import (
    _serialize_sync_run,
    get_customer_gift_voucher_analytics,
    get_schedule_info,
    sync_gift_voucher_analytics,
)

router = APIRouter()


def _require_analytics_permission(allowed_codenames: tuple[str, ...]):
    """Allow superusers/admins OR employees holding any of `allowed_codenames`."""

    async def _check(
        request: Request,
        credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
        settings: Settings = Depends(get_settings),
    ) -> dict[str, Any]:
        if credentials is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication required",
            )

        claims = await authenticate_token(credentials.credentials, settings, request)

        if claims.get("is_superuser") or str(claims.get("user_type") or "").lower() in (
            "admin",
            "administrator",
            "superuser",
        ):
            return claims

        codenames = await _fetch_codenames_from_ushauth(
            credentials.credentials, settings, _request_app_token(request)
        )
        if codenames is None:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Analytics access requires admin role or explicit analytics permission.",
            )

        if codenames == ["*"] or any(c in codenames for c in allowed_codenames):
            return claims

        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Permission required: {' or '.join(allowed_codenames)}",
        )

    return _check


_require_view = _require_analytics_permission(
    ("deskmenu.analytics.customers", "deskmenu.analytics")
)
_require_sync = _require_analytics_permission(
    ("deskmenu.analytics.sync",)
)


@router.get("/customers/gift-vouchers/", summary="Customer Gift Voucher Analytics")
@router.get("/customers/gift-vouchers", include_in_schema=False)
async def get_customer_voucher_analytics(
    days: int | None = Query(
        default=None,
        ge=1,
        le=365,
        description="Preset rolling window in days (e.g. 7, 15, 30). Ignored if date_from/date_to provided.",
    ),
    date_from: date | None = Query(default=None, description="Start date (YYYY-MM-DD, Asia/Kuwait)"),
    date_to: date | None = Query(default=None, description="End date (YYYY-MM-DD, Asia/Kuwait)"),
    channel: str | None = Query(
        default=None,
        description="Optional channel filter: all | ushweb | ushdesk | ushspa | other",
    ),
    category: str | None = Query(
        default="all",
        description="Optional type filter: all | gift_voucher | home_service",
    ),
    db: AsyncSession = Depends(get_db),
    _: dict[str, Any] = Depends(_require_view),
) -> dict[str, Any]:
    tz = ZoneInfo(get_settings().ANALYTICS_SYNC_TIMEZONE or "Asia/Kuwait")
    today_kw = datetime.now(timezone.utc).astimezone(tz).date()

    if date_from and date_to:
        if date_to < date_from:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="date_to must be on or after date_from.",
            )
        start_d, end_d = date_from, date_to
    else:
        window = days or 30
        end_d = date_to or today_kw
        start_d = date_from or (end_d - timedelta(days=window - 1))

    data = await get_customer_gift_voucher_analytics(
        db,
        date_from=start_d,
        date_to=end_d,
        channel=channel,
        category=category,
    )
    return {"success": True, "data": data}


@router.post("/customers/sync/", summary="Trigger manual Paid Gift Voucher & Home Service Analytics sync")
@router.post("/customers/sync", include_in_schema=False)
async def trigger_manual_analytics_sync(
    db: AsyncSession = Depends(get_db),
    claims: dict[str, Any] = Depends(_require_sync),
) -> dict[str, Any]:
    actor = str(
        claims.get("email")
        or claims.get("username")
        or claims.get("name")
        or claims.get("user_id")
        or claims.get("sub")
        or "admin"
    )
    try:
        run = await sync_gift_voucher_analytics(
            db,
            trigger_type="manual",
            triggered_by=actor,
        )
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Analytics sync failed: {exc}",
        ) from exc

    return {
        "success": True,
        "message": (
            f"Synced {run['vouchers_stored']} paid gift vouchers and "
            f"{run.get('home_services_stored', 0)} paid home services."
        ),
        "data": run,
    }


@router.get("/customers/sync-status/", summary="Get latest analytics sync status and schedule")
@router.get("/customers/sync-status", include_in_schema=False)
async def get_analytics_sync_status(
    db: AsyncSession = Depends(get_db),
    _: dict[str, Any] = Depends(_require_view),
) -> dict[str, Any]:
    recent = list(
        (
            await db.execute(
                select(AnalyticsSyncRun).order_by(desc(AnalyticsSyncRun.started_at)).limit(10)
            )
        ).scalars().all()
    )
    return {
        "success": True,
        "data": {
            "last_sync": _serialize_sync_run(recent[0]) if recent else None,
            "recent_syncs": [_serialize_sync_run(r) for r in recent],
            "schedule": get_schedule_info(),
        },
    }
