"""
app/services/customer_analytics_service.py
──────────────────────────────────────────
Collects, stores, and aggregates PAID Gift Voucher & Home Service Customer Analytics in ushanr.

Scope:
  - ONLY PAID gift vouchers (`active`, `scheduled`, `redeemed`, `partially_redeemed`, `expired`)
    — pending/unpaid and cancelled vouchers are excluded.
  - PAID / COMPLETED non-cancelled Home Service bookings (`booking_type == 'home_service'`).
  - Tracks per-customer redeemed (used) voucher details and home service history.
  - Daily trend is broken down by sales channel (`ushweb`, `ushdesk`, `ushspa`).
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
from app.models.customer_analytics import (
    AnalyticsHomeServiceEvent,
    AnalyticsSyncRun,
    AnalyticsVoucherEvent,
)

logger = get_logger(__name__)

PAID_VOUCHER_STATUSES = frozenset({"active", "scheduled", "redeemed", "partially_redeemed", "expired"})
REDEEMED_VOUCHER_STATUSES = frozenset({"redeemed", "partially_redeemed"})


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
    if digits.startswith("00"):
        digits = digits[2:]
    if len(digits) == 8:
        digits = "965" + digits
    return digits


def _extract_person_fields(
    record_id: Any,
    person_id: Any,
    person_data: Any,
    *,
    fallback_name: Any = None,
    fallback_phone: Any = None,
    fallback_email: Any = None,
) -> tuple[str, str | None, str | None, str | None, str | None]:
    pdata = person_data if isinstance(person_data, dict) else {}
    pid = str(person_id or pdata.get("id") or "").strip() or None
    raw_phone = (
        pdata.get("phone_number")
        or pdata.get("mobile")
        or pdata.get("phone")
        or fallback_phone
        or ""
    )
    phone_str = str(raw_phone).strip() or None
    phone_digits = _normalise_phone(phone_str)

    name = (
        str(
            pdata.get("name")
            or pdata.get("full_name")
            or " ".join(filter(None, [pdata.get("first_name"), pdata.get("last_name")]))
            or fallback_name
            or ""
        ).strip()
        or None
    )
    email = str(pdata.get("email") or fallback_email or "").strip().lower() or None

    if phone_digits:
        key = f"phone:{phone_digits}"
    elif pid:
        key = f"id:{pid}"
    elif email:
        key = f"email:{email}"
    else:
        key = f"anon:{record_id}"

    return key, pid, name, phone_str, email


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


def _parse_optional_dt(raw: Any, tz: ZoneInfo) -> datetime | None:
    if not raw:
        return None
    if isinstance(raw, datetime):
        return raw if raw.tzinfo else raw.replace(tzinfo=tz)
    s = str(raw).strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        return dt if dt.tzinfo else dt.replace(tzinfo=tz)
    except Exception:
        return None


async def _fetch_paginated_from_booknpay(path: str, page_size: int = 200) -> list[dict[str, Any]]:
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
                while True:
                    resp = await client.get(
                        f"{base}{path}",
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
                    if len(items) < page_size or (payload.get("total") and len(all_items) >= total) or page >= 100:
                        break
                    page += 1
                return all_items
            except (httpx.HTTPError, ValueError) as exc:
                last_err = exc
                logger.warning("analytics_booknpay_fetch_failed", path=path, base=base, error=str(exc))

    raise RuntimeError(f"Could not fetch {path} from ushbooknpay: {last_err}")


async def sync_gift_voucher_analytics(
    db: AsyncSession,
    *,
    trigger_type: str = "manual",
    triggered_by: str | None = None,
) -> dict[str, Any]:
    """Pull PAID gift vouchers AND PAID/COMPLETED home service bookings into ushanr."""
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
        # ── 1. Sync PAID Gift Vouchers (exclude pending & cancelled) ──────
        raw_vouchers = await _fetch_paginated_from_booknpay("/api/v1/vouchers/", page_size=200)
        voucher_rows: list[dict[str, Any]] = []
        valid_voucher_ids: list[uuid.UUID] = []

        for v in raw_vouchers:
            if not isinstance(v, dict):
                continue
            raw_status = str(v.get("status") or "").strip().lower()
            if raw_status not in PAID_VOUCHER_STATUSES:
                continue

            try:
                vid = uuid.UUID(str(v.get("id")))
            except Exception:
                continue

            channel, site_domain = _normalise_channel(v.get("payment_through"))
            sender_key, sender_id, sender_name, sender_phone, sender_email = _extract_person_fields(
                vid,
                v.get("sender_id"),
                v.get("sender_data") or v.get("sender_details"),
                fallback_name=v.get("gift_from") or v.get("sender_name"),
                fallback_phone=v.get("sender_phone"),
                fallback_email=v.get("sender_email"),
            )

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
            redeemed_at_dt = _parse_optional_dt(v.get("redeemed_at"), tz)
            redeemed_bid = str(v.get("redeemed_booking_id") or v.get("booking_id") or "").strip()[:64] or None

            valid_voucher_ids.append(vid)
            voucher_rows.append(
                {
                    "voucher_id": vid,
                    "voucher_number": str(v.get("voucher_number") or "")[:80],
                    "status": raw_status[:40],
                    "voucher_bucket": "success",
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
                    "redeemed_at": redeemed_at_dt,
                    "redeemed_booking_id": redeemed_bid,
                    "voucher_created_at": created_dt,
                    "local_date": local_dt.date(),
                    "local_hour": local_dt.hour,
                    "synced_at": now_utc,
                }
            )

        for i in range(0, len(voucher_rows), 250):
            chunk = voucher_rows[i : i + 250]
            stmt = pg_insert(AnalyticsVoucherEvent).values(chunk)
            update_cols = {
                col.name: getattr(stmt.excluded, col.name)
                for col in AnalyticsVoucherEvent.__table__.columns
                if col.name != "voucher_id"
            }
            await db.execute(
                stmt.on_conflict_do_update(index_elements=["voucher_id"], set_=update_cols)
            )

        if valid_voucher_ids:
            await db.execute(
                delete(AnalyticsVoucherEvent).where(
                    AnalyticsVoucherEvent.voucher_id.notin_(valid_voucher_ids)
                )
            )
        else:
            await db.execute(delete(AnalyticsVoucherEvent))

        # ── 2. Sync PAID / COMPLETED Home Service Bookings ────────────────
        home_rows: list[dict[str, Any]] = []
        valid_home_ids: list[uuid.UUID] = []
        try:
            raw_home = await _fetch_paginated_from_booknpay("/api/v1/internal/analytics/home-services/", page_size=200)
        except Exception as hs_exc:
            logger.warning("analytics_home_services_fetch_skipped", error=str(hs_exc))
            raw_home = []

        for b in raw_home:
            if not isinstance(b, dict):
                continue
            try:
                bid = uuid.UUID(str(b.get("id")))
            except Exception:
                continue

            channel, _ = _normalise_channel(b.get("payment_through") or "ushspa")
            ckey, cid, cname, cphone, cemail = _extract_person_fields(
                bid,
                b.get("customer_id"),
                b.get("customer_data"),
            )
            try:
                amount = Decimal(str(b.get("total_amount") or "0")).quantize(Decimal("0.001"))
            except Exception:
                amount = Decimal("0.000")

            created_dt = _parse_dt(b.get("created_at") or b.get("appointment_date"), tz)
            appt_dt = _parse_optional_dt(b.get("appointment_date"), tz)
            local_dt = created_dt.astimezone(tz)

            valid_home_ids.append(bid)
            home_rows.append(
                {
                    "booking_id": bid,
                    "booking_number": str(b.get("booking_number") or "")[:80],
                    "status": str(b.get("status") or "confirmed")[:40].lower(),
                    "payment_status": str(b.get("payment_status") or "success")[:40].lower(),
                    "channel": channel,
                    "raw_payment_through": (str(b.get("payment_through") or "").strip()[:64] or None),
                    "customer_id": cid[:64] if cid else None,
                    "customer_key": ckey[:128],
                    "customer_name": cname[:255] if cname else None,
                    "customer_phone": cphone[:64] if cphone else None,
                    "customer_email": cemail[:255] if cemail else None,
                    "total_amount": amount,
                    "currency": str(b.get("currency") or "KWD")[:10],
                    "service_name": (str(b.get("service_name") or "").strip()[:255] or None),
                    "branch_name": (str(b.get("branch_name") or "").strip()[:255] or None),
                    "therapist_name": (str(b.get("therapist_name") or "").strip()[:255] or None),
                    "area": (str(b.get("area") or "").strip()[:128] or None),
                    "appointment_date": appt_dt,
                    "booking_created_at": created_dt,
                    "local_date": local_dt.date(),
                    "local_hour": local_dt.hour,
                    "synced_at": now_utc,
                }
            )

        for i in range(0, len(home_rows), 250):
            chunk = home_rows[i : i + 250]
            stmt = pg_insert(AnalyticsHomeServiceEvent).values(chunk)
            update_cols = {
                col.name: getattr(stmt.excluded, col.name)
                for col in AnalyticsHomeServiceEvent.__table__.columns
                if col.name != "booking_id"
            }
            await db.execute(
                stmt.on_conflict_do_update(index_elements=["booking_id"], set_=update_cols)
            )

        if valid_home_ids:
            await db.execute(
                delete(AnalyticsHomeServiceEvent).where(
                    AnalyticsHomeServiceEvent.booking_id.notin_(valid_home_ids)
                )
            )

        run.status = "success"
        run.vouchers_fetched = len(raw_vouchers)
        run.vouchers_stored = len(voucher_rows)
        run.home_services_stored = len(home_rows)
        run.completed_at = datetime.now(timezone.utc)
        await db.commit()

        logger.info(
            "analytics_voucher_sync_completed",
            run_id=str(run.id),
            trigger_type=trigger_type,
            vouchers_stored=run.vouchers_stored,
            home_services_stored=run.home_services_stored,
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
        "home_services_stored": getattr(run, "home_services_stored", 0) or 0,
        "error_message": run.error_message,
    }


async def get_customer_gift_voucher_analytics(
    db: AsyncSession,
    *,
    date_from: date,
    date_to: date,
    channel: str | None = None,
    category: str | None = None,
) -> dict[str, Any]:
    """Compute PAID Gift Voucher & Home Service customer analytics."""
    cat = (category or "all").strip().lower()
    include_vouchers = cat in ("all", "gift_voucher", "vouchers")
    include_home = cat in ("all", "home_service", "home_services")

    v_rows: list[AnalyticsVoucherEvent] = []
    if include_vouchers:
        v_stmt = select(AnalyticsVoucherEvent).where(
            AnalyticsVoucherEvent.local_date >= date_from,
            AnalyticsVoucherEvent.local_date <= date_to,
            AnalyticsVoucherEvent.status.in_(list(PAID_VOUCHER_STATUSES)),
        )
        if channel and channel != "all":
            v_stmt = v_stmt.where(AnalyticsVoucherEvent.channel == channel)
        v_stmt = v_stmt.order_by(desc(AnalyticsVoucherEvent.voucher_created_at))
        v_rows = list((await db.execute(v_stmt)).scalars().all())

    h_rows: list[AnalyticsHomeServiceEvent] = []
    if include_home:
        h_stmt = select(AnalyticsHomeServiceEvent).where(
            AnalyticsHomeServiceEvent.local_date >= date_from,
            AnalyticsHomeServiceEvent.local_date <= date_to,
        )
        if channel and channel != "all":
            h_stmt = h_stmt.where(AnalyticsHomeServiceEvent.channel == channel)
        h_stmt = h_stmt.order_by(desc(AnalyticsHomeServiceEvent.booking_created_at))
        h_rows = list((await db.execute(h_stmt)).scalars().all())

    last_run = (
        await db.execute(
            select(AnalyticsSyncRun).order_by(desc(AnalyticsSyncRun.started_at)).limit(1)
        )
    ).scalar_one_or_none()
    recent_runs = list(
        (
            await db.execute(
                select(AnalyticsSyncRun).order_by(desc(AnalyticsSyncRun.started_at)).limit(5)
            )
        ).scalars().all()
    )

    # ── Totals & KPIs ─────────────────────────────────────────────────────
    paid_vouchers_count = len(v_rows)
    redeemed_vouchers_count = sum(1 for v in v_rows if v.status in REDEEMED_VOUCHER_STATUSES)
    active_vouchers_count = sum(1 for v in v_rows if v.status in ("active", "scheduled"))
    redemption_rate = (
        round((redeemed_vouchers_count / paid_vouchers_count) * 100.0, 1)
        if paid_vouchers_count
        else 0.0
    )
    home_services_count = len(h_rows)
    total_orders = paid_vouchers_count + home_services_count

    voucher_revenue = sum((float(v.total_amount) for v in v_rows), 0.0)
    home_revenue = sum((float(h.total_amount) for h in h_rows), 0.0)
    total_revenue = voucher_revenue + home_revenue
    aov = round(total_revenue / total_orders, 3) if total_orders else 0.0

    # ── Channel Breakdown (ushweb, ushdesk, ushspa) ───────────────────────
    channel_meta = {
        "ushweb": {"label": "USH Web (ushspa.co / ushwellness.com)", "short_label": "USH Web"},
        "ushdesk": {"label": "USH Desk (In-Branch)", "short_label": "USH Desk"},
        "ushspa": {"label": "USH Spa (Mobile App)", "short_label": "USH Spa App"},
        "other": {"label": "Other Channels", "short_label": "Other"},
    }
    ch_v: dict[str, list[AnalyticsVoucherEvent]] = defaultdict(list)
    ch_h: dict[str, list[AnalyticsHomeServiceEvent]] = defaultdict(list)
    for v in v_rows:
        ch_v[v.channel if v.channel in channel_meta else "other"].append(v)
    for h in h_rows:
        ch_h[h.channel if h.channel in channel_meta else "other"].append(h)

    channels_breakdown: list[dict[str, Any]] = []
    for ch_key in ("ushweb", "ushdesk", "ushspa", "other"):
        vr = ch_v.get(ch_key, [])
        hr = ch_h.get(ch_key, [])
        tot = len(vr) + len(hr)
        if ch_key == "other" and tot == 0:
            continue
        v_rev = sum((float(x.total_amount) for x in vr), 0.0)
        h_rev = sum((float(x.total_amount) for x in hr), 0.0)
        uniq = len({x.sender_key for x in vr} | {x.customer_key for x in hr})
        redeemed_ch = sum(1 for x in vr if x.status in REDEEMED_VOUCHER_STATUSES)
        share = round((tot / total_orders) * 100.0, 1) if total_orders else 0.0
        channels_breakdown.append(
            {
                "channel": ch_key,
                "label": channel_meta[ch_key]["label"],
                "short_label": channel_meta[ch_key]["short_label"],
                "total": tot,
                "vouchers_count": len(vr),
                "redeemed_vouchers_count": redeemed_ch,
                "home_services_count": len(hr),
                "unique_customers": uniq,
                "revenue_kwd": round(v_rev + h_rev, 3),
                "voucher_revenue_kwd": round(v_rev, 3),
                "home_service_revenue_kwd": round(h_rev, 3),
                "share_pct": share,
            }
        )

    # ── Unified Per-Customer Aggregation (Paid Vouchers + Home Services) ──
    cust_vouchers: dict[str, list[AnalyticsVoucherEvent]] = defaultdict(list)
    cust_homes: dict[str, list[AnalyticsHomeServiceEvent]] = defaultdict(list)
    for v in v_rows:
        cust_vouchers[v.sender_key].append(v)
    for h in h_rows:
        cust_homes[h.customer_key].append(h)

    all_customer_keys = set(cust_vouchers.keys()) | set(cust_homes.keys())
    customers_list: list[dict[str, Any]] = []
    segment_counts: dict[str, dict[str, Any]] = {
        "VIP / Champion": {"segment": "VIP / Champion", "customers": 0, "revenue_kwd": 0.0, "orders": 0},
        "Repeat Customer": {"segment": "Repeat Customer", "customers": 0, "revenue_kwd": 0.0, "orders": 0},
        "One-Time Buyer": {"segment": "One-Time Buyer", "customers": 0, "revenue_kwd": 0.0, "orders": 0},
    }

    for ckey in all_customer_keys:
        cv = cust_vouchers.get(ckey, [])
        ch_list = cust_homes.get(ckey, [])

        v_spent = sum((float(x.total_amount) for x in cv), 0.0)
        h_spent = sum((float(x.total_amount) for x in ch_list), 0.0)
        spent = v_spent + h_spent
        orders = len(cv) + len(ch_list)
        c_aov = round(spent / orders, 3) if orders else 0.0

        c_redeemed = sum(1 for x in cv if x.status in REDEEMED_VOUCHER_STATUSES)
        c_active = sum(1 for x in cv if x.status in ("active", "scheduled"))

        name = (
            next((x.sender_name for x in cv if x.sender_name), None)
            or next((x.customer_name for x in ch_list if x.customer_name), None)
            or "Guest Customer"
        )
        phone = (
            next((x.sender_phone for x in cv if x.sender_phone), None)
            or next((x.customer_phone for x in ch_list if x.customer_phone), None)
            or ""
        )
        email = (
            next((x.sender_email for x in cv if x.sender_email), None)
            or next((x.customer_email for x in ch_list if x.customer_email), None)
            or ""
        )
        sender_id_val = (
            next((x.sender_id for x in cv if x.sender_id), None)
            or next((x.customer_id for x in ch_list if x.customer_id), None)
        )

        ch_counter = Counter([x.channel for x in cv] + [x.channel for x in ch_list])
        primary_ch = ch_counter.most_common(1)[0][0]
        channels_used = sorted(ch_counter.keys())

        svc_counter = Counter(
            [x.service_name for x in cv if x.service_name]
            + [x.service_name for x in ch_list if x.service_name]
        )
        fav_service = svc_counter.most_common(1)[0][0] if svc_counter else None

        timestamps = [x.voucher_created_at for x in cv] + [x.booking_created_at for x in ch_list]
        timestamps.sort()
        first_at = timestamps[0].isoformat()
        last_at = timestamps[-1].isoformat()

        if orders >= 3 or spent >= 100.0:
            segment = "VIP / Champion"
        elif orders >= 2:
            segment = "Repeat Customer"
        else:
            segment = "One-Time Buyer"

        segment_counts[segment]["customers"] += 1
        segment_counts[segment]["revenue_kwd"] = round(segment_counts[segment]["revenue_kwd"] + spent, 3)
        segment_counts[segment]["orders"] += orders

        customer_vouchers_payload = [
            {
                "voucher_id": str(v.voucher_id),
                "voucher_number": v.voucher_number,
                "status": v.status,
                "is_redeemed": v.status in REDEEMED_VOUCHER_STATUSES,
                "redeemed_at": v.redeemed_at.isoformat() if v.redeemed_at else None,
                "redeemed_booking_id": v.redeemed_booking_id,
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
            for v in sorted(cv, key=lambda x: x.voucher_created_at, reverse=True)
        ]

        customer_home_payload = [
            {
                "booking_id": str(h.booking_id),
                "booking_number": h.booking_number,
                "status": h.status,
                "payment_status": h.payment_status,
                "channel": h.channel,
                "total_amount": round(float(h.total_amount), 3),
                "currency": h.currency or "KWD",
                "service_name": h.service_name,
                "branch_name": h.branch_name,
                "therapist_name": h.therapist_name,
                "area": h.area,
                "appointment_date": h.appointment_date.isoformat() if h.appointment_date else None,
                "created_at": h.booking_created_at.isoformat(),
            }
            for h in sorted(ch_list, key=lambda x: x.booking_created_at, reverse=True)
        ]

        customers_list.append(
            {
                "sender_key": ckey,
                "sender_id": sender_id_val,
                "name": name,
                "phone": phone,
                "email": email,
                "primary_channel": primary_ch,
                "channels_used": channels_used,
                "vouchers_count": len(cv),
                "redeemed_vouchers_count": c_redeemed,
                "active_vouchers_count": c_active,
                "voucher_spent_kwd": round(v_spent, 3),
                "home_services_count": len(ch_list),
                "home_service_spent_kwd": round(h_spent, 3),
                "total_orders": orders,
                "frequency": orders,
                "total_spent_kwd": round(spent, 3),
                "avg_order_value_kwd": c_aov,
                "favorite_service": fav_service,
                "first_activity_at": first_at,
                "last_activity_at": last_at,
                "segment": segment,
                "vouchers": customer_vouchers_payload,
                "home_services": customer_home_payload,
            }
        )

    customers_list.sort(key=lambda c: (-c["total_spent_kwd"], -c["total_orders"]))

    unique_customers = len(all_customer_keys)
    voucher_unique_customers = len(cust_vouchers)
    home_unique_customers = len(cust_homes)
    repeat_customers = sum(1 for c in customers_list if c["total_orders"] >= 2)
    repeat_rate = round((repeat_customers / unique_customers) * 100.0, 1) if unique_customers else 0.0
    avg_freq = round(total_orders / unique_customers, 2) if unique_customers else 0.0

    # ── Daily Trend Stacked by Channels (ushweb, ushdesk, ushspa) ─────────
    day_v: dict[date, list[AnalyticsVoucherEvent]] = defaultdict(list)
    day_h: dict[date, list[AnalyticsHomeServiceEvent]] = defaultdict(list)
    for v in v_rows:
        day_v[v.local_date].append(v)
    for h in h_rows:
        day_h[h.local_date].append(h)

    daily_trend: list[dict[str, Any]] = []
    cur = date_from
    while cur <= date_to:
        dv = day_v.get(cur, [])
        dh = day_h.get(cur, [])
        all_day = [(x.channel, float(x.total_amount), x.sender_key) for x in dv] + [
            (x.channel, float(x.total_amount), x.customer_key) for x in dh
        ]
        ushweb_c = sum(1 for ch, _, _ in all_day if ch == "ushweb")
        ushweb_r = sum(amt for ch, amt, _ in all_day if ch == "ushweb")
        ushdesk_c = sum(1 for ch, _, _ in all_day if ch == "ushdesk")
        ushdesk_r = sum(amt for ch, amt, _ in all_day if ch == "ushdesk")
        ushspa_c = sum(1 for ch, _, _ in all_day if ch == "ushspa")
        ushspa_r = sum(amt for ch, amt, _ in all_day if ch == "ushspa")

        daily_trend.append(
            {
                "date": cur.isoformat(),
                "total_count": len(all_day),
                "revenue_kwd": round(sum(amt for _, amt, _ in all_day), 3),
                "ushweb_count": ushweb_c,
                "ushweb_revenue_kwd": round(ushweb_r, 3),
                "ushdesk_count": ushdesk_c,
                "ushdesk_revenue_kwd": round(ushdesk_r, 3),
                "ushspa_count": ushspa_c,
                "ushspa_revenue_kwd": round(ushspa_r, 3),
                "vouchers_count": len(dv),
                "home_services_count": len(dh),
                "unique_customers": len({k for _, _, k in all_day}),
            }
        )
        cur += timedelta(days=1)

    # ── Top Services, Branches & Home Services Summary ────────────────────
    svc_agg: dict[str, dict[str, Any]] = {}
    branch_agg: dict[str, dict[str, Any]] = {}
    home_svc_agg: dict[str, dict[str, Any]] = {}

    for v in v_rows:
        sname = v.service_name or "Unspecified Service"
        if sname not in svc_agg:
            svc_agg[sname] = {"name": sname, "vouchers_count": 0, "home_services_count": 0, "revenue_kwd": 0.0}
        svc_agg[sname]["vouchers_count"] += 1
        svc_agg[sname]["revenue_kwd"] = round(svc_agg[sname]["revenue_kwd"] + float(v.total_amount), 3)

        bname = v.branch_name or "Online / Any Branch"
        if bname not in branch_agg:
            branch_agg[bname] = {"name": bname, "vouchers_count": 0, "home_services_count": 0, "revenue_kwd": 0.0}
        branch_agg[bname]["vouchers_count"] += 1
        branch_agg[bname]["revenue_kwd"] = round(branch_agg[bname]["revenue_kwd"] + float(v.total_amount), 3)

    for h in h_rows:
        sname = h.service_name or "Home Service"
        if sname not in svc_agg:
            svc_agg[sname] = {"name": sname, "vouchers_count": 0, "home_services_count": 0, "revenue_kwd": 0.0}
        svc_agg[sname]["home_services_count"] += 1
        svc_agg[sname]["revenue_kwd"] = round(svc_agg[sname]["revenue_kwd"] + float(h.total_amount), 3)

        if sname not in home_svc_agg:
            home_svc_agg[sname] = {"name": sname, "count": 0, "revenue_kwd": 0.0}
        home_svc_agg[sname]["count"] += 1
        home_svc_agg[sname]["revenue_kwd"] = round(home_svc_agg[sname]["revenue_kwd"] + float(h.total_amount), 3)

        bname = h.branch_name or "Home Service"
        if bname not in branch_agg:
            branch_agg[bname] = {"name": bname, "vouchers_count": 0, "home_services_count": 0, "revenue_kwd": 0.0}
        branch_agg[bname]["home_services_count"] += 1
        branch_agg[bname]["revenue_kwd"] = round(branch_agg[bname]["revenue_kwd"] + float(h.total_amount), 3)

    top_services = sorted(svc_agg.values(), key=lambda x: (-x["revenue_kwd"], -(x["vouchers_count"] + x["home_services_count"])))[:10]
    top_branches = sorted(branch_agg.values(), key=lambda x: (-x["revenue_kwd"], -(x["vouchers_count"] + x["home_services_count"])))[:10]
    top_home_services = sorted(home_svc_agg.values(), key=lambda x: (-x["revenue_kwd"], -x["count"]))[:10]

    home_services_list = [
        {
            "booking_id": str(h.booking_id),
            "booking_number": h.booking_number,
            "customer_key": h.customer_key,
            "customer_name": h.customer_name or "Guest Customer",
            "customer_phone": h.customer_phone or "",
            "status": h.status,
            "channel": h.channel,
            "service_name": h.service_name,
            "therapist_name": h.therapist_name,
            "area": h.area,
            "total_amount": round(float(h.total_amount), 3),
            "appointment_date": h.appointment_date.isoformat() if h.appointment_date else None,
            "created_at": h.booking_created_at.isoformat(),
        }
        for h in h_rows[:100]
    ]

    delivery_modes = {
        "on_activation": sum(1 for v in v_rows if v.delivery_mode != "scheduled"),
        "scheduled": sum(1 for v in v_rows if v.delivery_mode == "scheduled"),
    }
    gift_categories = {
        "digital": sum(1 for v in v_rows if v.gift_category != "physical"),
        "physical": sum(1 for v in v_rows if v.gift_category == "physical"),
    }

    hour_counts = Counter([v.local_hour for v in v_rows] + [h.local_hour for h in h_rows])
    peak_hours = [{"hour": hr, "label": f"{hr:02d}:00", "count": hour_counts.get(hr, 0)} for hr in range(24)]
    top_hour = max(peak_hours, key=lambda x: x["count"]) if total_orders else {"hour": 18, "label": "18:00", "count": 0}

    # ── Data-Driven Marketing & Sales Recommendations (Paid-Only) ─────────
    recommendations: list[dict[str, Any]] = []
    unredeemed_paid = max(0, paid_vouchers_count - redeemed_vouchers_count)
    if unredeemed_paid > 0:
        recommendations.append(
            {
                "id": "voucher-redemption-upsell",
                "priority": "high",
                "category": "Redemption & Upsell",
                "title": f"{unredeemed_paid} Paid Vouchers Still Unredeemed ({redemption_rate}% Redeemed)",
                "description": (
                    f"{redeemed_vouchers_count} of {paid_vouchers_count} paid vouchers have been redeemed. "
                    "Send friendly booking reminders to active voucher holders to drive branch visits and upsell add-ons/extra minutes."
                ),
                "metric": f"{redemption_rate}% redeemed",
            }
        )
    if home_services_count > 0:
        recommendations.append(
            {
                "id": "home-service-cross-sell",
                "priority": "high",
                "category": "Home Service Growth",
                "title": f"Home Services Generated {home_revenue:.3f} KWD ({home_services_count} Paid Bookings)",
                "description": (
                    f"{home_unique_customers} unique clients booked paid home services (AOV {round(home_revenue / home_services_count, 3):.3f} KWD). "
                    "Cross-sell Home Service gift vouchers to top home service clients and VIP gifters."
                ),
                "metric": f"{home_revenue:.3f} KWD home sales",
            }
        )
    if repeat_customers > 0:
        recommendations.append(
            {
                "id": "vip-repeat-loyalty",
                "priority": "medium",
                "category": "Retention & Loyalty",
                "title": f"Reward {repeat_customers} Repeat Buyers ({repeat_rate}% Repeat Rate)",
                "description": (
                    f"Repeat customers average {avg_freq}x paid orders per customer. "
                    "Target VIP / Champion buyers with exclusive bundles or loyalty bonus points."
                ),
                "metric": f"{repeat_rate}% repeat rate",
            }
        )
    if total_orders > 0:
        recommendations.append(
            {
                "id": "peak-ad-scheduling",
                "priority": "medium",
                "category": "Ad Timing",
                "title": f"Peak Paid Order Hour: {top_hour['label']} Kuwait Time",
                "description": (
                    f"Paid gift voucher and home service bookings peak around {top_hour['label']} ({top_hour['count']} orders). "
                    "Schedule Instagram/Snapchat campaigns 1–2 hours ahead of peak."
                ),
                "metric": f"Peak @ {top_hour['label']}",
            }
        )

    return {
        "date_from": date_from.isoformat(),
        "date_to": date_to.isoformat(),
        "kpis": {
            "total_orders": total_orders,
            "paid_vouchers": paid_vouchers_count,
            "redeemed_vouchers": redeemed_vouchers_count,
            "active_vouchers": active_vouchers_count,
            "redemption_rate_pct": redemption_rate,
            "home_services_count": home_services_count,
            "unique_customers": unique_customers,
            "voucher_unique_customers": voucher_unique_customers,
            "home_unique_customers": home_unique_customers,
            "repeat_customers": repeat_customers,
            "repeat_customer_rate_pct": repeat_rate,
            "avg_frequency_per_customer": avg_freq,
            "total_revenue_kwd": round(total_revenue, 3),
            "voucher_revenue_kwd": round(voucher_revenue, 3),
            "home_service_revenue_kwd": round(home_revenue, 3),
            "avg_order_value_kwd": aov,
        },
        "channels": channels_breakdown,
        "daily_trend": daily_trend,
        "segments": list(segment_counts.values()),
        "customers": customers_list,
        "home_services": {
            "total_bookings": home_services_count,
            "unique_customers": home_unique_customers,
            "revenue_kwd": round(home_revenue, 3),
            "avg_order_value_kwd": round(home_revenue / home_services_count, 3) if home_services_count else 0.0,
            "top_services": top_home_services,
            "recent_bookings": home_services_list,
        },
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
