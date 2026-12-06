-- SWIMS migration 002: make telemetry retries idempotent and ensure that
-- acknowledgement columns exist. This migration preserves all existing rows.
-- Review the target database and take a backup before applying manually.
BEGIN;

DO $$
BEGIN
    IF to_regclass('public.sensor_telemetry') IS NULL THEN
        RAISE EXCEPTION 'Expected public.sensor_telemetry; no changes retained';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
         WHERE table_schema='public' AND table_name='sensor_telemetry' AND column_name='device_id'
    ) THEN
        RAISE EXCEPTION 'Expected sensor_telemetry.device_id; inspect the live schema before applying';
    END IF;
END $$;

ALTER TABLE public.sensor_telemetry ADD COLUMN IF NOT EXISTS ingest_id UUID NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_sensor_telemetry_ingest_id
    ON public.sensor_telemetry (ingest_id) WHERE ingest_id IS NOT NULL;

ALTER TABLE public.alerts ADD COLUMN IF NOT EXISTS acknowledged BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE public.alerts ADD COLUMN IF NOT EXISTS acknowledged_at TIMESTAMPTZ NULL;
ALTER TABLE public.alerts ADD COLUMN IF NOT EXISTS acknowledged_by VARCHAR(100) NULL;

COMMIT;

-- Rollback reference (only after stopping SWIMS and confirming no code still
-- depends on ingest_id): DROP INDEX public.idx_sensor_telemetry_ingest_id;
-- ALTER TABLE public.sensor_telemetry DROP COLUMN ingest_id;
-- Acknowledgement fields can be retained safely; dropping them would erase
-- operator acknowledgement history.
