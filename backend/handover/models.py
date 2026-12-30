from django.conf import settings
from django.db import models
from django.db.models.functions import Lower


# ---------------------------------------------------------------------------
# Shared soft-delete infrastructure (each app keeps its own copy, see
# sales_man/models.py).
# ---------------------------------------------------------------------------

class SoftDeleteManager(models.Manager):
    def get_queryset(self):
        return super().get_queryset().filter(is_deleted=False)


class AllObjectsManager(models.Manager):
    def get_queryset(self):
        return super().get_queryset()


class AuditMixin(models.Model):
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL,
        related_name="%(class)s_created",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL,
        related_name="%(class)s_updated",
    )
    deleted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="%(class)s_deleted",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    deleted_at = models.DateTimeField(null=True, blank=True)
    is_deleted = models.BooleanField(default=False, db_index=True)

    objects = SoftDeleteManager()
    all_objects = AllObjectsManager()

    class Meta:
        abstract = True


class Person(AuditMixin):
    """Someone who can physically hold invoices. Only a name."""

    name = models.CharField(max_length=255, db_index=True)
    # The person new invoices are assigned to. Renamable, never deletable.
    is_default = models.BooleanField(default=False)

    class Meta:
        ordering = ["name", "id"]
        constraints = [
            models.UniqueConstraint(
                Lower("name"), condition=models.Q(is_deleted=False),
                name="uniq_active_person_name",
            ),
            models.UniqueConstraint(
                fields=["is_default"], condition=models.Q(is_default=True),
                name="uniq_default_person",
            ),
        ]

    def __str__(self):
        return self.name


class InvoiceHandover(models.Model):
    """One row each time an invoice changes hands. Append-only."""

    invoice = models.ForeignKey(
        "billing.Invoice", on_delete=models.PROTECT, related_name="handovers",
        db_index=False,  # covered by the composite index below
    )
    from_person = models.ForeignKey(
        Person, null=True, on_delete=models.PROTECT, related_name="handovers_out",
    )
    to_person = models.ForeignKey(Person, on_delete=models.PROTECT, related_name="handovers_in")
    handed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL,
        related_name="invoice_handovers",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["invoice", "-created_at"], name="handover_invoice_created_idx"),
        ]

    def __str__(self):
        return f"Invoice {self.invoice_id}: {self.from_person_id} -> {self.to_person_id}"
