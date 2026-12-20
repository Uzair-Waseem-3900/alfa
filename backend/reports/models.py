from django.conf import settings
from django.db import models

# First day the report exists for — set in settings.DAILY_SUMMARY_START_DATE.
DAILY_SUMMARY_START_DATE = settings.DAILY_SUMMARY_START_DATE


class DailySummary(models.Model):
    """
    One frozen row per finished calendar day (local time, settings.TIME_ZONE):
    what was invoiced, collected and returned that day. Written ONLY by
    reports.services.catch_up_daily_summaries (via the /api/system/catch-up/
    endpoint and the report view) and the backfill_daily_summary command —
    never edited afterwards, so past days read in O(1). Today is never stored;
    it is computed live by reports.selectors.compute_day_figures, the same
    function the freeze uses, so a frozen day and its live preview can't differ.

    Deliberately no is_deleted flag: these are system snapshots that no user
    can delete; the backfill command's --force is the only overwrite path.

    A zero-activity day still gets a row of zeros so the date navigator has
    no gaps ("No work done on this day").
    """

    date = models.DateField(unique=True)

    # Invoices confirmed that day (non-draft, non-data-entry), grand_total sum.
    total_invoices        = models.PositiveIntegerField(default=0)
    total_invoices_amount = models.DecimalField(max_digits=20, decimal_places=4, default=0)

    # Payments received that day (payment_date == date, amount > 0).
    # total_cash_collected = advance + today's-invoices + previous-invoices.
    total_payments            = models.PositiveIntegerField(default=0)
    total_cash_collected      = models.DecimalField(max_digits=20, decimal_places=4, default=0)
    advance_payments_count    = models.PositiveIntegerField(default=0)
    advance_payments_amount   = models.DecimalField(max_digits=20, decimal_places=4, default=0)
    cash_on_today_invoices    = models.DecimalField(max_digits=20, decimal_places=4, default=0)
    cash_on_previous_invoices = models.DecimalField(max_digits=20, decimal_places=4, default=0)

    # Accepted customer returns (accepted_at on that day).
    total_returns        = models.PositiveIntegerField(default=0)
    total_returns_amount = models.DecimalField(max_digits=20, decimal_places=4, default=0)

    # [{"name": "Cash", "amount": "1200.0000"}, ...] — method names snapshotted.
    payment_methods = models.JSONField(default=list, blank=True)

    # Stock moved that day. OUT = lines of invoices confirmed that day (same
    # invoice set as total_invoices). RETURNED = items of returns accepted that
    # day (same set as total_returns), split by whether the returned invoice
    # was itself confirmed that day ("today's") or earlier ("previous").
    # Values are quantity x billed price, before tax and after the invoice-level
    # discount — the same basis a return is credited on, so a full return of a
    # line equals its out value. Per-product rows live in DailySummaryProduct.
    stock_units_out             = models.PositiveIntegerField(default=0)
    stock_value_out             = models.DecimalField(max_digits=20, decimal_places=4, default=0)
    stock_products_count        = models.PositiveIntegerField(default=0)
    stock_returned_today_units  = models.PositiveIntegerField(default=0)
    stock_returned_today_value  = models.DecimalField(max_digits=20, decimal_places=4, default=0)
    stock_returned_prev_units   = models.PositiveIntegerField(default=0)
    stock_returned_prev_value   = models.DecimalField(max_digits=20, decimal_places=4, default=0)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Daily Summary"
        verbose_name_plural = "Daily Summaries"
        ordering = ["-date"]

    def __str__(self):
        return f"Daily Summary {self.date}"


class DailySummaryProduct(models.Model):
    """
    One row per product that moved on a frozen day (stock out and/or returned).
    Written in the SAME transaction as its DailySummary row (never alone) and
    never edited afterwards — so a closed day's stock table reads stored rows
    and cannot change when later activity arrives. Name/code are snapshotted
    (architecture.md: snapshot at lock-in).

    Read path: filter(summary=<id>) ordered by (-units_out, product_id), served
    by the (summary, -units_out) index; the unique (summary, product) pair also
    makes a racing duplicate freeze a harmless no-op.
    """

    # db_index=False: the unique (summary, product) constraint and the ordered index
    # below both lead with summary, so a separate FK index would be a third copy.
    summary = models.ForeignKey(DailySummary, on_delete=models.CASCADE, related_name="products", db_index=False)
    product = models.ForeignKey("purchases.Product", on_delete=models.PROTECT, related_name="+")
    product_name = models.CharField(max_length=255)
    product_code = models.CharField(max_length=100)

    units_out = models.PositiveIntegerField(default=0)
    value_out = models.DecimalField(max_digits=20, decimal_places=4, default=0)
    returned_today_units = models.PositiveIntegerField(default=0)
    returned_today_value = models.DecimalField(max_digits=20, decimal_places=4, default=0)
    returned_prev_units  = models.PositiveIntegerField(default=0)
    returned_prev_value  = models.DecimalField(max_digits=20, decimal_places=4, default=0)

    class Meta:
        verbose_name = "Daily Summary Product"
        verbose_name_plural = "Daily Summary Products"
        ordering = ["-units_out", "product_id"]
        constraints = [
            models.UniqueConstraint(fields=["summary", "product"], name="uniq_daily_summary_product"),
        ]
        indexes = [
            models.Index(fields=["summary", "-units_out", "product"], name="idx_dsp_summary_units"),
        ]

    def __str__(self):
        return f"{self.summary_id} — {self.product_name} x {self.units_out}"
