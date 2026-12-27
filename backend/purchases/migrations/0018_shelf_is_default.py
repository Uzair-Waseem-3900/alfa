from django.db import migrations, models


def mark_earliest_shelf_default(apps, schema_editor):
    """Existing setups keep working: the earliest live shelf (what
    get_default_shelf() used to return) becomes the default."""
    db_alias = schema_editor.connection.alias
    Shelf = apps.get_model("purchases", "Shelf")
    if Shelf.objects.using(db_alias).filter(is_default=True).exists():
        return
    first = Shelf.objects.using(db_alias).filter(is_deleted=False).order_by("id").first()
    if first is not None:
        Shelf.objects.using(db_alias).filter(pk=first.pk).update(is_default=True)


class Migration(migrations.Migration):

    dependencies = [
        ("purchases", "0017_inventory_avg_unit_cost"),
    ]

    operations = [
        migrations.AddField(
            model_name="shelf",
            name="is_default",
            field=models.BooleanField(default=False),
        ),
        migrations.RunPython(mark_earliest_shelf_default, migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name="shelf",
            constraint=models.UniqueConstraint(
                condition=models.Q(("is_default", True)),
                fields=("is_default",), name="uniq_single_default_shelf",
            ),
        ),
    ]
