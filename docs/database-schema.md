# Verified PostgreSQL schema

This map was read from the configured `swims` database using read-only catalog queries. SWIMS does not create, alter, or migrate these tables.

Types use PostgreSQL names. `NOT NULL` columns are required; columns marked `NULL` are nullable.

| Table | Verified columns | Keys and relationships |
| --- | --- | --- |
| `communities` | `community_id integer NOT NULL`; `community_name varchar NOT NULL`; `household_count integer NOT NULL`; `location varchar NOT NULL` | Primary key: `community_id` |
| `water_tanks` | `tank_id integer NOT NULL`; `community_id integer NOT NULL`; `tank_code varchar NOT NULL`; `capacity_litres numeric NOT NULL`; `current_level numeric NOT NULL`; `installation_date date NULL`; `status varchar NOT NULL` | Primary key: `tank_id`; unique: `tank_code`; `community_id` → `communities.community_id` |
| `sensors` | `sensor_id integer NOT NULL`; `tank_id integer NOT NULL`; `sensor_code varchar NOT NULL`; `sensor_type varchar NOT NULL`; `installation_date date NULL`; `status varchar NULL` | Primary key: `sensor_id`; unique: `sensor_code`; `tank_id` → `water_tanks.tank_id` |
| `sensor_readings` | `reading_id integer NOT NULL`; `sensor_id integer NOT NULL`; `reading_value numeric NOT NULL`; `reading_unit varchar NOT NULL`; `reading_time timestamp without time zone NOT NULL`; `status varchar NULL` | Primary key: `reading_id`; `sensor_id` → `sensors.sensor_id` |
| `sensor_telemetry` | `id bigint NOT NULL`; `sensor_id integer NOT NULL`; `device_id varchar NULL`; `received_at timestamptz NOT NULL`; `device_timestamp timestamptz NULL`; `distance_cm numeric NULL`; `level_percentage numeric NULL`; `device_status varchar NULL`; `valid_samples integer NULL`; `sequence_number bigint NULL`; `raw_payload jsonb NOT NULL`; `ingest_id uuid NULL` | Primary key: `id`; `sensor_id` → `sensors.sensor_id`; unique partial index on non-null `ingest_id` |
| `water_transactions` | `transaction_id integer NOT NULL`; `tank_id integer NOT NULL`; `transaction_type varchar NOT NULL`; `litres numeric NOT NULL`; `transaction_date timestamp without time zone NOT NULL`; `level_after numeric NULL` | Primary key: `transaction_id`; `tank_id` → `water_tanks.tank_id` |
| `alerts` | `alert_id integer NOT NULL`; `tank_id integer NOT NULL`; `alert_type varchar NOT NULL`; `alert_message text NOT NULL`; `alert_date timestamp without time zone NOT NULL`; `resolved boolean NULL DEFAULT false`; `acknowledged boolean NOT NULL`; `acknowledged_at timestamptz NULL`; `acknowledged_by varchar NULL`; `trigger_telemetry_id bigint NULL`; `latest_telemetry_id bigint NULL`; `resolved_at timestamptz NULL` | Primary key: `alert_id`; `tank_id` → `water_tanks.tank_id`; trigger/latest telemetry IDs → `sensor_telemetry.id` |
| `equipment` | `equipment_id integer NOT NULL`; `tank_id integer NOT NULL`; `equipment_name varchar NOT NULL`; `equipment_type varchar NOT NULL`; `installation_date date NULL`; `status varchar NULL` | Primary key: `equipment_id`; `tank_id` → `water_tanks.tank_id` |
| `valves` | `valve_id integer NOT NULL`; `tank_id integer NOT NULL`; `valve_code varchar NOT NULL`; `valve_status varchar NOT NULL`; `installation_date date NULL` | Primary key: `valve_id`; unique: `tank_id`, `valve_code`; `tank_id` → `water_tanks.tank_id` |
| `maintenance` | `maintenance_id integer NOT NULL`; `technician_id integer NOT NULL`; `equipment_id integer NOT NULL`; `maintenance_type varchar NOT NULL`; `maintenance_date date NOT NULL`; `notes text NULL`; `status varchar NOT NULL DEFAULT 'Scheduled'` | Primary key: `maintenance_id`; `technician_id` → `technicians.technician_id`; `equipment_id` → `equipment.equipment_id` |
| `technicians` | `technician_id integer NOT NULL`; `first_name varchar NOT NULL`; `last_name varchar NOT NULL`; `phone_number varchar NULL`; `email varchar NULL`; `specialisation varchar NULL` | Primary key: `technician_id` |

All primary keys use PostgreSQL sequences as their defaults. The catalog also showed unique indexes for tank codes, sensor codes, valve codes, and the one-valve-per-tank relationship.

## Operational notes

- The restored schema includes both `sensor_readings.status` and `maintenance.status`.
- The database has views named `vw_alert_details`, `vw_maintenance_history`, `vw_tank_alerts`, and `vw_tank_status`; application repository queries currently use the base tables above.
- This mapping documents the inspected database. If a deployment has a different schema, SWIMS reports missing required columns and does not attempt a migration.
