# Remote Backup Fix Summary

## Problems Reported

1. **Frontend timeout & broken pipe** on `POST /api/backups/full/remote/`:
   - Frontend aborted with a timeout error (`30000ms` Axios default timeout), while local full backup waited until the backend finished.
   - Django logged `Broken pipe from ('127.0.0.1', 56463)` and `Internal Server Error: /api/backups/full/remote/`.
2. **Database constraint error** when running remote backup:
   - `UNIQUE constraint failed: purchases_shelf.is_default`
3. **Full remote backup running indefinitely without error**:
   - After removing the 30s frontend timeout and fixing migration `0018`, full remote backup ran row-by-row over the network (`53,277` rows across `74` models) while also firing `activity_log` signals locally.

---

## Root Causes Found

### 1. Frontend 30s Axios timeout on remote backups
- Local backups (`fullLocal`, `incrementalLocal`) in `frontend/src/services/backupsApi.js` use native `fetch()` with **no timeout**.
- Remote backups (`fullRemote`, `incrementalRemote`) used the shared Axios client in `frontend/src/utils/api.js`, which applies `timeout: backendConfig.getTimeout()` — `30000` ms (30 seconds) in `frontend/src/config/backend.js`.
- When remote backup took longer than 30s (schema sync, full load, pruning), Axios aborted the request before the backend responded, causing the broken pipe.

### 2. Migration `0018_shelf_is_default.py` ignored `schema_editor.connection.alias` *(the immediate bug behind the SQLite error)*
- Caught empirically during two-SQLite-DB verification.
- In `backend/purchases/migrations/0018_shelf_is_default.py`, `mark_earliest_shelf_default(apps, schema_editor)` queried and updated `Shelf.objects` without `.using(schema_editor.connection.alias)`.
- When `run_remote_backup()` called `call_command("migrate", database="backup_remote", ...)`, migration `0018` ran against **`default` (local `db.sqlite3`)** instead of `backup_remote`.
- On local `db.sqlite3`, shelf `id=5` (`AAA STATIONERY`) already had `is_default=1`, while the earliest live shelf was `id=2` (`ALFA TAPES`, `is_default=0`).
- Setting `id=2` to `is_default=1` on local SQLite collided with `id=5`, throwing SQLite's exact error: `UNIQUE constraint failed: purchases_shelf.is_default` — even when `backup_remote` was PostgreSQL.
- Local `db.sqlite3` was not modified because SQLite rolled back the failed update.

### 3. Per-row saving in `run_remote_backup()` collided with `uniq_single_default_shelf`
- `Shelf` enforces at most one row with `is_default=True` via the partial unique constraint `uniq_single_default_shelf` (`condition=Q(is_default=True)`).
- The constraint is checked **immediately on every row write**, not at commit.
- `run_remote_backup()` in `backend/backups/services.py` saves rows one at a time in `pk` order (`qs.order_by("pk")`) without clearing the old remote default first.
- Whenever the remote DB had a different default shelf `A` and the incoming local default shelf `B` either had `B.pk < A.pk` (full backup) or was the only shelf in the payload (incremental backup), saving `B` with `is_default=True` hit the constraint.

### 4. `set_default_shelf()` didn't bump `updated_at` / `updated_by` on the old default shelf
- In `backend/purchases/services.py`, `Shelf.objects.filter(is_default=True).update(is_default=False)` uses `.update()`, which bypasses `save()` / `auto_now`.
- Because incremental backups filter by `updated_at > last_backup_at`, the old default shelf switching to `is_default=False` was silently skipped in incremental backups — only the new default shelf was picked up.

### 5. `run_remote_backup()` wrote rows one at a time and fired `activity_log` signals
- Local `backend/db.sqlite3` contains **53,277 rows** across **74 non-empty models** (top ones: `13,279` `activity_log.activityevent`, `4,958` `purchases.shelfstockmovement`, `4,562` `billing.fifoledger`, `4,134` `billing.invoiceitem`, `4,095` `credit_score.creditscorehistory`, `4,086` `billing.invoiceitemshelfallocation`).
- Calling `obj.save(using="backup_remote")` per row issues 1–2 separate network queries per row (**53,000–106,000+ round trips**, roughly **1.5–3 hours** at ~100 ms per query to a remote Supabase/Postgres DB).
- Worse, `obj.save()` also triggered `activity_log`'s `post_save` signal (`_on_post_save` in `backend/activity_log/tracking.py`), writing fake `"Created ..."` / `"Updated ..."` rows into the local `db.sqlite3` for every tracked row saved to remote.

---

## Changes Made

### 1. `frontend/src/services/backupsApi.js`
- Passed `{ timeout: 0 }` to both `fullRemote` and `incrementalRemote`:
  ```js
  fullRemote: () => api.post('/backups/full/remote/', {}, { timeout: 0 }),
  incrementalRemote: () => api.post('/backups/incremental/remote/', {}, { timeout: 0 }),
  ```
- **Why:** Disables Axios's 30s timeout for remote backups so the frontend waits until the backend responds or returns an error (matching local backups). `incrementalRemote` was included because it automatically upgrades to a full backup on schema change or first run.
- **Note:** The 401 refresh retry in `frontend/src/utils/api.js` keeps `originalRequest.timeout`, so retries also wait without timing out.

### 2. `backend/purchases/migrations/0018_shelf_is_default.py`
- Updated `mark_earliest_shelf_default()` to target `db_alias = schema_editor.connection.alias` and skip if a default shelf already exists on that DB:
  ```python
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
  ```
- **Why:** Ensures migrating `backup_remote` reads and updates `backup_remote` only, never `default` (local `db.sqlite3`).

### 3. `backend/backups/services.py`
- Updated `run_remote_backup()` to mirror `restore_full_backup_without_log.py` by reusing its helpers directly (without modifying `restore_full_backup_without_log.py`):
  - `_YamlLoader` (fast C YAML loader) + `PythonDeserializer` instead of pure-Python `serializers.deserialize("yaml", chunk)`.
  - `_write_run(model, run, "backup_remote")` to batch upserts (500 rows per `INSERT ... ON CONFLICT DO UPDATE` statement instead of 1–2 queries per row).
  - `activity_log_signals_disconnected()` around the write loop so remote backup writes never spam fake `activity_log` events into local `db.sqlite3` (and signals are always reconnected in `finally`).
  - `remote_conn.constraint_checks_disabled()` during the write/prune loop, followed by `remote_conn.check_constraints(...)` and `sequence_reset_sql(...)` at the end.
- Inside the same `transaction.atomic(using="backup_remote")` block, clears any other remote `Shelf` holding `is_default=True` right before upserting a `purchases.shelf` batch containing `is_default=True`:
  ```python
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
  ```
- **Why:**
  - Cuts remote writes from **53,000–106,000+ single-row round trips** down to **~107–140 batched queries**.
  - Stops fake `activity_log` rows from being written into local `db.sqlite3` during remote backups.
  - Prevents `uniq_single_default_shelf` violations on both full and incremental remote backups regardless of `pk` order or stale remote state. Uses `_base_queryset` (`all_objects`) so soft-deleted rows holding `is_default=True` are also cleared, and rolls back automatically if the transaction fails.

### 4. `backend/purchases/services.py`
- Updated `set_default_shelf()` to also set `updated_by` and `updated_at` when unsetting the previous default shelf:
  ```python
  Shelf.objects.filter(is_default=True).update(
      is_default=False, updated_by=user, updated_at=timezone.now(),
  )
  ```
- **Why:** Ensures the previous default shelf's audit timestamp updates (matching line 683 on the new default shelf) so incremental backups pick up both shelves when the default changes.

### 5. `backend/backups/tests.py`
- Added `DefaultShelfRemoteBackupTests`:
  - `test_set_default_shelf_bumps_updated_at_and_updated_by_on_old_default`
  - `test_remote_backup_clears_existing_default_before_writing_shelf_batch`
- **Why:** Regression tests covering both the `updated_at` / `updated_by` update and the clear-before-upsert ordering in `run_remote_backup()`.

---

## Verification Performed

1. **Frontend lint & Axios behavior check**
   - `npx oxlint src/services/backupsApi.js` → `Found 0 warnings and 0 errors.`
   - Verified with `node` on installed `axios` (`1.18.1`) that `mergeConfig(client.defaults, { timeout: 0 }).timeout` resolves to `0` (overrides `30000`).
2. **Django system check**
   - `python manage.py check` → `System check identified no issues (0 silenced).`
3. **Unit tests**
   - `python manage.py test backups --verbosity=2` (with `BACKUP_DATABASE` unset) → **22/22 passed** (`OK` in 164.472s).
4. **Isolated two-SQLite-DB end-to-end verification**
   - Used temporary isolated SQLite files for both `default` and `backup_remote` (neither `backend/db.sqlite3` nor the real `BACKUP_DATABASE` was touched).
   - Verified all 6 scenarios through `FullRemoteBackupView` and `IncrementalRemoteBackupView`:
     1. `backup_remote` rolled back to `purchases.0017` while `default` already had a non-earliest default shelf (`id=2`) → migrated `0018_shelf_is_default` cleanly (`schema_migrated=True`) without touching `default`.
     2. Incremental backup switching default `B → A` (`A.pk < B.pk`).
     3. Full backup `A → B` with stale remote holding `A`.
     4. Full backup `B → A` (`A.pk < B.pk`).
     5. Incremental backup with stale remote holding `B` and only `A` (`is_default=True`) in the payload.
     6. Batched upsert + `activity_log` suppression + signal reconnection: 10 `ExpenseCategory` rows written in **1 batched `INSERT`** query, **0** fake category activity events (only the 1 legitimate `backuphistory` event created after signals reconnected), and all `TRACKED_MODELS` `post_save` listeners verified reconnected.
   - Result: `ALL 6 END-TO-END ISOLATED TWO-SQLITE-DB CHECKS PASSED!`
5. **Local DB safety check**
   - Confirmed `backend/db.sqlite3` was untouched (`LastWriteTime: 12/27/2026 4:22:41 PM`; `id=5` still `is_default=1`, `id=2` still `is_default=0`).

---

## Do You Need to Re-run Migrations?

- **Local DB (`db.sqlite3`):** **No.** `0018_shelf_is_default` is already applied and there is no schema change or new migration file.
- **Production DB:** **No**, if `purchases.0018_shelf_is_default` is already recorded in `django_migrations`, Django will skip it. If a DB has not applied `0018` yet, `migrate` will safely run the fixed version.
- **Remote backup DB (`backup_remote`):** **No manual command needed.** Triggering the remote backup automatically runs any missing migrations on `backup_remote` via `_ensure_remote_schema_synced()`.
