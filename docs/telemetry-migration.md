# Telemetry migration 001

The deployed database was reported to have migration 001 applied, with `sensor_telemetry.sensor_id` as an integer foreign key and `sensor_telemetry.device_id` as the physical ESP32 code. The application now targets those column names. The checked-in `migrations/001_sensor_telemetry_relationship.sql` describes an earlier `device_code` layout and does not match the deployed schema described here. **Do not execute migration 001 again.** Use [the read-only diagnostic queries](telemetry-diagnostics.sql) to verify the live database before diagnosing discrepancies.

Migration 002 adds retry idempotency and acknowledgement fields. Migration 003 adds nullable `alerts.trigger_telemetry_id`, `alerts.latest_telemetry_id`, and `alerts.resolved_at`, with foreign keys and indexes. The trigger reference preserves the telemetry row that first opened an incident; the latest reference advances as the same incident is observed again or clears. Existing alert rows are retained. Historical alerts are not backfilled because their original triggering telemetry cannot be determined reliably.

## Database safety and rollback reference

Migration 003 was applied to the configured `swims.public` schema after checking its tables and row counts. The migration adds nullable fields and does not rewrite historical alerts. For any future schema work:

1. Take a database backup and verify that it can be restored.
2. Inspect table/column types, keys, indexes, nullability, and counts in `sensor_telemetry`, `sensor_readings`, `alerts`, `sensors`, and `water_tanks`.
3. Confirm `sensors.sensor_id` is a supported PostgreSQL key type and that `alerts` exists.
4. Back up first, review the exact migration against the live schema, and verify row counts and constraints after applying it.

For a logical backup, use `pg_dump --format=custom --file=swims-before-telemetry.dump --dbname=swims`. Restore to a separate database first with `pg_restore --dbname=swims_restore swims-before-telemetry.dump` and verify the restored data before any production change.

## Rollback

For migration 001 specifically, rollback guidance in the prior version of this document applies only to databases that actually have its `device_code` layout. It is not a rollback procedure for the reported `device_id` deployment. Use a verified backup and a deployment-specific rollback plan; do not rename or drop columns based on assumptions.

## Application behavior and limits

PostgreSQL telemetry ingestion expects `sensor_telemetry(sensor_id, device_id, ...)`. Alert history shows human-readable summaries and a details dialog with separate trigger and latest telemetry snapshots when available. Older alerts without linked telemetry display that the snapshot is unavailable. The device status tooltip and **Telemetry details** button show the last categorized error. SWIMS logs telemetry diagnostics to `%LOCALAPPDATA%\SWIMS\logs\telemetry.log` (or the normal application stream if that folder is not writable); credentials are scrubbed from logged exception messages.

Database calls remain synchronous on the GUI thread. PostgreSQL persistence was verified with an isolated integration database; physical ESP32 serial behavior was not verified as part of this alert presentation change.
