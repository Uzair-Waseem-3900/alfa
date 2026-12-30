from django.db import migrations
from django.utils import timezone


def assign_default_person(apps, schema_editor):
    db = schema_editor.connection.alias
    Person = apps.get_model("handover", "Person")
    Invoice = apps.get_model("billing", "Invoice")

    person, _ = Person.objects.using(db).get_or_create(
        is_default=True, defaults={"name": "Office"},
    )
    # Every invoice, soft-deleted and opening-balance ones included.
    # updated_at is set by hand so incremental backups pick the rows up.
    Invoice._base_manager.using(db).filter(holder__isnull=True).update(
        holder=person, updated_at=timezone.now(),
    )


class Migration(migrations.Migration):

    dependencies = [
        ("handover", "0002_person_name_trigram_index"),
        ("billing", "0017_invoice_holder_invoice_invoice_holder_created_idx"),
    ]

    operations = [migrations.RunPython(assign_default_person, migrations.RunPython.noop)]
