from datetime import date, datetime, time
from decimal import Decimal

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from billing.models import Invoice
from billing.services import (
    accept_return, confirm_invoice, create_customer, create_invoice,
    create_payment, create_return, set_invoice_item_shelf_allocations,
    set_return_item_shelf_allocations,
)
from purchases.models import Category, LostInventoryRecord, Product, Shelf
from payment_methods.models import PaymentMethod
from purchases.services import (
    accept_purchase_return, confirm_purchase_order, create_lost_inventory_record,
    create_purchase_order, create_purchase_return, create_supplier,
    set_purchase_item_shelf_allocations, set_purchase_return_item_shelf_allocations,
)
from rates.services import create_rate
from sales_man.services import create_link_name, create_sales_man
from users.models import User

from .views import (
    CashCollectedReportView, CustomerReturnsReportView, ExpensesReportPrintView,
    InvoicesReportView, InventoryValuationReportView, LostInventoryReportView,
    ProfitMarginReportView, StockMovementReportView,
)


def make_admin(email="admin@example.com"):
    return User.objects.create_user(
        email=email, password="Adm1n-secret!", first_name="Admin",
        last_name="User", is_staff=True,
    )


class ReportsTestBase(TestCase):
    def setUp(self):
        self.factory = APIRequestFactory()
        self.admin = make_admin()
        self.category = Category.objects.create(name="Cat A")
        self.shelf = Shelf.objects.create(name="Shelf A")
        self.supplier = create_supplier(name="Ali Traders", code="ALI", user=self.admin)
        self.customer = create_customer(name="Big Mart", code="BM", address="Main St", user=self.admin)

    def make_stocked_product(self, code="P001", name="Product 1", *, stock=10):
        product = Product.objects.create(
            name=name, code=code, category=self.category,
        )
        create_rate(product_id=product.id, selling_price=Decimal("100"), user=self.admin)
        order = create_purchase_order(
            supplier_id=self.supplier.id,
            items=[{"product_id": product.id, "quantity": stock, "unit_price": Decimal("50")}],
            user=self.admin,
        )
        for item in order.items.all():
            set_purchase_item_shelf_allocations(
                purchase_item_id=item.id,
                allocations=[{"shelf_id": self.shelf.id, "quantity": item.quantity}],
                user=self.admin,
            )
        confirm_purchase_order(order_id=order.id, user=self.admin)
        return product

    def make_confirmed_invoice(self, product, quantity=2, *, confirmed_on=None):
        invoice = create_invoice(
            customer_id=self.customer.id,
            items=[{"product_id": product.id, "quantity": quantity}],
            user=self.admin,
        )
        for item in invoice.items.all():
            set_invoice_item_shelf_allocations(
                invoice_item_id=item.id,
                allocations=[{"shelf_id": self.shelf.id, "quantity": item.quantity}],
                user=self.admin,
            )
        invoice = confirm_invoice(invoice_id=invoice.id, user=self.admin)
        if confirmed_on is not None:
            aware = timezone.make_aware(datetime.combine(confirmed_on, time(12, 0)))
            Invoice.objects.filter(pk=invoice.pk).update(confirmed_at=aware)
            invoice.refresh_from_db()
        return invoice


class InventoryValuationAvgCostTests(ReportsTestBase):
    """
    avg_unit_cost: Inventory.avg_unit_cost, a frozen moving-average updated
    only by purchases and accepted purchase returns (fixed 2026-09-14,
    extended to purchase returns 2026-09-15). total_value: the TRUE live FIFO
    valuation (reverted 2026-09-14 after making it WAC-derived broke the
    Balance Sheet's reconciliation with FIFO-based COGS-at-sale — see
    get_inventory_valuation_report_data's docstring). The two figures agree
    only when a product's true remaining-batch cost hasn't drifted from its
    average — see test_total_value_diverges_from_avg_cost_after_a_return
    for the case where they don't (a sale after a return).
    """

    def test_moving_average_across_two_purchases_at_different_costs(self):
        from purchases.models import Inventory
        from reports.selectors import get_inventory_valuation_report_data

        product = self.make_stocked_product(stock=10)  # unit_cost=50 -> avg=50
        # Second purchase at a different cost — same product, new PO.
        order = create_purchase_order(
            supplier_id=self.supplier.id,
            items=[{"product_id": product.id, "quantity": 10, "unit_price": Decimal("70")}],
            user=self.admin,
        )
        for item in order.items.all():
            set_purchase_item_shelf_allocations(
                purchase_item_id=item.id,
                allocations=[{"shelf_id": self.shelf.id, "quantity": item.quantity}],
                user=self.admin,
            )
        confirm_purchase_order(order_id=order.id, user=self.admin)

        # (10*50 + 10*70) / 20 = 60
        inv = Inventory.objects.get(product=product)
        self.assertEqual(inv.avg_unit_cost, Decimal("60.0000"))

        rows = get_inventory_valuation_report_data()
        row = next(r for r in rows if r["product_id"] == product.id)
        self.assertEqual(row["avg_unit_cost"], Decimal("60.0000"))
        # No depletion has happened yet, so both batches are still fully
        # intact — true FIFO total_value and avg*qty coincide here (this is
        # NOT a guaranteed identity in general, see the divergence test below).
        self.assertEqual(row["total_value"], Decimal("1200.0000"))
        self.assertEqual(row["total_value"], row["quantity_on_hand"] * row["avg_unit_cost"])

    def test_total_value_diverges_from_avg_cost_after_a_return(self):
        """
        Proves total_value is the true live FIFO valuation, NOT
        avg_unit_cost * quantity_on_hand — the exact scenario that broke the
        Balance Sheet when total_value was briefly WAC-derived (2026-09-14).

        Since 2026-09-15 an accepted purchase return moves avg_unit_cost by
        the returned batch's own cost, so a return alone keeps the two
        figures aligned (asserted below). They diverge once a SALE follows:
        FIFO consumes the cheap batch, but sales never touch the average.
        """
        from purchases.models import Inventory
        from reports.selectors import get_inventory_valuation_report_data

        product = self.make_stocked_product(stock=10)  # unit_cost=50 -> batch A
        order_a = product.purchase_items.select_related("order").first().order
        order_b = create_purchase_order(
            supplier_id=self.supplier.id,
            items=[{"product_id": product.id, "quantity": 10, "unit_price": Decimal("70")}],
            user=self.admin,
        )
        for item in order_b.items.all():
            set_purchase_item_shelf_allocations(
                purchase_item_id=item.id,
                allocations=[{"shelf_id": self.shelf.id, "quantity": item.quantity}],
                user=self.admin,
            )
        confirm_purchase_order(order_id=order_b.id, user=self.admin)
        # avg = 60, qty = 20, true total_value = 10*50 + 10*70 = 1200

        # Return 4 units from batch A (cost 50) — the TRUE remaining value
        # drops by exactly 4*50=200, and avg_unit_cost moves by that same
        # batch's own cost: (60*20 - 50*4) / 16 = 62.5.
        item_a = order_a.items.first()
        ret = create_purchase_return(
            order_id=order_a.id,
            items=[{"purchase_item_id": item_a.id, "quantity": 4}],
            user=self.admin,
        )
        for return_item in ret.items.all():
            set_purchase_return_item_shelf_allocations(
                return_item_id=return_item.id,
                allocations=[{"shelf_id": self.shelf.id, "quantity": return_item.quantity}],
                user=self.admin,
            )
        accept_purchase_return(return_id=ret.id, user=self.admin)

        inv = Inventory.objects.get(product=product)
        self.assertEqual(inv.avg_unit_cost, Decimal("62.5000"))  # moved by the returned batch's cost
        self.assertEqual(inv.quantity, 16)

        row = next(r for r in get_inventory_valuation_report_data() if r["product_id"] == product.id)
        self.assertEqual(row["avg_unit_cost"], Decimal("62.5000"))
        self.assertEqual(row["total_value"], Decimal("1000.0000"))  # 6*50 + 10*70, true FIFO
        # A return reverses at the batch's own cost, so here the two agree.
        self.assertEqual(row["total_value"], row["quantity_on_hand"] * row["avg_unit_cost"])

        # Now SELL 4 units: FIFO takes them from the cheap (50) batch, but a
        # sale never moves avg_unit_cost (it stays 62.5). True FIFO value is
        # 2*50 + 10*70 = 800; avg*qty would claim 12*62.5 = 750.
        self.make_confirmed_invoice(product, quantity=4)

        inv.refresh_from_db()
        self.assertEqual(inv.avg_unit_cost, Decimal("62.5000"))  # sales are neutral
        self.assertEqual(inv.quantity, 12)

        row = next(r for r in get_inventory_valuation_report_data() if r["product_id"] == product.id)
        self.assertEqual(row["avg_unit_cost"], Decimal("62.5000"))
        self.assertEqual(row["total_value"], Decimal("800.0000"))  # true FIFO
        # The identity does NOT hold here — proves total_value is genuinely
        # independent of avg_unit_cost, not silently derived from it.
        self.assertNotEqual(row["total_value"], row["quantity_on_hand"] * row["avg_unit_cost"])

    def test_report_query_count_flat_regardless_of_batch_count(self):
        product = self.make_stocked_product(stock=5)
        view = InventoryValuationReportView.as_view()

        def count():
            request = self.factory.get("/reports/inventory-valuation/")
            force_authenticate(request, user=self.admin)
            with CaptureQueriesContext(connection) as ctx:
                response = view(request)
                response.render()
            self.assertEqual(response.status_code, 200)
            return len(ctx.captured_queries)

        baseline = count()
        for i in range(4):
            order = create_purchase_order(
                supplier_id=self.supplier.id,
                items=[{"product_id": product.id, "quantity": 5, "unit_price": Decimal(f"{50 + i}")}],
                user=self.admin,
            )
            for item in order.items.all():
                set_purchase_item_shelf_allocations(
                    purchase_item_id=item.id,
                    allocations=[{"shelf_id": self.shelf.id, "quantity": item.quantity}],
                    user=self.admin,
                )
            confirm_purchase_order(order_id=order.id, user=self.admin)
        grown = count()
        self.assertEqual(baseline, grown)


class BackfillInventoryAvgCostTests(ReportsTestBase):
    def test_backfill_reconstructs_from_history_and_is_idempotent(self):
        from django.core.management import call_command
        from purchases.models import Inventory

        product = self.make_stocked_product(stock=10)  # unit_cost=50
        # Field defaults to 0 until the backfill runs, even though a real
        # purchase already happened — simulates upgrading pre-existing data.
        Inventory.objects.filter(product=product).update(avg_unit_cost=0)

        call_command("backfill_inventory_avg_cost", verbosity=0)
        first = Inventory.objects.get(product=product).avg_unit_cost
        self.assertEqual(first, Decimal("50.0000"))

        # Re-run without --force: already-seeded (non-zero) rows are left
        # alone, so a later purchase's effect on avg_unit_cost isn't wiped.
        order = create_purchase_order(
            supplier_id=self.supplier.id,
            items=[{"product_id": product.id, "quantity": 10, "unit_price": Decimal("70")}],
            user=self.admin,
        )
        for item in order.items.all():
            set_purchase_item_shelf_allocations(
                purchase_item_id=item.id,
                allocations=[{"shelf_id": self.shelf.id, "quantity": item.quantity}],
                user=self.admin,
            )
        confirm_purchase_order(order_id=order.id, user=self.admin)
        after_purchase = Inventory.objects.get(product=product).avg_unit_cost
        self.assertEqual(after_purchase, Decimal("60.0000"))

        call_command("backfill_inventory_avg_cost", verbosity=0)
        self.assertEqual(Inventory.objects.get(product=product).avg_unit_cost, after_purchase)

    def test_backfill_corrects_a_snapshot_already_skewed_by_a_past_return(self):
        """
        The whole reason this command replays full history instead of
        seeding from today's live batch-walk: a return (and a sale) that
        already happened has already changed which batch has how much
        remaining_quantity, so "today's live snapshot" is the WRONG number
        for any product with that history.

        Since 2026-09-15 the replay counts a purchase return at the
        returned batch's own cost (like the live formula does), and still
        treats sales as neutral — see backfill_inventory_avg_cost.
        """
        from django.core.management import call_command
        from purchases.models import Inventory

        product, order_a = self.make_product_with_two_cost_batches()  # 10@50 + 10@70

        # Accept a return of 4 units specifically from the 50-cost batch —
        # this is exactly what skews a live batch-walk (remaining: 6@50 + 10@70).
        item_a = order_a.items.first()
        ret = create_purchase_return(
            order_id=order_a.id,
            items=[{"purchase_item_id": item_a.id, "quantity": 4}],
            user=self.admin,
        )
        for return_item in ret.items.all():
            set_purchase_return_item_shelf_allocations(
                return_item_id=return_item.id,
                allocations=[{"shelf_id": self.shelf.id, "quantity": return_item.quantity}],
                user=self.admin,
            )
        accept_purchase_return(return_id=ret.id, user=self.admin)

        # Then SELL 4 units: FIFO takes them from the cheap batch (remaining
        # becomes 2@50 + 10@70, qty 12), but a sale never moves the average.
        self.make_confirmed_invoice(product, quantity=4)

        # Simulate this row predating the fix: avg_unit_cost never seeded.
        Inventory.objects.filter(product=product).update(avg_unit_cost=0)

        call_command("backfill_inventory_avg_cost", verbosity=0)

        reconstructed = Inventory.objects.get(product=product).avg_unit_cost
        # True historical average: both purchases, then the return at ITS
        # batch's cost — (60*20 - 50*4) / 16 = 62.5 — and the sale neutral.
        self.assertEqual(reconstructed, Decimal("62.5000"))
        # What the OLD (wrong) "seed from today's live snapshot" approach
        # would have produced instead — proves this isn't a no-op scenario:
        # remaining batches are 2@50 + 10@70 = 100+700=800, qty=12 -> 66.6667.
        self.assertNotEqual(reconstructed, Decimal("66.6667"))
        # And the return really was counted (ignoring it would leave 60).
        self.assertNotEqual(reconstructed, Decimal("60.0000"))

    def make_product_with_two_cost_batches(self):
        """Returns (product, order_a) — order_a is the first (50-cost) PO,
        so callers can return specifically from that batch."""
        product = self.make_stocked_product(stock=10)  # unit_cost=50
        order_a = product.purchase_items.select_related("order").first().order
        order_b = create_purchase_order(
            supplier_id=self.supplier.id,
            items=[{"product_id": product.id, "quantity": 10, "unit_price": Decimal("70")}],
            user=self.admin,
        )
        for item in order_b.items.all():
            set_purchase_item_shelf_allocations(
                purchase_item_id=item.id,
                allocations=[{"shelf_id": self.shelf.id, "quantity": item.quantity}],
                user=self.admin,
            )
        confirm_purchase_order(order_id=order_b.id, user=self.admin)
        return product, order_a

    def test_replay_accounts_for_a_sale_between_two_purchases(self):
        """
        Proves this is a true chronological event replay, not just a
        quantity-weighted sum over every purchase ever made (which would be
        WRONG whenever stock was depleted by a sale before a later
        purchase): buy 10@50 (avg=50, qty=10) -> sell 8 (qty=2, avg still
        50) -> buy 10@70. True perpetual-average result: (2*50 + 10*70) /
        12 = 66.6667. A naive "sum every purchase ever" shortcut would give
        (10*50 + 10*70)/20 = 60 instead — this test fails against that
        shortcut and passes against a real event-order replay.
        """
        from django.core.management import call_command
        from purchases.models import Inventory

        product = self.make_stocked_product(stock=10)  # unit_cost=50

        customer = create_customer(name="Cust A", code="CUSTA", address="x", user=self.admin)
        invoice = create_invoice(
            customer_id=customer.id,
            items=[{"product_id": product.id, "quantity": 8}],
            user=self.admin,
        )
        for inv_item in invoice.items.all():
            set_invoice_item_shelf_allocations(
                invoice_item_id=inv_item.id,
                allocations=[{"shelf_id": self.shelf.id, "quantity": inv_item.quantity}],
                user=self.admin,
            )
        confirm_invoice(invoice_id=invoice.id, user=self.admin)

        order_b = create_purchase_order(
            supplier_id=self.supplier.id,
            items=[{"product_id": product.id, "quantity": 10, "unit_price": Decimal("70")}],
            user=self.admin,
        )
        for item in order_b.items.all():
            set_purchase_item_shelf_allocations(
                purchase_item_id=item.id,
                allocations=[{"shelf_id": self.shelf.id, "quantity": item.quantity}],
                user=self.admin,
            )
        confirm_purchase_order(order_id=order_b.id, user=self.admin)

        # This purchase already ran under the fixed sync_inventory, so the
        # live value is already correct — confirm it directly.
        self.assertEqual(
            Inventory.objects.get(product=product).avg_unit_cost.quantize(Decimal("0.0001")),
            ((Decimal("2") * 50 + Decimal("10") * 70) / Decimal("12")).quantize(Decimal("0.0001")),
        )

        # Now prove the BACKFILL command reconstructs the same correct
        # number from scratch, via full replay (not a naive sum).
        Inventory.objects.filter(product=product).update(avg_unit_cost=0)
        call_command("backfill_inventory_avg_cost", verbosity=0)
        reconstructed = Inventory.objects.get(product=product).avg_unit_cost
        self.assertEqual(
            reconstructed.quantize(Decimal("0.0001")),
            ((Decimal("2") * 50 + Decimal("10") * 70) / Decimal("12")).quantize(Decimal("0.0001")),
        )
        naive_sum_shortcut = (Decimal("10") * 50 + Decimal("10") * 70) / Decimal("20")
        self.assertNotEqual(reconstructed, naive_sum_shortcut)


class DateRangeFilterBoundaryTests(ReportsTestBase):
    """
    The __date cast → half-open datetime range rewrite must select exactly
    the same local calendar day as before — these pin the day boundary.
    """

    def invoices_report(self, **params):
        request = self.factory.get("/reports/invoices/", params)
        force_authenticate(request, user=self.admin)
        return InvoicesReportView.as_view()(request)

    def test_exact_date_filter_includes_only_that_local_day(self):
        product = self.make_stocked_product()
        day = date(2026, 3, 15)
        on_day = self.make_confirmed_invoice(product, confirmed_on=day)
        self.make_confirmed_invoice(product, confirmed_on=date(2026, 3, 16))

        response = self.invoices_report(date="2026-03-15")
        ids = [r["id"] for r in response.data["results"]]
        self.assertEqual(ids, [on_day.id])
        self.assertEqual(response.data["stats"]["total_invoices"], 1)

    def test_date_range_is_inclusive_of_both_endpoints(self):
        product = self.make_stocked_product()
        first = self.make_confirmed_invoice(product, confirmed_on=date(2026, 3, 10))
        last = self.make_confirmed_invoice(product, confirmed_on=date(2026, 3, 12))
        self.make_confirmed_invoice(product, confirmed_on=date(2026, 3, 13))  # outside range

        response = self.invoices_report(date_from="2026-03-10", date_to="2026-03-12")
        ids = {r["id"] for r in response.data["results"]}
        self.assertEqual(ids, {first.id, last.id})

    def test_lost_inventory_report_date_filter_uses_record_created_at(self):
        product = self.make_stocked_product(stock=20)
        record = create_lost_inventory_record(
            items=[{
                "product_id": product.id, "quantity": 2, "reason": "damaged",
                "shelf_allocations": [{"shelf_id": self.shelf.id, "quantity": 2}],
            }],
            user=self.admin,
        )
        day = date(2026, 4, 1)
        LostInventoryRecord.objects.filter(pk=record.pk).update(
            created_at=timezone.make_aware(datetime.combine(day, time(9, 0))),
        )

        request = self.factory.get("/reports/lost-inventory/", {"date": "2026-04-01"})
        force_authenticate(request, user=self.admin)
        response = LostInventoryReportView.as_view()(request)
        self.assertEqual(response.data["count"], 1)

        request = self.factory.get("/reports/lost-inventory/", {"date": "2026-04-02"})
        force_authenticate(request, user=self.admin)
        response = LostInventoryReportView.as_view()(request)
        self.assertEqual(response.data["count"], 0)


class SearchTests(ReportsTestBase):
    def test_inventory_valuation_search_via_search_q(self):
        self.make_stocked_product(code="STL01", name="Steel Rod")
        self.make_stocked_product(code="CPR01", name="Copper Wire")

        request = self.factory.get("/reports/inventory-valuation/", {"search": "STEEL"})
        force_authenticate(request, user=self.admin)
        response = InventoryValuationReportView.as_view()(request)
        self.assertEqual([r["product_name"] for r in response.data["results"]], ["Steel Rod"])

        request = self.factory.get("/reports/inventory-valuation/", {"search": "CPR01"})
        force_authenticate(request, user=self.admin)
        response = InventoryValuationReportView.as_view()(request)
        self.assertEqual([r["product_code"] for r in response.data["results"]], ["CPR01"])

    def test_stock_movement_search_matches_in_both_filtered_and_unfiltered_branches(self):
        product = self.make_stocked_product(code="STL01", name="Steel Rod")
        self.make_stocked_product(code="CPR01", name="Copper Wire")

        # No date filter — reads ProductStockMovement directly.
        request = self.factory.get("/reports/stock-movement/", {"search": "steel"})
        force_authenticate(request, user=self.admin)
        response = StockMovementReportView.as_view()(request)
        self.assertEqual([r["product_code"] for r in response.data["results"]], ["STL01"])

        # With a date filter — live per-window aggregation branch.
        today = timezone.localdate().isoformat()
        request = self.factory.get(
            "/reports/stock-movement/", {"date_from": today, "date_to": today, "search": "steel"},
        )
        force_authenticate(request, user=self.admin)
        response = StockMovementReportView.as_view()(request)
        self.assertEqual([r["product_code"] for r in response.data["results"]], ["STL01"])

    def test_stock_movement_date_filter_includes_data_entry_opening_stock_purchases(self):
        # Regression: _stock_movement_totals_by_product's date-filtered
        # aggregation used to exclude order__is_data_entry purchases, so an
        # opening-stock addition (e.g. from the Data Entry app) showed 0
        # "purchased" the moment ANY date filter was applied, even though
        # the no-filter path (reading ProductStockMovement directly) always
        # showed it correctly.
        from data_entry.services import create_opening_stock

        product = Product.objects.create(name="Max Blue", code="MAX-BLU", category=self.category)
        create_rate(product_id=product.id, selling_price=Decimal("100"), user=self.admin)
        sys_supplier = create_supplier(name="Opening Stock", code="SYS-OPENING", user=self.admin)

        create_opening_stock(
            items=[{
                "product_id": product.id, "quantity": 2, "unit_price": Decimal("50"),
                "shelf_id": self.shelf.id,
            }],
            user=self.admin,
        )

        today = timezone.localdate().isoformat()
        request = self.factory.get("/reports/stock-movement/", {"date": today, "search": "max"})
        force_authenticate(request, user=self.admin)
        response = StockMovementReportView.as_view()(request)

        rows = {r["product_code"]: r for r in response.data["results"]}
        self.assertEqual(rows["MAX-BLU"]["total_purchased"], 2)
        # search="max" scopes the header stats to just the matching
        # product(s) too (see test below) — exact, not just >=.
        self.assertEqual(response.data["stats"]["total_purchased"], 2)

    def test_stock_movement_header_stats_scoped_by_search(self):
        # search should scope the header "total_purchased" etc. to only the
        # matching products — no search means every product; search="max"
        # means only products matching "max". Covers both the no-date-filter
        # (all-time, live-aggregated-because-of-search) and date-filtered cases.
        max_product = self.make_stocked_product(code="MAX01", name="Max Blue", stock=5)
        self.make_stocked_product(code="STL01", name="Steel Rod", stock=7)

        # No search — stats cover both products (5 + 7 = 12).
        request = self.factory.get("/reports/stock-movement/", {})
        force_authenticate(request, user=self.admin)
        response = StockMovementReportView.as_view()(request)
        self.assertEqual(response.data["stats"]["total_purchased"], 12)

        # search="max", no date filter — stats scoped to MAX01 only (5),
        # not the company-wide total (12).
        request = self.factory.get("/reports/stock-movement/", {"search": "max"})
        force_authenticate(request, user=self.admin)
        response = StockMovementReportView.as_view()(request)
        self.assertEqual(response.data["stats"]["total_purchased"], 5)
        self.assertEqual([r["product_code"] for r in response.data["results"]], ["MAX01"])

        # search="max" WITH a date filter too — still scoped to MAX01 only.
        today = timezone.localdate().isoformat()
        request = self.factory.get("/reports/stock-movement/", {"date": today, "search": "max"})
        force_authenticate(request, user=self.admin)
        response = StockMovementReportView.as_view()(request)
        self.assertEqual(response.data["stats"]["total_purchased"], 5)

    def test_stock_movement_search_scoped_stats_query_count_flat(self):
        # Query count for a search-scoped stats call must not grow with the
        # number of UNRELATED products in the system — search_q() resolves
        # matching product ids first (one indexed query), then every one of
        # the 6 aggregation queries is scoped to just those ids. This is
        # what keeps the endpoint fast regardless of company size.
        self.make_stocked_product(code="MAX01", name="Max Blue")
        baseline_request = self.factory.get("/reports/stock-movement/", {"search": "max"})
        force_authenticate(baseline_request, user=self.admin)
        with CaptureQueriesContext(connection) as ctx_baseline:
            StockMovementReportView.as_view()(baseline_request)
        baseline_count = len(ctx_baseline.captured_queries)

        for i in range(10):
            self.make_stocked_product(code=f"OTH{i}", name=f"Other Product {i}")

        grown_request = self.factory.get("/reports/stock-movement/", {"search": "max"})
        force_authenticate(grown_request, user=self.admin)
        with CaptureQueriesContext(connection) as ctx_grown:
            StockMovementReportView.as_view()(grown_request)
        grown_count = len(ctx_grown.captured_queries)

        self.assertEqual(baseline_count, grown_count)


class SalesManReportFilterTests(ReportsTestBase):
    """
    Invoices/Cash Collected/Customer Returns/Profit-Margin reports each
    accept sales_man_id and sales_man_link_name_id, combinable with the
    existing date filters (AND) and with each other.
    """

    def setUp(self):
        super().setUp()
        self.sm1 = create_sales_man(name="sale_man_1", code="SM1", user=self.admin)
        self.sm2 = create_sales_man(name="sale_man_2", code="SM2", user=self.admin)
        self.link_fsd = create_link_name(sales_man_id=self.sm1.id, name="FSD", user=self.admin)
        self.link_loh = create_link_name(sales_man_id=self.sm1.id, name="LOH", user=self.admin)
        self.link_os = create_link_name(sales_man_id=self.sm2.id, name="OS", user=self.admin)

        self.cust_fsd = create_customer(
            name="FSD Cust", sales_man_link_name_id=self.link_fsd.id, code_suffix="001",
            address="x", user=self.admin,
        )
        self.cust_loh = create_customer(
            name="LOH Cust", sales_man_link_name_id=self.link_loh.id, code_suffix="001",
            address="x", user=self.admin,
        )
        self.cust_os = create_customer(
            name="OS Cust", sales_man_link_name_id=self.link_os.id, code_suffix="001",
            address="x", user=self.admin,
        )

    def _confirmed_invoice_for(self, customer, product, quantity=2):
        invoice = create_invoice(
            customer_id=customer.id, items=[{"product_id": product.id, "quantity": quantity}],
            user=self.admin,
        )
        for item in invoice.items.all():
            set_invoice_item_shelf_allocations(
                invoice_item_id=item.id,
                allocations=[{"shelf_id": self.shelf.id, "quantity": item.quantity}],
                user=self.admin,
            )
        return confirm_invoice(invoice_id=invoice.id, user=self.admin)

    def test_invoices_report_scopes_by_sales_man_and_link_name(self):
        product = self.make_stocked_product(stock=20)
        inv_fsd = self._confirmed_invoice_for(self.cust_fsd, product)
        inv_loh = self._confirmed_invoice_for(self.cust_loh, product)
        inv_os = self._confirmed_invoice_for(self.cust_os, product)

        request = self.factory.get("/reports/invoices/", {"sales_man_id": self.sm1.id})
        force_authenticate(request, user=self.admin)
        response = InvoicesReportView.as_view()(request)
        ids = {r["id"] for r in response.data["results"]}
        self.assertEqual(ids, {inv_fsd.id, inv_loh.id})
        self.assertEqual(response.data["stats"]["total_invoices"], 2)

        # Narrowed further by link name — only FSD's own customer.
        request = self.factory.get(
            "/reports/invoices/", {"sales_man_id": self.sm1.id, "sales_man_link_name_id": self.link_fsd.id},
        )
        force_authenticate(request, user=self.admin)
        response = InvoicesReportView.as_view()(request)
        ids = {r["id"] for r in response.data["results"]}
        self.assertEqual(ids, {inv_fsd.id})

        # sm2 never touches sm1's invoices.
        request = self.factory.get("/reports/invoices/", {"sales_man_id": self.sm2.id})
        force_authenticate(request, user=self.admin)
        response = InvoicesReportView.as_view()(request)
        ids = {r["id"] for r in response.data["results"]}
        self.assertEqual(ids, {inv_os.id})

    def test_invoices_report_combines_sales_man_with_date_filter(self):
        product = self.make_stocked_product(stock=20)
        inv_fsd = self._confirmed_invoice_for(self.cust_fsd, product)
        Invoice.objects.filter(pk=inv_fsd.pk).update(
            confirmed_at=timezone.make_aware(datetime.combine(date(2026, 5, 1), time(12, 0))),
        )
        inv_loh = self._confirmed_invoice_for(self.cust_loh, product)
        Invoice.objects.filter(pk=inv_loh.pk).update(
            confirmed_at=timezone.make_aware(datetime.combine(date(2026, 5, 5), time(12, 0))),
        )

        request = self.factory.get(
            "/reports/invoices/", {"sales_man_id": self.sm1.id, "date": "2026-05-01"},
        )
        force_authenticate(request, user=self.admin)
        response = InvoicesReportView.as_view()(request)
        ids = {r["id"] for r in response.data["results"]}
        self.assertEqual(ids, {inv_fsd.id})

    def test_cash_collected_report_scopes_by_sales_man(self):
        cash = PaymentMethod.objects.get_or_create(name="Cash", defaults={"balance": Decimal("1000000")})[0]
        product = self.make_stocked_product(stock=20)
        inv_fsd = self._confirmed_invoice_for(self.cust_fsd, product)
        inv_os = self._confirmed_invoice_for(self.cust_os, product)
        create_payment(
            invoice_id=inv_fsd.id, amount=Decimal("50"), method_allocations=[(cash, Decimal("50"))],
            payment_date=date(2026, 1, 1), user=self.admin,
        )
        create_payment(
            invoice_id=inv_os.id, amount=Decimal("30"), method_allocations=[(cash, Decimal("30"))],
            payment_date=date(2026, 1, 1), user=self.admin,
        )

        request = self.factory.get("/reports/cash-collected/", {"sales_man_id": self.sm1.id})
        force_authenticate(request, user=self.admin)
        response = CashCollectedReportView.as_view()(request)
        self.assertEqual(response.data["stats"]["total_payments"], 1)
        self.assertEqual(Decimal(response.data["stats"]["total_cash_collected"]), Decimal("50"))

    def test_customer_returns_report_scopes_by_sales_man(self):
        product = self.make_stocked_product(stock=20)
        inv_fsd = self._confirmed_invoice_for(self.cust_fsd, product, quantity=4)
        inv_os = self._confirmed_invoice_for(self.cust_os, product, quantity=4)

        def accept_one_return(invoice):
            item = invoice.items.first()
            ret = create_return(
                invoice_id=invoice.id, items=[{"invoice_item_id": item.id, "quantity": 1}], user=self.admin,
            )
            for ri in ret.items.all():
                set_return_item_shelf_allocations(
                    return_item_id=ri.id, allocations=[{"shelf_id": self.shelf.id, "quantity": ri.quantity}],
                    user=self.admin,
                )
            return accept_return(return_id=ret.id, user=self.admin)

        accept_one_return(inv_fsd)
        accept_one_return(inv_os)

        request = self.factory.get("/reports/customer-returns/", {"sales_man_id": self.sm1.id})
        force_authenticate(request, user=self.admin)
        response = CustomerReturnsReportView.as_view()(request)
        self.assertEqual(response.data["stats"]["total_returns"], 1)

    def test_stock_movement_report_scopes_sold_and_returned_only_by_sales_man(self):
        product = self.make_stocked_product(stock=20)
        inv_fsd = self._confirmed_invoice_for(self.cust_fsd, product, quantity=4)
        self._confirmed_invoice_for(self.cust_loh, product, quantity=3)
        self._confirmed_invoice_for(self.cust_os, product, quantity=5)

        item = inv_fsd.items.first()
        ret = create_return(
            invoice_id=inv_fsd.id, items=[{"invoice_item_id": item.id, "quantity": 1}], user=self.admin,
        )
        for ri in ret.items.all():
            set_return_item_shelf_allocations(
                return_item_id=ri.id, allocations=[{"shelf_id": self.shelf.id, "quantity": ri.quantity}],
                user=self.admin,
            )
        accept_return(return_id=ret.id, user=self.admin)

        def fetch(params):
            request = self.factory.get("/reports/stock-movement/", params)
            force_authenticate(request, user=self.admin)
            return StockMovementReportView.as_view()(request)

        # sm1 owns FSD (4 sold, 1 returned) + LOH (3 sold); purchased/lost/found are zeroed.
        response = fetch({"sales_man_id": self.sm1.id})
        self.assertEqual(response.status_code, 200)
        stats = response.data["stats"]
        self.assertEqual(stats["total_sold"], 7)
        self.assertEqual(stats["total_sale_returned"], 1)
        self.assertEqual(stats["total_purchased"], 0)
        self.assertEqual(stats["total_purchase_returned"], 0)
        self.assertEqual(stats["total_lost"], 0)
        self.assertEqual(stats["total_found"], 0)

        # Narrowed by link name — only FSD.
        response = fetch({"sales_man_id": self.sm1.id, "sales_man_link_name_id": self.link_fsd.id})
        self.assertEqual(response.data["stats"]["total_sold"], 4)

        # A sales man with no sales yields no rows.
        sm3 = create_sales_man(name="sale_man_3", code="SM3", user=self.admin)
        response = fetch({"sales_man_id": sm3.id})
        self.assertEqual(response.data["count"], 0)

        # Combines with a date filter (AND).
        response = fetch({"sales_man_id": self.sm1.id, "date": "2000-01-01"})
        self.assertEqual(response.data["count"], 0)

    def test_profit_margin_report_gross_and_net_stay_scoped_together(self):
        """
        Regression guard: sales_man_id must reach BOTH halves of the profit
        margin stats (gross from invoices, net-of-returns from
        get_customer_returns_report_queryset) — otherwise net could include
        another sales man's returns while gross stays scoped.
        """
        product = self.make_stocked_product(stock=20)
        inv_fsd = self._confirmed_invoice_for(self.cust_fsd, product, quantity=4)
        inv_os = self._confirmed_invoice_for(self.cust_os, product, quantity=4)

        def accept_one_return(invoice):
            item = invoice.items.first()
            ret = create_return(
                invoice_id=invoice.id, items=[{"invoice_item_id": item.id, "quantity": 1}], user=self.admin,
            )
            for ri in ret.items.all():
                set_return_item_shelf_allocations(
                    return_item_id=ri.id, allocations=[{"shelf_id": self.shelf.id, "quantity": ri.quantity}],
                    user=self.admin,
                )
            return accept_return(return_id=ret.id, user=self.admin)

        accept_one_return(inv_fsd)
        accept_one_return(inv_os)  # different sales man — must NOT leak into sm1's net figures

        request = self.factory.get("/reports/profit-margin/", {"sales_man_id": self.sm1.id})
        force_authenticate(request, user=self.admin)
        response = ProfitMarginReportView.as_view()(request)
        stats = response.data["stats"]
        self.assertEqual(stats["total_invoices"], 1)
        # net_revenue = gross revenue (fsd only) minus fsd's OWN return only
        # (1 unit returned at the 100/unit selling price snapshotted on the
        # invoice item) — sm2's return must NOT be subtracted here.
        expected_net_revenue = inv_fsd.grand_total - Decimal("100")
        self.assertEqual(Decimal(stats["net_revenue"]), expected_net_revenue)

    def test_unrelated_print_view_ignores_sales_man_param(self):
        """
        A report that does NOT support sales-man scoping (Expenses) must
        silently ignore the param rather than crash — proves
        supports_sales_man_filter correctly isolates the 4 opted-in reports
        from the other print views sharing BaseReportPrintView.
        """
        request = self.factory.get("/reports/expenses/print/", {"sales_man_id": self.sm1.id})
        force_authenticate(request, user=self.admin)
        response = ExpensesReportPrintView.as_view()(request)
        self.assertEqual(response.status_code, 200)

    def test_invoices_report_query_count_stable_with_sales_man_filter(self):
        product = self.make_stocked_product(stock=20)
        for _ in range(5):
            self._confirmed_invoice_for(self.cust_fsd, product, quantity=1)

        request = self.factory.get("/reports/invoices/", {"sales_man_id": self.sm1.id, "page_size": 25})
        force_authenticate(request, user=self.admin)
        with CaptureQueriesContext(connection) as ctx:
            InvoicesReportView.as_view()(request)
        # A handful of fixed queries (count, page, select_related joins) —
        # not proportional to the number of matching invoices.
        self.assertLess(len(ctx.captured_queries), 10)

    def test_cash_collected_and_customer_returns_query_counts_stable_with_sales_man_filter(self):
        """
        Both selectors added a new join hop (Payment->Invoice->Customer,
        Return->Invoice->Customer) for the sales-man filter — pin that this
        stays a fixed, small query count rather than growing with row count.
        """
        cash = PaymentMethod.objects.get_or_create(name="Cash", defaults={"balance": Decimal("1000000")})[0]
        product = self.make_stocked_product(stock=20)
        for _ in range(5):
            inv = self._confirmed_invoice_for(self.cust_fsd, product, quantity=1)
            create_payment(
                invoice_id=inv.id, amount=Decimal("10"), method_allocations=[(cash, Decimal("10"))],
                payment_date=date(2026, 1, 1), user=self.admin,
            )

        request = self.factory.get("/reports/cash-collected/", {"sales_man_id": self.sm1.id, "page_size": 25})
        force_authenticate(request, user=self.admin)
        with CaptureQueriesContext(connection) as ctx:
            CashCollectedReportView.as_view()(request)
        self.assertLess(len(ctx.captured_queries), 10)

        request = self.factory.get("/reports/customer-returns/", {"sales_man_id": self.sm1.id, "page_size": 25})
        force_authenticate(request, user=self.admin)
        with CaptureQueriesContext(connection) as ctx:
            CustomerReturnsReportView.as_view()(request)
        self.assertLess(len(ctx.captured_queries), 10)

    def test_print_view_without_sales_man_support_never_describes_it(self):
        """
        Regression guard for the audit-found bug: a report that ignores
        sales_man_id in its actual data must not claim in the PDF header
        that it was scoped to that sales man.
        """
        from .views import _describe_filters

        query_params = {"sales_man_id": str(self.sm1.id)}
        self.assertNotIn("Sales man", _describe_filters(query_params, supports_sales_man_filter=False))
        self.assertIn("Sales man", _describe_filters(query_params, supports_sales_man_filter=True))


class InvoicesReportPaymentStatusFilterTests(ReportsTestBase):
    """?payment_status= on the Invoices report (list, stats, print)."""

    def setUp(self):
        super().setUp()
        self.inv = {}
        for status in ("unpaid", "partial", "paid"):
            self.inv[status] = Invoice.objects.create(
                bill_number=f"BILL-PS-{status}", customer=self.customer,
                status=Invoice.Status.CONFIRMED, payment_status=status,
                grand_total=Decimal("100"), remaining_amount=Decimal("100"),
                confirmed_at=timezone.make_aware(datetime.combine(date(2026, 5, 1), time(12, 0))),
            )

    def _get(self, params, user=None, view=InvoicesReportView):
        request = self.factory.get("/reports/invoices/", params)
        force_authenticate(request, user=user or self.admin)
        return view.as_view()(request)

    def test_each_status_filters_list_and_stats(self):
        for status in ("unpaid", "partial", "paid"):
            response = self._get({"payment_status": status})
            self.assertEqual(response.status_code, 200)
            self.assertEqual({r["id"] for r in response.data["results"]}, {self.inv[status].id})
            # Stats follow the filtered set, not the all-time total.
            self.assertEqual(response.data["stats"]["total_invoices"], 1)

    def test_unpaid_plus_partial(self):
        response = self._get({"payment_status": "unpaid,partial"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            {r["id"] for r in response.data["results"]},
            {self.inv["unpaid"].id, self.inv["partial"].id},
        )
        self.assertEqual(response.data["stats"]["total_invoices"], 2)
        from .views import InvoicesReportPrintView
        self.assertEqual(
            self._get({"payment_status": "unpaid,partial"}, view=InvoicesReportPrintView).status_code, 200,
        )
        self.assertEqual(self._get({"payment_status": "paid,partial"}).status_code, 400)

    def test_no_param_unchanged(self):
        response = self._get({})
        self.assertEqual(len(response.data["results"]), 3)

    def test_combines_with_date_filter(self):
        response = self._get({"payment_status": "paid", "date": "2026-05-01"})
        self.assertEqual({r["id"] for r in response.data["results"]}, {self.inv["paid"].id})
        response = self._get({"payment_status": "paid", "date": "2026-05-02"})
        self.assertEqual(response.data["results"], [])

    def test_invalid_value_is_400(self):
        self.assertEqual(self._get({"payment_status": "bogus"}).status_code, 400)

    def test_normal_user_can_view(self):
        user = User.objects.create_user(
            email="plain@example.com", password="Us3r-secret!", first_name="P", last_name="U",
        )
        self.assertEqual(self._get({"payment_status": "paid"}, user=user).status_code, 200)

    def test_print_view_applies_filter(self):
        from .views import InvoicesReportPrintView
        response = self._get({"payment_status": "paid"}, view=InvoicesReportPrintView)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self._get({"payment_status": "bogus"}, view=InvoicesReportPrintView).status_code, 400)

    def test_query_count_fixed(self):
        with CaptureQueriesContext(connection) as ctx:
            self._get({"payment_status": "partial"})
        self.assertLessEqual(len(ctx), 6, [q["sql"][:80] for q in ctx])
