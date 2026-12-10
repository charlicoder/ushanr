"""
app/services/voucher_settlement_service.py
──────────────────────────────────────────
IFRS 15 / GAAP Gift Voucher Redemption Settlement Service.

Accounting flow (zero double-counting of cash or revenue):
  1. Voucher Purchase (source_document_type='gift_voucher'):
       Invoice GL : Dr 120000 Accounts Receivable / Cr 230000 Gift Voucher Liability
       Payment GL : Dr Cash/Bank/POS/Gateway      / Cr 120000 Accounts Receivable
  2. Voucher Redemption (full or partial — per booking):
       Booking Invoice GL    : Dr 120000 AR / Cr 401000+403000 Service/Add-on Revenue
       Settlement Payment GL : Dr 230000 Gift Voucher Liability / Cr 120000 AR
       PaymentAllocation     : Reconciles Settlement Payment -> Booking Invoice (PAID)
       VoucherInvoiceSettlement: Links Voucher Invoice <-> Booking Invoice <-> Settlement Payment
       Updates Voucher Invoice: voucher_amount_settled, voucher_amount_remaining, status
  3. Reversal (booking cancelled before completion):
       Credit note reverses Booking Invoice (Dr 401000 / Cr 120000)
       Reversing GL entry restores Liability (Dr 120000 / Cr 230000)
       Restores Voucher Invoice voucher_amount_remaining & status.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ValidationError
from app.core.logging import get_logger
from app.models.account import Account, AccountType
from app.models.invoice import (
    Invoice,
    InvoiceRole,
    InvoiceState,
    InvoiceType,
    VoucherInvoiceSettlement,
    VoucherSettlementStatus,
)
from app.models.journal import Journal, JournalType
from app.models.payment import (
    Payment,
    PaymentAllocation,
    PaymentMethod,
    PaymentState,
    PaymentType,
)
from app.models.sequence import DocumentSequence
from app.services.double_entry import (
    DoubleEntryEngine,
    JournalEntryData,
    JournalItemData,
    double_entry_engine,
)
from app.services.invoice_service import (
    CreateInvoiceData,
    InvoiceLineData,
    InvoiceService,
)
from app.utils.timezone import local_today

logger = get_logger(__name__)

ZERO = Decimal("0.000")
PRECISION = Decimal("0.001")
ROUNDING_TOLERANCE = Decimal("0.005")

VOUCHER_LIABILITY_CODE = "230000"
AR_ACCOUNT_CODE = "120000"
SERVICE_REVENUE_CODE = "401000"
ADDON_REVENUE_CODE = "403000"


def _q(val: Any) -> Decimal:
    return Decimal(str(val or 0)).quantize(PRECISION, rounding=ROUND_HALF_UP)


async def resolve_account_by_code(
    session: AsyncSession,
    company_id: UUID,
    code: str,
    fallback_type: str | None = None,
) -> Account | None:
    """Resolve an active GL account by exact code, falling back to account_type."""
    res = await session.execute(
        select(Account).where(
            Account.company_id == company_id,
            Account.code == code,
            Account.is_active.is_(True),
            Account.is_deleted.is_(False),
        ).limit(1)
    )
    acct = res.scalar_one_or_none()
    if acct is not None:
        return acct

    # Cross-company fallback on code if single-company deployment has mismatched ID
    res_any = await session.execute(
        select(Account).where(
            Account.code == code,
            Account.is_active.is_(True),
            Account.is_deleted.is_(False),
        ).limit(1)
    )
    acct = res_any.scalar_one_or_none()
    if acct is not None:
        return acct

    if fallback_type:
        fb = await session.execute(
            select(Account).where(
                Account.company_id == company_id,
                Account.account_type == fallback_type,
                Account.is_active.is_(True),
                Account.is_deleted.is_(False),
            ).order_by(Account.code.asc()).limit(1)
        )
        return fb.scalar_one_or_none()
    return None


async def _resolve_misc_or_sale_journal(
    session: AsyncSession,
    company_id: UUID,
    preferred_type: str = JournalType.GENERAL.value,
) -> Journal:
    """Resolve a journal for posting voucher settlement entries."""
    for jtype in (preferred_type, JournalType.GENERAL.value, JournalType.SALE.value):
        res = await session.execute(
            select(Journal).where(
                Journal.company_id == company_id,
                Journal.journal_type == jtype,
                Journal.is_active.is_(True),
            ).order_by(Journal.created_at.asc()).limit(1)
        )
        j = res.scalar_one_or_none()
        if j is not None:
            return j
    res_any = await session.execute(
        select(Journal).where(Journal.is_active.is_(True)).order_by(Journal.created_at.asc()).limit(1)
    )
    j = res_any.scalar_one_or_none()
    if j is None:
        raise ValidationError("No active journal configured in ushanr.")
    return j


async def _next_settlement_payment_number(session: AsyncSession, company_id: UUID, pay_date: date) -> str:
    """Generate a sequential VSET/YYYY/MM/NNNNN number for voucher settlement payments."""
    prefix = f"VSET/{pay_date.year}/{pay_date.month:02d}/"
    res = await session.execute(
        select(DocumentSequence)
        .where(
            DocumentSequence.company_id == company_id,
            DocumentSequence.code == "voucher_settlement_payment",
        )
        .with_for_update()
    )
    seq = res.scalar_one_or_none()
    if seq is None:
        seq = DocumentSequence(
            company_id=company_id,
            code="voucher_settlement_payment",
            name="Voucher Settlement Payment Sequence",
            prefix="VSET",
            padding=5,
            next_number=1,
            step=1,
            use_date_range=True,
            is_active=True,
        )
        session.add(seq)
        await session.flush()

    num = seq.next_number
    seq.next_number = num + (seq.step or 1)
    session.add(seq)
    await session.flush()
    return f"{prefix}{num:0{seq.padding or 5}d}"


@dataclass
class VoucherSettlementResult:
    settlement_id: UUID
    booking_invoice_id: UUID
    booking_invoice_name: str | None
    booking_invoice_state: str
    booking_invoice_total: Decimal
    settlement_payment_id: UUID
    settlement_payment_name: str | None
    voucher_invoice_id: UUID
    voucher_invoice_name: str | None
    voucher_amount_total: Decimal
    voucher_amount_settled: Decimal
    voucher_amount_remaining: Decimal
    voucher_settlement_status: str
    already_settled: bool = False


class VoucherSettlementService:
    """Orchestrates IFRS 15 voucher redemption invoicing & settlement."""

    def __init__(
        self,
        session: AsyncSession,
        engine: DoubleEntryEngine | None = None,
    ) -> None:
        self._session = session
        self._engine = engine or double_entry_engine

    async def _find_and_lock_voucher_invoices(
        self,
        *,
        voucher_id: str | None = None,
        voucher_invoice_id: UUID | None = None,
        voucher_number: str | None = None,
    ) -> list[Invoice]:
        """Locate and lock all active gift voucher purchase invoices for a voucher.

        Supports both:
          - Single-invoice vouchers (source_document_id == voucher_id)
          - Split-paid vouchers (source_document_id LIKE '<voucher_id>:split:%')
        """
        if voucher_invoice_id:
            res = await self._session.execute(
                select(Invoice)
                .where(Invoice.id == voucher_invoice_id, Invoice.is_deleted.is_(False))
                .with_for_update()
            )
            inv = res.scalar_one_or_none()
            if inv is not None:
                # If this invoice is a split leg, also lock its sibling split legs
                if inv.source_document_id and ":split:" in inv.source_document_id:
                    base_id = inv.source_document_id.split(":split:", 1)[0]
                    sib_res = await self._session.execute(
                        select(Invoice)
                        .where(
                            Invoice.source_document_type.in_(["gift_voucher", "gift_voucher_purchase"]),
                            Invoice.source_document_id.like(f"{base_id}:split:%"),
                            Invoice.is_deleted.is_(False),
                        )
                        .order_by(Invoice.created_at.asc())
                        .with_for_update()
                    )
                    sibs = list(sib_res.scalars().all())
                    if sibs:
                        return sibs
                return [inv]

        # 1. Exact single-invoice match
        conds = []
        if voucher_id:
            conds.append(Invoice.source_document_id == str(voucher_id))
        if voucher_number:
            conds.append(Invoice.source_document_ref == str(voucher_number))
            conds.append(Invoice.reference == str(voucher_number))
        if conds:
            res = await self._session.execute(
                select(Invoice)
                .where(
                    Invoice.source_document_type.in_(["gift_voucher", "gift_voucher_purchase"]),
                    or_(*conds),
                    Invoice.is_deleted.is_(False),
                )
                .order_by(Invoice.created_at.desc())
                .limit(1)
                .with_for_update()
            )
            exact = res.scalar_one_or_none()
            if exact is not None:
                return [exact]

        # 2. Split-payment voucher invoices: source_document_id LIKE '<voucher_id>:split:%'
        split_conds = []
        if voucher_id:
            split_conds.append(Invoice.source_document_id.like(f"{voucher_id}:split:%"))
        if voucher_number:
            split_conds.append(Invoice.source_document_ref.like(f"{voucher_number} (Split %)"))
        if split_conds:
            res = await self._session.execute(
                select(Invoice)
                .where(
                    Invoice.source_document_type.in_(["gift_voucher", "gift_voucher_purchase"]),
                    or_(*split_conds),
                    Invoice.is_deleted.is_(False),
                )
                .order_by(Invoice.created_at.asc())
                .with_for_update()
            )
            split_invs = list(res.scalars().all())
            if split_invs:
                return split_invs

        return []

    async def settle_booking_from_voucher(
        self,
        *,
        company_id: UUID,
        partner_id: UUID,
        booking_id: str,
        booking_number: str,
        voucher_id: str,
        voucher_number: str | None,
        lines: list[InvoiceLineData],
        settlement_amount: Decimal | None = None,
        invoice_date: date | None = None,
        currency_code: str = "KWD",
        notes: str | None = None,
        voucher_invoice_id: UUID | None = None,
        sale_journal_id: UUID | None = None,
        posted_by: str = "system",
    ) -> VoucherSettlementResult:
        """
        Idempotently create a Booking Redemption Invoice, settle it against the
        Gift Voucher Invoice via a non-cash Gift Voucher Liability Settlement Payment,
        and record the VoucherInvoiceSettlement subledger link.
        """
        eff_date = invoice_date or local_today()

        # 1. Idempotency check: existing active settlement for this booking_id
        existing_res = await self._session.execute(
            select(VoucherInvoiceSettlement)
            .where(
                VoucherInvoiceSettlement.booking_id == str(booking_id),
                VoucherInvoiceSettlement.is_reversed.is_(False),
            )
            .limit(1)
        )
        existing_stl = existing_res.scalar_one_or_none()
        if existing_stl is not None:
            bk_inv = await self._session.get(Invoice, existing_stl.booking_invoice_id) if existing_stl.booking_invoice_id else None
            vou_inv = await self._session.get(Invoice, existing_stl.voucher_invoice_id)
            stl_pmt = await self._session.get(Payment, existing_stl.settlement_payment_id) if existing_stl.settlement_payment_id else None
            return VoucherSettlementResult(
                settlement_id=existing_stl.id,
                booking_invoice_id=bk_inv.id if bk_inv else existing_stl.booking_invoice_id,
                booking_invoice_name=bk_inv.name if bk_inv else None,
                booking_invoice_state=bk_inv.state if bk_inv else InvoiceState.PAID.value,
                booking_invoice_total=_q(bk_inv.amount_total if bk_inv else existing_stl.amount),
                settlement_payment_id=stl_pmt.id if stl_pmt else existing_stl.settlement_payment_id,
                settlement_payment_name=stl_pmt.name if stl_pmt else None,
                voucher_invoice_id=vou_inv.id if vou_inv else existing_stl.voucher_invoice_id,
                voucher_invoice_name=vou_inv.name if vou_inv else None,
                voucher_amount_total=_q(vou_inv.amount_total if vou_inv else 0),
                voucher_amount_settled=_q(vou_inv.voucher_amount_settled if vou_inv else existing_stl.amount),
                voucher_amount_remaining=_q(vou_inv.voucher_amount_remaining if vou_inv else 0),
                voucher_settlement_status=(
                    vou_inv.voucher_settlement_status if vou_inv else VoucherSettlementStatus.PARTIALLY_SETTLED.value
                ),
                already_settled=True,
            )

        # 2. Lock parent Gift Voucher Invoice(s) — supports both single and split-paid vouchers
        vou_invs = await self._find_and_lock_voucher_invoices(
            voucher_id=voucher_id,
            voucher_invoice_id=voucher_invoice_id,
            voucher_number=voucher_number,
        )
        if not vou_invs:
            raise ValidationError(
                f"Gift voucher invoice not found for voucher '{voucher_number or voucher_id}'."
            )

        vou_inv = vou_invs[0]
        # Auto-initialize legacy or split-leg voucher invoices on first redemption
        for vi in vou_invs:
            vi_total = _q(vi.amount_total)
            if vi.voucher_settlement_status == VoucherSettlementStatus.NONE.value:
                if vi.invoice_role != "split_payment":
                    vi.invoice_role = InvoiceRole.GIFT_VOUCHER.value
                vi.voucher_amount_settled = float(ZERO)
                vi.voucher_amount_remaining = float(vi_total)
                vi.voucher_settlement_status = VoucherSettlementStatus.UNSETTLED.value

        vou_total = _q(sum((_q(vi.amount_total) for vi in vou_invs), ZERO))
        vou_settled = _q(sum((_q(vi.voucher_amount_settled) for vi in vou_invs), ZERO))
        vou_remaining = _q(sum((_q(vi.voucher_amount_remaining) for vi in vou_invs), ZERO))
        vou_inv_names_joined = " + ".join(str(vi.name) for vi in vou_invs if vi.name) or str(vou_inv.name or "")

        # 3. Compute & validate settlement amount
        lines_total = _q(sum((ln.compute_total() for ln in lines), ZERO))
        req_amount = _q(settlement_amount) if settlement_amount is not None else lines_total
        if req_amount <= ZERO:
            raise ValidationError("Voucher settlement amount must be greater than zero.")

        if req_amount > vou_remaining:
            if (req_amount - vou_remaining) <= ROUNDING_TOLERANCE:
                req_amount = vou_remaining
            else:
                raise ValidationError(
                    f"Settlement amount ({req_amount:.3f} {currency_code}) exceeds remaining "
                    f"gift voucher invoice balance ({vou_remaining:.3f} {currency_code})."
                )

        # If lines_total differs slightly from req_amount (e.g. voucher-level discount rounding),
        # adjust the last line's unit_price so booking invoice total == req_amount exactly.
        if lines and abs(lines_total - req_amount) > ZERO:
            diff = req_amount - lines_total
            last_ln = lines[-1]
            if last_ln.quantity > ZERO:
                adj_unit = (last_ln.unit_price + (diff / last_ln.quantity)).quantize(
                    PRECISION, rounding=ROUND_HALF_UP
                )
                if adj_unit >= ZERO:
                    last_ln.unit_price = adj_unit

        # 4. Resolve journals & GL accounts
        effective_company_id = vou_inv.company_id or company_id
        if sale_journal_id is None:
            sale_journal = await _resolve_misc_or_sale_journal(
                self._session, effective_company_id, JournalType.SALE.value
            )
            sale_journal_id = sale_journal.id

        liability_acct = await resolve_account_by_code(
            self._session, effective_company_id, VOUCHER_LIABILITY_CODE, AccountType.LIABILITY.value
        )
        ar_acct = await resolve_account_by_code(
            self._session, effective_company_id, AR_ACCOUNT_CODE, AccountType.ASSET.value
        )
        if liability_acct is None or ar_acct is None:
            raise ValidationError(
                "Required GL accounts (230000 Gift Voucher Liability / 120000 Accounts Receivable) not configured."
            )

        # 5. Create & post Booking Redemption Invoice (Dr 120000 AR / Cr 401000+403000 Revenue)
        inv_svc = InvoiceService(self._session, engine=self._engine)
        ref_label = booking_number or booking_id
        vou_label = voucher_number or vou_inv_names_joined or voucher_id
        bk_notes = notes or f"Booking {ref_label} — Redeemed from Gift Voucher {vou_label} (Invoice {vou_inv_names_joined})"

        bk_inv = await inv_svc.create_invoice(
            CreateInvoiceData(
                company_id=effective_company_id,
                partner_id=partner_id,
                journal_id=sale_journal_id,
                invoice_type=InvoiceType.INVOICE.value,
                invoice_date=eff_date,
                lines=lines,
                currency_code=currency_code,
                reference=ref_label,
                notes=bk_notes,
                source_document_type="booking",
                source_document_id=str(booking_id),
                source_document_ref=ref_label,
                is_paid=False,
            )
        )
        bk_inv.parent_booking_id = str(booking_id)
        bk_inv.invoice_role = InvoiceRole.VOUCHER_REDEMPTION.value
        self._session.add(bk_inv)
        await self._session.flush()

        bk_inv = await inv_svc.post_invoice(bk_inv.id, posted_by=posted_by)
        bk_total = _q(bk_inv.amount_total)
        actual_settle = min(bk_total, vou_remaining)

        # 6. Create & post Voucher Settlement Payment (Dr 230000 Liability / Cr 120000 AR)
        settle_journal = await _resolve_misc_or_sale_journal(
            self._session, effective_company_id, JournalType.GENERAL.value
        )
        pmt_name = await _next_settlement_payment_number(self._session, effective_company_id, eff_date)

        je_data = JournalEntryData(
            company_id=effective_company_id,
            journal_id=settle_journal.id,
            entry_date=eff_date,
            reference=f"Voucher Settlement {vou_inv.name} -> {bk_inv.name}",
            narration=(
                f"IFRS 15 Gift Voucher Redemption Settlement: {vou_label} "
                f"({vou_inv.name}) applied to Booking {ref_label} ({bk_inv.name})"
            ),
            currency_code=currency_code,
            source_document_type="voucher_settlement",
            source_document_id=str(booking_id),
            posted_by=posted_by,
            items=[
                JournalItemData(
                    account_id=liability_acct.id,
                    partner_id=partner_id,
                    name=f"Gift Voucher Liability Settled — {vou_label}",
                    debit=actual_settle,
                    credit=ZERO,
                    currency_code=currency_code,
                ),
                JournalItemData(
                    account_id=ar_acct.id,
                    partner_id=partner_id,
                    name=f"AR Cleared via Gift Voucher — {bk_inv.name}",
                    debit=ZERO,
                    credit=actual_settle,
                    currency_code=currency_code,
                ),
            ],
        )
        stl_je = await self._engine.create_and_post_entry(self._session, je_data)

        stl_pmt = Payment(
            company_id=effective_company_id,
            name=pmt_name,
            reference=f"{vou_inv.name} -> {bk_inv.name}",
            is_refund=False,
            is_voucher_settlement=True,
            source_voucher_invoice_id=vou_inv.id,
            payment_type=PaymentType.INBOUND.value,
            state=PaymentState.RECONCILED.value,
            partner_id=partner_id,
            journal_id=settle_journal.id,
            journal_entry_id=stl_je.id,
            payment_date=eff_date,
            amount=float(actual_settle),
            amount_residual=float(ZERO),
            currency_code=currency_code,
            payment_method=PaymentMethod.GIFT_VOUCHER.value,
            payment_provider="gift_voucher",
            invoice_id_external=bk_inv.name,
            reference_id=vou_inv.name,
            notes=f"Settled from Gift Voucher Invoice {vou_inv.name} ({vou_label})",
            created_by=posted_by,
        )
        self._session.add(stl_pmt)
        await self._session.flush()

        # 7. Reconcile Settlement Payment -> Booking Invoice via PaymentAllocation
        alloc = PaymentAllocation(
            payment_id=stl_pmt.id,
            invoice_id=bk_inv.id,
            amount=float(actual_settle),
            currency_code=currency_code,
            allocation_date=eff_date,
        )
        self._session.add(alloc)

        bk_inv.amount_paid = float(actual_settle)
        bk_residual = max(ZERO, bk_total - actual_settle)
        bk_inv.amount_residual = float(bk_residual)
        bk_inv.state = InvoiceState.PAID.value if bk_residual == ZERO else InvoiceState.PARTIAL.value
        self._session.add(bk_inv)

        # 8. Update parent Voucher Invoice balance(s) & insert VoucherInvoiceSettlement
        # (voucher_invoice_settlements.booking_invoice_id is UNIQUE, so one settlement
        #  row records the full actual_settle while each split-leg voucher invoice has
        #  its settled/remaining balance updated proportionally/sequentially.)
        remaining_to_allocate = actual_settle
        consumed_parts: list[str] = []
        for vi in vou_invs:
            if remaining_to_allocate <= ZERO:
                break
            vi_total = _q(vi.amount_total)
            vi_settled = _q(vi.voucher_amount_settled)
            vi_rem = _q(vi.voucher_amount_remaining)
            if vi_rem <= ZERO:
                continue
            leg_alloc = min(remaining_to_allocate, vi_rem)
            consumed_parts.append(f"{vi.name}:{leg_alloc:.3f}")
            vi_new_settled = _q(vi_settled + leg_alloc)
            vi_new_rem = max(ZERO, _q(vi_total - vi_new_settled))
            vi.voucher_amount_settled = float(vi_new_settled)
            vi.voucher_amount_remaining = float(vi_new_rem)
            vi.voucher_settlement_status = (
                VoucherSettlementStatus.FULLY_SETTLED.value
                if vi_new_rem == ZERO
                else VoucherSettlementStatus.PARTIALLY_SETTLED.value
            )
            self._session.add(vi)
            remaining_to_allocate = _q(remaining_to_allocate - leg_alloc)

        stl_notes = bk_notes
        if len(consumed_parts) > 1:
            stl_notes = f"{bk_notes} [split_alloc={','.join(consumed_parts)}]"

        settlement = VoucherInvoiceSettlement(
            company_id=effective_company_id,
            voucher_invoice_id=vou_inv.id,
            booking_invoice_id=bk_inv.id,
            settlement_payment_id=stl_pmt.id,
            voucher_id=str(voucher_id),
            voucher_number=voucher_number,
            booking_id=str(booking_id),
            booking_number=booking_number,
            amount=float(actual_settle),
            currency_code=currency_code,
            settled_at=datetime.now(timezone.utc),
            is_reversed=False,
            notes=stl_notes,
        )
        self._session.add(settlement)
        await self._session.flush()

        new_settled = _q(sum((_q(vi.voucher_amount_settled) for vi in vou_invs), ZERO))
        new_remaining = max(ZERO, _q(vou_total - new_settled))
        combined_status = (
            VoucherSettlementStatus.FULLY_SETTLED.value
            if new_remaining == ZERO
            else VoucherSettlementStatus.PARTIALLY_SETTLED.value
        )

        logger.info(
            "voucher_invoice_settled",
            voucher_invoice=vou_inv_names_joined,
            booking_invoice=bk_inv.name,
            settlement_payment=stl_pmt.name,
            amount=str(actual_settle),
            voucher_remaining=str(new_remaining),
            voucher_status=combined_status,
        )

        return VoucherSettlementResult(
            settlement_id=settlement.id,
            booking_invoice_id=bk_inv.id,
            booking_invoice_name=bk_inv.name,
            booking_invoice_state=bk_inv.state,
            booking_invoice_total=bk_total,
            settlement_payment_id=stl_pmt.id,
            settlement_payment_name=stl_pmt.name,
            voucher_invoice_id=vou_inv.id,
            voucher_invoice_name=vou_inv_names_joined,
            voucher_amount_total=vou_total,
            voucher_amount_settled=new_settled,
            voucher_amount_remaining=new_remaining,
            voucher_settlement_status=combined_status,
            already_settled=False,
        )

    async def reverse_voucher_settlement(
        self,
        *,
        booking_id: str,
        reason: str = "Booking cancelled",
        posted_by: str = "system",
    ) -> dict[str, Any] | None:
        """
        Reverse a voucher redemption settlement when a booking is cancelled before completion:
          - Creates a Credit Note reversing the Booking Invoice (Dr 401000 / Cr 120000)
          - Posts a reversing GL entry restoring Gift Voucher Liability (Dr 120000 / Cr 230000)
          - Marks VoucherInvoiceSettlement.is_reversed = True
          - Restores voucher_amount_remaining on the Gift Voucher Invoice.
        """
        res = await self._session.execute(
            select(VoucherInvoiceSettlement)
            .where(
                VoucherInvoiceSettlement.booking_id == str(booking_id),
                VoucherInvoiceSettlement.is_reversed.is_(False),
            )
            .order_by(VoucherInvoiceSettlement.created_at.asc())
            .with_for_update()
        )
        stls = list(res.scalars().all())
        if not stls:
            return None
        stl = stls[0]

        vou_inv_objs: dict[UUID, Invoice] = {}
        for s_row in stls:
            vi_res = await self._session.execute(
                select(Invoice).where(Invoice.id == s_row.voucher_invoice_id).with_for_update()
            )
            vi_obj = vi_res.scalar_one_or_none()
            if vi_obj is not None:
                vou_inv_objs[vi_obj.id] = vi_obj
        vou_inv_obj = vou_inv_objs.get(stl.voucher_invoice_id)
        if vou_inv_obj is None:
            return None

        eff_date = local_today()
        rev_amount = _q(sum((_q(s_row.amount) for s_row in stls), ZERO))
        company_id = vou_inv_obj.company_id

        # 1. Credit note on booking invoice (if present)
        credit_note_name = None
        if stl.booking_invoice_id:
            inv_svc = InvoiceService(self._session, engine=self._engine)
            bk_inv = await self._session.get(Invoice, stl.booking_invoice_id)
            if bk_inv and bk_inv.state in (
                InvoiceState.POSTED.value,
                InvoiceState.PARTIAL.value,
                InvoiceState.PAID.value,
            ):
                cn = await inv_svc.create_credit_note(
                    bk_inv.id,
                    reason=f"Voucher booking cancelled: {reason}",
                    credit_date=eff_date,
                    posted_by=posted_by,
                )
                credit_note_name = cn.name

        # 2. Restore Gift Voucher Liability (Dr 120000 AR / Cr 230000 Liability)
        liability_acct = await resolve_account_by_code(
            self._session, company_id, VOUCHER_LIABILITY_CODE, AccountType.LIABILITY.value
        )
        ar_acct = await resolve_account_by_code(
            self._session, company_id, AR_ACCOUNT_CODE, AccountType.ASSET.value
        )
        if liability_acct and ar_acct:
            settle_journal = await _resolve_misc_or_sale_journal(
                self._session, company_id, JournalType.GENERAL.value
            )
            rev_je_data = JournalEntryData(
                company_id=company_id,
                journal_id=settle_journal.id,
                entry_date=eff_date,
                reference=f"Rev Voucher Settlement {vou_inv_obj.name}",
                narration=f"Reversal of voucher settlement for cancelled booking {stl.booking_number or booking_id}: {reason}",
                currency_code=stl.currency_code,
                source_document_type="voucher_settlement_reversal",
                source_document_id=str(booking_id),
                posted_by=posted_by,
                items=[
                    JournalItemData(
                        account_id=ar_acct.id,
                        partner_id=vou_inv_obj.partner_id,
                        name=f"Reverse AR Settlement — {stl.booking_number or booking_id}",
                        debit=rev_amount,
                        credit=ZERO,
                        currency_code=stl.currency_code,
                    ),
                    JournalItemData(
                        account_id=liability_acct.id,
                        partner_id=vou_inv_obj.partner_id,
                        name=f"Restore Gift Voucher Liability — {stl.voucher_number or vou_inv_obj.name}",
                        debit=ZERO,
                        credit=rev_amount,
                        currency_code=stl.currency_code,
                    ),
                ],
            )
            await self._engine.create_and_post_entry(self._session, rev_je_data)

        # 3. Mark all settlement rows reversed & restore balances on each parent voucher invoice
        # (including sibling split-leg voucher invoices if this was a split-paid voucher)
        all_voucher_invs: list[Invoice] = list(vou_inv_objs.values())
        if stl.voucher_id:
            sib_res = await self._session.execute(
                select(Invoice)
                .where(
                    Invoice.source_document_type.in_(["gift_voucher", "gift_voucher_purchase"]),
                    Invoice.source_document_id.like(f"{stl.voucher_id}:split:%"),
                    Invoice.is_deleted.is_(False),
                )
                .order_by(Invoice.created_at.desc())
                .with_for_update()
            )
            for sib in sib_res.scalars().all():
                if sib.id not in vou_inv_objs:
                    vou_inv_objs[sib.id] = sib
                    all_voucher_invs.append(sib)

        for s_row in stls:
            s_row.is_reversed = True
            self._session.add(s_row)

        rem_to_restore = rev_amount
        for vi_obj in all_voucher_invs:
            if rem_to_restore <= ZERO:
                break
            vi_total = _q(vi_obj.amount_total)
            vi_settled = _q(vi_obj.voucher_amount_settled)
            if vi_settled <= ZERO:
                continue
            restore_leg = min(rem_to_restore, vi_settled)
            vi_new_settled = max(ZERO, _q(vi_settled - restore_leg))
            vi_new_remaining = min(vi_total, _q(vi_total - vi_new_settled))
            vi_obj.voucher_amount_settled = float(vi_new_settled)
            vi_obj.voucher_amount_remaining = float(vi_new_remaining)
            if vi_new_settled == ZERO:
                vi_obj.voucher_settlement_status = VoucherSettlementStatus.UNSETTLED.value
            elif vi_new_remaining == ZERO:
                vi_obj.voucher_settlement_status = VoucherSettlementStatus.FULLY_SETTLED.value
            else:
                vi_obj.voucher_settlement_status = VoucherSettlementStatus.PARTIALLY_SETTLED.value
            self._session.add(vi_obj)
            rem_to_restore = _q(rem_to_restore - restore_leg)

        await self._session.flush()
        new_settled = _q(sum((_q(v.voucher_amount_settled) for v in vou_inv_objs.values()), ZERO))
        new_remaining = _q(sum((_q(v.voucher_amount_remaining) for v in vou_inv_objs.values()), ZERO))

        return {
            "settlement_id": str(stl.id),
            "credit_note_name": credit_note_name,
            "voucher_invoice_id": str(vou_inv_obj.id),
            "voucher_invoice_name": vou_inv_obj.name,
            "restored_amount": float(rev_amount),
            "voucher_amount_settled": float(new_settled),
            "voucher_amount_remaining": float(new_remaining),
            "voucher_settlement_status": vou_inv_obj.voucher_settlement_status,
        }
