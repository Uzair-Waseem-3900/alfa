from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from billing.models import Invoice

from .models import InvoiceHandover, Person

# Name used only when the default person has to be created; renamable after.
DEFAULT_PERSON_NAME = "Office"


def get_default_person_id() -> int:
    pk = Person.objects.filter(is_default=True).values_list("pk", flat=True).first()
    if pk:
        return pk
    # The data migration creates it; this only covers a flushed database.
    person, _ = Person.objects.get_or_create(
        is_default=True, defaults={"name": DEFAULT_PERSON_NAME},
    )
    return person.pk


def _duplicate_name_error() -> ValidationError:
    return ValidationError({"name": "A person with this name already exists."})


@transaction.atomic
def create_person(*, name: str, user) -> Person:
    if Person.objects.filter(name__iexact=name).exists():
        raise _duplicate_name_error()
    try:
        with transaction.atomic():
            return Person.objects.create(name=name, created_by=user, updated_by=user)
    except IntegrityError:
        raise _duplicate_name_error()


def _lock_person(pk: int) -> Person:
    # no_key: still serializes writers of this row, but leaves foreign-key
    # checks (e.g. confirming an invoice this person holds) free — a plain
    # FOR UPDATE can deadlock a hand-over against a confirm on PostgreSQL.
    person = Person.objects.select_for_update(no_key=True).filter(pk=pk).first()
    if person is None:
        raise ValidationError({"person_id": "Person not found."})
    return person


@transaction.atomic
def update_person(*, pk: int, name: str, user) -> Person:
    person = _lock_person(pk)
    if Person.objects.filter(name__iexact=name).exclude(pk=pk).exists():
        raise _duplicate_name_error()
    person.name = name
    person.updated_by = user
    try:
        with transaction.atomic():
            person.save(update_fields=["name", "updated_by", "updated_at"])
    except IntegrityError:
        raise _duplicate_name_error()
    return person


@transaction.atomic
def delete_person(*, pk: int, user) -> None:
    # The lock serializes this with hand_over_invoices to the same person.
    person = _lock_person(pk)
    if person.is_default:
        raise ValidationError({"person": "The default person cannot be deleted."})
    if Invoice.objects.filter(holder_id=pk).exists():
        raise ValidationError(
            {"person": "This person still holds invoices. Hand them over first."}
        )
    person.is_deleted = True
    person.deleted_at = timezone.now()
    person.deleted_by = user
    person.save(update_fields=["is_deleted", "deleted_at", "deleted_by", "updated_at"])


@transaction.atomic
def hand_over_invoices(*, person_id: int, invoice_ids: list[int], user) -> dict:
    """
    Gives the invoices to a person, all or nothing, in a fixed number of
    queries. Invoices that person already holds are left alone (no history row).
    """
    person = _lock_person(person_id)
    ids = set(invoice_ids)

    current = dict(
        Invoice.objects.select_for_update(no_key=True)
        .filter(pk__in=ids)
        .order_by("pk")
        .values_list("pk", "holder_id")
    )
    missing = sorted(ids - current.keys())
    if missing:
        raise ValidationError({"invoice_ids": f"Invoices not found: {missing}"})

    moved = [pk for pk, holder_id in current.items() if holder_id != person.pk]
    if moved:
        # .update() skips auto_now — updated_at is set by hand so incremental
        # backups pick these rows up.
        Invoice.objects.filter(pk__in=moved).update(
            holder_id=person.pk, updated_by=user, updated_at=timezone.now(),
        )
        InvoiceHandover.objects.bulk_create([
            InvoiceHandover(
                invoice_id=pk, from_person_id=current[pk],
                to_person_id=person.pk, handed_by=user,
            )
            for pk in moved
        ])

    return {"moved": len(moved), "unchanged": len(ids) - len(moved)}


@transaction.atomic
def assign_unheld_invoices() -> int:
    """Gives every invoice without a holder to the default person. Idempotent."""
    return Invoice.all_objects.filter(holder__isnull=True).update(
        holder_id=get_default_person_id(), updated_at=timezone.now(),
    )
