import zipfile
from decimal import Decimal
from io import BytesIO
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient, APIRequestFactory, force_authenticate

from users.models import User

from .models import BackupFlow, BackupHistory
from .services import collect_backup_data, run_local_backup
from .views import BackupHistoryListView


def make_admin(email="admin@example.com"):
    return User.objects.create_user(
        email=email, password="Adm1n-secret!", first_name="Admin",
        last_name="User", is_staff=True,
    )


def make_normal_user(email="normal@example.com"):
    return User.objects.create_user(
        email=email, password="N0rmal-secret!", first_name="Normal", last_name="User",
    )


class CollectBackupDataTests(TestCase):
    def setUp(self):
        self.admin = make_admin()

    def test_full_collection_includes_every_row_and_excludes_own_bookkeeping(self):
        from cash_flow.services import create_expense, create_expense_category
        from data_entry.services import create_opening_cash
        from payment_methods.models import PaymentMethod

        create_opening_cash(amount=Decimal("100"), user=self.admin)
        cash = PaymentMethod.objects.get_or_create(name="Cash", defaults={"balance": Decimal("1000000")})[0]
        cat = create_expense_category(name="Utilities", user=self.admin)
        create_expense(
            name="Electricity", category_id=cat.id, amount=Decimal("10"),
            expense_date=timezone.now().date(), method_allocations=[(cash, Decimal("10"))], user=self.admin,
        )

        collected = collect_backup_data(since=None, as_of=timezone.now())
        labels = {m["label"] for m in collected["manifest_models"]}

        self.assertIn("users.user", labels)
        self.assertIn("cash_flow.expense", labels)
        # This app's own bookkeeping is never included in its own backup.
        self.assertNotIn("backups.backuphistory", labels)
        self.assertNotIn("backups.backupflow", labels)
        self.assertGreater(collected["row_count"], 0)

    def test_incremental_only_includes_rows_changed_since_watermark(self):
        from cash_flow.services import create_expense_category

        watermark = timezone.now()
        create_expense_category(name="After Watermark", user=self.admin)

        collected = collect_backup_data(since=watermark, as_of=timezone.now())
        cat_entry = next(
            (m for m in collected["manifest_models"] if m["label"] == "cash_flow.expensecategory"), None,
        )
        self.assertIsNotNone(cat_entry)
        self.assertEqual(cat_entry["count"], 1)


class LocalBackupTests(TestCase):
    def setUp(self):
        self.admin = make_admin()

    def test_full_backup_produces_zip_and_advances_watermark(self):
        zip_file, filename = run_local_backup(backup_type=BackupHistory.BackupType.FULL, user=self.admin)

        self.assertTrue(filename.startswith("backup-full-"))
        with zip_file, zipfile.ZipFile(zip_file) as zf:
            self.assertEqual(len(zf.namelist()), 1)
            content = zf.read(zf.namelist()[0]).decode()
            self.assertIn("users.user", content)

        history = BackupHistory.objects.get()
        self.assertEqual(history.status, BackupHistory.Status.SUCCESS)
        self.assertEqual(history.destination, BackupHistory.Destination.LOCAL)
        self.assertIsNone(history.covers_from)
        self.assertGreater(history.row_count, 0)

        flow = BackupFlow.get_instance()
        self.assertIsNotNone(flow.local_last_backup_at)

    def test_incremental_with_no_prior_backup_degrades_to_full(self):
        zip_file, filename = run_local_backup(backup_type=BackupHistory.BackupType.INCREMENTAL, user=self.admin)
        zip_file.close()
        self.assertTrue(filename.startswith("backup-full-"))
        history = BackupHistory.objects.get()
        self.assertEqual(history.backup_type, BackupHistory.BackupType.FULL)
        self.assertIsNone(history.covers_from)

    def test_second_incremental_only_covers_since_last_watermark(self):
        run_local_backup(backup_type=BackupHistory.BackupType.FULL, user=self.admin)[0].close()
        first_watermark = BackupFlow.get_instance().local_last_backup_at

        zip_file, filename = run_local_backup(backup_type=BackupHistory.BackupType.INCREMENTAL, user=self.admin)
        zip_file.close()
        self.assertTrue(filename.startswith("backup-incremental-"))

        history = BackupHistory.objects.order_by("-created_at").first()
        self.assertEqual(history.backup_type, BackupHistory.BackupType.INCREMENTAL)
        self.assertEqual(history.covers_from, first_watermark)

    def test_failure_is_recorded_and_watermark_is_not_advanced(self):
        with patch("backups.services.collect_backup_data", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                run_local_backup(backup_type=BackupHistory.BackupType.FULL, user=self.admin)

        history = BackupHistory.objects.get()
        self.assertEqual(history.status, BackupHistory.Status.FAILED)
        self.assertEqual(history.error_message, "boom")
        self.assertIsNone(BackupFlow.get_instance().local_last_backup_at)


class ChunkedFixtureTests(TestCase):
    """The streamed output must be byte-for-byte the single-call fixture."""

    def setUp(self):
        self.admin = make_admin()
        for i in range(7):
            make_normal_user(email=f"u{i}@example.com")

    def _single_call_yaml(self, as_of):
        from django.core import serializers
        from itertools import chain
        from .services import _base_queryset, _get_timestamp_field, _iter_backup_models

        querysets = []
        for model in _iter_backup_models():
            qs = _base_queryset(model)
            ts = _get_timestamp_field(model)
            if ts:
                qs = qs.filter(**{f"{ts}__lte": as_of})
            if qs.exists():
                querysets.append(qs.order_by("pk"))
        return serializers.serialize("yaml", chain(*querysets))

    def test_chunked_output_identical_to_single_serialize_call(self):
        as_of = timezone.now()
        expected = self._single_call_yaml(as_of)
        # Chunk size 3 forces several pages per model (9 users -> 3 pages).
        with patch("backups.services._SERIALIZE_CHUNK_SIZE", 3):
            collected = collect_backup_data(since=None, as_of=as_of)
            chunks = list(collected["fixture_chunks"])
        self.assertGreater(len(chunks), 3)
        self.assertEqual("".join(chunks), expected)

    def test_chunked_output_round_trips_through_loaddata(self):
        import tempfile
        from django.core.management import call_command

        with patch("backups.services._SERIALIZE_CHUNK_SIZE", 3):
            collected = collect_backup_data(since=None, as_of=timezone.now())
            text = "".join(collected["fixture_chunks"])
        expected_emails = set(User.objects.values_list("email", flat=True))

        User.objects.all().delete()
        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False, encoding="utf-8") as f:
            f.write(text)
        call_command("loaddata", f.name, verbosity=0)
        import os
        os.unlink(f.name)

        self.assertEqual(set(User.objects.values_list("email", flat=True)), expected_emails)

    def test_local_view_streams_valid_zip_download(self):
        from .views import FullLocalBackupView

        request = APIRequestFactory().post("/api/backups/full/local/")
        force_authenticate(request, user=self.admin)
        response = FullLocalBackupView.as_view()(request)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/zip")
        self.assertIn("backup-full-", response["Content-Disposition"])
        body = b"".join(response.streaming_content)
        with zipfile.ZipFile(BytesIO(body)) as zf:
            self.assertEqual(len(zf.namelist()), 1)
            self.assertIn("users.user", zf.read(zf.namelist()[0]).decode())

    def test_local_view_normal_user_gets_403(self):
        from .views import FullLocalBackupView

        request = APIRequestFactory().post("/api/backups/full/local/")
        force_authenticate(request, user=make_normal_user("n2@example.com"))
        self.assertEqual(FullLocalBackupView.as_view()(request).status_code, 403)

    def test_failure_mid_stream_is_recorded_and_watermark_not_advanced(self):
        def exploding_chunks(querysets):
            yield "- model: x\n"
            raise RuntimeError("mid-stream boom")

        with patch("backups.services._iter_fixture_chunks", exploding_chunks):
            with self.assertRaises(RuntimeError):
                run_local_backup(backup_type=BackupHistory.BackupType.FULL, user=self.admin)

        self.assertEqual(BackupHistory.objects.get().status, BackupHistory.Status.FAILED)
        self.assertIsNone(BackupFlow.get_instance().local_last_backup_at)


class RestoreWithoutLogTests(TestCase):
    """restore_full_backup_without_log's loader."""

    def setUp(self):
        from cash_flow.services import create_expense_category
        from django.contrib.auth.models import Group

        self.admin = make_admin()
        self.group = Group.objects.create(name="restore-test-group")
        self.admin.groups.add(self.group)
        for i in range(4):
            create_expense_category(name=f"Cat {i}", user=self.admin)

    def _dump(self, as_of):
        return "".join(collect_backup_data(since=None, as_of=as_of)["fixture_chunks"])

    def _write(self, text):
        import tempfile
        f = tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False, encoding="utf-8")
        f.write(text)
        f.close()
        self.addCleanup(lambda: __import__("os").unlink(f.name))
        return f.name

    def test_restore_is_identical_to_original_including_timestamps_and_m2m(self):
        from cash_flow.models import ExpenseCategory
        from .management.commands.restore_full_backup_without_log import load_fixture_file

        as_of = timezone.now()
        original = self._dump(as_of)
        path = self._write(original)

        # Change rows (exercises the overwrite path) and delete some (insert path).
        User.objects.update(first_name="CHANGED")
        self.admin.groups.clear()
        ExpenseCategory.objects.all().delete()

        with patch("backups.management.commands.restore_full_backup_without_log.ROWS_PER_BATCH", 2):
            # small batches => many batches + runs of the same model split across them
            loaded = load_fixture_file(path)

        self.assertGreater(loaded, 0)
        self.assertEqual(self._dump(as_of), original)  # byte-identical: values, auto_now timestamps, M2M
        self.assertEqual(list(self.admin.groups.values_list("name", flat=True)), ["restore-test-group"])

    def test_no_activity_events_written_and_signals_reconnected(self):
        from activity_log.models import ActivityEvent
        from activity_log import tracking
        from django.apps import apps
        from django.db.models.signals import post_save
        from .management.commands.restore_full_backup_without_log import (
            activity_log_signals_disconnected, load_fixture_file,
        )

        path = self._write(self._dump(timezone.now()))
        before = ActivityEvent.objects.count()

        with activity_log_signals_disconnected():
            load_fixture_file(path)

        self.assertEqual(ActivityEvent.objects.count(), before)
        # Every tracked model's receiver is back afterward.
        for app_label, model_name in tracking.TRACKED_MODELS:
            try:
                model = apps.get_model(app_label, model_name)
            except LookupError:
                continue
            self.assertTrue(post_save.has_listeners(model), f"post_save not reconnected for {app_label}.{model_name}")

    def test_signals_reconnected_even_when_load_fails(self):
        from django.apps import apps
        from django.db.models.signals import post_save
        from .management.commands.restore_full_backup_without_log import (
            activity_log_signals_disconnected, load_fixture_file,
        )
        from django.core.management.base import CommandError

        bad = self._write("not: a fixture list\n")
        with self.assertRaises(CommandError):
            with activity_log_signals_disconnected():
                load_fixture_file(bad)
        self.assertTrue(post_save.has_listeners(apps.get_model("cash_flow", "expensecategory")))

    def test_empty_file_is_rejected(self):
        from django.core.management.base import CommandError
        from .management.commands.restore_full_backup_without_log import load_fixture_file

        with self.assertRaises(CommandError):
            load_fixture_file(self._write(""))

    def test_failure_rolls_back_everything(self):
        from cash_flow.models import ExpenseCategory
        from django.core.management.base import CommandError
        from .management.commands.restore_full_backup_without_log import load_fixture_file

        good = self._dump(timezone.now())
        # A valid first batch followed by garbage in a later batch.
        path = self._write(good + "- model: no.such_model\n  pk: 1\n  fields: {}\n")
        ExpenseCategory.objects.all().delete()
        with patch("backups.management.commands.restore_full_backup_without_log.ROWS_PER_BATCH", 2):
            with self.assertRaises(Exception):
                load_fixture_file(path)
        self.assertEqual(ExpenseCategory.objects.count(), 0)  # nothing from the good batches stuck


class BackupHistoryListPermissionTests(TestCase):
    def test_admin_sees_history_newest_first(self):
        admin = make_admin()
        run_local_backup(backup_type=BackupHistory.BackupType.FULL, user=admin)[0].close()
        run_local_backup(backup_type=BackupHistory.BackupType.INCREMENTAL, user=admin)[0].close()

        request = APIRequestFactory().get("/api/backups/history/")
        force_authenticate(request, user=admin)
        response = BackupHistoryListView.as_view()(request)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data["results"]), 2)
        self.assertEqual(response.data["results"][0]["backup_type"], "incremental")

    def test_normal_user_can_view_history(self):
        request = APIRequestFactory().get("/api/backups/history/")
        force_authenticate(request, user=make_normal_user())
        response = BackupHistoryListView.as_view()(request)
        self.assertEqual(response.status_code, 200)


class NormalUserBackupAccessTests(TestCase):
    """Remote backup only: no file with the database ever reaches a normal user."""

    def setUp(self):
        self.api = APIClient()
        self.api.force_authenticate(make_normal_user())

    def test_remote_backup_stats_and_history_allowed(self):
        summary = {
            "backup_type": "full", "covers_from": None, "covers_to": timezone.now(),
            "row_count": 0, "models": [], "schema_migrated": False,
        }
        # The real remote database is never touched from a test.
        with patch("backups.views.remote_backup_configured", return_value=True), \
             patch("backups.views.run_remote_backup", return_value=summary) as run:
            for kind in ("full", "incremental"):
                self.assertEqual(self.api.post(f"/api/backups/{kind}/remote/").status_code, 200, kind)
        self.assertEqual([c.kwargs["backup_type"] for c in run.call_args_list], ["full", "incremental"])
        for url in ("/api/backups/stats/", "/api/backups/history/"):
            self.assertEqual(self.api.get(url).status_code, 200, url)

    def test_downloads_stay_blocked(self):
        with patch("backups.views.run_local_backup") as run:
            for kind in ("full", "incremental"):
                self.assertEqual(self.api.post(f"/api/backups/{kind}/local/").status_code, 403, kind)
        run.assert_not_called()


class DefaultShelfRemoteBackupTests(TestCase):
    """Regression tests for uniq_single_default_shelf during remote backups."""

    def setUp(self):
        self.admin = make_admin()

    def test_set_default_shelf_bumps_updated_at_and_updated_by_on_old_default(self):
        from purchases.services import create_shelf, set_default_shelf

        shelf_a = create_shelf(name="Shelf A", user=self.admin)
        shelf_b = create_shelf(name="Shelf B", user=self.admin)
        self.assertTrue(shelf_a.is_default)
        self.assertFalse(shelf_b.is_default)

        other_admin = make_admin("admin2@example.com")
        watermark = timezone.now()
        set_default_shelf(pk=shelf_b.pk, user=other_admin)

        shelf_a.refresh_from_db()
        shelf_b.refresh_from_db()
        self.assertFalse(shelf_a.is_default)
        self.assertTrue(shelf_b.is_default)
        self.assertGreater(shelf_a.updated_at, watermark)
        self.assertEqual(shelf_a.updated_by, other_admin)

        collected = collect_backup_data(since=watermark, as_of=timezone.now())
        shelf_entry = next(
            (m for m in collected["manifest_models"] if m["label"] == "purchases.shelf"), None,
        )
        self.assertIsNotNone(shelf_entry)
        self.assertEqual(shelf_entry["count"], 2)

    def test_remote_backup_clears_existing_default_before_writing_shelf_batch(self):
        from contextlib import nullcontext
        from purchases.models import Shelf
        from purchases.services import create_shelf
        from .services import _base_queryset as real_base_queryset, run_remote_backup

        shelf_a = create_shelf(name="Shelf A", user=self.admin)  # smaller pk, is_default=True
        create_shelf(name="Shelf B", user=self.admin)  # larger pk, is_default=False

        events = []
        in_write_loop = {"active": False}

        class FakeRemoteQS:
            def __init__(self, model):
                self.model = model
                self._exclude_pk = None
                self._filter_kwargs = None

            def using(self, alias):
                events.append(("using", alias))
                return self

            def filter(self, **kwargs):
                self._filter_kwargs = kwargs
                return self

            def exclude(self, **kwargs):
                self._exclude_pk = kwargs.get("pk")
                return self

            def update(self, **kwargs):
                events.append(("clear", self.model._meta.label_lower, self._filter_kwargs, self._exclude_pk, kwargs))
                return 1

        def base_qs_side_effect(model):
            if model is Shelf and in_write_loop["active"]:
                return FakeRemoteQS(model)
            return real_base_queryset(model)

        class FakeRemoteConn:
            def constraint_checks_disabled(self):
                in_write_loop["active"] = True
                return nullcontext()

            def check_constraints(self, table_names=None):
                events.append(("check_constraints", bool(table_names)))

            class ops:
                @staticmethod
                def sequence_reset_sql(style, models):
                    return []

        def fake_write_run(model, run, alias):
            events.append(("write_run", model._meta.label_lower, alias, [(d.object.pk, getattr(d.object, "is_default", None)) for d in run]))

        with patch("backups.services.remote_backup_configured", return_value=True), \
             patch("backups.services._ensure_remote_schema_synced", return_value=False), \
             patch("backups.services.transaction.atomic"), \
             patch("backups.services._prune_remote_model"), \
             patch("backups.services._base_queryset", side_effect=base_qs_side_effect), \
             patch("backups.services.connections", {"backup_remote": FakeRemoteConn()}), \
             patch("backups.management.commands.restore_full_backup_without_log._write_run", side_effect=fake_write_run):
            run_remote_backup(backup_type=BackupHistory.BackupType.FULL, user=self.admin)

        clear_idx = next(i for i, e in enumerate(events) if e[0] == "clear")
        shelf_write_idx = next(i for i, e in enumerate(events) if e[0] == "write_run" and e[1] == "purchases.shelf")
        self.assertLess(clear_idx, shelf_write_idx)
        self.assertEqual(
            events[clear_idx],
            ("clear", "purchases.shelf", {"is_default": True}, shelf_a.pk, {"is_default": False}),
        )

    def test_get_applied_migrations_returns_empty_set_when_table_missing(self):
        from .services import _get_applied_migrations

        class FakeRecorder:
            def __init__(self, connection):
                pass

            def has_table(self):
                return False

            @property
            def migration_qs(self):
                raise AssertionError("migration_qs must not be queried when django_migrations does not exist")

        with patch("backups.services.MigrationRecorder", FakeRecorder), \
             patch("backups.services.connections", {"backup_remote": object()}):
            self.assertEqual(_get_applied_migrations("backup_remote"), set())
