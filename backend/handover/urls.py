from django.urls import path

from .views import (
    HandOverView,
    InvoiceHandoverHistoryView,
    PersonListCreateView,
    PersonRetrieveUpdateDestroyView,
)

urlpatterns = [
    path("persons/", PersonListCreateView.as_view(), name="person-list-create"),
    path("persons/<int:pk>/", PersonRetrieveUpdateDestroyView.as_view(), name="person-detail"),
    path("hand-over/", HandOverView.as_view(), name="invoice-hand-over"),
    path("invoices/<int:invoice_id>/history/", InvoiceHandoverHistoryView.as_view(), name="invoice-handover-history"),
]
