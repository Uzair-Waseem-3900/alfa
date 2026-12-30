import datetime
from decimal import Decimal

from django.db.models import Case, Count, DecimalField, ExpressionWrapper, F, OuterRef, Q, QuerySet, Subquery, Sum, Value, When
from django.db.models.functions import Greatest
from django.db import connection
from django.db.models import FloatField
from django.db.models.functions import Cast, Coalesce, TruncDate
from django.utils import timezone

from backend.search import search_q
from billing.models import Invoice, InvoiceSettlement, Payment, Return
from cash_flow.models import CashFlow, Expense
from handover.models import InvoiceHandover
# Shared index-friendly day-boundary helpers (aware datetimes at local
# midnight) — same ones billing/ledger/cash_flow use for datetime-column
# date filters.
from purchases.selectors import _day_start, _next_day_start
from purchases.models import Inventory, LostInventoryItem, PurchaseItem, PurchaseOrder, PurchaseReturn
from payment_methods.models import PaymentAllocation

from .models import DAILY_SUMMARY_START_DATE, DailySummary, DailySummaryProduct


def _clean(value):
    if value is None:
        return None
    s = str(value).strip()
    return s if s else None


def _apply_datetime_range_filter(qs, *, field: str, date: str = None, date_from: str = None, date_to: str = None) -> QuerySet:
    """
    Half-open [start, next-day) bounds on a DateTimeField column instead of
    the index-defeating `__date` cast — matches exactly the same local
    calendar day (settings.TIME_ZONE) the old cast selected, but keeps the
    column's index usable. `date` narrows to that single day.
    """
    if _clean(date):
        d = _clean(date)
        return qs.filter(**{f"{field}__gte": _day_start(d), f"{field}__lt": _next_day_start(d)})
    if _clean(date_from):
        start = _day_start(_clean(date_from))
        if start:
            qs = qs.filter(**{f"{field}__gte": start})
    if _clean(date_to):
        end = _next_day_start(_clean(date_to))
        if end:
            qs = qs.filter(**{f"{field}__lt": end})
    return qs


# ---------------------------------------------------------------------------
# Invoices report
# ---------------------------------------------------------------------------

def get_invoices_report_queryset(
    *,
    date      : str = None,
    date_from : str = None,
    date_to   : str = None,
    sales_man_id           : str = None,
    sales_man_link_name_id : str = None,
    payment_status         : str = None,
    holder_id              : int = None,
) -> QuerySet:
    """
    Non-draft invoices (confirmed/partial/returned — all real, finalized
    invoices), filtered by their confirmed_at date. `__date` lookups are
    evaluated in settings.TIME_ZONE (Asia/Karachi), so this already matches
    the local calendar day shown in the UI.

    sales_man_id / sales_man_link_name_id are optional and combine with the
    date filters (AND) — customer__sales_man_id and
    customer__sales_man_link_name_id are both indexed FKs on Customer
    (sales_man/models.py), so this is a normal indexed join, not a scan.

    payment_status (unpaid | partial | paid, or "unpaid,partial") is an optional match on the
    invoice's own payment_status; it combines (AND) with every other filter.
    """
    qs = Invoice.objects.filter(is_deleted=False, is_data_entry=False).exclude(
        status=Invoice.Status.DRAFT,
    ).select_related("customer", "holder").order_by("-confirmed_at")

    if holder_id:
        qs = qs.filter(holder_id=holder_id)  # indexed: (holder, -created_at)

    if _clean(sales_man_id):
        qs = qs.filter(customer__sales_man_id=_clean(sales_man_id))
    if _clean(sales_man_link_name_id):
        qs = qs.filter(customer__sales_man_link_name_id=_clean(sales_man_link_name_id))
    if _clean(payment_status):
        # Exact match on a 3-value column; always combined with the indexed
        # confirmed_at / customer FK filters, so no standalone index needed.
        qs = qs.filter(payment_status__in=[v for v in _clean(payment_status).split(",") if v])

    return _apply_datetime_range_filter(qs, field="confirmed_at", date=date, date_from=date_from, date_to=date_to)


def get_invoices_report_stats(queryset: QuerySet) -> dict:
    return queryset.aggregate(
        total_invoices     = Count("id"),
        total_invoices_cash = Coalesce(Sum("grand_total"), Decimal("0")),
    )


def get_invoices_report_stats_all_time() -> dict:
    """
    No-filter case — reads the pre-synced CashFlow total instead of scanning
    the full invoice history. Count stays a live .count() (cheap regardless
    of table size, same reasoning already applied to the dashboard's
    total_number_of_invoices).
    """
    cf = CashFlow.get_instance()
    return {
        "total_invoices": Invoice.objects.filter(
            is_deleted=False, is_data_entry=False,
        ).exclude(status=Invoice.Status.DRAFT).count(),
        "total_invoices_cash": cf.total_invoice_revenue,
    }


# ---------------------------------------------------------------------------
# Cash collected report
# ---------------------------------------------------------------------------

def get_cash_collected_report_queryset(
    *,
    date      : str = None,
    date_from : str = None,
    date_to   : str = None,
    sales_man_id           : str = None,
    sales_man_link_name_id : str = None,
) -> QuerySet:
    """
    All payment collections (any method) — money that actually came in.
    Filtered by payment_date. sales_man_id/sales_man_link_name_id scope to
    the invoice's customer (invoice__customer__...), combining with the date
    filters via AND — same reasoning as get_invoices_report_queryset.
    """
    # "-id" tiebreaker: a single-day filter makes every row tie on payment_date,
    # and an unstable order can repeat/skip rows across pages on Postgres.
    qs = Payment.objects.filter(
        is_deleted=False, amount__gt=0,
    ).select_related("invoice__customer").order_by("-payment_date", "-id")

    if _clean(date):
        qs = qs.filter(payment_date=_clean(date))
    if _clean(date_from):
        qs = qs.filter(payment_date__gte=_clean(date_from))
    if _clean(date_to):
        qs = qs.filter(payment_date__lte=_clean(date_to))
    if _clean(sales_man_id):
        qs = qs.filter(invoice__customer__sales_man_id=_clean(sales_man_id))
    if _clean(sales_man_link_name_id):
        qs = qs.filter(invoice__customer__sales_man_link_name_id=_clean(sales_man_link_name_id))

    return qs


def get_cash_collected_report_stats(queryset: QuerySet) -> dict:
    return queryset.aggregate(
        total_payments        = Count("id"),
        total_cash_collected  = Coalesce(Sum("amount"), Decimal("0")),
    )


def get_cash_collected_report_stats_all_time() -> dict:
    """No-filter case — reads the pre-synced CashFlow total (payments received)."""
    cf = CashFlow.get_instance()
    return {
        "total_payments": Payment.objects.filter(is_deleted=False, amount__gt=0).count(),
        "total_cash_collected": cf.total_invoices_cash,
    }


# ---------------------------------------------------------------------------
# Expenses report
# ---------------------------------------------------------------------------

def get_expenses_report_queryset(
    *,
    date      : str = None,
    date_from : str = None,
    date_to   : str = None,
) -> QuerySet:
    """
    All non-deleted expenses, filtered by expense_date.
    """
    qs = Expense.objects.filter(is_deleted=False).select_related("category").order_by("-expense_date")

    if _clean(date):
        qs = qs.filter(expense_date=_clean(date))
    if _clean(date_from):
        qs = qs.filter(expense_date__gte=_clean(date_from))
    if _clean(date_to):
        qs = qs.filter(expense_date__lte=_clean(date_to))

    return qs


def get_expenses_report_stats(queryset: QuerySet) -> dict:
    return queryset.aggregate(
        total_expenses      = Count("id"),
        total_expenses_cash = Coalesce(Sum("amount"), Decimal("0")),
    )


def get_expenses_report_stats_all_time() -> dict:
    """No-filter case — reads the pre-synced CashFlow total."""
    cf = CashFlow.get_instance()
    return {
        "total_expenses": Expense.objects.filter(is_deleted=False).count(),
        "total_expenses_cash": cf.total_expenses_amount,
    }


# ---------------------------------------------------------------------------
# Settlement report — invoices whose remaining balance was written off
# ---------------------------------------------------------------------------

def get_settlement_report_queryset(
    *,
    date      : str = None,
    date_from : str = None,
    date_to   : str = None,
) -> QuerySet:
    """
    One row per invoice settlement (billing.InvoiceSettlement), newest first,
    filtered by settled_date — a plain DateField, so it's filtered directly
    (indexed, no __date cast). select_related covers every field the item
    serializer reads (bill number, customer name, who settled) — a page is a
    fixed handful of queries regardless of its size.
    """
    qs = (
        InvoiceSettlement.objects.filter(invoice__is_deleted=False)
        .select_related("invoice__customer", "created_by")
        .order_by("-settled_date", "-id")
    )
    if _clean(date):
        qs = qs.filter(settled_date=_clean(date))
    if _clean(date_from):
        qs = qs.filter(settled_date__gte=_clean(date_from))
    if _clean(date_to):
        qs = qs.filter(settled_date__lte=_clean(date_to))
    return qs


def get_settlement_report_stats(queryset: QuerySet) -> dict:
    """One aggregate over the (date-bounded) filtered rows — the month's grand total when filtered to a month."""
    return queryset.order_by().aggregate(
        total_settlements       = Count("id"),
        total_settlement_amount = Coalesce(Sum("amount"), Decimal("0")),
    )


def get_settlement_report_stats_all_time() -> dict:
    """No-filter case — reads the pre-synced CashFlow total (O(1)); count mirrors the other reports' all-time count."""
    cf = CashFlow.get_instance()
    return {
        "total_settlements": InvoiceSettlement.objects.filter(invoice__is_deleted=False).count(),
        "total_settlement_amount": cf.total_settlement_writeoffs,
    }


# ---------------------------------------------------------------------------
# Lost inventory report
# ---------------------------------------------------------------------------

def get_lost_inventory_report_queryset(
    *,
    date      : str = None,
    date_from : str = None,
    date_to   : str = None,
) -> QuerySet:
    """
    Every product lost in a batch (LostInventoryItem), flattened to one row
    per product per batch. Filtered by the parent record's created_at date —
    LostInventoryItem itself has no date field.
    """
    qs = LostInventoryItem.objects.filter(record__is_deleted=False).select_related(
        "record", "product",
    ).order_by("-record__created_at")

    return _apply_datetime_range_filter(
        qs, field="record__created_at", date=date, date_from=date_from, date_to=date_to,
    )


def get_lost_inventory_report_stats(queryset: QuerySet) -> dict:
    agg = queryset.aggregate(
        total_lost_items      = Count("id"),
        total_lost_cash       = Coalesce(Sum("total_cost"), Decimal("0")),
        total_recovered_cash  = Coalesce(
            Sum(F("unit_cost") * F("found_quantity")), Decimal("0"),
            output_field=DecimalField(max_digits=18, decimal_places=4),
        ),
    )
    agg["net_lost_cash"] = agg["total_lost_cash"] - agg["total_recovered_cash"]
    return agg


def get_lost_inventory_report_stats_all_time() -> dict:
    """No-filter case — reads the pre-synced CashFlow totals (instant at any scale)."""
    cf = CashFlow.get_instance()
    total_lost      = cf.total_lost_inventory_worth
    total_recovered = cf.total_lost_inventory_recovered
    return {
        "total_lost_items"    : LostInventoryItem.objects.filter(record__is_deleted=False).count(),
        "total_lost_cash"     : total_lost,
        "total_recovered_cash": total_recovered,
        "net_lost_cash"       : total_lost - total_recovered,
    }


# ---------------------------------------------------------------------------
# Purchase returns report
# ---------------------------------------------------------------------------

def get_purchase_returns_report_queryset(
    *,
    date      : str = None,
    date_from : str = None,
    date_to   : str = None,
) -> QuerySet:
    """
    Accepted returns to suppliers, filtered by accepted_at. Pending returns
    are excluded — their financial fields are still 0 until acceptance.
    """
    qs = PurchaseReturn.objects.filter(
        is_deleted=False, status=PurchaseReturn.Status.ACCEPTED,
    ).select_related("order__supplier").order_by("-accepted_at")

    return _apply_datetime_range_filter(qs, field="accepted_at", date=date, date_from=date_from, date_to=date_to)


def get_purchase_returns_report_stats(queryset: QuerySet) -> dict:
    return queryset.aggregate(
        total_returns      = Count("id"),
        total_return_value = Coalesce(Sum("total_return_amount"), Decimal("0")),
        total_return_cogs  = Coalesce(Sum("total_return_gross"), Decimal("0")),
    )


def get_purchase_returns_report_stats_all_time() -> dict:
    """No-filter case — reads the pre-synced CashFlow totals."""
    cf = CashFlow.get_instance()
    return {
        "total_returns": PurchaseReturn.objects.filter(
            is_deleted=False, status=PurchaseReturn.Status.ACCEPTED,
        ).count(),
        "total_return_value": cf.total_purchase_returns_value,
        "total_return_cogs": cf.total_purchase_returns_cogs,
    }


# ---------------------------------------------------------------------------
# Customer returns report
# ---------------------------------------------------------------------------

def get_customer_returns_report_queryset(
    *,
    date      : str = None,
    date_from : str = None,
    date_to   : str = None,
    sales_man_id           : str = None,
    sales_man_link_name_id : str = None,
) -> QuerySet:
    """
    Accepted returns from customers, filtered by accepted_at. Pending returns
    are excluded — their financial fields are still 0 until acceptance.
    sales_man_id/sales_man_link_name_id scope via invoice__customer__... —
    also reused by get_profit_margin_report_stats for its net-of-returns
    figures, so pass the same two params there to keep both scoped together.
    """
    qs = Return.objects.filter(
        is_deleted=False, status=Return.Status.ACCEPTED,
    ).select_related("invoice__customer").order_by("-accepted_at")

    if _clean(sales_man_id):
        qs = qs.filter(invoice__customer__sales_man_id=_clean(sales_man_id))
    if _clean(sales_man_link_name_id):
        qs = qs.filter(invoice__customer__sales_man_link_name_id=_clean(sales_man_link_name_id))

    return _apply_datetime_range_filter(qs, field="accepted_at", date=date, date_from=date_from, date_to=date_to)


def get_customer_returns_report_stats(queryset: QuerySet) -> dict:
    return queryset.aggregate(
        total_returns      = Count("id"),
        total_return_value = Coalesce(Sum("total_return_amount"), Decimal("0")),
        total_return_cogs  = Coalesce(Sum("total_return_cogs"), Decimal("0")),
    )


def get_customer_returns_report_stats_all_time() -> dict:
    """No-filter case — reads the pre-synced CashFlow totals."""
    cf = CashFlow.get_instance()
    return {
        "total_returns": Return.objects.filter(
            is_deleted=False, status=Return.Status.ACCEPTED,
        ).count(),
        "total_return_value": cf.total_customer_returns_value,
        "total_return_cogs": cf.total_customer_returns_cogs,
    }


# ---------------------------------------------------------------------------
# Profit / margin report
# ---------------------------------------------------------------------------

def get_profit_margin_report_queryset(
    *,
    date      : str = None,
    date_from : str = None,
    date_to   : str = None,
    sales_man_id           : str = None,
    sales_man_link_name_id : str = None,
) -> QuerySet:
    """
    Non-draft invoices, filtered by confirmed_at. grand_total/total_cogs/
    gross_profit are stored per invoice, but NOT reduced by later returns —
    _recalculate_invoice_totals sums each item's ORIGINAL line_total/line_cogs
    regardless of returned_quantity, so these stay the historical "as sold"
    figures forever. get_profit_margin_report_stats() computes the net-of-
    returns figures separately, by subtracting accepted returns in the same
    date window — see that function's docstring.

    sales_man_id/sales_man_link_name_id must ALSO be passed to
    get_profit_margin_report_stats (which forwards them to the returns-side
    aggregate) — otherwise "gross" would be scoped to one sales man while
    "net" silently summed returns across everyone.
    """
    qs = Invoice.objects.filter(is_deleted=False, is_data_entry=False).exclude(
        status=Invoice.Status.DRAFT,
    ).select_related("customer").order_by("-confirmed_at")

    if _clean(sales_man_id):
        qs = qs.filter(customer__sales_man_id=_clean(sales_man_id))
    if _clean(sales_man_link_name_id):
        qs = qs.filter(customer__sales_man_link_name_id=_clean(sales_man_link_name_id))

    return _apply_datetime_range_filter(qs, field="confirmed_at", date=date, date_from=date_from, date_to=date_to)


def get_profit_margin_report_stats(
    queryset: QuerySet, *, date: str = None, date_from: str = None, date_to: str = None,
    sales_man_id: str = None, sales_man_link_name_id: str = None,
) -> dict:
    """
    Gross figures sum the filtered invoices directly (unaffected by returns,
    see get_profit_margin_report_queryset). Net figures additionally subtract
    every return ACCEPTED within the same date window — regardless of which
    invoice/period the original sale belongs to, matching how every other
    event in this app is recognized (at the moment it happens, not
    retroactively reallocated to an earlier period). sales_man_id/
    sales_man_link_name_id are forwarded to the returns-side query so gross
    and net stay scoped to the same customer set.
    """
    invoice_totals = queryset.aggregate(
        total_invoices     = Count("id"),
        total_revenue      = Coalesce(Sum("grand_total"), Decimal("0")),
        total_cogs         = Coalesce(Sum("total_cogs"), Decimal("0")),
        total_gross_profit = Coalesce(Sum("gross_profit"), Decimal("0")),
    )

    return_totals = get_customer_returns_report_queryset(
        date=date, date_from=date_from, date_to=date_to,
        sales_man_id=sales_man_id, sales_man_link_name_id=sales_man_link_name_id,
    ).aggregate(
        total_return_value = Coalesce(Sum("total_return_amount"), Decimal("0")),
        total_return_cogs  = Coalesce(Sum("total_return_cogs"), Decimal("0")),
    )

    # Deliberately NOT floored at 0, unlike every other gross field in this
    # app — a return accepted in this window can belong to a sale from an
    # EARLIER window (outside this date filter), so a narrow window with
    # returns but little/no matching revenue can legitimately show negative
    # net revenue/COGS/profit. Flooring here would silently hide that a
    # window was a net loss, which defeats the entire point of this fix.
    net_revenue = invoice_totals["total_revenue"] - return_totals["total_return_value"]
    net_cogs    = invoice_totals["total_cogs"] - return_totals["total_return_cogs"]

    return {
        **invoice_totals,
        "net_revenue"      : net_revenue,
        "net_cogs"         : net_cogs,
        "net_gross_profit" : net_revenue - net_cogs,
    }


def get_profit_margin_report_stats_all_time() -> dict:
    """No-filter case — reads the pre-synced CashFlow totals."""
    cf = CashFlow.get_instance()
    net_revenue = max(Decimal("0"), cf.total_invoice_revenue - cf.total_customer_returns_value)
    net_cogs    = max(Decimal("0"), cf.total_invoice_cogs - cf.total_customer_returns_cogs)
    return {
        "total_invoices": Invoice.objects.filter(
            is_deleted=False, is_data_entry=False,
        ).exclude(status=Invoice.Status.DRAFT).count(),
        "total_revenue": cf.total_invoice_revenue,
        "total_cogs": cf.total_invoice_cogs,
        "total_gross_profit": cf.total_gross_profit,
        "net_revenue": net_revenue,
        "net_cogs": net_cogs,
        "net_gross_profit": net_revenue - net_cogs,
    }


# ---------------------------------------------------------------------------
# Inventory valuation report — live snapshot, no date filtering
# ---------------------------------------------------------------------------

def get_inventory_valuation_report_data(*, search: str = None) -> list[dict]:
    """
    One row per product currently in stock. Point-in-time — no date filter
    applies.

    Two DELIBERATELY different cost figures, for two different questions
    (decided 2026-09-14 after the first version of this fix made total_value
    a WAC-derived figure and broke the Balance Sheet's reconciliation — see
    accounting.selectors._assemble_balance_sheet):
      - avg_unit_cost: read directly off Inventory.avg_unit_cost — a stored
        moving-average, updated ONLY by real purchases (purchases.services.
        sync_inventory(unit_cost=...)), frozen through returns and lost/found
        adjustments. Answers "what do we usually pay for this" — see
        Inventory.avg_unit_cost's docstring for the return-immunity fix.
      - total_value: the TRUE live FIFO valuation, walked fresh from every
        remaining purchase batch's real remaining_quantity * its own real
        cost. Answers "what is this stock actually worth right now" and MUST
        stay on the same FIFO basis profits/accounting use for COGS-at-sale
        (FIFOLedger), or the Balance Sheet's asset side and its
        retained-earnings side silently drift out of reconciliation whenever
        a product's average and true FIFO cost differ.
    These two numbers can legitimately disagree (avg_unit_cost * quantity_on_hand
    != total_value) whenever a product's true remaining-batch cost has moved
    away from its frozen average — that's expected, not a bug.

    Fetches every product's batches in ONE bulk query instead of one query
    per product — 2 queries total regardless of catalog size.
    """
    inventory_qs = Inventory.objects.filter(quantity__gt=0).select_related(
        "product", "product__category",
    ).order_by("product__name")

    if _clean(search):
        inventory_qs = inventory_qs.filter(search_q(_clean(search), "product__name", "product__code"))

    inventories = list(inventory_qs)
    product_ids = [inv.product_id for inv in inventories]

    batches_by_product = {}
    batches = PurchaseItem.objects.filter(
        product_id__in=product_ids,
        is_deleted=False,
        order__status=PurchaseOrder.Status.CONFIRMED,
        remaining_quantity__gt=0,
    ).order_by("product_id", "order__confirmed_at")
    for batch in batches:
        batches_by_product.setdefault(batch.product_id, []).append(batch)

    rows = []
    for inv in inventories:
        total_value = Decimal("0")
        for batch in batches_by_product.get(inv.product_id, []):
            unit_cost = batch.total_price / batch.quantity if batch.quantity else batch.unit_price
            total_value += batch.remaining_quantity * unit_cost

        rows.append({
            "product_id": inv.product_id,
            "product_name": inv.product.name,
            "product_code": inv.product.code,
            "category_name": inv.product.category.name,
            "quantity_on_hand": inv.quantity,
            "avg_unit_cost": inv.avg_unit_cost,
            "total_value": total_value,
        })

    return rows


def get_inventory_valuation_report_stats(rows: list) -> dict:
    return {
        "total_products":         len(rows),
        "total_quantity_on_hand": sum((r["quantity_on_hand"] for r in rows), 0),
        "total_inventory_value":  sum((r["total_value"] for r in rows), Decimal("0")),
    }


# ---------------------------------------------------------------------------
# Sales Tax report — Input Tax (purchases) side
# ---------------------------------------------------------------------------

def get_input_tax_report_queryset(
    *,
    date      : str = None,
    date_from : str = None,
    date_to   : str = None,
) -> QuerySet:
    """
    Confirmed, non-data-entry purchase orders, filtered by confirmed_at.
    gst_total/wht_total are already stored per order (same numbers taxes.
    services.sync_purchase_tax uses), so no per-item aggregation is needed.
    """
    qs = PurchaseOrder.objects.filter(
        is_deleted=False, is_data_entry=False, status="confirmed",
    ).select_related("supplier").order_by("-confirmed_at")

    return _apply_datetime_range_filter(qs, field="confirmed_at", date=date, date_from=date_from, date_to=date_to)


def get_input_tax_report_stats(queryset: QuerySet) -> dict:
    agg = queryset.aggregate(
        total_orders          = Count("id"),
        total_input_tax_paid  = Coalesce(Sum("gst_total"), Decimal("0")),
        total_wht_withheld    = Coalesce(Sum("wht_total"), Decimal("0")),
    )
    return agg


def get_input_tax_report_stats_all_time() -> dict:
    """No-filter case — reads the pre-synced TaxFlow totals."""
    from taxes.models import TaxFlow
    tf = TaxFlow.get_instance()
    return {
        "total_orders": PurchaseOrder.objects.filter(
            is_deleted=False, is_data_entry=False, status="confirmed",
        ).count(),
        "total_input_tax_paid": tf.total_input_tax_paid,
        "total_wht_withheld"  : tf.total_wht_withheld_from_suppliers,
    }


# ---------------------------------------------------------------------------
# Sales Tax report — Output Tax (invoices) side
# ---------------------------------------------------------------------------

def get_output_tax_report_queryset(
    *,
    date      : str = None,
    date_from : str = None,
    date_to   : str = None,
) -> QuerySet:
    """
    Confirmed, non-data-entry, non-draft invoices, filtered by confirmed_at.
    gst_total/wht_total are already stored per invoice (same numbers taxes.
    services.sync_invoice_tax uses), so no per-item aggregation is needed.
    """
    qs = Invoice.objects.filter(is_deleted=False, is_data_entry=False).exclude(
        status=Invoice.Status.DRAFT,
    ).select_related("customer").order_by("-confirmed_at")

    return _apply_datetime_range_filter(qs, field="confirmed_at", date=date, date_from=date_from, date_to=date_to)


def get_output_tax_report_stats(queryset: QuerySet) -> dict:
    agg = queryset.aggregate(
        total_invoices              = Count("id"),
        total_output_tax_collected  = Coalesce(Sum("gst_total"), Decimal("0")),
        total_wht_withheld          = Coalesce(Sum("wht_total"), Decimal("0")),
    )
    return agg


def get_output_tax_report_stats_all_time() -> dict:
    """No-filter case — reads the pre-synced TaxFlow totals."""
    from taxes.models import TaxFlow
    tf = TaxFlow.get_instance()
    return {
        "total_invoices": Invoice.objects.filter(
            is_deleted=False, is_data_entry=False,
        ).exclude(status=Invoice.Status.DRAFT).count(),
        "total_output_tax_collected": tf.total_output_tax_collected,
        "total_wht_withheld"        : tf.total_wht_withheld_by_customers,
    }


# ---------------------------------------------------------------------------
# Shared helper — translates YYYY-MM-DD date filters into YYYY-MM period
# bounds, for reports whose source model is keyed by a period string
# (MonthlyProfit, AssetValuationEntry) instead of a real date field.
# ---------------------------------------------------------------------------

def _period_bounds_from_dates(*, date: str = None, date_from: str = None, date_to: str = None) -> tuple:
    if _clean(date):
        p = _clean(date)[:7]
        return p, p
    lo = _clean(date_from)[:7] if _clean(date_from) else None
    hi = _clean(date_to)[:7] if _clean(date_to) else None
    return lo, hi


# ---------------------------------------------------------------------------
# Recurring expenses report
# ---------------------------------------------------------------------------

def get_recurring_expenses_report_queryset(
    *,
    date      : str = None,
    date_from : str = None,
    date_to   : str = None,
) -> QuerySet:
    """
    Every recurring expense assignment — the underlying transactions behind
    the Monthly Breakdown page's per-period totals. Filtered by assigned_at,
    the date each due bill was actually posted.
    """
    from recurring_expenses.models import RecurringExpenseAssignment

    qs = RecurringExpenseAssignment.objects.filter(is_deleted=False).select_related(
        "category",
    ).order_by("-assigned_at")

    return _apply_datetime_range_filter(qs, field="assigned_at", date=date, date_from=date_from, date_to=date_to)


def get_recurring_expenses_report_stats(queryset: QuerySet) -> dict:
    agg = queryset.aggregate(
        total_assignments      = Count("id"),
        total_assigned_amount  = Coalesce(Sum("amount"), Decimal("0")),
        total_paid_amount      = Coalesce(Sum("amount_paid"), Decimal("0")),
    )
    agg["total_pending_amount"] = max(Decimal("0"), agg["total_assigned_amount"] - agg["total_paid_amount"])
    return agg


def get_recurring_expenses_report_stats_all_time() -> dict:
    """No-filter case — reads the pre-synced RecurringExpenseFlow totals."""
    from recurring_expenses.models import RecurringExpenseAssignment, RecurringExpenseFlow

    ref = RecurringExpenseFlow.get_instance()
    return {
        "total_assignments"     : RecurringExpenseAssignment.objects.filter(is_deleted=False).count(),
        "total_assigned_amount" : ref.total_assigned_amount,
        "total_paid_amount"     : ref.total_paid_amount,
        "total_pending_amount"  : ref.total_pending_amount,
    }


# ---------------------------------------------------------------------------
# Net profit report — the real counterpart to Profit Margin Report
# ---------------------------------------------------------------------------

def get_net_profit_report_queryset(
    *,
    date      : str = None,
    date_from : str = None,
    date_to   : str = None,
) -> QuerySet:
    """
    One row per FINALIZED month (profits.MonthlyProfit) — never the current,
    still-open month. Filtered by period, translated from the date/
    date_from/date_to query params (YYYY-MM-DD -> YYYY-MM) since
    MonthlyProfit is keyed by period, not a literal date field.
    """
    from profits.models import MonthlyProfit
    from profits.services import catch_up_monthly_profits

    catch_up_monthly_profits()

    qs = MonthlyProfit.objects.order_by("-period")
    lo, hi = _period_bounds_from_dates(date=date, date_from=date_from, date_to=date_to)
    if lo:
        qs = qs.filter(period__gte=lo)
    if hi:
        qs = qs.filter(period__lte=hi)
    return qs


def get_net_profit_report_stats(queryset: QuerySet) -> dict:
    return queryset.aggregate(
        total_months            = Count("id"),
        total_gross_profit      = Coalesce(Sum("gross_profit"), Decimal("0")),
        total_net_gross_profit  = Coalesce(Sum("net_gross_profit"), Decimal("0")),
        total_net_profit        = Coalesce(Sum("net_profit"), Decimal("0")),
        total_investor_share    = Coalesce(Sum("total_investor_share_amount"), Decimal("0")),
        total_owner_share       = Coalesce(Sum("owner_share_amount"), Decimal("0")),
    )


def get_net_profit_report_stats_all_time() -> dict:
    """No-filter case — reads the pre-synced ProfitFlow totals, O(1)."""
    from profits.models import MonthlyProfit, ProfitFlow
    from profits.services import catch_up_monthly_profits

    catch_up_monthly_profits()
    pf = ProfitFlow.get_instance()
    return {
        "total_months"           : MonthlyProfit.objects.count(),
        "total_gross_profit"     : pf.total_gross_profit,
        "total_net_gross_profit" : pf.total_net_gross_profit,
        "total_net_profit"       : pf.total_net_profit,
        "total_investor_share"   : pf.total_investor_profit_share,
        "total_owner_share"      : pf.total_owner_profit_share,
    }


# ---------------------------------------------------------------------------
# Asset depreciation report
# ---------------------------------------------------------------------------

def get_asset_depreciation_report_queryset(
    *,
    date      : str = None,
    date_from : str = None,
    date_to   : str = None,
) -> QuerySet:
    """
    One row per depreciation posting (assets.AssetValuationEntry,
    entry_type=depreciation) across every asset. Filtered by period,
    translated from date/date_from/date_to — the period the depreciation
    applies to, not the day it happened to be computed.
    """
    from assets.models import AssetValuationEntry
    from assets.selectors import get_asset_stats

    get_asset_stats()  # make sure catch-up has posted every due entry first

    qs = AssetValuationEntry.objects.filter(
        entry_type=AssetValuationEntry.EntryType.DEPRECIATION,
    ).select_related("asset", "asset__category").order_by("-period", "-created_at")

    lo, hi = _period_bounds_from_dates(date=date, date_from=date_from, date_to=date_to)
    if lo:
        qs = qs.filter(period__gte=lo)
    if hi:
        qs = qs.filter(period__lte=hi)
    return qs


def get_asset_depreciation_report_stats(queryset: QuerySet) -> dict:
    agg = queryset.aggregate(
        total_entries      = Count("id"),
        total_depreciation = Coalesce(Sum("amount"), Decimal("0")),
    )
    agg["total_depreciation"] = abs(agg["total_depreciation"])  # stored negative on each entry
    return agg


def get_asset_depreciation_report_stats_all_time() -> dict:
    """No-filter case — reads the pre-synced AssetFlow total, O(1)."""
    from assets.models import AssetFlow, AssetValuationEntry
    from assets.selectors import get_asset_stats

    get_asset_stats()
    af = AssetFlow.get_instance()
    return {
        "total_entries"      : AssetValuationEntry.objects.filter(
            entry_type=AssetValuationEntry.EntryType.DEPRECIATION,
        ).count(),
        "total_depreciation" : af.total_accumulated_depreciation,
    }


# ---------------------------------------------------------------------------
# Stock Movement report — quantities only (purchased/purchase-returned/
# sold/sale-returned), per product and all-time. Unlike every other report
# above, there's no single source queryset — this groups across FOUR
# source tables (PurchaseItem, PurchaseReturnItem, InvoiceItem, ReturnItem),
# so it can't reuse the queryset/stats(queryset) pattern directly.
# ---------------------------------------------------------------------------

def _stock_movement_date_filter(qs, *, field: str, date: str = None, date_from: str = None, date_to: str = None) -> QuerySet:
    return _apply_datetime_range_filter(qs, field=field, date=date, date_from=date_from, date_to=date_to)


def _stock_movement_totals_by_product(
    *, date: str = None, date_from: str = None, date_to: str = None, search: str = None,
    sales_man_id: str = None, sales_man_link_name_id: str = None,
) -> dict:
    """
    {product_id: {"total_purchased": x, "total_purchase_returned": x,
    "total_sold": x, "total_sale_returned": x, "total_lost": x,
    "total_found": x}} for every product with ANY movement in the given
    window. Only called when a filter is actually applied — the no-filter
    case reads ProductStockMovement directly instead (O(1) per row, see
    get_stock_movement_report_rows).

    `search`, when given, narrows every one of the 6 source queries to only
    the matching products BEFORE aggregating (via an indexed `search_q`
    lookup on Product name/code, same trigram index the rows path already
    relies on) — so a search-scoped call stays fast and bounded by the
    (typically tiny) matching-product set, never by total table size, and
    "total X" in the response only ever sums the products actually shown.
    """
    zero = 0
    totals = {}

    # Sales-man scoping only exists on the two customer-facing sources (sold /
    # sale-returned). When it is set, the other four sources (purchases,
    # purchase returns, lost, found) have no sales man and are not queried at
    # all (.none() issues no SQL) — their columns are 0 for a scoped view.
    scoped = bool(_clean(sales_man_id) or _clean(sales_man_link_name_id))

    product_ids = None
    if _clean(search):
        from purchases.models import Product
        product_ids = list(Product.objects.filter(search_q(_clean(search), "name", "code")).values_list("id", flat=True))
        if not product_ids:
            return {}

    def _add(product_id, field, amount):
        row = totals.setdefault(product_id, {
            "total_purchased": 0, "total_purchase_returned": 0,
            "total_sold": 0, "total_sale_returned": 0,
            "total_lost": 0, "total_found": 0,
        })
        row[field] += amount

    # NOT excluding order__is_data_entry here (unlike the sold/sale_returned
    # queries below) — a data-entry opening-stock order moves REAL physical
    # inventory (Inventory.quantity incremented, ProductStockMovement
    # updated via _adjust_stock_movement — see purchases.services.
    # create_opening_stock_order), so it must count as "purchased" here too,
    # exactly like the no-filter path (which reads ProductStockMovement
    # directly and already includes it). Excluding it here was the bug:
    # date-filtered totals silently dropped opening-stock purchases that
    # the unfiltered totals correctly showed.
    purchased_qs = PurchaseItem.objects.filter(
        is_deleted=False, order__is_deleted=False, order__status="confirmed",
    )
    if product_ids is not None:
        purchased_qs = purchased_qs.filter(product_id__in=product_ids)
    purchased_qs = _stock_movement_date_filter(
        purchased_qs, field="order__confirmed_at", date=date, date_from=date_from, date_to=date_to,
    )
    if scoped:
        purchased_qs = purchased_qs.none()
    for row in purchased_qs.values("product_id").annotate(total=Coalesce(Sum("quantity"), zero)):
        _add(row["product_id"], "total_purchased", row["total"])

    from purchases.models import PurchaseReturnItem
    purchase_returned_qs = PurchaseReturnItem.objects.filter(
        return_record__is_deleted=False, return_record__status="accepted",
    )
    if product_ids is not None:
        purchase_returned_qs = purchase_returned_qs.filter(purchase_item__product_id__in=product_ids)
    purchase_returned_qs = _stock_movement_date_filter(
        purchase_returned_qs, field="return_record__accepted_at", date=date, date_from=date_from, date_to=date_to,
    )
    if scoped:
        purchase_returned_qs = purchase_returned_qs.none()
    for row in purchase_returned_qs.values("purchase_item__product_id").annotate(total=Coalesce(Sum("quantity"), zero)):
        _add(row["purchase_item__product_id"], "total_purchase_returned", row["total"])

    from billing.models import InvoiceItem, ReturnItem
    sold_qs = InvoiceItem.objects.filter(
        invoice__is_deleted=False, invoice__is_data_entry=False,
    ).exclude(invoice__status="draft")
    if product_ids is not None:
        sold_qs = sold_qs.filter(product_id__in=product_ids)
    if _clean(sales_man_id):
        sold_qs = sold_qs.filter(invoice__customer__sales_man_id=_clean(sales_man_id))
    if _clean(sales_man_link_name_id):
        sold_qs = sold_qs.filter(invoice__customer__sales_man_link_name_id=_clean(sales_man_link_name_id))
    sold_qs = _stock_movement_date_filter(
        sold_qs, field="invoice__confirmed_at", date=date, date_from=date_from, date_to=date_to,
    )
    for row in sold_qs.values("product_id").annotate(total=Coalesce(Sum("quantity"), zero)):
        _add(row["product_id"], "total_sold", row["total"])

    sale_returned_qs = ReturnItem.objects.filter(
        return_record__is_deleted=False, return_record__status="accepted",
        invoice_item__invoice__is_data_entry=False,
    )
    if product_ids is not None:
        sale_returned_qs = sale_returned_qs.filter(invoice_item__product_id__in=product_ids)
    if _clean(sales_man_id):
        sale_returned_qs = sale_returned_qs.filter(invoice_item__invoice__customer__sales_man_id=_clean(sales_man_id))
    if _clean(sales_man_link_name_id):
        sale_returned_qs = sale_returned_qs.filter(
            invoice_item__invoice__customer__sales_man_link_name_id=_clean(sales_man_link_name_id),
        )
    sale_returned_qs = _stock_movement_date_filter(
        sale_returned_qs, field="return_record__accepted_at", date=date, date_from=date_from, date_to=date_to,
    )
    for row in sale_returned_qs.values("invoice_item__product_id").annotate(total=Coalesce(Sum("quantity"), zero)):
        _add(row["invoice_item__product_id"], "total_sale_returned", row["total"])

    from purchases.models import LostInventoryItem, LostInventoryRecovery
    lost_qs = LostInventoryItem.objects.filter(record__is_deleted=False)
    if product_ids is not None:
        lost_qs = lost_qs.filter(product_id__in=product_ids)
    lost_qs = _stock_movement_date_filter(
        lost_qs, field="record__created_at", date=date, date_from=date_from, date_to=date_to,
    )
    if scoped:
        lost_qs = lost_qs.none()
    for row in lost_qs.values("product_id").annotate(total=Coalesce(Sum("quantity"), zero)):
        _add(row["product_id"], "total_lost", row["total"])

    # recovered_at is a plain DateField (not DateTimeField) — no __date
    # transform needed/supported, unlike the other four *_date_filter calls.
    found_qs = LostInventoryRecovery.objects.all()
    if product_ids is not None:
        found_qs = found_qs.filter(lost_item__product_id__in=product_ids)
    if _clean(date):
        found_qs = found_qs.filter(recovered_at=_clean(date))
    if _clean(date_from):
        found_qs = found_qs.filter(recovered_at__gte=_clean(date_from))
    if _clean(date_to):
        found_qs = found_qs.filter(recovered_at__lte=_clean(date_to))
    if scoped:
        found_qs = found_qs.none()
    for row in found_qs.values("lost_item__product_id").annotate(total=Coalesce(Sum("quantity"), zero)):
        _add(row["lost_item__product_id"], "total_found", row["total"])

    return totals


def get_stock_movement_report_stats(rows: list) -> dict:
    """
    Sums the SAME already-fetched row list the response returns — zero
    extra queries (matches get_inventory_valuation_report_stats's
    convention). Used to independently re-run the full 6-table aggregation
    a second time (once for rows, once for stats), which both doubled the
    query count AND could disagree with the row list's search scope —
    fixed by deriving stats from rows directly, so they can never diverge.
    """
    return _stock_movement_stats_from_totals({
        r["product_id"]: r for r in rows
    })


def get_stock_movement_report_stats_all_time() -> dict:
    """No-filter case — reads the pre-synced StockMovementFlow totals, O(1)."""
    from purchases.models import StockMovementFlow

    flow = StockMovementFlow.get_instance()
    return {
        "total_purchased"         : flow.total_purchased,
        "total_purchase_returned" : flow.total_purchase_returned,
        "total_sold"               : flow.total_sold,
        "total_sale_returned"      : flow.total_sale_returned,
        "total_lost"                : flow.total_lost,
        "total_found"               : flow.total_found,
    }


def get_stock_movement_report_rows(
    *,
    date      : str = None,
    date_from : str = None,
    date_to   : str = None,
    search    : str = None,
    sales_man_id           : str = None,
    sales_man_link_name_id : str = None,
) -> list:
    """
    One row per product with at least one nonzero movement in scope.
    A sales man / link name filter forces the live path and scopes ONLY
    sold/sale-returned (the other four columns are 0 — see
    _stock_movement_totals_by_product).
    No filter -> reads ProductStockMovement directly (O(1) per row, bounded
    by today's product count — same exception Inventory Valuation uses).
    Any date filter -> live aggregation for that window (see above).
    `search` matches product name or code, applied either way.
    """
    from purchases.models import Product, ProductStockMovement

    has_date_filter = bool(_clean(date) or _clean(date_from) or _clean(date_to))
    has_sales_man_filter = bool(_clean(sales_man_id) or _clean(sales_man_link_name_id))

    if not has_date_filter and not has_sales_man_filter:
        qs = ProductStockMovement.objects.select_related("product").filter(
            Q(total_purchased__gt=0) | Q(total_purchase_returned__gt=0) |
            Q(total_sold__gt=0) | Q(total_sale_returned__gt=0) |
            Q(total_lost__gt=0) | Q(total_found__gt=0)
        )
        if _clean(search):
            qs = qs.filter(search_q(_clean(search), "product__name", "product__code"))
        qs = qs.order_by("product__name")
        return [
            {
                "product_id"              : row.product_id,
                "product_name"            : row.product.name,
                "product_code"            : row.product.code,
                "total_purchased"         : row.total_purchased,
                "total_purchase_returned" : row.total_purchase_returned,
                "total_sold"               : row.total_sold,
                "total_sale_returned"      : row.total_sale_returned,
                "total_lost"               : row.total_lost,
                "total_found"              : row.total_found,
            }
            for row in qs
        ]

    totals = _stock_movement_totals_by_product(
        date=date, date_from=date_from, date_to=date_to, search=search,
        sales_man_id=sales_man_id, sales_man_link_name_id=sales_man_link_name_id,
    )
    return _stock_movement_rows_from_totals(totals)


def _stock_movement_rows_from_totals(totals: dict) -> list:
    """Product name/code lookup for an already-computed totals dict — `totals`
    is expected to already be search-scoped (see _stock_movement_totals_by_product's
    `search` param), so this does no further filtering, just enrichment + ordering."""
    from purchases.models import Product

    if not totals:
        return []

    products = Product.objects.filter(id__in=totals.keys()).order_by("name")
    return [
        {
            "product_id"              : p.id,
            "product_name"            : p.name,
            "product_code"            : p.code,
            "total_purchased"         : totals[p.id]["total_purchased"],
            "total_purchase_returned" : totals[p.id]["total_purchase_returned"],
            "total_sold"               : totals[p.id]["total_sold"],
            "total_sale_returned"      : totals[p.id]["total_sale_returned"],
            "total_lost"               : totals[p.id]["total_lost"],
            "total_found"              : totals[p.id]["total_found"],
        }
        for p in products
    ]


def _stock_movement_stats_from_totals(totals: dict) -> dict:
    stats = {
        "total_purchased": 0, "total_purchase_returned": 0,
        "total_sold": 0, "total_sale_returned": 0,
        "total_lost": 0, "total_found": 0,
    }
    for row in totals.values():
        for key in stats:
            stats[key] += row[key]
    return stats




# ---------------------------------------------------------------------------
# Daily Summary report
# ---------------------------------------------------------------------------

_ZERO = Decimal("0")


def _money(value) -> Decimal:
    return value if value is not None else _ZERO


_STOCK_TOTAL_KEYS = (
    "stock_units_out", "stock_value_out", "stock_products_count",
    "stock_returned_today_units", "stock_returned_today_value",
    "stock_returned_prev_units", "stock_returned_prev_value",
)
_MONEY_4DP = Decimal("0.0001")


def _zero_stock_totals() -> dict:
    return {
        "stock_units_out": 0, "stock_value_out": _ZERO, "stock_products_count": 0,
        "stock_returned_today_units": 0, "stock_returned_today_value": _ZERO,
        "stock_returned_prev_units": 0, "stock_returned_prev_value": _ZERO,
    }


def _stock_row(product_id, name, code) -> dict:
    return {
        "product_id": product_id, "product_name": name, "product_code": code,
        "units_out": 0, "value_out": _ZERO,
        "returned_today_units": 0, "returned_today_value": _ZERO,
        "returned_prev_units": 0, "returned_prev_value": _ZERO,
    }


def compute_range_stock(start: datetime.date, end: datetime.date, **scope) -> dict:
    """
    {day: {"totals": {stock_*...}, "products": [row, ...]}} for EVERY local day
    in [start, end], from live data, in a fixed 2 grouped queries however many
    days the range spans (invoice lines out, return items back). Rows are
    sorted (-units_out, product_id) — the same order the stored table is read in.

    OUT   — lines of invoices confirmed that day. The invoice set is the
            Invoices report's own queryset (no drafts, no data-entry, no
            deleted), so it ties to the headers. Quantity is the full invoiced
            quantity, never net of later returns.
    BACK  — items of returns accepted that day, from the Customer Returns
            report's own queryset (pending returns excluded), so units tie to
            the Returns header. "Today's" = the returned invoice was itself
            confirmed on the same local day; everything else is "previous".

    Values = quantity x billed price (line_gross), before tax, scaled by the
    invoice-level discount — exactly calculate_return_line_total's basis
    (billing.utils.invoice_discount_factor), so a full return of a line equals
    its out value. Net stock out today = units_out - returned_today_units
    (derived at read time, not stored).

    Cost: O(lines/items of the range) in the database (GROUP BY day, product);
    index-served by the invoices'/returns' confirmed_at/accepted_at ranges and
    the lines' invoice/return FK indexes. Python only merges the grouped rows
    (one per product per day).
    """
    from billing.models import InvoiceItem, ReturnItem

    start_iso, end_iso = start.isoformat(), end.isoformat()
    out, day = {}, start
    while day <= end:
        out[day] = {"totals": _zero_stock_totals(), "products": {}}
        day += datetime.timedelta(days=1)

    def entry(d, product_id, name, code):
        products = out[d]["products"]
        if product_id not in products:
            products[product_id] = _stock_row(product_id, name, code)
        return products[product_id]

    wide = DecimalField(max_digits=30, decimal_places=10)
    # factor = grand_total / (grand_total + discount) — billing.utils.invoice_discount_factor.
    # SQLite stores whole-number decimals as INTEGER, and INTEGER / INTEGER
    # truncates (900/1000 -> 0), so there the denominator is cast to REAL to force
    # real division; Postgres numeric / numeric is already exact and is left as-is.
    # grand_total >= 0 with discount > 0 guarantees a positive denominator (no
    # division by zero); anything else falls back to factor 1, like the helper.
    denominator = F("invoice__grand_total") + F("invoice__invoice_discount_amount")
    if connection.vendor == "sqlite":
        denominator = Cast(denominator, FloatField())
    discount_factor = Case(
        When(
            Q(invoice__invoice_discount_amount__gt=0, invoice__grand_total__gte=0),
            then=F("invoice__grand_total") / denominator,
        ),
        default=Value(Decimal("1")), output_field=wide,
    )
    value_expr = ExpressionWrapper(F("line_gross") * discount_factor, output_field=wide)

    invoices = get_invoices_report_queryset(date_from=start_iso, date_to=end_iso, **scope).order_by().values("pk")
    lines = (
        InvoiceItem.objects.filter(invoice__in=invoices)
        .annotate(day=TruncDate("invoice__confirmed_at"))
        .values("day", "product_id", "product__name", "product__code")
        .annotate(units=Sum("quantity"), value=Sum(value_expr))
    )
    for r in lines:
        row = entry(r["day"], r["product_id"], r["product__name"], r["product__code"])
        row["units_out"] = r["units"]
        row["value_out"] = _money(r["value"]).quantize(_MONEY_4DP)

    returns = get_customer_returns_report_queryset(date_from=start_iso, date_to=end_iso, **scope).order_by().values("pk")
    same_day = Q(inv_day=F("day"))
    items = (
        ReturnItem.objects.filter(return_record__in=returns)
        .annotate(
            day=TruncDate("return_record__accepted_at"),
            inv_day=TruncDate("return_record__invoice__confirmed_at"),
        )
        .values("day", "invoice_item__product_id", "invoice_item__product__name", "invoice_item__product__code")
        .annotate(
            units=Sum("quantity"), value=Sum("line_total"),
            today_units=Sum("quantity", filter=same_day), today_value=Sum("line_total", filter=same_day),
        )
    )
    for r in items:
        row = entry(r["day"], r["invoice_item__product_id"], r["invoice_item__product__name"], r["invoice_item__product__code"])
        today_units, today_value = r["today_units"] or 0, _money(r["today_value"])
        row["returned_today_units"], row["returned_today_value"] = today_units, today_value
        row["returned_prev_units"] = r["units"] - today_units
        row["returned_prev_value"] = _money(r["value"]) - today_value

    for d, data in out.items():
        rows = sorted(data["products"].values(), key=lambda x: (-x["units_out"], x["product_id"]))
        t = data["totals"]
        for row in rows:
            t["stock_units_out"] += row["units_out"]
            t["stock_value_out"] += row["value_out"]
            t["stock_products_count"] += 1 if row["units_out"] else 0
            t["stock_returned_today_units"] += row["returned_today_units"]
            t["stock_returned_today_value"] += row["returned_today_value"]
            t["stock_returned_prev_units"] += row["returned_prev_units"]
            t["stock_returned_prev_value"] += row["returned_prev_value"]
        data["products"] = rows
    return out


def _zero_figures(day: datetime.date) -> dict:
    return {
        "date": day,
        "total_invoices": 0, "total_invoices_amount": _ZERO,
        "total_payments": 0, "total_cash_collected": _ZERO,
        "advance_payments_count": 0, "advance_payments_amount": _ZERO,
        "cash_on_today_invoices": _ZERO, "cash_on_previous_invoices": _ZERO,
        "total_returns": 0, "total_returns_amount": _ZERO,
        "payment_methods": [],
        **_zero_stock_totals(),
        "stock_products": [],
    }


def compute_range_figures(start: datetime.date, end: datetime.date, **scope) -> dict:
    """
    {day: figures} for EVERY local calendar day in [start, end], from live
    data, in a fixed 6 grouped queries however many days the range spans
    (invoices, payments, returns, payment-method split, stock out, stock back). Days with no activity
    come back as zeros.

    This is the single implementation behind both the live "today" read and
    the freeze (reports.services), so a frozen day and its live preview can
    never differ. Reuses the existing report selectors for the three headline
    numbers, so these figures and the paginated lists under the headers are
    always filtered identically (invoices: confirmed_at, payments:
    payment_date, returns: accepted_at — all indexed; the range is applied as
    half-open bounds, the per-day grouping happens only on the rows that
    survive that index range).

    Cash buckets: total = advance + today's invoices + previous invoices.
      * advance  — an advance payment (paid on a draft, so no confirmation
        date to bucket it by), counted on the day it was received.
      * today's  — a non-advance payment on a real (non-data-entry) invoice
        confirmed on the same local day as the payment.
      * previous — everything else (the remainder), including payments on
        data-entry (opening-balance) invoices.
    """
    from billing.services import ADVANCE_PAYMENT_NOTE  # lazy: billing.services is heavy

    start_iso, end_iso = start.isoformat(), end.isoformat()
    out, day = {}, start
    while day <= end:
        out[day] = _zero_figures(day)
        day += datetime.timedelta(days=1)

    # --- invoices (confirmed_at) -------------------------------------------
    invoices = (
        get_invoices_report_queryset(date_from=start_iso, date_to=end_iso, **scope)
        .order_by().annotate(day=TruncDate("confirmed_at")).values("day")
        .annotate(n=Count("id"), total=Sum("grand_total"))
    )
    for row in invoices:
        f = out[row["day"]]
        f["total_invoices"], f["total_invoices_amount"] = row["n"], _money(row["total"])

    # --- payments (payment_date) -------------------------------------------
    payments_qs = get_cash_collected_report_queryset(date_from=start_iso, date_to=end_iso, **scope).order_by()
    is_advance = Q(note=ADVANCE_PAYMENT_NOTE)
    payments = (
        payments_qs.annotate(invoice_day=TruncDate("invoice__confirmed_at"))
        .values("payment_date")
        .annotate(
            n=Count("id"),
            total=Sum("amount"),
            advance_n=Count("id", filter=is_advance),
            advance_total=Sum("amount", filter=is_advance),
            today_total=Sum(
                "amount",
                filter=~is_advance & Q(invoice__is_data_entry=False, invoice_day=F("payment_date")),
            ),
        )
    )
    for row in payments:
        f = out[row["payment_date"]]
        total, adv, today_inv = _money(row["total"]), _money(row["advance_total"]), _money(row["today_total"])
        f["total_payments"], f["total_cash_collected"] = row["n"], total
        f["advance_payments_count"], f["advance_payments_amount"] = row["advance_n"], adv
        f["cash_on_today_invoices"] = today_inv
        f["cash_on_previous_invoices"] = total - adv - today_inv

    # --- returns (accepted_at) ---------------------------------------------
    returns = (
        get_customer_returns_report_queryset(date_from=start_iso, date_to=end_iso, **scope)
        .order_by().annotate(day=TruncDate("accepted_at")).values("day")
        .annotate(n=Count("id"), total=Sum("total_return_amount"))
    )
    for row in returns:
        f = out[row["day"]]
        f["total_returns"], f["total_returns_amount"] = row["n"], _money(row["total"])

    # --- payment-method split (only if any payment exists in the range) -----
    if any(f["total_payments"] for f in out.values()):
        split = (
            PaymentAllocation.objects.filter(
                source_model="billing.payment",
                source_id__in=payments_qs.values("pk"),
                direction=PaymentAllocation.Direction.INFLOW,
                is_deleted=False,
            )
            .annotate(day=Subquery(Payment.objects.filter(pk=OuterRef("source_id")).values("payment_date")[:1]))
            .values("day", "payment_method__name")
            .annotate(total=Sum("amount"))
            .order_by("day", "-total", "payment_method__name")
        )
        for row in split:
            out[row["day"]]["payment_methods"].append(
                {"name": row["payment_method__name"], "amount": str(row["total"])}
            )

    # --- stock out / back (2 more grouped queries) ---------------------------
    for d, stock in compute_range_stock(start, end, **scope).items():
        out[d].update(stock["totals"])
        out[d]["stock_products"] = stock["products"]

    return out


def _is_scoped(scope: dict) -> bool:
    """True when a sales_man_id / sales_man_link_name_id filter is actually set."""
    return any(_clean(v) for v in scope.values())


def compute_day_figures(day: datetime.date, **scope) -> dict:
    """One day's live figures — see compute_range_figures. 6 queries. `scope`
    (sales_man_id / sales_man_link_name_id) narrows every figure to those
    customers, with the same rule as the Invoices / Cash Collected reports."""
    return compute_range_figures(day, day, **scope)[day]


def get_last_frozen_daily_summary_date():
    """Latest frozen day, or None. One indexed query (unique date, DESC LIMIT 1)."""
    return DailySummary.objects.order_by("-date").values_list("date", flat=True).first()


_DAILY_SUMMARY_FIELDS = (
    "total_invoices", "total_invoices_amount", "total_payments", "total_cash_collected",
    "advance_payments_count", "advance_payments_amount", "cash_on_today_invoices",
    "cash_on_previous_invoices", "total_returns", "total_returns_amount", "payment_methods",
    *_STOCK_TOTAL_KEYS,
)
TOP_PRODUCTS_LIMIT = 10
_STOCK_ROW_FIELDS = (
    "product_id", "product_name", "product_code", "units_out", "value_out",
    "returned_today_units", "returned_today_value", "returned_prev_units", "returned_prev_value",
)


def get_daily_summary_stock_rows(day: datetime.date, **scope):
    """
    The day's per-product stock rows, ordered (-units_out, product_id).
    Frozen day -> a queryset over the stored DailySummaryProduct rows (indexed,
    paginated in the database). Today / not-yet-stored day -> a list computed
    live (O(distinct products that one day), paginated in Python). Both shapes
    expose the same attribute/key names, so one serializer serves both.
    """
    if _is_scoped(scope):  # stored rows are business-wide — a filtered view is always live
        return compute_range_stock(day, day, **scope)[day]["products"]
    if day < timezone.localdate():
        summary_id = DailySummary.objects.filter(date=day).values_list("pk", flat=True).first()
        if summary_id is not None:
            return DailySummaryProduct.objects.filter(summary_id=summary_id).order_by("-units_out", "product_id")
    return compute_range_stock(day, day)[day]["products"]


def get_daily_summary(day: datetime.date, **scope) -> dict:
    """
    Figures for `day` plus navigation/status metadata.

    Today                      -> computed live (the one deliberate non-O(1) read).
    Past day with a stored row -> that row, O(1), 1 query.
    Past day with no row yet   -> computed live (correct figures, just not yet
                                  frozen — e.g. a gap longer than one
                                  catch-up call's day cap).
    A sales man / link name filter (`scope`) always computes live: the stored
    rows are for the whole business and carry no per-salesman split, so a
    filtered closed day is not frozen (is_frozen False, is_filtered True).
    Caller validates START_DATE <= day <= today.
    """
    today = timezone.localdate()
    scoped = _is_scoped(scope)
    row = None
    if day < today and not scoped:
        row = DailySummary.objects.filter(date=day).first()

    if row is not None:
        figures = {f: getattr(row, f) for f in _DAILY_SUMMARY_FIELDS}
        figures["date"] = row.date
        figures["top_products"] = list(
            DailySummaryProduct.objects.filter(summary_id=row.pk)
            .order_by("-units_out", "product_id").values(*_STOCK_ROW_FIELDS)[:TOP_PRODUCTS_LIMIT]
        )
    else:
        figures = compute_day_figures(day, **scope)
        figures["top_products"] = figures["stock_products"][:TOP_PRODUCTS_LIMIT]
    figures["stock_net_units_out_today"] = figures["stock_units_out"] - figures["stock_returned_today_units"]

    figures["is_live"] = day == today
    figures["is_filtered"] = scoped
    figures["is_frozen"] = row is not None
    figures["net_outstanding_today_invoices"] = (
        figures["total_invoices_amount"] - figures["cash_on_today_invoices"]
    )
    figures["has_activity"] = bool(
        figures["total_invoices"] or figures["total_payments"] or figures["total_returns"]
    )
    prev_day = day - datetime.timedelta(days=1)
    next_day = day + datetime.timedelta(days=1)
    figures["prev_date"] = prev_day if prev_day >= DAILY_SUMMARY_START_DATE else None
    figures["next_date"] = next_day if next_day <= today else None
    figures["start_date"] = DAILY_SUMMARY_START_DATE
    return figures


def get_daily_summary_invoices_queryset(day: datetime.date, **scope) -> QuerySet:
    """
    The day's invoices (same set as the headers) with their payment state AS OF
    THE END OF THAT DAY, for the Daily Summary list only — so a bill that was
    unpaid on the 19th still reads "Unpaid" on the 19th after it is paid on the
    20th. Reads/derives only; nothing on Invoice or Payment is changed, and the
    live payment_status/remaining_amount fields (and every other report) are
    untouched.

    Mirrors billing.services._sync_invoice_payment_summary exactly, restricted
    to payments with payment_date <= day:
        outstanding = max(0, grand_total - cash_received - return_credits)
        paid    -> outstanding <= 0
        partial -> cash_received > 0 or return_credits > 0
        unpaid  -> otherwise
    The holder is also as of the end of that day, read from the handover
    history: whoever it was last handed to by then; if it only moved later,
    whoever it was taken from first; if it never moved, its current holder.

    The correlated sums and holder lookups run inside the page's own query
    (indexes on Payment.invoice and handover (invoice, -created_at)), so cost
    stays O(page size) with no extra round trips.
    """
    payments = Payment.objects.filter(
        invoice=OuterRef("pk"), is_deleted=False, payment_date__lte=day,
    ).order_by().values("invoice")
    money = DecimalField(max_digits=20, decimal_places=4)
    zero = Value(_ZERO, output_field=money)
    day_end = _next_day_start(day.isoformat())
    handovers = InvoiceHandover.objects.filter(invoice=OuterRef("pk"))
    handed_to_by_then = handovers.filter(created_at__lt=day_end).order_by("-created_at", "-id")
    taken_from_after = handovers.filter(created_at__gte=day_end).order_by("created_at", "id")
    return (
        get_invoices_report_queryset(date=day.isoformat(), **scope)
        .annotate(
            holder_name_as_of=Coalesce(
                Subquery(handed_to_by_then.values("to_person__name")[:1]),
                Subquery(taken_from_after.values("from_person__name")[:1]),
                F("holder__name"),
            ),
        )
        .annotate(
            cash_as_of=Coalesce(
                Subquery(payments.filter(amount__gt=0).annotate(s=Sum("amount")).values("s")[:1], output_field=money), zero),
            credits_as_of=Coalesce(
                Subquery(payments.filter(amount__lt=0).annotate(s=Sum("amount")).values("s")[:1], output_field=money), zero),
        )
        .annotate(
            outstanding_as_of=Greatest(F("grand_total") + F("credits_as_of") - F("cash_as_of"), zero, output_field=money),
        )
        .annotate(
            payment_status_as_of=Case(
                When(outstanding_as_of__lte=0, then=Value(Invoice.PaymentStatus.PAID)),
                When(Q(cash_as_of__gt=0) | Q(credits_as_of__lt=0), then=Value(Invoice.PaymentStatus.PARTIAL)),
                default=Value(Invoice.PaymentStatus.UNPAID),
            ),
        )
    )
