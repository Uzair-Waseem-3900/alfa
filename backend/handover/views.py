from rest_framework import generics, status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from .permissions import PersonEditDeleteAdminOnly
from .selectors import get_all_persons, get_invoice_history, get_person_by_id
from .serializers import (
    HandOverSerializer,
    InvoiceHandoverReadSerializer,
    PersonReadSerializer,
    PersonWriteSerializer,
)
from .services import create_person, delete_person, hand_over_invoices, update_person


class PersonListCreateView(generics.ListCreateAPIView):
    """
    GET  /handover/persons/?search=   — paginated list (all authenticated)
    POST /handover/persons/           — create (all authenticated)
    """
    permission_classes = [IsAuthenticated]

    def get_serializer_class(self):
        return PersonWriteSerializer if self.request.method == "POST" else PersonReadSerializer

    def get_queryset(self):
        p = self.request.query_params
        return get_all_persons(search=p.get("search"), default_only=p.get("is_default") in ("1", "true"))

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        person = create_person(name=serializer.validated_data["name"], user=request.user)
        return Response(PersonReadSerializer(person).data, status=status.HTTP_201_CREATED)


class PersonRetrieveUpdateDestroyView(generics.RetrieveUpdateDestroyAPIView):
    """
    GET          /handover/persons/<pk>/  — all authenticated
    PATCH/DELETE /handover/persons/<pk>/  — admin/superuser only
    """
    permission_classes = [PersonEditDeleteAdminOnly]
    http_method_names = ["get", "patch", "delete"]

    def get_serializer_class(self):
        return PersonWriteSerializer if self.request.method == "PATCH" else PersonReadSerializer

    def get_object(self):
        return get_person_by_id(self.kwargs["pk"])

    def update(self, request, *args, **kwargs):
        self.get_object()  # 404 if missing
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        person = update_person(
            pk=self.kwargs["pk"], name=serializer.validated_data["name"], user=request.user,
        )
        return Response(PersonReadSerializer(person).data)

    def destroy(self, request, *args, **kwargs):
        self.get_object()  # 404 if missing
        delete_person(pk=self.kwargs["pk"], user=request.user)
        return Response({"detail": "Person deleted."}, status=status.HTTP_200_OK)


class HandOverView(generics.GenericAPIView):
    """
    POST /handover/hand-over/  {"person_id": 2, "invoice_ids": [1, 2, 3]}
    One or many invoices, all authenticated.
    """
    permission_classes = [IsAuthenticated]
    serializer_class = HandOverSerializer

    def post(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        return Response(hand_over_invoices(user=request.user, **serializer.validated_data))


class InvoiceHandoverHistoryView(generics.ListAPIView):
    """GET /handover/invoices/<invoice_id>/history/ — newest first, paginated."""
    permission_classes = [IsAuthenticated]
    serializer_class = InvoiceHandoverReadSerializer

    def get_queryset(self):
        return get_invoice_history(self.kwargs["invoice_id"])
