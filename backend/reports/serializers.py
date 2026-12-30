import datetime

from django.utils import timezone
from rest_framework import serializers

from assets.models import AssetValuationEntry
from billing.models import Invoice, InvoiceSettlement, Payment, Return
from cash_flow.models import Expense
from profits.models import MonthlyProfit
from purchases.models import LostInventoryItem, PurchaseOrder, PurchaseReturn
from recurring_expenses.models import RecurringExpenseAssignment

from .models import DAILY_SUMMARY_START_DATE


# ---------------------------------------------------------------------------
# Shared query-param validation — used by both report views (DRY)
# ---------------------------------------------------------------------------

class ReportDateFilterSerializer(serializers.Serializer):
    """
    Validates the date filters accepted by every report endpoint.
    Either a single `date`, or a `date_from`/`date_to` range — not both.
    """
    date      = serializers.DateField(required=False, allow_null=True)
    date_from = serializers.DateField(required=False, allow_null=True)
    date_to   = serializers.DateField(required=False, allow_null=True)

    def validate(self, attrs):
        date      = attrs.get("date")
        date_from = attrs.get("date_from")
        date_to   = attrs.get("date_to")

        if date and (date_from or date_to):
            raise serializers.ValidationError(
                "Use either `date` or `date_from`/`date_to`, not both."
            )
        if date_from and date_to and date_from > date_to:
            raise serializers.ValidationError(
                "`date_from` cannot be after `date_to`."
            )
        return attrs


# ---------------------------------------------------------------------------
# Sales-man scoping — used by only 4 reports (Invoices, Cash Collected,
# Customer Returns, Profit/Margin). Deliberately separate from
# ReportDateFilterSerializer, which 16+ other report views also share —
# adding these fields there would mean every other selector's **kwargs call
# starts receiving sales_man_id/sales_man_link_name_id it was never written
# to accept.
# ---------------------------------------------------------------------------

class ReportSalesManFilterSerializer(serializers.Serializer):
    sales_man_id           = serializers.IntegerField(required=False, allow_null=True)
    sales_man_link_name_id = serializers.IntegerField(required=False, allow_null=True)


class InvoiceReportPaymentStatusFilterSerializer(serializers.Serializer):
    payment_status = serializers.ChoiceField(
        choices=["unpaid", "partial", "paid", "unpaid,partial"], required=False,
    )
    holder_id = serializers.IntegerField(required=False, min_value=1, max_value=2**63 - 1)


# ---------------------------------------------------------------------------
# Invoices report — lightweight list item (not the full InvoiceReadSerializer)
# ---------------------------------------------------------------------------

class InvoiceReportItemSerializer(serializers.ModelSerializer):
    customer_name = serializers.CharField(source="customer.name", read_only=True)
    holder_name   = serializers.CharField(source="holder.name", read_only=True, allow_null=True)
    confirmed_at  = serializers.DateTimeField(format="%d %b %Y", read_only=True)

    class Meta:
        model = Invoice
        fields = [
            "id", "bill_number", "customer_name", "holder_name",
            "grand_total", "remaining_amount", "payment_status", "confirmed_at", "payment_due_date",
        ]
        read_only_fields = fields


# ---------------------------------------------------------------------------
# Cash collected report — lightweight list item
# ---------------------------------------------------------------------------

class PaymentReportItemSerializer(serializers.ModelSerializer):
    invoice_bill_number = serializers.CharField(source="invoice.bill_number", read_only=True)
    customer_name       = serializers.CharField(source="invoice.customer.name", read_only=True)
    method_display       = serializers.CharField(source="get_method_display", read_only=True)

    class Meta:
        model = Payment
        fields = [
            "id", "reference_number", "invoice_bill_number", "customer_name",
            "amount", "method", "method_display", "payment_date",
        ]
        read_only_fields = fields


# ---------------------------------------------------------------------------
# Expenses report — lightweight list item
# ---------------------------------------------------------------------------

class ExpenseReportItemSerializer(serializers.ModelSerializer):
    category_name = serializers.CharField(source="category.name", read_only=True)

    class Meta:
        model = Expense
        fields = ["id", "name", "category_name", "amount", "expense_date"]
        read_only_fields = fields


# ---------------------------------------------------------------------------
# Settlement report — lightweight list item (one row per settled invoice)
# ---------------------------------------------------------------------------

class SettlementReportItemSerializer(serializers.ModelSerializer):
    invoice_id    = serializers.IntegerField(source="invoice.id", read_only=True)
    bill_number   = serializers.CharField(source="invoice.bill_number", read_only=True)
    customer_name = serializers.CharField(source="invoice.customer.name", read_only=True)
    grand_total   = serializers.DecimalField(source="invoice.grand_total", max_digits=18, decimal_places=4, read_only=True)
    settled_by    = serializers.StringRelatedField(source="created_by", read_only=True)

    class Meta:
        model = InvoiceSettlement
        fields = [
            "id", "invoice_id", "bill_number", "customer_name", "grand_total",
            "amount", "settled_date", "settled_by",
        ]
        read_only_fields = fields


# ---------------------------------------------------------------------------
# Lost inventory report — lightweight list item
# ---------------------------------------------------------------------------

class LostInventoryReportItemSerializer(serializers.ModelSerializer):
    reference_number  = serializers.CharField(source="record.reference_number", read_only=True)
    product_name      = serializers.CharField(source="product.name", read_only=True)
    product_code      = serializers.CharField(source="product.code", read_only=True)
    created_at        = serializers.DateTimeField(source="record.created_at", read_only=True)
    recovered_amount  = serializers.DecimalField(max_digits=18, decimal_places=4, read_only=True)
    net_amount        = serializers.DecimalField(max_digits=18, decimal_places=4, read_only=True)

    class Meta:
        model = LostInventoryItem
        fields = [
            "id", "reference_number", "product_name", "product_code",
            "quantity", "found_quantity", "reason",
            "unit_cost", "total_cost", "recovered_amount", "net_amount",
            "created_at",
        ]
        read_only_fields = fields


# ---------------------------------------------------------------------------
# Purchase returns report — lightweight list item
# ---------------------------------------------------------------------------

class PurchaseReturnReportItemSerializer(serializers.ModelSerializer):
    order_number  = serializers.CharField(source="order.order_number", read_only=True)
    supplier_name = serializers.CharField(source="order.supplier.name", read_only=True)
    accepted_at   = serializers.DateTimeField(format="%d %b %Y", read_only=True)

    class Meta:
        model = PurchaseReturn
        fields = [
            "id", "reference_number", "order_number", "supplier_name",
            "total_return_gross", "total_return_gst", "total_return_wht",
            "total_return_amount", "accepted_at",
        ]
        read_only_fields = fields


# ---------------------------------------------------------------------------
# Customer returns report — lightweight list item
# ---------------------------------------------------------------------------

class CustomerReturnReportItemSerializer(serializers.ModelSerializer):
    bill_number   = serializers.CharField(source="invoice.bill_number", read_only=True)
    customer_name = serializers.CharField(source="invoice.customer.name", read_only=True)
    accepted_at   = serializers.DateTimeField(format="%d %b %Y", read_only=True)

    class Meta:
        model = Return
        fields = [
            "id", "reference_number", "bill_number", "customer_name",
            "total_return_amount", "total_return_cogs", "accepted_at",
        ]
        read_only_fields = fields


class CustomerReturnNoCogsItemSerializer(CustomerReturnReportItemSerializer):
    """The same row for a normal user, who must not see cost figures."""

    class Meta(CustomerReturnReportItemSerializer.Meta):
        fields = [f for f in CustomerReturnReportItemSerializer.Meta.fields if f != "total_return_cogs"]
        read_only_fields = fields


# ---------------------------------------------------------------------------
# Profit / margin report — lightweight list item
# ---------------------------------------------------------------------------

class ProfitMarginReportItemSerializer(serializers.ModelSerializer):
    customer_name  = serializers.CharField(source="customer.name", read_only=True)
    margin_percent = serializers.SerializerMethodField()
    confirmed_at   = serializers.DateTimeField(format="%d %b %Y", read_only=True)

    class Meta:
        model = Invoice
        fields = [
            "id", "bill_number", "customer_name",
            "grand_total", "total_cogs", "gross_profit",
            "margin_percent", "confirmed_at",
        ]
        read_only_fields = fields

    def get_margin_percent(self, obj):
        if not obj.grand_total:
            return 0
        return round(obj.gross_profit / obj.grand_total * 100, 4)


# ---------------------------------------------------------------------------
# Inventory valuation report — plain serializer, rows are dicts not models
# ---------------------------------------------------------------------------

class InventoryValuationReportItemSerializer(serializers.Serializer):
    product_id       = serializers.IntegerField()
    product_name     = serializers.CharField()
    product_code     = serializers.CharField()
    category_name    = serializers.CharField()
    quantity_on_hand = serializers.IntegerField()
    avg_unit_cost    = serializers.DecimalField(max_digits=14, decimal_places=4)
    total_value      = serializers.DecimalField(max_digits=20, decimal_places=4)


# ---------------------------------------------------------------------------
# Sales Tax report — Input Tax (purchases) side, lightweight list item
# ---------------------------------------------------------------------------

class InputTaxReportItemSerializer(serializers.ModelSerializer):
    supplier_name = serializers.CharField(source="supplier.name", read_only=True)
    supplier_code = serializers.CharField(source="supplier.code", read_only=True)
    confirmed_at  = serializers.DateTimeField(format="%d %b %Y", read_only=True)

    class Meta:
        model = PurchaseOrder
        fields = [
            "id", "order_number", "supplier_name", "supplier_code",
            "gst_total", "wht_total", "net_payable", "confirmed_at",
        ]
        read_only_fields = fields


# ---------------------------------------------------------------------------
# Sales Tax report — Output Tax (invoices) side, lightweight list item
# ---------------------------------------------------------------------------

class OutputTaxReportItemSerializer(serializers.ModelSerializer):
    customer_name = serializers.CharField(source="customer.name", read_only=True)
    customer_code = serializers.CharField(source="customer.code", read_only=True)
    confirmed_at  = serializers.DateTimeField(format="%d %b %Y", read_only=True)

    class Meta:
        model = Invoice
        fields = [
            "id", "bill_number", "customer_name", "customer_code",
            "gst_total", "wht_total", "grand_total", "confirmed_at",
        ]
        read_only_fields = fields


# ---------------------------------------------------------------------------
# Recurring expenses report — lightweight list item
# ---------------------------------------------------------------------------

class RecurringExpenseReportItemSerializer(serializers.ModelSerializer):
    assigned_at = serializers.DateTimeField(format="%d %b %Y", read_only=True)

    class Meta:
        model = RecurringExpenseAssignment
        fields = [
            "id", "name_snapshot", "category_name_snapshot", "period",
            "amount", "amount_paid", "payment_status", "assigned_at",
        ]
        read_only_fields = fields


# ---------------------------------------------------------------------------
# Net profit report — lightweight list item (one row per finalized month)
# ---------------------------------------------------------------------------

class NetProfitReportItemSerializer(serializers.ModelSerializer):
    class Meta:
        model = MonthlyProfit
        fields = [
            "period", "gross_profit", "net_gross_profit",
            "expenses_paid", "recurring_expenses_paid", "settlement_writeoffs", "gst_paid", "wht_paid",
            "lost_cash", "found_cash", "lost_inventory", "found_inventory",
            "depreciation", "disposal_gain_loss",
            "net_profit", "total_investor_share_amount", "owner_share_amount",
        ]
        read_only_fields = fields


# ---------------------------------------------------------------------------
# Asset depreciation report — lightweight list item
# ---------------------------------------------------------------------------

class AssetDepreciationReportItemSerializer(serializers.ModelSerializer):
    asset_name    = serializers.CharField(source="asset.name", read_only=True)
    category_name = serializers.CharField(source="asset.category.name", read_only=True)

    class Meta:
        model = AssetValuationEntry
        fields = [
            "id", "asset_name", "category_name", "period",
            "rate_applied", "worth_before", "worth_after", "amount", "created_at",
        ]
        read_only_fields = fields


# ---------------------------------------------------------------------------
# Stock movement report — rows are plain dicts (grouped across 4 source
# tables), not a single model's instances, so this is a plain Serializer.
# ---------------------------------------------------------------------------

class StockMovementReportItemSerializer(serializers.Serializer):
    product_id              = serializers.IntegerField()
    product_name            = serializers.CharField()
    product_code            = serializers.CharField()
    total_purchased         = serializers.IntegerField()
    total_purchase_returned = serializers.IntegerField()
    total_sold               = serializers.IntegerField()
    total_sale_returned      = serializers.IntegerField()
    total_lost                = serializers.IntegerField()
    total_found               = serializers.IntegerField()


# ---------------------------------------------------------------------------
# Daily Summary report
# ---------------------------------------------------------------------------

class DailySummaryDateFilterSerializer(serializers.Serializer):
    """`date` defaults to today (local); must be START_DATE <= date <= today."""
    date = serializers.DateField(required=False)

    def validate_date(self, value):
        if value < DAILY_SUMMARY_START_DATE:
            raise serializers.ValidationError(
                f"Daily summary is available from {DAILY_SUMMARY_START_DATE.isoformat()}."
            )
        if value > timezone.localdate():
            raise serializers.ValidationError("Date cannot be in the future.")
        return value

    def get_date(self) -> datetime.date:
        return self.validated_data.get("date") or timezone.localdate()


class DailySummaryPaymentMethodSerializer(serializers.Serializer):
    name   = serializers.CharField()
    amount = serializers.DecimalField(max_digits=20, decimal_places=4)


class DailySummaryStockItemSerializer(serializers.Serializer):
    """
    One product's stock movement on a day. Reads either a stored
    DailySummaryProduct (closed day) or a live dict (today) — both expose the
    same names, so the response shape never depends on which one it was.
    """
    product_id           = serializers.IntegerField()
    product_name         = serializers.CharField()
    product_code         = serializers.CharField()
    units_out            = serializers.IntegerField()
    value_out            = serializers.DecimalField(max_digits=20, decimal_places=4)
    returned_today_units = serializers.IntegerField()
    returned_today_value = serializers.DecimalField(max_digits=20, decimal_places=4)
    returned_prev_units  = serializers.IntegerField()
    returned_prev_value  = serializers.DecimalField(max_digits=20, decimal_places=4)
    net_units_out        = serializers.SerializerMethodField()

    def get_net_units_out(self, obj):
        """Same definition as the headline tile: out minus returns of today's invoices."""
        get = obj.get if isinstance(obj, dict) else lambda k: getattr(obj, k)
        return get("units_out") - get("returned_today_units")


class DailySummarySerializer(serializers.Serializer):
    date                           = serializers.DateField()
    start_date                     = serializers.DateField()
    prev_date                      = serializers.DateField(allow_null=True)
    next_date                      = serializers.DateField(allow_null=True)
    is_live                        = serializers.BooleanField()
    is_frozen                      = serializers.BooleanField()
    is_filtered                    = serializers.BooleanField()
    has_activity                   = serializers.BooleanField()
    total_invoices                 = serializers.IntegerField()
    total_invoices_amount          = serializers.DecimalField(max_digits=20, decimal_places=4)
    total_payments                 = serializers.IntegerField()
    total_cash_collected           = serializers.DecimalField(max_digits=20, decimal_places=4)
    advance_payments_count         = serializers.IntegerField()
    advance_payments_amount        = serializers.DecimalField(max_digits=20, decimal_places=4)
    cash_on_today_invoices         = serializers.DecimalField(max_digits=20, decimal_places=4)
    cash_on_previous_invoices      = serializers.DecimalField(max_digits=20, decimal_places=4)
    net_outstanding_today_invoices = serializers.DecimalField(max_digits=20, decimal_places=4)
    total_returns                  = serializers.IntegerField()
    total_returns_amount           = serializers.DecimalField(max_digits=20, decimal_places=4)
    payment_methods                = DailySummaryPaymentMethodSerializer(many=True)
    stock_units_out                = serializers.IntegerField()
    stock_value_out                = serializers.DecimalField(max_digits=20, decimal_places=4)
    stock_products_count           = serializers.IntegerField()
    stock_returned_today_units     = serializers.IntegerField()
    stock_returned_today_value     = serializers.DecimalField(max_digits=20, decimal_places=4)
    stock_returned_prev_units      = serializers.IntegerField()
    stock_returned_prev_value      = serializers.DecimalField(max_digits=20, decimal_places=4)
    stock_net_units_out_today      = serializers.IntegerField()
    top_products                   = DailySummaryStockItemSerializer(many=True)


class DailySummaryPaymentItemSerializer(PaymentReportItemSerializer):
    """
    Payment row for the Daily Summary list: the Cash Collected row plus an
    advance tag and whether the invoice was confirmed on this same day. Reads
    only fields the cash-collected selector already select_related()s
    (invoice, invoice.customer) — no extra query per row.
    """
    is_advance   = serializers.SerializerMethodField()
    invoice_when = serializers.SerializerMethodField()

    class Meta(PaymentReportItemSerializer.Meta):
        fields = PaymentReportItemSerializer.Meta.fields + ["is_advance", "invoice_when"]
        read_only_fields = fields

    def get_is_advance(self, obj):
        from billing.services import ADVANCE_PAYMENT_NOTE
        return obj.note == ADVANCE_PAYMENT_NOTE

    def get_invoice_when(self, obj):
        """"advance" | "today" | "previous" — mirrors how the headers bucket the cash."""
        if self.get_is_advance(obj):
            return "advance"
        confirmed = obj.invoice.confirmed_at
        if confirmed and timezone.localtime(confirmed).date() == obj.payment_date:
            return "today"
        return "previous"


class DailySummaryInvoiceItemSerializer(InvoiceReportItemSerializer):
    """
    Invoice row for the Daily Summary list: payment state AS OF THE END OF THAT
    DAY (annotated by selectors.get_daily_summary_invoices_queryset). The live
    payment_status/remaining_amount fields are intentionally NOT exposed here —
    they change when later payments arrive, which would make a closed day look
    different from how it was.
    """
    holder_name = serializers.CharField(source="holder_name_as_of", read_only=True, allow_null=True)
    payment_status = serializers.CharField(source="payment_status_as_of", read_only=True)
    remaining_amount = serializers.DecimalField(
        source="outstanding_as_of", max_digits=20, decimal_places=4, read_only=True,
    )

    class Meta(InvoiceReportItemSerializer.Meta):
        read_only_fields = InvoiceReportItemSerializer.Meta.fields
