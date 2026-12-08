# SWIMS

**Smart Water Infrastructure Management System** is a Python desktop application for monitoring community water infrastructure. Utility operators can manage water tanks, communities, sensors, valves, transactions, equipment, alerts, and maintenance records from a PyQt6 interface.

SWIMS is a final-year object-oriented programming project. It uses PostgreSQL for persistent data and includes an in-memory demo mode for exploring the interface without a database.

## Features

- Dashboard with community, tank, water-level, and alert summaries
- Community and tank management with add, edit, delete, search, and filtering
- Sensor, transaction, equipment, valve, maintenance, and technician record management
- Alert messages with severity, acknowledgement, and resolution actions
- Incident triage groups duplicate active tank-level records while retaining all historical records
- PDF and Excel reports for usage, tank status, alerts, and maintenance
- Light and dark appearance options
- PostgreSQL persistence and sample-data demo mode
- Live ESP32 telemetry over USB serial (115200 baud by default)

## Requirements

- Python 3.10 or newer
- PostgreSQL for persistent storage; optional for demo mode
- Windows, macOS, or Linux with a graphical desktop environment

## Quick start

From the project directory, install the Python dependencies and start SWIMS:

```bash
python -m pip install -r requirements.txt
python main.py
```

On Windows, the Python launcher also works:

```powershell
py -m pip install -r requirements.txt
py main.py
```

If no database settings are found, the app starts with **DEMO DATA**. Changes in demo mode are kept in memory and are lost when the application closes.

For deployments, set `SWIMS_MODE=production` so SWIMS refuses to start if PostgreSQL settings are missing. Set `SWIMS_MODE=demo` to explicitly use the in-memory sample repository. If `SWIMS_MODE` is blank or unset, the existing behavior remains: configured PostgreSQL is used, otherwise SWIMS starts in demo mode.

## PostgreSQL configuration

1. Create a PostgreSQL database, such as `swims`.
2. Copy `.env.example` to `.env` in the project directory.
3. Set `DB_HOST`, `DB_PORT`, `DB_NAME`, `DB_USER`, and `DB_PASSWORD` in `.env`.
4. Start the app with `python main.py` or `py main.py`.

SWIMS reads `.env` automatically. Environment variables already set in the shell take precedence. Alternatively, configure `SWIMS_DATABASE_URL` with a PostgreSQL connection URL.

`SWIMS_DB_CONNECT_TIMEOUT` limits how long startup waits for PostgreSQL to accept a connection (default: 5 seconds).

`.env` is excluded from Git. Do not commit database passwords, connection URLs containing passwords, or production credentials.

SWIMS connects to the existing tables `communities`, `water_tanks`, `sensors`, `sensor_readings`, `valves`, `water_transactions`, `equipment`, `maintenance`, `technicians`, and `alerts`. At startup it checks that the expected schema is present. SWIMS does not create or modify database tables or columns; any schema migration must be reviewed and applied separately. The verified table columns and relationships are documented in [the database schema map](docs/database-schema.md).

ESP32 persistence and alert history use the manually reviewed migrations for the deployed schema. Migration 002 adds the retry idempotency key and acknowledgement fields. Migration 003 links telemetry alerts to their original and most recent `sensor_telemetry` records and adds resolution timestamps. Review the live schema and take a backup before applying migrations. Each valid serial message is written to `sensor_telemetry`; numeric `cm` and `%` readings are sampled according to `SWIMS_TELEMETRY_STORAGE_INTERVAL_SECONDS` (default `5`), with status changes saved immediately. See [the telemetry migration notes](docs/telemetry-migration.md) before applying migration 001, whose historical `device_code` layout does not match every deployment.

## ESP32 serial connection

Install dependencies with `py -m pip install -r requirements.txt`, then set `SWIMS_SERIAL_PORT` and `SWIMS_SERIAL_BAUD` in `.env` if the device does not use `COM6` and `115200`. `SWIMS_DEVICE_STALE_SECONDS` configures the stale threshold (default: 60 seconds). `SWIMS_LOW_WATER_RECOVERY_PERCENT` keeps an active low-water warning in place until the reading recovers above the configured percentage (default: 40%). Register the device code in **Sensors** and link it to the tank it measures. The device sends newline-delimited JSON telemetry. The status indicator distinguishes an open listener, recent device messages, successful database saves, stale readings, and serial errors. Telemetry retry requires migration 002; stale alerts require the sensor relationship in the deployed telemetry schema.

Windows grants a serial port to one program at a time. Close Arduino Serial Monitor and any other serial terminal before starting SWIMS. SWIMS keeps the port open while its background reader is active, so close SWIMS before running a standalone `py -c "import serial; ..."` diagnostic. If opening the port returns **Access is denied**, another program still has it open; close that program and reconnect. The port can be listed while it is in use, so seeing `COM6` in `list_ports` does not mean it is available to open.

## Sign-in

For the assignment demonstration, sign in using one of these usernames. The password is the username followed by `123`:

| Username | Password |
| --- | --- |
| Donald | `Donald123` |
| Michael | `Michael123` |
| Aziz | `Aziz123` |
| Joshua | `Joshua123` |
| Mohamed | `Mohamed123` |
| Alex | `Alex123` |

Usernames are case-insensitive. These credentials are hard-coded for demonstration and are **not suitable for production**. Anyone with access to the public source can see them. Do not use this sign-in flow to protect a deployed service or sensitive database.

## Reports

The Reports screen exports water usage, tank status, alerts, and maintenance records in PDF and Excel formats. Install the project dependencies from `requirements.txt` to enable both export formats.

## Project structure

```text
main.py          Domain classes, repository implementations, PyQt6 screens, and app entry point
requirements.txt Python dependencies
.env.example     Example PostgreSQL settings (without credentials)
README.md        Setup, operation, and contribution notes
LICENSE          MIT license for this project
```

## Object-oriented programming brief

- `WaterAsset` is an abstract base class. `WaterTank`, `Sensor`, and `Equipment` specialize it and override `summary()`.
- `WaterTank` controls access to capacity, level, and status through properties.
- `Community` and `Alert` are data classes used by the interface and repositories.
- `AssetRepository` defines the persistence interface. `DemoRepository` provides sample data and `PostgresRepository` stores records in PostgreSQL.
- Lists of domain objects support the community, tank, and alert views; forms and tables provide record management.
- The interface uses native PyQt6 widgets and the application logic is written in Python.

## Current scope

SWIMS currently receives ESP32 telemetry over USB serial and stores readings when PostgreSQL is configured. The dashboard usage graph groups recorded `USAGE` transactions for today (PostgreSQL uses its `CURRENT_DATE`) and shows an empty state when there are no records. No Wi-Fi transport or ESP32 firmware is included in this repository. A Wi-Fi transport must wait until the device protocol and firmware are available for compatibility review. Production use would need secure user authentication, authorization, and audit logging.

## Contributing

Friends and collaborators can work on a branch and open a pull request for review:

1. Create a feature branch from the latest `main` branch.
2. Make a focused change and describe how you verified it.
3. Open a pull request and discuss it with the project owner before merging.

To grant repository access, the owner can add collaborators from the repository's **Settings > Collaborators** page on GitHub after publishing the project. Never include `.env` or private database information in a pull request.

## License

This project's source code is released under the MIT License. See [LICENSE](LICENSE). Third-party packages retain their own licenses.
