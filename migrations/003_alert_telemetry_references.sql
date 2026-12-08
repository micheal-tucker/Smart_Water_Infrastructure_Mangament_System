-- SWIMS migration 003: associate telemetry-driven alerts with their first and
-- most recent telemetry records. Existing alert rows remain unchanged because
-- their historical trigger payload cannot be reliably inferred.
BEGIN;

DO $$
BEGIN
    IF to_regclass('public.alerts') IS NULL OR to_regclass('public.sensor_telemetry') IS NULL THEN
        RAISE EXCEPTION 'Expected public.alerts and public.sensor_telemetry; no changes retained';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
         WHERE table_schema='public' AND table_name='sensor_telemetry' AND column_name='raw_payload'
    ) THEN
        RAISE EXCEPTION 'Expected sensor_telemetry.raw_payload; inspect the live schema before applying';
    END IF;
END $$;

ALTER TABLE public.alerts ADD COLUMN IF NOT EXISTS trigger_telemetry_id BIGINT NULL;
ALTER TABLE public.alerts ADD COLUMN IF NOT EXISTS latest_telemetry_id BIGINT NULL;
ALTER TABLE public.alerts ADD COLUMN IF NOT EXISTS resolved_at TIMESTAMPTZ NULL;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname='alerts_trigger_telemetry_fk'
                   AND conrelid='public.alerts'::regclass) THEN
        ALTER TABLE public.alerts ADD CONSTRAINT alerts_trigger_telemetry_fk
            FOREIGN KEY (trigger_telemetry_id) REFERENCES public.sensor_telemetry(id);
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname='alerts_latest_telemetry_fk'
                   AND conrelid='public.alerts'::regclass) THEN
        ALTER TABLE public.alerts ADD CONSTRAINT alerts_latest_telemetry_fk
            FOREIGN KEY (latest_telemetry_id) REFERENCES public.sensor_telemetry(id);
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS idx_alerts_trigger_telemetry
    ON public.alerts (trigger_telemetry_id) WHERE trigger_telemetry_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_alerts_latest_telemetry
    ON public.alerts (latest_telemetry_id) WHERE latest_telemetry_id IS NOT NULL;

COMMIT;

-- Rollback reference: after confirming no application version uses these
-- columns, remove the two indexes, foreign-key constraints, and added columns.
-- Historical alert rows are not modified by this migration.
