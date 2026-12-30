from django.core.management.base import BaseCommand

from handover.services import assign_unheld_invoices


class Command(BaseCommand):
    help = "Assigns every invoice that has no holder to the default person."

    def handle(self, *args, **options):
        count = assign_unheld_invoices()
        self.stdout.write(self.style.SUCCESS(f"Assigned {count} invoice(s) to the default person."))
