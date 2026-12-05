"""
app/models/customer_analytics.py
────────────────────────────────
ORM models for Paid Gift Voucher & Home Service Customer Analytics stored in ushanr:
  - analytics_voucher_events      : one upserted snapshot per PAID gift voucher (incl. redemption info)
  - analytics_home_service_events : one upserted snapshot per PAID / COMPLETED home service booking
  - analytics_sync_runs           : audit log of scheduled (1 AM) & manual sync executions
"""
from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import Date, DateTime, Index, Integer, Numeric, String, Text, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class AnalyticsVoucherEvent(Base):
    """Denormalized PAID gift voucher snapshot for customer & marketing analytics."""

    __tablename__ = "analytics_voucher_events"

    voucher_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    voucher_number: Mapped[str] = mapped_column(String(80), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    voucher_bucket: Mapped[str] = mapped_column(
        String(20), nullable=False, default="success", index=True, comment="Always 'success' (paid vouchers only)"
    )
    channel: Mapped[str] = mapped_column(
        String(32), nullable=False, index=True, comment="'ushweb' | 'ushdesk' | 'ushspa' | 'other'"
    )
    raw_payment_through: Mapped[str | None] = mapped_column(String(64), nullable=True)
    site_domain: Mapped[str | None] = mapped_column(String(64), nullable=True)

    # Customer (sender / buyer) identification
    sender_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    sender_key: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    sender_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    sender_phone: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    sender_email: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # Recipient summary
    recipient_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    recipient_phone: Mapped[str | None] = mapped_column(String(64), nullable=True)

    # Commercial & product attributes
    total_amount: Mapped[Decimal] = mapped_column(Numeric(12, 3), nullable=False, default=Decimal("0.000"))
    currency: Mapped[str] = mapped_column(String(10), nullable=False, default="KWD")
    service_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    branch_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    delivery_mode: Mapped[str] = mapped_column(String(32), nullable=False, default="on_activation")
    gift_category: Mapped[str] = mapped_column(String(32), nullable=False, default="digital")
    payment_provider: Mapped[str | None] = mapped_column(String(64), nullable=True)

    # Redemption (used voucher) tracking
    redeemed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    redeemed_booking_id: Mapped[str | None] = mapped_column(String(64), nullable=True)

    # Time dimensions (Asia/Kuwait local_date & local_hour for fast range queries)
    voucher_created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    local_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    local_hour: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    synced_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        Index("ix_analytics_voucher_date_bucket", "local_date", "voucher_bucket"),
        Index("ix_analytics_voucher_date_channel", "local_date", "channel"),
        Index("ix_analytics_voucher_sender_date", "sender_key", "local_date"),
    )


class AnalyticsHomeServiceEvent(Base):
    """Denormalized PAID / COMPLETED home service booking snapshot for customer analytics."""

    __tablename__ = "analytics_home_service_events"

    booking_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    booking_number: Mapped[str] = mapped_column(String(80), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    payment_status: Mapped[str] = mapped_column(String(40), nullable=False, default="success")
    channel: Mapped[str] = mapped_column(
        String(32), nullable=False, index=True, comment="'ushweb' | 'ushdesk' | 'ushspa' | 'other'"
    )
    raw_payment_through: Mapped[str | None] = mapped_column(String(64), nullable=True)

    # Customer identification (same canonical key format as AnalyticsVoucherEvent.sender_key)
    customer_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    customer_key: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    customer_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    customer_phone: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    customer_email: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # Commercial & service attributes
    total_amount: Mapped[Decimal] = mapped_column(Numeric(12, 3), nullable=False, default=Decimal("0.000"))
    currency: Mapped[str] = mapped_column(String(10), nullable=False, default="KWD")
    service_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    branch_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    therapist_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    area: Mapped[str | None] = mapped_column(String(128), nullable=True)

    # Time dimensions
    appointment_date: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    booking_created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    local_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    local_hour: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    synced_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        Index("ix_analytics_home_date_channel", "local_date", "channel"),
        Index("ix_analytics_home_customer_date", "customer_key", "local_date"),
    )


class AnalyticsSyncRun(Base):
    """Audit log of scheduled (nightly 1 AM) and manual admin analytics sync runs."""

    __tablename__ = "analytics_sync_runs"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    trigger_type: Mapped[str] = mapped_column(String(20), nullable=False, default="scheduled")
    triggered_by: Mapped[str | None] = mapped_column(String(120), nullable=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="running", index=True)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    vouchers_fetched: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    vouchers_stored: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    home_services_stored: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
