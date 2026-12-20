from django.contrib import admin

from .models import DailySummary, DailySummaryProduct


@admin.register(DailySummary)
class DailySummaryAdmin(admin.ModelAdmin):
    """Read-only: frozen rows are system snapshots, never hand-edited."""
    list_display = (
        "date", "total_invoices", "total_invoices_amount", "total_cash_collected",
        "total_payments", "total_returns",
    )
    ordering = ("-date",)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(DailySummaryProduct)
class DailySummaryProductAdmin(admin.ModelAdmin):
    """Read-only, like DailySummary — frozen per-product stock rows."""
    list_display = ("summary", "product_name", "units_out", "returned_today_units", "returned_prev_units")
    list_select_related = ("summary",)
    ordering = ("-summary__date", "-units_out")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
