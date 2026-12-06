# Telemetry migration 001

The deployed database was reported to have migration 001 applied, with `sensor_telemetry.sensor_id` as an integer foreign key and `sensor_telemetry.device_id` as the physical ESP32 code. The application now targets those column names. The checked-in `migrations/001_sensor_telemetry_relationship.sql` describes an earlier `device_code` layout and does not match the deployed schema described here. **Do not execute migration 001 again.** Use [the read-only diagnostic queries](telemetry-diagnostics.sql) to verify the live database before diagnosing discrepancies.

The migration also adds optional `alerts.sensor_id` and separate acknowledgement fields. `resolved` continues to mean that the incident condition cleared or an operator manually resolved it; the new acknowledgement columns are available to distinguish operator acknowledgement. Existing alerts are retained.

## Database safety and rollback reference

The configured database could not be reached from the implementation environment, so the live schema, constraints, indexes, registration, and row counts were not independently verified. No database changes were made. For any future, separately reviewed schema work:

1. Take a database backup and verify that it can be restored.
2. Inspect table/column types, keys, indexes, nullability, and counts in `sensor_telemetry`, `sensor_readings`, `alerts`, `sensors`, and `water_tanks`.
3. Confirm `sensors.sensor_id` is a supported PostgreSQL key type and that `alerts` exists.
4. Back up first, review the exact migration against the live schema, and verify row counts and constraints after applying it.

For a logical backup, use `pg_dump --format=custom --file=swims-before-telemetry.dump --dbname=swims`. Restore to a separate database first with `pg_restore --dbname=swims_restore swims-before-telemetry.dump` and verify the restored data before any production change.

## Rollback

For migration 001 specifically, rollback guidance in the prior version of this document applies only to databases that actually have its `device_code` layout. It is not a rollback procedure for the reported `device_id` deployment. Use a verified backup and a deployment-specific rollback plan; do not rename or drop columns based on assumptions.

## Application behavior and limits

PostgreSQL telemetry ingestion expects `sensor_telemetry(sensor_id, device_id, ...)`. The device status tooltip and **Telemetry details** button show the last categorized error. SWIMS logs telemetry diagnostics to `%LOCALAPPDATA%\SWIMS\logs\telemetry.log` (or the normal application stream if that folder is not writable); credentials are scrubbed from logged exception messages.

Database calls remain synchronous on the GUI thread. Hardware serial behavior and PostgreSQL commit behavior were not verifiable in this environment.
