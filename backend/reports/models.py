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

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Daily Summary"
        verbose_name_plural = "Daily Summaries"
        ordering = ["-date"]

    def __str__(self):
        return f"Daily Summary {self.date}"
