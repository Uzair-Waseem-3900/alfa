from rest_framework import serializers

from .models import InvoiceHandover, Person

MAX_BULK_HANDOVER = 500
MAX_ID = 2**63 - 1


class PersonReadSerializer(serializers.ModelSerializer):
    class Meta:
        model = Person
        fields = ["id", "name", "is_default", "created_at"]
        read_only_fields = fields


class PersonWriteSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=255)


class HandOverSerializer(serializers.Serializer):
    person_id = serializers.IntegerField(min_value=1, max_value=MAX_ID)
    invoice_ids = serializers.ListField(
        child=serializers.IntegerField(min_value=1, max_value=MAX_ID),
        allow_empty=False, max_length=MAX_BULK_HANDOVER,
    )


class InvoiceHandoverReadSerializer(serializers.ModelSerializer):
    from_person_name = serializers.CharField(source="from_person.name", read_only=True, allow_null=True)
    to_person_name = serializers.CharField(source="to_person.name", read_only=True)
    handed_by = serializers.StringRelatedField(read_only=True)

    class Meta:
        model = InvoiceHandover
        fields = [
            "id", "from_person", "from_person_name", "to_person", "to_person_name",
            "handed_by", "created_at",
        ]
        read_only_fields = fields
