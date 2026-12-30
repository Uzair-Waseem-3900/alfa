from django.db import migrations


def create_trigram_index(apps, schema_editor):
    # Serves search_q on Person.name. PostgreSQL only; a no-op on SQLite.
    if schema_editor.connection.vendor != "postgresql":
        return
    schema_editor.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm;")
    schema_editor.execute(
        "CREATE INDEX IF NOT EXISTS idx_person_name_trgm "
        "ON handover_person USING gin (upper(name) gin_trgm_ops);"
    )


def drop_trigram_index(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    schema_editor.execute("DROP INDEX IF EXISTS idx_person_name_trgm;")


class Migration(migrations.Migration):

    dependencies = [("handover", "0001_initial")]

    operations = [migrations.RunPython(create_trigram_index, drop_trigram_index)]
