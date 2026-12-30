from django.contrib import admin

from .models import InvoiceHandover, Person


@admin.register(Person)
class PersonAdmin(admin.ModelAdmin):
    list_display = ["name", "is_default", "is_deleted"]
    list_filter = ["is_deleted"]
    search_fields = ["name"]
    readonly_fields = [
        "is_default", "is_deleted",
        "created_by", "updated_by", "deleted_by", "created_at", "updated_at", "deleted_at",
    ]

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(InvoiceHandover)
class InvoiceHandoverAdmin(admin.ModelAdmin):
    list_display = ["invoice", "from_person", "to_person", "handed_by", "created_at"]
    list_select_related = ["invoice", "from_person", "to_person", "handed_by"]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
