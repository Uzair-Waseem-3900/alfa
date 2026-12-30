from decimal import Decimal

from django.db.models import Count, F, Max, Prefetch, Q, QuerySet, Sum
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import ValidationError

from backend.search import search_q

# Shared index-friendly date-range helpers (identical day boundaries to the
# __date lookups they replace, but able to use the created_at indexes).
from purchases.selectors import _day_start, _next_day_start

from .models import (
    Customer, Invoice, InvoiceItem, InvoiceItemShelfAllocation,
    InvoiceReturnItemShelfAllocation, Payment, RecoveryRecord, RecoveryState,
    Return, ReturnItem,
)


# ---------------------------------------------------------------------------
# Customer
# ---------------------------------------------------------------------------

def get_all_customers(
    *, search: str = None, name: str = None, code: str = None, tier: str = None,
    sales_man_id: int = None,
) -> QuerySet:
    # select_related: one JOIN each for credit_score (score/tier column) and
    # created_by/updated_by (CustomerReadSerializer's StringRelatedField
    # fields) — without the latter two, every row on the page fired two
    # separate queries to resolve them (N+1; 25 rows = 50 extra queries,
    # each paying a full network round trip to the DB — measured ~5s of a
    # ~5.4s page load before this fix).
    qs = Customer.objects.filter(is_deleted=False).select_related(
        "credit_score", "created_by", "updated_by", "sales_man", "sales_man_link_name",
    )
    if search:
        qs = qs.filter(search_q(search, "name", "code", "mobile"))
    if name:
        qs = qs.filter(search_q(name, "name"))
    if code:
        qs = qs.filter(search_q(code, "code"))
    if tier:
        # credit_score__tier — indexed column on CustomerCreditScore, one JOIN.
        qs = qs.filter(credit_score__tier=tier)
    if sales_man_id:
        qs = qs.filter(sales_man_id=sales_man_id)
    return qs


def get_customer_by_id(pk: int) -> Customer:
    # select_related mirrors get_all_customers — this feeds the same
    # CustomerReadSerializer (credit_score, sales_man, sales_man_link_name)
    # from CustomerRetrieveUpdateDestroyView; without it, a single-row
    # request pays 3+ extra queries it doesn't need to.
    return get_object_or_404(
        Customer.objects.select_related(
            "credit_score", "created_by", "updated_by", "sales_man", "sales_man_link_name",
        ),
        pk=pk, is_deleted=False,
    )


# ---------------------------------------------------------------------------
# Invoice
# ---------------------------------------------------------------------------

def _invoice_qs():
    # Exactly what InvoiceReadSerializer outputs — nothing more:
    #  - customer's audit users + credit_score (CustomerReadSerializer
    #    nests the full customer, including credit_score/credit_tier —
    #    without this JOIN, every row fired its own query for it: N+1)
    #  - items with product (name/code) and product__rate, which the draft
    #    preview reads per item (was a query per item before)
    # Dropped as never-serialized dead weight: items__fifo_layers__purchase
    # (loaded the ENTIRE ever-growing FIFO ledger on every list request),
    # payments, and item category/shelf.
    return Invoice.objects.select_related(
        "customer", "customer__created_by", "customer__updated_by", "customer__credit_score",
        "customer__sales_man", "customer__sales_man_link_name",
        "created_by", "updated_by", "confirmed_by", "deleted_by", "holder",
    ).prefetch_related(
        Prefetch(
            "items",
            queryset=InvoiceItem.objects.select_related("product", "product__rate").prefetch_related(
                Prefetch(
                    "shelf_allocations",
                    queryset=InvoiceItemShelfAllocation.objects.select_related("shelf"),
                ),
            ),
        ),
    )


def get_invoice_by_id(pk: int) -> Invoice:
    return get_object_or_404(_invoice_qs(), pk=pk, is_deleted=False)


def get_invoice_by_bill_number(bill_number: str) -> Invoice:
    return get_object_or_404(_invoice_qs(), bill_number=bill_number, is_deleted=False)


# ---------------------------------------------------------------------------
# Invoice Item
# ---------------------------------------------------------------------------

def get_invoice_item_by_id(pk: int) -> InvoiceItem:
    return get_object_or_404(
        InvoiceItem.objects.select_related(
            "invoice", "product",
        ),
        pk=pk,
    )


def get_invoice_item_with_allocations_by_id(pk: int) -> InvoiceItem:
    return get_object_or_404(
        InvoiceItem.objects.select_related("invoice", "product").prefetch_related(
            Prefetch(
                "shelf_allocations",
                queryset=InvoiceItemShelfAllocation.objects.select_related("shelf"),
            ),
        ),
        pk=pk,
    )


# ---------------------------------------------------------------------------
# Payment
# ---------------------------------------------------------------------------

def get_payments_for_invoice(invoice_id: int, *, reference: str = None) -> QuerySet:
    qs = Payment.objects.filter(
        invoice_id=invoice_id, is_deleted=False
    ).select_related("created_by", "invoice__customer")
    if reference:
        qs = qs.filter(search_q(reference, "reference_number"))
    return qs


def get_all_invoice_payments(
    *,
    reference     : str = None,
    customer_name : str = None,
    customer_code : str = None,
    method        : str = None,
    date_from     : str = None,
    date_to       : str = None,
) -> QuerySet:
    """Search billing payments across all invoices with full filter support."""
    qs = Payment.objects.filter(
        is_deleted=False, amount__gt=0,
    ).select_related("invoice__customer", "created_by").order_by("-payment_date")
    if _clean(reference):
        qs = qs.filter(search_q(_clean(reference), "reference_number"))
    if _clean(customer_name):
        qs = qs.filter(search_q(_clean(customer_name), "invoice__customer__name"))
    if _clean(customer_code):
        qs = qs.filter(search_q(_clean(customer_code), "invoice__customer__code"))
    if _clean(method):
        qs = qs.filter(method=_clean(method))
    if _clean(date_from):
        qs = qs.filter(payment_date__gte=_clean(date_from))
    if _clean(date_to):
        qs = qs.filter(payment_date__lte=_clean(date_to))
    return qs


def get_payment_by_id(pk: int) -> Payment:
    return get_object_or_404(
        Payment.objects.select_related("created_by", "invoice__customer"), pk=pk, is_deleted=False,
    )


# ---------------------------------------------------------------------------
# Return
# ---------------------------------------------------------------------------

_RETURN_ITEM_PREFETCH = Prefetch(
    "items",
    queryset=ReturnItem.objects.select_related(
        "invoice_item__product", "invoice_item__invoice",
    ).prefetch_related(
        Prefetch(
            "shelf_allocations",
            queryset=InvoiceReturnItemShelfAllocation.objects.select_related("shelf"),
        ),
    ),
)


def get_returns_for_invoice(invoice_id: int) -> QuerySet:
    # invoice__customer: the read serializer outputs bill number and
    # customer name on every return — without this it's 2 queries per row.
    return Return.objects.filter(
        invoice_id=invoice_id, is_deleted=False,
    ).select_related("invoice__customer", "created_by", "accepted_by").prefetch_related(
        _RETURN_ITEM_PREFETCH,
    )


def get_all_returns(
    *,
    reference: str = None,
    bill_number: str = None,
    customer_name: str = None,
    status: str = None,
    date: str = None,
    date_from: str = None,
    date_to: str = None,
    sales_man_id: str = None,
    sales_man_link_name_id: str = None,
) -> QuerySet:
    """Search all returns across all invoices with full filter support."""
    qs = Return.objects.filter(
        is_deleted=False,
    ).select_related("invoice__customer", "created_by", "accepted_by").prefetch_related(
        _RETURN_ITEM_PREFETCH,
    ).order_by("-created_at")

    if _clean(reference):
        qs = qs.filter(search_q(_clean(reference), "reference_number"))
    if _clean(bill_number):
        qs = qs.filter(search_q(_clean(bill_number), "invoice__bill_number"))
    if _clean(customer_name):
        qs = qs.filter(search_q(_clean(customer_name), "invoice__customer__name"))
    if _clean(status):
        qs = qs.filter(status=_clean(status))
    if _clean(sales_man_id):
        qs = qs.filter(invoice__customer__sales_man_id=_clean(sales_man_id))
    if _clean(sales_man_link_name_id):
        qs = qs.filter(invoice__customer__sales_man_link_name_id=_clean(sales_man_link_name_id))
    if _clean(date):
        start = _day_start(_clean(date))
        end = _next_day_start(_clean(date))
        if start and end:
            qs = qs.filter(created_at__gte=start, created_at__lt=end)
    if _clean(date_from):
        start = _day_start(_clean(date_from))
        qs = qs.filter(created_at__gte=start) if start else qs.filter(created_at__date__gte=_clean(date_from))
    if _clean(date_to):
        end = _next_day_start(_clean(date_to))
        qs = qs.filter(created_at__lt=end) if end else qs.filter(created_at__date__lte=_clean(date_to))

    return qs


def get_return_by_id(pk: int) -> Return:
    return get_object_or_404(
        Return.objects.select_related(
            "invoice__customer", "created_by", "accepted_by",
        ).prefetch_related(_RETURN_ITEM_PREFETCH),
        pk=pk,
        is_deleted=False,
    )


def get_return_item_by_id(pk: int) -> ReturnItem:
    return get_object_or_404(
        ReturnItem.objects.select_related(
            "return_record", "invoice_item__product",
        ).prefetch_related(
            Prefetch(
                "shelf_allocations",
                queryset=InvoiceReturnItemShelfAllocation.objects.select_related("shelf"),
            ),
        ),
        pk=pk,
    )


# ---------------------------------------------------------------------------
# FIFO helper — used exclusively by services
# ---------------------------------------------------------------------------

def get_available_purchase_batches(product_id: int, *, for_update: bool = False) -> QuerySet:
    """
    Returns confirmed PurchaseItems for a product that still have remaining stock,
    ordered oldest-confirmed first (FIFO order). Excludes soft-deleted items.
    Uses PurchaseItem (renamed from Purchase) from the purchases app.

    for_update=True locks the batch rows — required for paths that decrement
    remaining_quantity (invoice confirm); read-only checks must not pass it.
    """
    from purchases.selectors import get_available_purchase_items_for_fifo
    return get_available_purchase_items_for_fifo(product_id, for_update=for_update)


# ---------------------------------------------------------------------------
# Cross-draft stock reservation (2026-09) — a DRAFT invoice never touches
# real stock (that only happens at confirm), so two drafts could otherwise
# both "promise" the same physical units with no visibility into each
# other. This sums what OTHER drafts have already committed for one
# product, feeding both the available-quantity display endpoint and
# services._validate_stock's cross-draft enforcement.
# ---------------------------------------------------------------------------

def get_reserved_quantity_for_product(*, product_id: int, exclude_invoice_id: int = None):
    """
    Total quantity of this product committed to OTHER draft invoices right
    now. exclude_invoice_id lets a draft being edited exclude its own
    existing reservation from the sum, so editing an invoice you already
    own never falsely counts against itself.
    """
    from decimal import Decimal

    from django.db.models import Sum

    qs = InvoiceItem.objects.filter(
        invoice__status=Invoice.Status.DRAFT, invoice__is_deleted=False, product_id=product_id,
    )
    if exclude_invoice_id:
        qs = qs.exclude(invoice_id=exclude_invoice_id)
    return qs.aggregate(total=Sum("quantity"))["total"] or Decimal("0")


def get_reserved_quantities_for_products(*, product_ids: list[int], exclude_invoice_id: int = None) -> dict:
    """
    Bulk twin of get_reserved_quantity_for_product — one query for a whole
    set of products instead of one query each, same "batch it, don't loop
    it" shape _build_draft_preview's own batches_by_product already uses
    for FIFO batches. Returns {product_id: reserved_quantity}; a product
    with zero reservations is simply absent (callers should default to 0).
    """
    from django.db.models import Sum

    qs = InvoiceItem.objects.filter(
        invoice__status=Invoice.Status.DRAFT, invoice__is_deleted=False, product_id__in=product_ids,
    )
    if exclude_invoice_id:
        qs = qs.exclude(invoice_id=exclude_invoice_id)
    rows = qs.values("product_id").annotate(total=Sum("quantity"))
    return {row["product_id"]: row["total"] for row in rows}


# ---------------------------------------------------------------------------
# Draft Stock page — read-only view of what draft invoices currently reserve.
# Same reservation rule as get_reserved_quantity_for_product above (draft,
# not soft-deleted), so the page's numbers always agree with what the
# invoice screens enforce. Cost is bounded by OPEN drafts, never by invoice
# history: confirmed/returned invoices drop out of the status filter, and
# Invoice.status / Invoice.is_deleted / InvoiceItem.product are all indexed.
# ---------------------------------------------------------------------------

def _draft_items_qs() -> QuerySet:
    return InvoiceItem.objects.filter(
        invoice__status=Invoice.Status.DRAFT,
        invoice__is_deleted=False,
        product__is_deleted=False,
    )


def _salesman_match_q(sales_man_id=None, sales_man_link_name_id=None) -> Q:
    """
    Sales man / link name narrowing for draft lines — same customer-level
    FKs (both indexed) the invoice lists filter on. Empty Q() when neither
    filter is set, so the unfiltered path is untouched.
    """
    q = Q()
    if _clean(sales_man_id):
        q &= Q(invoice__customer__sales_man_id=_clean(sales_man_id))
    if _clean(sales_man_link_name_id):
        q &= Q(invoice__customer__sales_man_link_name_id=_clean(sales_man_link_name_id))
    return q


def get_draft_stock_rows(
    *, search: str = None, sales_man_id: str = None, sales_man_link_name_id: str = None,
) -> QuerySet:
    """
    One row per product that sits on at least one draft invoice:
    {product_id, product__name, product__code, in_stock, reserved,
    draft_invoice_count, available_after_drafts}. in_stock is the stored
    O(1) Inventory.quantity (no per-row batch sums). available_after_drafts
    is deliberately NOT clamped — it can go negative if stock was later lost
    or returned, and the UI flags that case.

    With a sales man / link name filter, `reserved` and `draft_invoice_count`
    cover only the matching sales man's drafts, but available_after_drafts
    still subtracts EVERY draft's reservation (conditional aggregation over
    the same rows) — it is the true remaining stock, never a per-salesman
    figure. Products with no matching draft drop out.
    """
    qs = _draft_items_qs()
    if _clean(search):
        qs = qs.filter(search_q(_clean(search), "product__name", "product__code"))

    match = _salesman_match_q(sales_man_id, sales_man_link_name_id)
    base = qs.values("product_id", "product__name", "product__code")
    if not match:
        return (
            base.annotate(
                in_stock=Coalesce(Max("product__inventory__quantity"), 0),
                reserved=Sum("quantity"),
                draft_invoice_count=Count("invoice_id", distinct=True),
            )
            .annotate(available_after_drafts=F("in_stock") - F("reserved"))
            .order_by("product__name", "product_id")
        )
    return (
        base.annotate(
            in_stock=Coalesce(Max("product__inventory__quantity"), 0),
            reserved=Sum("quantity", filter=match),
            reserved_all=Sum("quantity"),
            draft_invoice_count=Count("invoice_id", distinct=True, filter=match),
        )
        .filter(reserved__gt=0)
        .annotate(available_after_drafts=F("in_stock") - F("reserved_all"))
        .order_by("product__name", "product_id")
    )


def get_draft_stock_summary(*, sales_man_id: str = None, sales_man_link_name_id: str = None) -> dict:
    """Whole-page tiles — products / reserved units / draft invoices. One query."""
    agg = (
        _draft_items_qs()
        .filter(_salesman_match_q(sales_man_id, sales_man_link_name_id))
        .aggregate(
            products_count=Count("product_id", distinct=True),
            total_reserved_units=Sum("quantity"),
            draft_invoices_count=Count("invoice_id", distinct=True),
        )
    )
    agg["total_reserved_units"] = agg["total_reserved_units"] or 0
    return agg


def get_draft_items_for_product(
    product_id: int, *, sales_man_id: str = None, sales_man_link_name_id: str = None,
) -> QuerySet:
    """
    Draft invoice lines holding this product, newest invoice first (drill-
    down). Only bill number / quantity / date are exposed — no customer or
    money fields. 404s if the product is missing or deleted.
    """
    from purchases.models import Product

    # Existence check only (404 contract unchanged) — .only("id") skips the
    # wide category/audit-user joins get_product_by_id would pull in.
    get_object_or_404(Product.objects.only("id"), pk=product_id, is_deleted=False)
    return (
        _draft_items_qs()
        .filter(product_id=product_id)
        .filter(_salesman_match_q(sales_man_id, sales_man_link_name_id))
        .select_related("invoice")
        .only("id", "quantity", "invoice__id", "invoice__bill_number", "invoice__created_at")
        .order_by("-invoice__created_at", "-id")
    )


# ---------------------------------------------------------------------------
# Payment summary selectors
# ---------------------------------------------------------------------------

def get_invoice_payment_summary(invoice_id: int) -> Invoice:
    """
    Returns a single invoice with full payment breakdown.
    cash_received, credit_outstanding, total_paid, remaining_amount
    are stored fields updated on every payment event.
    """
    # payments prefetched with their created_by (serialized per payment).
    # Payment.objects is the SoftDeleteManager — same filtering the bare
    # "payments" prefetch applied via the related manager. The old
    # items__product prefetch was never serialized here — dropped.
    return get_object_or_404(
        Invoice.objects.select_related("customer").prefetch_related(
            Prefetch("payments", queryset=Payment.objects.select_related("created_by", "invoice__customer")),
        ),
        pk=invoice_id,
        is_deleted=False,
    )


def get_customer_outstanding(customer_id: int) -> dict:
    """
    Returns a payment summary across ALL non-draft invoices for a customer.
    Excludes DRAFT invoices — only invoices that have been confirmed count.

    Uses grand_total (tax-inclusive) as the billing amount.
    If grand_total is 0 on old records (migrated before this field was added),
    falls back to subtotal so results are never misleadingly zero.
    """
    from django.db.models import Sum, Case, When, F
    from decimal import Decimal

    invoices = Invoice.objects.filter(
        customer_id=customer_id,
        is_deleted=False,
    ).exclude(status=Invoice.Status.DRAFT)

    agg = invoices.aggregate(
        total_billed             = Sum("grand_total"),
        total_cash_received      = Sum("cash_received"),
        total_credit_outstanding = Sum("credit_outstanding"),
        total_paid               = Sum("total_paid"),
        total_remaining          = Sum("remaining_amount"),
    )

    return {
        "customer_id"              : customer_id,
        "total_billed"             : agg["total_billed"]             or Decimal("0"),
        "total_cash_received"      : agg["total_cash_received"]      or Decimal("0"),
        "total_credit_outstanding" : agg["total_credit_outstanding"] or Decimal("0"),
        "total_paid"               : agg["total_paid"]               or Decimal("0"),
        "total_remaining"          : agg["total_remaining"]          or Decimal("0"),
    }


def get_customers_with_outstanding(
    *,
    search          : str = None,
    customer_name   : str = None,
    customer_code   : str = None,
    payment_status  : str = None,
    min_outstanding : str = None,
    max_outstanding : str = None,
) -> "QuerySet":
    """
    Lists customers with credit_outstanding > 0, with full filter support.

    Filter params:
        search          : combined name OR code partial match
        customer_name   : name partial match (separate from code)
        customer_code   : code partial match (separate from name)
        payment_status  : unpaid | partial
        min_outstanding : minimum total outstanding
        max_outstanding : maximum total outstanding

    Note: search, customer_name, customer_code can be combined freely.
    """
    from django.db.models import Sum, Q
    from django.db.models.functions import Coalesce
    from django.db.models import DecimalField, Value

    invoice_filter = Q(
        invoices__is_deleted=False,
        invoices__status__in=[
            Invoice.Status.CONFIRMED,
            Invoice.Status.PARTIAL,
            Invoice.Status.RETURNED,
        ],
    )
    if _clean(payment_status):
        invoice_filter &= Q(invoices__payment_status=_clean(payment_status))

    qs = Customer.objects.filter(is_deleted=False).annotate(
        outstanding=Coalesce(
            Sum("invoices__credit_outstanding", filter=invoice_filter),
            Value(0, output_field=DecimalField()),
        )
    ).filter(outstanding__gt=0)

    # Apply name/code filters AFTER annotation so outstanding is still correct
    if _clean(search):
        qs = qs.filter(search_q(_clean(search), "name", "code"))
    if _clean(customer_name):
        qs = qs.filter(search_q(_clean(customer_name), "name"))
    if _clean(customer_code):
        qs = qs.filter(search_q(_clean(customer_code), "code"))
    if _clean(min_outstanding):
        qs = qs.filter(outstanding__gte=_clean(min_outstanding))
    if _clean(max_outstanding):
        qs = qs.filter(outstanding__lte=_clean(max_outstanding))

    return qs.order_by("-outstanding")


# ---------------------------------------------------------------------------
# Invoice filtering selectors
# ---------------------------------------------------------------------------

def _clean(value):
    """Returns None if value is None or empty/whitespace string, else stripped value."""
    if value is None:
        return None
    stripped = str(value).strip()
    return stripped if stripped else None


def _payment_status_values(value):
    """
    Splits a payment_status filter value into a list — "unpaid,partial" ->
    ["unpaid", "partial"]. A single value yields a one-item list, so
    `payment_status__in=` behaves exactly like the old exact match for it.
    """
    return [part.strip() for part in _clean(value).split(",") if part.strip()]


def _filter_holder(qs, holder_id):
    value = _clean(holder_id)
    if value is None:
        return qs
    if not value.isdecimal() or int(value) > 2**63 - 1:
        raise ValidationError({"holder_id": "Must be a person id."})
    return qs.filter(holder_id=value)


def _apply_invoice_filters(
    qs,
    *,
    status         : str  = None,
    customer_id    : int  = None,
    customer_name  : str  = None,
    customer_code  : str  = None,
    bill_number    : str  = None,
    date           : str  = None,
    date_from      : str  = None,
    date_to        : str  = None,
    payment_status : str  = None,
    min_amount     : str  = None,
    max_amount     : str  = None,
    due_only       : bool = False,
    outstanding_only: bool = False,
    sales_man_id   : int  = None,
    sales_man_link_name_id: int = None,
    holder_id      : int  = None,
) -> "QuerySet":
    """
    Filter chain behind get_filtered_invoices() (the heavy list queryset) and
    get_invoices_summary() (a lean, join-free queryset) — one place, so the
    list and its summary can never disagree on filter semantics.

    Master invoice filter selector — all list views use this, including the
    Due Invoices tab (due_only=True): confirmed, still-outstanding invoices
    whose payment_due_date has passed. payment_due_date is a plain DateField
    (not a DateTimeField), so a direct __lte comparison is index-safe —
    no __date cast needed. outstanding_only=True mirrors
    get_all_outstanding_invoices' filter (credit_outstanding__gt=0, non-draft)
    without the due-date condition — lets a caller (e.g. the sales-man
    invoices page) reuse this one selector for an "Outstanding" tab instead
    of a separate view/selector.
    Every parameter is optional; combining them narrows results.
    _clean() ensures empty strings from query params don't slip through.
    """
    if due_only:
        from django.utils import timezone
        # Not just status=CONFIRMED — a partially-returned invoice (status=
        # PARTIAL) can still carry a real outstanding balance past its due
        # date. Only DRAFT invoices (no due-date relevance yet) are excluded.
        qs = qs.exclude(status=Invoice.Status.DRAFT).filter(
            credit_outstanding__gt=0,
            payment_due_date__lte=timezone.localtime(timezone.now()).date(),
        )
    elif outstanding_only:
        qs = qs.exclude(status=Invoice.Status.DRAFT).filter(credit_outstanding__gt=0)

    if _clean(status):
        qs = qs.filter(status=_clean(status))
    if _clean(customer_id):
        qs = qs.filter(customer_id=_clean(customer_id))
    qs = _filter_holder(qs, holder_id)
    if _clean(sales_man_id):
        # customer__sales_man_id — indexed FK, one JOIN.
        qs = qs.filter(customer__sales_man_id=_clean(sales_man_id))
    if _clean(sales_man_link_name_id):
        qs = qs.filter(customer__sales_man_link_name_id=_clean(sales_man_link_name_id))
    if _clean(customer_name):
        qs = qs.filter(search_q(_clean(customer_name), "customer__name"))
    if _clean(customer_code):
        qs = qs.filter(search_q(_clean(customer_code), "customer__code"))
    if _clean(bill_number):
        qs = qs.filter(search_q(_clean(bill_number), "bill_number"))
    if _clean(date):
        start = _day_start(_clean(date))
        end   = _next_day_start(_clean(date))
        if start and end:
            qs = qs.filter(created_at__gte=start, created_at__lt=end)
        else:
            qs = qs.filter(created_at__date=_clean(date))
    if _clean(date_from):
        start = _day_start(_clean(date_from))
        qs = qs.filter(created_at__gte=start) if start else qs.filter(created_at__date__gte=_clean(date_from))
    if _clean(date_to):
        end = _next_day_start(_clean(date_to))
        qs = qs.filter(created_at__lt=end) if end else qs.filter(created_at__date__lte=_clean(date_to))
    if _clean(payment_status):
        qs = qs.filter(payment_status__in=_payment_status_values(payment_status))
    if _clean(min_amount):
        qs = qs.filter(grand_total__gte=_clean(min_amount))
    if _clean(max_amount):
        qs = qs.filter(grand_total__lte=_clean(max_amount))

    return qs


def get_filtered_invoices(
    *,
    status         : str  = None,
    customer_id    : int  = None,
    customer_name  : str  = None,
    customer_code  : str  = None,
    bill_number    : str  = None,
    date           : str  = None,
    date_from      : str  = None,
    date_to        : str  = None,
    payment_status : str  = None,
    min_amount     : str  = None,
    max_amount     : str  = None,
    due_only       : bool = False,
    outstanding_only: bool = False,
    sales_man_id   : int  = None,
    sales_man_link_name_id: int = None,
    holder_id      : int  = None,
) -> "QuerySet":
    """
    Master invoice filter selector for the list views — see
    _apply_invoice_filters() for the filter semantics.
    """
    return _apply_invoice_filters(
        _invoice_qs().filter(is_deleted=False),
        status=status, customer_id=customer_id, customer_name=customer_name,
        customer_code=customer_code, bill_number=bill_number, date=date,
        date_from=date_from, date_to=date_to, payment_status=payment_status,
        min_amount=min_amount, max_amount=max_amount, due_only=due_only,
        outstanding_only=outstanding_only, sales_man_id=sales_man_id,
        sales_man_link_name_id=sales_man_link_name_id, holder_id=holder_id,
    )


def _apply_outstanding_filters(
    qs,
    *,
    customer_name  : str = None,
    customer_code  : str = None,
    payment_status : str = None,
    date_from      : str = None,
    date_to        : str = None,
    min_outstanding: str = None,
    max_outstanding: str = None,
    sales_man_id   : str = None,
    sales_man_link_name_id: str = None,
    holder_id      : str  = None,
) -> "QuerySet":
    """Filter chain behind get_all_outstanding_invoices() and the summary's
    "outstanding" scope. `qs` must already be the credit_outstanding > 0,
    non-draft, non-deleted base."""
    qs = _filter_holder(qs, holder_id)
    if _clean(sales_man_id):
        qs = qs.filter(customer__sales_man_id=_clean(sales_man_id))
    if _clean(sales_man_link_name_id):
        qs = qs.filter(customer__sales_man_link_name_id=_clean(sales_man_link_name_id))
    if _clean(customer_name):
        qs = qs.filter(search_q(_clean(customer_name), "customer__name"))
    if _clean(customer_code):
        qs = qs.filter(search_q(_clean(customer_code), "customer__code"))
    if _clean(payment_status):
        qs = qs.filter(payment_status__in=_payment_status_values(payment_status))
    if _clean(date_from):
        start = _day_start(_clean(date_from))
        qs = qs.filter(created_at__gte=start) if start else qs.filter(created_at__date__gte=_clean(date_from))
    if _clean(date_to):
        end = _next_day_start(_clean(date_to))
        qs = qs.filter(created_at__lt=end) if end else qs.filter(created_at__date__lte=_clean(date_to))
    if _clean(min_outstanding):
        qs = qs.filter(credit_outstanding__gte=_clean(min_outstanding))
    if _clean(max_outstanding):
        qs = qs.filter(credit_outstanding__lte=_clean(max_outstanding))

    return qs


def get_all_outstanding_invoices(
    *,
    customer_name  : str = None,
    customer_code  : str = None,
    payment_status : str = None,
    date_from      : str = None,
    date_to        : str = None,
    min_outstanding: str = None,
    max_outstanding: str = None,
    sales_man_id   : str = None,
    sales_man_link_name_id: str = None,
    holder_id      : str  = None,
) -> "QuerySet":
    """
    Returns all confirmed invoices with credit_outstanding > 0.
    Supports full filtering. Sorted by highest outstanding first.

    Query params:
        customer_name   : partial match
        customer_code   : partial match
        payment_status  : unpaid | partial
        date_from       : YYYY-MM-DD
        date_to         : YYYY-MM-DD
        min_outstanding : minimum credit_outstanding
        max_outstanding : maximum credit_outstanding
    """
    qs = _invoice_qs().filter(
        is_deleted=False,
        credit_outstanding__gt=0,
    ).exclude(status=Invoice.Status.DRAFT)

    qs = _apply_outstanding_filters(
        qs,
        customer_name=customer_name, customer_code=customer_code,
        payment_status=payment_status, date_from=date_from, date_to=date_to,
        min_outstanding=min_outstanding, max_outstanding=max_outstanding,
        sales_man_id=sales_man_id, sales_man_link_name_id=sales_man_link_name_id,
        holder_id=holder_id,
    )
    return qs.order_by("-credit_outstanding")


# ---------------------------------------------------------------------------
# Invoice summary (filtered count + total outstanding)
# ---------------------------------------------------------------------------

INVOICE_SUMMARY_SCOPES = ("all", "drafts", "confirmed", "outstanding", "due")

# Query params shared by every tab's list view.
_COMMON_INVOICE_PARAMS = (
    "customer_name", "customer_code", "bill_number", "date", "date_from",
    "date_to", "payment_status", "min_amount", "max_amount",
    "sales_man_id", "sales_man_link_name_id", "holder_id",
)

# scope -> (fixed kwargs that tab's list view forces, query params that list
# view actually forwards to get_filtered_invoices). Mirrors the list views in
# views.py EXACTLY (e.g. Drafts/Confirmed ignore a ?status= param, Confirmed
# and Outstanding ignore ?customer_id=) so the summary always describes the
# rows the table shows — billing.tests asserts parity per scope.
_INVOICE_SUMMARY_SCOPES = {
    "all"      : ({},                                  ("status", "customer_id") + _COMMON_INVOICE_PARAMS),
    "drafts"   : ({"status": Invoice.Status.DRAFT},    ("customer_id",) + _COMMON_INVOICE_PARAMS),
    "confirmed": ({"status": Invoice.Status.CONFIRMED}, _COMMON_INVOICE_PARAMS),
    "due"      : ({"due_only": True},                  ("customer_id",) + _COMMON_INVOICE_PARAMS),
}

_OUTSTANDING_SUMMARY_PARAMS = (
    "customer_name", "customer_code", "payment_status", "date_from",
    "date_to", "min_outstanding", "max_outstanding",
    "sales_man_id", "sales_man_link_name_id", "holder_id",
)


def get_invoices_summary(*, scope: str, params) -> dict:
    """
    Count + SUM(credit_outstanding) of the invoices the given tab's list view
    would return for `params` (a query-param mapping), in ONE aggregate query
    (consistent snapshot). Built on a lean queryset — no select_related /
    prefetch / ordering — because only the aggregate is needed.
    """
    base = Invoice.objects.filter(is_deleted=False)

    if scope == "outstanding":
        qs = _apply_outstanding_filters(
            base.filter(credit_outstanding__gt=0).exclude(status=Invoice.Status.DRAFT),
            **{key: params.get(key) for key in _OUTSTANDING_SUMMARY_PARAMS},
        )
    else:
        fixed, allowed = _INVOICE_SUMMARY_SCOPES[scope]
        kwargs = {key: params.get(key) for key in allowed}
        kwargs.update(fixed)
        qs = _apply_invoice_filters(base, **kwargs)

    return qs.aggregate(
        count=Count("id"),
        total_outstanding=Coalesce(Sum("credit_outstanding"), Decimal("0")),
    )


# ---------------------------------------------------------------------------
# Recovery tracking
# ---------------------------------------------------------------------------

def get_recovery_state() -> RecoveryState:
    """The single recovery session row — O(1), every number is a stored field."""
    return RecoveryState.get_instance()


def get_recovery_records() -> QuerySet:
    """Records of the active session, newest first (RecoveryRecord.Meta.ordering)."""
    return RecoveryRecord.objects.all()