# Telemetry migration 001

`migrations/001_sensor_telemetry_relationship.sql` is a manual PostgreSQL migration. SWIMS startup does not apply it. The migration retains all telemetry rows, renames the legacy text `sensor_telemetry.sensor_id` to `device_code`, adds an internal sensor foreign key with the deployed `sensors.sensor_id` type, and backfills the key through `sensors.sensor_code`. Unmatched rows remain present with a null internal sensor key; inspect them with the query at the end of the migration.

The migration also adds optional `alerts.sensor_id` and separate acknowledgement fields. `resolved` continues to mean that the incident condition cleared or an operator manually resolved it; the new acknowledgement columns are available to distinguish operator acknowledgement. Existing alerts are retained.

## Before running

The configured database could not be reached from the implementation environment, so the migration has not been run and the live schema, constraints, indexes, and row counts were not independently verified. Before applying it to a deployment:

1. Take a database backup and verify that it can be restored.
2. Inspect table/column types, keys, indexes, nullability, and counts in `sensor_telemetry`, `sensor_readings`, `alerts`, `sensors`, and `water_tanks`.
3. Confirm `sensors.sensor_id` is a supported PostgreSQL key type and that `alerts` exists.
4. Run the migration in a maintenance window, then inspect rows where `sensor_id IS NULL` and verify historical row counts and constraints.

For a logical backup, use `pg_dump --format=custom --file=swims-before-telemetry.dump --dbname=swims`. Restore to a separate database first with `pg_restore --dbname=swims_restore swims-before-telemetry.dump` and verify the restored data before any production change.

## Rollback

The migration does not delete telemetry rows. To roll back safely, restore the pre-migration backup. If restore is unavailable, retain the migration's new internal `sensor_id` values by renaming that column to `internal_sensor_id`, then rename `device_code` back to `sensor_id` (cast to the original text type only after checking its deployed type). Keep the added alert acknowledgement columns and sensor relationship unless they are independently backed up; dropping them would discard data recorded after the migration. Re-test the legacy application against a restored copy before using it in production.

## Application behavior and limits

PostgreSQL telemetry ingestion expects the migrated `sensor_telemetry(sensor_id, device_code, ...)` layout. Until the migration is applied, telemetry persistence will fail visibly and will not claim a successful save. The device status tooltip and **Telemetry details** button show the last categorized error. SWIMS logs telemetry diagnostics to `%LOCALAPPDATA%\SWIMS\logs\telemetry.log` (or the normal application stream if that folder is not writable); credentials are scrubbed from logged exception messages.

Database calls remain synchronous on the GUI thread. Hardware serial behavior and PostgreSQL commit behavior were not verifiable in this environment.
