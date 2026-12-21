"""
Every stock INFLOW (purchase confirm, customer-return accept, lost-inventory
found) puts whatever the user hasn't allocated onto the default shelf — gap
only, manual rows kept, clear error when no default shelf exists.
"""
from decimal import Decimal

from rest_framework.exceptions import ValidationError

from billing.models import Return
from billing.services import accept_return, create_return
from billing.tests import BillingTestBase
from purchases.models import (
    Inventory, LostInventoryRecord, PurchaseItemShelfAllocation, PurchaseOrder, Shelf, ShelfStock,
)
from purchases.services import (
    confirm_purchase_order, create_lost_inventory_record, create_purchase_order,
    create_shelf, delete_shelf, mark_lost_inventory_found, set_default_shelf,
    set_purchase_item_shelf_allocations,
)


def shelf_qty(product, shelf):
    stock = ShelfStock.objects.filter(product=product, shelf=shelf).first()
    return stock.quantity if stock else 0


class AutoShelfInflowBase(BillingTestBase):
    def setUp(self):
        super().setUp()
        self.shelf_b = Shelf.objects.create(name="Shelf B")
        set_default_shelf(pk=self.shelf.id, user=self.admin)   # Shelf A is the default

    def draft_order(self, product, quantity):
        return create_purchase_order(
            supplier_id=self.supplier.id,
            items=[{"product_id": product.id, "quantity": quantity, "unit_price": Decimal("50")}],
            user=self.admin,
        )


class DefaultShelfManagementTests(AutoShelfInflowBase):
    def test_set_default_switches_and_keeps_exactly_one(self):
        set_default_shelf(pk=self.shelf_b.id, user=self.admin)
        self.assertEqual(list(Shelf.objects.filter(is_default=True).values_list("name", flat=True)), ["Shelf B"])

    def test_cannot_delete_default_shelf(self):
        with self.assertRaises(ValidationError) as ctx:
            delete_shelf(pk=self.shelf.id, user=self.admin)
        self.assertIn("default shelf", str(ctx.exception.detail))

    def test_first_shelf_created_becomes_default(self):
        Shelf.objects.all().delete()
        first = create_shelf(name="First", user=self.admin)
        second = create_shelf(name="Second", user=self.admin)
        self.assertTrue(first.is_default)
        self.assertFalse(second.is_default)


class PurchaseConfirmAutoAllocateTests(AutoShelfInflowBase):
    def test_confirm_without_allocations_goes_to_default_shelf(self):
        product = self.make_stocked_product(code="P9", name="Nine", stock=1)
        order = self.draft_order(product, 8)

        confirmed = confirm_purchase_order(order_id=order.id, user=self.admin)

        self.assertEqual(confirmed.status, PurchaseOrder.Status.CONFIRMED)
        self.assertEqual(shelf_qty(product, self.shelf), 1 + 8)
        self.assertEqual(
            [(r["shelf_name"], r["quantity"]) for r in confirmed.auto_allocated_shelves],
            [("Shelf A", 8)],
        )

    def test_partial_manual_allocation_kept_gap_to_default(self):
        product = self.make_stocked_product(code="P9", name="Nine", stock=1)
        order = self.draft_order(product, 8)
        set_purchase_item_shelf_allocations(
            purchase_item_id=order.items.get().id,
            allocations=[{"shelf_id": self.shelf_b.id, "quantity": 3}], user=self.admin,
        )

        confirmed = confirm_purchase_order(order_id=order.id, user=self.admin)

        self.assertEqual(shelf_qty(product, self.shelf_b), 3)
        self.assertEqual(shelf_qty(product, self.shelf), 1 + 5)
        self.assertEqual([(r["shelf_name"], r["quantity"]) for r in confirmed.auto_allocated_shelves], [("Shelf A", 5)])

    def test_manual_row_on_default_shelf_is_topped_up_not_duplicated(self):
        product = self.make_stocked_product(code="P9", name="Nine", stock=1)
        order = self.draft_order(product, 8)
        item = order.items.get()
        set_purchase_item_shelf_allocations(
            purchase_item_id=item.id,
            allocations=[{"shelf_id": self.shelf.id, "quantity": 2}], user=self.admin,
        )

        confirm_purchase_order(order_id=order.id, user=self.admin)

        rows = PurchaseItemShelfAllocation.objects.filter(purchase_item=item)
        self.assertEqual([(r.shelf_id, r.quantity) for r in rows], [(self.shelf.id, 8)])

    def test_fully_manual_reports_nothing_auto_allocated(self):
        product = self.make_stocked_product(code="P9", name="Nine", stock=1)
        order = self.draft_order(product, 4)
        set_purchase_item_shelf_allocations(
            purchase_item_id=order.items.get().id,
            allocations=[{"shelf_id": self.shelf_b.id, "quantity": 4}], user=self.admin,
        )
        confirmed = confirm_purchase_order(order_id=order.id, user=self.admin)
        self.assertEqual(confirmed.auto_allocated_shelves, [])

    def test_no_default_shelf_gives_clear_error_and_stays_draft(self):
        product = self.make_stocked_product(code="P9", name="Nine", stock=1)
        order = self.draft_order(product, 4)
        Shelf.objects.update(is_default=False)

        with self.assertRaises(ValidationError) as ctx:
            confirm_purchase_order(order_id=order.id, user=self.admin)

        self.assertIn("No default shelf is set", str(ctx.exception.detail))
        order.refresh_from_db()
        self.assertEqual(order.status, PurchaseOrder.Status.DRAFT)
        self.assertEqual(Inventory.objects.get(product=product).quantity, 1)


class CustomerReturnAcceptAutoAllocateTests(AutoShelfInflowBase):
    def test_accept_without_allocations_goes_to_default_shelf(self):
        product = self.make_stocked_product(stock=10)
        invoice = self.make_confirmed_invoice(product, quantity=4)   # shelf A: 10 -> 6
        ret = create_return(
            invoice_id=invoice.id,
            items=[{"invoice_item_id": invoice.items.get().id, "quantity": 3}], user=self.admin,
        )
        set_default_shelf(pk=self.shelf_b.id, user=self.admin)

        accepted = accept_return(return_id=ret.id, user=self.admin)

        self.assertEqual(accepted.status, Return.Status.ACCEPTED)
        self.assertEqual(shelf_qty(product, self.shelf_b), 3)
        self.assertEqual(shelf_qty(product, self.shelf), 6)
        self.assertEqual(
            [(r["shelf_name"], r["quantity"]) for r in accepted.auto_allocated_shelves],
            [("Shelf B", 3)],
        )

    def test_no_default_shelf_fails_cleanly(self):
        product = self.make_stocked_product(stock=10)
        invoice = self.make_confirmed_invoice(product, quantity=4)
        ret = create_return(
            invoice_id=invoice.id,
            items=[{"invoice_item_id": invoice.items.get().id, "quantity": 3}], user=self.admin,
        )
        Shelf.objects.update(is_default=False)

        with self.assertRaises(ValidationError):
            accept_return(return_id=ret.id, user=self.admin)

        ret.refresh_from_db()
        self.assertEqual(ret.status, Return.Status.PENDING)


class LostFoundAutoAllocateTests(AutoShelfInflowBase):
    def lost_item(self, product, qty):
        record = create_lost_inventory_record(items=[{"product_id": product.id, "quantity": qty}], user=self.admin)
        return record.items.get()

    def test_found_without_allocations_goes_to_default_shelf(self):
        product = self.make_stocked_product(stock=10)
        item = self.lost_item(product, 5)             # shelf A: 10 -> 5
        set_default_shelf(pk=self.shelf_b.id, user=self.admin)

        found = mark_lost_inventory_found(lost_item_id=item.id, quantity=4, user=self.admin)

        self.assertEqual(shelf_qty(product, self.shelf_b), 4)
        self.assertEqual(shelf_qty(product, self.shelf), 5)
        self.assertEqual([(r["shelf_name"], r["quantity"]) for r in found.auto_allocated_shelves], [("Shelf B", 4)])

    def test_partial_manual_keeps_rows_and_fills_gap(self):
        product = self.make_stocked_product(stock=10)
        item = self.lost_item(product, 5)

        mark_lost_inventory_found(
            lost_item_id=item.id, quantity=4,
            shelf_allocations=[{"shelf_id": self.shelf_b.id, "quantity": 1}], user=self.admin,
        )

        self.assertEqual(shelf_qty(product, self.shelf_b), 1)
        self.assertEqual(shelf_qty(product, self.shelf), 5 + 3)

    def test_no_default_shelf_fails_cleanly(self):
        product = self.make_stocked_product(stock=10)
        item = self.lost_item(product, 5)
        Shelf.objects.update(is_default=False)

        with self.assertRaises(ValidationError) as ctx:
            mark_lost_inventory_found(lost_item_id=item.id, quantity=4, user=self.admin)

        self.assertIn("No default shelf is set", str(ctx.exception.detail))
        item.refresh_from_db()
        self.assertEqual(item.found_quantity, 0)
