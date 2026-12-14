import time
from contextlib import contextmanager
from itertools import groupby

import yaml
from django.apps import apps
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.core.management.color import no_style
from django.core.serializers.python import Deserializer as PythonDeserializer
from django.db import DEFAULT_DB_ALIAS, connections, transaction
from django.db.models.constants import OnConflict
from django.db.models.signals import post_delete, post_save

from .restore_full_backup import BACKUP_DIR

try:
    from yaml import CSafeLoader as _YamlLoader  # C parser — far faster than the pure-Python one loaddata uses
except ImportError:  # pragma: no cover
    from yaml import SafeLoader as _YamlLoader

ROWS_PER_BATCH = 500


# ---------------------------------------------------------------------------
# Activity-log suppression — scoped to this command only. loaddata sends
# post_save for every restored row and activity_log's receiver ignores
# `raw`, so each restored row of a tracked model would otherwise cost ~5 extra
# queries AND write a fake "Created ..." event that never happened.
# ---------------------------------------------------------------------------

@contextmanager
def activity_log_signals_disconnected():
    from activity_log import tracking

    for app_label, model_name in tracking.TRACKED_MODELS:
        try:
            model = apps.get_model(app_label, model_name)
        except LookupError:
            continue
        post_save.disconnect(sender=model, dispatch_uid=f"activity_log_save_{app_label}_{model_name}")
        post_delete.disconnect(sender=model, dispatch_uid=f"activity_log_delete_{app_label}_{model_name}")
    try:
        yield
    finally:
        # Idempotent (dispatch_uid) — puts every receiver back exactly as
        # ActivityLogConfig.ready() originally connected them.
        tracking.connect_signals()


# ---------------------------------------------------------------------------
# File reading — in bounded batches, never the whole file at once
# ---------------------------------------------------------------------------

def _count_entries(path) -> int:
    with open(path, encoding="utf-8") as f:
        return sum(1 for line in f if line.startswith("- model:"))


def _iter_entry_batches(path, size=None):
    """
    Yields YAML text for `size` fixture entries at a time. Every entry in the
    file starts at column 0 with "- model:", so splitting on that is exact.
    """
    size = size or ROWS_PER_BATCH
    lines, count = [], 0
    with open(path, encoding="utf-8") as f:
        for line in f:
            if line.startswith("- model:"):
                if count == size:
                    yield "".join(lines)
                    lines, count = [], 0
                count += 1
            lines.append(line)
    if lines:
        yield "".join(lines)


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------

def _raw_upsert(model, objs, alias) -> None:
    """
    Batched equivalent of what loaddata does row by row (a RAW save: no
    pre_save, so auto_now/auto_now_add timestamps keep the backed-up values
    instead of being stamped with "now"; insert-or-update on the pk, so rows
    that already exist — e.g. seeded by a migration — are overwritten).
    """
    connection = connections[alias]
    meta = model._meta
    fields = list(meta.local_concrete_fields)
    update_fields = [f for f in fields if not f.primary_key]
    if update_fields:
        options = dict(on_conflict=OnConflict.UPDATE, update_fields=update_fields, unique_fields=[meta.pk])
    else:
        options = dict(on_conflict=OnConflict.IGNORE)

    batch = max(connection.ops.bulk_batch_size(fields, objs), 1)
    manager = model._base_manager.using(alias)
    for i in range(0, len(objs), batch):
        manager._insert(objs[i:i + batch], fields=fields, using=alias, raw=True, **options)


def _write_run(model, deserialized, alias) -> None:
    """One run of consecutive same-model entries."""
    # M2M data, or multi-table inheritance, needs the full raw save — rare
    # (users.user groups/permissions), so per-object is fine for those.
    batchable = [] if model._meta.parents else [d for d in deserialized if not d.m2m_data]
    batchable_ids = {id(d) for d in batchable}
    for d in deserialized:
        if id(d) not in batchable_ids:
            d.save(using=alias)
    if batchable:
        _raw_upsert(model, [d.object for d in batchable], alias)


def load_fixture_file(path, *, alias=DEFAULT_DB_ALIAS, write=lambda msg: None) -> int:
    """
    Loads one Django-fixture YAML file into `alias` in a single transaction.
    Returns the number of rows loaded. Raises on any problem (nothing is
    committed in that case).
    """
    connection = connections[alias]
    total = _count_entries(path)
    if total == 0:
        raise CommandError(f"{path} contains no fixture entries.")

    started = time.monotonic()
    loaded = 0
    touched_models = set()

    with transaction.atomic(using=alias):
        with connection.constraint_checks_disabled():
            for text in _iter_entry_batches(path):
                rows = yaml.load(text, Loader=_YamlLoader)
                if not isinstance(rows, list):
                    raise CommandError("Backup file is not a valid fixture list.")
                deserialized = list(PythonDeserializer(rows, using=alias, handle_forward_references=True))
                for d in deserialized:
                    if d.deferred_fields:
                        raise CommandError(
                            f"Unresolved forward reference in {d.object._meta.label} (pk={d.object.pk}); "
                            "this fixture needs the standard loaddata command."
                        )

                for model, run in groupby(deserialized, key=lambda d: type(d.object)):
                    run = list(run)
                    _write_run(model, run, alias)
                    touched_models.add(model)

                loaded += len(deserialized)
                write(f"  {loaded}/{total} rows ({loaded * 100 // total}%)  [{time.monotonic() - started:.0f}s]")

        # Same post-load steps loaddata performs.
        connection.check_constraints(table_names=[m._meta.db_table for m in touched_models])
        for sql in connection.ops.sequence_reset_sql(no_style(), touched_models):
            with connection.cursor() as cursor:
                cursor.execute(sql)

    return loaded


class Command(BaseCommand):
    help = (
        "Restores a full backup like restore_full_backup, but fast and without "
        "writing activity-log events for the restored rows: reads the file in "
        "batches, inserts in batches, shows progress, and disconnects the "
        "activity-log signals for the duration of this command only. Same "
        "input folder as restore_full_backup (exactly one .yaml file in "
        "backend/backups/backup_files/full_backup_file/)."
    )

    def handle(self, *args, **options):
        yaml_files = sorted(BACKUP_DIR.glob("*.yaml"))

        if not yaml_files:
            raise CommandError(
                f"No .yaml file found in {BACKUP_DIR}. "
                "Unzip your downloaded backup and place the single .yaml file there, then re-run this command."
            )
        if len(yaml_files) > 1:
            names = "\n".join(f"  - {f.name}" for f in yaml_files)
            raise CommandError(
                f"Expected exactly one .yaml file in {BACKUP_DIR}, found {len(yaml_files)}:\n{names}\n"
                "Remove the ones you don't want to restore and re-run this command."
            )

        backup_file = yaml_files[0]
        self.stdout.write(f"Restoring from: {backup_file.name}")

        self.stdout.write("Applying migrations to the current database...")
        call_command("migrate", interactive=False, verbosity=1)

        self.stdout.write("Loading backup data (activity log suppressed)...")
        try:
            with activity_log_signals_disconnected():
                loaded = load_fixture_file(backup_file, write=self.stdout.write)
        except CommandError:
            raise
        except Exception as exc:
            raise CommandError(
                f"Failed to load {backup_file.name}: {exc}\n"
                "Nothing was committed — the database is unchanged. This usually means the file isn't a "
                "valid backup fixture, or the database's schema doesn't match what this file expects "
                "(wrong codebase version)."
            )

        self.stdout.write(self.style.SUCCESS(
            f"Full backup restored successfully from {backup_file.name} ({loaded} rows)."
        ))
