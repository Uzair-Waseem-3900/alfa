"""
Every stock OUTFLOW (invoice confirm, purchase-return accept, lost inventory)
auto-allocates whatever shelf allocation the user hasn't done, using the
existing compute_auto_shelf_allocation — gap only, manual rows untouched,
clean rollback when shelves can't cover the quantity.
"""
from decimal import Decimal

from rest_framework.exceptions import ValidationError

from billing.models import Invoice, InvoiceItemShelfAllocation
from billing.services import confirm_invoice, create_invoice, set_invoice_item_shelf_allocations
from billing.tests import BillingTestBase
from purchases.models import (
    Inventory, PurchaseReturn, PurchaseReturnItemShelfAllocation, Shelf, ShelfStock,
)
from purchases.services import (
    accept_purchase_return, confirm_purchase_order, create_lost_inventory_record,
    create_purchase_order, create_purchase_return, set_purchase_item_shelf_allocations,
)


def shelf_qty(product, shelf):
    stock = ShelfStock.objects.filter(product=product, shelf=shelf).first()
    return stock.quantity if stock else 0


class AutoShelfOutflowBase(BillingTestBase):
    def setUp(self):
        super().setUp()
        self.shelf_b = Shelf.objects.create(name="Shelf B")

    def add_stock(self, product, quantity, shelf):
        order = create_purchase_order(
            supplier_id=self.supplier.id,
            items=[{"product_id": product.id, "quantity": quantity, "unit_price": Decimal("50")}],
            user=self.admin,
        )
        for item in order.items.all():
            set_purchase_item_shelf_allocations(
                purchase_item_id=item.id,
                allocations=[{"shelf_id": shelf.id, "quantity": item.quantity}],
                user=self.admin,
            )
        return confirm_purchase_order(order_id=order.id, user=self.admin)

    def product_on_two_shelves(self):
        # Shelf A: 10 (from make_stocked_product), Shelf B: 6 more.
        product = self.make_stocked_product(stock=10)
        self.add_stock(product, 6, self.shelf_b)
        return product

    def draft_invoice(self, product, quantity):
        return create_invoice(
            customer_id=self.customer.id,
            items=[{"product_id": product.id, "quantity": quantity}],
            user=self.admin,
        )


class InvoiceConfirmAutoAllocateTests(AutoShelfOutflowBase):
    def test_confirm_with_no_allocations_auto_allocates_largest_shelf_first(self):
        product = self.product_on_two_shelves()
        invoice = self.draft_invoice(product, 12)

        confirmed = confirm_invoice(invoice_id=invoice.id, user=self.admin)

        self.assertEqual(confirmed.status, Invoice.Status.CONFIRMED)
        # Largest shelf (A=10) first, remaining 2 from B.
        self.assertEqual(shelf_qty(product, self.shelf), 0)
        self.assertEqual(shelf_qty(product, self.shelf_b), 4)
        self.assertEqual(Inventory.objects.get(product=product).quantity, 4)
        rows = {a.shelf_id: a.quantity for a in InvoiceItemShelfAllocation.objects.filter(invoice_item__invoice=invoice)}
        self.assertEqual(rows, {self.shelf.id: 10, self.shelf_b.id: 2})
        self.assertEqual(
            sorted((r["shelf_name"], r["quantity"]) for r in confirmed.auto_allocated_shelves),
            [("Shelf A", 10), ("Shelf B", 2)],
        )

    def test_partial_manual_allocation_is_kept_and_only_gap_is_filled(self):
        product = self.product_on_two_shelves()
        invoice = self.draft_invoice(product, 12)
        item = invoice.items.get()
        # User deliberately picks 3 from the SMALLER shelf B.
        set_invoice_item_shelf_allocations(
            invoice_item_id=item.id,
            allocations=[{"shelf_id": self.shelf_b.id, "quantity": 3}], user=self.admin,
        )

        confirmed = confirm_invoice(invoice_id=invoice.id, user=self.admin)

        rows = {a.shelf_id: a.quantity for a in InvoiceItemShelfAllocation.objects.filter(invoice_item=item)}
        self.assertEqual(rows, {self.shelf_b.id: 3, self.shelf.id: 9})
        self.assertEqual(shelf_qty(product, self.shelf_b), 3)
        self.assertEqual(shelf_qty(product, self.shelf), 1)
        self.assertEqual(
            [(r["shelf_name"], r["quantity"]) for r in confirmed.auto_allocated_shelves],
            [("Shelf A", 9)],
        )

    def test_fully_manual_allocation_reports_nothing_auto_allocated(self):
        product = self.make_stocked_product(stock=10)
        invoice = self.draft_invoice(product, 4)
        self.allocate_invoice_items(invoice)

        confirmed = confirm_invoice(invoice_id=invoice.id, user=self.admin)

        self.assertEqual(confirmed.auto_allocated_shelves, [])
        self.assertEqual(shelf_qty(product, self.shelf), 6)

    def test_insufficient_shelf_stock_fails_cleanly_and_saves_nothing(self):
        product = self.make_stocked_product(stock=5)
        invoice = self.draft_invoice(product, 5)
        # Inventory says 5 but 3 are physically taken off the only shelf
        # (shelf stock is the source auto-allocate reads).
        ShelfStock.objects.filter(product=product, shelf=self.shelf).update(quantity=3)

        with self.assertRaises(ValidationError) as ctx:
            confirm_invoice(invoice_id=invoice.id, user=self.admin)

        self.assertIn("Not enough shelf stock", str(ctx.exception.detail))
        invoice.refresh_from_db()
        self.assertEqual(invoice.status, Invoice.Status.DRAFT)
        self.assertEqual(InvoiceItemShelfAllocation.objects.filter(invoice_item__invoice=invoice).count(), 0)
        self.assertEqual(shelf_qty(product, self.shelf), 3)


class PurchaseReturnAcceptAutoAllocateTests(AutoShelfOutflowBase):
    def test_accept_without_allocations_auto_allocates(self):
        product = self.make_stocked_product(stock=10)
        self.add_stock(product, 6, self.shelf_b)
        order = self.add_stock(product, 4, self.shelf)  # PO we return from: 4 units
        purchase_return = create_purchase_return(
            order_id=order.id,
            items=[{"purchase_item_id": order.items.get().id, "quantity": 4}],
            user=self.admin,
        )

        accepted = accept_purchase_return(return_id=purchase_return.id, user=self.admin)

        self.assertEqual(accepted.status, PurchaseReturn.Status.ACCEPTED)
        # Shelf A holds 14, B holds 6 → largest (A) covers all 4.
        self.assertEqual(shelf_qty(product, self.shelf), 10)
        self.assertEqual(shelf_qty(product, self.shelf_b), 6)
        self.assertEqual(
            [(r["shelf_name"], r["quantity"]) for r in accepted.auto_allocated_shelves],
            [("Shelf A", 4)],
        )
        self.assertEqual(PurchaseReturnItemShelfAllocation.objects.filter(return_item__return_record=accepted).count(), 1)

    def test_insufficient_shelf_stock_fails_cleanly(self):
        product = self.make_stocked_product(stock=10)
        order = self.add_stock(product, 4, self.shelf)
        purchase_return = create_purchase_return(
            order_id=order.id,
            items=[{"purchase_item_id": order.items.get().id, "quantity": 4}],
            user=self.admin,
        )
        ShelfStock.objects.filter(product=product, shelf=self.shelf).update(quantity=1)

        with self.assertRaises(ValidationError):
            accept_purchase_return(return_id=purchase_return.id, user=self.admin)

        purchase_return.refresh_from_db()
        self.assertEqual(purchase_return.status, PurchaseReturn.Status.PENDING)
        self.assertEqual(PurchaseReturnItemShelfAllocation.objects.count(), 0)


class LostInventoryAutoAllocateTests(AutoShelfOutflowBase):
    def test_create_without_allocations_auto_allocates(self):
        product = self.product_on_two_shelves()

        record = create_lost_inventory_record(
            items=[{"product_id": product.id, "quantity": 12}], user=self.admin,
        )

        self.assertEqual(shelf_qty(product, self.shelf), 0)
        self.assertEqual(shelf_qty(product, self.shelf_b), 4)
        self.assertEqual(Inventory.objects.get(product=product).quantity, 4)
        self.assertEqual(
            sorted((r["shelf_name"], r["quantity"]) for r in record.auto_allocated_shelves),
            [("Shelf A", 10), ("Shelf B", 2)],
        )

    def test_partial_manual_allocation_only_gap_filled(self):
        product = self.product_on_two_shelves()

        create_lost_inventory_record(
            items=[{
                "product_id": product.id, "quantity": 5,
                "shelf_allocations": [{"shelf_id": self.shelf_b.id, "quantity": 2}],
            }], user=self.admin,
        )

        self.assertEqual(shelf_qty(product, self.shelf_b), 4)   # 6 - 2 manual
        self.assertEqual(shelf_qty(product, self.shelf), 7)     # 10 - 3 auto

    def test_insufficient_shelf_stock_fails_and_creates_nothing(self):
        product = self.make_stocked_product(stock=5)
        ShelfStock.objects.filter(product=product, shelf=self.shelf).update(quantity=2)

        with self.assertRaises(ValidationError):
            create_lost_inventory_record(
                items=[{"product_id": product.id, "quantity": 5}], user=self.admin,
            )

        from purchases.models import LostInventoryRecord
        self.assertEqual(LostInventoryRecord.objects.count(), 0)
        self.assertEqual(shelf_qty(product, self.shelf), 2)
