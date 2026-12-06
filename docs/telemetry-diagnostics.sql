-- Read-only checks for the configured SWIMS PostgreSQL database.
-- Run these in pgAdmin Query Tool after selecting the same database as SWIMS.

-- 1. Actual telemetry and sensor relationship column types/nullability.
SELECT table_name, column_name, data_type, udt_name, is_nullable, column_default
FROM information_schema.columns
WHERE table_schema='public'
  AND table_name IN ('sensor_telemetry','sensors','water_tanks','sensor_readings','alerts')
ORDER BY table_name, ordinal_position;

-- 2. Keys and constraints for the tables involved in device ingestion.
SELECT tc.table_name, tc.constraint_name, tc.constraint_type,
       kcu.column_name, ccu.table_name AS referenced_table,
       ccu.column_name AS referenced_column
FROM information_schema.table_constraints tc
LEFT JOIN information_schema.key_column_usage kcu
  USING (constraint_catalog, constraint_schema, constraint_name)
LEFT JOIN information_schema.constraint_column_usage ccu
  USING (constraint_catalog, constraint_schema, constraint_name)
WHERE tc.table_schema='public'
  AND tc.table_name IN ('sensor_telemetry','sensors','water_tanks','alerts')
ORDER BY tc.table_name, tc.constraint_type, tc.constraint_name;

-- 3. Confirm whether the physical ESP32 code is registered and tank-linked.
SELECT s.sensor_id, s.sensor_code, s.sensor_type, s.status AS sensor_status,
       w.tank_id, w.tank_code, w.status AS tank_status, c.community_name
FROM public.sensors s
LEFT JOIN public.water_tanks w USING (tank_id)
LEFT JOIN public.communities c USING (community_id)
WHERE s.sensor_code='GUMA-DEVICE-001';

-- 4. Counts only; this does not alter records.
SELECT 'sensor_telemetry' AS table_name, COUNT(*) AS row_count FROM public.sensor_telemetry
UNION ALL
SELECT 'sensor_readings', COUNT(*) FROM public.sensor_readings
UNION ALL
SELECT 'alerts', COUNT(*) FROM public.alerts;

-- 5. Existing telemetry status and alert type inventory.
SELECT device_status, COUNT(*) FROM public.sensor_telemetry GROUP BY device_status ORDER BY device_status;
SELECT alert_type, resolved, COUNT(*) FROM public.alerts GROUP BY alert_type, resolved ORDER BY alert_type, resolved;

-- 6. Check whether old text identifiers matched a registered sensor during migration.
-- This query assumes migration 001 has been applied.
SELECT id, device_code, sensor_id, received_at
FROM public.sensor_telemetry
WHERE sensor_id IS NULL
ORDER BY received_at, id;
