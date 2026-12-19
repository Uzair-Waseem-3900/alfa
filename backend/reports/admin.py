from django.contrib import admin

from .models import DailySummary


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
