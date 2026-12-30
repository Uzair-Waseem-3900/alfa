from django.db.models import QuerySet
from django.shortcuts import get_object_or_404

from backend.search import search_q

from .models import InvoiceHandover, Person


def get_all_persons(*, search: str = None, default_only: bool = False) -> QuerySet:
    qs = Person.objects.all()
    if default_only:
        qs = qs.filter(is_default=True)
    if search and search.strip():
        qs = qs.filter(search_q(search, "name"))
    return qs


def get_person_by_id(pk: int) -> Person:
    return get_object_or_404(Person.objects, pk=pk)


def get_invoice_history(invoice_id: int) -> QuerySet:
    return InvoiceHandover.objects.filter(invoice_id=invoice_id).select_related(
        "from_person", "to_person", "handed_by",
    )
