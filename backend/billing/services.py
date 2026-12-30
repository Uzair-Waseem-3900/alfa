from datetime import timedelta
from decimal import Decimal
from django.db import IntegrityError, transaction
from django.db.models import F, Sum
from django.utils import timezone

DEFAULT_DUE_DATE_DAYS = 7

from handover.services import get_default_person_id, hand_over_invoices
from rates.selectors import get_price_at_date

from .models import (
    Customer, FIFOLedger, Invoice, InvoiceItem, InvoiceItemShelfAllocation,
    InvoiceReturnItemShelfAllocation, InvoiceSettlement, Payment, RecoveryRecord,
    RecoveryState, Return, ReturnItem,
)
from .selectors import (
    get_available_purchase_batches,
    get_customer_by_id,
    get_customer_outstanding,
    get_invoice_by_id,
    get_invoice_item_by_id,
    get_payment_by_id,
    get_return_by_id,
    get_return_item_by_id,
)
from .utils import calculate_return_line_total, invoice_discount_factor

# Note prefix on the system-generated negative credit-note Payment that
# accept_return creates (no dedicated field links it to its Return). Used by
# accept_return and backfill_return_valuation so they can never drift apart.
RETURN_CREDIT_NOTE_PREFIX = "Auto credit note for Return "

# Single source of truth for identifying the system-generated advance
# Payment row (no dedicated is_advance field — see purchases.services'
# identical SupplierPayment convention). Every create/filter site below
# must use this constant so they can never drift out of sync.
ADVANCE_PAYMENT_NOTE = "Advance payment on draft invoice creation."

# Note prefix on the system-generated negative Payment that settle_invoice
# creates. DISPLAY hint only (PaymentReadSerializer.is_settlement) — the real
# authority is the InvoiceSettlement OneToOne row, never this text.
SETTLEMENT_NOTE_PREFIX = "Settlement write-off for "


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _soft_delete(instance, user) -> None:
    """DRY soft delete - reused across all models in this app."""
    instance.is_deleted = True
    instance.deleted_at = timezone.now()
    instance.deleted_by = user
    instance.save(update_fields=["is_deleted", "deleted_at", "deleted_by"])


def _sync_invoice_payment_summary(invoice) -> None:
    """
    Recomputes and saves all payment tracking fields on an Invoice.
    Called after every Payment create/delete, confirmation, and return acceptance.

    Business logic:
        - On confirmation: full grand_total is credited to customer
          (credit_outstanding = grand_total, meaning customer owes this on credit)
        - Each payment (cash/jazzcash/easypaisa/bank) reduces credit_outstanding
          and increases cash_received by the payment amount
        - Return credit notes (negative payments) reduce credit_outstanding further
          (customer owes less because stock came back)
        - remaining_amount = credit_outstanding (they are always equal)
        - payment_status:
            paid    -> credit_outstanding <= 0
            partial -> 0 < credit_outstanding < grand_total
            unpaid  -> credit_outstanding == grand_total (no payments at all)
    """
    from decimal import Decimal
    from django.db.models import Q, Sum
    from .models import Payment

    old_credit_outstanding = invoice.credit_outstanding

    # One conditional aggregate instead of loading every payment row into
    # Python and looping twice — same numbers, one query.
    agg = Payment.objects.filter(invoice=invoice, is_deleted=False).aggregate(
        cash=Sum("amount", filter=Q(amount__gt=0)),
        credits=Sum("amount", filter=Q(amount__lt=0)),
    )
    # Actual cash/digital payments received (positive amounts)
    cash_received = agg["cash"] or Decimal("0")
    # Return credit notes (negative amounts) — reduce what customer owes
    return_credits = abs(agg["credits"] or Decimal("0"))

    # credit_outstanding = how much customer still owes on credit
    # Starts at grand_total, reduced by payments received and return credits
    credit_outstanding = max(
        Decimal("0"),
        invoice.grand_total - cash_received - return_credits,
    )

    # remaining_amount always mirrors credit_outstanding
    remaining_amount = credit_outstanding

    # total_paid = actual money received (excludes credit_outstanding)
    total_paid = cash_received

    if remaining_amount <= 0:
        payment_status = invoice.PaymentStatus.PAID
    elif cash_received > 0 or return_credits > 0:
        payment_status = invoice.PaymentStatus.PARTIAL
    else:
        payment_status = invoice.PaymentStatus.UNPAID

    invoice.cash_received      = cash_received
    invoice.credit_outstanding = credit_outstanding
    invoice.total_paid         = total_paid
    invoice.remaining_amount   = remaining_amount
    invoice.payment_status     = payment_status
    invoice.save(update_fields=[
        "cash_received", "credit_outstanding", "total_paid",
        "remaining_amount", "payment_status",
    ])

    _adjust_sales_man_outstanding_for_customer(
        invoice.customer, credit_outstanding - old_credit_outstanding,
    )


# Reference generation is counter-based (purchases.DocumentCounter): O(1),
# race-safe, immune to the text-sort rollover at 10000, and seeded from the
# numeric max of ALL existing rows including soft-deleted ones — the old
# generators here queried through the soft-delete manager, so soft-deleting
# the highest-numbered payment/return made the next create collide with the
# deleted row's unique reference (500).

def _generate_bill_number() -> str:
    """Sequential bill number: BILL-2026-0001."""
    from purchases.services import next_reference
    return next_reference(counter_key="BILL", prefix_label="BILL", model=Invoice, field="bill_number")


def _generate_payment_reference() -> str:
    """Sequential billing payment reference: PAY-2026-0001."""
    from purchases.services import next_reference
    return next_reference(counter_key="PAY", prefix_label="PAY", model=Payment, field="reference_number")


def _generate_return_reference() -> str:
    """
    Sequential billing return reference: RTN-2026-0001.
    Counter key BILL-RTN keeps this sequence independent from purchase
    returns, which share the RTN- display prefix (uniqueness is per-table).
    """
    from purchases.services import next_reference
    return next_reference(counter_key="BILL-RTN", prefix_label="RTN", model=Return, field="reference_number")


def _get_current_selling_price(product) -> Decimal:
    """
    Fetches the current selling price from the rate list.
    Raises ValidationError if no rate is set for this product.
    """
    from rest_framework.exceptions import ValidationError
    try:
        rate = product.rate  # OneToOne reverse from rates.ProductRate
        if not rate:
            raise ValidationError(
                {product.name: f"No selling price set for '{product.name}'. Please set a rate first."}
            )
        return rate.selling_price
    except Exception:
        raise ValidationError(
            {"product": f"No selling price set for '{product.name}'. Please set a rate first."}
        )


def _validate_stock(
    product, requested_qty: int, exclude_invoice_id: int = None, check_draft_reservations: bool = False,
) -> None:
    """
    Validates that enough stock is available in inventory.
    Raises ValidationError with a clear message if stock is insufficient.

    check_draft_reservations=True (create_invoice/update_invoice_items only
    — never confirm_invoice) additionally subtracts what OTHER draft
    invoices have already committed for this product (2026-09) — a draft
    never touches real stock/batch remaining_quantity, so without this two
    drafts could otherwise jointly promise more stock than physically
    exists with neither one's creator ever seeing a warning.
    exclude_invoice_id excludes the invoice currently being edited from
    that "other drafts" sum, so editing a draft never falsely counts
    against its own existing reservation. confirm_invoice deliberately
    never passes this — the moment stock is actually consumed, only real
    physical availability matters; if two drafts both claimed the same
    units, whichever confirms first correctly wins, exactly like today.
    """
    from rest_framework.exceptions import ValidationError
    from django.db.models import Sum

    # Single aggregate instead of loading every batch row to sum in Python.
    # Deliberately unlocked — this also runs on draft create/edit, which
    # must never take stock locks. The locked walk in _run_fifo has its own
    # ran-out guard for the confirm race.
    available = (
        get_available_purchase_batches(product.id)
        .aggregate(total=Sum("remaining_quantity"))["total"] or 0
    )

    reserved = 0
    if check_draft_reservations:
        from .selectors import get_reserved_quantity_for_product
        reserved = get_reserved_quantity_for_product(
            product_id=product.id, exclude_invoice_id=exclude_invoice_id,
        )
    net_available = available - reserved

    if net_available < requested_qty:
        if reserved:
            raise ValidationError({
                "quantity": (
                    f"Insufficient stock for '{product.name}'. "
                    f"Requested: {requested_qty}, Available: {net_available} "
                    f"(physical stock: {available}, {reserved} already reserved by other draft invoices)."
                )
            })
        raise ValidationError({
            "quantity": (
                f"Insufficient stock for '{product.name}'. "
                f"Requested: {requested_qty}, Available: {available}."
            )
        })


def _run_fifo(*, invoice_item: InvoiceItem, quantity: int, user) -> Decimal:
    """
    Consumes stock from purchase batches in FIFO order for a given product.
    Creates FIFOLedger entries for each batch consumed.
    Returns the blended COGS per unit for storage on the invoice item.

    This is the heart of FIFO. It:
    1. Iterates purchase batches oldest-first
    2. Consumes as many units as possible from each batch
    3. Records each consumption in FIFOLedger
    4. Decrements remaining_quantity on the purchase batch
    5. Returns blended cost = total_cost / total_qty
    """
    product = invoice_item.product
    remaining_to_consume = quantity
    total_cost = Decimal("0")
    # for_update: this decrements remaining_quantity — batch rows are locked
    # so a concurrent confirm/loss can't consume the same units. Runs inside
    # confirm_invoice's transaction; locks acquired in FIFO order.
    batches = get_available_purchase_batches(product.id, for_update=True)

    for batch in batches:
        if remaining_to_consume <= 0:
            break

        consume = min(batch.remaining_quantity, remaining_to_consume)
        # Use tax-inclusive unit cost: total_price / quantity
        # This is the real cost we paid (includes GST added, WHT deducted)
        tax_inclusive_unit_cost = (
            batch.total_price / batch.quantity
            if batch.quantity > 0 else batch.unit_price
        )
        cost_for_layer = consume * tax_inclusive_unit_cost

        FIFOLedger.objects.create(
            invoice_item=invoice_item,
            purchase=batch,
            quantity=consume,
            unit_cost=tax_inclusive_unit_cost,
        )

        batch.remaining_quantity -= consume
        batch.save(update_fields=["remaining_quantity"])

        total_cost += cost_for_layer
        remaining_to_consume -= consume

    if remaining_to_consume > 0:
        # This should never happen if _validate_stock ran first
        from rest_framework.exceptions import ValidationError
        raise ValidationError({
            "stock": f"Stock ran out mid-confirmation for '{product.name}'. Please refresh and try again."
        })

    blended_cogs_per_unit = total_cost / Decimal(str(quantity))
    return blended_cogs_per_unit


def _reverse_fifo(*, invoice_item: InvoiceItem, return_quantity: int) -> None:
    """
    Reverses FIFO consumption for a return — restores remaining_quantity
    on purchase batches in reverse FIFO order (LIFO reversal = FIFO restore).
    Creates negative FIFOLedger entries for audit completeness.
    Also increments the inventory directly.
    """
    product = invoice_item.product
    remaining_to_restore = return_quantity

    # Reverse in newest-first order so the most recently consumed batch
    # is restored first (correct FIFO reversal).
    # select_related("purchase"): each layer's batch was previously lazy-
    # loaded one query at a time. select_for_update: the joined batch rows'
    # remaining_quantity is read-then-written, so they must be locked
    # against concurrent FIFO consumers. Inside accept_return's transaction.
    layers = FIFOLedger.objects.select_related("purchase").select_for_update().filter(
        invoice_item=invoice_item,
        quantity__gt=0,          # only original consumption entries
    ).order_by("-created_at")

    for layer in layers:
        if remaining_to_restore <= 0:
            break

        # A layer's original `quantity` is only the ceiling for its FIRST
        # restore. A prior return event on this same invoice_item may have
        # already restored part of this exact layer (reversal_entries) —
        # net that off so a second/later return doesn't re-credit the same
        # units to this batch again (which would silently over-credit this
        # batch and under-credit an older one, drifting inventory value).
        already_reversed = layer.reversal_entries.aggregate(
            total=Sum("quantity"))["total"] or 0  # reversal quantities are negative
        available = layer.quantity + already_reversed
        if available <= 0:
            continue

        restore = min(available, remaining_to_restore)

        # Restore remaining_quantity on the purchase batch
        layer.purchase.remaining_quantity += restore
        layer.purchase.save(update_fields=["remaining_quantity"])

        # Append a negative ledger entry for audit trail, tied back to the
        # exact original layer it reversed.
        FIFOLedger.objects.create(
            invoice_item=invoice_item,
            purchase=layer.purchase,
            quantity=-restore,
            unit_cost=layer.unit_cost,
            reverses=layer,
        )

        remaining_to_restore -= restore

    # Increment inventory — through the shared writer so the inventory
    # stats counters stay in sync (user=None: this path never recorded
    # last_updated_by, and the writer preserves that).
    from purchases.services import sync_inventory
    sync_inventory(product=product, quantity_delta=return_quantity, user=None)


def _recalculate_invoice_totals(invoice: Invoice) -> None:
    """
    Recomputes and saves all invoice-level totals from line items.
    Called after confirmation and after returns.
    Uses calculate_invoice_totals() from utils - single source of truth.
    """
    from .utils import calculate_invoice_totals

    line_data = [
        {
            "line_gross"      : item.line_gross,
            "line_gst_amount" : item.line_gst_amount,
            "line_wht_amount" : item.line_wht_amount,
            "line_total"      : item.line_total,
            "line_cogs"       : item.line_cogs,
        }
        for item in invoice.items.all()
    ]
    totals = calculate_invoice_totals(line_data, invoice_discount=invoice.invoice_discount_amount)

    invoice.subtotal     = totals["subtotal"]
    invoice.gst_total    = totals["gst_total"]
    invoice.wht_total    = totals["wht_total"]
    invoice.grand_total  = totals["grand_total"]
    invoice.total_cogs   = totals["total_cogs"]
    invoice.gross_profit = totals["gross_profit"]
    invoice.save(update_fields=[
        "subtotal", "gst_total", "wht_total", "grand_total",
        "total_cogs", "gross_profit", "invoice_discount_amount",
    ])


def _raise_invoice_discount_too_high(*, amount: Decimal, gross_profit: Decimal, user) -> None:
    from rest_framework.exceptions import ValidationError
    if not user.is_staff:
        # The allowed maximum IS the gross profit — never tell a normal user.
        raise ValidationError({
            "invoice_discount_value": f"Invoice discount Rs {amount:,.2f} is too high for this invoice. Reduce it.",
        })
    max_allowed = max(gross_profit, Decimal("0"))
    raise ValidationError({
        "invoice_discount_value": (
            f"Invoice discount Rs {amount:,.2f} exceeds this invoice's gross profit "
            f"Rs {max_allowed:,.2f}. Reduce it to at most Rs {max_allowed:,.2f}."
        )
    })


def _validate_invoice_discount_for_draft(*, validated_items, discount_type: str, discount_value: Decimal, user) -> None:
    """
    Draft-time check that the whole-invoice discount does not exceed the
    invoice's gross profit (tax-inclusive line totals after item-level
    discounts, minus the FIFO-peeked cost). Skipped entirely when there is no
    discount, so the common path costs nothing. One batches query for the
    whole invoice (no per-line queries); mirrors _build_draft_preview's peek.
    confirm_invoice re-checks with the real FIFO cost — this is the early
    warning so the user sees the error while editing.
    """
    from .utils import calculate_invoice_totals, calculate_line_item, resolve_invoice_discount
    from purchases.models import PurchaseItem

    if not discount_value or discount_value <= 0:
        return

    batches_by_product = {}
    for batch in (
        PurchaseItem.objects
        .filter(
            product_id__in=[p.id for p, *_ in validated_items],
            is_deleted=False, remaining_quantity__gt=0,
        )
        .order_by("created_at")
    ):
        batches_by_product.setdefault(batch.product_id, []).append(batch)

    line_calcs = []
    for product, quantity, discount, gst, wht in validated_items:
        calc = calculate_line_item(
            quantity=quantity, selling_price=_get_current_selling_price(product),
            discount=discount, gst=gst, wht=wht,
        )
        remaining, cost = quantity, Decimal("0")
        for batch in batches_by_product.get(product.id, []):
            if remaining <= 0:
                break
            consume = min(batch.remaining_quantity, remaining)
            cost += consume * (
                batch.total_price / batch.quantity if batch.quantity > 0 else batch.unit_price
            )
            remaining -= consume
        line_calcs.append({**calc, "line_cogs": cost})

    totals = calculate_invoice_totals(line_calcs)
    amount = resolve_invoice_discount(
        discount_type=discount_type, discount_value=discount_value,
        pre_discount_total=totals["grand_total"],
    )
    if amount > totals["gross_profit"]:
        _raise_invoice_discount_too_high(amount=amount, gross_profit=totals["gross_profit"], user=user)


# ---------------------------------------------------------------------------
# Customer services
# ---------------------------------------------------------------------------

def _compose_customer_code(*, link_name, code_suffix: str) -> str:
    from django.conf import settings
    return f"{settings.CUSTOMER_PREFIX}-{link_name.name}-{code_suffix}".upper()


def _adjust_sales_man_outstanding_for_customer(customer, delta) -> None:
    """
    Nudges the assigned sales man's O(1) total_outstanding counter by delta
    (positive or negative). No-op when the customer has no sales_man.
    Called from every path that changes an Invoice's credit_outstanding
    (confirm, payment create/delete, return acceptance, opening balance) —
    see sales_man/services.py's _adjust_sales_man_stats docstring.

    Locks the Customer row (select_for_update) before re-checking
    sales_man_id — this serializes against update_customer's/
    delete_customer's own select_for_update on the same row when they
    "transfer" a customer's whole outstanding balance between sales men
    (they read a live Sum() as an absolute snapshot rather than a delta, so
    without a shared lock a concurrent payment landing here mid-transfer
    would apply its delta to the pre-transfer sales man, and the transfer
    would then move the STALE snapshot amount — permanently drifting both
    sales men's totals by the concurrent delta).
    """
    if not delta:
        return
    locked_sales_man_id = (
        Customer.objects.select_for_update()
        .values_list("sales_man_id", flat=True)
        .get(pk=customer.pk)
    )
    if not locked_sales_man_id:
        return
    from sales_man.services import _adjust_sales_man_stats
    _adjust_sales_man_stats(sales_man_id=locked_sales_man_id, outstanding_delta=delta)


@transaction.atomic
def create_customer(
    *, name: str, code: str = None, sales_man_link_name_id: int = None,
    code_suffix: str = None, address: str, mobile: str = "", user,
) -> Customer:
    """
    Two ways to supply the code:
      - sales_man_link_name_id + code_suffix (the CustomerWriteSerializer/UI
        path — always required there): code is composed as
        PREFIX-LINKNAME-suffix and the customer is assigned to that link
        name's sales man.
      - code alone (legacy/internal path — used by callers that predate the
        sales_man app and have no sales-man concept, e.g. other apps' test
        fixtures, data-entry bootstrap): stored as-is, no sales_man
        assignment. Kept for backward compatibility rather than forcing
        every unrelated caller to set up a sales man link name.
    """
    from rest_framework.exceptions import ValidationError

    link_name = None
    if sales_man_link_name_id:
        from sales_man.selectors import get_link_name_by_id
        link_name = get_link_name_by_id(sales_man_link_name_id)
        if not code_suffix:
            raise ValidationError({"code_suffix": "This field is required."})
        code = _compose_customer_code(link_name=link_name, code_suffix=code_suffix)
    elif not code:
        raise ValidationError({"code": "Either code_suffix (with sales_man_link_name_id) or code is required."})

    duplicate_error = ValidationError({"code": "A customer with this code already exists."})
    if Customer.objects.filter(code__iexact=code, is_deleted=False).exists():
        raise duplicate_error
    try:
        with transaction.atomic():
            customer = Customer.objects.create(
                name=name, code=code.upper(), code_suffix=code_suffix or "", address=address,
                mobile=mobile,
                sales_man_link_name=link_name, sales_man=link_name.sales_man if link_name else None,
                created_by=user, updated_by=user,
            )
    except IntegrityError:
        raise duplicate_error

    if link_name:
        from sales_man.services import _adjust_sales_man_stats
        _adjust_sales_man_stats(sales_man_id=link_name.sales_man_id, customer_delta=1)

    from credit_score.services import initialize_credit_score
    initialize_credit_score(customer, user)

    # Auto-create empty ledger for this customer
    from ledger.services import create_ledger_for_customer
    create_ledger_for_customer(customer=customer)

    return customer


@transaction.atomic
def update_customer(
    *, pk: int, name: str = None, code: str = None, sales_man_link_name_id: int = None,
    code_suffix: str = None, address: str = None, mobile: str = None, user,
) -> Customer:
    """
    Three ways to change the code (mutually exclusive per call):
      - sales_man_link_name_id: reassigns the link name (and transitively
        the sales man, since a link name's owner never changes) — `code` is
        regenerated as PREFIX-newLink-suffix, and both the old and new sales
        man's total_customers/total_outstanding are adjusted in the same
        transaction.
      - code_suffix alone (no link change): rewrites just the suffix
        segment of `code`, keeping the current link name.
      - code: legacy/internal direct override of the whole code string, no
        sales_man involvement at all — kept for callers that predate the
        sales_man app (see create_customer's docstring for the same
        rationale). Ignored if sales_man_link_name_id or code_suffix is
        also passed.
    """
    from rest_framework.exceptions import ValidationError
    from sales_man.selectors import get_link_name_by_id
    from sales_man.services import _adjust_sales_man_stats

    customer = get_customer_by_id(pk)
    new_link_name = None
    if sales_man_link_name_id and sales_man_link_name_id != customer.sales_man_link_name_id:
        new_link_name = get_link_name_by_id(sales_man_link_name_id)

    new_suffix = code_suffix if code_suffix is not None else customer.code_suffix
    effective_link_name = new_link_name or customer.sales_man_link_name

    if new_link_name or code_suffix is not None:
        if not effective_link_name:
            raise ValidationError({"sales_man_link_name": "This customer has no sales man link name assigned yet."})
        new_code = _compose_customer_code(link_name=effective_link_name, code_suffix=new_suffix)
        qs = Customer.objects.filter(code__iexact=new_code, is_deleted=False).exclude(pk=pk)
        if qs.exists():
            raise ValidationError({"code": "A customer with this code already exists."})
        customer.code = new_code
        customer.code_suffix = new_suffix
    elif code:
        qs = Customer.objects.filter(code__iexact=code, is_deleted=False).exclude(pk=pk)
        if qs.exists():
            raise ValidationError({"code": "A customer with this code already exists."})
        customer.code = code.upper()

    if new_link_name:
        # Locks this Customer row for the rest of the transaction — see
        # _adjust_sales_man_outstanding_for_customer's docstring: this is
        # the other half of the race it guards against. Held until this
        # function's own @transaction.atomic commits.
        Customer.objects.select_for_update().get(pk=pk)
        old_sales_man_id = customer.sales_man_id
        # Outstanding follows the customer to the new sales man.
        outstanding = get_customer_outstanding(pk)["total_credit_outstanding"]
        if old_sales_man_id:
            _adjust_sales_man_stats(
                sales_man_id=old_sales_man_id, customer_delta=-1, outstanding_delta=-outstanding,
            )
        _adjust_sales_man_stats(
            sales_man_id=new_link_name.sales_man_id, customer_delta=1, outstanding_delta=outstanding,
        )
        customer.sales_man_link_name = new_link_name
        customer.sales_man = new_link_name.sales_man

    if name is not None:
        customer.name = name
    if address is not None:
        customer.address = address
    if mobile is not None:
        customer.mobile = mobile
    customer.updated_by = user
    try:
        with transaction.atomic():
            customer.save(update_fields=[
                "name", "code", "code_suffix", "address", "mobile",
                "sales_man_link_name", "sales_man", "updated_by", "updated_at",
            ])
    except IntegrityError:
        raise ValidationError({"code": "A customer with this code already exists."})

    # Keep the ledger's name/code snapshot in sync with the live customer —
    # mirrors purchases.services.update_supplier's fix (same bug, found
    # 2026-08-31, on the supplier side first).
    from ledger.services import sync_customer_ledger_snapshot
    sync_customer_ledger_snapshot(customer=customer)

    return customer


@transaction.atomic
def delete_customer(*, pk: int, user) -> None:
    customer = get_customer_by_id(pk)
    if customer.sales_man_id:
        # See _adjust_sales_man_outstanding_for_customer's docstring — locks
        # this row against a concurrent payment/return deciding its own
        # delta for the same customer mid-delete.
        Customer.objects.select_for_update().get(pk=pk)
        outstanding = get_customer_outstanding(pk)["total_credit_outstanding"]
        from sales_man.services import _adjust_sales_man_stats
        _adjust_sales_man_stats(
            sales_man_id=customer.sales_man_id, customer_delta=-1, outstanding_delta=-outstanding,
        )
    _soft_delete(customer, user)


# ---------------------------------------------------------------------------
# Invoice (Draft) services
# ---------------------------------------------------------------------------

@transaction.atomic
def create_invoice(
    *, customer_id: int, items: list[dict],
    payment_type: str = "after_delivery", advance_amount: Decimal = Decimal("0"),
    method_allocations: list = None, payment_due_date=None,
    invoice_discount_type: str = "flat", invoice_discount_value: Decimal = Decimal("0"),
    holder_id: int = None, user,
) -> Invoice:
    """
    Creates a DRAFT invoice with line items.

    The draft starts with the default person; a different holder_id is applied
    as a normal hand-over, so it appears in the invoice's handover history.
    items = [{"product_id": 1, "quantity": 5}, ...]

    Stock validation runs here so user sees errors immediately,
    but stock is NOT deducted yet (that happens on confirmation).
    Rate list validation also runs here.

    If payment_type=advance and advance_amount > 0:
        - advance_amount immediately added to cash_in_hand
        - A Payment record is auto-created for the advance
        - method_allocations (required in this case) — [(PaymentMethod,
          Decimal), ...] — records which real accounts the advance landed
          in via payment_methods.services.record_allocations

    payment_due_date defaults to today + DEFAULT_DUE_DATE_DAYS when omitted,
    and is carried through unchanged at confirmation.
    """
    from purchases.selectors import get_product_by_id
    from rest_framework.exceptions import ValidationError

    get_customer_by_id(customer_id)  # validate customer exists

    if not items:
        raise ValidationError({"items": "At least one item is required."})

    if payment_type == "after_delivery":
        advance_amount = Decimal("0")
    if advance_amount < 0:
        raise ValidationError({"advance_amount": "Advance amount cannot be negative."})
    if payment_type == "advance" and advance_amount > 0 and not method_allocations:
        raise ValidationError({"method_allocations": "At least one method must be selected for the advance payment."})

    if payment_due_date is None:
        payment_due_date = timezone.localtime(timezone.now()).date() + timedelta(days=DEFAULT_DUE_DATE_DAYS)

    # Validate all products + stock before creating anything
    validated_items = []
    seen_products = set()
    for item in items:
        product = get_product_by_id(item["product_id"])
        if product.id in seen_products:
            raise ValidationError({"items": f"Duplicate product '{product.name}' in items."})
        seen_products.add(product.id)
        _get_current_selling_price(product)      # raises if no rate
        _validate_stock(product, item["quantity"], check_draft_reservations=True)
        validated_items.append((
            product,
            item["quantity"],
            item.get("discount", Decimal("0")),
            item.get("gst",      Decimal("0")),
            item.get("wht",      Decimal("0")),
        ))

    _validate_invoice_discount_for_draft(
        validated_items=validated_items,
        discount_type=invoice_discount_type, discount_value=invoice_discount_value, user=user,
    )

    invoice = Invoice.objects.create(
        bill_number=_generate_bill_number(),
        customer_id=customer_id,
        holder_id=get_default_person_id(),
        status=Invoice.Status.DRAFT,
        payment_type=payment_type,
        advance_amount=advance_amount,
        payment_due_date=payment_due_date,
        invoice_discount_type=invoice_discount_type,
        invoice_discount_value=invoice_discount_value,
        created_by=user,
        updated_by=user,
    )

    # If advance payment: add to cash_in_hand and record in payment history
    if payment_type == "advance" and advance_amount > 0:
        from payment_methods.services import derive_legacy_method_label, record_allocations

        adv_payment = Payment.objects.create(
            invoice=invoice,
            reference_number=_generate_payment_reference(),
            amount=advance_amount,
            method=derive_legacy_method_label(method_allocations),
            payment_date=timezone.localtime(timezone.now()).date(),
            note=ADVANCE_PAYMENT_NOTE,
            created_by=user,
            updated_by=user,
        )
        from cash_flow.services import record_cash_movement, sync_invoice_advance_payment_created
        sync_invoice_advance_payment_created(advance_amount=advance_amount, user=user)
        record_cash_movement(adv_payment)
        record_allocations(
            adv_payment, direction="inflow", splits=method_allocations,
            total_amount=advance_amount, date=adv_payment.payment_date, user=user,
        )

        # Ledger entry: advance credit (customer paid upfront, owes us less)
        from ledger.services import add_customer_advance_entry
        add_customer_advance_entry(
            customer=invoice.customer,
            payment=adv_payment,
            amount=advance_amount,
            date=adv_payment.payment_date,
            user=user,
        )

    for product, quantity, discount, gst, wht in validated_items:
        InvoiceItem.objects.create(
            invoice=invoice,
            product=product,
            quantity=quantity,
            discount=discount,
            gst=gst,
            wht=wht,
            # selling_price, effective_price, cogs filled at confirmation
        )

    if holder_id and holder_id != invoice.holder_id:
        hand_over_invoices(person_id=holder_id, invoice_ids=[invoice.pk], user=user)

    return invoice


@transaction.atomic
def update_invoice_items(
    *, invoice_id: int, items: list[dict],
    payment_type: str = None, advance_amount: Decimal = None,
    method_allocations: list = None, payment_due_date=None,
    invoice_discount_type: str = None, invoice_discount_value: Decimal = None, user,
) -> Invoice:
    """
    Replaces all line items on a DRAFT invoice.
    Only allowed while status=DRAFT.
    Customer is immutable after creation.
    payment_type, advance_amount, and payment_due_date can also be updated
    while in draft. advance_amount changes auto-adjust cash_in_hand.
    Editing the due date while still draft never touches the credit score —
    only a CONFIRMED invoice's due date affects a customer's score (see
    update_invoice_due_date for that path).
    """
    from purchases.selectors import get_product_by_id
    from rest_framework.exceptions import PermissionDenied, ValidationError

    invoice = get_invoice_by_id(invoice_id)

    if invoice.status != Invoice.Status.DRAFT:
        raise ValidationError({"status": "Only draft invoices can be edited."})

    # Removing or lowering a recorded advance deletes money already received,
    # which only admins may do. Adding or raising one is open to everyone.
    if not user.is_staff and invoice.payment_type == "advance" and invoice.advance_amount > 0:
        if (payment_type or invoice.payment_type) != "advance" or (
            advance_amount is not None and advance_amount < invoice.advance_amount
        ):
            raise PermissionDenied("Only admins or superusers can remove or reduce an advance payment.")

    if not items:
        raise ValidationError({"items": "At least one item is required."})

    validated_items = []
    seen_products = set()
    for item in items:
        product = get_product_by_id(item["product_id"])
        if product.id in seen_products:
            raise ValidationError({"items": f"Duplicate product '{product.name}' in items."})
        seen_products.add(product.id)
        _get_current_selling_price(product)
        _validate_stock(product, item["quantity"], exclude_invoice_id=invoice_id, check_draft_reservations=True)
        validated_items.append((
            product,
            item["quantity"],
            item.get("discount", Decimal("0")),
            item.get("gst",      Decimal("0")),
            item.get("wht",      Decimal("0")),
        ))

    # Omitted discount fields keep their current values. Validated against
    # the NEW items before anything is deleted/replaced.
    if invoice_discount_type is not None:
        invoice.invoice_discount_type = invoice_discount_type
    if invoice_discount_value is not None:
        invoice.invoice_discount_value = invoice_discount_value
    _validate_invoice_discount_for_draft(
        validated_items=validated_items,
        discount_type=invoice.invoice_discount_type, discount_value=invoice.invoice_discount_value, user=user,
    )

    # Replace all existing items
    invoice.items.all().delete()
    for product, quantity, discount, gst, wht in validated_items:
        InvoiceItem.objects.create(
            invoice=invoice,
            product=product,
            quantity=quantity,
            discount=discount,
            gst=gst,
            wht=wht,
        )

    # Handle payment_type change
    if payment_type is not None:
        old_payment_type = invoice.payment_type
        invoice.payment_type = payment_type
        # If switching from advance to after_delivery — refund advance
        if old_payment_type == "advance" and payment_type == "after_delivery":
            old_advance = invoice.advance_amount
            if old_advance > 0:
                _cancel_advance_payment(invoice=invoice, user=user)
                invoice.advance_amount = Decimal("0")

    # Handle advance_amount change
    if advance_amount is not None and invoice.payment_type == "advance":
        if advance_amount < 0:
            raise ValidationError({"advance_amount": "Advance amount cannot be negative."})
        old_advance = invoice.advance_amount
        if advance_amount != old_advance:
            if advance_amount > 0 and not method_allocations:
                raise ValidationError({"method_allocations": "At least one method must be selected for the advance payment."})
            _update_advance_payment(
                invoice=invoice, old_amount=old_advance, new_amount=advance_amount,
                method_allocations=method_allocations, user=user,
            )
            invoice.advance_amount = advance_amount

    if payment_due_date is not None:
        invoice.payment_due_date = payment_due_date

    invoice.updated_by = user
    invoice.save(update_fields=[
        "payment_type", "advance_amount", "payment_due_date",
        "invoice_discount_type", "invoice_discount_value", "updated_by", "updated_at",
    ])
    return invoice


@transaction.atomic
def set_invoice_item_shelf_allocations(*, invoice_item_id: int, allocations: list[dict], user) -> InvoiceItem:
    """
    Replaces all shelf consumption allocations for one draft invoice line —
    which shelf(s) this sale is physically fulfilled from. Only shelves
    currently holding stock of this product are valid; confirm_invoice
    re-validates availability at commit time. Duplicate shelf_id entries in
    the input are merged so a double submission doesn't hit the unique
    constraint.
    """
    from rest_framework.exceptions import ValidationError
    from purchases.services import _validate_shelf_ids_exist, validate_shelf_consumption

    invoice_item = get_invoice_item_by_id(invoice_item_id)
    if invoice_item.invoice.status != Invoice.Status.DRAFT:
        raise ValidationError({"status": "Shelf allocations can only be edited on a draft invoice."})

    shelves_by_id = _validate_shelf_ids_exist([a["shelf_id"] for a in allocations])
    merged = {}
    for a in allocations:
        merged[a["shelf_id"]] = merged.get(a["shelf_id"], 0) + a["quantity"]

    total_allocated = sum(merged.values())
    if total_allocated > invoice_item.quantity:
        raise ValidationError({
            "shelf_allocations": (
                f"Allocated quantity ({total_allocated}) exceeds the sale "
                f"quantity ({invoice_item.quantity})."
            )
        })

    validate_shelf_consumption(product=invoice_item.product, allocations=[
        {"shelf": shelves_by_id[shelf_id], "quantity": qty}
        for shelf_id, qty in merged.items() if qty > 0
    ])

    invoice_item.shelf_allocations.all().delete()
    InvoiceItemShelfAllocation.objects.bulk_create([
        InvoiceItemShelfAllocation(invoice_item=invoice_item, shelf_id=shelf_id, quantity=qty)
        for shelf_id, qty in merged.items() if qty > 0
    ])
    return invoice_item


@transaction.atomic
def set_return_item_shelf_allocations(*, return_item_id: int, allocations: list[dict], user) -> ReturnItem:
    """
    Replaces all shelf put-away allocations for one pending invoice return
    item — where the customer-returned quantity is physically placed. Any
    shelf is valid (put-away).
    """
    from rest_framework.exceptions import ValidationError
    from purchases.services import _validate_shelf_ids_exist

    return_item = get_return_item_by_id(return_item_id)
    if return_item.return_record.status != Return.Status.PENDING:
        raise ValidationError({"status": "Shelf allocations can only be edited on a pending return."})

    _validate_shelf_ids_exist([a["shelf_id"] for a in allocations])
    merged = {}
    for a in allocations:
        merged[a["shelf_id"]] = merged.get(a["shelf_id"], 0) + a["quantity"]

    total_allocated = sum(merged.values())
    if total_allocated > return_item.quantity:
        raise ValidationError({
            "shelf_allocations": (
                f"Allocated quantity ({total_allocated}) exceeds the return "
                f"quantity ({return_item.quantity})."
            )
        })

    return_item.shelf_allocations.all().delete()
    InvoiceReturnItemShelfAllocation.objects.bulk_create([
        InvoiceReturnItemShelfAllocation(return_item=return_item, shelf_id=shelf_id, quantity=qty)
        for shelf_id, qty in merged.items() if qty > 0
    ])
    return return_item


@transaction.atomic
def delete_invoice(*, invoice_id: int, user) -> None:
    """
    Only DRAFT invoices can be deleted. Refunds advance payment if applicable,
    so a draft holding an advance can only be deleted by an admin.
    """
    from rest_framework.exceptions import PermissionDenied, ValidationError
    invoice = get_invoice_by_id(invoice_id)
    if invoice.status != Invoice.Status.DRAFT:
        raise ValidationError({"status": "Only draft invoices can be deleted."})

    if not user.is_staff and invoice.payment_type == "advance" and invoice.advance_amount > 0:
        raise PermissionDenied("Only admins or superusers can delete a draft that has an advance payment.")

    # Refund advance if this was an advance invoice
    if invoice.payment_type == "advance" and invoice.advance_amount > 0:
        if not _cancel_advance_payment(invoice=invoice, user=user):
            from cash_flow.services import sync_invoice_advance_payment_deleted
            sync_invoice_advance_payment_deleted(advance_amount=invoice.advance_amount, user=user)

    _soft_delete(invoice, user)


@transaction.atomic
def update_invoice_due_date(*, invoice_id: int, new_due_date, user) -> Invoice:
    """
    Extends (or otherwise edits) a CONFIRMED invoice's due date. Draft due-date
    edits go through update_invoice_items instead, and never reach here.
    Allowed on CONFIRMED, PARTIAL (partially returned, may still carry a
    real balance), and RETURNED (harmless — no outstanding balance left to
    matter) — anything except DRAFT.

    Immediately re-runs the customer's credit score so an extension is
    reflected right away rather than waiting for the next catch-up sweep.
    """
    from rest_framework.exceptions import ValidationError

    invoice = get_invoice_by_id(invoice_id)
    if invoice.status == Invoice.Status.DRAFT:
        raise ValidationError({"status": "Draft invoices are edited via the normal invoice edit endpoint."})
    if not new_due_date:
        raise ValidationError({"payment_due_date": "A due date is required."})

    invoice.payment_due_date = new_due_date
    invoice.updated_by = user
    invoice.save(update_fields=["payment_due_date", "updated_by", "updated_at"])

    from credit_score.services import recalculate_credit_score
    recalculate_credit_score(
        customer_id=invoice.customer_id, user=user,
        trigger="due_date_extended", reference=invoice.bill_number,
    )

    return invoice


# ---------------------------------------------------------------------------
# Invoice — advance payment helpers (mirrors purchases.services pattern)
# ---------------------------------------------------------------------------

def _cancel_advance_payment(*, invoice, user) -> bool:
    """
    Cancels any existing advance Payment on this invoice and reverses cash.
    Also removes the linked customer ledger entry (mirrors the supplier-side
    _cancel_advance_payment in purchases.services — the ledger entry was
    previously left orphaned here, silently overstating the customer's
    receivable balance after a draft with an advance was deleted).
    Returns True if an advance payment was found and cancelled.
    """
    advance_payment = Payment.objects.filter(
        invoice=invoice,
        note__startswith=ADVANCE_PAYMENT_NOTE,
        amount__gt=0,
        is_deleted=False,
    ).first()
    if advance_payment:
        from cash_flow.services import reverse_cash_movement, sync_invoice_advance_payment_deleted
        sync_invoice_advance_payment_deleted(advance_amount=advance_payment.amount, user=user)

        from ledger.services import remove_customer_ledger_entry_for_payment
        remove_customer_ledger_entry_for_payment(payment=advance_payment)

        advance_payment.is_deleted = True
        advance_payment.deleted_by = user
        advance_payment.deleted_at = timezone.now()
        advance_payment.save(update_fields=["is_deleted", "deleted_by", "deleted_at"])
        reverse_cash_movement(advance_payment)

        from payment_methods.services import reverse_allocations
        reverse_allocations(advance_payment)
        return True
    return False


def _update_advance_payment(
    *, invoice, old_amount: Decimal, new_amount: Decimal, method_allocations: list, user,
) -> None:
    """
    Updates the advance Payment record and adjusts cash_in_hand. Also keeps
    the linked customer ledger entry's amount in sync (mirrors the
    supplier-side _update_advance_payment in purchases.services — this
    previously updated the real Payment/cash but left the ledger entry at
    its original amount, silently understating the customer's receivable
    balance after the advance was edited).

    method_allocations is the user's NEW split for new_amount — this is
    always a user-driven edit (called only from update_invoice_items), so
    the split is never assumed/reused from the old amount; the caller
    validates it's present whenever new_amount > 0 before calling in.
    """
    advance_payment = Payment.objects.filter(
        invoice=invoice,
        note__startswith=ADVANCE_PAYMENT_NOTE,
        amount__gt=0,
        is_deleted=False,
    ).first()

    from payment_methods.services import derive_legacy_method_label, record_allocations, refresh_allocations

    if advance_payment:
        advance_payment.amount = new_amount
        advance_payment.method = derive_legacy_method_label(method_allocations) if method_allocations else advance_payment.method
        advance_payment.save(update_fields=["amount", "method"])

        from cash_flow.services import refresh_cash_movement
        refresh_cash_movement(advance_payment)

        if method_allocations:
            refresh_allocations(
                advance_payment, direction="inflow", splits=method_allocations,
                total_amount=new_amount, date=advance_payment.payment_date, user=user,
            )

        from ledger.models import CustomerLedgerEntry
        from ledger.services import _get_year_month, _recalculate_customer_snapshots_from
        ledger_entry = CustomerLedgerEntry.objects.filter(payment=advance_payment).first()
        if ledger_entry:
            ledger_entry.credit = new_amount
            ledger_entry.save(update_fields=["credit"])
            from ledger.models import CustomerLedger
            ledger = CustomerLedger.objects.select_for_update().get(pk=ledger_entry.ledger_id)
            _recalculate_customer_snapshots_from(ledger, _get_year_month(ledger_entry.date))
    else:
        adv_payment = Payment.objects.create(
            invoice=invoice,
            reference_number=_generate_payment_reference(),
            amount=new_amount,
            method=derive_legacy_method_label(method_allocations),
            payment_date=timezone.localtime(timezone.now()).date(),
            note=ADVANCE_PAYMENT_NOTE,
            created_by=user,
            updated_by=user,
        )
        from ledger.services import add_customer_advance_entry
        add_customer_advance_entry(
            customer=invoice.customer,
            payment=adv_payment,
            amount=new_amount,
            date=timezone.localtime(timezone.now()).date(),
            user=user,
        )
        from cash_flow.services import record_cash_movement
        record_cash_movement(adv_payment)
        record_allocations(
            adv_payment, direction="inflow", splits=method_allocations,
            total_amount=new_amount, date=adv_payment.payment_date, user=user,
        )

    from cash_flow.services import sync_invoice_advance_payment_updated
    sync_invoice_advance_payment_updated(old_amount=old_amount, new_amount=new_amount, user=user)


# ---------------------------------------------------------------------------
# Confirm Invoice
# ---------------------------------------------------------------------------

@transaction.atomic
def confirm_invoice(*, invoice_id: int, user) -> Invoice:
    """
    Confirms a draft invoice:
    1. Validates stock one final time (race-condition safety)
    2. Snapshots selling price from rate list onto each item
    3. Runs FIFO to consume purchase batches and get blended COGS
    4. Stores line totals, COGS, profit on each item
    5. Deducts quantity from Inventory
    6. Recomputes invoice-level totals
    7. Sets status=CONFIRMED

    Any line not yet (fully) allocated to shelves is auto-allocated first —
    the result is exposed on `invoice.auto_allocated_shelves`.
    """
    from rest_framework.exceptions import ValidationError

    invoice = get_invoice_by_id(invoice_id)
    if invoice.status != Invoice.Status.DRAFT:
        raise ValidationError({"status": "Only draft invoices can be confirmed."})

    from purchases.services import (
        auto_fill_consumption_allocations, summarize_auto_allocations,
        validate_allocations_complete, validate_shelf_consumption,
    )

    # Sorted in Python (not .order_by) for two reasons: a deterministic
    # product order means two concurrent confirms lock products in the same
    # sequence (no deadlocks), and sorting the PREFETCHED objects keeps
    # _recalculate_invoice_totals below reading the same in-memory items
    # this loop mutates. The shelf-consumption validation below takes
    # select_for_update() locks, so it must use this SAME sorted order too
    # (previously validated in prefetch/insertion order, which could
    # deadlock against accept_return's/confirm_purchase_order's/this same
    # function's own sorted lock order under concurrent overlapping
    # confirms).
    sorted_items = sorted(invoice.items.all(), key=lambda i: i.product_id)

    # Every sale line must end up fully allocated to shelf(s) it's
    # physically fulfilled from, and each named shelf must currently hold
    # enough of that product — checked before anything else is touched.
    # Whatever the user hasn't allocated yet is auto-allocated first (gap
    # only — manual rows are never touched); if shelves can't cover it the
    # ValidationError rolls the whole confirm back.
    auto_allocated = []
    for item in sorted_items:
        added = auto_fill_consumption_allocations(
            product=item.product, required=item.quantity,
            existing=[{"shelf": a.shelf, "quantity": a.quantity} for a in item.shelf_allocations.all()],
        )
        if added:
            InvoiceItemShelfAllocation.objects.bulk_create([
                InvoiceItemShelfAllocation(invoice_item=item, shelf=a["shelf"], quantity=a["quantity"])
                for a in added
            ])
            # Drop the stale prefetch so every later read sees the new rows.
            getattr(item, "_prefetched_objects_cache", {}).pop("shelf_allocations", None)
            auto_allocated += summarize_auto_allocations(product=item.product, added=added)
        validate_allocations_complete(
            product_name=item.product.name,
            allocated=item.allocated_quantity,
            required=item.quantity,
        )
        validate_shelf_consumption(
            product=item.product,
            allocations=[{"shelf": a.shelf, "quantity": a.quantity} for a in item.shelf_allocations.all()],
        )

    for item in sorted_items:
        product = item.product

        # Final stock check inside transaction
        _validate_stock(product, item.quantity)

        # Snapshot selling price from rate list
        selling_price = _get_current_selling_price(product)

        # Run FIFO - consumes purchase batches, returns blended cogs/unit
        cogs_per_unit = _run_fifo(invoice_item=item, quantity=item.quantity, user=user)

        # Compute line financials using shared utils formula
        from .utils import calculate_line_item
        calc = calculate_line_item(
            quantity=item.quantity,
            selling_price=selling_price,
            discount=item.discount,
            gst=item.gst,
            wht=item.wht,
        )
        line_cogs   = cogs_per_unit * item.quantity
        line_profit = calc["line_total"] - line_cogs

        item.selling_price   = selling_price
        item.effective_price = calc["effective_price"]
        item.cogs_per_unit   = cogs_per_unit
        item.line_gross      = calc["line_gross"]
        item.line_gst_amount = calc["line_gst_amount"]
        item.line_wht_amount = calc["line_wht_amount"]
        item.line_total      = calc["line_total"]
        item.line_cogs       = line_cogs
        item.line_profit     = line_profit
        item.save(update_fields=[
            "selling_price", "effective_price", "cogs_per_unit",
            "line_gross", "line_gst_amount", "line_wht_amount",
            "line_total", "line_cogs", "line_profit",
        ])

        # Deduct from inventory (global) and the specific shelf(s) this sale
        # line is fulfilled from — through the shared writers so the
        # inventory stats counters and shelf ledger stay in sync.
        from purchases.services import apply_shelf_allocations, sync_inventory
        from purchases.models import ShelfStockMovement
        sync_inventory(product=product, quantity_delta=-item.quantity, user=user)
        apply_shelf_allocations(
            product=product,
            allocations=[{"shelf": a.shelf, "quantity": a.quantity} for a in item.shelf_allocations.all()],
            sign=-1, reason=ShelfStockMovement.Reason.SALE_CONSUMPTION,
            reference=invoice.bill_number, user=user,
        )

        # Stock Movement Report — bootstrap opening-balance invoices aren't
        # real sales, mirrors every other report's is_data_entry exclusion.
        if not invoice.is_data_entry:
            from purchases.services import _adjust_stock_movement
            _adjust_stock_movement(product_id=item.product_id, sold_delta=item.quantity)

    # Whole-invoice discount: resolve to rupees now (snapshot) and re-check
    # against the REAL gross profit (actual FIFO cost). Raising here rolls
    # back the whole atomic confirm, including the stock just consumed.
    from .utils import resolve_invoice_discount
    pre_discount_total = sum((i.line_total for i in sorted_items), Decimal("0"))
    confirmed_cogs     = sum((i.line_cogs for i in sorted_items), Decimal("0"))
    invoice.invoice_discount_amount = resolve_invoice_discount(
        discount_type=invoice.invoice_discount_type,
        discount_value=invoice.invoice_discount_value,
        pre_discount_total=pre_discount_total,
    )
    if invoice.invoice_discount_amount > pre_discount_total - confirmed_cogs:
        _raise_invoice_discount_too_high(
            amount=invoice.invoice_discount_amount, gross_profit=pre_discount_total - confirmed_cogs, user=user,
        )
    _recalculate_invoice_totals(invoice)  # also persists invoice_discount_amount

    invoice.status       = Invoice.Status.CONFIRMED
    invoice.confirmed_by = user
    invoice.confirmed_at = timezone.now()
    invoice.updated_by   = user
    invoice.save(update_fields=["status", "confirmed_by", "confirmed_at", "updated_by", "updated_at"])

    # Auto-credit the customer for whatever isn't already covered by an
    # advance payment. credit_outstanding starts at grand_total minus any
    # advance (advance was already collected at draft creation). Every
    # further payment received reduces this. remaining_amount mirrors it.
    invoice.refresh_from_db(fields=["grand_total", "advance_amount", "payment_type"])
    advance = invoice.advance_amount if invoice.payment_type == "advance" else Decimal("0")

    # Cap advance at grand_total (safety guard — advance was recorded
    # against the draft before line items/totals were locked in). The
    # underlying advance Payment row must be capped too, or a later call to
    # _sync_invoice_payment_summary would sum the uncapped Payment.amount
    # and silently raise cash_received/credit_outstanding back up.
    if advance > invoice.grand_total:
        uncapped_advance = advance
        advance = invoice.grand_total
        invoice.advance_amount = advance
        invoice.save(update_fields=["advance_amount"])

        advance_payment = Payment.objects.filter(
            invoice=invoice, note__startswith=ADVANCE_PAYMENT_NOTE,
            amount__gt=0, is_deleted=False,
        ).first()
        if advance_payment:
            advance_payment.amount = advance
            advance_payment.save(update_fields=["amount"])
            # The FULL uncapped advance went into cash_in_hand when the draft
            # was created (sync_invoice_advance_payment_created). Capping it
            # here used to update the invoice, the Payment row and the drawer
            # event but NOT the cash counter — so the capped-off difference
            # stayed in cash_in_hand permanently, silently, and unbounded
            # (a 5,000 advance on an order later reduced to 850 left cash
            # overstated by 4,150).
            #
            # Treated as "the advance was recorded wrong, correct it" rather
            # than "the customer overpaid and is owed a refund" — the same
            # treatment _update_advance_payment already applies when an
            # advance is edited down on a draft, so confirming is now
            # consistent with editing instead of being a special case.
            #
            # Paired with refresh_cash_movement inside the same
            # `if advance_payment` block and the same atomic transaction:
            # cash-in-hand.md requires an event and its cash sync to move
            # together. (No Payment row means the advance was already
            # reversed by sync_invoice_advance_payment_deleted, so syncing
            # again here would double-subtract.)
            from cash_flow.services import (
                refresh_cash_movement, sync_invoice_advance_payment_updated,
            )
            refresh_cash_movement(advance_payment)
            sync_invoice_advance_payment_updated(
                old_amount=uncapped_advance, new_amount=advance, user=user,
            )

            # Shrink the advance's method split to match, proportionally —
            # this is a system correction, not a user re-pick, so the
            # original split's proportions are preserved via prorate_splits
            # (largest-remainder rounding — the legs must sum to EXACTLY
            # `advance`, the same precision class as the earlier
            # "29,999.996" drift bug).
            from payment_methods.selectors import get_allocations_for_source
            from payment_methods.services import (
                prorate_splits, refresh_allocations, reverse_allocations,
            )
            current_legs = [
                (a.payment_method, a.amount)
                for a in get_allocations_for_source(advance_payment)
            ]
            prorated = prorate_splits(current_legs, advance)
            if prorated:
                refresh_allocations(
                    advance_payment, direction="inflow", splits=prorated,
                    total_amount=advance, date=advance_payment.payment_date, user=user,
                )
            else:
                reverse_allocations(advance_payment)

    old_credit_outstanding = invoice.credit_outstanding  # 0 on every draft
    credit_outstanding = max(Decimal("0"), invoice.grand_total - advance)
    invoice.cash_received      = advance
    invoice.total_paid         = advance
    invoice.credit_outstanding = credit_outstanding
    invoice.remaining_amount   = credit_outstanding
    invoice.payment_status = (
        Invoice.PaymentStatus.PAID if credit_outstanding == 0
        else Invoice.PaymentStatus.PARTIAL if advance > 0
        else Invoice.PaymentStatus.UNPAID
    )
    invoice.save(update_fields=[
        "cash_received", "total_paid", "credit_outstanding",
        "remaining_amount", "payment_status",
    ])
    _adjust_sales_man_outstanding_for_customer(
        invoice.customer, credit_outstanding - old_credit_outstanding,
    )

    # Sync CashFlow: customer owes (grand_total - advance); advance already in cash
    from cash_flow.services import sync_invoice_confirmed
    sync_invoice_confirmed(
        grand_total=invoice.grand_total, advance_amount=advance,
        total_cogs=invoice.total_cogs, gross_profit=invoice.gross_profit, user=user,
    )

    # Ledger entry: sale debit (customer owes us the full grand_total; any
    # advance already collected was separately credited at draft creation)
    from ledger.services import add_sale_entry
    add_sale_entry(
        customer=invoice.customer,
        invoice=invoice,
        amount=invoice.grand_total,
        date=timezone.localtime(invoice.confirmed_at).date(),
        user=user,
    )

    # Sync TaxFlow: GST charged to customer + WHT withheld by customer
    from taxes.services import sync_invoice_tax
    sync_invoice_tax(gst_amount=invoice.gst_total, wht_amount=invoice.wht_total, user=user)

    from credit_score.services import recalculate_credit_score
    recalculate_credit_score(
        customer_id=invoice.customer_id, user=user,
        trigger="invoice_confirmed", reference=invoice.bill_number,
    )

    invoice.auto_allocated_shelves = auto_allocated
    return invoice


# ---------------------------------------------------------------------------
# Data-entry bootstrap invoice (called from data_entry.services)
# ---------------------------------------------------------------------------

@transaction.atomic
def create_opening_balance_invoice(*, customer, amount: Decimal, user) -> Invoice:
    """
    Creates a CONFIRMED, is_data_entry Invoice with no line items,
    grand_total = credit_outstanding = amount. Exists so normal billing
    payment APIs can work against the customer opening balance.

    IMPORTANT: this deliberately does NOT call sync_invoice_confirmed() or any
    other CashFlow sync. The CashFlow adjustment for a customer opening balance
    is handled separately by
    cash_flow.services.sync_data_entry_customer_opening_balance().

    Still gets the same +7-day payment_due_date default and counts toward
    the customer's credit score like any other confirmed invoice — opening
    balances are real carried-forward debt, not excluded from scoring.
    """
    confirmed_at = timezone.now()
    invoice = Invoice.objects.create(
        bill_number        = _generate_bill_number(),
        customer           = customer,
        holder_id          = get_default_person_id(),
        status             = Invoice.Status.CONFIRMED,
        is_data_entry      = True,
        subtotal           = amount,
        grand_total        = amount,
        credit_outstanding = amount,
        remaining_amount   = amount,
        payment_status     = Invoice.PaymentStatus.UNPAID,
        payment_due_date   = timezone.localtime(confirmed_at).date() + timedelta(days=DEFAULT_DUE_DATE_DAYS),
        confirmed_by       = user,
        confirmed_at       = confirmed_at,
        created_by         = user,
        updated_by         = user,
    )
    _adjust_sales_man_outstanding_for_customer(customer, amount)

    from credit_score.services import recalculate_credit_score
    recalculate_credit_score(
        customer_id=invoice.customer_id, user=user,
        trigger="invoice_confirmed", reference=invoice.bill_number,
    )

    return invoice


# ---------------------------------------------------------------------------
# Payment services
# ---------------------------------------------------------------------------

@transaction.atomic
def create_payment(
    *, invoice_id: int, amount: Decimal,
    method_allocations: list, payment_date, note: str = "", user,
) -> Payment:
    from rest_framework.exceptions import ValidationError

    invoice = get_invoice_by_id(invoice_id)
    if invoice.status == Invoice.Status.DRAFT:
        raise ValidationError({"invoice": "Cannot record payment on a draft invoice."})

    # Prevent overpayment — compare against current credit_outstanding. The
    # row lock serializes this with settle_invoice/accept_return on the same
    # invoice, so a settlement can never write off a stale remaining balance.
    list(Invoice.objects.select_for_update().filter(pk=invoice.pk).values_list("pk", flat=True))
    invoice.refresh_from_db(fields=["credit_outstanding"])
    if amount > invoice.credit_outstanding:
        raise ValidationError({
            "amount": (
                f"Payment of {amount} exceeds outstanding credit balance. "
                f"Credit outstanding: {invoice.credit_outstanding}."
            )
        })

    from payment_methods.services import derive_legacy_method_label, record_allocations

    payment = Payment.objects.create(
        invoice=invoice,
        reference_number=_generate_payment_reference(),
        amount=amount,
        method=derive_legacy_method_label(method_allocations),
        payment_date=payment_date,
        note=note,
        created_by=user,
        updated_by=user,
    )
    _sync_invoice_payment_summary(invoice)

    # Sync CashFlow: cash in hand increases, customer outstanding decreases
    from cash_flow.services import record_cash_movement, sync_invoice_payment_received
    sync_invoice_payment_received(amount=amount, user=user)
    record_allocations(
        payment, direction="inflow", splits=method_allocations,
        total_amount=amount, date=payment_date, user=user,
    )
    record_cash_movement(payment)

    # Ledger entry: payment credit (customer owes us less)
    from ledger.services import add_customer_payment_entry
    add_customer_payment_entry(
        customer=invoice.customer, payment=payment,
        amount=amount, date=payment.payment_date, user=user,
    )

    from credit_score.services import recalculate_credit_score
    recalculate_credit_score(
        customer_id=invoice.customer_id, user=user,
        trigger="payment_received", reference=invoice.bill_number,
    )

    # Only this normal-payment path logs into an active recovery session —
    # advance payments and return credit notes are created directly (never
    # through create_payment), so they are never recorded.
    _record_recovery_payment(payment, invoice)

    return payment


@transaction.atomic
def delete_payment(*, payment_id: int, user) -> None:
    from rest_framework.exceptions import ValidationError

    payment = get_payment_by_id(payment_id)
    # A settlement write-off is permanent — it is never reversible/deletable.
    if InvoiceSettlement.objects.filter(payment=payment).exists():
        raise ValidationError({"payment": "A settlement payment cannot be deleted."})
    invoice = payment.invoice
    amount  = payment.amount
    _soft_delete(payment, user)
    _sync_invoice_payment_summary(invoice)

    # Reverse CashFlow sync only for positive payments (not credit notes)
    from cash_flow.services import reverse_cash_movement, sync_invoice_payment_deleted
    sync_invoice_payment_deleted(amount=amount, user=user)
    reverse_cash_movement(payment)  # no-op for credit notes (never recorded)

    from payment_methods.services import reverse_allocations
    reverse_allocations(payment)  # no-op for credit notes (never allocated)

    # Reverse ledger entry — no-op for credit-note payments, which were
    # never given a payment-linked entry (they're tracked via the Return
    # instead, see accept_return).
    from ledger.services import remove_customer_ledger_entry_for_payment
    remove_customer_ledger_entry_for_payment(payment=payment)

    from credit_score.services import recalculate_credit_score
    recalculate_credit_score(
        customer_id=invoice.customer_id, user=user,
        trigger="payment_deleted", reference=invoice.bill_number,
    )

    # No-op for credit notes and for payments recorded before/outside a session.
    _remove_recovery_payment(payment)


@transaction.atomic
def settle_invoice(*, invoice_id: int, user) -> Invoice:
    """
    Write off whatever is still owed on an invoice and mark it PAID, without
    any money being received (admin/superuser only — enforced at the view).

    Mirrors accept_return's credit note: a NEGATIVE Payment created directly
    via .objects.create() (never create_payment()), so no cash-in-hand sync,
    CashMovement, payment-method allocation, recovery log or credit-score
    recalculation ever fires — and every amount > 0 cash filter skips it.
    The InvoiceSettlement row linked to it is what makes it non-deletable and
    what profits/reports read (indexed by settled_date).
    """
    from rest_framework.exceptions import ValidationError

    invoice = Invoice.objects.select_for_update().filter(pk=invoice_id, is_deleted=False).first()
    if invoice is None:
        raise ValidationError({"invoice": "Invoice not found."})
    if invoice.status == Invoice.Status.DRAFT:
        raise ValidationError({"invoice": "Cannot settle a draft invoice."})
    if invoice.status == Invoice.Status.RETURNED:
        raise ValidationError({"invoice": "Cannot settle a fully returned invoice."})
    if Return.objects.filter(invoice=invoice, status=Return.Status.PENDING).exists():
        raise ValidationError({"invoice": "Resolve the pending return before settling this invoice."})

    remaining = invoice.credit_outstanding
    if remaining <= 0:
        raise ValidationError({"invoice": "This invoice has no remaining balance to settle."})

    today = timezone.localdate()
    note = (
        f"{SETTLEMENT_NOTE_PREFIX}{invoice.bill_number} — remaining Rs. {remaining:.2f} "
        f"marked as paid, no cash received."
    )
    payment = Payment.objects.create(
        invoice=invoice,
        reference_number=_generate_payment_reference(),
        amount=-remaining,
        method=Payment.Method.CASH,  # legacy label only — never counted as cash (amount < 0)
        payment_date=today,
        note=note,
        created_by=user,
        updated_by=user,
    )
    try:
        # Savepoint: the OneToOne on invoice stops a race/double-click that got
        # past the lock — surface it as the same clean 400, not a 500.
        with transaction.atomic():
            InvoiceSettlement.objects.create(
                invoice=invoice, payment=payment, amount=remaining,
                settled_date=today, note=note, created_by=user,
            )
    except IntegrityError:
        raise ValidationError({"invoice": "This invoice has already been settled."})

    _sync_invoice_payment_summary(invoice)

    from cash_flow.services import sync_invoice_settlement
    sync_invoice_settlement(amount=remaining, user=user)

    from ledger.services import add_customer_settlement_entry
    add_customer_settlement_entry(
        customer=invoice.customer, payment=payment, amount=remaining, date=today, user=user,
    )

    # The overdue balance just disappeared — refresh the score. (A settled
    # invoice is deliberately NOT counted as "paid" there; see
    # credit_score.selectors.get_customer_score_inputs.)
    from credit_score.services import recalculate_credit_score
    recalculate_credit_score(
        customer_id=invoice.customer_id, user=user,
        trigger="invoice_settled", reference=invoice.bill_number,
    )
    return invoice



# ---------------------------------------------------------------------------
# Recovery tracking services
# ---------------------------------------------------------------------------

# Stop deletes the session's records in bounded batches (architecture.md: never
# one giant pk__in over an unbounded set).
RECOVERY_DELETE_BATCH = 500


def _record_recovery_payment(payment, invoice) -> None:
    """
    Log a just-created normal payment into the active recovery session.
    ONE conditional UPDATE on the singleton ("if active: bump total/count"),
    so with recovery off the cost is a single no-op statement, and it is
    race-safe against start/stop: a payment arriving while stop_recovery
    holds the row lock waits for it, then sees is_active=False and records
    nothing. Runs inside create_payment's transaction.
    """
    updated = RecoveryState.objects.filter(pk=1, is_active=True).update(
        total_amount=F("total_amount") + payment.amount,
        record_count=F("record_count") + 1,
    )
    if updated:
        RecoveryRecord.objects.create(
            payment=payment,
            customer_name=invoice.customer.name,
            bill_number=invoice.bill_number,
            amount=payment.amount,
        )


def _remove_recovery_payment(payment) -> None:
    """Undo _record_recovery_payment when a recorded payment is deleted.
    Credit notes / payments never recorded have no row — nothing to do."""
    record = RecoveryRecord.objects.filter(payment=payment).first()
    if record is None:
        return
    RecoveryState.objects.filter(pk=1, is_active=True).update(
        total_amount=F("total_amount") - record.amount,
        record_count=F("record_count") - 1,
    )
    record.delete()


def start_recovery(*, user) -> RecoveryState:
    """Turns the single business-wide recovery session on with a clean slate."""
    from rest_framework.exceptions import ValidationError

    RecoveryState.get_instance()  # make sure the singleton row exists
    updated = RecoveryState.objects.filter(pk=1, is_active=False).update(
        is_active=True, started_at=timezone.now(), started_by=user,
        total_amount=0, record_count=0,
    )
    if not updated:
        raise ValidationError({"recovery": "Recovery is already active."})
    return RecoveryState.objects.get(pk=1)


@transaction.atomic
def stop_recovery(*, user) -> None:
    """
    Ends the session: PERMANENTLY deletes every RecoveryRecord (temporary
    working rows — deliberately not soft-deleted) and resets the singleton.
    The Payment rows and invoice balances are never touched.
    """
    from rest_framework.exceptions import ValidationError

    state = RecoveryState.objects.select_for_update().filter(pk=1).first()
    if state is None or not state.is_active:
        raise ValidationError({"recovery": "Recovery is not active."})

    while True:
        batch = list(RecoveryRecord.objects.values_list("pk", flat=True)[:RECOVERY_DELETE_BATCH])
        if not batch:
            break
        RecoveryRecord.objects.filter(pk__in=batch).delete()

    state.is_active = False
    state.started_at = None
    state.started_by = None
    state.total_amount = 0
    state.record_count = 0
    state.save(update_fields=["is_active", "started_at", "started_by", "total_amount", "record_count"])


# ---------------------------------------------------------------------------
# Return services
# ---------------------------------------------------------------------------

@transaction.atomic
def create_return(*, invoice_id: int, items: list[dict], note: str = "", user) -> Return:
    """
    Creates a PENDING return request.
    items = [{"invoice_item_id": 1, "quantity": 3}, ...]
    Validates quantities don't exceed returnable amounts.
    Does NOT touch inventory or FIFO yet — that happens on acceptance.
    """
    from rest_framework.exceptions import ValidationError

    invoice = get_invoice_by_id(invoice_id)
    if invoice.status not in (Invoice.Status.CONFIRMED, Invoice.Status.PARTIAL):
        raise ValidationError({"invoice": "Only confirmed invoices can have returns."})
    # A settled invoice's remaining balance was already written off; a later
    # return would reduce profit and customer_outstanding a second time.
    if InvoiceSettlement.objects.filter(invoice=invoice).exists():
        raise ValidationError({"invoice": "This invoice has been settled and can no longer have returns."})

    if not items:
        raise ValidationError({"items": "At least one item is required for a return."})

    discount_factor = invoice_discount_factor(invoice)
    return_record = Return.objects.create(
        invoice=invoice,
        reference_number=_generate_return_reference(),
        status=Return.Status.PENDING,
        note=note,
        created_by=user,
        updated_by=user,
    )

    for item_data in items:
        invoice_item = get_invoice_item_by_id(item_data["invoice_item_id"])

        if invoice_item.invoice_id != invoice.id:
            raise ValidationError({
                "invoice_item_id": f"Item {invoice_item.id} does not belong to this invoice."
            })
        if item_data["quantity"] > invoice_item.returnable_quantity:
            raise ValidationError({
                "quantity": (
                    f"Cannot return {item_data['quantity']} units of "
                    f"'{invoice_item.product.name}'. "
                    f"Returnable: {invoice_item.returnable_quantity}."
                )
            })

        qty           = item_data["quantity"]
        selling_price = invoice_item.effective_price
        cogs_per_unit = invoice_item.cogs_per_unit
        ReturnItem.objects.create(
            return_record=return_record,
            invoice_item=invoice_item,
            quantity=qty,
            selling_price=selling_price,
            cogs_per_unit=cogs_per_unit,
            line_total=calculate_return_line_total(
                effective_price=selling_price, quantity=qty, discount_factor=discount_factor,
            ),
            line_cogs=cogs_per_unit * qty,
        )

    return return_record


@transaction.atomic
def update_return_items(*, return_id: int, items: list[dict], note: str = None, user) -> Return:
    """
    Replaces all line items on a PENDING return. Mirrors create_return's
    item-building exactly (same selling_price/cogs_per_unit snapshot), but
    against the old ReturnItem rows deleted first — cascading their
    shelf_allocations, since those are keyed to the specific item row. A
    return has no side effects until accepted, so there's nothing to
    reverse here; the user re-allocates shelves for the new lines
    afterward, same as when a return is first created.
    """
    from rest_framework.exceptions import ValidationError

    return_record = get_return_by_id(return_id)
    if return_record.status != Return.Status.PENDING:
        raise ValidationError({"status": "Only pending returns can be edited."})

    if not items:
        raise ValidationError({"items": "At least one item is required for a return."})

    discount_factor = invoice_discount_factor(return_record.invoice)
    return_record.items.all().delete()
    for item_data in items:
        invoice_item = get_invoice_item_by_id(item_data["invoice_item_id"])

        if invoice_item.invoice_id != return_record.invoice_id:
            raise ValidationError({
                "invoice_item_id": f"Item {invoice_item.id} does not belong to this invoice."
            })
        if item_data["quantity"] > invoice_item.returnable_quantity:
            raise ValidationError({
                "quantity": (
                    f"Cannot return {item_data['quantity']} units of "
                    f"'{invoice_item.product.name}'. "
                    f"Returnable: {invoice_item.returnable_quantity}."
                )
            })

        qty           = item_data["quantity"]
        selling_price = invoice_item.effective_price
        cogs_per_unit = invoice_item.cogs_per_unit
        ReturnItem.objects.create(
            return_record=return_record,
            invoice_item=invoice_item,
            quantity=qty,
            selling_price=selling_price,
            cogs_per_unit=cogs_per_unit,
            line_total=calculate_return_line_total(
                effective_price=selling_price, quantity=qty, discount_factor=discount_factor,
            ),
            line_cogs=cogs_per_unit * qty,
        )

    if note is not None:
        return_record.note = note
    return_record.updated_by = user
    return_record.save(update_fields=["note", "updated_by", "updated_at"])
    return return_record


def cancel_return(*, return_id: int, user) -> None:
    """
    Cancels a PENDING return — soft delete. A return has no side effects
    until accepted (no inventory/FIFO/payment change happens at
    creation), so cancelling is purely "this never happened." The invoice
    and its items are untouched, and the user is free to create another
    return against the same invoice afterward (returnable_quantity is
    computed from returned_quantity, which a pending-then-cancelled
    return never incremented).
    """
    from rest_framework.exceptions import ValidationError

    return_record = get_return_by_id(return_id)
    if return_record.status != Return.Status.PENDING:
        raise ValidationError({"status": "Only pending returns can be cancelled."})

    _soft_delete(return_record, user)


@transaction.atomic
def accept_return(*, return_id: int, user) -> Return:
    """
    Accepts a pending return (admin/superuser only):
    1. Snapshots prices from original invoice item
    2. Reverses FIFO (restores purchase batch remaining_quantity)
    3. Increments inventory
    4. Updates returned_quantity on invoice items
    5. Updates invoice status (partial/returned)
    6. Adjusts invoice totals
    7. Creates a negative payment entry to reduce customer's outstanding balance
    """
    from rest_framework.exceptions import ValidationError

    return_record = get_return_by_id(return_id)
    if return_record.status != Return.Status.PENDING:
        raise ValidationError({"status": "Only pending returns can be accepted."})

    # Same invoice row lock settle_invoice/create_payment take — serializes
    # the credit-note write below with a concurrent settlement.
    list(Invoice.objects.select_for_update().filter(pk=return_record.invoice_id).values_list("pk", flat=True))

    # Sorted by product_id (mirrors confirm_invoice) so two concurrent
    # accepts touching overlapping shelves always lock in the same order.
    return_items = sorted(return_record.items.all(), key=lambda ri: ri.invoice_item.product_id)

    from purchases.services import (
        add_allocation_row, auto_fill_putaway_allocations,
        summarize_auto_allocations, validate_allocations_complete,
    )

    # Every returned line must be fully allocated to the shelf(s) it's put
    # away on before we touch stock — any shelf is valid (put-away), no
    # availability check needed. Whatever the user hasn't allocated goes
    # onto the default shelf first (gap only — manual rows are kept).
    auto_allocated = []
    for return_item in return_items:
        added = auto_fill_putaway_allocations(
            required=return_item.quantity,
            existing=[{"shelf": a.shelf, "quantity": a.quantity} for a in return_item.shelf_allocations.all()],
        )
        for a in added:
            add_allocation_row(
                model=InvoiceReturnItemShelfAllocation, parent_field="return_item",
                parent=return_item, shelf=a["shelf"], quantity=a["quantity"],
            )
        if added:
            getattr(return_item, "_prefetched_objects_cache", {}).pop("shelf_allocations", None)
            auto_allocated += summarize_auto_allocations(product=return_item.invoice_item.product, added=added)
        validate_allocations_complete(
            product_name=return_item.invoice_item.product.name,
            allocated=return_item.allocated_quantity,
            required=return_item.quantity,
        )

    total_return_amount = Decimal("0")
    total_return_cogs   = Decimal("0")
    discount_factor     = invoice_discount_factor(return_record.invoice)

    # Per-line rounding of the prorated credit can leave a few 0.0001 units
    # between the sum of all credits and grand_total. When THIS return
    # completes a full return of a discounted invoice, the last line absorbs
    # that remainder so the customer is credited exactly what they paid.
    # Only runs for discounted invoices (one aggregate, only on that branch).
    exact_final_target = None
    inv = return_record.invoice
    if inv.invoice_discount_amount:
        inv_items = list(inv.items.all())
        if (
            sum(i.returned_quantity for i in inv_items) + sum(ri.quantity for ri in return_items)
            >= sum(i.quantity for i in inv_items)
        ):
            prior_credited = Return.objects.filter(
                invoice=inv, status=Return.Status.ACCEPTED,
            ).aggregate(t=Sum("total_return_amount"))["t"] or Decimal("0")
            exact_final_target = inv.grand_total - prior_credited

    for return_item in return_items:
        invoice_item  = return_item.invoice_item
        qty           = return_item.quantity

        # Snapshot from original invoice item — the price actually billed
        # (after discount/surcharge), not the list selling_price
        selling_price = invoice_item.effective_price
        cogs_per_unit = invoice_item.cogs_per_unit
        line_total    = calculate_return_line_total(
            effective_price=selling_price, quantity=qty, discount_factor=discount_factor,
        )
        line_cogs     = cogs_per_unit * qty

        return_item.selling_price = selling_price
        return_item.cogs_per_unit = cogs_per_unit
        return_item.line_total    = line_total
        return_item.line_cogs     = line_cogs
        return_item.save(update_fields=[
            "selling_price", "cogs_per_unit", "line_total", "line_cogs"
        ])

        # Reverse FIFO and restore inventory (global), then put the returned
        # quantity away on the shelf(s) the user chose (any shelf is valid).
        _reverse_fifo(invoice_item=invoice_item, return_quantity=qty)
        from purchases.services import apply_shelf_allocations
        from purchases.models import ShelfStockMovement
        apply_shelf_allocations(
            product=invoice_item.product,
            allocations=[{"shelf": a.shelf, "quantity": a.quantity} for a in return_item.shelf_allocations.all()],
            sign=1, reason=ShelfStockMovement.Reason.INVOICE_RETURN_PUTAWAY,
            reference=return_record.reference_number, user=user,
        )

        # Track returned quantity on invoice item
        invoice_item.returned_quantity += qty
        invoice_item.save(update_fields=["returned_quantity"])

        # Stock Movement Report
        if not invoice_item.invoice.is_data_entry:
            from purchases.services import _adjust_stock_movement
            _adjust_stock_movement(product_id=invoice_item.product_id, sale_returned_delta=qty)

        total_return_amount += line_total
        total_return_cogs   += line_cogs

    if exact_final_target is not None:
        remainder = exact_final_target - total_return_amount
        # Only the sub-cent rounding residue is absorbed; a larger gap means
        # something else (e.g. tax, which returns don't credit) and is left alone.
        if remainder and abs(remainder) <= Decimal("0.0001") * len(return_items):
            last = return_items[-1]
            last.line_total += remainder
            last.save(update_fields=["line_total"])
            total_return_amount += remainder

    # Save return totals
    return_record.total_return_amount = total_return_amount
    return_record.total_return_cogs   = total_return_cogs
    return_record.status              = Return.Status.ACCEPTED
    return_record.accepted_by         = user
    return_record.accepted_at         = timezone.now()
    return_record.updated_by          = user
    return_record.save(update_fields=[
        "total_return_amount", "total_return_cogs",
        "status", "accepted_by", "accepted_at", "updated_by", "updated_at",
    ])

    # Update invoice status
    invoice = return_record.invoice
    all_items      = invoice.items.all()
    total_qty      = sum(i.quantity for i in all_items)
    total_returned = sum(i.returned_quantity for i in all_items)

    if total_returned >= total_qty:
        invoice.status = Invoice.Status.RETURNED
    else:
        invoice.status = Invoice.Status.PARTIAL

    invoice.updated_by = user
    invoice.save(update_fields=["status", "updated_by", "updated_at"])

    # Recalculate invoice totals
    _recalculate_invoice_totals(invoice)

    # Credit note: negative payment entry to reduce outstanding balance
    Payment.objects.create(
        invoice=invoice,
        reference_number=_generate_payment_reference(),
        amount=-total_return_amount,
        method=Payment.Method.CASH,  # credit note — reduces customer outstanding
        payment_date=timezone.localtime(timezone.now()).date(),
        note=f"{RETURN_CREDIT_NOTE_PREFIX}{return_record.reference_number}",
        created_by=user,
        updated_by=user,
    )
    _sync_invoice_payment_summary(invoice)

    # Sync CashFlow: customer outstanding reduces, total_customer_returns_value/cogs increase
    from cash_flow.services import sync_invoice_return_accepted
    sync_invoice_return_accepted(
        return_amount=total_return_amount, return_cogs=total_return_cogs, user=user,
    )

    # Ledger entry: return credit (reduces what the customer owes) — linked
    # to the Return itself, not the auto-generated negative credit-note
    # Payment above (that Payment is written directly via .objects.create(),
    # never through create_payment(), so it never double-fires this hook).
    from ledger.services import add_customer_return_entry
    add_customer_return_entry(
        customer=invoice.customer,
        customer_return=return_record,
        amount=total_return_amount,
        date=timezone.localtime(return_record.accepted_at).date(),
        user=user,
    )

    from credit_score.services import recalculate_credit_score
    recalculate_credit_score(
        customer_id=invoice.customer_id, user=user,
        trigger="return_accepted", reference=return_record.reference_number,
    )

    return_record.auto_allocated_shelves = auto_allocated
    return return_record