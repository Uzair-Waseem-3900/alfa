import tempfile
import typing
import zipfile
from collections import defaultdict
from itertools import groupby

import yaml
from django.apps import apps
from django.conf import settings
from django.core import serializers
from django.core.exceptions import FieldDoesNotExist
from django.core.management import call_command
from django.core.management.color import no_style
from django.core.serializers.python import Deserializer as PythonDeserializer
from django.db import connections, transaction
from django.db.migrations.recorder import MigrationRecorder

from .models import BackupFlow, BackupHistory


# ---------------------------------------------------------------------------
# Model discovery
# ---------------------------------------------------------------------------

def _iter_backup_models():
    """
    Every model across the project's own apps (EXTERNAL_APPS) — never
    Django's own framework tables (auth groups/permissions, sessions,
    contenttypes, JWT blacklist), and never this app's own bookkeeping
    models (BackupFlow/BackupHistory — backing up backup metadata is
    pointless and would grow every run).
    """
    for app_label in settings.EXTERNAL_APPS:
        if app_label == "backups":
            continue
        try:
            app_config = apps.get_app_config(app_label)
        except LookupError:
            continue
        for model in app_config.get_models():
            yield model


def _get_timestamp_field(model) -> str | None:
    """
    Prefer 'updated_at' (AuditMixin's edit-tracking field) for incremental
    filtering; fall back to 'created_at' if that's all a model has; None
    means this model has no timestamp to filter by, so every backup —
    incremental or not — includes it in full (cheap, these are small
    lookup/config tables).
    """
    for field_name in ("updated_at", "created_at"):
        try:
            model._meta.get_field(field_name)
            return field_name
        except FieldDoesNotExist:
            continue
    return None


def _base_queryset(model):
    """
    Full backup content, not the soft-delete-filtered default — a backup
    that silently dropped soft-deleted rows wouldn't be a real backup.
    """
    manager = model.all_objects if hasattr(model, "all_objects") else model._default_manager
    return manager.all()


# ---------------------------------------------------------------------------
# Collection — the one function every backup endpoint (local/remote,
# full/incremental) funnels through
# ---------------------------------------------------------------------------

_SERIALIZE_CHUNK_SIZE = 500


def _iter_fixture_chunks(querysets):
    """
    Yields the fixture YAML in small pieces instead of one giant string —
    this is what keeps memory flat. Django's YAML serializer builds every
    row as a Python dict before dumping, so serializing the whole database
    in one call needs RAM proportional to the whole database (that is what
    got the Render free instance (512MB) OOM-killed).

    Each querysets entry is read in pk-ordered keyset pages (`pk > last_pk`,
    LIMIT chunk) — bounded memory, no server-side cursor (those misbehave
    behind some poolers) — and each page is serialized on its own. Every
    piece is a top-level YAML block list ("- model: ..."), so the pieces
    simply concatenate into ONE valid fixture list, identical in format to a
    single `serialize()` call: `loaddata` restores it unchanged.
    """
    for qs in querysets:
        last_pk = None
        while True:
            page_qs = qs if last_pk is None else qs.filter(pk__gt=last_pk)
            page = list(page_qs[:_SERIALIZE_CHUNK_SIZE])
            if not page:
                break
            yield serializers.serialize("yaml", page)
            last_pk = page[-1].pk
            if len(page) < _SERIALIZE_CHUNK_SIZE:
                break


def collect_backup_data(*, since=None, as_of) -> dict:
    """
    Returns {
        "fixture_chunks": <generator of YAML string pieces — consume it ONCE>,
        "manifest_models": [{"label": ..., "count": ...}, ...],
        "row_count": <total>,
    }

    Concatenating every piece of `fixture_chunks` gives ONE combined
    serialization of every included row, across every model, in the exact
    format `manage.py dumpdata --format yaml` produces — which means
    restoring it is just `manage.py loaddata <file>`, no custom import
    script needed. Model order follows settings.EXTERNAL_APPS (already
    roughly FK-dependency-ordered: users, purchases, billing, ... last),
    same order `loaddata` would need to insert rows without FK violations.
    The pieces are produced lazily while the caller consumes them, so
    memory stays bounded by one chunk, not the dataset.

    `as_of` is captured ONCE by the caller before this runs — every model is
    filtered by that same fixed timestamp, so the backup represents one
    precise, reproducible point in time regardless of how long collection
    itself takes or what writes land on the live tables while it runs.
    """
    manifest_models = []
    total_rows = 0
    querysets = []

    for model in _iter_backup_models():
        label = f"{model._meta.app_label}.{model._meta.model_name}"
        qs = _base_queryset(model)

        ts_field = _get_timestamp_field(model)
        if ts_field:
            qs = qs.filter(**{f"{ts_field}__lte": as_of})
            if since is not None:
                qs = qs.filter(**{f"{ts_field}__gt": since})

        count = qs.count()
        if count == 0:
            continue

        querysets.append(qs.order_by("pk"))
        manifest_models.append({"label": label, "count": count})
        total_rows += count

    return {
        "fixture_chunks": _iter_fixture_chunks(querysets),
        "manifest_models": manifest_models,
        "row_count": total_rows,
    }


# ---------------------------------------------------------------------------
# Local delivery — one fixture file, zipped for compression, streamed
# straight back; nothing kept server-side. Restoring it is unzip, then
# `manage.py loaddata <file>`.
# ---------------------------------------------------------------------------

def _zip_chunks_to_tempfile(*, inner_filename: str, chunks):
    """
    Streams the pieces into a zip on a temp file (disk, not RAM), then
    returns that file rewound to the start. The temp file deletes itself
    when closed — the view hands it to FileResponse, which closes it once
    the download has been sent. On any failure it is closed (= deleted) here.
    """
    tmp = tempfile.TemporaryFile()
    try:
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zf:
            with zf.open(inner_filename, "w") as entry:
                for chunk in chunks:
                    entry.write(chunk.encode("utf-8"))
        tmp.seek(0)
        return tmp
    except BaseException:
        tmp.close()
        raise


def run_local_backup(*, backup_type: str, user) -> tuple[typing.BinaryIO, str]:
    """
    backup_type: BackupHistory.BackupType.FULL | INCREMENTAL
    Returns (zip_file, filename) — an open, rewound binary temp file holding
    a zip with exactly one YAML fixture file (the caller must close it —
    FileResponse does). Raises on failure (BackupHistory failure row is
    written here either way).
    """
    from django.utils import timezone

    as_of = timezone.now()
    flow = BackupFlow.get_instance()
    since = flow.local_last_backup_at if backup_type == BackupHistory.BackupType.INCREMENTAL else None

    if backup_type == BackupHistory.BackupType.INCREMENTAL and since is None:
        # No prior local backup exists yet — "everything since the last
        # backup" is meaningless (there isn't one), so this degenerates
        # into a full backup. Same precedent as the remote schema-change
        # auto-upgrade: silently do the correct thing instead of crashing
        # or producing an empty/misleading result.
        backup_type = BackupHistory.BackupType.FULL

    try:
        collected = collect_backup_data(since=since, as_of=as_of)

        to_stamp = as_of.strftime('%Y%m%d-%H%M%S')
        if backup_type == BackupHistory.BackupType.INCREMENTAL:
            # Embeds the exact covered range in the filename itself — no
            # separate manifest file needed for a restore script to detect
            # gaps in a chain of incremental files.
            from_stamp = since.strftime('%Y%m%d-%H%M%S')
            base_name = f"backup-incremental-{from_stamp}-to-{to_stamp}"
        else:
            base_name = f"backup-full-{to_stamp}"

        # Built BEFORE any success is recorded or the watermark advances —
        # if this fails, the failure path below runs instead, and neither
        # BackupHistory nor BackupFlow claims a backup that was never
        # actually produced.
        zip_file = _zip_chunks_to_tempfile(inner_filename=f"{base_name}.yaml", chunks=collected["fixture_chunks"])
    except Exception as exc:
        BackupHistory.objects.create(
            backup_type=backup_type, destination=BackupHistory.Destination.LOCAL,
            status=BackupHistory.Status.FAILED, covers_from=since, covers_to=as_of,
            error_message=str(exc), triggered_by=user,
        )
        raise

    BackupHistory.objects.create(
        backup_type=backup_type, destination=BackupHistory.Destination.LOCAL,
        status=BackupHistory.Status.SUCCESS, covers_from=since, covers_to=as_of,
        row_count=collected["row_count"], triggered_by=user,
    )
    flow.local_last_backup_at = as_of
    flow.save(update_fields=["local_last_backup_at"])

    return zip_file, f"{base_name}.zip"


# ---------------------------------------------------------------------------
# Remote delivery — real schema mirror on the configured Postgres target
# ---------------------------------------------------------------------------

def remote_backup_configured() -> bool:
    return "backup_remote" in settings.DATABASES


def _get_applied_migrations(database_alias: str) -> set:
    recorder = MigrationRecorder(connections[database_alias])
    # Brand-new empty remote databases do not have django_migrations yet;
    # treat that as zero applied migrations so migrate can bootstrap them.
    if not recorder.has_table():
        return set()
    return set(recorder.migration_qs.values_list("app", "name"))


def _ensure_remote_schema_synced() -> bool:
    """
    Compares applied migrations between 'default' (this working codebase's
    schema) and 'backup_remote'. Applies whatever the remote is missing —
    idempotent, and safe for the AddField/CreateModel-only migrations this
    project has (Postgres doesn't rebuild-and-drop-unrelated-columns the way
    SQLite did in the incident earlier this session).

    Returns True if the remote's schema had to change. The caller uses this
    to force a FULL backup afterward regardless of what was requested — a
    safety re-baseline so nothing from before the schema change is assumed
    already covered by an incremental watermark.

    Raises if the remote has migrations local doesn't — an unexpected
    divergence; proceeding against an unknown schema would be unsafe.
    """
    local_applied = _get_applied_migrations("default")
    remote_applied = _get_applied_migrations("backup_remote")

    extra_on_remote = remote_applied - local_applied
    if extra_on_remote:
        raise RuntimeError(
            f"Remote backup database has migrations not present in this codebase: "
            f"{sorted(extra_on_remote)}. Refusing to back up against an unexpectedly "
            f"diverged schema — investigate before retrying."
        )

    missing_on_remote = local_applied - remote_applied
    if not missing_on_remote:
        return False

    call_command("migrate", database="backup_remote", interactive=False, verbosity=0)

    still_missing = local_applied - _get_applied_migrations("backup_remote")
    if still_missing:
        raise RuntimeError(f"Remote database still missing migrations after migrate: {sorted(still_missing)}")

    return True


_PRUNE_BATCH_SIZE = 1000


def _prune_remote_model(model, seen_pks: set) -> None:
    """
    Deletes every row of `model` on the remote whose pk is NOT in `seen_pks`
    — same end result as `exclude(pk__in=seen_pks).delete()`, but without
    ever building one query carrying the full seen_pks list, or one DELETE
    matched against every other remote row at once. For a table that has
    grown to tens of thousands of rows, a single unbounded NOT IN/EXCLUDE
    query gets slow and memory-heavy; this reads the remote's existing pks
    (chunked, via .iterator(), read-only) into a plain list first — so no
    write happens while that read cursor is still open — then deletes the
    unseen ones in bounded batches.
    """
    remote_pks = list(
        _base_queryset(model).using("backup_remote")
        .order_by("pk").values_list("pk", flat=True)
        .iterator(chunk_size=_PRUNE_BATCH_SIZE)
    )
    to_delete = [pk for pk in remote_pks if pk not in seen_pks]
    for i in range(0, len(to_delete), _PRUNE_BATCH_SIZE):
        batch = to_delete[i:i + _PRUNE_BATCH_SIZE]
        _base_queryset(model).using("backup_remote").filter(pk__in=batch).delete()


def run_remote_backup(*, backup_type: str, user) -> dict:
    """
    Validates (and if needed, brings up to date) the remote database's
    schema before ever touching data, then loads the collected dataset
    directly into it via Django's deserializer. Returns a small summary
    dict for the response.
    """
    from django.utils import timezone

    if not remote_backup_configured():
        raise RuntimeError("No remote backup database configured (BACKUP_DATABASE is not set).")

    schema_migrated = _ensure_remote_schema_synced()
    if schema_migrated:
        # Schema just changed on remote — force a full re-baseline instead
        # of trusting the old incremental watermark to still be meaningful.
        backup_type = BackupHistory.BackupType.FULL

    as_of = timezone.now()
    flow = BackupFlow.get_instance()
    since = flow.remote_last_backup_at if backup_type == BackupHistory.BackupType.INCREMENTAL else None

    if backup_type == BackupHistory.BackupType.INCREMENTAL and since is None:
        # Same as the local path — no prior remote backup exists, so
        # "since last backup" is meaningless; do a full one instead.
        backup_type = BackupHistory.BackupType.FULL

    try:
        from .management.commands.restore_full_backup_without_log import (
            _YamlLoader, _write_run, activity_log_signals_disconnected,
        )

        collected = collect_backup_data(since=since, as_of=as_of)
        remote_conn = connections["backup_remote"]

        # Mirror restore_full_backup_without_log: batch upserts (500 rows per
        # INSERT ... ON CONFLICT DO UPDATE instead of 1-2 queries per row) and
        # disconnect activity_log signals so remote writes never spam fake
        # events into the local database.
        with activity_log_signals_disconnected():
            with transaction.atomic(using="backup_remote"):
                seen_pks = defaultdict(set)
                touched_models = set()

                with remote_conn.constraint_checks_disabled():
                    for chunk in collected["fixture_chunks"]:
                        rows = yaml.load(chunk, Loader=_YamlLoader)
                        if not rows:
                            continue
                        deserialized = list(PythonDeserializer(rows, using="backup_remote"))
                        for model, run in groupby(deserialized, key=lambda d: type(d.object)):
                            run = list(run)
                            if model._meta.label_lower == "purchases.shelf":
                                default_objs = [d.object for d in run if d.object.is_default]
                                if default_objs:
                                    # uniq_single_default_shelf is checked per row, so clear
                                    # whichever other shelf currently holds is_default=True
                                    # on remote before upserting the incoming default.
                                    (
                                        _base_queryset(model)
                                        .using("backup_remote")
                                        .filter(is_default=True)
                                        .exclude(pk=default_objs[0].pk)
                                        .update(is_default=False)
                                    )
                            _write_run(model, run, "backup_remote")
                            touched_models.add(model)
                            seen_pks[model].update(d.object.pk for d in run)

                    if backup_type == BackupHistory.BackupType.FULL:
                        # A full backup should leave the remote as an exact mirror,
                        # not just an append/update target — prune anything on the
                        # remote that's no longer in the source, including models
                        # that now have zero rows at all (never touched above).
                        # Incremental backups deliberately don't do this: a row
                        # deleted between two incrementals has no "changed" event
                        # an incremental filter can see, so hard deletes only
                        # propagate to the remote on the next full backup.
                        for model in _iter_backup_models():
                            _prune_remote_model(model, seen_pks.get(model, set()))

                if touched_models:
                    remote_conn.check_constraints(table_names=[m._meta.db_table for m in touched_models])
                    for sql in remote_conn.ops.sequence_reset_sql(no_style(), touched_models):
                        with remote_conn.cursor() as cursor:
                            cursor.execute(sql)
    except Exception as exc:
        BackupHistory.objects.create(
            backup_type=backup_type, destination=BackupHistory.Destination.REMOTE,
            status=BackupHistory.Status.FAILED, covers_from=since, covers_to=as_of,
            error_message=str(exc), triggered_by=user, schema_migrated=schema_migrated,
        )
        raise

    BackupHistory.objects.create(
        backup_type=backup_type, destination=BackupHistory.Destination.REMOTE,
        status=BackupHistory.Status.SUCCESS, covers_from=since, covers_to=as_of,
        row_count=collected["row_count"], triggered_by=user, schema_migrated=schema_migrated,
    )
    flow.remote_last_backup_at = as_of
    flow.save(update_fields=["remote_last_backup_at"])

    return {
        "backup_type": backup_type,
        "covers_from": since,
        "covers_to": as_of,
        "row_count": collected["row_count"],
        "models": collected["manifest_models"],
        "schema_migrated": schema_migrated,
    }
