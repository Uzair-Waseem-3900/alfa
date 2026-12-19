import datetime

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from reports.models import DAILY_SUMMARY_START_DATE, DailySummary
from reports.services import rebuild_daily_summary, _freeze_day


class Command(BaseCommand):
    help = (
        "Freezes Daily Summary rows for finished days. NOT needed at deploy — "
        "/api/system/catch-up/ freezes every missing day on its own. Use it to "
        "fill a hole or, with --force, to rebuild stored rows after a counting "
        "fix. Skips days that already have a row unless --force. Idempotent. "
        "Only ever writes the DailySummary table. Never goes earlier than "
        "settings.DAILY_SUMMARY_START_DATE."
    )

    def add_arguments(self, parser):
        parser.add_argument("--from", dest="date_from", help="YYYY-MM-DD (default: 2026-12-20)")
        parser.add_argument("--to", dest="date_to", help="YYYY-MM-DD (default: yesterday)")
        parser.add_argument("--force", action="store_true", help="Overwrite existing rows.")

    def _parse(self, value, default):
        if not value:
            return default
        try:
            return datetime.date.fromisoformat(value)
        except ValueError:
            raise CommandError(f"Invalid date '{value}' — use YYYY-MM-DD.")

    def handle(self, *args, **opts):
        yesterday = timezone.localdate() - datetime.timedelta(days=1)
        start = max(self._parse(opts["date_from"], DAILY_SUMMARY_START_DATE), DAILY_SUMMARY_START_DATE)
        end = min(self._parse(opts["date_to"], yesterday), yesterday)
        if start > end:
            self.stdout.write("Nothing to do (no finished days in range).")
            return

        existing = set(
            DailySummary.objects.filter(date__gte=start, date__lte=end).values_list("date", flat=True)
        )
        written = skipped = 0
        day = start
        while day <= end:
            if day in existing and not opts["force"]:
                skipped += 1
            else:
                (rebuild_daily_summary if opts["force"] else _freeze_day)(day)
                written += 1
            day += datetime.timedelta(days=1)
        self.stdout.write(self.style.SUCCESS(f"Done: {written} written, {skipped} skipped."))
