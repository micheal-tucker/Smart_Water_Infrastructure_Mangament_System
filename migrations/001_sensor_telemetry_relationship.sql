-- SWIMS migration 001: relate telemetry to the registered sensor while
-- retaining the physical ESP32 code and every pre-existing telemetry row.
-- Take a database backup first. Run manually in a transaction; application
-- startup never applies migrations.
BEGIN;

CREATE TABLE IF NOT EXISTS public.sensor_telemetry (
    id BIGSERIAL PRIMARY KEY,
    device_code VARCHAR(100) NOT NULL,
    received_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    device_timestamp TIMESTAMPTZ NULL,
    distance_cm NUMERIC(8, 2) NULL,
    level_percentage NUMERIC(5, 2) NULL CHECK (level_percentage >= 0 AND level_percentage <= 100),
    device_status VARCHAR(50) NULL,
    valid_samples INTEGER NULL CHECK (valid_samples >= 0 AND valid_samples <= 7),
    sequence_number BIGINT NULL,
    raw_payload JSONB NOT NULL
);

DO $$
DECLARE
    sensor_key_type TEXT;
BEGIN
    SELECT format_type(a.atttypid, a.atttypmod)
      INTO sensor_key_type
      FROM pg_attribute a
      JOIN pg_class c ON c.oid = a.attrelid
      JOIN pg_namespace n ON n.oid = c.relnamespace
     WHERE n.nspname = 'public' AND c.relname = 'sensors'
       AND a.attname = 'sensor_id' AND NOT a.attisdropped;
    IF sensor_key_type IS NULL THEN
        RAISE EXCEPTION 'Expected public.sensors.sensor_id; no schema changes retained';
    END IF;

    IF EXISTS (SELECT 1 FROM information_schema.columns
                WHERE table_schema='public' AND table_name='sensor_telemetry' AND column_name='sensor_id'
                  AND data_type='character varying') THEN
        ALTER TABLE public.sensor_telemetry RENAME COLUMN sensor_id TO device_code;
    END IF;

    -- Match the internal FK type to the deployed primary key type.
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                    WHERE table_schema='public' AND table_name='sensor_telemetry' AND column_name='sensor_id') THEN
        EXECUTE format('ALTER TABLE public.sensor_telemetry ADD COLUMN sensor_id %s NULL', sensor_key_type);
    ELSIF (SELECT format_type(a.atttypid,a.atttypmod)
             FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid
             JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname='public' AND c.relname='sensor_telemetry'
              AND a.attname='sensor_id' AND NOT a.attisdropped) <> sensor_key_type THEN
        RAISE EXCEPTION 'sensor_telemetry.sensor_id type differs from sensors.sensor_id; inspect and migrate manually';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                    WHERE table_schema='public' AND table_name='sensor_telemetry' AND column_name='device_code') THEN
        ALTER TABLE public.sensor_telemetry ADD COLUMN device_code VARCHAR(100) NULL;
    END IF;

    UPDATE public.sensor_telemetry t
       SET sensor_id=s.sensor_id
      FROM public.sensors s
     WHERE t.sensor_id IS NULL AND t.device_code=s.sensor_code;

    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname='sensor_telemetry_sensor_fk') THEN
        EXECUTE 'ALTER TABLE public.sensor_telemetry ADD CONSTRAINT sensor_telemetry_sensor_fk FOREIGN KEY (sensor_id) REFERENCES public.sensors(sensor_id)';
    END IF;

    IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                    WHERE table_schema='public' AND table_name='alerts' AND column_name='sensor_id') THEN
        EXECUTE format('ALTER TABLE public.alerts ADD COLUMN sensor_id %s NULL', sensor_key_type);
    END IF;
    ALTER TABLE public.alerts ADD COLUMN IF NOT EXISTS acknowledged BOOLEAN NOT NULL DEFAULT FALSE;
    ALTER TABLE public.alerts ADD COLUMN IF NOT EXISTS acknowledged_at TIMESTAMPTZ NULL;
    ALTER TABLE public.alerts ADD COLUMN IF NOT EXISTS acknowledged_by VARCHAR(100) NULL;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname='alerts_sensor_fk') THEN
        ALTER TABLE public.alerts ADD CONSTRAINT alerts_sensor_fk FOREIGN KEY (sensor_id) REFERENCES public.sensors(sensor_id);
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS idx_sensor_telemetry_internal_received
    ON public.sensor_telemetry (sensor_id, received_at DESC);
CREATE INDEX IF NOT EXISTS idx_sensor_telemetry_device_received
    ON public.sensor_telemetry (device_code, received_at DESC);
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname='sensor_telemetry_valid_samples_range') THEN
        ALTER TABLE public.sensor_telemetry ADD CONSTRAINT sensor_telemetry_valid_samples_range
            CHECK (valid_samples IS NULL OR valid_samples BETWEEN 0 AND 7) NOT VALID;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname='sensor_telemetry_level_percentage_range') THEN
        ALTER TABLE public.sensor_telemetry ADD CONSTRAINT sensor_telemetry_level_percentage_range
            CHECK (level_percentage IS NULL OR level_percentage BETWEEN 0 AND 100) NOT VALID;
    END IF;
END $$;

COMMIT;

-- Rows whose former sensor_id value did not match sensors.sensor_code retain
-- their device_code and remain available for manual reconciliation with a
-- NULL sensor_id. Inspect with:
-- SELECT id, device_code FROM public.sensor_telemetry WHERE sensor_id IS NULL;
