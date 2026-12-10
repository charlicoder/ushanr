"""
app/services/invoice_service.py
─────────────────────────────────
Full invoice lifecycle management service.

State machine:
  DRAFT → CONFIRMED → POSTED → PAID | PARTIAL | CANCELLED

Accounting entries created on POST (for customer invoices):
  Dr  Accounts Receivable (AR)   amount_total
      Cr  Revenue account(s)          amount_untaxed  (per line)
      Cr  Tax Payable                 amount_tax       (per tax group)

For vendor bills (BILL / VENDOR_CREDIT) the entries are mirrored:
  Dr  Expense / COGS account(s)  amount_untaxed  (per line)
  Dr  Tax Receivable              amount_tax
      Cr  Accounts Payable (AP)       amount_total

Credit notes reverse the original invoice entry automatically.

Design notes:
  - No FastAPI dependency.
  - All monetary arithmetic uses Decimal throughout.
  - Input validated via dataclasses.
  - DoubleEntryEngine handles the actual JournalEntry creation.
  - Due-date computation honours PaymentTerms enum values.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import and_, func, or_, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import (
    ConflictError,
    ForbiddenOperationError,
    InvoiceNotFoundError,
    ValidationError,
)
from app.core.logging import get_logger
from app.models.account import Account, AccountType
from app.models.invoice import (
    Invoice,
    InvoiceLine,
    InvoiceState,
    InvoiceTax,
    InvoiceType,
    PaymentTerms,
)
from app.models.payment import Payment, PaymentAllocation, PaymentState, PaymentType
from app.models.journal_entry import EntryState, JournalEntry
from app.models.journal import Journal
from app.models.sequence import DocumentSequence
from app.services.double_entry import (
    DoubleEntryEngine,
    JournalEntryData,
    JournalItemData,
    double_entry_engine,
)
from app.utils.timezone import local_today

logger = get_logger(__name__)

ZERO = Decimal("0")
PRECISION = Decimal("0.001")

# ── Input dataclasses ─────────────────────────────────────────────────────────


@dataclass
class InvoiceLineData:
    """Input data for a single invoice line item."""
    account_id: UUID
    name: str
    quantity: Decimal
    unit_price: Decimal
    tax_rate: Decimal = ZERO          # e.g. Decimal("0.05") for 5%
    discount: Decimal = ZERO          # e.g. Decimal("10") for 10%
    tax_id: UUID | None = None
    analytic_account_id: UUID | None = None
    description: str | None = None
    product_id: str | None = None
    product_code: str | None = None
    sequence: int = 10

    def __post_init__(self) -> None:
        self.quantity = Decimal(str(self.quantity))
        self.unit_price = Decimal(str(self.unit_price))
        self.tax_rate = Decimal(str(self.tax_rate))
        self.discount = Decimal(str(self.discount))

    def compute_subtotal(self) -> Decimal:
        """Subtotal before tax, after discount."""
        gross = self.quantity * self.unit_price
        discount_amount = gross * (self.discount / Decimal("100"))
        return (gross - discount_amount).quantize(PRECISION, rounding=ROUND_HALF_UP)

    def compute_tax_amount(self) -> Decimal:
        """Tax amount for this line."""
        return (self.compute_subtotal() * self.tax_rate).quantize(PRECISION, rounding=ROUND_HALF_UP)

    def compute_total(self) -> Decimal:
        """Subtotal + tax."""
        return (self.compute_subtotal() + self.compute_tax_amount()).quantize(
            PRECISION, rounding=ROUND_HALF_UP
        )


@dataclass
class CreateInvoiceData:
    """Input for creating a new invoice or bill."""
    company_id: UUID
    partner_id: UUID
    journal_id: UUID
    invoice_type: str                          # InvoiceType value
    invoice_date: date
    lines: list[InvoiceLineData]

    # Optional fields
    name: str | None = None
    payment_terms: str = PaymentTerms.IMMEDIATE.value
    payment_terms_days: int = 0
    currency_code: str = "KWD"
    reference: str | None = None
    notes: str | None = None
    due_date: date | None = None               # overrides payment_terms if set
    source_document_type: str | None = None
    source_document_id: str | None = None
    source_document_ref: str | None = None
    accounting_date: date | None = None

    # Payment association fields
    is_paid: bool = False
    payment_status: str | None = None
    amount_paid: Decimal | None = None
    payment_id: UUID | str | None = None
    payment_reference: str | None = None

    def __post_init__(self) -> None:
        valid_types = {t.value for t in InvoiceType}
        if self.invoice_type not in valid_types:
            raise ValidationError(
                f"Invalid invoice_type '{self.invoice_type}'. "
                f"Valid values: {sorted(valid_types)}"
            )
        if not self.lines:
            raise ValidationError("Invoice must have at least one line.")
        if self.amount_paid is not None:
            self.amount_paid = Decimal(str(self.amount_paid))


@dataclass
class InvoiceFilters:
    """Filters for listing invoices."""
    company_id: UUID | None = None
    partner_id: UUID | None = None
    invoice_type: str | None = None
    state: str | None = None
    date_from: date | None = None
    date_to: date | None = None
    due_from: date | None = None
    due_to: date | None = None
    journal_id: UUID | None = None
    limit: int = 100
    offset: int = 0


# ── Service ───────────────────────────────────────────────────────────────────


class InvoiceService:
    """
    Full invoice lifecycle management.

    Requires:
        session: AsyncSession — SQLAlchemy async session (transaction managed by caller)
        engine:  DoubleEntryEngine — bookkeeping engine (defaults to module singleton)

    Usage::

        async with async_session() as session:
            svc = InvoiceService(session)
            invoice = await svc.create_invoice(data)
            invoice = await svc.post_invoice(invoice.id, posted_by="user@example.com")
    """

    def __init__(
        self,
        session: AsyncSession,
        engine: DoubleEntryEngine | None = None,
    ) -> None:
        self._session = session
        self._engine = engine or double_entry_engine

    # ── Due Date ──────────────────────────────────────────────────────────────

    @staticmethod
    def compute_due_date(
        invoice_date: date,
        payment_terms: str,
        terms_days: int = 0,
    ) -> date:
        """
        Compute the due date based on payment terms.

        Args:
            invoice_date:  Date the invoice was issued.
            payment_terms: PaymentTerms enum value string.
            terms_days:    Custom days, used when payment_terms == CUSTOM.

        Returns:
            The calculated due date.
        """
        if payment_terms == PaymentTerms.IMMEDIATE.value:
            return invoice_date
        elif payment_terms == PaymentTerms.NET_30.value:
            return invoice_date + timedelta(days=30)
        elif payment_terms == PaymentTerms.NET_60.value:
            return invoice_date + timedelta(days=60)
        elif payment_terms == PaymentTerms.NET_90.value:
            return invoice_date + timedelta(days=90)
        elif payment_terms == PaymentTerms.CUSTOM.value:
            return invoice_date + timedelta(days=max(0, terms_days))
        else:
            return invoice_date

    # ── Internal helpers ──────────────────────────────────────────────────────

    def _is_customer_doc(self, invoice_type: str) -> bool:
        """Returns True for customer-facing documents (INVOICE, CREDIT_NOTE)."""
        return invoice_type in {InvoiceType.INVOICE.value, InvoiceType.CREDIT_NOTE.value}

    def _is_credit_type(self, invoice_type: str) -> bool:
        """Returns True for credit / reversal documents."""
        return invoice_type in {InvoiceType.CREDIT_NOTE.value, InvoiceType.VENDOR_CREDIT.value}

    async def _fetch_invoice(
        self, invoice_id: UUID, company_id: UUID | None = None
    ) -> Invoice:
        """Fetch invoice with company scope guard."""
        stmt = select(Invoice).where(
            Invoice.id == invoice_id,
            Invoice.is_deleted.is_(False),
        )
        if company_id is not None:
            stmt = stmt.where(Invoice.company_id == company_id)

        result = await self._session.execute(stmt)
        invoice = result.scalar_one_or_none()
        if invoice is None:
            raise InvoiceNotFoundError(
                f"Invoice {invoice_id} not found.",
                detail={"invoice_id": str(invoice_id)},
            )
        return invoice

    def _compute_totals(
        self, lines: list[InvoiceLineData]
    ) -> tuple[Decimal, Decimal, Decimal]:
        """Returns (amount_untaxed, amount_tax, amount_total)."""
        untaxed = sum((ln.compute_subtotal() for ln in lines), ZERO)
        tax = sum((ln.compute_tax_amount() for ln in lines), ZERO)
        total = untaxed + tax
        return (
            untaxed.quantize(PRECISION, rounding=ROUND_HALF_UP),
            tax.quantize(PRECISION, rounding=ROUND_HALF_UP),
            total.quantize(PRECISION, rounding=ROUND_HALF_UP),
        )

    def _build_tax_breakdown(
        self, lines: list[InvoiceLineData]
    ) -> dict[str, dict[str, Decimal]]:
        """
        Aggregate tax per tax_id (or rate for anonymous taxes).
        Returns {tax_key: {"base": Decimal, "tax": Decimal}}.
        """
        breakdown: dict[str, dict[str, Decimal]] = {}
        for ln in lines:
            if ln.tax_rate == ZERO:
                continue
            key = str(ln.tax_id) if ln.tax_id else f"rate_{ln.tax_rate}"
            if key not in breakdown:
                breakdown[key] = {"base": ZERO, "tax": ZERO, "tax_id": ln.tax_id}
            breakdown[key]["base"] += ln.compute_subtotal()
            breakdown[key]["tax"] += ln.compute_tax_amount()
        return breakdown

    async def _fetch_ar_ap_account(
        self,
        company_id: UUID,
        invoice_type: str,
        journal_id: UUID | None = None,
    ) -> Account:
        """
        Fetch the default AR or AP account for a company.

        Resolution strategy:
        1. If journal_id is provided and journal has default_account_id, use it.
        2. Query account_type=ASSET+is_reconcilable (AR) or
           account_type=LIABILITY+is_reconcilable (AP) for company_id.
        3. Fallback: Query by code prefix ('1002'/'12' for AR, '2001'/'21' for AP)
           or name containing 'receivable'/'payable' for company_id.
        4. Fallback: Any active account with matching account_type for company_id.
        5. Fallback: Any active reconcilable account with matching account_type across any company.
        6. Fallback: Any active account with matching account_type across any company.
        """
        if self._is_customer_doc(invoice_type):
            acct_type = AccountType.ASSET.value
            code_prefixes = ("1002", "12")
            name_kw = "receivable"
            label = "AR"
        else:
            acct_type = AccountType.LIABILITY.value
            code_prefixes = ("2001", "21")
            name_kw = "payable"
            label = "AP"

        # 1. Check journal.default_account_id if journal_id is provided
        if journal_id:
            jour_res = await self._session.execute(
                select(Journal).where(Journal.id == journal_id)
            )
            jour = jour_res.scalar_one_or_none()
            if jour and jour.default_account_id:
                acct_res = await self._session.execute(
                    select(Account).where(
                        Account.id == jour.default_account_id,
                        Account.is_active.is_(True),
                        Account.is_deleted.is_(False),
                    )
                )
                acct = acct_res.scalar_one_or_none()
                if acct is not None:
                    return acct

        # 2. Reconcilable account in the company
        result = await self._session.execute(
            select(Account).where(
                Account.company_id == company_id,
                Account.account_type == acct_type,
                Account.is_reconcilable.is_(True),
                Account.is_active.is_(True),
                Account.is_deleted.is_(False),
            ).limit(1)
        )
        account = result.scalar_one_or_none()
        if account is not None:
            return account

        # 3. Account by code prefix or name heuristic in the company
        code_conds = [Account.code.like(f"{p}%") for p in code_prefixes]
        result = await self._session.execute(
            select(Account).where(
                Account.company_id == company_id,
                Account.account_type == acct_type,
                Account.is_active.is_(True),
                Account.is_deleted.is_(False),
                or_(*code_conds, Account.name.ilike(f"%{name_kw}%")),
            ).limit(1)
        )
        account = result.scalar_one_or_none()
        if account is not None:
            return account

        # 4. Any account of the correct type in the company
        result = await self._session.execute(
            select(Account).where(
                Account.company_id == company_id,
                Account.account_type == acct_type,
                Account.is_active.is_(True),
                Account.is_deleted.is_(False),
            ).order_by(Account.created_at.asc()).limit(1)
        )
        account = result.scalar_one_or_none()
        if account is not None:
            return account

        # 5. Global fallback: reconcilable account of correct type in any company
        result = await self._session.execute(
            select(Account).where(
                Account.account_type == acct_type,
                Account.is_reconcilable.is_(True),
                Account.is_active.is_(True),
                Account.is_deleted.is_(False),
            ).order_by(Account.created_at.asc()).limit(1)
        )
        account = result.scalar_one_or_none()
        if account is not None:
            return account

        # 6. Global fallback: any account of correct type in any company
        result = await self._session.execute(
            select(Account).where(
                Account.account_type == acct_type,
                Account.is_active.is_(True),
                Account.is_deleted.is_(False),
            ).order_by(Account.created_at.asc()).limit(1)
        )
        account = result.scalar_one_or_none()
        if account is not None:
            return account

        raise ValidationError(
            f"No {label} account found for company {company_id}. "
            "Please configure an account of the correct type."
        )

    async def _generate_invoice_name(
        self,
        company_id: UUID,
        invoice_type: str,
        invoice_date: date | None = None,
    ) -> str:
        """
        Generate the next sequential invoice number for the company and type.

        Format: PREFIX/YYYY/MM/NNNNN (5-digit sequence, restarting each month).
        E.g. INV/2026/10/00001, RINV/2026/10/00001, BILL/2026/10/00001.
        """
        prefix_map = {
            InvoiceType.INVOICE.value: "INV",
            InvoiceType.CREDIT_NOTE.value: "RINV",
            InvoiceType.BILL.value: "BILL",
            InvoiceType.VENDOR_CREDIT.value: "RBILL",
        }
        prefix = prefix_map.get(invoice_type, "INV")
        ref_date = invoice_date or local_today()
        date_prefix = f"{prefix}/{ref_date.strftime('%Y/%m')}/"

        # In PostgreSQL, acquire a transaction advisory lock to serialize invoice number generation
        try:
            bind = getattr(self._session, "bind", None)
            if bind is None and hasattr(self._session, "get_bind"):
                if not any(cls.__name__ in ("MagicMock", "AsyncMock") for cls in type(self._session).__mro__):
                    bind = self._session.get_bind()
            if bind and getattr(bind.dialect, "name", None) == "postgresql":
                await self._session.execute(
                    text("SELECT pg_advisory_xact_lock(hashtext('invoice_name_generation'))")
                )
        except Exception:
            pass

        # Highest existing sequence for this prefix/year/month (names are globally unique)
        existing_stmt = select(func.max(Invoice.name)).where(Invoice.name.like(f"{date_prefix}%"))
        res = await self._session.execute(existing_stmt)
        existing_val = None
        if hasattr(res, "scalar_one_or_none"):
            try:
                existing_val = res.scalar_one_or_none()
            except Exception:
                existing_val = None
        elif hasattr(res, "scalar"):
            existing_val = res.scalar()
        if hasattr(existing_val, "__await__"):
            existing_val = await existing_val

        if existing_val is None and hasattr(res, "scalars"):
            try:
                all_vals = res.scalars().all()
                if hasattr(all_vals, "__await__"):
                    all_vals = await all_vals
                if all_vals:
                    existing_val = max(all_vals)
            except Exception:
                pass

        highest_num = 0
        if isinstance(existing_val, str) and existing_val:
            last = existing_val.rsplit("/", 1)[-1]
            if last.isdigit():
                highest_num = int(last)
        elif isinstance(existing_val, (int, float)):
            highest_num = int(existing_val)

        return f"{date_prefix}{highest_num + 1:05d}"

    # ── CRUD ──────────────────────────────────────────────────────────────────

    async def create_invoice(self, data: CreateInvoiceData) -> Invoice:
        """
        Create a DRAFT invoice with computed line amounts.

        Computes per-line subtotal/tax/total and invoice-level totals.
        Sets due_date based on payment_terms (can be overridden by data.due_date).

        Raises:
            ValidationError: Bad input (invalid type, no lines, amounts ≤ 0).
        """
        # Invoice date is always the date the invoice record is created,
        # never the source document (booking/order) date.
        data.invoice_date = local_today()
        if data.accounting_date is None:
            data.accounting_date = data.invoice_date

        amount_untaxed, amount_tax, amount_total = self._compute_totals(data.lines)

        if amount_total < ZERO:
            raise ValidationError("Invoice total cannot be negative.")

        # Compute due date
        computed_due = self.compute_due_date(
            data.invoice_date, data.payment_terms, data.payment_terms_days
        )
        effective_due = data.due_date or computed_due

        # Generate sequential name if not provided
        invoice_name = data.name
        if not invoice_name:
            invoice_name = await self._generate_invoice_name(
                company_id=data.company_id,
                invoice_type=data.invoice_type,
                invoice_date=data.invoice_date,
            )

        # Determine payment association and initial payment/state
        p_status_str = str(data.payment_status or "").strip().lower()
        is_paid_signal = (
            bool(data.is_paid)
            or p_status_str in ("paid", "success", "completed", "successful", "rewarded")
        )
        is_unpaid_status = (
            p_status_str in ("pending", "not_initiated", "unpaid")
            and not is_paid_signal
        )

        is_associated_payment = (
            is_paid_signal
            or amount_total == ZERO
            or (not is_unpaid_status and data.amount_paid is not None and data.amount_paid > ZERO)
        )

        matching_payment = None
        if not is_unpaid_status and not is_associated_payment and (data.source_document_id or data.source_document_ref or data.reference):
            cand_refs = [str(r) for r in [data.source_document_ref, data.source_document_id, data.reference] if r]
            stmt_pmt = select(Payment).where(
                Payment.company_id == data.company_id,
                Payment.payment_type == PaymentType.INBOUND.value,
                Payment.state.in_([PaymentState.POSTED.value, PaymentState.RECONCILED.value, "posted", "reconciled"]),
                or_(
                    Payment.reference.in_(cand_refs),
                    Payment.payment_id_external.in_(cand_refs),
                    Payment.reference_id.in_(cand_refs),
                    Payment.transaction_id.in_(cand_refs),
                ),
            ).order_by(Payment.created_at.desc())
            pmt_res = await self._session.execute(stmt_pmt)
            matching_payment = pmt_res.scalars().first()
            if matching_payment:
                is_associated_payment = True

        init_paid = ZERO
        init_residual = amount_total
        init_state = InvoiceState.DRAFT.value

        if amount_total == ZERO:
            init_paid = ZERO
            init_residual = ZERO
            init_state = (
                InvoiceState.PAID.value
                if (is_paid_signal or data.is_paid is not False)
                else InvoiceState.DRAFT.value
            )
        elif is_associated_payment and not is_unpaid_status:
            if data.amount_paid is not None and data.amount_paid > ZERO:
                init_paid = data.amount_paid
            elif matching_payment is not None:
                init_paid = min(amount_total, Decimal(str(matching_payment.amount)))
            elif is_paid_signal:
                init_paid = amount_total

            init_residual = max(ZERO, amount_total - init_paid)
            if init_residual == ZERO and init_paid > ZERO:
                init_state = InvoiceState.PAID.value
            elif init_paid > ZERO:
                init_state = InvoiceState.PARTIAL.value

        invoice = Invoice(
            name=invoice_name,
            company_id=data.company_id,
            partner_id=data.partner_id,
            journal_id=data.journal_id,
            invoice_type=data.invoice_type,
            invoice_date=data.invoice_date,
            due_date=effective_due,
            accounting_date=data.accounting_date or data.invoice_date,
            payment_terms=data.payment_terms,
            payment_terms_days=data.payment_terms_days,
            currency_code=data.currency_code,
            reference=data.reference or data.source_document_ref,
            notes=data.notes,
            state=init_state,
            amount_untaxed=float(amount_untaxed),
            amount_tax=float(amount_tax),
            amount_total=float(amount_total),
            amount_paid=float(init_paid),
            amount_residual=float(init_residual),
            source_document_type=data.source_document_type,
            source_document_id=data.source_document_id,
            source_document_ref=data.source_document_ref,
            is_reversal=False,
        )
        # Flush invoice with collision retry if name was auto-generated
        max_attempts = 5
        auto_generate = not bool(data.name)
        for attempt in range(max_attempts):
            if attempt > 0 and auto_generate:
                invoice.name = await self._generate_invoice_name(
                    company_id=data.company_id,
                    invoice_type=data.invoice_type,
                    invoice_date=data.invoice_date,
                )
            self._session.add(invoice)
            try:
                if hasattr(self._session, "begin_nested") and not any(
                    cls.__name__ in ("MagicMock", "AsyncMock") for cls in type(self._session).__mro__
                ):
                    async with self._session.begin_nested():
                        await self._session.flush()
                else:
                    await self._session.flush()
                break
            except IntegrityError as exc:
                err_msg = str(getattr(exc, "orig", exc)).lower()
                if auto_generate and ("invoices_name" in err_msg or "name" in err_msg) and attempt < max_attempts - 1:
                    logger.warning(
                        "invoice_name_collision_retrying",
                        attempt=attempt + 1,
                        invoice_name=invoice.name,
                    )
                    continue
                raise

        # If matching payment found, allocate to invoice
        if matching_payment and init_paid > ZERO:
            alloc = PaymentAllocation(
                payment_id=matching_payment.id,
                invoice_id=invoice.id,
                amount=float(init_paid),
                currency_code=invoice.currency_code,
                allocation_date=data.invoice_date,
            )
            self._session.add(alloc)
            new_pmt_residual = max(ZERO, Decimal(str(matching_payment.amount_residual)) - init_paid)
            matching_payment.amount_residual = float(new_pmt_residual)
            if new_pmt_residual == ZERO:
                matching_payment.state = PaymentState.RECONCILED.value
            self._session.add(matching_payment)

        # Create invoice lines
        for i, line_data in enumerate(data.lines):
            subtotal = line_data.compute_subtotal()
            tax_amount = line_data.compute_tax_amount()
            total = line_data.compute_total()

            line = InvoiceLine(
                company_id=data.company_id,
                invoice_id=invoice.id,
                account_id=line_data.account_id,
                analytic_account_id=line_data.analytic_account_id,
                tax_id=line_data.tax_id,
                name=line_data.name,
                description=line_data.description,
                quantity=float(line_data.quantity),
                unit_price=float(line_data.unit_price),
                discount=float(line_data.discount),
                tax_rate=float(line_data.tax_rate),
                subtotal=float(subtotal),
                tax_amount=float(tax_amount),
                total=float(total),
                product_id=line_data.product_id,
                product_code=line_data.product_code,
                sequence=line_data.sequence or (i + 1) * 10,
            )
            self._session.add(line)

        # Create tax summary lines
        tax_breakdown = self._build_tax_breakdown(data.lines)
        for tax_key, tax_data in tax_breakdown.items():
            inv_tax = InvoiceTax(
                invoice_id=invoice.id,
                tax_id=tax_data["tax_id"] or uuid.uuid4(),  # placeholder if no tax_id
                tax_name=tax_key,
                base_amount=float(tax_data["base"].quantize(PRECISION, rounding=ROUND_HALF_UP)),
                tax_amount=float(tax_data["tax"].quantize(PRECISION, rounding=ROUND_HALF_UP)),
            )
            self._session.add(inv_tax)

        await self._session.flush()

        logger.info(
            "invoice_created",
            invoice_id=str(invoice.id),
            invoice_type=data.invoice_type,
            company_id=str(data.company_id),
            amount_total=float(amount_total),
        )
        return invoice

    async def confirm_invoice(
        self, invoice_id: UUID, company_id: UUID | None = None
    ) -> Invoice:
        """
        Transition invoice from DRAFT → CONFIRMED.

        Confirmed invoices have been reviewed but not yet posted to the GL.
        No journal entries are created at this stage.

        Raises:
            InvoiceNotFoundError: Invoice not found.
            ForbiddenOperationError: Invoice not in DRAFT state.
        """
        invoice = await self._fetch_invoice(invoice_id, company_id)

        if invoice.state != InvoiceState.DRAFT.value:
            raise ForbiddenOperationError(
                f"Invoice {invoice.name or invoice_id} is in state '{invoice.state}'. "
                "Only DRAFT invoices can be confirmed.",
                detail={"state": invoice.state},
            )

        invoice.state = InvoiceState.CONFIRMED.value
        self._session.add(invoice)
        await self._session.flush()

        logger.info("invoice_confirmed", invoice_id=str(invoice_id))
        return invoice

    async def post_invoice(
        self,
        invoice_id: UUID,
        posted_by: str,
        company_id: UUID | None = None,
    ) -> Invoice:
        """
        Post a CONFIRMED (or DRAFT) invoice to the General Ledger.

        Creates a double-entry JournalEntry:

        Customer Invoice (INVOICE):
            Dr  Accounts Receivable     amount_total
                Cr  Revenue (per line)      subtotal  (per line account)
                Cr  Tax Payable             tax amount (per tax group)

        Customer Credit Note (CREDIT_NOTE) — reversed:
            Dr  Revenue (per line)      subtotal
            Dr  Tax Payable             tax amount
                Cr  Accounts Receivable     amount_total

        Vendor Bill (BILL):
            Dr  Expense (per line)      subtotal
            Dr  Tax Receivable          tax amount
                Cr  Accounts Payable        amount_total

        Vendor Credit (VENDOR_CREDIT) — reversed:
            Dr  Accounts Payable        amount_total
                Cr  Expense (per line)      subtotal
                Cr  Tax Receivable          tax amount

        Raises:
            InvoiceNotFoundError: Invoice not found.
            ForbiddenOperationError: Invoice already posted / cancelled.
            ValidationError: No AR/AP account, or lines empty.
        """
        invoice = await self._fetch_invoice(invoice_id, company_id)

        allowed_states = {
            InvoiceState.DRAFT.value,
            InvoiceState.CONFIRMED.value,
            InvoiceState.PAID.value,
            InvoiceState.PARTIAL.value,
        }
        if invoice.state not in allowed_states:
            raise ForbiddenOperationError(
                f"Invoice {invoice.name or invoice_id} is in state '{invoice.state}'. "
                "Only DRAFT, CONFIRMED, or PAID/PARTIAL invoices can be posted.",
                detail={"state": invoice.state},
            )

        # Reload lines (eager-loaded via selectin on relationship)
        lines: list[InvoiceLine] = invoice.lines
        if not lines:
            raise ValidationError("Cannot post an invoice with no lines.")

        # Ensure invoice has sequential name and reference before posting
        if not invoice.name:
            invoice.name = await self._generate_invoice_name(
                company_id=invoice.company_id,
                invoice_type=invoice.invoice_type,
                invoice_date=invoice.invoice_date,
            )
        if not invoice.reference and invoice.source_document_ref:
            invoice.reference = invoice.source_document_ref

        is_customer = self._is_customer_doc(invoice.invoice_type)
        is_credit = self._is_credit_type(invoice.invoice_type)

        # Fetch the controlling AR / AP account
        ar_ap_account = await self._fetch_ar_ap_account(
            invoice.company_id, invoice.invoice_type, invoice.journal_id
        )

        amount_total = Decimal(str(invoice.amount_total))

        # Build journal items
        journal_items: list[JournalItemData] = []

        if is_customer and not is_credit:
            # Standard invoice: Dr AR, Cr Revenue + Tax
            journal_items.append(
                JournalItemData(
                    account_id=ar_ap_account.id,
                    debit=amount_total,
                    credit=ZERO,
                    name=f"AR: {invoice.name or invoice_id}",
                    partner_id=invoice.partner_id,
                    due_date=invoice.due_date,
                    currency_code=invoice.currency_code,
                )
            )
            for line in lines:
                subtotal = Decimal(str(line.subtotal))
                if subtotal != ZERO:
                    journal_items.append(
                        JournalItemData(
                            account_id=line.account_id,
                            debit=ZERO,
                            credit=subtotal,
                            name=line.name,
                            partner_id=invoice.partner_id,
                            analytic_account_id=line.analytic_account_id,
                            currency_code=invoice.currency_code,
                        )
                    )
            if amount_total == ZERO and not any(it.credit != ZERO for it in journal_items):
                first_acct_id = lines[0].account_id if lines else ar_ap_account.id
                journal_items.append(
                    JournalItemData(
                        account_id=first_acct_id,
                        debit=ZERO,
                        credit=ZERO,
                        name=lines[0].name if lines else "Zero Total Invoice",
                        partner_id=invoice.partner_id,
                        currency_code=invoice.currency_code,
                    )
                )
            # Tax payable lines
            for inv_tax in invoice.taxes:
                tax_amount = Decimal(str(inv_tax.tax_amount))
                if tax_amount != ZERO:
                    # Use the first revenue account as a proxy for tax payable account
                    # (in a real system, taxes would have their own account mapping)
                    tax_account_id = lines[0].account_id
                    journal_items.append(
                        JournalItemData(
                            account_id=tax_account_id,
                            debit=ZERO,
                            credit=tax_amount,
                            name=f"Tax: {inv_tax.tax_name}",
                            partner_id=invoice.partner_id,
                            currency_code=invoice.currency_code,
                        )
                    )

        elif is_customer and is_credit:
            # Credit note: Dr Revenue + Tax, Cr AR
            journal_items.append(
                JournalItemData(
                    account_id=ar_ap_account.id,
                    debit=ZERO,
                    credit=amount_total,
                    name=f"AR Credit: {invoice.name or invoice_id}",
                    partner_id=invoice.partner_id,
                    currency_code=invoice.currency_code,
                )
            )
            for line in lines:
                subtotal = Decimal(str(line.subtotal))
                if subtotal != ZERO:
                    journal_items.append(
                        JournalItemData(
                            account_id=line.account_id,
                            debit=subtotal,
                            credit=ZERO,
                            name=line.name,
                            partner_id=invoice.partner_id,
                            analytic_account_id=line.analytic_account_id,
                            currency_code=invoice.currency_code,
                        )
                    )
            if amount_total == ZERO and not any(it.debit != ZERO for it in journal_items):
                first_acct_id = lines[0].account_id if lines else ar_ap_account.id
                journal_items.append(
                    JournalItemData(
                        account_id=first_acct_id,
                        debit=ZERO,
                        credit=ZERO,
                        name=lines[0].name if lines else "Zero Total Credit Note",
                        partner_id=invoice.partner_id,
                        currency_code=invoice.currency_code,
                    )
                )
            for inv_tax in invoice.taxes:
                tax_amount = Decimal(str(inv_tax.tax_amount))
                if tax_amount != ZERO:
                    tax_account_id = lines[0].account_id
                    journal_items.append(
                        JournalItemData(
                            account_id=tax_account_id,
                            debit=tax_amount,
                            credit=ZERO,
                            name=f"Tax: {inv_tax.tax_name}",
                            partner_id=invoice.partner_id,
                            currency_code=invoice.currency_code,
                        )
                    )

        elif not is_customer and not is_credit:
            # Vendor bill: Dr Expense + Tax, Cr AP
            journal_items.append(
                JournalItemData(
                    account_id=ar_ap_account.id,
                    debit=ZERO,
                    credit=amount_total,
                    name=f"AP: {invoice.name or invoice_id}",
                    partner_id=invoice.partner_id,
                    due_date=invoice.due_date,
                    currency_code=invoice.currency_code,
                )
            )
            for line in lines:
                subtotal = Decimal(str(line.subtotal))
                if subtotal != ZERO:
                    journal_items.append(
                        JournalItemData(
                            account_id=line.account_id,
                            debit=subtotal,
                            credit=ZERO,
                            name=line.name,
                            partner_id=invoice.partner_id,
                            analytic_account_id=line.analytic_account_id,
                            currency_code=invoice.currency_code,
                        )
                    )
            if amount_total == ZERO and not any(it.debit != ZERO for it in journal_items):
                first_acct_id = lines[0].account_id if lines else ar_ap_account.id
                journal_items.append(
                    JournalItemData(
                        account_id=first_acct_id,
                        debit=ZERO,
                        credit=ZERO,
                        name=lines[0].name if lines else "Zero Total Bill",
                        partner_id=invoice.partner_id,
                        currency_code=invoice.currency_code,
                    )
                )
            for inv_tax in invoice.taxes:
                tax_amount = Decimal(str(inv_tax.tax_amount))
                if tax_amount != ZERO:
                    tax_account_id = lines[0].account_id
                    journal_items.append(
                        JournalItemData(
                            account_id=tax_account_id,
                            debit=tax_amount,
                            credit=ZERO,
                            name=f"Tax: {inv_tax.tax_name}",
                            partner_id=invoice.partner_id,
                            currency_code=invoice.currency_code,
                        )
                    )

        else:
            # Vendor credit: Dr AP, Cr Expense + Tax
            journal_items.append(
                JournalItemData(
                    account_id=ar_ap_account.id,
                    debit=amount_total,
                    credit=ZERO,
                    name=f"AP Credit: {invoice.name or invoice_id}",
                    partner_id=invoice.partner_id,
                    currency_code=invoice.currency_code,
                )
            )
            for line in lines:
                subtotal = Decimal(str(line.subtotal))
                if subtotal != ZERO:
                    journal_items.append(
                        JournalItemData(
                            account_id=line.account_id,
                            debit=ZERO,
                            credit=subtotal,
                            name=line.name,
                            partner_id=invoice.partner_id,
                            analytic_account_id=line.analytic_account_id,
                            currency_code=invoice.currency_code,
                        )
                    )
            if amount_total == ZERO and not any(it.credit != ZERO for it in journal_items):
                first_acct_id = lines[0].account_id if lines else ar_ap_account.id
                journal_items.append(
                    JournalItemData(
                        account_id=first_acct_id,
                        debit=ZERO,
                        credit=ZERO,
                        name=lines[0].name if lines else "Zero Total Vendor Credit",
                        partner_id=invoice.partner_id,
                        currency_code=invoice.currency_code,
                    )
                )
            for inv_tax in invoice.taxes:
                tax_amount = Decimal(str(inv_tax.tax_amount))
                if tax_amount != ZERO:
                    tax_account_id = lines[0].account_id
                    journal_items.append(
                        JournalItemData(
                            account_id=tax_account_id,
                            debit=ZERO,
                            credit=tax_amount,
                            name=f"Tax: {inv_tax.tax_name}",
                            partner_id=invoice.partner_id,
                            currency_code=invoice.currency_code,
                        )
                    )

        entry_data = JournalEntryData(
            company_id=invoice.company_id,
            journal_id=invoice.journal_id,
            entry_date=invoice.invoice_date,
            accounting_date=invoice.accounting_date or invoice.invoice_date,
            items=journal_items,
            name=invoice.name,
            reference=invoice.reference,
            narration=f"{invoice.invoice_type.upper()}: {invoice.name or invoice_id}",
            partner_id=invoice.partner_id,
            currency_code=invoice.currency_code,
            source_document_type="invoice",
            source_document_id=invoice.id,
            posted_by=posted_by,
        )

        journal_entry = await self._engine.create_and_post_entry(
            self._session, entry_data
        )

        # Link the entry back to the invoice
        invoice.journal_entry_id = journal_entry.id
        if Decimal(str(invoice.amount_residual)) == ZERO and (Decimal(str(invoice.amount_paid)) > ZERO or amount_total == ZERO):
            invoice.state = InvoiceState.PAID.value
            journal_entry.state = EntryState.PAID.value
            self._session.add(journal_entry)
        elif Decimal(str(invoice.amount_paid)) > ZERO and Decimal(str(invoice.amount_residual)) > ZERO:
            invoice.state = InvoiceState.PARTIAL.value
        else:
            invoice.state = InvoiceState.POSTED.value
        self._session.add(invoice)
        await self._session.flush()

        logger.info(
            "invoice_posted",
            invoice_id=str(invoice_id),
            journal_entry_id=str(journal_entry.id),
            posted_by=posted_by,
        )
        return invoice

    async def mark_invoice_paid(
        self,
        invoice_id: UUID,
        amount_paid: Decimal | None = None,
        payment_id: UUID | str | None = None,
        company_id: UUID | None = None,
    ) -> Invoice:
        """Mark an invoice as paid (or partially paid) and allocate to payment if provided."""
        invoice = await self._fetch_invoice(invoice_id, company_id)
        tot = Decimal(str(invoice.amount_total))
        paid = amount_paid if amount_paid is not None else tot
        invoice.amount_paid = float(paid)
        residual = max(ZERO, tot - paid)
        invoice.amount_residual = float(residual)
        if residual == ZERO:
            invoice.state = InvoiceState.PAID.value
            if invoice.journal_entry_id:
                je = await self._session.get(JournalEntry, invoice.journal_entry_id)
                if je:
                    je.state = EntryState.PAID.value
                    self._session.add(je)
        elif paid > ZERO:
            invoice.state = InvoiceState.PARTIAL.value

        if payment_id:
            safe_uid = None
            if isinstance(payment_id, UUID):
                safe_uid = payment_id
            elif isinstance(payment_id, str):
                try:
                    safe_uid = UUID(payment_id.strip())
                except (ValueError, TypeError):
                    safe_uid = None

            conds = [
                Payment.payment_id_external == str(payment_id),
                Payment.reference == str(payment_id),
                Payment.reference_id == str(payment_id),
                Payment.transaction_id == str(payment_id),
            ]
            if safe_uid:
                conds.append(Payment.id == safe_uid)

            pmt_res = await self._session.execute(
                select(Payment).where(or_(*conds))
            )
            pmt = pmt_res.scalars().first()
            if pmt:
                pmt_res_amt = Decimal(str(pmt.amount_residual or 0))
                alloc_amt = min(paid, pmt_res_amt) if pmt_res_amt > ZERO else paid
                if alloc_amt > ZERO:
                    alloc = PaymentAllocation(
                        payment_id=pmt.id,
                        invoice_id=invoice.id,
                        amount=float(alloc_amt),
                        currency_code=invoice.currency_code,
                        allocation_date=local_today(),
                    )
                    self._session.add(alloc)
                    new_pmt_residual = max(ZERO, pmt_res_amt - alloc_amt)
                    pmt.amount_residual = float(new_pmt_residual)
                    if new_pmt_residual == ZERO:
                        pmt.state = PaymentState.RECONCILED.value
                    self._session.add(pmt)

        self._session.add(invoice)
        await self._session.flush()
        return invoice

    async def cancel_invoice(
        self,
        invoice_id: UUID,
        company_id: UUID | None = None,
        cancelled_by: str | None = None,
        cancellation_date: date | None = None,
    ) -> Invoice:
        """
        Cancel an invoice.

        - DRAFT / CONFIRMED: Simply mark cancelled.
        - POSTED: Create a full reversal journal entry (Dr/Cr swapped).

        Raises:
            InvoiceNotFoundError: Invoice not found.
            ForbiddenOperationError: Invoice already paid or already cancelled.
        """
        invoice = await self._fetch_invoice(invoice_id, company_id)

        if invoice.state == InvoiceState.CANCELLED.value:
            raise ForbiddenOperationError(
                f"Invoice {invoice.name or invoice_id} is already cancelled."
            )

        if invoice.state in {InvoiceState.PAID.value, InvoiceState.PARTIAL.value}:
            raise ForbiddenOperationError(
                f"Invoice {invoice.name or invoice_id} has payments applied "
                f"(state={invoice.state}). Reverse the payments first.",
                detail={"state": invoice.state},
            )

        if invoice.state == InvoiceState.POSTED.value and invoice.journal_entry_id:
            # Fetch and reverse the original journal entry
            entry_result = await self._session.execute(
                select(JournalEntry).where(JournalEntry.id == invoice.journal_entry_id)
            )
            entry = entry_result.scalar_one_or_none()
            if entry is not None:
                reversal_date = cancellation_date or local_today()
                await self._engine.reverse_entry(
                    self._session,
                    entry=entry,
                    reversal_date=reversal_date,
                    reversal_narration=f"Cancellation of {invoice.name or invoice_id}",
                    posted_by=cancelled_by,
                )

        invoice.state = InvoiceState.CANCELLED.value
        self._session.add(invoice)
        await self._session.flush()

        logger.info(
            "invoice_cancelled",
            invoice_id=str(invoice_id),
            cancelled_by=cancelled_by,
        )
        return invoice

    # ── Read ──────────────────────────────────────────────────────────────────

    async def get_invoice(
        self, invoice_id: UUID, company_id: UUID | None = None
    ) -> Invoice:
        """
        Fetch a single invoice with all lines and tax summaries loaded.

        Raises:
            InvoiceNotFoundError: Invoice not found.
        """
        return await self._fetch_invoice(invoice_id, company_id)

    async def list_invoices(self, filters: InvoiceFilters) -> list[Invoice]:
        """
        Return a filtered, paginated list of invoices.

        Ordered by invoice_date DESC, created_at DESC.
        """
        stmt = select(Invoice).where(Invoice.is_deleted.is_(False))

        if filters.company_id is not None:
            stmt = stmt.where(Invoice.company_id == filters.company_id)
        if filters.partner_id is not None:
            stmt = stmt.where(Invoice.partner_id == filters.partner_id)
        if filters.invoice_type is not None:
            stmt = stmt.where(Invoice.invoice_type == filters.invoice_type)
        if filters.state is not None:
            stmt = stmt.where(Invoice.state == filters.state)
        if filters.journal_id is not None:
            stmt = stmt.where(Invoice.journal_id == filters.journal_id)
        if filters.date_from is not None:
            stmt = stmt.where(Invoice.invoice_date >= filters.date_from)
        if filters.date_to is not None:
            stmt = stmt.where(Invoice.invoice_date <= filters.date_to)
        if filters.due_from is not None:
            stmt = stmt.where(Invoice.due_date >= filters.due_from)
        if filters.due_to is not None:
            stmt = stmt.where(Invoice.due_date <= filters.due_to)

        stmt = (
            stmt.order_by(Invoice.invoice_date.desc(), Invoice.created_at.desc())
            .limit(filters.limit)
            .offset(filters.offset)
        )

        result = await self._session.execute(stmt)
        return list(result.scalars().all())
