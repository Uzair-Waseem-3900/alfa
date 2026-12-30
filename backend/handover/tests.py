from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.core.management import call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import force_authenticate

from billing.models import Invoice
from billing.services import create_invoice, create_opening_balance_invoice
from billing.tests import BillingTestBase, make_normal_user
from billing.views import (
    AllOutstandingInvoicesView, ConfirmedInvoiceListView, DraftInvoiceListView,
    InvoiceListCreateView, InvoiceSummaryView,
)

from .models import InvoiceHandover, Person
from .services import create_person, get_default_person_id, hand_over_invoices
from .views import (
    HandOverView, InvoiceHandoverHistoryView, PersonListCreateView,
    PersonRetrieveUpdateDestroyView,
)


class HandoverTests(BillingTestBase):
    def setUp(self):
        super().setUp()
        self.user = make_normal_user()
        self.default_id = get_default_person_id()
        self.ali = create_person(name="Ali", user=self.admin)

    def call(self, view, method="get", data=None, user=None, **kwargs):
        args = {} if method in ("get", "delete") else {"format": "json"}
        request = getattr(self.factory, method)("/", data, **args)
        force_authenticate(request, user=user or self.user)
        response = view.as_view()(request, **kwargs)
        if hasattr(response, "render"):
            response.render()
        return response

    def make_invoices(self, count):
        return [
            create_opening_balance_invoice(customer=self.customer, amount=Decimal("100"), user=self.admin)
            for _ in range(count)
        ]

    def test_new_invoices_go_to_default_person(self):
        product = self.make_stocked_product()
        draft = create_invoice(
            customer_id=self.customer.id, items=[{"product_id": product.id, "quantity": 1}], user=self.user,
        )
        opening = self.make_invoices(1)[0]
        self.assertEqual(draft.holder_id, self.default_id)
        self.assertEqual(opening.holder_id, self.default_id)

    def test_any_user_creates_only_staff_edit_and_delete(self):
        response = self.call(PersonListCreateView, "post", {"name": "  Bilal "})
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["name"], "Bilal")
        pk = response.data["id"]
        for method, data in (("patch", {"name": "X"}), ("delete", None)):
            self.assertEqual(self.call(PersonRetrieveUpdateDestroyView, method, data, pk=pk).status_code, 403)
        response = self.call(PersonRetrieveUpdateDestroyView, "patch", {"name": "Bilal K"}, self.admin, pk=pk)
        self.assertEqual(response.data["name"], "Bilal K")
        self.assertEqual(self.call(PersonRetrieveUpdateDestroyView, "delete", user=self.admin, pk=pk).status_code, 200)
        self.assertEqual(self.call(PersonRetrieveUpdateDestroyView, pk=pk).status_code, 404)
        self.assertTrue(Person.all_objects.get(pk=pk).is_deleted)

    def test_duplicate_names_rejected_and_reusable_after_delete(self):
        self.assertEqual(self.call(PersonListCreateView, "post", {"name": "aLI"}).status_code, 400)
        self.call(PersonRetrieveUpdateDestroyView, "delete", user=self.admin, pk=self.ali.pk)
        self.assertEqual(self.call(PersonListCreateView, "post", {"name": "Ali"}).status_code, 201)

    def test_delete_blocked_for_default_and_holders(self):
        response = self.call(PersonRetrieveUpdateDestroyView, "delete", user=self.admin, pk=self.default_id)
        self.assertEqual(response.status_code, 400)
        invoice = self.make_invoices(1)[0]
        hand_over_invoices(person_id=self.ali.pk, invoice_ids=[invoice.pk], user=self.user)
        response = self.call(PersonRetrieveUpdateDestroyView, "delete", user=self.admin, pk=self.ali.pk)
        self.assertEqual(response.status_code, 400)

    def test_bulk_hand_over_records_history(self):
        invoices = self.make_invoices(3)
        ids = [i.pk for i in invoices]
        before = Invoice.objects.get(pk=ids[0]).updated_at
        response = self.call(HandOverView, "post", {"person_id": self.ali.pk, "invoice_ids": ids + ids[:1]})
        self.assertEqual(response.data, {"moved": 3, "unchanged": 0})
        self.assertEqual(Invoice.objects.filter(holder=self.ali).count(), 3)
        self.assertGreater(Invoice.objects.get(pk=ids[0]).updated_at, before)

        response = self.call(HandOverView, "post", {"person_id": self.ali.pk, "invoice_ids": ids})
        self.assertEqual(response.data, {"moved": 0, "unchanged": 3})
        self.assertEqual(InvoiceHandover.objects.count(), 3)

        history = self.call(InvoiceHandoverHistoryView, invoice_id=ids[0]).data["results"]
        self.assertEqual(history[0]["from_person"], self.default_id)
        self.assertEqual(history[0]["to_person_name"], "Ali")
        self.assertEqual(history[0]["handed_by"], self.user.email)

    def test_hand_over_is_all_or_nothing(self):
        invoice = self.make_invoices(1)[0]
        response = self.call(HandOverView, "post", {"person_id": self.ali.pk, "invoice_ids": [invoice.pk, 999999]})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(Invoice.objects.get(pk=invoice.pk).holder_id, self.default_id)
        self.assertFalse(InvoiceHandover.objects.exists())
        response = self.call(HandOverView, "post", {"person_id": 999999, "invoice_ids": [invoice.pk]})
        self.assertEqual(response.status_code, 400)

    def test_hand_over_query_count_does_not_grow(self):
        counts = []
        for size in (2, 20):
            ids = [i.pk for i in self.make_invoices(size)]
            with CaptureQueriesContext(connection) as ctx:
                hand_over_invoices(person_id=self.ali.pk, invoice_ids=ids, user=self.user)
            counts.append(len(ctx))
        self.assertEqual(counts[0], counts[1])

    def test_holder_filter_and_fields_on_every_list(self):
        mine, _other = self.make_invoices(2)
        hand_over_invoices(person_id=self.ali.pk, invoice_ids=[mine.pk], user=self.user)
        for view in (InvoiceListCreateView, ConfirmedInvoiceListView, AllOutstandingInvoicesView):
            rows = self.call(view, data={"holder_id": self.ali.pk}).data["results"]
            self.assertEqual([r["id"] for r in rows], [mine.pk], view.__name__)
            self.assertEqual(rows[0]["holder_name"], "Ali")
        self.assertEqual(self.call(DraftInvoiceListView, data={"holder_id": self.ali.pk}).data["count"], 0)
        for scope in ("all", "confirmed", "outstanding"):
            data = self.call(InvoiceSummaryView, data={"scope": scope, "holder_id": self.ali.pk}).data
            self.assertEqual(data["count"], 1, scope)
        self.assertEqual(self.call(InvoiceListCreateView, data={"holder_id": "abc"}).status_code, 400)

    def test_person_list_is_searchable_in_two_queries(self):
        with CaptureQueriesContext(connection) as ctx:
            response = self.call(PersonListCreateView, data={"search": "al"})
        self.assertEqual([p["name"] for p in response.data["results"]], ["Ali"])
        self.assertEqual(len(ctx), 2)

    def test_backfill_assigns_only_unheld_invoices(self):
        mine, unheld = self.make_invoices(2)
        hand_over_invoices(person_id=self.ali.pk, invoice_ids=[mine.pk], user=self.user)
        Invoice.objects.filter(pk=unheld.pk).update(holder=None)
        call_command("backfill_handover", verbosity=0)
        self.assertEqual(Invoice.objects.get(pk=unheld.pk).holder_id, self.default_id)
        self.assertEqual(Invoice.objects.get(pk=mine.pk).holder_id, self.ali.pk)

    def test_invoices_report_shows_holder_without_extra_queries(self):
        from reports.views import InvoicesReportView

        # The first call ever creates the CashFlow singleton; not part of the count.
        self.call(InvoicesReportView, user=self.admin)
        counts = []
        for _ in range(2):
            ids = [i.pk for i in self.make_invoices(3)]
            hand_over_invoices(person_id=self.ali.pk, invoice_ids=ids, user=self.user)
            # Opening-balance invoices are hidden from reports.
            Invoice.objects.filter(pk__in=ids).update(is_data_entry=False)
            with CaptureQueriesContext(connection) as ctx:
                response = self.call(InvoicesReportView, user=self.admin)
            counts.append(len(ctx))
        self.assertEqual(response.data["results"][0]["holder_name"], "Ali")
        self.assertEqual(counts[0], counts[1])

    def test_invoices_report_holder_filter(self):
        from reports.views import InvoicesReportPrintView, InvoicesReportView

        mine, other = self.make_invoices(2)
        Invoice.objects.filter(pk__in=[mine.pk, other.pk]).update(is_data_entry=False)
        hand_over_invoices(person_id=self.ali.pk, invoice_ids=[mine.pk], user=self.user)

        data = self.call(InvoicesReportView, data={"holder_id": self.ali.pk}).data
        self.assertEqual([r["id"] for r in data["results"]], [mine.pk])
        self.assertEqual(data["stats"]["total_invoices"], 1)
        self.assertEqual(self.call(InvoicesReportView, data={"holder_id": "abc"}).status_code, 400)

        with patch("reports.views.generate_report_pdf_bytes", return_value=(b"", "r.pdf")) as pdf:
            request = self.factory.get("/", {"holder_id": self.ali.pk})
            force_authenticate(request, user=self.admin)
            InvoicesReportPrintView.as_view()(request)
        self.assertEqual(len(pdf.call_args.kwargs["rows"]), 1)
        self.assertIn("Held by: Ali", pdf.call_args.kwargs["filter_description"])

    def test_daily_summary_keeps_the_holder_of_that_day(self):
        from reports.views import DailySummaryInvoicesView, DailySummaryPrintView

        bilal = create_person(name="Bilal", user=self.admin)
        moved_twice, moved_later, never = self.make_invoices(3)
        ids = [moved_twice.pk, moved_later.pk, never.pk]
        yesterday = timezone.now() - timedelta(days=1)
        Invoice.objects.filter(pk__in=ids).update(is_data_entry=False, confirmed_at=yesterday)

        # Handed to Ali during that day, then on to Bilal the next day.
        hand_over_invoices(person_id=self.ali.pk, invoice_ids=[moved_twice.pk], user=self.user)
        InvoiceHandover.objects.filter(invoice=moved_twice).update(created_at=yesterday)
        hand_over_invoices(person_id=bilal.pk, invoice_ids=[moved_twice.pk, moved_later.pk], user=self.user)

        def holders(day):
            rows = self.call(DailySummaryInvoicesView, data={"date": day.isoformat()}).data["results"]
            return {row["id"]: row["holder_name"] for row in rows}

        day = timezone.localtime(yesterday).date()
        default = Person.objects.get(pk=self.default_id).name
        self.assertEqual(holders(day), {moved_twice.pk: "Ali", moved_later.pk: default, never.pk: default})

        with patch("reports.views.generate_report_pdf_bytes", return_value=(b"", "r.pdf")) as pdf:
            self.call(DailySummaryPrintView, data={"date": day.isoformat()})
        printed = {r["bill"]: r["holder"] for r in pdf.call_args.kwargs["rows"] if r["type"] == "Invoice"}
        self.assertEqual(printed[moved_twice.bill_number], "Ali")

        # Today's summary follows the current holder.
        Invoice.objects.filter(pk__in=ids).update(confirmed_at=timezone.now())
        self.assertEqual(holders(timezone.localdate())[moved_twice.pk], "Bilal")

    def test_oversized_ids_are_rejected(self):
        from reports.views import InvoicesReportView

        huge = "9" * 25
        self.assertEqual(self.call(InvoiceListCreateView, data={"holder_id": huge}).status_code, 400)
        self.assertEqual(self.call(InvoicesReportView, data={"holder_id": huge}).status_code, 400)
        response = self.call(HandOverView, "post", {"person_id": self.ali.pk, "invoice_ids": [int(huge)]})
        self.assertEqual(response.status_code, 400)

    def test_printout_header_names_a_deleted_holder(self):
        from reports.views import _describe_filters

        self.call(PersonRetrieveUpdateDestroyView, "delete", user=self.admin, pk=self.ali.pk)
        header = _describe_filters({"holder_id": str(self.ali.pk)}, supports_payment_status_filter=True)
        self.assertEqual(header, "Held by: Ali")

    def test_draft_can_be_created_for_another_holder(self):
        product = self.make_stocked_product()
        data = {"customer_id": self.customer.id, "items": [{"product_id": product.id, "quantity": 1}]}

        response = self.call(InvoiceListCreateView, "post", data)
        self.assertEqual(response.data["holder"], self.default_id)
        self.assertFalse(InvoiceHandover.objects.exists())

        response = self.call(InvoiceListCreateView, "post", {**data, "holder_id": self.ali.pk})
        self.assertEqual((response.status_code, response.data["holder_name"]), (201, "Ali"))
        entry = InvoiceHandover.objects.get()
        self.assertEqual((entry.from_person_id, entry.to_person_id), (self.default_id, self.ali.pk))

        before = Invoice.objects.count()
        response = self.call(InvoiceListCreateView, "post", {**data, "holder_id": 999999})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(Invoice.objects.count(), before)

    def test_default_person_lookup(self):
        rows = self.call(PersonListCreateView, data={"is_default": 1}).data["results"]
        self.assertEqual([r["id"] for r in rows], [self.default_id])
