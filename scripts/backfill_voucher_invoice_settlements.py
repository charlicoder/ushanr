#!/usr/bin/env python3
"""
One-time idempotent production backfill script for IFRS 15 Gift Voucher
Invoice Settlement tracking & multi-invoice booking linkage.

Usage:
  cd ushanr
  .venv/bin/python scripts/backfill_voucher_invoice_settlements.py --dry-run
  .venv/bin/python scripts/backfill_voucher_invoice_settlements.py --apply

Optional flags:
  --force                      Recompute even if voucher_settlement_status != 'none'
  --booknpay-db-url <url>      Override ushbooknpay Postgres URL (defaults to
                               USHBOOKNPAY_DATABASE_URL env or ../ushbooknpay/.env)

Safety guarantees:
  1. Defaults to --dry-run (no database writes unless --apply is passed).
  2. Never mutates or deletes historical posted GL journal_entries.
  3. Idempotent: safe to re-run without creating duplicate settlement rows.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
from collections import Counter
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

# Ensure ushanr app package is importable when invoked from any cwd
_SCRIPT_DIR = Path(__file__).resolve().parent
_USHANR_ROOT = _SCRIPT_DIR.parent
if str(_USHANR_ROOT) not in sys.path:
    sys.path.insert(0, str(_USHANR_ROOT))

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.database import get_db
from app.models.invoice import (
    Invoice,
    InvoiceRole,
    VoucherSettlementStatus,
)

ZERO = Decimal("0.000")
PRECISION = Decimal("0.001")


def _q(val: Any) -> Decimal:
    return Decimal(str(val or 0)).quantize(PRECISION, rounding=ROUND_HALF_UP)


def _discover_booknpay_db_url(explicit: str | None) -> str | None:
    if explicit:
        return explicit.strip()
    env_url = os.environ.get("USHBOOKNPAY_DATABASE_URL")
    if env_url:
        return env_url.strip()
    candidate_env = _USHANR_ROOT.parent / "ushbooknpay" / ".env"
    if candidate_env.exists():
        for line in candidate_env.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("DATABASE_URL="):
                val = line.split("=", 1)[1].strip().strip('"').strip("'")
                if val:
                    return val
    return None


def _to_async_pg_url(url: str) -> str:
    if url.startswith("postgresql+asyncpg://"):
        return url
    if url.startswith("postgresql+psycopg"):
        return "postgresql+asyncpg://" + url.split("://", 1)[1]
    if url.startswith("postgresql://"):
        return "postgresql+asyncpg://" + url.split("://", 1)[1]
    if url.startswith("postgres://"):
        return "postgresql+asyncpg://" + url.split("://", 1)[1]
    return url


async def _load_vouchers_from_booknpay(db_url: str) -> dict[str, dict[str, Any]]:
    """Fetch voucher status, total_amount, services, and redemptions from ushbooknpay."""
    engine = create_async_engine(_to_async_pg_url(db_url), pool_pre_ping=True)
    by_key: dict[str, dict[str, Any]] = {}
    try:
        async with engine.connect() as conn:
            res = await conn.execute(
                sa.text(
                    """
                    SELECT
                        id::text AS id,
                        voucher_number,
                        status,
                        total_amount,
                        services,
                        redemptions
                    FROM gift_vouchers
                    """
                )
            )
            for row in res.mappings().all():
                rec = dict(row)
                by_key[rec["id"]] = rec
                if rec.get("voucher_number"):
                    by_key[str(rec["voucher_number"])] = rec
    finally:
        await engine.dispose()
    return by_key


def _estimate_partial_redeemed_amount(voucher: dict[str, Any], invoice_total: Decimal) -> Decimal:
    """Estimate redeemed value for a historically partially-redeemed voucher."""
    redemptions = voucher.get("redemptions") or []
    if not isinstance(redemptions, list) or not redemptions:
        return ZERO

    # 1. If redemptions already store explicit settled_amount / amount, sum them
    explicit_sum = ZERO
    has_explicit = False
    for r in redemptions:
        if isinstance(r, dict) and r.get("settled_amount") not in (None, ""):
            explicit_sum += _q(r["settled_amount"])
            has_explicit = True
    if has_explicit:
        return min(invoice_total, explicit_sum)

    # 2. Otherwise prorate by redeemed service count / total gifted services
    services = voucher.get("services") or []
    total_services = len(services) if isinstance(services, list) and len(services) > 0 else 1
    used_ids: set[str] = set()
    for r in redemptions:
        if not isinstance(r, dict):
            continue
        for s in (r.get("services") or []):
            if isinstance(s, dict) and s.get("service_id"):
                used_ids.add(str(s["service_id"]).strip().lower())
    if not used_ids:
        return ZERO

    ratio = min(Decimal("1"), Decimal(len(used_ids)) / Decimal(total_services))
    return min(invoice_total, _q(invoice_total * ratio))


async def run_backfill(*, apply_changes: bool, force: bool, booknpay_db_url: str | None) -> None:
    resolved_bnp_url = _discover_booknpay_db_url(booknpay_db_url)
    vouchers_map: dict[str, dict[str, Any]] = {}
    if resolved_bnp_url:
        print("[backfill] Loading gift_vouchers snapshot from ushbooknpay DB...")
        vouchers_map = await _load_vouchers_from_booknpay(resolved_bnp_url)
        print(f"[backfill] Loaded {len(vouchers_map)} voucher lookup keys from ushbooknpay.")
    else:
        print(
            "[backfill] WARNING: No ushbooknpay DB URL found. "
            "All active voucher invoices will default to 'unsettled'."
        )

    counts = Counter()
    totals = Counter()

    async for session in get_db():
        # 1. Backfill parent_booking_id on legacy booking invoices
        bk_res = await session.execute(
            sa.select(Invoice).where(
                Invoice.is_deleted.is_(False),
                Invoice.source_document_type == "booking",
                Invoice.source_document_id.is_not(None),
                Invoice.parent_booking_id.is_(None),
            )
        )
        legacy_bookings = bk_res.scalars().all()
        counts["legacy_booking_parent_linked"] = len(legacy_bookings)
        if apply_changes:
            for b_inv in legacy_bookings:
                b_inv.parent_booking_id = str(b_inv.source_document_id)
                session.add(b_inv)

        # 2. Backfill gift voucher invoices
        vou_res = await session.execute(
            sa.select(Invoice).where(
                Invoice.is_deleted.is_(False),
                Invoice.source_document_type.in_(["gift_voucher", "gift_voucher_purchase"]),
            )
        )
        vou_invoices = vou_res.scalars().all()

        for inv in vou_invoices:
            if not force and inv.voucher_settlement_status != VoucherSettlementStatus.NONE.value:
                counts["skipped_already_initialized"] += 1
                continue

            inv_total = _q(inv.amount_total)
            v_rec = (
                vouchers_map.get(str(inv.source_document_id or ""))
                or vouchers_map.get(str(inv.source_document_ref or ""))
                or vouchers_map.get(str(inv.reference or ""))
            )
            v_status = str((v_rec or {}).get("status") or "").strip().lower()

            if v_status in ("redeemed", "fulfilled"):
                settled = inv_total
                remaining = ZERO
                stl_status = VoucherSettlementStatus.FULLY_SETTLED.value
            elif v_status == "partially_redeemed":
                settled = _estimate_partial_redeemed_amount(v_rec or {}, inv_total)
                remaining = max(ZERO, _q(inv_total - settled))
                stl_status = (
                    VoucherSettlementStatus.FULLY_SETTLED.value
                    if remaining == ZERO
                    else VoucherSettlementStatus.PARTIALLY_SETTLED.value
                )
            elif v_status in ("cancelled", "expired", "refunded"):
                settled = ZERO
                remaining = ZERO
                stl_status = VoucherSettlementStatus.NONE.value
            else:
                # active, scheduled, or unknown paid voucher -> available for settlement
                settled = ZERO
                remaining = inv_total
                stl_status = VoucherSettlementStatus.UNSETTLED.value

            counts[f"voucher_{stl_status}"] += 1
            totals[f"settled_{stl_status}"] += float(settled)
            totals[f"remaining_{stl_status}"] += float(remaining)

            if apply_changes:
                inv.invoice_role = InvoiceRole.GIFT_VOUCHER.value
                inv.voucher_amount_settled = float(settled)
                inv.voucher_amount_remaining = float(remaining)
                inv.voucher_settlement_status = stl_status
                session.add(inv)

        if apply_changes:
            await session.commit()
            print("[backfill] COMMITTED changes to ushanr database.")
        else:
            await session.rollback()
            print("[backfill] DRY RUN complete (no changes written). Pass --apply to commit.")

        print("\nSummary:")
        for k, v in sorted(counts.items()):
            print(f"  {k:34}: {v}")
        print("\nAmounts (KWD):")
        for k, v in sorted(totals.items()):
            print(f"  {k:34}: {v:.3f}")
        break


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Backfill IFRS 15 voucher invoice settlement tracking & parent_booking_id."
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Preview changes without writing (default).")
    mode.add_argument("--apply", action="store_true", help="Commit backfill changes to ushanr DB.")
    parser.add_argument("--force", action="store_true", help="Recompute even already-initialized voucher invoices.")
    parser.add_argument("--booknpay-db-url", default=None, help="Explicit ushbooknpay Postgres URL.")
    args = parser.parse_args()

    asyncio.run(
        run_backfill(
            apply_changes=bool(args.apply),
            force=bool(args.force),
            booknpay_db_url=args.booknpay_db_url,
        )
    )


if __name__ == "__main__":
    main()
