from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework.test import force_authenticate

from purchases.models import Inventory, Product

from .models import Invoice, InvoiceItem

from .selectors import get_reserved_quantities_for_products
from .services import create_invoice, delete_invoice
from .tests import BillingTestBase, make_normal_user
from .views import DraftStockInvoicesView, DraftStockListView, DraftStockSummaryView


class DraftStockTests(BillingTestBase):
    def setUp(self):
        super().setUp()
        self.p1 = self.make_stocked_product(code="P001", name="Alpha Widget", stock=20)
        self.p2 = self.make_stocked_product(code="P002", name="Beta Gadget", stock=10)

    # -- helpers ----------------------------------------------------------
    def draft(self, items):
        return create_invoice(
            customer_id=self.customer.id,
            items=[{"product_id": p.id, "quantity": q} for p, q in items],
            user=self.admin,
        )

    def get(self, view, user=None, params=None, **kwargs):
        request = self.factory.get("/x/", params or {})
        if user is not None:
            force_authenticate(request, user=user)
        return view.as_view()(request, **kwargs)

    def rows(self, **params):
        response = self.get(DraftStockListView, self.admin, params)
        self.assertEqual(response.status_code, 200)
        return {r["product_id"]: r for r in response.data["results"]}

    # -- correctness ------------------------------------------------------
    def test_empty_when_no_drafts(self):
        self.assertEqual(self.rows(), {})
        summary = self.get(DraftStockSummaryView, self.admin).data
        self.assertEqual(
            dict(summary),
            {"products_count": 0, "total_reserved_units": 0, "draft_invoices_count": 0},
        )

    def test_aggregates_across_drafts(self):
        self.draft([(self.p1, 3), (self.p2, 2)])
        self.draft([(self.p1, 4)])
        rows = self.rows()
        r1 = rows[self.p1.id]
        self.assertEqual(
            (r1["in_stock"], r1["reserved"], r1["available_after_drafts"], r1["draft_invoice_count"]),
            (20, 7, 13, 2),
        )
        self.assertEqual(rows[self.p2.id]["reserved"], 2)
        self.assertEqual(rows[self.p1.id]["name"], "Alpha Widget")
        summary = self.get(DraftStockSummaryView, self.admin).data
        self.assertEqual(summary["products_count"], 2)
        self.assertEqual(summary["total_reserved_units"], 9)
        self.assertEqual(summary["draft_invoices_count"], 2)

    def test_matches_existing_reservation_selector(self):
        self.draft([(self.p1, 3), (self.p2, 2)])
        self.draft([(self.p1, 4)])
        expected = get_reserved_quantities_for_products(product_ids=[self.p1.id, self.p2.id])
        rows = self.rows()
        self.assertEqual({pid: r["reserved"] for pid, r in rows.items()}, expected)

    def test_confirmed_and_deleted_drafts_excluded(self):
        self.make_confirmed_invoice(self.p1, quantity=2)
        gone = self.draft([(self.p2, 5)])
        delete_invoice(invoice_id=gone.id, user=self.admin)
        self.assertEqual(self.rows(), {})

    def test_over_reserved_is_not_clamped(self):
        self.draft([(self.p1, 5)])
        Inventory.objects.filter(product=self.p1).update(quantity=2)  # stock later lost
        self.assertEqual(self.rows()[self.p1.id]["available_after_drafts"], -3)

    def test_search_by_name_and_code(self):
        self.draft([(self.p1, 1), (self.p2, 1)])
        self.assertEqual(set(self.rows(search="alpha")), {self.p1.id})
        self.assertEqual(set(self.rows(search="P002")), {self.p2.id})
        self.assertEqual(self.rows(search="zzz"), {})

    # -- drill-down -------------------------------------------------------
    def test_drilldown_lists_invoices_without_customer_or_money(self):
        inv = self.draft([(self.p1, 3)])
        self.draft([(self.p2, 1)])
        response = self.get(DraftStockInvoicesView, self.admin, product_id=self.p1.id)
        self.assertEqual(response.status_code, 200)
        results = response.data["results"]
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["bill_number"], inv.bill_number)
        self.assertEqual(results[0]["quantity"], 3)
        self.assertEqual(
            set(results[0]), {"invoice_id", "bill_number", "quantity", "created_at"},
        )

    def test_drilldown_404_for_unknown_product(self):
        response = self.get(DraftStockInvoicesView, self.admin, product_id=999999)
        self.assertEqual(response.status_code, 404)

    # -- permissions ------------------------------------------------------
    def test_anonymous_rejected_all_roles_allowed(self):
        self.draft([(self.p1, 1)])
        normal = make_normal_user()
        for view, kw in (
            (DraftStockListView, {}), (DraftStockSummaryView, {}),
            (DraftStockInvoicesView, {"product_id": self.p1.id}),
        ):
            self.assertIn(self.get(view, None, **kw).status_code, (401, 403))
            for user in (self.admin, normal):
                self.assertEqual(self.get(view, user, **kw).status_code, 200)

    # -- performance (query budget independent of row count) --------------
    def _count(self, view, **kw):
        with CaptureQueriesContext(connection) as ctx:
            response = self.get(view, self.admin, **kw)
        self.assertEqual(response.status_code, 200)
        return len(ctx)

    def test_query_counts_are_fixed(self):
        self.draft([(self.p1, 1)])
        list_few = self._count(DraftStockListView)
        for i in range(8):
            p = self.make_stocked_product(code=f"X{i:03d}", name=f"Extra {i}", stock=5)
            self.draft([(p, 1)])
        self.assertEqual(self._count(DraftStockListView), list_few)
        self.assertLessEqual(list_few, 3)
        self.assertLessEqual(self._count(DraftStockSummaryView), 1)
        self.assertLessEqual(self._count(DraftStockInvoicesView, product_id=self.p1.id), 3)

    # -- edge cases -------------------------------------------------------
    def test_product_without_inventory_row_shows_zero_stock(self):
        self.draft([(self.p1, 2)])
        Inventory.objects.filter(product=self.p1).delete()
        row = self.rows()[self.p1.id]
        self.assertEqual((row["in_stock"], row["reserved"], row["available_after_drafts"]), (0, 2, -2))

    def test_soft_deleted_product_is_hidden_everywhere(self):
        self.draft([(self.p1, 2), (self.p2, 1)])
        Product.objects.filter(pk=self.p1.pk).update(is_deleted=True)
        self.assertEqual(set(self.rows()), {self.p2.id})
        self.assertEqual(self.get(DraftStockSummaryView, self.admin).data["products_count"], 1)
        self.assertEqual(
            self.get(DraftStockInvoicesView, self.admin, product_id=self.p1.id).status_code, 404,
        )

    def test_pagination_past_one_page_keeps_query_count_flat(self):
        # Direct row creation (not services) so 27 products stay fast; the
        # selector only reads Invoice/InvoiceItem/Inventory.
        invoice = Invoice.objects.create(
            bill_number="TEST-DS-0001", customer=self.customer,
            status=Invoice.Status.DRAFT, created_by=self.admin,
        )
        for i in range(27):
            product = Product.objects.create(name=f"Bulk {i:02d}", code=f"B{i:02d}", category=self.category)
            Inventory.objects.create(product=product, quantity=10)
            InvoiceItem.objects.create(invoice=invoice, product=product, quantity=1)

        page1 = self.get(DraftStockListView, self.admin, {"page": 1})
        page2 = self.get(DraftStockListView, self.admin, {"page": 2})
        self.assertEqual(page1.data["count"], 27)
        self.assertEqual(page1.data["total_pages"], 2)
        self.assertEqual(len(page1.data["results"]), 25)
        self.assertEqual(len(page2.data["results"]), 2)

        with CaptureQueriesContext(connection) as ctx:
            self.get(DraftStockListView, self.admin, {"page": 1})
        self.assertLessEqual(len(ctx), 3)
        with CaptureQueriesContext(connection) as ctx:
            self.get(DraftStockListView, self.admin, {"page": 2})
        self.assertLessEqual(len(ctx), 3)

