"""
What a normal user (not staff) can and cannot do in billing: everything an
admin can, except deleting/removing a recorded payment, editing/deleting a
customer and seeing cost/profit.
"""
import json
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework.test import force_authenticate

from payment_methods.views import PaymentMethodListCreateView
from sales_man.views import SalesManLinkNameListCreateView, SalesManListCreateView

from .models import Invoice, Payment
from .services import create_invoice
from .tests import BillingTestBase, make_normal_user
from .views import (
    CustomerListCreateView, CustomerRetrieveUpdateDestroyView, DraftInvoiceListView, InvoiceConfirmView, InvoiceListCreateView,
    InvoiceRetrieveUpdateDestroyView, PaymentDestroyView, PaymentListCreateView,
)

COST_KEYS = ("cogs_per_unit", "line_cogs", "line_profit", "total_cogs", "gross_profit")


class NormalUserBillingTests(BillingTestBase):
    def setUp(self):
        super().setUp()
        self.user = make_normal_user()
        self.product = self.make_stocked_product()

    def call(self, view, method, user, data=None, **kwargs):
        request = getattr(self.factory, method)("/x/", data, format="json")
        force_authenticate(request, user=user)
        response = view.as_view()(request, **kwargs)
        response.render()
        return response

    def draft(self, **extra):
        return create_invoice(
            customer_id=self.customer.id,
            items=[{"product_id": self.product.id, "quantity": 1}], user=self.admin, **extra,
        )

    def advance_draft(self, amount="40"):
        return self.draft(
            payment_type="advance", advance_amount=Decimal(amount),
            method_allocations=self.cash_split(amount),
        )

    def patch_draft(self, invoice, user, **data):
        data["items"] = [{"product_id": self.product.id, "quantity": 1}]
        return self.call(InvoiceRetrieveUpdateDestroyView, "patch", user, data, pk=invoice.id)

    def assertNoCosts(self, response):
        body = json.dumps(response.data, default=str)
        for key in COST_KEYS:
            self.assertNotIn(f'"{key}"', body)

    def test_draft_and_confirmed_invoice_never_expose_costs(self):
        invoice = self.draft()
        detail = self.call(InvoiceRetrieveUpdateDestroyView, "get", self.user, pk=invoice.id)
        self.assertEqual(detail.data["draft_preview"]["items"][0]["selling_price"], "100.0000")
        self.assertNoCosts(detail)
        self.assertNoCosts(self.call(DraftInvoiceListView, "get", self.user))
        self.allocate_invoice_items(invoice)
        confirmed = self.call(InvoiceConfirmView, "post", self.user, pk=invoice.id)
        self.assertEqual(confirmed.status_code, 200)
        self.assertNoCosts(confirmed)

    def test_admin_still_sees_draft_costs(self):
        invoice = self.draft()
        preview = self.call(InvoiceRetrieveUpdateDestroyView, "get", self.admin, pk=invoice.id).data["draft_preview"]
        self.assertEqual(preview["total_cogs"], "50.0000")
        self.assertEqual(preview["gross_profit"], "50.0000")
        self.assertEqual(preview["items"][0]["line_profit"], "50.0000")

    def test_discount_error_hides_profit_from_normal_user(self):
        data = {
            "customer_id": self.customer.id, "invoice_discount_value": "60",
            "items": [{"product_id": self.product.id, "quantity": 1}],
        }
        response = self.call(InvoiceListCreateView, "post", self.user, data)
        self.assertEqual(response.status_code, 400)
        self.assertNotIn("profit", str(response.data))
        self.assertNotIn("50.00", str(response.data))
        self.assertIn("profit", str(self.call(InvoiceListCreateView, "post", self.admin, data).data))

    def test_can_record_but_not_delete_a_payment(self):
        invoice = self.make_confirmed_invoice(self.product, quantity=2)
        created = self.call(PaymentListCreateView, "post", self.user, {
            "invoice": invoice.id, "amount": "50", "payment_date": "2026-01-01",
            "method_allocations": [{"payment_method": self.cash.id, "amount": "50"}],
        }, invoice_id=invoice.id)
        self.assertEqual(created.status_code, 201, created.data)
        pk = created.data["id"]
        self.assertEqual(self.call(PaymentDestroyView, "get", self.user, pk=pk).status_code, 200)
        self.assertEqual(self.call(PaymentDestroyView, "delete", self.user, pk=pk).status_code, 403)
        self.assertTrue(Payment.objects.filter(pk=pk).exists())
        self.assertEqual(self.call(PaymentDestroyView, "delete", self.admin, pk=pk).status_code, 200)

    def test_can_view_but_not_edit_or_delete_a_customer(self):
        pk = self.customer.id
        view = CustomerRetrieveUpdateDestroyView
        self.assertEqual(self.call(CustomerListCreateView, "get", self.user).status_code, 200)
        self.assertEqual(self.call(view, "get", self.user, pk=pk).status_code, 200)
        self.assertEqual(self.call(view, "patch", self.user, {"address": "New"}, pk=pk).status_code, 403)
        self.assertEqual(self.call(view, "delete", self.user, pk=pk).status_code, 403)
        self.customer.refresh_from_db()
        self.assertNotEqual(self.customer.address, "New")
        self.assertFalse(self.customer.is_deleted)

    def test_admin_and_superuser_can_edit_and_delete_a_customer(self):
        pk = self.customer.id
        view = CustomerRetrieveUpdateDestroyView
        superuser = get_user_model().objects.create_superuser(email="root@example.com", password="pass12345")
        for user in (self.admin, superuser):
            response = self.call(view, "patch", user, {"address": user.email}, pk=pk)
            self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.call(view, "delete", superuser, pk=pk).status_code, 200)

    def test_cannot_remove_or_reduce_an_advance(self):
        invoice = self.advance_draft("40")
        delete = self.call(InvoiceRetrieveUpdateDestroyView, "delete", self.user, pk=invoice.id)
        self.assertEqual(delete.status_code, 403)
        self.assertEqual(self.patch_draft(invoice, self.user, payment_type="after_delivery").status_code, 403)
        for amount in ("0", "10"):
            response = self.patch_draft(
                invoice, self.user, advance_amount=amount,
                method_allocations=[{"payment_method": self.cash.id, "amount": "10"}],
            )
            self.assertEqual(response.status_code, 403)
        invoice.refresh_from_db()
        self.assertEqual(invoice.advance_amount, Decimal("40"))
        self.assertFalse(invoice.is_deleted)
        self.assertEqual(Payment.objects.filter(invoice=invoice).count(), 1)

    def test_can_keep_or_raise_an_advance(self):
        invoice = self.advance_draft("40")
        keep = self.patch_draft(invoice, self.user, payment_type="advance", advance_amount="40")
        self.assertEqual(keep.status_code, 200, keep.data)
        raised = self.patch_draft(
            invoice, self.user, payment_type="advance", advance_amount="60",
            method_allocations=[{"payment_method": self.cash.id, "amount": "60"}],
        )
        self.assertEqual(raised.status_code, 200, raised.data)
        self.assertEqual(Payment.objects.get(invoice=invoice).amount, Decimal("60"))

    def test_can_delete_a_draft_without_advance(self):
        invoice = self.draft()
        response = self.call(InvoiceRetrieveUpdateDestroyView, "delete", self.user, pk=invoice.id)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Invoice.objects.filter(pk=invoice.id).exists())

    def test_admin_can_still_delete_an_advance_draft(self):
        invoice = self.advance_draft()
        response = self.call(InvoiceRetrieveUpdateDestroyView, "delete", self.admin, pk=invoice.id)
        self.assertEqual(response.status_code, 200)

    def test_dropdown_sources_expose_names_only_and_stay_read_only(self):
        method = self.call(PaymentMethodListCreateView, "get", self.user).data["results"][0]
        self.assertEqual(set(method), {"id", "name", "is_protected"})
        for row in self.call(SalesManListCreateView, "get", self.user).data["results"]:
            self.assertEqual(set(row), {"id", "name"})
        self.assertEqual(
            self.call(SalesManLinkNameListCreateView, "get", self.user,
                      sales_man_id=self.customer.sales_man_id or 0).status_code, 200)
        for view, kwargs in [(PaymentMethodListCreateView, {}), (SalesManListCreateView, {}),
                             (SalesManLinkNameListCreateView, {"sales_man_id": 1})]:
            self.assertEqual(self.call(view, "post", self.user, {"name": "X"}, **kwargs).status_code, 403)

    def test_draft_list_query_count_is_flat_and_reservations_match_detail(self):
        def count():
            with CaptureQueriesContext(connection) as queries:
                response = self.call(DraftInvoiceListView, "get", self.admin)
            return len(queries), response

        self.draft()
        self.draft()
        few, _ = count()
        for _ in range(5):
            self.draft()
        many, response = count()
        self.assertEqual(few, many)

        for row in response.data["results"]:
            detail = self.call(InvoiceRetrieveUpdateDestroyView, "get", self.admin, pk=row["id"])
            self.assertEqual(row["draft_preview"], detail.data["draft_preview"])
        # 10 in stock, 7 drafts of 1: each sees the other six as reserved.
        self.assertEqual(response.data["results"][0]["draft_preview"]["items"][0]["available_stock"], 4)
