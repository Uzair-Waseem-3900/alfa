import datetime

from django.db import IntegrityError, transaction
from django.utils import timezone

from .models import DAILY_SUMMARY_START_DATE, DailySummary
from .selectors import compute_day_figures, get_last_frozen_daily_summary_date

# Max days frozen per catch-up call. Each day costs ~5 queries (~0.5s against
# remote Postgres), so a very long gap is spread over several calls instead of
# one request that could time out. Days not yet frozen are still shown
# correctly — get_daily_summary computes them live.
DAILY_SUMMARY_MAX_DAYS_PER_CALL = 31


def _freeze_day(day: datetime.date, *, force: bool = False) -> bool:
    """
    Store `day`'s figures. Returns True if a row was written.

    Guarded by DailySummary's unique(date): two near-simultaneous catch-up
    calls can both pass the "latest frozen day" check and both try to write
    the same day — the loser's IntegrityError means "another request already
    froze it", which is a no-op, never a 500 (architecture.md).
    """
    figures = compute_day_figures(day)
    figures.pop("date")
    if force:
        DailySummary.objects.update_or_create(date=day, defaults=figures)
        return True
    try:
        with transaction.atomic():  # savepoint — keeps the outer transaction usable
            DailySummary.objects.create(date=day, **figures)
    except IntegrityError:
        return False
    return True


def catch_up_daily_summaries(*, max_days: int = DAILY_SUMMARY_MAX_DAYS_PER_CALL) -> int:
    """
    Catch-up on read (no cron): freeze every finished day that has no row yet,
    oldest first, from DAILY_SUMMARY_START_DATE up to yesterday (local date).
    Returns how many days were frozen this call.

    O(1) when already up to date (one indexed query for the latest frozen
    day); otherwise O(missing days, capped at max_days) — each missing day
    costs one compute_day_figures. Never reads or modifies anything outside
    the DailySummary table.
    """
    yesterday = timezone.localdate() - datetime.timedelta(days=1)
    if yesterday < DAILY_SUMMARY_START_DATE:
        return 0

    last = get_last_frozen_daily_summary_date()
    day = DAILY_SUMMARY_START_DATE if last is None else last + datetime.timedelta(days=1)

    frozen = 0
    while day <= yesterday and frozen < max_days:
        if _freeze_day(day):
            frozen += 1
        day += datetime.timedelta(days=1)
    return frozen


def rebuild_daily_summary(day: datetime.date) -> bool:
    """Recompute and overwrite one day's stored row (backfill --force)."""
    return _freeze_day(day, force=True)
