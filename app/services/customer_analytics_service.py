"""
app/services/customer_analytics_service.py
──────────────────────────────────────────
Collects, stores, and aggregates Gift Voucher Customer Analytics in ushanr.

Data Flow:
  1. `sync_gift_voucher_analytics()` pulls all gift vouchers from ushbooknpay
     (`GET /api/v1/vouchers/?page=...&page_size=200`), filters to SUCCESS and
     PENDING vouchers, normalizes sales channel (`ushweb`, `ushdesk`, `ushspa`,
     `other`), and upserts them into `analytics_voucher_events`.
  2. Runs automatically every night at `ANALYTICS_SYNC_HOUR:ANALYTICS_SYNC_MINUTE`
     (default 1:00 AM Asia/Kuwait) AND on-demand via manual admin trigger from
     ushdesk.
  3. `get_customer_gift_voucher_analytics()` serves fast, rich customer &
     marketing analytics for Last 7 / 15 / 30 days or any custom date range.
"""
from __future__ import annotations

import uuid
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import delete, desc, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.logging import get_logger
from app.models.customer_analytics import AnalyticsSyncRun, AnalyticsVoucherEvent

logger = get_logger(__name__)

SUCCESS_STATUSES = frozenset({"active", "scheduled", "redeemed", "partially_redeemed", "expired"})
PENDING_STATUSES = frozenset({"payment_pending", "pending", "created"})


def _get_tz() -> ZoneInfo:
    try:
        return ZoneInfo(get_settings().ANALYTICS_SYNC_TIMEZONE or "Asia/Kuwait")
    except Exception:
        return ZoneInfo("Asia/Kuwait")


def compute_next_run_at(now: datetime | None = None) -> datetime:
    """Return the next scheduled run datetime in the configured timezone."""
    settings = get_settings()
    tz = _get_tz()
    current = (now or datetime.now(timezone.utc)).astimezone(tz)
    target = current.replace(
        hour=settings.ANALYTICS_SYNC_HOUR,
        minute=settings.ANALYTICS_SYNC_MINUTE,
        second=0,
        microsecond=0,
    )
    if target <= current:
        target = target + timedelta(days=1)
    return target


def get_schedule_info() -> dict[str, Any]:
    settings = get_settings()
    next_run = compute_next_run_at()
    return {
        "enabled": settings.ANALYTICS_SYNC_ENABLED,
        "hour": settings.ANALYTICS_SYNC_HOUR,
        "minute": settings.ANALYTICS_SYNC_MINUTE,
        "timezone": settings.ANALYTICS_SYNC_TIMEZONE,
        "time_label": f"{settings.ANALYTICS_SYNC_HOUR:02d}:{settings.ANALYTICS_SYNC_MINUTE:02d}",
        "next_run_at": next_run.isoformat(),
    }


def _normalise_channel(raw: Any) -> tuple[str, str]:
    """Map payment_through to canonical channel + display site/source label."""
    val = str(raw or "").strip().lower()
    if val in ("ushweb", "web", "website", "ushspa.co", "ushwellness.com", "online", "web_portal"):
        return "ushweb", "ushspa.co / ushwellness.com"
    if val in ("ushdesk", "desk", "pos", "branch", "staff", "reception", "admin"):
        return "ushdesk", "USH Desk (Branch)"
    if val in ("ushspa", "app", "mobile", "ios", "android", "mobile_app"):
        return "ushspa", "USH Spa Mobile App"
    return "other", (val or "Other")


def _normalise_phone(raw: Any) -> str:
    digits = "".join(ch for ch in str(raw or "") if ch.isdigit())
    if not digits:
        return ""
    # Strip leading 00 international prefix
    if digits.startswith("00"):
        digits = digits[2:]
    # Normalize 8-digit Kuwait local numbers to 965XXXXXXXX
    if len(digits) == 8:
        digits = "965" + digits
    return digits


def _extract_sender_fields(v: dict[str, Any]) -> tuple[str, str | None, str | None, str | None, str | None]:
    """Return (sender_key, sender_id, sender_name, sender_phone, sender_email)."""
    sender_data = v.get("sender_data") or v.get("sender_details") or {}
    if not isinstance(sender_data, dict):
        sender_data = {}

    sender_id = str(v.get("sender_id") or sender_data.get("id") or "").strip() or None
    raw_phone = (
        sender_data.get("phone_number")
        or sender_data.get("mobile")
        or sender_data.get("phone")
        or v.get("sender_phone")
        or ""
    )
    phone_str = str(raw_phone).strip() or None
    phone_digits = _normalise_phone(phone_str)

    name = (
        str(
            sender_data.get("name")
            or sender_data.get("full_name")
            or v.get("gift_from")
            or v.get("sender_name")
            or ""
        ).strip()
        or None
    )
    email = str(sender_data.get("email") or v.get("sender_email") or "").strip().lower() or None

    if phone_digits:
        sender_key = f"phone:{phone_digits}"
    elif sender_id:
        sender_key = f"id:{sender_id}"
    elif email:
        sender_key = f"email:{email}"
    else:
        sender_key = f"anon:{v.get('id')}"

    return sender_key, sender_id, name, phone_str, email


def _extract_service_name(v: dict[str, Any]) -> str | None:
    services = v.get("services") or []
    if isinstance(services, list) and len(services) > 1:
        names = [
            str(((s or {}).get("service_data") or {}).get("name") or "").strip()
            for s in services
            if isinstance(s, dict)
        ]
        names = [n for n in names if n]
        if names:
            return " + ".join(names)[:255]
    svc_data = v.get("service_data") or {}
    if isinstance(svc_data, dict) and svc_data.get("name"):
        return str(svc_data["name"]).strip()[:255]
    if v.get("service_name"):
        return str(v["service_name"]).strip()[:255]
    # Physical gift products fallback
    ordered_items = v.get("ordered_items") or []
    if isinstance(ordered_items, list) and ordered_items:
        pnames = [str((it or {}).get("name") or "").strip() for it in ordered_items if isinstance(it, dict)]
        pnames = [n for n in pnames if n]
        if pnames:
            return ("Product: " + " + ".join(pnames))[:255]
    return None


def _extract_branch_name(v: dict[str, Any]) -> str | None:
    branch_data = v.get("branch_data") or {}
    if isinstance(branch_data, dict) and branch_data.get("name"):
        return str(branch_data["name"]).strip()[:255]
    if v.get("branch_name"):
        return str(v["branch_name"]).strip()[:255]
    return None


def _parse_dt(raw: Any, tz: ZoneInfo) -> datetime:
    if isinstance(raw, datetime):
        return raw if raw.tzinfo else raw.replace(tzinfo=tz)
    s = str(raw or "").strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        return dt if dt.tzinfo else dt.replace(tzinfo=tz)
    except Exception:
        return datetime.now(timezone.utc)


async def _fetch_all_vouchers_from_booknpay() -> list[dict[str, Any]]:
    """Fetch all gift vouchers from ushbooknpay in safe 200-item pages."""
    settings = get_settings()
    urls = settings.ushbooknpay_urls
    if not urls:
        raise RuntimeError("USHBOOKNPAY_BASE_URL is not configured in ushanr.")

    headers = {
        "USHSPA-TOKEN": settings.USHSPA_TOKEN,
        "X-USHSPA-TOKEN": settings.USHSPA_TOKEN,
        "Accept": "application/json",
    }

    last_err: Exception | None = None
    async with httpx.AsyncClient(timeout=settings.ANALYTICS_SYNC_TIMEOUT) as client:
        for base in urls:
            if not base.startswith(("http://", "https://")):
                continue
            try:
                all_items: list[dict[str, Any]] = []
                page = 1
                page_size = 200
                while True:
                    resp = await client.get(
                        f"{base}/api/v1/vouchers/",
                        params={"page": page, "page_size": page_size},
                        headers=headers,
                    )
                    resp.raise_for_status()
                    body = resp.json()
                    payload = body.get("data") if isinstance(body, dict) and isinstance(body.get("data"), dict) else body
                    items = (
                        payload.get("items")
                        or payload.get("results")
                        or (body.get("data") if isinstance(body.get("data"), list) else None)
                        or []
                    )
                    if not isinstance(items, list):
                        items = []
                    all_items.extend(items)
                    total = int(payload.get("total") or payload.get("count") or len(all_items))
                    if len(items) < page_size or len(all_items) >= total or page >= 100:
                        break
                    page += 1
                return all_items
            except (httpx.HTTPError, ValueError) as exc:
                last_err = exc
                logger.warning("analytics_booknpay_fetch_failed", base=base, error=str(exc))

    raise RuntimeError(f"Could not fetch vouchers from ushbooknpay: {last_err}")


async def sync_gift_voucher_analytics(
    db: AsyncSession,
    *,
    trigger_type: str = "manual",
    triggered_by: str | None = None,
) -> dict[str, Any]:
    """Pull gift vouchers from ushbooknpay and upsert success/pending rows into ushanr."""
    run = AnalyticsSyncRun(
        trigger_type=trigger_type,
        triggered_by=triggered_by,
        status="running",
        started_at=datetime.now(timezone.utc),
    )
    db.add(run)
    await db.flush()

    tz = _get_tz()
    now_utc = datetime.now(timezone.utc)

    try:
        raw_vouchers = await _fetch_all_vouchers_from_booknpay()
        rows_to_upsert: list[dict[str, Any]] = []
        valid_ids: list[uuid.UUID] = []

        for v in raw_vouchers:
            if not isinstance(v, dict):
                continue
            raw_status = str(v.get("status") or "").strip().lower()
            if raw_status in SUCCESS_STATUSES:
                bucket = "success"
            elif raw_status in PENDING_STATUSES:
                bucket = "pending"
            else:
                # Ignore cancelled / failed / refunded vouchers per requirements
                continue

            try:
                vid = uuid.UUID(str(v.get("id")))
            except Exception:
                continue

            channel, site_domain = _normalise_channel(v.get("payment_through"))
            sender_key, sender_id, sender_name, sender_phone, sender_email = _extract_sender_fields(v)

            recipient_data = v.get("recipient_data") or {}
            if not isinstance(recipient_data, dict):
                recipient_data = {}
            recipient_name = str(recipient_data.get("name") or v.get("recipient_name") or "").strip()[:255] or None
            recipient_phone = str(
                recipient_data.get("phone_number") or v.get("recipient_phone") or ""
            ).strip()[:64] or None

            try:
                amount = Decimal(str(v.get("total_amount") or "0")).quantize(Decimal("0.001"))
            except Exception:
                amount = Decimal("0.000")

            created_dt = _parse_dt(v.get("created_at"), tz)
            local_dt = created_dt.astimezone(tz)

            valid_ids.append(vid)
            rows_to_upsert.append(
                {
                    "voucher_id": vid,
                    "voucher_number": str(v.get("voucher_number") or "")[:80],
                    "status": raw_status[:40],
                    "voucher_bucket": bucket,
                    "channel": channel,
                    "raw_payment_through": (str(v.get("payment_through") or "").strip()[:64] or None),
                    "site_domain": site_domain[:64],
                    "sender_id": sender_id[:64] if sender_id else None,
                    "sender_key": sender_key[:128],
                    "sender_name": sender_name[:255] if sender_name else None,
                    "sender_phone": sender_phone[:64] if sender_phone else None,
                    "sender_email": sender_email[:255] if sender_email else None,
                    "recipient_name": recipient_name,
                    "recipient_phone": recipient_phone,
                    "total_amount": amount,
                    "currency": str(v.get("currency") or "KWD")[:10],
                    "service_name": _extract_service_name(v),
                    "branch_name": _extract_branch_name(v),
                    "delivery_mode": str(v.get("delivery_mode") or "on_activation")[:32],
                    "gift_category": str(v.get("gift_category") or "digital")[:32],
                    "payment_provider": (str(v.get("payment_provider") or "").strip()[:64] or None),
                    "voucher_created_at": created_dt,
                    "local_date": local_dt.date(),
                    "local_hour": local_dt.hour,
                    "synced_at": now_utc,
                }
            )

        # Upsert in chunks of 250
        chunk_size = 250
        for i in range(0, len(rows_to_upsert), chunk_size):
            chunk = rows_to_upsert[i : i + chunk_size]
            stmt = pg_insert(AnalyticsVoucherEvent).values(chunk)
            update_cols = {
                col.name: getattr(stmt.excluded, col.name)
                for col in AnalyticsVoucherEvent.__table__.columns
                if col.name != "voucher_id"
            }
            await db.execute(
                stmt.on_conflict_do_update(index_elements=["voucher_id"], set_=update_cols)
            )

        # Remove vouchers that moved to cancelled/deleted since last sync
        if valid_ids:
            await db.execute(
                delete(AnalyticsVoucherEvent).where(
                    AnalyticsVoucherEvent.voucher_id.notin_(valid_ids)
                )
            )

        run.status = "success"
        run.vouchers_fetched = len(raw_vouchers)
        run.vouchers_stored = len(rows_to_upsert)
        run.completed_at = datetime.now(timezone.utc)
        await db.commit()

        logger.info(
            "analytics_voucher_sync_completed",
            run_id=str(run.id),
            trigger_type=trigger_type,
            fetched=run.vouchers_fetched,
            stored=run.vouchers_stored,
        )
        return _serialize_sync_run(run)
    except Exception as exc:
        run.status = "failed"
        run.error_message = str(exc)[:1000]
        run.completed_at = datetime.now(timezone.utc)
        await db.commit()
        logger.error("analytics_voucher_sync_failed", run_id=str(run.id), error=str(exc))
        raise


def _serialize_sync_run(run: AnalyticsSyncRun | None) -> dict[str, Any] | None:
    if run is None:
        return None
    return {
        "id": str(run.id),
        "trigger_type": run.trigger_type,
        "triggered_by": run.triggered_by,
        "status": run.status,
        "started_at": run.started_at.isoformat() if run.started_at else None,
        "completed_at": run.completed_at.isoformat() if run.completed_at else None,
        "vouchers_fetched": run.vouchers_fetched,
        "vouchers_stored": run.vouchers_stored,
        "error_message": run.error_message,
    }


async def get_customer_gift_voucher_analytics(
    db: AsyncSession,
    *,
    date_from: date,
    date_to: date,
    channel: str | None = None,
    bucket: str | None = None,
) -> dict[str, Any]:
    """Compute customer & marketing analytics from stored analytics_voucher_events."""
    stmt = select(AnalyticsVoucherEvent).where(
        AnalyticsVoucherEvent.local_date >= date_from,
        AnalyticsVoucherEvent.local_date <= date_to,
    )
    if channel and channel != "all":
        stmt = stmt.where(AnalyticsVoucherEvent.channel == channel)
    if bucket and bucket in ("success", "pending"):
        stmt = stmt.where(AnalyticsVoucherEvent.voucher_bucket == bucket)

    stmt = stmt.order_by(desc(AnalyticsVoucherEvent.voucher_created_at))
    rows = list((await db.execute(stmt)).scalars().all())

    # Fetch last sync run
    last_run = (
        await db.execute(
            select(AnalyticsSyncRun).order_by(desc(AnalyticsSyncRun.started_at)).limit(1)
        )
    ).scalar_one_or_none()

    # Recent 5 sync runs
    recent_runs = list(
        (
            await db.execute(
                select(AnalyticsSyncRun).order_by(desc(AnalyticsSyncRun.started_at)).limit(5)
            )
        ).scalars().all()
    )

    # ── Aggregations ──────────────────────────────────────────────────────
    total_vouchers = len(rows)
    success_rows = [r for r in rows if r.voucher_bucket == "success"]
    pending_rows = [r for r in rows if r.voucher_bucket == "pending"]

    total_revenue = sum((float(r.total_amount) for r in success_rows), 0.0)
    pending_revenue = sum((float(r.total_amount) for r in pending_rows), 0.0)
    conversion_rate = round((len(success_rows) / total_vouchers * 100.0), 1) if total_vouchers else 0.0
    aov = round(total_revenue / len(success_rows), 3) if success_rows else 0.0

    # Per-channel stats
    channel_meta = {
        "ushweb": {"label": "USH Web (ushspa.co / ushwellness.com)", "short_label": "USH Web"},
        "ushdesk": {"label": "USH Desk (In-Branch)", "short_label": "USH Desk"},
        "ushspa": {"label": "USH Spa (Mobile App)", "short_label": "USH Spa App"},
        "other": {"label": "Other Channels", "short_label": "Other"},
    }
    ch_buckets: dict[str, list[AnalyticsVoucherEvent]] = defaultdict(list)
    for r in rows:
        ch_buckets[r.channel if r.channel in channel_meta else "other"].append(r)

    channels_breakdown: list[dict[str, Any]] = []
    for ch_key in ("ushweb", "ushdesk", "ushspa", "other"):
        ch_rows = ch_buckets.get(ch_key, [])
        if ch_key == "other" and not ch_rows:
            continue
        ch_succ = [r for r in ch_rows if r.voucher_bucket == "success"]
        ch_pend = [r for r in ch_rows if r.voucher_bucket == "pending"]
        ch_rev = sum((float(r.total_amount) for r in ch_succ), 0.0)
        ch_pend_rev = sum((float(r.total_amount) for r in ch_pend), 0.0)
        ch_unique = len({r.sender_key for r in ch_rows})
        ch_conv = round((len(ch_succ) / len(ch_rows) * 100.0), 1) if ch_rows else 0.0
        ch_share = round((len(ch_rows) / total_vouchers * 100.0), 1) if total_vouchers else 0.0
        channels_breakdown.append(
            {
                "channel": ch_key,
                "label": channel_meta[ch_key]["label"],
                "short_label": channel_meta[ch_key]["short_label"],
                "total": len(ch_rows),
                "success": len(ch_succ),
                "pending": len(ch_pend),
                "unique_customers": ch_unique,
                "revenue_kwd": round(ch_rev, 3),
                "pending_revenue_kwd": round(ch_pend_rev, 3),
                "conversion_rate_pct": ch_conv,
                "share_pct": ch_share,
            }
        )

    # Per-customer aggregation
    cust_groups: dict[str, list[AnalyticsVoucherEvent]] = defaultdict(list)
    for r in rows:
        cust_groups[r.sender_key].append(r)

    customers_list: list[dict[str, Any]] = []
    abandoned_leads: list[dict[str, Any]] = []
    segment_counts: dict[str, dict[str, Any]] = {
        "VIP / Champion": {"segment": "VIP / Champion", "customers": 0, "revenue_kwd": 0.0, "vouchers": 0},
        "Repeat Gifter": {"segment": "Repeat Gifter", "customers": 0, "revenue_kwd": 0.0, "vouchers": 0},
        "One-Time Buyer": {"segment": "One-Time Buyer", "customers": 0, "revenue_kwd": 0.0, "vouchers": 0},
        "Pending Lead": {"segment": "Pending Lead", "customers": 0, "revenue_kwd": 0.0, "vouchers": 0},
    }

    for skey, crows in cust_groups.items():
        c_succ = [r for r in crows if r.voucher_bucket == "success"]
        c_pend = [r for r in crows if r.voucher_bucket == "pending"]
        spent = sum((float(r.total_amount) for r in c_succ), 0.0)
        pend_amt = sum((float(r.total_amount) for r in c_pend), 0.0)
        c_aov = round(spent / len(c_succ), 3) if c_succ else 0.0

        # Pick best display name / phone / email
        name = next((r.sender_name for r in crows if r.sender_name), None) or "Guest Customer"
        phone = next((r.sender_phone for r in crows if r.sender_phone), None) or ""
        email = next((r.sender_email for r in crows if r.sender_email), None) or ""

        ch_counter = Counter(r.channel for r in crows)
        primary_ch = ch_counter.most_common(1)[0][0]
        channels_used = sorted(ch_counter.keys())

        svc_counter = Counter(r.service_name for r in crows if r.service_name)
        fav_service = svc_counter.most_common(1)[0][0] if svc_counter else None

        sorted_by_time = sorted(crows, key=lambda x: x.voucher_created_at)
        first_at = sorted_by_time[0].voucher_created_at.isoformat()
        last_at = sorted_by_time[-1].voucher_created_at.isoformat()
        sender_id_val = next((r.sender_id for r in crows if r.sender_id), None)

        customer_vouchers = [
            {
                "voucher_id": str(v.voucher_id),
                "voucher_number": v.voucher_number,
                "status": v.status,
                "voucher_bucket": v.voucher_bucket,
                "channel": v.channel,
                "site_domain": v.site_domain,
                "total_amount": round(float(v.total_amount), 3),
                "currency": v.currency or "KWD",
                "service_name": v.service_name,
                "branch_name": v.branch_name,
                "recipient_name": v.recipient_name,
                "recipient_phone": v.recipient_phone,
                "delivery_mode": v.delivery_mode,
                "gift_category": v.gift_category,
                "payment_provider": v.payment_provider,
                "created_at": v.voucher_created_at.isoformat(),
            }
            for v in sorted(crows, key=lambda x: x.voucher_created_at, reverse=True)
        ]

        # Customer segmentation
        if len(c_succ) == 0:
            segment = "Pending Lead"
        elif len(c_succ) >= 3 or spent >= 100.0:
            segment = "VIP / Champion"
        elif len(c_succ) >= 2:
            segment = "Repeat Gifter"
        else:
            segment = "One-Time Buyer"

        segment_counts[segment]["customers"] += 1
        segment_counts[segment]["revenue_kwd"] = round(segment_counts[segment]["revenue_kwd"] + spent, 3)
        segment_counts[segment]["vouchers"] += len(crows)

        customers_list.append(
            {
                "sender_key": skey,
                "sender_id": sender_id_val,
                "name": name,
                "phone": phone,
                "email": email,
                "primary_channel": primary_ch,
                "channels_used": channels_used,
                "success_count": len(c_succ),
                "pending_count": len(c_pend),
                "total_count": len(crows),
                "frequency": len(c_succ) if c_succ else len(crows),
                "total_spent_kwd": round(spent, 3),
                "pending_amount_kwd": round(pend_amt, 3),
                "avg_order_value_kwd": c_aov,
                "favorite_service": fav_service,
                "first_voucher_at": first_at,
                "last_voucher_at": last_at,
                "segment": segment,
                "vouchers": customer_vouchers,
            }
        )

        # Actionable abandoned checkout leads (pending only, never completed in range)
        if len(c_succ) == 0 and c_pend:
            latest_p = sorted(c_pend, key=lambda x: x.voucher_created_at, reverse=True)[0]
            abandoned_leads.append(
                {
                    "sender_key": skey,
                    "name": name,
                    "phone": phone,
                    "email": email,
                    "channel": latest_p.channel,
                    "voucher_number": latest_p.voucher_number,
                    "pending_count": len(c_pend),
                    "pending_amount_kwd": round(pend_amt, 3),
                    "service_name": latest_p.service_name,
                    "branch_name": latest_p.branch_name,
                    "last_attempt_at": latest_p.voucher_created_at.isoformat(),
                }
            )

    customers_list.sort(key=lambda c: (-c["total_spent_kwd"], -c["success_count"], -c["pending_amount_kwd"]))
    abandoned_leads.sort(key=lambda l: (-l["pending_amount_kwd"], l["last_attempt_at"]), reverse=False)
    abandoned_leads.sort(key=lambda l: -l["pending_amount_kwd"])

    unique_customers = len(cust_groups)
    success_unique = sum(1 for c in customers_list if c["success_count"] > 0)
    pending_only_unique = sum(1 for c in customers_list if c["success_count"] == 0 and c["pending_count"] > 0)
    repeat_customers = sum(1 for c in customers_list if c["success_count"] >= 2)
    repeat_rate = round((repeat_customers / success_unique * 100.0), 1) if success_unique else 0.0
    avg_freq = round(len(success_rows) / success_unique, 2) if success_unique else 0.0

    # Daily trend across full date range
    day_map: dict[date, list[AnalyticsVoucherEvent]] = defaultdict(list)
    for r in rows:
        day_map[r.local_date].append(r)

    daily_trend: list[dict[str, Any]] = []
    cur = date_from
    while cur <= date_to:
        drows = day_map.get(cur, [])
        d_succ = [r for r in drows if r.voucher_bucket == "success"]
        d_pend = [r for r in drows if r.voucher_bucket == "pending"]
        daily_trend.append(
            {
                "date": cur.isoformat(),
                "success_count": len(d_succ),
                "pending_count": len(d_pend),
                "total_count": len(drows),
                "revenue_kwd": round(sum((float(r.total_amount) for r in d_succ), 0.0), 3),
                "ushweb_count": sum(1 for r in drows if r.channel == "ushweb"),
                "ushdesk_count": sum(1 for r in drows if r.channel == "ushdesk"),
                "ushspa_count": sum(1 for r in drows if r.channel == "ushspa"),
                "unique_customers": len({r.sender_key for r in drows}),
            }
        )
        cur += timedelta(days=1)

    # Top services & branches (by paid revenue)
    svc_agg: dict[str, dict[str, Any]] = {}
    branch_agg: dict[str, dict[str, Any]] = {}
    for r in rows:
        sname = r.service_name or "Unspecified Service"
        if sname not in svc_agg:
            svc_agg[sname] = {"name": sname, "success_count": 0, "pending_count": 0, "revenue_kwd": 0.0}
        if r.voucher_bucket == "success":
            svc_agg[sname]["success_count"] += 1
            svc_agg[sname]["revenue_kwd"] = round(svc_agg[sname]["revenue_kwd"] + float(r.total_amount), 3)
        else:
            svc_agg[sname]["pending_count"] += 1

        bname = r.branch_name or "Online / Any Branch"
        if bname not in branch_agg:
            branch_agg[bname] = {"name": bname, "success_count": 0, "pending_count": 0, "revenue_kwd": 0.0}
        if r.voucher_bucket == "success":
            branch_agg[bname]["success_count"] += 1
            branch_agg[bname]["revenue_kwd"] = round(branch_agg[bname]["revenue_kwd"] + float(r.total_amount), 3)
        else:
            branch_agg[bname]["pending_count"] += 1

    top_services = sorted(svc_agg.values(), key=lambda x: (-x["revenue_kwd"], -x["success_count"]))[:10]
    top_branches = sorted(branch_agg.values(), key=lambda x: (-x["revenue_kwd"], -x["success_count"]))[:10]

    # Delivery mode & gift category breakdown
    delivery_modes = {
        "on_activation": sum(1 for r in success_rows if r.delivery_mode != "scheduled"),
        "scheduled": sum(1 for r in success_rows if r.delivery_mode == "scheduled"),
    }
    gift_categories = {
        "digital": sum(1 for r in success_rows if r.gift_category != "physical"),
        "physical": sum(1 for r in success_rows if r.gift_category == "physical"),
    }

    # Peak purchasing hours (0-23 Kuwait time)
    hour_counts = Counter(r.local_hour for r in rows)
    peak_hours = [{"hour": h, "label": f"{h:02d}:00", "count": hour_counts.get(h, 0)} for h in range(24)]
    top_hour = max(peak_hours, key=lambda x: x["count"]) if rows else {"hour": 18, "label": "18:00", "count": 0}

    # Dynamic data-driven Marketing & Sales Recommendations
    ushweb_stats = next((c for c in channels_breakdown if c["channel"] == "ushweb"), None)
    recommendations: list[dict[str, Any]] = []
    if pending_only_unique > 0:
        recommendations.append(
            {
                "id": "abandoned-checkout-recovery",
                "priority": "high",
                "category": "Sales Recovery",
                "title": f"Recover {pending_revenue:.3f} KWD from {pending_only_unique} Pending Leads",
                "description": (
                    f"{pending_only_unique} customers started a gift voucher checkout without completing payment. "
                    "Export the Pending Leads list and trigger a 1-click WhatsApp concierge follow-up within 2 hours."
                ),
                "metric": f"{pending_revenue:.3f} KWD at risk",
            }
        )
    if repeat_customers > 0:
        recommendations.append(
            {
                "id": "vip-gifters-club",
                "priority": "medium",
                "category": "Retention & Loyalty",
                "title": f"Launch VIP Gifter Perks ({repeat_customers} Repeat Buyers, {repeat_rate}% Rate)",
                "description": (
                    f"Your repeat gift buyers average {avg_freq} vouchers per customer. "
                    "Offer a 10% loyalty bonus or complimentary add-on on their 3rd gift voucher to boost LTV."
                ),
                "metric": f"{repeat_rate}% repeat rate",
            }
        )
    if ushweb_stats and ushweb_stats["total"] > 0:
        recommendations.append(
            {
                "id": "web-checkout-funnel",
                "priority": "high" if ushweb_stats["conversion_rate_pct"] < 70 else "low",
                "category": "Web Conversion",
                "title": f"ushspa.co / ushwellness.com Conversion: {ushweb_stats['conversion_rate_pct']}%",
                "description": (
                    f"{ushweb_stats['unique_customers']} unique visitors initiated {ushweb_stats['total']} web vouchers "
                    f"({ushweb_stats['success']} paid, {ushweb_stats['pending']} pending). "
                    "Adding Apple Pay / KNET express checkout reminders can lift web conversion."
                ),
                "metric": f"{ushweb_stats['revenue_kwd']:.3f} KWD web sales",
            }
        )
    if rows:
        recommendations.append(
            {
                "id": "peak-ad-scheduling",
                "priority": "medium",
                "category": "Ad Timing",
                "title": f"Peak Gift Buying Hour: {top_hour['label']} Kuwait Time",
                "description": (
                    f"Gift voucher activity peaks around {top_hour['label']} ({top_hour['count']} vouchers in range). "
                    "Schedule Instagram/Snapchat gift campaigns and WhatsApp broadcasts 1–2 hours before peak."
                ),
                "metric": f"Peak @ {top_hour['label']}",
            }
        )

    return {
        "date_from": date_from.isoformat(),
        "date_to": date_to.isoformat(),
        "kpis": {
            "total_vouchers": total_vouchers,
            "success_vouchers": len(success_rows),
            "pending_vouchers": len(pending_rows),
            "conversion_rate_pct": conversion_rate,
            "unique_customers": unique_customers,
            "success_unique_customers": success_unique,
            "pending_only_customers": pending_only_unique,
            "repeat_customers": repeat_customers,
            "repeat_customer_rate_pct": repeat_rate,
            "avg_frequency_per_customer": avg_freq,
            "total_revenue_kwd": round(total_revenue, 3),
            "pending_revenue_kwd": round(pending_revenue, 3),
            "avg_order_value_kwd": aov,
        },
        "channels": channels_breakdown,
        "daily_trend": daily_trend,
        "segments": list(segment_counts.values()),
        "customers": customers_list,
        "abandoned_leads": abandoned_leads[:100],
        "top_services": top_services,
        "top_branches": top_branches,
        "delivery_modes": delivery_modes,
        "gift_categories": gift_categories,
        "peak_hours": peak_hours,
        "marketing_recommendations": recommendations,
        "last_sync": _serialize_sync_run(last_run),
        "recent_syncs": [_serialize_sync_run(r) for r in recent_runs],
        "schedule": get_schedule_info(),
    }
