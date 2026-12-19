import datetime

from django.db import transaction
from django.utils import timezone

from .models import DAILY_SUMMARY_START_DATE, DailySummary
from .selectors import compute_range_figures

# Max days frozen per catch-up call. Rows are computed in fixed grouped
# queries and inserted in one statement, so the cap is only a safety bound on
# one request's work (not a latency cliff). Days not yet frozen are still shown
# correctly — get_daily_summary computes them live.
DAILY_SUMMARY_MAX_DAYS_PER_CALL = 31

# A day is frozen only once it ended at least this long ago, so a request that
# started just before local midnight and commits just after it is included.
# Until then the day is simply shown live ("Closed (not yet stored)").
DAILY_SUMMARY_FREEZE_GRACE_SECONDS = 300

_FIELDS = (
    "total_invoices", "total_invoices_amount", "total_payments", "total_cash_collected",
    "advance_payments_count", "advance_payments_amount", "cash_on_today_invoices",
    "cash_on_previous_invoices", "total_returns", "total_returns_amount", "payment_methods",
)


def _seconds_into_local_day() -> float:
    now = timezone.localtime()
    return now.hour * 3600 + now.minute * 60 + now.second


def last_freezable_day() -> datetime.date:
    """Newest day that is finished AND past the grace window (local time)."""
    last = timezone.localdate() - datetime.timedelta(days=1)
    if _seconds_into_local_day() < DAILY_SUMMARY_FREEZE_GRACE_SECONDS:
        last -= datetime.timedelta(days=1)
    return last


def _rows_for(days: list) -> list:
    figures = compute_range_figures(days[0], days[-1])
    return [DailySummary(date=d, **{f: figures[d][f] for f in _FIELDS}) for d in days]


def catch_up_daily_summaries(*, max_days: int = DAILY_SUMMARY_MAX_DAYS_PER_CALL) -> int:
    """
    Catch-up on read (no cron): freeze every finished day that has no row yet,
    oldest first, within [DAILY_SUMMARY_START_DATE, last freezable day].
    Missing days in the MIDDLE of that window are refilled too; stored rows
    before the start date are ignored. Returns how many rows were written.

    Cost: 1 indexed COUNT when everything is stored (the common case). When
    days are missing: +1 query to list the stored dates, then 4 grouped
    queries + 1 bulk INSERT for ALL missing days together (up to max_days) —
    a fixed number of round trips whatever the gap, not per day.
    Never reads or modifies anything outside the DailySummary table.

    Concurrency: DailySummary.date is unique; the insert uses
    ignore_conflicts so a request racing this one is a harmless no-op rather
    than an IntegrityError (architecture.md).
    """
    last = last_freezable_day()
    if last < DAILY_SUMMARY_START_DATE:
        return 0

    expected = (last - DAILY_SUMMARY_START_DATE).days + 1
    window = DailySummary.objects.filter(date__gte=DAILY_SUMMARY_START_DATE, date__lte=last)
    if window.count() == expected:
        return 0

    stored = set(window.values_list("date", flat=True))
    missing = [
        DAILY_SUMMARY_START_DATE + datetime.timedelta(days=i)
        for i in range(expected)
        if DAILY_SUMMARY_START_DATE + datetime.timedelta(days=i) not in stored
    ][:max_days]
    if not missing:
        return 0

    rows = _rows_for(missing)
    with transaction.atomic():
        DailySummary.objects.bulk_create(rows, ignore_conflicts=True)
    return len(rows)


def freeze_days(days: list, *, force: bool = False) -> int:
    """
    Store the given days (backfill command). Without force, days that already
    have a row are skipped. Returns the number of rows written/overwritten.
    """
    days = sorted(set(days))
    if not days:
        return 0
    if not force:
        days = [d for d in days if d not in set(
            DailySummary.objects.filter(date__in=days).values_list("date", flat=True)
        )]
        if not days:
            return 0
    figures = compute_range_figures(days[0], days[-1])
    with transaction.atomic():
        for d in days:
            values = {f: figures[d][f] for f in _FIELDS}
            if force:
                DailySummary.objects.update_or_create(date=d, defaults=values)
            else:
                DailySummary.objects.get_or_create(date=d, defaults=values)
    return len(days)
