"""Normal users may view 9 reports (and print them), never see COGS, nothing else."""
from datetime import date
from decimal import Decimal
from unittest import mock

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from billing.models import Customer, Invoice, Return
from users.models import User

ALLOWED = [
    "daily-summary", "invoices", "cash-collected", "expenses", "settlements",
    "customer-returns", "recurring-expenses", "stock-movement",
]
DAILY_LISTS = ["daily-summary/invoices", "daily-summary/payments", "daily-summary/returns", "daily-summary/stock"]
BLOCKED = [
    "lost-inventory", "purchase-returns", "profit-margin", "inventory-valuation",
    "sales-tax/input", "sales-tax/output", "net-profit", "asset-depreciation",
]


class NormalUserReportAccessTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email="u@example.com", password="N0rmal-secret!", first_name="N", last_name="U",
        )
        self.admin = User.objects.create_user(
            email="a@example.com", password="Adm1n-secret!", first_name="A", last_name="U", is_staff=True,
        )

    def client_for(self, user):
        api = APIClient()
        api.force_authenticate(user)
        return api

    def make_return(self):
        customer = Customer.objects.create(name="Cust", created_by=self.admin)
        invoice = Invoice.objects.create(customer=customer, bill_number="B-1", created_by=self.admin)
        Return.objects.create(
            invoice=invoice, reference_number="R-1", status=Return.Status.ACCEPTED,
            total_return_amount=Decimal("100"), total_return_cogs=Decimal("60"),
            accepted_at=timezone.now(), created_by=self.admin,
        )

    def test_views_and_prints_allowed_others_blocked(self):
        api = self.client_for(self.user)
        pdf = (b"%PDF", "x.pdf")
        with mock.patch("reports.views.generate_report_pdf_bytes", return_value=pdf):
            for name in ALLOWED:
                self.assertEqual(api.get(f"/api/reports/{name}/").status_code, 200, name)
                self.assertEqual(api.get(f"/api/reports/{name}/print/").status_code, 200, name)
                self.assertEqual(api.post(f"/api/reports/{name}/", {}).status_code, 405, name)
            for name in DAILY_LISTS:
                self.assertEqual(api.get(f"/api/reports/{name}/").status_code, 200, name)
            for name in BLOCKED:
                self.assertEqual(api.get(f"/api/reports/{name}/").status_code, 403, name)
                self.assertEqual(api.get(f"/api/reports/{name}/print/").status_code, 403, name)

    def test_return_cogs_hidden_from_normal_user_only(self):
        self.make_return()
        today = timezone.localdate().isoformat()
        urls = [
            "/api/reports/customer-returns/", f"/api/reports/customer-returns/?date={today}",
            f"/api/reports/daily-summary/returns/?date={today}",
        ]
        for user, visible in ((self.user, False), (self.admin, True)):
            api = self.client_for(user)
            for url in urls:
                body = api.get(url).json()
                self.assertEqual("total_return_cogs" in body["results"][0], visible, url)
                if "stats" in body:
                    self.assertEqual("total_return_cogs" in body["stats"], visible, url)
            with mock.patch("reports.views.generate_report_pdf_bytes", return_value=(b"%PDF", "x.pdf")) as pdf:
                api.get("/api/reports/customer-returns/print/")
            sent = pdf.call_args.kwargs
            self.assertEqual(any(c["key"] == "total_return_cogs" for c in sent["columns"]), visible)
            self.assertEqual("total_return_cogs" in sent["rows"][0], visible)
            self.assertEqual(any("cogs" in s["label"].lower() for s in sent["stats"]), visible)
