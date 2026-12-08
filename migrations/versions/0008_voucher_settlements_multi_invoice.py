"""Add IFRS 15 voucher settlement ledger & multi-invoice booking support.

Revision ID: 0008_voucher_settlements
Revises: 0007_workforce_history
Create Date: 2026-12-06
"""
from __future__ import annotations

from typing import Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "0008_voucher_settlements"
down_revision: Union[str, None] = "0007_workforce_history"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 1. Invoice columns for multi-invoice booking linkage & voucher settlement tracking
    op.execute("ALTER TABLE invoices ADD COLUMN IF NOT EXISTS parent_booking_id VARCHAR(255);")
    op.execute("ALTER TABLE invoices ADD COLUMN IF NOT EXISTS invoice_role VARCHAR(30) NOT NULL DEFAULT 'standard';")
    op.execute("ALTER TABLE invoices ADD COLUMN IF NOT EXISTS voucher_amount_settled NUMERIC(20, 3) NOT NULL DEFAULT 0.000;")
    op.execute("ALTER TABLE invoices ADD COLUMN IF NOT EXISTS voucher_amount_remaining NUMERIC(20, 3) NOT NULL DEFAULT 0.000;")
    op.execute("ALTER TABLE invoices ADD COLUMN IF NOT EXISTS voucher_settlement_status VARCHAR(20) NOT NULL DEFAULT 'none';")
    op.execute("CREATE INDEX IF NOT EXISTS ix_invoices_parent_booking_id ON invoices (parent_booking_id);")
    op.execute("CREATE INDEX IF NOT EXISTS ix_invoices_invoice_role ON invoices (invoice_role);")
    op.execute("CREATE INDEX IF NOT EXISTS ix_invoices_voucher_settlement_status ON invoices (voucher_settlement_status);")

    # 2. Payment columns for gift voucher settlement tracking
    op.execute("ALTER TABLE anr_payments ADD COLUMN IF NOT EXISTS is_voucher_settlement BOOLEAN NOT NULL DEFAULT false;")
    op.execute("ALTER TABLE anr_payments ADD COLUMN IF NOT EXISTS source_voucher_invoice_id UUID REFERENCES invoices(id) ON DELETE SET NULL;")
    op.execute("CREATE INDEX IF NOT EXISTS ix_anr_payments_source_voucher_invoice_id ON anr_payments (source_voucher_invoice_id);")

    # 3. VoucherInvoiceSettlement subledger table
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS voucher_invoice_settlements (
            id UUID PRIMARY KEY,
            company_id UUID NOT NULL,
            voucher_invoice_id UUID NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
            booking_invoice_id UUID UNIQUE REFERENCES invoices(id) ON DELETE CASCADE,
            settlement_payment_id UUID REFERENCES anr_payments(id) ON DELETE SET NULL,
            voucher_id VARCHAR(255),
            voucher_number VARCHAR(100),
            booking_id VARCHAR(255),
            booking_number VARCHAR(100),
            amount NUMERIC(20, 3) NOT NULL,
            currency_code VARCHAR(3) NOT NULL DEFAULT 'KWD',
            settled_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            is_reversed BOOLEAN NOT NULL DEFAULT false,
            notes TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        """
    )
    op.execute("CREATE INDEX IF NOT EXISTS ix_vis_voucher_invoice_id ON voucher_invoice_settlements (voucher_invoice_id);")
    op.execute("CREATE INDEX IF NOT EXISTS ix_vis_booking_invoice_id ON voucher_invoice_settlements (booking_invoice_id);")
    op.execute("CREATE INDEX IF NOT EXISTS ix_vis_settlement_payment_id ON voucher_invoice_settlements (settlement_payment_id);")
    op.execute("CREATE INDEX IF NOT EXISTS ix_vis_voucher_id ON voucher_invoice_settlements (voucher_id);")
    op.execute("CREATE INDEX IF NOT EXISTS ix_vis_booking_id ON voucher_invoice_settlements (booking_id);")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS voucher_invoice_settlements;")
    op.execute("ALTER TABLE anr_payments DROP COLUMN IF EXISTS source_voucher_invoice_id;")
    op.execute("ALTER TABLE anr_payments DROP COLUMN IF EXISTS is_voucher_settlement;")
    op.execute("ALTER TABLE invoices DROP COLUMN IF EXISTS voucher_settlement_status;")
    op.execute("ALTER TABLE invoices DROP COLUMN IF EXISTS voucher_amount_remaining;")
    op.execute("ALTER TABLE invoices DROP COLUMN IF EXISTS voucher_amount_settled;")
    op.execute("ALTER TABLE invoices DROP COLUMN IF EXISTS invoice_role;")
    op.execute("ALTER TABLE invoices DROP COLUMN IF EXISTS parent_booking_id;")
