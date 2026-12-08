"""SWIMS: Smart Water Infrastructure Management System.

Python + PyQt6 desktop application for community water operations.
Set SWIMS_DATABASE_URL to connect to PostgreSQL. Without it, the app opens
with clearly labelled sample data so the interface can be explored offline.
"""

from __future__ import annotations

import os
import sys
import math
import json
import logging
from logging.handlers import RotatingFileHandler
import time
import re
import queue
import uuid
from collections import deque
from pathlib import Path
from xml.sax.saxutils import escape
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Optional

from PyQt6.QtCore import Qt, QSize, QRectF, QThread, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QFont, QPainter, QPen
from PyQt6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox,
    QFormLayout, QFrame, QGridLayout, QHBoxLayout, QLabel, QLineEdit,
    QMainWindow, QMessageBox, QPushButton, QFileDialog, QSizePolicy, QScrollArea,
    QProgressBar, QStackedWidget, QTableWidget, QTableWidgetItem, QPlainTextEdit, QVBoxLayout, QWidget,
    QHeaderView, QGraphicsDropShadowEffect,
)
from PyQt6.QtCore import QSettings


# ------------------------------ Domain model ------------------------------
def normalize_device_status(value: str) -> str:
    state = str(value or "").strip().upper()
    aliases = {"OK": "NORMAL", "NORMAL": "NORMAL", "FULL": "FULL", "LOW": "LOW", "LOW_WATER": "LOW",
               "WARNING": "LOW", "CRITICAL": "CRITICAL", "EMPTY": "CRITICAL",
               "ERROR": "SENSOR_ERROR", "FAULT": "SENSOR_ERROR",
               "SENSOR_ERROR": "SENSOR_ERROR"}
    if state not in aliases:
        raise ValueError(f"Unsupported ESP32 status: {state or '(empty)'}")
    return aliases[state]


def humanize_alert_type(value: object) -> str:
    """Make an alert identifier readable without altering device IDs or payloads."""
    raw=str(value or "").strip()
    if not raw: return "Unspecified Alert"
    key=re.sub(r"[^a-z0-9]", "", raw.casefold())
    known={
        "waterlevelcritical":"Critical Tank Level",
        "waterlevel low":"Low Tank Level",
        "waterlevellow":"Low Tank Level",
        "waterlevelfull":"Full Tank",
        "sensorerror":"Sensor Error",
        "devicestale":"Device Went Offline",
        "devicewentoffline":"Device Went Offline",
        "lowwater":"Low Water",
        "tanklevelbelow35":"Tank Level Below 35%",
        "sensortelemetrycritical":"Sensor Telemetry Critical",
    }
    if key in known: return known[key]
    text=re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", raw)
    text=re.sub(r"(?<=[A-Z])(?=[A-Z][a-z])", " ", text)
    text=re.sub(r"(?<=[A-Za-z])(?=\d)", " ", text)
    text=re.sub(r"[_-]+", " ", text)
    text=" ".join(text.split()).title()
    return text.replace("Esp32", "ESP32").replace("Json", "JSON").replace("Api", "API")


def humanize_alert_description(value: object) -> str:
    text=str(value or "").strip()
    if not text: return "No description available."
    if re.fullmatch(r"[A-Z0-9]+(?:-[A-Z0-9]+)*-\d+",text): return text
    if not re.search(r"\s",text) and re.fullmatch(r"[A-Za-z0-9_%_-]+",text):
        return humanize_alert_type(text)
    return text


def display_timestamp(value: object) -> str:
    if value is None: return "Unavailable"
    if isinstance(value,datetime):
        return value.astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
    return str(value).strip() or "Unavailable"


def alert_sort_key(alert: "Alert") -> tuple[float, int]:
    """Sort newest persisted event first, with IDs as a stable fallback."""
    raw=str(alert.time or "").strip()
    parsed=None
    try:
        parsed=datetime.fromisoformat(raw)
    except ValueError:
        for pattern in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
            try:
                parsed=datetime.strptime(raw,pattern)
                break
            except ValueError:
                pass
    if parsed is None:
        relative=re.fullmatch(r"(\d+)\s+(min|minute|hour|day)s?\s+ago",raw,re.IGNORECASE)
        if relative:
            amount=int(relative.group(1)); unit=relative.group(2).casefold()
            delta=timedelta(minutes=amount) if unit in {"min","minute"} else timedelta(hours=amount) if unit=="hour" else timedelta(days=amount)
            parsed=datetime.now()-delta
    try:
        timestamp=parsed.timestamp() if parsed is not None else float("-inf")
    except (OverflowError,OSError,ValueError):
        timestamp=float("-inf")
    return timestamp,int(alert.alert_id)


def tank_status_to_device_status(value: str) -> str:
    state = str(value or "").strip().upper()
    if state == "FULL": return "FULL"
    if state in {"CRITICAL", "EMPTY"}: return "CRITICAL"
    if state in {"WARNING", "LOW", "LOW_WATER"}: return "LOW"
    if state in {"FAULT", "SENSOR_ERROR", "OUT_OF_SERVICE"}: return "SENSOR_ERROR"
    return "NORMAL"


def apply_low_water_hysteresis(state: str, percentage: Optional[float], previous: str) -> str:
    """Keep a low-water incident active until the reading clears a small recovery band."""
    if state != "NORMAL" or previous != "LOW" or percentage is None:
        return state
    try:
        recovery=float(os.environ.get("SWIMS_LOW_WATER_RECOVERY_PERCENT","40"))
    except ValueError as exc:
        raise ValueError("SWIMS_LOW_WATER_RECOVERY_PERCENT must be a number from 35 to 100") from exc
    if not math.isfinite(recovery) or not 35 < recovery <= 100:
        raise ValueError("SWIMS_LOW_WATER_RECOVERY_PERCENT must be greater than 35 and no more than 100")
    return "LOW" if float(percentage) <= recovery else "NORMAL"


def classify_reported_level_status(state: str, percentage: Optional[float]) -> str:
    """Correct a contradictory NORMAL response below SWIMS's existing 35% low-water threshold."""
    normalized=normalize_device_status(state)
    if normalized == "NORMAL" and percentage is not None and float(percentage) < 35:
        return "LOW"
    return normalized


def classify_stored_level_status(state: Optional[str], percentage: Optional[float]) -> str:
    """Keep unavailable or legacy unknown database statuses distinct from classified readings."""
    try: return classify_reported_level_status(state or "",percentage)
    except ValueError: return "UNKNOWN"


def device_status_presentation(listener_state: str, device_id: str = "",
                               seconds_since_sample: Optional[int] = None,
                               freshness_seconds: int = 60, saved: bool = False,
                               save_error: str = "", listener_message: str = "") -> tuple[str, str, bool, bool]:
    """Return an honest label, tooltip, and visual state for telemetry status."""
    if listener_state in {"disconnected", "unavailable"}:
        label_text = "SERIAL DISCONNECTED" if listener_state == "disconnected" else "SERIAL UNAVAILABLE"
        return label_text, listener_message or "The serial listener is not receiving data.", False, True
    if seconds_since_sample is None:
        message = listener_message or "The serial port is open; no valid device telemetry has arrived yet."
        return "LISTENER READY · WAITING FOR TELEMETRY", message, False, False
    if seconds_since_sample > freshness_seconds:
        return "DEVICE STALE", f"{device_id}: last valid telemetry was {seconds_since_sample}s ago; threshold is {freshness_seconds}s.", False, False
    if save_error:
        return "TELEMETRY NOT SAVED", f"{device_id}: {save_error}", False, True
    if not saved:
        return "DEVICE TRANSMITTING · NOT YET SAVED", f"Valid telemetry from {device_id}; waiting for the next database save interval.", False, False
    return "DEVICE ACTIVE · DATA SAVED", f"Latest telemetry from {device_id} was written to PostgreSQL.", True, False


def active_alert_count(alerts: list[Alert]) -> int:
    return sum(not alert.resolved for alert in alerts)


def validate_tank_volume(capacity: object, level: object) -> tuple[float, float]:
    try:
        capacity_value, level_value = float(capacity), float(level)
    except (TypeError, ValueError) as exc:
        raise ValueError("Capacity and water level must be valid numbers.") from exc
    if not math.isfinite(capacity_value) or not math.isfinite(level_value):
        raise ValueError("Capacity and water level must be finite numbers.")
    if capacity_value <= 0 or not 0 <= level_value <= capacity_value:
        raise ValueError("Capacity must be positive and water level must be within capacity.")
    return capacity_value, level_value


def validate_litres(value: object) -> Decimal:
    try:
        litres=Decimal(str(value).strip())
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError("Transaction volume must be a valid number of litres.") from exc
    if not litres.is_finite() or litres < 0:
        raise ValueError("Transaction volume must be finite and non-negative.")
    return litres


def postgres_connect_timeout(value: Optional[str] = None) -> int:
    raw=os.environ.get("SWIMS_DB_CONNECT_TIMEOUT","5") if value is None else value
    try:
        timeout=int(raw)
    except (TypeError,ValueError) as exc:
        raise ValueError("SWIMS_DB_CONNECT_TIMEOUT must be a positive integer.") from exc
    if timeout<1:
        raise ValueError("SWIMS_DB_CONNECT_TIMEOUT must be a positive integer.")
    return timeout


def resolve_demo_mode(requested_mode: str, database_configured: bool) -> bool:
    mode=requested_mode.strip().casefold()
    if mode not in {"", "demo", "production"}:
        raise ValueError("SWIMS_MODE must be 'demo' or 'production'.")
    if mode=="production" and not database_configured:
        raise ValueError("SWIMS_MODE=production requires PostgreSQL connection settings.")
    return mode=="demo" or (not mode and not database_configured)


def parse_telemetry_line(raw: bytes | str) -> dict:
    """Extract and validate telemetry even when the board prefixes startup text."""
    text = raw.decode("utf-8-sig", errors="ignore") if isinstance(raw, bytes) else str(raw)
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < start:
        raise ValueError("No JSON object found")
    try:
        payload = json.loads(text[start:end + 1])
    except json.JSONDecodeError as exc:
        raise ValueError("Malformed telemetry JSON") from exc
    if not isinstance(payload, dict):
        raise ValueError("Telemetry must be a JSON object")
    device_id = str(payload.get("deviceId", "")).strip()
    if not device_id:
        raise ValueError("Telemetry is missing deviceId")
    state = normalize_device_status(payload.get("status"))
    result = {"deviceId": device_id, "status": state}
    for key, minimum, maximum in (("distanceCm", 0.0, None), ("levelPercentage", 0.0, 100.0)):
        value = payload.get(key)
        if value is None and state == "SENSOR_ERROR":
            result[key] = None
            continue
        if isinstance(value, bool):
            raise ValueError(f"{key} must be numeric")
        if not isinstance(value,(int,float)):
            raise ValueError(f"{key} must be numeric")
        number = float(value)
        if not math.isfinite(number) or number < minimum or (maximum is not None and number > maximum):
            raise ValueError(f"Invalid {key}")
        result[key] = number
    if state != "SENSOR_ERROR" and (result["distanceCm"] is None or result["levelPercentage"] is None):
        raise ValueError("Distance and level percentage are required")
    samples = payload.get("validSamples")
    if isinstance(samples, bool) or not isinstance(samples, int):
        raise ValueError("validSamples must be an integer")
    if not 0 <= samples <= 7:
        raise ValueError("validSamples must be between 0 and 7")
    if state != "SENSOR_ERROR" and samples < 3:
        raise ValueError("Measurement telemetry requires at least 3 valid samples")
    result["status"]=classify_reported_level_status(state,result["levelPercentage"])
    result["validSamples"] = samples
    # Keep the complete device response (including legacy FULL and optional fields)
    # intact for the structured audit record while exposing normalized state to SWIMS.
    result["_rawPayload"] = payload
    return result


def telemetry_error_diagnostic(exc: Exception) -> dict[str, str]:
    """Return a categorized, credential-scrubbed diagnostic for a failed save."""
    message=str(exc)
    message=re.sub(r"(?i)(password\s*=\s*)[^\s]+",r"\1[REDACTED]",message)
    message=re.sub(r"(?i)(postgres(?:ql)?://[^:/\s]+:)[^@/\s]+@",r"\1[REDACTED]@",message)
    sqlstate=str(getattr(exc,"pgcode","") or "")
    kind=type(exc).__name__
    lower=message.casefold()
    if isinstance(exc,ValueError) and "not registered" in lower:
        category="device_registration"
    elif sqlstate.startswith("42"):
        category="postgres_schema_mismatch"
    elif sqlstate=="23503":
        category="foreign_key_violation"
    elif sqlstate.startswith("23"):
        category="postgres_constraint_violation"
    elif sqlstate.startswith("22"):
        category="database_data_validation"
    elif sqlstate.startswith("08") or kind in {"OperationalError","InterfaceError","ConnectionError","TimeoutError"}:
        category="postgres_connection"
    elif sqlstate.startswith("40") or "commit" in lower or "transaction" in lower:
        category="transaction_failure"
    elif "json" in lower or kind in {"TypeError","UnicodeEncodeError"}:
        category="json_serialization"
    elif isinstance(exc,ValueError):
        category="telemetry_validation"
    elif sqlstate:
        category="postgres_error"
    else:
        category="persistence_error"
    actions={
        "device_registration":"Register this device code in Sensors and link it to its actual tank; do not enter a fabricated reading.",
        "postgres_schema_mismatch":"Run docs/telemetry-diagnostics.sql and compare sensor_telemetry with migrations/002_telemetry_idempotency_and_ack.sql. The application expects sensor_id as the internal key, device_id as the ESP32 code, and ingest_id for retry-safe writes.",
        "foreign_key_violation":"Check that the sensor and linked tank exist and that their database keys are valid.",
        "database_data_validation":"Check telemetry field types, ranges, and database constraints.",
        "json_serialization":"Check that the original telemetry payload contains valid JSON values.",
        "postgres_connection":"Check PostgreSQL availability and the application connection configuration.",
        "transaction_failure":"Check PostgreSQL transaction logs and retry after resolving the reported conflict.",
    }
    return {"category":category,"exception_type":kind,"sqlstate":sqlstate or "unavailable",
            "message":message,"suggested_action":actions.get(category,"Review the full diagnostic and PostgreSQL logs.")}


def configure_telemetry_logging() -> None:
    logger=logging.getLogger("swims.telemetry")
    logger.setLevel(logging.WARNING)
    if logger.handlers:
        return
    try:
        log_root=Path(os.environ.get("LOCALAPPDATA",str(Path.home()))) / "SWIMS" / "logs"
        log_root.mkdir(parents=True,exist_ok=True)
        handler=RotatingFileHandler(log_root/"telemetry.log",maxBytes=1_000_000,backupCount=3,encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        logger.addHandler(handler)
        logger.propagate=False
    except OSError:
        # Keep diagnostics available in the normal application stream if the
        # per-user log directory is not writable.
        logger.addHandler(logging.StreamHandler())


class SerialWorker(QThread):
    """Read newline-delimited ESP32 JSON without blocking the UI."""
    telemetry_received = pyqtSignal(dict)
    connection_changed = pyqtSignal(str, str)
    parser_diagnostic = pyqtSignal(str)

    def __init__(self, port: str = "COM6", baudrate: int = 115200):
        super().__init__()
        self.port, self.baudrate = port, baudrate
        self._stop_requested = False
        self._diagnostics_emitted = 0
        self.last_parser_diagnostic = ""

    def stop(self):
        self._stop_requested = True

    def run(self):
        try:
            import serial
        except ImportError as exc:
            self.connection_changed.emit("unavailable", f"PySerial unavailable: {exc}")
            return
        while not self._stop_requested:
            try:
                with serial.Serial(self.port, self.baudrate, timeout=1) as connection:
                    self.connection_changed.emit("waiting", f"Port {self.port} opened; waiting for valid telemetry")
                    while not self._stop_requested:
                        raw = connection.readline()
                        if not raw:
                            continue
                        try:
                            payload = parse_telemetry_line(raw)
                            self.connection_changed.emit("receiving", f"Valid telemetry received from {payload['deviceId']}")
                            self.telemetry_received.emit(payload)
                        except (ValueError, TypeError) as exc:
                            self.last_parser_diagnostic=str(exc)
                            if self._diagnostics_emitted < 5:
                                self.parser_diagnostic.emit(str(exc))
                                self._diagnostics_emitted += 1
                            continue  # Ignore ESP32 startup text and malformed lines.
            except Exception as exc:
                details = str(exc)
                winerror = getattr(exc, "winerror", None)
                if isinstance(exc, PermissionError) or winerror == 5 or "access is denied" in details.casefold():
                    details = (f"{self.port} is busy or access is denied. Close SWIMS, Arduino Serial Monitor, "
                               "or any other program using this port, then reconnect.")
                self.connection_changed.emit("disconnected", details)
                for _ in range(20):
                    if self._stop_requested: break
                    time.sleep(0.1)


class TelemetryPersistenceWorker(QThread):
    """Persist accepted serial packets using a connection owned by this thread."""
    result = pyqtSignal(dict, bool, float, object)
    connection_changed = pyqtSignal(bool, str)

    def __init__(self, database_config, max_pending=2000):
        super().__init__()
        self.database_config=dict(database_config) if isinstance(database_config,dict) else database_config
        self._pending=queue.Queue(maxsize=max_pending)
        self._stop_requested=False
        self._stop_deadline=None

    def submit(self,payload):
        try:
            queued=dict(payload)
            # Keep one identity across retries, including ambiguous commits.
            queued.setdefault("_ingestId",str(uuid.uuid4()))
            self._pending.put_nowait(queued)
            return True
        except queue.Full:
            return False

    def stop(self):
        self._stop_requested=True
        self._stop_deadline=time.monotonic()+10.0

    def _reject_pending(self,message):
        while True:
            try: payload=self._pending.get_nowait()
            except queue.Empty: return
            diagnostic=telemetry_error_diagnostic(RuntimeError(message))
            self.result.emit(payload,False,time.monotonic(),diagnostic)
            self._pending.task_done()

    def _wait_retry(self,seconds):
        retry_deadline=time.monotonic()+seconds
        if self._stop_requested and self._stop_deadline is not None:
            retry_deadline=min(retry_deadline,self._stop_deadline)
        while time.monotonic()<retry_deadline:
            self.msleep(min(100,max(1,int((retry_deadline-time.monotonic())*1000))))

    def run(self):
        repository=None; retry_seconds=0.5; payload=None
        while True:
            if self._stop_requested and self._stop_deadline is not None and time.monotonic()>=self._stop_deadline:
                if payload is not None:
                    diagnostic=telemetry_error_diagnostic(RuntimeError("Application shutdown deadline reached before telemetry could be persisted."))
                    self.result.emit(payload,False,time.monotonic(),diagnostic)
                    self._pending.task_done(); payload=None
                self._reject_pending("Application shutdown deadline reached before queued telemetry could be persisted.")
            if self._stop_requested and payload is None and self._pending.empty():
                break
            if repository is None:
                try:
                    repository=PostgresRepository(self.database_config)
                    self.connection_changed.emit(True,"Telemetry writer connected to PostgreSQL.")
                except Exception as exc:
                    diagnostic=telemetry_error_diagnostic(exc)
                    self.connection_changed.emit(False,diagnostic["message"])
                    logging.getLogger("swims.telemetry").error("Telemetry writer connection failed: %s",diagnostic)
                    logging.getLogger("swims.telemetry").exception("Telemetry writer connection traceback")
                    self._wait_retry(retry_seconds)
                    retry_seconds=min(30.0,retry_seconds*2)
                    continue
            if payload is None:
                try: payload=self._pending.get(timeout=0.2)
                except queue.Empty: continue
            try:
                repository.ingest_telemetry(payload)
                self.result.emit(payload,True,time.monotonic(),None)
                self._pending.task_done(); payload=None; retry_seconds=0.5
            except Exception as exc:
                diagnostic=telemetry_error_diagnostic(exc)
                self.result.emit(payload,False,time.monotonic(),diagnostic)
                logging.getLogger("swims.telemetry").error("Telemetry persistence failed; retaining event %s for retry: %s",payload.get("_ingestId"),diagnostic)
                logging.getLogger("swims.telemetry").exception("Telemetry ingestion traceback for event %s",payload.get("_ingestId"))
                if diagnostic["category"]=="postgres_connection":
                    try: repository._db.close()
                    except Exception: pass
                    repository=None
                    self.connection_changed.emit(False,diagnostic["message"])
                self._wait_retry(retry_seconds)
                retry_seconds=min(30.0,retry_seconds*2)
        if repository is not None:
            try: repository._db.close()
            except Exception: pass


class WaterAsset(ABC):
    """Abstract base class for infrastructure assets."""

    def __init__(self, asset_id: int, name: str, community: str, status: str):
        self._asset_id = asset_id
        self._name = name
        self._community = community
        self._status = status

    @property
    def asset_id(self) -> int:
        return self._asset_id

    @property
    def name(self) -> str:
        return self._name

    @property
    def community(self) -> str:
        return self._community

    @property
    def status(self) -> str:
        return self._status

    @status.setter
    def status(self, value: str) -> None:
        self._status = value

    @abstractmethod
    def summary(self) -> str:
        """Return a user-facing description of this asset."""


class WaterTank(WaterAsset):
    """Tank object; its status and fill level drive the UI indicators."""

    def __init__(self, asset_id: int, code: str, community: str, capacity: float,
                 level: float, flow: float, valve: str, status: str,
                 updated: str = "Just now", installed: str = "",
                 telemetry_device_id: Optional[str] = None,
                 telemetry_distance_cm: Optional[float] = None,
                 telemetry_level_percentage: Optional[float] = None,
                 telemetry_status: Optional[str] = None,
                 telemetry_received_at: Optional[datetime] = None):
        super().__init__(asset_id, code, community, status)
        self._capacity, self._level = capacity, level
        self.flow, self.valve, self.updated, self.installed = flow, valve, updated, installed
        self.telemetry_device_id=telemetry_device_id
        self.telemetry_distance_cm=telemetry_distance_cm
        self.telemetry_level_percentage=telemetry_level_percentage
        self.telemetry_status=telemetry_status
        self.telemetry_received_at=telemetry_received_at

    @property
    def capacity(self) -> int:
        return self._capacity

    @property
    def level(self) -> int:
        return self._level

    @level.setter
    def level(self, value: int) -> None:
        self._level = max(0, min(value, self._capacity))

    @property
    def percentage(self) -> int:
        return round(self._level * 100 / self._capacity) if self._capacity else 0

    @property
    def health(self) -> str:
        state=self.status.upper()
        if state in {"DEVICE_STALE","STALE"}: return "Stale"
        if state in {"SENSOR_ERROR","FAULT"}: return "Sensor Error"
        if state in {"MAINTENANCE","OUT_OF_SERVICE","INACTIVE"}: return "Critical"
        if self.telemetry_status:
            telemetry=classify_stored_level_status(self.telemetry_status,self.telemetry_level_percentage)
            if telemetry in {"NORMAL","FULL"}: return "Normal"
            if telemetry=="LOW": return "Warning"
            if telemetry=="CRITICAL": return "Critical"
            if telemetry=="SENSOR_ERROR": return "Sensor Error"
        if state == "FULL": return "Normal"
        if state == "CRITICAL": return "Critical"
        if state in {"WARNING","LOW","LOW_WATER"}: return "Warning"
        if state in ("FAULT","MAINTENANCE","OUT_OF_SERVICE","INACTIVE"): return "Critical"
        if self.percentage < 30: return "Critical"
        if self.percentage < 50: return "Warning"
        return "Normal"

    def summary(self) -> str:
        return f"{self.name} · {self.community} · {self.percentage}% full"


class Sensor(WaterAsset):
    def __init__(self, asset_id: int, name: str, community: str, reading: str,
                 status: str = "Online"):
        super().__init__(asset_id, name, community, status)
        self.reading = reading

    def summary(self) -> str:
        return f"{self.name}: {self.reading} ({self.status})"


class Equipment(WaterAsset):
    def __init__(self, asset_id: int, name: str, community: str, kind: str,
                 installed: str, status: str):
        super().__init__(asset_id, name, community, status)
        self.kind, self.installed = kind, installed

    def summary(self) -> str:
        return f"{self.kind} · {self.name} · {self.status}"


@dataclass
class Alert:
    alert_id: int
    title: str
    tank: str
    severity: str
    time: str
    detail: str
    resolved: bool = False
    acknowledged: bool = False
    alert_type: str = ""
    device_id: Optional[str] = None
    trigger_telemetry_id: Optional[int] = None
    latest_telemetry_id: Optional[int] = None
    trigger_payload: Optional[dict] = None
    latest_payload: Optional[dict] = None
    last_observed_at: Optional[datetime] = None
    resolved_at: Optional[datetime] = None


@dataclass
class Community:
    community_id: int
    name: str
    location: str
    tanks: int
    households: int


RECORD_SCHEMAS = {
    "sensors": ("Sensor code", "Sensor type", "Tank code", "Latest reading (value + unit)", "Status"),
    "transactions": ("Tank code", "Transaction type", "Volume (L)", "Transaction date/time", "Level after (L)"),
    "equipment": ("Equipment name", "Equipment type", "Tank code", "Status", "Installation date"),
    "maintenance": ("Maintenance type", "Equipment name", "Technician name", "Status", "Date", "Notes"),
    "technicians": ("First name", "Last name", "Phone number", "Email", "Specialization"),
    "valves": ("Valve code", "Tank code", "Valve status", "Installation date"),
}

SEED_RECORDS = {
    "sensors": [
        ["SEN-UL-001", "Ultrasonic", "TNK-001", "2.04 m", "ACTIVE"],
        ["SEN-FL-002", "Flow", "TNK-002", "9.2 L/min", "ACTIVE"],
        ["SEN-UL-003", "Ultrasonic", "TNK-003", "0.83 m", "WARNING"],
    ],
    "transactions": [
        ["TNK-001", "INFLOW", "2400", "2026-11-22 09:42", "20400"],
        ["TNK-002", "USAGE", "840", "2026-11-22 09:30", "6840"],
    ],
    "equipment": [
        ["Booster pump", "Pump", "TNK-001", "OPERATIONAL", "2025-06-12"],
        ["Control valve", "Valve", "TNK-003", "MAINTENANCE", "2025-03-08"],
    ],
    "maintenance": [
        ["Pump inspection", "Booster pump", "Joseph Kamara", "In progress", "2026-11-22", "Routine check"],
        ["Valve replacement", "Control valve", "Mariama Sesay", "Scheduled", "2026-11-24", "Replace worn valve"],
    ],
    "technicians": [
        ["Joseph", "Kamara", "+232 76 555 018", "j.kamara@swims.gov.sl", "Pumps & motors"],
        ["Mariama", "Sesay", "+232 77 210 044", "m.sesay@swims.gov.sl", "Valves & controls"],
    ],
    "valves": [["VL-001","TNK-001","OPEN","2025-06-12"]],
}

REQUIRED_RECORD_FIELDS = {
    "sensors": (0,1,2,4), "transactions": (0,1,2,3),
    "equipment": (0,1,2,3), "maintenance": (0,1,2,3,4),
    "technicians": (0,1), "valves": (0,1,2),
}


# ----------------------------- Data repository ----------------------------
class AssetRepository(ABC):
    """Storage interface. GUI works against this contract (abstraction)."""

    @abstractmethod
    def tanks(self) -> list[WaterTank]: ...

    @abstractmethod
    def communities(self) -> list[Community]: ...

    @abstractmethod
    def alerts(self) -> list[Alert]: ...

    @abstractmethod
    def save_tank(self, tank: WaterTank) -> WaterTank: ...

    @abstractmethod
    def delete_tank(self, tank_id: int) -> None: ...

    @abstractmethod
    def save_community(self, community: Community) -> Community: ...

    @abstractmethod
    def delete_community(self, community_id: int) -> None: ...

    @abstractmethod
    def acknowledge_alert(self, alert_id: int) -> None: ...

    @abstractmethod
    def resolve_alert(self, alert_id: int) -> None: ...

    @abstractmethod
    def records(self, category: str) -> list[tuple[int, list[str]]]: ...

    @abstractmethod
    def save_record(self, category: str, record_id: int, fields: list[str]) -> int: ...

    @abstractmethod
    def delete_record(self, category: str, record_id: int) -> None: ...

    @abstractmethod
    def apply_telemetry(self, device_id: str, distance_cm: Optional[float],
                        level_percentage: Optional[float], status: str) -> bool: ...

    @abstractmethod
    def ingest_telemetry(self, payload: dict) -> bool: ...

    @abstractmethod
    def mark_stale_devices(self, threshold_seconds: int) -> int: ...

    @abstractmethod
    def level_history(self, limit: int = 120, sensor_code: Optional[str] = None) -> list[tuple[datetime, float]]: ...

    @abstractmethod
    def hourly_usage_today(self) -> list[tuple[int, float]]: ...

    def water_level_records(self, limit: int = 120) -> list[dict]: ...

    def telemetry_events(self, limit: int = 100, offset: int = 0, status: Optional[str] = None, search: str = "") -> tuple[list[dict], int]: ...


class DemoRepository(AssetRepository):
    """Small in-memory dataset for an immediate, offline demo."""

    def __init__(self):
        self._tanks = [
            WaterTank(1, "TNK-001", "Brookside", 25000, 20400, 18.4, "Open", "Normal", "1 min ago"),
            WaterTank(2, "TNK-002", "Hillview", 18000, 6840, 9.2, "Open", "Warning", "2 min ago"),
            WaterTank(3, "TNK-003", "Riverside", 32000, 8320, 0.0, "Closed", "Critical", "4 min ago"),
            WaterTank(4, "TNK-004", "Brookside", 22000, 18700, 14.1, "Open", "Normal", "5 min ago"),
            WaterTank(5, "TNK-005", "Eastbank", 15000, 12000, 11.8, "Open", "Normal", "8 min ago"),
        ]
        self._communities = [
            Community(1, "Brookside", "Western Area · Freetown", 2, 1240),
            Community(2, "Hillview", "Waterloo · Western Area", 1, 860),
            Community(3, "Riverside", "Bo District", 1, 1540),
            Community(4, "Eastbank", "Kenema District", 1, 690),
        ]
        self._alerts = [
            Alert(1, "Critical water level", "TNK-003 · Riverside", "Critical", "4 min ago", "Tank is at 26% capacity. Inspect source supply and pump."),
            Alert(2, "Low water level", "TNK-002 · Hillview", "Warning", "18 min ago", "Water level has fallen below the 40% operating threshold."),
            Alert(3, "Flow anomaly detected", "TNK-001 · Brookside", "Info", "42 min ago", "Flow varies from the expected morning baseline."),
        ]
        self._records = {key: [[i + 1, list(row)] for i, row in enumerate(rows)]
                         for key, rows in SEED_RECORDS.items()}
        self._next_record_id = {key: len(rows) + 1 for key, rows in SEED_RECORDS.items()}
        self._telemetry_history = deque(maxlen=500)
        self._last_reading = {}
        self._telemetry_events = deque(maxlen=5000)
        self._device_states = {}
        self._last_received = {}

    def tanks(self) -> list[WaterTank]: return self._tanks
    def communities(self) -> list[Community]: return self._communities
    def alerts(self) -> list[Alert]: return self._alerts

    def save_tank(self, tank: WaterTank) -> WaterTank:
        tank._capacity,tank._level=validate_tank_volume(tank.capacity,tank.level)
        for i, old in enumerate(self._tanks):
            if old.asset_id == tank.asset_id:
                self._tanks[i] = tank
                return tank
        tank._asset_id = max([t.asset_id for t in self._tanks], default=0) + 1
        self._tanks.append(tank)
        return tank

    def delete_tank(self, tank_id: int) -> None:
        tank=next((item for item in self._tanks if item.asset_id==tank_id),None)
        if not tank: return
        linked_categories={"sensors":2,"transactions":0,"equipment":2,"valves":1}
        linked=[category for category,index in linked_categories.items()
                if any(fields[index]==tank.name for _,fields in self._records.get(category,[]))]
        if any(alert.tank.split(" · ",1)[0]==tank.name for alert in self._alerts):
            linked.append("alerts")
        if linked:
            raise ValueError("This tank has linked demo records (" + ", ".join(linked)
                             + "). Reassign references or keep the tank.")
        self._tanks = [item for item in self._tanks if item.asset_id != tank_id]

    def save_community(self, community: Community) -> Community:
        for index, current in enumerate(self._communities):
            if current.community_id == community.community_id and community.community_id:
                previous_name = current.name
                self._communities[index] = community
                for tank in self._tanks:
                    if tank.community == previous_name:
                        tank._community = community.name
                return community
        community.community_id = max((item.community_id for item in self._communities), default=0) + 1
        self._communities.append(community)
        return community

    def delete_community(self, community_id: int) -> None:
        deleted = next((item for item in self._communities if item.community_id == community_id), None)
        if deleted and any(tank.community==deleted.name for tank in self._tanks):
            raise ValueError("This community still has tanks. Reassign or remove its tanks first.")
        self._communities = [item for item in self._communities if item.community_id != community_id]

    def resolve_alert(self, alert_id: int) -> None:
        for alert in self._alerts:
            if alert.alert_id == alert_id:
                alert.resolved = True

    def acknowledge_alert(self, alert_id: int) -> None:
        for alert in self._alerts:
            if alert.alert_id == alert_id and not alert.resolved:
                alert.acknowledged = True

    def records(self, category: str) -> list[tuple[int, list[str]]]:
        return [(record_id, list(fields)) for record_id, fields in self._records.get(category, [])]

    def save_record(self, category: str, record_id: int, fields: list[str]) -> int:
        if category=="transactions":
            if len(fields)<3: raise ValueError("Transaction volume is required.")
            fields=list(fields); fields[2]=str(validate_litres(fields[2]))
        rows = self._records.setdefault(category, [])
        for index, (current_id, _) in enumerate(rows):
            if current_id == record_id:
                rows[index] = [record_id, list(fields)]
                return record_id
        new_id = self._next_record_id.get(category, 1)
        self._next_record_id[category] = new_id + 1
        rows.append([new_id, list(fields)])
        return new_id

    def delete_record(self, category: str, record_id: int) -> None:
        self._records[category] = [row for row in self._records.get(category, []) if row[0] != record_id]

    def apply_telemetry(self, device_id, distance_cm, level_percentage, status):
        return self.ingest_telemetry({"deviceId":device_id,"distanceCm":distance_cm,
            "levelPercentage":level_percentage,"status":status,"validSamples":0 if normalize_device_status(status)=="SENSOR_ERROR" else 7})

    def ingest_telemetry(self, payload):
        device_id=str(payload.get("deviceId", "")).strip()
        if not device_id: raise ValueError("Telemetry is missing deviceId")
        state = classify_reported_level_status(payload.get("status"),payload.get("levelPercentage"))
        distance_cm, level_percentage = payload.get("distanceCm"), payload.get("levelPercentage")
        samples=payload.get("validSamples")
        if isinstance(samples,bool) or not isinstance(samples,int) or not 0 <= samples <= 7:
            raise ValueError("validSamples must be an integer between 0 and 7")
        if state != "SENSOR_ERROR" and (samples < 3 or distance_cm is None or level_percentage is None):
            raise ValueError("Measurement telemetry requires distance, percentage, and at least 3 valid samples")
        if state != "SENSOR_ERROR" or distance_cm is not None:
            if isinstance(distance_cm,bool) or not math.isfinite(float(distance_cm)) or float(distance_cm)<0:
                raise ValueError("Invalid sensor distance")
        if state != "SENSOR_ERROR" or level_percentage is not None:
            if isinstance(level_percentage,bool) or not math.isfinite(float(level_percentage)) or not 0 <= float(level_percentage) <= 100:
                raise ValueError("Invalid water-level percentage")
        sensor = next((fields for _, fields in self._records.get("sensors", []) if fields[0] == device_id), None)
        if sensor is None:
            raise ValueError(f"Sensor {device_id} is not registered in SWIMS. Add it from the Sensors page.")
        tank = next((item for item in self._tanks if item.name == sensor[2]), None)
        if tank is None:
            raise ValueError(f"Tank {sensor[2]} linked to {device_id} was not found.")
        previous = self._device_states.get(device_id, "SENSOR_ERROR" if str(sensor[4]).upper() in {"FAULT", "SENSOR_ERROR"}
                    else tank_status_to_device_status(tank.status))
        state=apply_low_water_hysteresis(state,None if level_percentage is None else float(level_percentage),previous)
        now=datetime.now()
        self._telemetry_events.append({"payload":payload.get("_rawPayload",payload),"deviceId":device_id,"status":state,"received_at":now})
        self._last_received[device_id]=now
        self._device_states[device_id]=state
        sensor[4] = "FAULT" if state == "SENSOR_ERROR" else "ACTIVE"
        if state == "SENSOR_ERROR":
            tank.status = "SENSOR_ERROR"
        else:
            percentage = float(level_percentage)
            distance = float(distance_cm)
            if not math.isfinite(percentage) or not 0 <= percentage <= 100 or not math.isfinite(distance) or distance < 0:
                raise ValueError("Invalid sensor distance or water-level percentage.")
            tank.status = {"NORMAL": "Normal", "LOW": "Warning", "CRITICAL": "Critical", "FULL": "Full"}[state]
            sensor[3] = f"{distance:.1f} cm"
            stamp = now
            last_saved=self._last_reading.get(device_id)
            interval=max(1,int(os.environ.get("SWIMS_TELEMETRY_STORAGE_INTERVAL_SECONDS","5")))
            if state != previous or last_saved is None or (stamp-last_saved).total_seconds() >= interval:
                self._telemetry_history.append((stamp, percentage, device_id))
                self._last_reading[device_id] = stamp
        if state != previous:
            for alert in self._alerts:
                if alert.tank.startswith(tank.name) and alert.title.startswith("ESP32 ") and f"Device {device_id}" in alert.detail:
                    alert.resolved = True
            if state != "NORMAL":
                title={"LOW":"ESP32 water level low","CRITICAL":"ESP32 water level critical",
                       "FULL":"ESP32 tank full","SENSOR_ERROR":"ESP32 sensor error"}[state]
                self._alerts.insert(0, Alert(max((a.alert_id for a in self._alerts), default=0) + 1,
                    title, f"{tank.name} · {tank.community}",
                    "Critical" if state in {"CRITICAL", "SENSOR_ERROR"} else "Info" if state=="FULL" else "Warning",
                    now.strftime("%Y-%m-%d %H:%M"), f"Device {device_id} reported {state}; valid samples: {samples}; distance: {distance_cm}; level: {level_percentage}%"))
        for alert in self._alerts:
            if not alert.resolved and alert.title=="Device Stale" and device_id in alert.detail:
                alert.resolved=True
        return True

    def mark_stale_devices(self, threshold_seconds):
        cutoff=datetime.now()-timedelta(seconds=max(1,int(threshold_seconds)))
        for device_id,last in list(self._last_received.items()):
            if last >= cutoff: continue
            sensor=next((fields for _,fields in self._records.get("sensors",[]) if fields[0]==device_id),None)
            if not sensor: continue
            tank=next((item for item in self._tanks if item.name==sensor[2]),None)
            if not tank: continue
            if any(not a.resolved and a.title=="Device Stale" and a.detail.find(device_id)>=0 for a in self._alerts): continue
            self._alerts.insert(0,Alert(max((a.alert_id for a in self._alerts),default=0)+1,"Device Stale",
                f"{tank.name} · {tank.community}","Warning",last.strftime("%Y-%m-%d %H:%M"),
                f"No telemetry from {device_id} since {last.strftime('%Y-%m-%d %H:%M:%S')}"))
            tank.status="DEVICE_STALE"
        return sum(1 for a in self._alerts if not a.resolved and a.title=="Device Stale")

    def level_history(self, limit=120, sensor_code=None):
        records=[(stamp,value) for stamp,value,device in self._telemetry_history if sensor_code is None or device==sensor_code]
        return records[-max(0, int(limit)):]

    def water_level_records(self, limit=120):
        rows=[]
        for event in self._telemetry_events:
            payload=event.get("payload") or {}
            device=event.get("deviceId", payload.get("deviceId", ""))
            sensor=next((fields for _,fields in self._records.get("sensors",[]) if fields and fields[0]==device),None)
            rows.append({"timestamp":event["received_at"],"tank":sensor[2] if sensor and len(sensor)>2 else "Unlinked tank",
                "device":device,"distance":payload.get("distanceCm"),"percentage":payload.get("levelPercentage"),
                "status":classify_stored_level_status(event.get("status",payload.get("status")),payload.get("levelPercentage")),
                "reported_status":payload.get("status","UNKNOWN")})
        return sorted(rows,key=lambda row:row["timestamp"],reverse=True)[:max(0,int(limit))]

    def telemetry_events(self, limit=100, offset=0, status=None, search=""):
        rows=[]
        for event in self.water_level_records(5000):
            state=str(event["status"]).upper()
            if status and state not in ({v.upper() for v in status} if isinstance(status,(tuple,list,set)) else {status.upper()}): continue
            if search and search.casefold() not in " ".join(str(event.get(k,"")) for k in ("tank","device","status")).casefold(): continue
            rows.append(event)
        total=len(rows); start=max(0,int(offset)); return rows[start:start+max(1,int(limit))],total

    def hourly_usage_today(self) -> list[tuple[int, float]]:
        totals = {}
        today = date.today()
        for _, fields in self._records.get("transactions", []):
            if len(fields) < 4 or fields[1].strip().upper() != "USAGE":
                continue
            try:
                stamp = datetime.fromisoformat(fields[3])
                litres = float(fields[2])
            except (TypeError, ValueError):
                continue
            if stamp.date() == today and math.isfinite(litres) and litres >= 0:
                totals[stamp.hour] = totals.get(stamp.hour, 0.0) + litres
        return sorted(totals.items())


class PostgresRepository(AssetRepository):
    """PostgreSQL implementation. Accepts a DSN or standard connection fields."""

    def __init__(self, dsn: str | dict[str, object]):
        try:
            import psycopg2
        except ImportError as exc:
            raise RuntimeError("Install dependencies with: pip install -r requirements.txt") from exc
        timeout=postgres_connect_timeout()
        self._connection_config=dict(dsn) if isinstance(dsn,dict) else dsn
        if isinstance(dsn,str):
            self._db=psycopg2.connect(dsn,connect_timeout=timeout)
        else:
            parameters=dict(dsn); parameters.setdefault("connect_timeout",timeout)
            self._db=psycopg2.connect(**parameters)
        self._db.autocommit = True
        self._validate_schema()

    def close(self):
        self._db.close()

    def _validate_schema(self) -> None:
        with self._db.cursor() as cur:
            cur.execute("""SELECT table_name,column_name FROM information_schema.columns
                WHERE table_schema='public'""")
            available={}
            for table,column in cur.fetchall(): available.setdefault(table,set()).add(column)
            alert_columns=available.get("alerts",set())
            self.supports_alert_acknowledgement={"acknowledged","acknowledged_at"}.issubset(alert_columns)
            required={
                "communities":{"community_id","community_name","household_count","location"},
                "water_tanks":{"tank_id","community_id","tank_code","capacity_litres","current_level","installation_date","status"},
                "sensors":{"sensor_id","tank_id","sensor_code","sensor_type","status"},
                "sensor_readings":{"reading_id","sensor_id","reading_value","reading_unit","reading_time","status"},
                "valves":{"valve_id","tank_id","valve_code","valve_status","installation_date"},
                "water_transactions":{"transaction_id","tank_id","transaction_type","litres","transaction_date","level_after"},
                "equipment":{"equipment_id","tank_id","equipment_name","equipment_type","installation_date","status"},
                "maintenance":{"maintenance_id","technician_id","equipment_id","maintenance_type","maintenance_date","notes","status"},
                "technicians":{"technician_id","first_name","last_name","phone_number","email","specialisation"},
                "alerts":{"alert_id","tank_id","alert_type","alert_message","alert_date","resolved",
                    "trigger_telemetry_id","latest_telemetry_id","resolved_at"},
                "sensor_telemetry":{"sensor_id","device_id","received_at","device_timestamp","distance_cm",
                    "level_percentage","device_status","valid_samples","sequence_number","raw_payload","ingest_id"},
            }
            missing=[f"{table}.{column}" for table,columns in required.items() for column in columns if column not in available.get(table,set())]
            if missing:
                raise RuntimeError("The configured database does not match the SWIMS schema. Missing: " + ", ".join(missing))
            expected_primary_keys={
                ("alerts","alert_id"),("communities","community_id"),("equipment","equipment_id"),
                ("maintenance","maintenance_id"),("sensor_readings","reading_id"),("sensors","sensor_id"),
                ("technicians","technician_id"),("valves","valve_id"),("water_tanks","tank_id"),
                ("water_transactions","transaction_id"),
            }
            cur.execute("""SELECT tc.table_name,kcu.column_name FROM information_schema.table_constraints tc
                JOIN information_schema.key_column_usage kcu USING(constraint_catalog,constraint_schema,constraint_name)
                WHERE tc.table_schema='public' AND tc.constraint_type='PRIMARY KEY'""")
            actual_primary_keys=set(cur.fetchall())
            missing_primary=expected_primary_keys-actual_primary_keys
            expected_foreign_keys={
                ("water_tanks","community_id","communities","community_id"),
                ("sensors","tank_id","water_tanks","tank_id"),
                ("sensor_readings","sensor_id","sensors","sensor_id"),
                ("water_transactions","tank_id","water_tanks","tank_id"),
                ("alerts","tank_id","water_tanks","tank_id"),
                ("equipment","tank_id","water_tanks","tank_id"),
                ("valves","tank_id","water_tanks","tank_id"),
                ("maintenance","equipment_id","equipment","equipment_id"),
                ("maintenance","technician_id","technicians","technician_id"),
            }
            cur.execute("""SELECT tc.table_name,kcu.column_name,ccu.table_name,ccu.column_name
                FROM information_schema.table_constraints tc
                JOIN information_schema.key_column_usage kcu USING(constraint_catalog,constraint_schema,constraint_name)
                JOIN information_schema.constraint_column_usage ccu USING(constraint_catalog,constraint_schema,constraint_name)
                WHERE tc.table_schema='public' AND tc.constraint_type='FOREIGN KEY'""")
            missing_foreign=expected_foreign_keys-set(cur.fetchall())
            expected_unique={("water_tanks","tank_code"),("sensors","sensor_code"),
                             ("valves","tank_id"),("valves","valve_code")}
            cur.execute("""SELECT tc.table_name,kcu.column_name FROM information_schema.table_constraints tc
                JOIN information_schema.key_column_usage kcu USING(constraint_catalog,constraint_schema,constraint_name)
                WHERE tc.table_schema='public' AND tc.constraint_type='UNIQUE'""")
            missing_unique=expected_unique-set(cur.fetchall())
            if missing_primary or missing_foreign or missing_unique:
                problems=[]
                if missing_primary: problems.append("primary keys: " + ", ".join(f"{table}.{column}" for table,column in sorted(missing_primary)))
                if missing_foreign: problems.append("foreign keys: " + ", ".join(f"{table}.{column} → {target}.{target_column}" for table,column,target,target_column in sorted(missing_foreign)))
                if missing_unique: problems.append("unique constraints: " + ", ".join(f"{table}.{column}" for table,column in sorted(missing_unique)))
                raise RuntimeError("The configured database is missing required SWIMS constraints (" + "; ".join(problems) + ").")

    def tanks(self) -> list[WaterTank]:
        with self._db.cursor() as cur:
            cur.execute("""SELECT w.tank_id,w.tank_code,c.community_name,w.capacity_litres,w.current_level,
                COALESCE((SELECT r.reading_value FROM sensor_readings r JOIN sensors s USING(sensor_id)
                    WHERE s.tank_id=w.tank_id AND LOWER(s.sensor_type)='flow' ORDER BY r.reading_time DESC,r.reading_id DESC LIMIT 1),0),
                COALESCE((SELECT v.valve_status FROM valves v WHERE v.tank_id=w.tank_id LIMIT 1),'UNKNOWN'),
                w.status,COALESCE((SELECT TO_CHAR(MAX(r.reading_time),'HH24:MI') FROM sensor_readings r
                    JOIN sensors s USING(sensor_id) WHERE s.tank_id=w.tank_id),'?'),w.installation_date,
                latest.sensor_code,latest.distance_cm,latest.level_percentage,latest.device_status,latest.received_at
                FROM water_tanks w JOIN communities c USING(community_id)
                LEFT JOIN LATERAL (
                    SELECT s.sensor_code,t.distance_cm,t.level_percentage,t.device_status,t.received_at
                    FROM sensors s JOIN sensor_telemetry t USING(sensor_id)
                    WHERE s.tank_id=w.tank_id
                    ORDER BY COALESCE(t.device_timestamp,t.received_at) DESC,t.received_at DESC,t.id DESC LIMIT 1
                ) latest ON TRUE
                ORDER BY w.tank_code""")
            return [WaterTank(i,code,community,float(capacity),float(level),float(flow),valve,status,updated,
                              installed.isoformat() if installed else "",telemetry_device,distance,
                              float(percentage) if percentage is not None else None,device_status,received_at)
                    for i,code,community,capacity,level,flow,valve,status,updated,installed,
                        telemetry_device,distance,percentage,device_status,received_at in cur.fetchall()]

    def communities(self) -> list[Community]:
        with self._db.cursor() as cur:
            cur.execute("""SELECT c.community_id,c.community_name,c.location,COUNT(t.tank_id),c.household_count
                FROM communities c LEFT JOIN water_tanks t USING(community_id)
                GROUP BY c.community_id ORDER BY c.community_name""")
            return [Community(*row) for row in cur.fetchall()]

    def alerts(self) -> list[Alert]:
        with self._db.cursor() as cur:
            acknowledged_sql="COALESCE(a.acknowledged,FALSE)" if self.supports_alert_acknowledgement else "FALSE"
            cur.execute(f"""SELECT a.alert_id,a.alert_type,w.tank_code,a.alert_date,a.alert_message,a.resolved,
                {acknowledged_sql},a.trigger_telemetry_id,a.latest_telemetry_id,
                COALESCE(trigger.device_id,latest.device_id),trigger.raw_payload,latest.raw_payload,latest.received_at,a.resolved_at
                FROM alerts a JOIN water_tanks w USING(tank_id)
                LEFT JOIN sensor_telemetry trigger ON trigger.id=a.trigger_telemetry_id
                LEFT JOIN sensor_telemetry latest ON latest.id=a.latest_telemetry_id
                ORDER BY a.alert_date DESC""")
            result=[]
            for (alert_id,kind,tank,stamp,detail,resolved,acknowledged,trigger_id,latest_id,
                 device_id,trigger_payload,latest_payload,last_observed,resolved_at) in cur.fetchall():
                upper=kind.upper()
                known_severity={"SENSOR_ERROR":"Critical","WATER_LEVEL_CRITICAL":"Critical",
                    "WATER_LEVEL_LOW":"Warning","WATER_LEVEL_FULL":"Info","DEVICE_STALE":"Warning"}
                severity=known_severity.get(upper,"Critical" if any(word in upper for word in ("CRITICAL","FAIL","FAULT","MAINTENANCE","OVERFLOW")) else "Warning" if any(word in upper for word in ("LOW","ANOMALY","USAGE")) else "Info")
                result.append(Alert(alert_id,humanize_alert_type(kind),tank,severity,
                    stamp.strftime('%Y-%m-%d %H:%M'),detail,resolved,acknowledged,
                    alert_type=kind,device_id=device_id,trigger_telemetry_id=trigger_id,
                    latest_telemetry_id=latest_id,trigger_payload=trigger_payload,
                    latest_payload=latest_payload,last_observed_at=last_observed,resolved_at=resolved_at))
            return result

    def save_tank(self, tank: WaterTank) -> WaterTank:
        capacity,level=validate_tank_volume(tank.capacity,tank.level)
        with self._db.cursor() as cur:
            cur.execute("SELECT community_id FROM communities WHERE community_name=%s", (tank.community,))
            row = cur.fetchone()
            if not row: raise ValueError(f"Community '{tank.community}' does not exist.")
            community_id = row[0]
            if tank.asset_id:
                cur.execute("""UPDATE water_tanks SET tank_code=%s,community_id=%s,capacity_litres=%s,
                    current_level=%s,status=%s,installation_date=%s WHERE tank_id=%s""",
                    (tank.name,community_id,capacity,level,tank.status,date.fromisoformat(tank.installed) if tank.installed else None,tank.asset_id))
                if cur.rowcount:
                    return tank
            cur.execute("""INSERT INTO water_tanks(tank_code,community_id,capacity_litres,current_level,status,installation_date)
                VALUES(%s,%s,%s,%s,%s,%s) RETURNING tank_id""",
                (tank.name,community_id,capacity,level,tank.status,date.fromisoformat(tank.installed) if tank.installed else None))
            tank._asset_id = cur.fetchone()[0]
        return tank

    def delete_tank(self, tank_id: int) -> None:
        references = {
            "alerts": "SELECT EXISTS(SELECT 1 FROM alerts WHERE tank_id=%s)",
            "equipment": "SELECT EXISTS(SELECT 1 FROM equipment WHERE tank_id=%s)",
            "sensors": "SELECT EXISTS(SELECT 1 FROM sensors WHERE tank_id=%s)",
            "valves": "SELECT EXISTS(SELECT 1 FROM valves WHERE tank_id=%s)",
            "water transactions": "SELECT EXISTS(SELECT 1 FROM water_transactions WHERE tank_id=%s)",
        }
        with self._db.cursor() as cur:
            linked = []
            for name, query in references.items():
                cur.execute(query, (tank_id,))
                if cur.fetchone()[0]:
                    linked.append(name)
            if linked:
                raise ValueError(
                    "This tank has linked operational records (" + ", ".join(linked)
                    + "). Tank deletion will not remove history. Reassign references or keep the tank."
                )
            cur.execute("DELETE FROM water_tanks WHERE tank_id=%s", (tank_id,))

    def save_community(self, community: Community) -> Community:
        with self._db.cursor() as cur:
            if community.community_id:
                cur.execute("UPDATE communities SET community_name=%s,location=%s,household_count=%s WHERE community_id=%s",
                            (community.name,community.location,community.households,community.community_id))
                if cur.rowcount:
                    return community
            cur.execute("INSERT INTO communities(community_name,location,household_count) VALUES(%s,%s,%s) RETURNING community_id",
                        (community.name,community.location,community.households))
            community.community_id = cur.fetchone()[0]
        return community

    def delete_community(self, community_id: int) -> None:
        with self._db.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM water_tanks WHERE community_id=%s",(community_id,))
            if cur.fetchone()[0]: raise ValueError("This community still has tanks. Reassign or remove its tanks first.")
            cur.execute("DELETE FROM communities WHERE community_id=%s",(community_id,))

    def resolve_alert(self, alert_id: int) -> None:
        with self._db.cursor() as cur:
            cur.execute("UPDATE alerts SET resolved=TRUE,resolved_at=COALESCE(resolved_at,NOW()) WHERE alert_id=%s", (alert_id,))

    def acknowledge_alert(self, alert_id: int) -> None:
        if not self.supports_alert_acknowledgement:
            raise RuntimeError("Alert acknowledgement needs the optional alerts acknowledgement columns. Apply the reviewed database migration first.")
        with self._db.cursor() as cur:
            cur.execute("""UPDATE alerts SET acknowledged=TRUE,acknowledged_at=COALESCE(acknowledged_at,NOW())
                WHERE alert_id=%s AND resolved=FALSE""", (alert_id,))

    def records(self, category: str) -> list[tuple[int, list[str]]]:
        with self._db.cursor() as cur:
            if category=="sensors":
                cur.execute("""SELECT s.sensor_id,s.sensor_code,s.sensor_type,w.tank_code,
                    COALESCE(r.reading_value::text || ' ' || r.reading_unit,''),COALESCE(s.status,'UNKNOWN')
                    FROM sensors s JOIN water_tanks w USING(tank_id)
                    LEFT JOIN LATERAL (SELECT reading_value,reading_unit FROM sensor_readings
                        WHERE sensor_id=s.sensor_id ORDER BY reading_time DESC,reading_id DESC LIMIT 1) r ON TRUE ORDER BY s.sensor_id""")
            elif category=="transactions":
                cur.execute("""SELECT t.transaction_id,w.tank_code,t.transaction_type,t.litres::text,
                    t.transaction_date,t.level_after::text FROM water_transactions t JOIN water_tanks w USING(tank_id)
                    ORDER BY t.transaction_date DESC""")
            elif category=="equipment":
                cur.execute("""SELECT e.equipment_id,e.equipment_name,e.equipment_type,w.tank_code,
                    COALESCE(e.status,'UNKNOWN'),COALESCE(e.installation_date::text,'')
                    FROM equipment e JOIN water_tanks w USING(tank_id) ORDER BY e.equipment_id""")
            elif category=="maintenance":
                cur.execute("""SELECT m.maintenance_id,m.maintenance_type,e.equipment_name,
                    t.first_name || ' ' || t.last_name,m.status,m.maintenance_date::text,COALESCE(m.notes,'')
                    FROM maintenance m JOIN equipment e USING(equipment_id)
                    JOIN technicians t USING(technician_id) ORDER BY m.maintenance_date DESC""")
            elif category=="technicians":
                cur.execute("""SELECT technician_id,first_name,last_name,COALESCE(phone_number,''),
                    COALESCE(email,''),COALESCE(specialisation,'') FROM technicians ORDER BY last_name,first_name""")
            elif category=="valves":
                cur.execute("""SELECT v.valve_id,v.valve_code,w.tank_code,v.valve_status,
                    COALESCE(v.installation_date::text,'') FROM valves v JOIN water_tanks w USING(tank_id) ORDER BY v.valve_id""")
            else:
                raise ValueError(f"Unsupported database records category: {category}")
            rows=[]
            for row in cur.fetchall():
                record_id,*fields=row
                fields=[value.isoformat(sep=" ") if isinstance(value,datetime) else "" if value is None else str(value) for value in fields]
                rows.append((record_id,fields))
            return rows

    def save_record(self, category: str, record_id: int, fields: list[str]) -> int:
        def tank_id(cur,code):
            cur.execute("SELECT tank_id FROM water_tanks WHERE tank_code=%s",(code.strip(),)); row=cur.fetchone()
            if not row: raise ValueError(f"Tank '{code}' does not exist.")
            return row[0]
        def save_sensor(cur):
            code,sensor_type,tank_code,reading,status=fields; target=tank_id(cur,tank_code)
            parts=reading.strip().split(maxsplit=1)
            if parts:
                if len(parts)!=2: raise ValueError("Enter a reading as a number and unit, for example 84 % or 12 L/min, or leave it blank until a real reading arrives.")
                try: numeric=float(parts[0])
                except ValueError as exc: raise ValueError("Sensor reading must start with a number.") from exc
                if not math.isfinite(numeric) or numeric<0: raise ValueError("Sensor reading must be a finite, non-negative number.")
            if record_id:
                cur.execute("UPDATE sensors SET sensor_code=%s,sensor_type=%s,tank_id=%s,status=%s WHERE sensor_id=%s",(code,sensor_type,target,status,record_id))
                if not cur.rowcount: raise ValueError("Sensor no longer exists. Refresh and try again.")
                sensor_id=record_id
            else:
                cur.execute("INSERT INTO sensors(sensor_code,sensor_type,tank_id,status) VALUES(%s,%s,%s,%s) RETURNING sensor_id",(code,sensor_type,target,status)); sensor_id=cur.fetchone()[0]
            if parts:
                cur.execute("INSERT INTO sensor_readings(sensor_id,reading_value,reading_unit,reading_time,status) VALUES(%s,%s,%s,NOW(),%s)",(sensor_id,numeric,parts[1],status))
            return sensor_id
        if category=="sensors":
            owns_transaction=self._db.autocommit
            if owns_transaction: self._db.autocommit=False
            try:
                with self._db.cursor() as cur: saved_id=save_sensor(cur)
                if owns_transaction: self._db.commit()
                return saved_id
            except Exception:
                if owns_transaction: self._db.rollback()
                raise
            finally:
                if owns_transaction: self._db.autocommit=True
        with self._db.cursor() as cur:
            if category=="transactions":
                tank_code,kind,litres,stamp,level_after=fields; target=tank_id(cur,tank_code); litres=validate_litres(litres)
                if record_id:
                    cur.execute("UPDATE water_transactions SET tank_id=%s,transaction_type=%s,litres=%s,transaction_date=%s,level_after=%s WHERE transaction_id=%s",
                                (target,kind,litres,datetime.fromisoformat(stamp),level_after or None,record_id))
                    if cur.rowcount: return record_id
                cur.execute("INSERT INTO water_transactions(tank_id,transaction_type,litres,transaction_date,level_after) VALUES(%s,%s,%s,%s,%s) RETURNING transaction_id",
                            (target,kind,litres,datetime.fromisoformat(stamp),level_after or None)); return cur.fetchone()[0]
            if category=="equipment":
                name,kind,code,status,installed=fields; target=tank_id(cur,code); installation=date.fromisoformat(installed) if installed else None
                if record_id:
                    cur.execute("UPDATE equipment SET equipment_name=%s,equipment_type=%s,tank_id=%s,status=%s,installation_date=%s WHERE equipment_id=%s",
                                (name,kind,target,status,installation,record_id))
                    if cur.rowcount: return record_id
                cur.execute("INSERT INTO equipment(equipment_name,equipment_type,tank_id,status,installation_date) VALUES(%s,%s,%s,%s,%s) RETURNING equipment_id",
                            (name,kind,target,status,installation)); return cur.fetchone()[0]
            if category=="maintenance":
                kind,equipment_name,technician_name,status,stamp,notes=fields
                cur.execute("SELECT equipment_id FROM equipment WHERE equipment_name=%s ORDER BY equipment_id LIMIT 1",(equipment_name,)); e=cur.fetchone()
                if not e: raise ValueError(f"Equipment '{equipment_name}' does not exist.")
                cur.execute("SELECT technician_id FROM technicians WHERE first_name || ' ' || last_name=%s ORDER BY technician_id LIMIT 1",(technician_name,)); t=cur.fetchone()
                if not t: raise ValueError(f"Technician '{technician_name}' does not exist.")
                values=(t[0],e[0],kind,date.fromisoformat(stamp),notes,status)
                if record_id:
                    cur.execute("UPDATE maintenance SET technician_id=%s,equipment_id=%s,maintenance_type=%s,maintenance_date=%s,notes=%s,status=%s WHERE maintenance_id=%s",(*values,record_id))
                    if cur.rowcount: return record_id
                cur.execute("INSERT INTO maintenance(technician_id,equipment_id,maintenance_type,maintenance_date,notes,status) VALUES(%s,%s,%s,%s,%s,%s) RETURNING maintenance_id",values); return cur.fetchone()[0]
            if category=="technicians":
                first,last,phone,email,speciality=fields; values=(first,last,phone or None,email or None,speciality or None)
                if record_id:
                    cur.execute("UPDATE technicians SET first_name=%s,last_name=%s,phone_number=%s,email=%s,specialisation=%s WHERE technician_id=%s",(*values,record_id))
                    if cur.rowcount: return record_id
                cur.execute("INSERT INTO technicians(first_name,last_name,phone_number,email,specialisation) VALUES(%s,%s,%s,%s,%s) RETURNING technician_id",values); return cur.fetchone()[0]
            if category=="valves":
                code,tank_code,status,installed=fields; target=tank_id(cur,tank_code); installation=date.fromisoformat(installed) if installed else None
                if record_id:
                    cur.execute("UPDATE valves SET valve_code=%s,tank_id=%s,valve_status=%s,installation_date=%s WHERE valve_id=%s",(code,target,status,installation,record_id))
                    if cur.rowcount: return record_id
                cur.execute("INSERT INTO valves(valve_code,tank_id,valve_status,installation_date) VALUES(%s,%s,%s,%s) RETURNING valve_id",(code,target,status,installation)); return cur.fetchone()[0]
            raise ValueError(f"Unsupported database records category: {category}")

    def delete_record(self, category: str, record_id: int) -> None:
        owns_transaction=self._db.autocommit
        if owns_transaction: self._db.autocommit=False
        try:
            with self._db.cursor() as cur:
                if category=="sensors":
                    cur.execute("SELECT EXISTS(SELECT 1 FROM sensor_readings WHERE sensor_id=%s)",(record_id,))
                    if cur.fetchone()[0]:
                        raise ValueError("This sensor has historical readings. Keep the sensor record to preserve its history.")
                    cur.execute("DELETE FROM sensors WHERE sensor_id=%s",(record_id,))
                elif category=="equipment":
                    cur.execute("SELECT COUNT(*) FROM maintenance WHERE equipment_id=%s",(record_id,))
                    if cur.fetchone()[0]: raise ValueError("This equipment has maintenance history. Delete or reassign those tasks first.")
                    cur.execute("DELETE FROM equipment WHERE equipment_id=%s",(record_id,))
                elif category=="maintenance": cur.execute("DELETE FROM maintenance WHERE maintenance_id=%s",(record_id,))
                elif category=="technicians":
                    cur.execute("SELECT COUNT(*) FROM maintenance WHERE technician_id=%s",(record_id,))
                    if cur.fetchone()[0]: raise ValueError("This technician has maintenance history. Reassign those tasks before deleting the technician.")
                    cur.execute("DELETE FROM technicians WHERE technician_id=%s",(record_id,))
                elif category=="transactions": cur.execute("DELETE FROM water_transactions WHERE transaction_id=%s",(record_id,))
                elif category=="valves": cur.execute("DELETE FROM valves WHERE valve_id=%s",(record_id,))
                else: raise ValueError(f"Unsupported database records category: {category}")
            if owns_transaction: self._db.commit()
        except Exception:
            if owns_transaction: self._db.rollback()
            raise
        finally:
            if owns_transaction: self._db.autocommit=True

    def apply_telemetry(self, device_id, distance_cm, level_percentage, status):
        return self.ingest_telemetry({"deviceId":device_id,"distanceCm":distance_cm,
            "levelPercentage":level_percentage,"status":status,"validSamples":0 if normalize_device_status(status)=="SENSOR_ERROR" else 7})

    def ingest_telemetry(self, payload):
        device_id=str(payload.get("deviceId", "")).strip()
        if not device_id: raise ValueError("Telemetry is missing deviceId")
        original=payload.get("_rawPayload",payload)
        state = classify_reported_level_status(payload.get("status"),payload.get("levelPercentage"))
        distance_cm, level_percentage = payload.get("distanceCm"), payload.get("levelPercentage")
        samples=payload.get("validSamples")
        if isinstance(samples,bool) or not isinstance(samples,int) or not 0 <= samples <= 7:
            raise ValueError("validSamples must be an integer between 0 and 7")
        if state != "SENSOR_ERROR" and (samples < 3 or distance_cm is None or level_percentage is None):
            raise ValueError("Measurement telemetry requires distance, percentage, and at least 3 valid samples")
        distance = None if distance_cm is None else float(distance_cm)
        percentage = None if level_percentage is None else float(level_percentage)
        if distance is not None and (isinstance(distance_cm,bool) or not math.isfinite(distance) or distance < 0):
            raise ValueError("Invalid sensor distance.")
        if state != "SENSOR_ERROR":
            if distance is None or percentage is None or not math.isfinite(percentage):
                raise ValueError("Valid distance and water-level percentage are required.")
            if isinstance(level_percentage,bool) or not 0 <= percentage <= 100:
                raise ValueError("Water-level percentage must be between 0 and 100.")
        elif percentage is not None and (isinstance(level_percentage,bool) or not math.isfinite(percentage) or not 0 <= percentage <= 100):
            raise ValueError("Invalid water-level percentage.")
        if state == "SENSOR_ERROR":
            distance = percentage = None
        ingest_id=str(payload.get("_ingestId") or uuid.uuid4())
        owns_transaction = self._db.autocommit
        if owns_transaction: self._db.autocommit = False
        try:
            with self._db.cursor() as cur:
                cur.execute("SELECT sensor_id,status,tank_id FROM sensors WHERE sensor_code=%s FOR UPDATE", (device_id,))
                row = cur.fetchone()
                if not row:
                    raise ValueError(f"Sensor {device_id} is not registered in SWIMS. Add it from the Sensors page.")
                sensor_id, old_sensor_status, tank_id = row
                if tank_id is None:
                    raise ValueError(f"Sensor {device_id} is registered but is not linked to a valid tank.")
                cur.execute("SELECT tank_code,capacity_litres,current_level,status FROM water_tanks WHERE tank_id=%s FOR UPDATE",(tank_id,))
                tank=cur.fetchone()
                if not tank:
                    raise ValueError(f"Sensor {device_id} references missing tank ID {tank_id}.")
                tank_code, capacity, old_level, old_tank_status = tank
                previous = "SENSOR_ERROR" if str(old_sensor_status).upper() in {"FAULT", "SENSOR_ERROR"} else tank_status_to_device_status(old_tank_status)
                device_timestamp=original.get("deviceTimestamp",original.get("timestamp"))
                sequence_number=original.get("sequenceNumber",original.get("sequence"))
                cur.execute("SELECT device_timestamp,sequence_number FROM sensor_telemetry WHERE sensor_id=%s ORDER BY received_at DESC,id DESC LIMIT 1",(sensor_id,))
                prior=cur.fetchone()
                incoming_stamp=None
                if device_timestamp:
                    try: incoming_stamp=datetime.fromisoformat(str(device_timestamp).replace("Z","+00:00"))
                    except ValueError: incoming_stamp=None
                older=False
                if prior and isinstance(prior[0],datetime) and incoming_stamp is not None:
                    old_stamp=prior[0]
                    try:
                        older=incoming_stamp < old_stamp
                        if incoming_stamp == old_stamp and sequence_number is not None and prior[1] is not None:
                            older=int(sequence_number)<int(prior[1])
                    except TypeError:
                        older=incoming_stamp.replace(tzinfo=None) < old_stamp.replace(tzinfo=None)
                    except (ValueError,OverflowError):
                        older=False
                elif prior and (prior[0] is None or isinstance(prior[0],datetime)) and sequence_number is not None and prior[1] is not None:
                    try: older=int(sequence_number)<int(prior[1])
                    except (TypeError,ValueError): older=False
                if not older: state=apply_low_water_hysteresis(state,percentage,previous)
                new_sensor_status = "FAULT" if state == "SENSOR_ERROR" else "ACTIVE"
                if not older: cur.execute("UPDATE sensors SET status=%s WHERE sensor_id=%s", (new_sensor_status, sensor_id))
                if state == "SENSOR_ERROR" and not older:
                    cur.execute("UPDATE water_tanks SET status='SENSOR_ERROR' WHERE tank_id=%s",(tank_id,))
                try:
                    from psycopg2.extras import Json
                    raw_json=Json(original, dumps=lambda value: json.dumps(value, allow_nan=False))
                except ImportError as exc:
                    raise RuntimeError("psycopg2 JSON support is required for telemetry persistence") from exc
                cur.execute("""INSERT INTO sensor_telemetry
                    (sensor_id,device_id,received_at,device_timestamp,distance_cm,level_percentage,
                     device_status,valid_samples,sequence_number,raw_payload,ingest_id)
                    VALUES(%s,%s,NOW(),%s,%s,%s,%s,%s,%s,%s,%s)
                    ON CONFLICT (ingest_id) WHERE ingest_id IS NOT NULL DO NOTHING RETURNING id""",
                    (sensor_id,device_id,device_timestamp,distance,percentage,state,samples,sequence_number,raw_json,
                     ingest_id))
                inserted=cur.fetchone()
                if inserted is None:
                    # A prior attempt committed this event but its success
                    # acknowledgement was lost. Do not replay its alert updates.
                    if owns_transaction: self._db.rollback()
                    return True
                telemetry_id=inserted[0]
                if older:
                    if owns_transaction: self._db.commit()
                    return True
                cur.execute("""UPDATE alerts SET resolved=TRUE,resolved_at=COALESCE(resolved_at,NOW()),
                    latest_telemetry_id=%s
                    WHERE tank_id=%s AND resolved=FALSE AND alert_type='DEVICE_STALE'
                      AND alert_message LIKE %s""",(telemetry_id,tank_id,f"No telemetry from {device_id} since %"))
                if state != "SENSOR_ERROR":
                    # Preserve operator-entered tank volume: the ESP32 percentage
                    # is not a calibrated volume estimate for the tank record.
                    tank_status = {"NORMAL": "ACTIVE", "LOW": "WARNING", "CRITICAL": "CRITICAL", "FULL": "FULL"}[state]
                    cur.execute("UPDATE water_tanks SET status=%s WHERE tank_id=%s", (tank_status, tank_id))
                    cur.execute("SELECT MAX(reading_time) FROM sensor_readings WHERE sensor_id=%s AND reading_unit='%%'",(sensor_id,))
                    last_numeric=cur.fetchone()[0]
                    interval=max(1,int(os.environ.get("SWIMS_TELEMETRY_STORAGE_INTERVAL_SECONDS","5")))
                    if state != previous or last_numeric is None or (datetime.now()-last_numeric).total_seconds() >= interval:
                        for value, unit in ((distance,"cm"),(percentage,"%")):
                            cur.execute("INSERT INTO sensor_readings(sensor_id,reading_value,reading_unit,reading_time,status) VALUES(%s,%s,%s,NOW(),%s)",
                                        (sensor_id,value,unit,new_sensor_status))
                # Retire the legacy generic 35% alerts created by older SWIMS
                # builds. They have no device identity, so match only the exact
                # known generated text and tank relationship; retain their rows.
                cur.execute("""UPDATE alerts SET resolved=TRUE,resolved_at=COALESCE(resolved_at,NOW())
                    WHERE tank_id=%s AND resolved=FALSE AND alert_type='LOW_WATER'
                      AND alert_message=%s""",(tank_id,"Tank level below 35%"))

                # Device conditions are identified by their message prefix. A
                # status row can be stale or out of sync with the alert history,
                # so reconcile on every accepted packet instead of relying only
                # on a status transition. The sensor and tank row locks serialize
                # concurrent packets for this device/tank.
                device_prefix=f"Device {device_id} reported %"
                if state == "NORMAL":
                    cur.execute("""UPDATE alerts SET resolved=TRUE,resolved_at=COALESCE(resolved_at,NOW()),
                        latest_telemetry_id=%s
                        WHERE tank_id=%s AND resolved=FALSE
                          AND alert_type IN ('SENSOR_ERROR','WATER_LEVEL_LOW','WATER_LEVEL_CRITICAL','WATER_LEVEL_FULL')
                          AND alert_message LIKE %s""",(telemetry_id,tank_id,device_prefix))
                else:
                    kind = "SENSOR_ERROR" if state == "SENSOR_ERROR" else f"WATER_LEVEL_{state}"
                    cur.execute("""UPDATE alerts SET resolved=TRUE,resolved_at=COALESCE(resolved_at,NOW()),
                        latest_telemetry_id=%s
                        WHERE tank_id=%s AND resolved=FALSE
                          AND alert_type IN ('SENSOR_ERROR','WATER_LEVEL_LOW','WATER_LEVEL_CRITICAL','WATER_LEVEL_FULL')
                          AND alert_type<>%s AND alert_message LIKE %s""",(telemetry_id,tank_id,kind,device_prefix))
                    cur.execute("""SELECT alert_id FROM alerts WHERE tank_id=%s AND alert_type=%s
                        AND resolved=FALSE AND alert_message LIKE %s ORDER BY alert_date,alert_id FOR UPDATE""",
                        (tank_id,kind,device_prefix))
                    active_ids=[row[0] for row in cur.fetchall()]
                    if len(active_ids)>1:
                        cur.execute("""UPDATE alerts SET resolved=TRUE,resolved_at=COALESCE(resolved_at,NOW()),
                            latest_telemetry_id=%s WHERE tank_id=%s AND alert_id=ANY(%s)""",
                                    (telemetry_id,tank_id,active_ids[1:]))
                    condition={"SENSOR_ERROR":"measurement failure","CRITICAL":"critical water level",
                               "LOW":"low water level","FULL":"full tank"}[state]
                    detail = (f"Device {device_id} reported {condition} for tank {tank_code}. "
                              f"Sensor ID: {sensor_id}; distance: {distance if distance is not None else 'unavailable'} cm; "
                              f"level: {percentage if percentage is not None else 'unavailable'}%; valid samples: {samples}.")
                    if active_ids:
                        # Refresh the latest observation while retaining the
                        # original trigger reference and alert_date.
                        cur.execute("""UPDATE alerts SET alert_message=%s,latest_telemetry_id=%s
                            WHERE tank_id=%s AND alert_id=%s AND resolved=FALSE""",
                                    (detail,telemetry_id,tank_id,active_ids[0]))
                    else:
                        cur.execute("""INSERT INTO alerts
                            (tank_id,alert_type,alert_message,alert_date,resolved,
                             trigger_telemetry_id,latest_telemetry_id)
                            VALUES(%s,%s,%s,NOW(),FALSE,%s,%s)""",
                                    (tank_id,kind,detail,telemetry_id,telemetry_id))
            if owns_transaction: self._db.commit()
            return True
        except Exception:
            if owns_transaction: self._db.rollback()
            raise
        finally:
            if owns_transaction: self._db.autocommit = True

    def level_history(self, limit=120, sensor_code=None):
        with self._db.cursor() as cur:
            query="""SELECT r.reading_time,r.reading_value FROM sensor_readings r
                JOIN sensors s USING(sensor_id) WHERE r.reading_unit='%%'"""
            parameters=[]
            if sensor_code:
                query+=" AND s.sensor_code=%s"; parameters.append(sensor_code)
            query+=" ORDER BY r.reading_time DESC,r.reading_id DESC LIMIT %s"; parameters.append(max(0,int(limit)))
            cur.execute(query,tuple(parameters))
            return list(reversed(cur.fetchall()))

    def water_level_records(self, limit=120):
        with self._db.cursor() as cur:
            cur.execute("""SELECT COALESCE(t.device_timestamp,t.received_at),w.tank_code,COALESCE(t.device_id,s.sensor_code),t.distance_cm,t.level_percentage,t.device_status,t.raw_payload->>'status'
                FROM sensor_telemetry t LEFT JOIN sensors s USING(sensor_id)
                LEFT JOIN water_tanks w ON w.tank_id=s.tank_id
                WHERE t.level_percentage IS NOT NULL
                ORDER BY COALESCE(t.device_timestamp,t.received_at) DESC,t.received_at DESC,t.id DESC LIMIT %s""",(max(0,int(limit)),))
            return [{"timestamp":stamp,"tank":tank or "Unlinked tank","device":device,"distance":distance,
                     "percentage":percentage,"status":status or "UNKNOWN","reported_status":reported or "UNKNOWN"}
                    for stamp,tank,device,distance,percentage,status,reported in cur.fetchall()]

    def telemetry_events(self, limit=100, offset=0, status=None, search=""):
        with self._db.cursor() as cur:
            clauses=[]
            params=[]
            if status:
                statuses=[s.upper() for s in status] if isinstance(status,(tuple,list,set)) else [status.upper()]
                clauses.append("(CASE WHEN UPPER(COALESCE(t.device_status,''))='NORMAL' AND t.level_percentage<35 THEN 'LOW' ELSE UPPER(COALESCE(t.device_status,'')) END)=ANY(%s)"); params.append(statuses)
            if search:
                clauses.append("(w.tank_code ILIKE %s OR COALESCE(t.device_id,s.sensor_code,'') ILIKE %s)"); params.extend([f"%{search}%",f"%{search}%"])
            where=("WHERE "+" AND ".join(clauses)) if clauses else ""
            cur.execute("""SELECT COUNT(*) FROM sensor_telemetry t """+where,tuple(params))
            total=cur.fetchone()[0]
            cur.execute("""SELECT COALESCE(t.device_timestamp,t.received_at),w.tank_code,COALESCE(t.device_id,s.sensor_code),t.distance_cm,t.level_percentage,t.device_status,t.raw_payload->>'status'
                FROM sensor_telemetry t LEFT JOIN sensors s USING(sensor_id)
                LEFT JOIN water_tanks w ON w.tank_id=s.tank_id """+where+
                " ORDER BY COALESCE(t.device_timestamp,t.received_at) DESC,t.received_at DESC,t.id DESC LIMIT %s OFFSET %s",tuple(params+[max(1,int(limit)),max(0,int(offset))]))
            rows=[{"timestamp":stamp,"tank":tank or "Unlinked tank","device":device,"distance":distance,
                   "percentage":percentage,"status":classify_stored_level_status(state,percentage),"reported_status":reported or "UNKNOWN"}
                  for stamp,tank,device,distance,percentage,state,reported in cur.fetchall()]
            return rows,total

    def mark_stale_devices(self, threshold_seconds):
        threshold=max(1,int(threshold_seconds))
        owns_transaction=self._db.autocommit
        if owns_transaction: self._db.autocommit=False
        try:
            with self._db.cursor() as cur:
                cur.execute("""SELECT s.sensor_id,s.sensor_code,w.tank_id,w.tank_code,c.community_name,
                    MAX(t.received_at) AS last_received,
                    (ARRAY_AGG(t.id ORDER BY t.received_at DESC,t.id DESC))[1] AS latest_telemetry_id
                    FROM sensors s JOIN water_tanks w USING(tank_id) JOIN communities c USING(community_id)
                    JOIN sensor_telemetry t ON t.sensor_id=s.sensor_id
                    GROUP BY s.sensor_id,s.sensor_code,w.tank_id,w.tank_code,c.community_name
                    HAVING MAX(t.received_at) < NOW()-(%s * INTERVAL '1 second')""",(threshold,))
                stale=cur.fetchall()
                for sensor_id,device_code,tank_id,tank_code,community,last_received,last_telemetry_id in stale:
                    cur.execute("SELECT sensor_id FROM sensors WHERE sensor_id=%s FOR UPDATE",(sensor_id,))
                    cur.execute("SELECT MAX(received_at) FROM sensor_telemetry WHERE sensor_id=%s",(sensor_id,))
                    current_last=cur.fetchone()[0]
                    if current_last is None or (datetime.now(current_last.tzinfo)-current_last).total_seconds() <= threshold:
                        continue
                    cur.execute("""SELECT 1 FROM alerts WHERE tank_id=%s AND alert_type='DEVICE_STALE'
                        AND resolved=FALSE AND alert_message LIKE %s LIMIT 1 FOR UPDATE""",
                        (tank_id,f"No telemetry from {device_code} since %"))
                    if cur.fetchone(): continue
                    cur.execute("UPDATE sensors SET status='STALE' WHERE sensor_id=%s",(sensor_id,))
                    cur.execute("UPDATE water_tanks SET status='DEVICE_STALE' WHERE tank_id=%s",(tank_id,))
                    detail=f"No telemetry from {device_code} since {last_received.isoformat()}; tank {tank_code}, community {community}."
                    cur.execute("""INSERT INTO alerts(tank_id,alert_type,alert_message,alert_date,resolved,latest_telemetry_id)
                        VALUES(%s,'DEVICE_STALE',%s,NOW(),FALSE,%s)""",(tank_id,detail,last_telemetry_id))
                cur.execute("SELECT COUNT(*) FROM alerts WHERE alert_type='DEVICE_STALE' AND resolved=FALSE")
                count=cur.fetchone()[0]
            if owns_transaction: self._db.commit()
            return count
        except Exception:
            if owns_transaction: self._db.rollback()
            raise
        finally:
            if owns_transaction: self._db.autocommit=True

    def hourly_usage_today(self) -> list[tuple[int, float]]:
        with self._db.cursor() as cur:
            cur.execute("""SELECT EXTRACT(HOUR FROM transaction_date)::integer,SUM(litres)
                FROM water_transactions
                WHERE transaction_type='USAGE' AND transaction_date >= CURRENT_DATE
                    AND transaction_date < CURRENT_DATE + INTERVAL '1 day'
                GROUP BY 1 ORDER BY 1""")
            return [(hour, float(litres)) for hour, litres in cur.fetchall()]


# --------------------------------- Styling ---------------------------------
PALETTE = {
    "navy": "#102A43", "ink": "#183B56", "muted": "#8295A6", "blue": "#1687D9",
    "aqua": "#30C7C9", "pale": "#EAF7FB", "canvas": "#F4F8FB", "line": "#E7EEF3",
    "green": "#20A879", "orange": "#E59A27", "red": "#E05B63", "white": "#FFFFFF",
}

LOGIN_USERS = ("Donald", "Michael", "Aziz", "Joshua", "Mohamed", "Alex")

APP_STYLE = f"""
QWidget {{ font-family: 'Segoe UI'; color: {PALETTE['ink']}; font-size: 13px; }}
QMainWindow, QDialog {{ background: {PALETTE['canvas']}; }}
QWidget#pageCanvas {{ background: {PALETTE['canvas']}; }}
QFrame#sidebar {{ background: {PALETTE['navy']}; border: none; }}
QFrame#card {{ background: {PALETTE['white']}; border: 1px solid {PALETTE['line']}; border-radius: 13px; }}
QFrame#alertMessage {{ background: #F3F8FB; border: none; border-radius: 9px; }}
QWidget#latestAlertTelemetry {{ background: #F3F8FB; border: 1px solid #E7EEF3; border-radius: 8px; }}
QWidget#latestStatusEntry {{ background: #F3F8FB; border: 1px solid #E7EEF3; border-radius: 8px; }}
QPlainTextEdit#telemetryPayload {{ background: #FFFFFF; color: #183B56; border: 1px solid #E7EEF3; border-radius: 8px; }}
QLabel#muted {{ color: {PALETTE['muted']}; }}
QLabel#alertDetail {{ color: {PALETTE['ink']}; }}
QLabel#pageTitle {{ color: {PALETTE['navy']}; font-size: 25px; font-weight: 700; }}
QLabel#sectionTitle {{ color: {PALETTE['navy']}; font-size: 15px; font-weight: 700; }}
QLabel#metricValue {{ color: {PALETTE['navy']}; font-size: 27px; font-weight: 750; }}
QLabel#summaryValue {{ color: {PALETTE['navy']}; font-size: 23px; font-weight: 750; }}
QLabel#summaryValue[tone="critical"] {{ color: {PALETTE['red']}; }}
QLabel#summaryValue[tone="warning"] {{ color: {PALETTE['orange']}; }}
QLabel#summaryValue[tone="info"] {{ color: {PALETTE['blue']}; }}
QLabel#summaryValue[tone="active"] {{ color: {PALETTE['green']}; }}
QLabel#liveReading {{ color: {PALETTE['blue']}; font-size: 14px; font-weight: 700; }}
QPushButton {{ background: white; border: 1px solid {PALETTE['line']}; border-radius: 9px; padding: 9px 14px; font-weight: 600; }}
QPushButton:hover {{ border-color: {PALETTE['blue']}; color: {PALETTE['blue']}; }}
QPushButton:pressed {{ background: #EAF3F9; }}
QPushButton:disabled {{ color: #98A7B3; background: #F1F4F6; border-color: #E3E9ED; }}
QPushButton#primary {{ background: {PALETTE['blue']}; color: white; border: 0; padding: 10px 16px; }}
QPushButton#primary:hover {{ background: #0874C2; color: white; }}
QPushButton#danger {{ color: #B93F49; background: #FFF2F3; border-color: #F2C9CD; padding: 7px 9px; }}
QPushButton#nav {{ background: transparent; color: #B9CAD8; border: 0; border-radius: 9px; text-align: left; padding: 12px 14px; font-size: 13px; }}
QPushButton#nav:hover, QPushButton#nav[selected="true"] {{ background: #23445E; color: white; }}
QLineEdit, QComboBox {{ background: white; border: 1px solid {PALETTE['line']}; border-radius: 9px; padding: 10px 11px; min-height: 18px; }}
QLineEdit:focus, QComboBox:focus {{ border: 1px solid {PALETTE['blue']}; }}
QComboBox QAbstractItemView {{ background: white; color: {PALETTE['ink']}; selection-background-color: #E9F5FC; border: 1px solid {PALETTE['line']}; }}
QTableWidget {{ background: white; border: 1px solid {PALETTE['line']}; gridline-color: {PALETTE['line']}; border-radius: 10px; selection-background-color: #E9F5FC; selection-color: {PALETTE['ink']}; alternate-background-color: #FAFCFD; }}
QTableWidget::item {{ padding: 6px 9px; border-bottom: 1px solid #F0F4F7; }}
QHeaderView::section {{ background: #F7FAFC; color: {PALETTE['muted']}; border: none; border-bottom: 1px solid {PALETTE['line']}; padding: 10px; font-size: 10px; font-weight: 700; }}
QScrollBar:vertical {{ background: transparent; width: 10px; margin: 2px; }}
QScrollBar::handle:vertical {{ background: #C7D4DE; border-radius: 4px; min-height: 28px; }}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
QToolTip {{ background: #102A43; color: white; border: 0; padding: 5px 7px; }}
QPushButton#nav[compact="true"] {{ text-align: center; padding: 12px 5px; }}
QCheckBox {{ spacing: 10px; padding: 7px 2px; }}
QCheckBox::indicator {{ width: 18px; height: 18px; }}
QScrollArea {{ border: none; background: transparent; }}
"""

DARK_STYLE = APP_STYLE + f"""
QMainWindow, QDialog, QWidget {{ background: #101D29; color: #E6EEF5; }}
QWidget#pageCanvas {{ background: #101D29; }}
QFrame#card {{ background: #182A39; border: 1px solid #294052; }}
QWidget#latestAlertTelemetry {{ background: #2D485B; border: 1px solid #456477; border-radius: 8px; }}
QWidget#latestStatusEntry {{ background: #243D50; border: 1px solid #38556A; border-radius: 8px; }}
QPlainTextEdit#telemetryPayload {{ background: #243D50; color: #E6EEF5; border: 1px solid #456477; border-radius: 8px; }}
QLabel#pageTitle, QLabel#sectionTitle, QLabel#metricValue, QLabel#summaryValue {{ color: #F0F6FA; }}
QLabel#summaryValue[tone="critical"] {{ color: #FF858B; }}
QLabel#summaryValue[tone="warning"] {{ color: #FFC15D; }}
QLabel#summaryValue[tone="info"] {{ color: #63C4E2; }}
QLabel#summaryValue[tone="active"] {{ color: #55D6A7; }}
QLabel#liveReading {{ color: #65B9F2; }}
QLabel#muted {{ color: #9DB0BF; }}
QLabel#alertDetail {{ color: #D8E4EC; }}
QLineEdit, QComboBox, QTableWidget {{ background: #182A39; color: #E6EEF5; border-color: #294052; }}
QComboBox QAbstractItemView {{ background: #182A39; color: #E6EEF5; selection-background-color: #254966; border-color: #294052; }}
QHeaderView::section {{ background: #203444; color: #B8C8D4; border-color: #294052; }}
QPushButton {{ background: #203444; color: #E6EEF5; border-color: #294052; }}
QPushButton:pressed {{ background: #294B62; }}
QPushButton:disabled {{ color: #708392; background: #1B2B37; border-color: #273B49; }}
QPushButton#primary {{ background: {PALETTE['blue']}; color: white; }}
QPushButton#danger {{ color: #F2A0A4; background: #43282D; border-color: #613A3F; }}
QTableWidget {{ selection-background-color: #254966; selection-color: white; }}
QTableWidget::item {{ border-bottom-color: #223746; }}
QTableWidget {{ alternate-background-color: #152533; }}
QScrollBar::handle:vertical {{ background: #405A6D; }}
QToolTip {{ background: #263B4B; color: #F1F6F9; border: 1px solid #486274; }}
QPushButton#nav[compact="true"] {{ text-align: center; padding: 12px 5px; }}
"""


def card() -> QFrame:
    frame = QFrame(); frame.setObjectName("card")
    shadow=QGraphicsDropShadowEffect(frame); shadow.setBlurRadius(18); shadow.setOffset(0,3); shadow.setColor(QColor(16,42,67,18)); frame.setGraphicsEffect(shadow)
    return frame


def label(text: str, name: str = "") -> QLabel:
    result = QLabel(text)
    if name: result.setObjectName(name)
    return result


def format_litres(value: float) -> str:
    number=float(value)
    return f"{number:,.0f}" if number.is_integer() else f"{number:,.2f}"


def section_heading(title: str, subtitle: str = "") -> QWidget:
    box = QWidget(); lay = QVBoxLayout(box); lay.setContentsMargins(0, 0, 0, 2); lay.setSpacing(3)
    lay.addWidget(label(title, "sectionTitle"))
    if subtitle: lay.addWidget(label(subtitle, "muted"))
    return box


def make_button(text: str, primary: bool = False) -> QPushButton:
    button = QPushButton(text)
    if primary: button.setObjectName("primary")
    return button


class DonutChart(QWidget):
    """Compact, native Qt chart; no web view or non-Python UI layer."""
    def __init__(self):
        super().__init__(); self.setMinimumSize(150, 150); self.setMaximumWidth(230); self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Expanding); self.tanks=[]
    def set_tanks(self,tanks): self.tanks=list(tanks); self.update()

    def paintEvent(self, event):
        p = QPainter(self); p.setRenderHint(QPainter.RenderHint.Antialiasing)
        dark=bool(QApplication.instance().property("swimsDarkMode"))
        side=max(0,min(self.width(),self.height())-36)
        rect=QRectF((self.width()-side)/2,(self.height()-side)/2,side,side)
        p.setPen(QPen(QColor("#294052" if dark else "#EAF0F4"), 16, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)); p.drawArc(rect, 0, 360 * 16)
        counts=[sum(t.health==status for t in self.tanks) for status in ("Normal","Warning","Critical")]
        total=max(sum(counts),1); segments=[(round(count/total*360),color) for count,color in zip(counts,(PALETTE["green"],PALETTE["orange"],PALETTE["red"]))]
        start = 90 * 16
        for degrees, color in segments:
            p.setPen(QPen(QColor(color), 16, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)); p.drawArc(rect, start, -degrees * 16); start -= degrees * 16
        p.setPen(QColor("#F0F6FA" if dark else PALETTE["navy"])); f = p.font(); f.setPointSize(22); f.setBold(True); p.setFont(f)
        p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, str(len(self.tanks)))
        f.setPointSize(9); f.setBold(False); p.setFont(f); p.setPen(QColor("#9DB0BF" if dark else PALETTE["muted"]))
        p.drawText(self.rect().adjusted(0, 30, 0, 0), Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter, "Tanks")


class WaterLevelChart(QWidget):
    def __init__(self):
        super().__init__(); self.setMinimumHeight(160); self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.rows=[]

    def set_records(self, rows):
        self.rows=[r for r in rows if r.get("percentage") is not None]
        self.update()

    def paintEvent(self, event):
        p = QPainter(self); p.setRenderHint(QPainter.RenderHint.Antialiasing); r = self.rect().adjusted(38, 12, -12, -26)
        dark=bool(QApplication.instance().property("swimsDarkMode")); grid=QColor("#294052" if dark else "#EAF0F4"); text=QColor("#9DB0BF" if dark else PALETTE["muted"])
        if not self.rows:
            p.setPen(text); p.drawText(r, Qt.AlignmentFlag.AlignCenter, "No water-level history is available yet")
            return
        for tick in range(5):
            y=r.top()+tick*r.height()/4; p.setPen(QPen(grid,1)); p.drawLine(int(r.left()),int(y),int(r.right()),int(y))
            p.setPen(text); p.drawText(0,int(y-7),32,14,Qt.AlignmentFlag.AlignRight|Qt.AlignmentFlag.AlignVCenter,f"{100-tick*25}%")
        palette=[PALETTE["blue"],PALETTE["green"],PALETTE["orange"],PALETTE["red"],PALETTE["aqua"]]
        series={}
        for row in reversed(self.rows): series.setdefault(row["device"],[]).append(float(row["percentage"]))
        stamps=[]
        for row in self.rows:
            try: stamps.append(datetime.fromisoformat(str(row["timestamp"]).replace("Z","+00:00")).timestamp())
            except (TypeError,ValueError,OSError): stamps.append(float(len(stamps)))
        first,last=min(stamps),max(stamps); span=max(last-first,1.0)
        stamp_by_row={id(row):stamp for row,stamp in zip(self.rows,stamps)}
        for index,(device,values) in enumerate(series.items()):
            ordered=[row for row in reversed(self.rows) if row["device"]==device]
            points=[(int(r.left()+(stamp_by_row[id(row)]-first)*r.width()/span),int(r.bottom()-float(row["percentage"])*r.height()/100)) for row in ordered]
            p.setPen(QPen(QColor(palette[index%len(palette)]),2))
            for a,b in zip(points,points[1:]): p.drawLine(*a,*b)
            p.setBrush(QColor(palette[index%len(palette)])); p.setPen(Qt.PenStyle.NoPen)
            for x,y in points: p.drawEllipse(x-3,y-3,6,6)


class TankDialog(QDialog):
    def __init__(self, communities: list[Community], status_options: list[str], tank: Optional[WaterTank] = None):
        super().__init__(); self.setWindowTitle("Tank details"); self.setMinimumWidth(440); self.tank_id = tank.asset_id if tank else 0; self.current_tank=tank
        layout = QVBoxLayout(self); layout.setSpacing(15); layout.addWidget(label("Tank information", "sectionTitle"))
        form = QFormLayout(); form.setSpacing(12)
        self.code = QLineEdit(tank.name if tank else ""); self.code.setPlaceholderText("e.g. TNK-006")
        self.community = QComboBox(); self.community.addItems([c.name for c in communities] or ["Unassigned"])
        self.capacity = QLineEdit(f"{tank.capacity:g}" if tank else "20000"); self.level = QLineEdit(f"{tank.level:g}" if tank else "0")
        self.installed=QLineEdit(tank.installed if tank else date.today().isoformat()); self.installed.setPlaceholderText("YYYY-MM-DD")
        self.status = QComboBox(); self.status.addItems(status_options)
        if tank:
            self.community.setCurrentText(tank.community); self.status.setCurrentText(tank.status)
        for title, widget in [("Tank code",self.code),("Community",self.community),("Capacity (L)",self.capacity),("Current level (L)",self.level),("Installation date",self.installed),("Database status",self.status)]: form.addRow(title,widget)
        layout.addLayout(form); buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel|QDialogButtonBox.StandardButton.Save)
        buttons.accepted.connect(self.accept); buttons.rejected.connect(self.reject); layout.addWidget(buttons)

    def value(self) -> WaterTank:
        code = self.code.text().strip()
        if not code: raise ValueError("Enter a tank code.")
        capacity, level = validate_tank_volume(self.capacity.text(),self.level.text())
        installed=self.installed.text().strip()
        if installed: date.fromisoformat(installed)
        flow=self.current_tank.flow if self.current_tank else 0.0; valve=self.current_tank.valve if self.current_tank else "UNKNOWN"
        return WaterTank(self.tank_id,code,self.community.currentText(),capacity,level,flow,valve,
                         self.status.currentText(),installed=installed)



LOGIN_IMAGE_PATHS = (
    Path(r"C:\Users\donal\Downloads\Smart Water Infrastructure Dashboard.png"),   # <- change the filename
    Path(__file__).resolve().parent / "assets" / "login.PNG",  # optional: copy it here
)


class LoginImagePanel(QWidget):
    """Left-hand image panel: cover-fit photo, navy overlay and tagline."""

    def __init__(self):
        super().__init__()
        self.setFixedWidth(400)
        self._pixmap = QPixmap()
        for path in LOGIN_IMAGE_PATHS:
            if path.is_file():
                candidate = QPixmap(str(path))
                if not candidate.isNull():
                    self._pixmap = candidate
                    break

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        area = self.rect()

        if not self._pixmap.isNull():
            scaled = self._pixmap.scaled(area.size(), Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                                         Qt.TransformationMode.SmoothTransformation)
            x = (scaled.width() - area.width()) // 2
            y = (scaled.height() - area.height()) // 2
            p.drawPixmap(0, 0, scaled, x, y, area.width(), area.height())
        else:
            base = QLinearGradient(0, 0, area.width(), area.height())
            base.setColorAt(0, QColor("#1687D9"))
            base.setColorAt(1, QColor("#30C7C9"))
            p.fillRect(area, QBrush(base))

        # Navy overlay: light at the top, strong at the bottom so text stays readable
        overlay = QLinearGradient(0, 0, 0, area.height())
        overlay.setColorAt(0.0, QColor(16, 42, 67, 70))
        overlay.setColorAt(0.55, QColor(16, 42, 67, 110))
        overlay.setColorAt(1.0, QColor(16, 42, 67, 235))
        p.fillRect(area, QBrush(overlay))

        # Brand mark (top-left)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(255, 255, 255, 235))
        p.drawRoundedRect(QRectF(36, 36, 44, 44), 14, 14)
        p.setPen(QColor(PALETTE["blue"]))
        font = QFont(self.font()); font.setPointSize(22); font.setBold(True); p.setFont(font)
        p.drawText(QRectF(36, 36, 44, 44), Qt.AlignmentFlag.AlignCenter, "≈")
        p.setPen(QColor("white"))
        font.setPointSize(14); font.setBold(True); p.setFont(font)
        p.drawText(QRectF(92, 36, 260, 44), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, "SWIMS")

        # Tagline (bottom)
        font.setPointSize(21); font.setBold(True); p.setFont(font)
        p.setPen(QColor("white"))
        p.drawText(QRectF(36, area.height() - 190, area.width() - 72, 110),
                   Qt.AlignmentFlag.AlignBottom | Qt.AlignmentFlag.AlignLeft | Qt.TextFlag.TextWordWrap,
                   "Clean water.\nConnected communities.")
        font.setPointSize(10); font.setBold(False); p.setFont(font)
        p.setPen(QColor(255, 255, 255, 200))
        p.drawText(QRectF(36, area.height() - 76, area.width() - 72, 44),
                   Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft | Qt.TextFlag.TextWordWrap,
                   "Smart water infrastructure management for every community.")


class LoginDialog(QDialog):
    """Welcoming split-screen sign-in for the six named SWIMS operators."""

    def __init__(self):
        super().__init__()
        self.setWindowTitle("Sign in · SWIMS")
        self.setFixedSize(920, 600)
        self.failed_attempts = 0
        self.setStyleSheet(f"""
            QDialog {{ background: white; }}
            QWidget#formPanel {{ background: white; }}
            QLabel {{ color: {PALETTE['ink']}; background: transparent; }}
            QLabel#fieldLabel {{ font-weight: 600; color: {PALETTE['navy']}; font-size: 12px; }}
            QLineEdit {{ padding: 12px 14px; border: 1px solid #DCE6ED; border-radius: 11px;
                         background: #F8FBFD; font-size: 13px; }}
            QLineEdit:focus {{ border: 1px solid {PALETTE['blue']}; background: white; }}
            QPushButton#toggle {{ padding: 12px 16px; border-radius: 11px; background: #F8FBFD;
                                  border: 1px solid #DCE6ED; color: {PALETTE['muted']}; font-weight: 600; }}
            QPushButton#toggle:hover {{ border-color: {PALETTE['blue']}; color: {PALETTE['blue']}; }}
            QPushButton#signin {{ padding: 14px; border-radius: 11px; border: 0;
                                  background: {PALETTE['blue']}; color: white; font-weight: 700; font-size: 14px; }}
            QPushButton#signin:hover {{ background: #0874C2; }}
            QPushButton#signin:pressed {{ background: #0663A8; }}
        """)

        outer = QHBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        outer.addWidget(LoginImagePanel())

        panel = QWidget()
        panel.setObjectName("formPanel")
        root = QVBoxLayout(panel)
        root.setContentsMargins(54, 56, 54, 34)
        root.setSpacing(8)
        outer.addWidget(panel, 1)

        # Welcome text
        welcome = QLabel("Welcome")
        welcome.setStyleSheet(f"font-size:32px;font-weight:800;color:{PALETTE['navy']};")
        root.addWidget(welcome)
        intro = QLabel("We're glad to see you. Sign in to your water operations workspace.")
        intro.setWordWrap(True)
        intro.setStyleSheet(f"color:{PALETTE['muted']};font-size:13px;")
        root.addWidget(intro)
        root.addSpacing(22)

        # Username
        user_label = QLabel("Username")
        user_label.setObjectName("fieldLabel")
        root.addWidget(user_label)
        self.username = QLineEdit()
        self.username.setPlaceholderText("Enter your username")
        root.addWidget(self.username)
        root.addSpacing(8)

        # Password
        pass_label = QLabel("Password")
        pass_label.setObjectName("fieldLabel")
        root.addWidget(pass_label)
        pass_row = QHBoxLayout()
        pass_row.setSpacing(8)
        self.password = QLineEdit()
        self.password.setPlaceholderText("Enter your password")
        self.password.setEchoMode(QLineEdit.EchoMode.Password)
        pass_row.addWidget(self.password, 1)
        self.toggle_button = QPushButton("Show")
        self.toggle_button.setObjectName("toggle")
        self.toggle_button.setCheckable(True)
        self.toggle_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.toggle_button.toggled.connect(self._toggle_password)
        pass_row.addWidget(self.toggle_button)
        root.addLayout(pass_row)

        # Inline error + hint (hidden until needed)
        self.error_label = QLabel("")
        self.error_label.setWordWrap(True)
        self.error_label.setStyleSheet(f"color:{PALETTE['red']};font-weight:600;")
        self.error_label.setVisible(False)
        root.addWidget(self.error_label)

        self.hint = QLabel("Hint: your password is your username followed by 123")
        self.hint.setWordWrap(True)
        self.hint.setStyleSheet(f"color:{PALETTE['blue']};font-weight:600;background:#EAF7FB;"
                                "border-radius:9px;padding:9px 11px;")
        self.hint.setVisible(False)
        root.addWidget(self.hint)

        root.addStretch()

        self.signin_button = QPushButton("Sign in to SWIMS  →")
        self.signin_button.setObjectName("signin")
        self.signin_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.signin_button.setDefault(True)
        self.signin_button.clicked.connect(self._sign_in)
        root.addWidget(self.signin_button)
        root.addSpacing(6)

        footer = QLabel("🔒  Secure access for authorized utility staff")
        footer.setStyleSheet(f"color:{PALETTE['muted']};font-size:11px;")
        root.addWidget(footer, 0, Qt.AlignmentFlag.AlignCenter)

        self.username.returnPressed.connect(self.password.setFocus)
        self.password.returnPressed.connect(self._sign_in)
        self.username.textChanged.connect(self._clear_error)
        self.password.textChanged.connect(self._clear_error)

    @staticmethod
    def verify_credentials(username: str, password: str) -> Optional[str]:
        canonical = next((name for name in LOGIN_USERS
                          if name.casefold() == username.strip().casefold()), None)
        return canonical if canonical and password == canonical + "123" else None

    def _toggle_password(self, visible: bool) -> None:
        self.password.setEchoMode(QLineEdit.EchoMode.Normal if visible else QLineEdit.EchoMode.Password)
        self.toggle_button.setText("Hide" if visible else "Show")

    def _show_error(self, message: str) -> None:
        self.error_label.setText(message)
        self.error_label.setVisible(True)

    def _clear_error(self) -> None:
        self.error_label.setVisible(False)

    def _sign_in(self) -> None:
        username_text = self.username.text().strip()
        password_text = self.password.text()
        if not username_text:
            self._show_error("Please enter your username.")
            self.username.setFocus()
            return
        if not password_text:
            self._show_error("Please enter your password.")
            self.password.setFocus()
            return
        username = self.verify_credentials(username_text, password_text)
        if not username:
            self.failed_attempts += 1
            self._show_error("That username or password isn't right. Please try again.")
            self.hint.setVisible(True)  # hint appears after the first incorrect attempt
            self.password.selectAll()
            self.password.setFocus()
            return
        self.username.setText(username)
        self.accept()

# ---------------------------------- Pages ----------------------------------
class DashboardPage(QWidget):
    def __init__(self, repo: AssetRepository, username: str = "Michael"):
        super().__init__(); self.repo = repo; self.username=username
        shell=QVBoxLayout(self); shell.setContentsMargins(0,0,0,0)
        self.content_scroll=QScrollArea(); self.content_scroll.setWidgetResizable(True); self.content_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.content_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.content_widget=QWidget(); self.content_widget.setObjectName("pageCanvas"); self.content_scroll.setWidget(self.content_widget); shell.addWidget(self.content_scroll)
        root = QVBoxLayout(self.content_widget); root.setContentsMargins(0, 0, 8, 8); root.setSpacing(16)
        top = QHBoxLayout(); top.addWidget(section_heading(f"Welcome, {self.username} 👋", "Here’s what’s happening across your water network.")); top.addStretch()
        live = QLabel("●  SAMPLE DATA" if isinstance(repo,DemoRepository) else "●  DATABASE DATA"); live.setStyleSheet("color:#14835F;background:#E5F6EF;border-radius:10px;padding:8px 12px;font-size:11px;font-weight:700;"); top.addWidget(live,0,Qt.AlignmentFlag.AlignTop); root.addLayout(top)
        self.metrics = QGridLayout(); self.metrics.setSpacing(12); self.metrics.setContentsMargins(0,0,0,0); root.addLayout(self.metrics); self._metric_cards=[]
        live_card=card(); live_layout=QVBoxLayout(live_card); live_layout.setContentsMargins(18,14,18,14); live_layout.setSpacing(6)
        live_layout.addWidget(label("ESP32 LIVE TELEMETRY","sectionTitle"))
        self.live_reading=label("Waiting for ESP32 data...","liveReading"); self.live_reading.setWordWrap(True); live_layout.addWidget(self.live_reading)
        self.live_details=label("Last received: —  ·  Tank: —  ·  Database save: waiting","muted"); self.live_details.setWordWrap(True); live_layout.addWidget(self.live_details); root.addWidget(live_card)
        self._live_received_monotonic=None; self._latest_alert_signature=None
        self._live_received_text="—"; self._live_tank_code="—"; self._database_save_text="waiting"
        specs = [("Communities", "communities", "◈", PALETTE["blue"]),("Water tanks", "tanks", "▤", PALETTE["aqua"]),("Registered sensors", "sensors", "◉", PALETTE["aqua"]),("Online sensors", "online", "●", PALETTE["green"]),("Active alerts", "alerts", "!", PALETTE["orange"]),("Tanks needing attention", "attention", "⚠", PALETTE["red"])]
        for title, key, icon, color in specs:
            frame=card(); frame.setMinimumHeight(112); lay=QVBoxLayout(frame); lay.setContentsMargins(16,14,16,14); lay.setSpacing(7)
            head=QHBoxLayout(); head.addWidget(label(title,"muted")); head.addStretch(); ico=label(icon); ico.setStyleSheet(f"color:{color};font-size:19px;font-weight:700;"); head.addWidget(ico); lay.addLayout(head)
            val=label("—","metricValue"); val.setAlignment(Qt.AlignmentFlag.AlignVCenter|Qt.AlignmentFlag.AlignLeft); val.setMinimumHeight(36); lay.addWidget(val)
            foot=label("Across your service area"); foot.setStyleSheet("font-size:11px;color:#8295A6;"); lay.addWidget(foot)
            index=len(self._metric_cards); self.metrics.addWidget(frame,index//3,index%3); self._metric_cards.append((val,key))
        for column in range(3): self.metrics.setColumnStretch(column,1)
        middle=QHBoxLayout(); middle.setSpacing(14)
        level_card=card(); ll=QVBoxLayout(level_card); ll.setContentsMargins(18,16,18,16); ll.setSpacing(10)
        ll.addWidget(section_heading("Tank level overview", "Live capacity across connected tanks"))
        chartrow=QHBoxLayout(); chartrow.setSpacing(16); self.level_chart=DonutChart(); chartrow.addWidget(self.level_chart,0,Qt.AlignmentFlag.AlignCenter); legend=QVBoxLayout(); legend.addStretch(); self.level_total=label("Total tanks · 0","sectionTitle"); legend.addWidget(self.level_total); self.level_legend=[]
        for color,text in [(PALETTE["green"],"Healthy · 0"),(PALETTE["orange"],"Needs attention · 0"),(PALETTE["red"],"Critical · 0")]:
            row=QHBoxLayout(); dot=label("●"); dot.setStyleSheet(f"color:{color};font-size:12px;"); row.addWidget(dot); value=label(text,"muted"); row.addWidget(value); row.addStretch(); legend.addLayout(row); legend.addSpacing(12); self.level_legend.append(value)
        legend.addStretch(); chartrow.addLayout(legend,3); ll.addLayout(chartrow); middle.addWidget(level_card,2)
        usage=card(); ul=QVBoxLayout(usage); ul.setContentsMargins(18,16,18,16); ul.setSpacing(8)
        uh=QHBoxLayout(); uh.addWidget(section_heading("Water level monitoring", "ESP32 water-level readings and recorded trend")); ul.addLayout(uh); self.water_level_chart=WaterLevelChart(); ul.addWidget(self.water_level_chart,1); self.water_level_latest=label("No saved water-level readings are available yet.","muted"); self.water_level_latest.setWordWrap(True); ul.addWidget(self.water_level_latest); middle.addWidget(usage,3)
        root.addLayout(middle,1)
        bottom=QHBoxLayout(); bottom.setSpacing(14)
        alert_card=card(); al=QVBoxLayout(alert_card); al.setContentsMargins(18,16,18,16); ah=QHBoxLayout(); ah.addWidget(section_heading("Latest alerts & device status","Recent ESP32 readings and open incidents")); ah.addStretch(); self.view_all_button=make_button("View all →"); ah.addWidget(self.view_all_button); al.addLayout(ah)
        self.alert_scroll=QScrollArea(); self.alert_scroll.setObjectName("latestAlertScroll"); self.alert_scroll.setWidgetResizable(True); self.alert_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.alert_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        alert_content=QWidget(); self.alert_list=QVBoxLayout(alert_content); self.alert_list.setContentsMargins(2,4,8,4); self.alert_list.setSpacing(12)
        self.alert_scroll.setWidget(alert_content); al.addWidget(self.alert_scroll,1); bottom.addWidget(alert_card,3)
        root.addLayout(bottom,1); self.refresh()

    def refresh(self, include_non_telemetry=True, data=None):
        data=data or {}
        tanks=data["tanks"] if "tanks" in data else self.repo.tanks()
        alerts=data["alerts"] if "alerts" in data else self.repo.alerts()
        communities=data["communities"] if "communities" in data else self.repo.communities()
        level_records=self.repo.water_level_records(120)
        self.water_level_chart.set_records(level_records)
        if level_records:
            self.water_level_latest.setText("\n".join((f"{row['tank']} / {row['device']} · {float(row['percentage']):.1f}% · {float(row['distance']):.1f} cm" if row["distance"] is not None else f"{row['tank']} / {row['device']} · {float(row['percentage']):.1f}% · Distance unavailable")+f" · {display_timestamp(row['timestamp'])}" for row in level_records[:3]))
        else: self.water_level_latest.setText("No saved water-level readings are available yet.")
        self.level_chart.set_tanks(tanks)
        counts=[sum(t.health=="Normal" for t in tanks),sum(t.health in {"Warning","Stale","Sensor Error"} for t in tanks),sum(t.health=="Critical" for t in tanks)]
        self.level_total.setText(f"Total tanks · {len(tanks)}")
        for target,color,count in zip(self.level_legend,("Healthy","Needs attention","Critical"),counts): target.setText(f"{color} · {count}")
        sensors=self.repo.records("sensors") if include_non_telemetry else getattr(self,"_sensor_records",[])
        if include_non_telemetry: self._sensor_records=sensors
        if self._live_received_monotonic is None:
            latest=max((tank for tank in tanks if tank.telemetry_received_at is not None),
                       key=lambda tank:tank.telemetry_received_at,default=None)
            if latest is not None:
                self._show_persisted_telemetry(latest)
        online=sum(len(fields)>4 and fields[4].strip().upper() in {"ACTIVE","ONLINE","NORMAL"} for _,fields in sensors)
        values={"communities":str(len(communities)),"tanks":str(len(tanks)),"sensors":str(len(sensors)),
                "online":str(online),"alerts":str(len(AlertsPage._group_active([a for a in alerts if not a.resolved]))),
                "attention":str(sum(t.health!="Normal" for t in tanks))}
        for widget,key in self._metric_cards: widget.setText(values[key])
        recent_events,_=self.repo.telemetry_events(3,0)
        active_alerts=sorted((a for a in alerts if not a.resolved),key=alert_sort_key,reverse=True)
        signature=(tuple((r.get("timestamp"),r.get("device"),r.get("tank"),r.get("status"),r.get("percentage"),r.get("distance")) for r in recent_events),
            tuple((a.alert_id,a.title,a.tank,a.severity,a.time,a.detail,a.acknowledged,
            a.trigger_telemetry_id,a.latest_telemetry_id) for a in active_alerts[:3]))
        if signature!=self._latest_alert_signature:
            self._latest_alert_signature=signature
            while self.alert_list.count():
                item=self.alert_list.takeAt(0); w=item.widget()
                if w: w.deleteLater()
            self.alert_list.addWidget(label("RECENT DEVICE STATUS","sectionTitle"))
            if not recent_events: self.alert_list.addWidget(label("No ESP32 status readings have been received yet.","muted"))
            for event in recent_events:
                status=str(event.get("status") or "Unavailable").upper()
                color=PALETTE["green"] if status in {"NORMAL","FULL"} else PALETTE["red"] if status in {"CRITICAL","SENSOR_ERROR"} else PALETTE["orange"] if status in {"LOW","DEVICE_STALE"} else PALETTE["muted"]
                percent=event.get("percentage"); distance=event.get("distance")
                percent_text=f"{float(percent):.1f}%" if percent is not None else "Unavailable"
                distance_text=f"{float(distance):.1f} cm" if distance is not None else "Unavailable"
                event_box=QWidget(); event_layout=QVBoxLayout(event_box); event_layout.setContentsMargins(10,8,10,8); event_layout.setSpacing(4)
                event_head=QHBoxLayout(); marker=label("●"); marker.setStyleSheet(f"color:{color};"); event_head.addWidget(marker)
                event_head.addWidget(label({"NORMAL":"Normal reading","LOW":"Needs attention","CRITICAL":"Critical reading","FULL":"Full tank","SENSOR_ERROR":"Sensor error"}.get(status,status.replace("_"," ").title()),"sectionTitle"),1)
                reported=str(event.get("reported_status") or status).upper()
                status_display=status.replace("_"," ") if reported==status else f"ESP32 {reported} · SWIMS {status.replace('_',' ')}"
                event_head.addWidget(label(status_display,"muted")); event_layout.addLayout(event_head)
                event_layout.addWidget(label(f"Tank: {event.get('tank','Unlinked tank')}  ·  Device: {event.get('device','Unavailable')}","muted"))
                event_layout.addWidget(label(f"Water level: {percent_text}  ·  Sensor distance: {distance_text}  ·  {display_timestamp(event.get('timestamp'))}","muted"))
                event_box.setObjectName("latestStatusEntry"); self.alert_list.addWidget(event_box)
            self.alert_list.addWidget(label("OPEN INCIDENTS","sectionTitle"))
            if not active_alerts: self.alert_list.addWidget(label("No active incidents. The network is clear.","muted"))
            for alert in active_alerts[:3]:
                color=PALETTE["red"] if alert.severity=="Critical" else PALETTE["orange"] if alert.severity=="Warning" else PALETTE["blue"]
                entry=QVBoxLayout(); entry.setSpacing(4)
                heading=QHBoxLayout(); dot=label("●"); dot.setStyleSheet(f"color:{color};"); heading.addWidget(dot)
                heading.addWidget(label(humanize_alert_type(alert.title),"sectionTitle"),1)
                state="Acknowledged" if alert.acknowledged else "Active"
                heading.addWidget(label(state,"muted")); entry.addLayout(heading)
                snapshot=alert.latest_payload or alert.trigger_payload
                if snapshot:
                    device=str(snapshot.get("deviceId") or alert.device_id or "Unavailable")
                    distance=snapshot.get("distanceCm")
                    percentage=snapshot.get("levelPercentage")
                    samples=snapshot.get("validSamples")
                    status=str(snapshot.get("status") or "Unavailable").strip().upper()
                    response=QWidget(); response.setObjectName("latestAlertTelemetry")
                    response_layout=QGridLayout(response); response_layout.setContentsMargins(10,8,10,8)
                    response_layout.setHorizontalSpacing(24); response_layout.setVerticalSpacing(7)
                    response_layout.addWidget(label("ESP32 RESPONSE","sectionTitle"),0,0,1,2)
                    response_fields=(
                        ("Device ID",device),
                        ("Distance",f"{float(distance):.1f} cm" if distance is not None else "Unavailable"),
                        ("Tank level",f"{float(percentage):.1f}%" if percentage is not None else "Unavailable"),
                        ("Valid samples",str(samples) if samples is not None else "Unavailable"),
                        ("ESP32 status",status),
                    )
                    for row,(field,value) in enumerate(response_fields,1):
                        field_label=label(field,"muted"); field_label.setWordWrap(True)
                        value_label=label(value,"sectionTitle"); value_label.setWordWrap(True)
                        response_layout.addWidget(field_label,row,0)
                        response_layout.addWidget(value_label,row,1)
                    response_layout.setColumnStretch(1,1)
                    entry.addWidget(response)
                else:
                    device=f"Device: {alert.device_id}  ·  " if alert.device_id else ""
                    missing=label(device+"ESP32 response unavailable for this historical alert.","muted")
                    missing.setWordWrap(True); entry.addWidget(missing)
                triggered=alert.time
                observed=alert.last_observed_at.astimezone().strftime("%Y-%m-%d %H:%M:%S %Z") if alert.last_observed_at else "Unavailable"
                event_info=label(f"{alert.tank}  ·  Triggered: {triggered}  ·  Last observed: {observed}","muted")
                event_info.setWordWrap(True); entry.addWidget(event_info)
                entry_widget=QWidget(); entry_widget.setLayout(entry); entry_widget.setObjectName("latestAlertEntry"); entry_widget.setProperty("alertId",alert.alert_id)
                self.alert_list.addWidget(entry_widget)
            if active_alerts: self.alert_list.addStretch(1)


    def update_live_telemetry(self, payload):
        device=payload.get("deviceId","Unknown device")
        distance,percentage=payload.get("distanceCm"),payload.get("levelPercentage")
        status=normalize_device_status(payload.get("status"))
        distance_text=f"{float(distance):.1f} cm" if distance is not None else "Unavailable"
        percentage_text=f"{float(percentage):.1f}%" if percentage is not None else "Unavailable"
        samples=payload.get("validSamples","—")
        self.live_reading.setText(f"{device}  |  {distance_text}  |  {percentage_text}  |  {status}  |  {samples} valid samples")
        self._live_received_monotonic=time.monotonic()
        tank_code=next((fields[2] for _,fields in getattr(self,"_sensor_records",[]) if fields and fields[0]==device and len(fields)>2),"Unlinked tank")
        received=datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
        self._live_received_text=received; self._live_tank_code=tank_code; self._database_save_text="pending commit"
        self._render_live_details()

    def _show_persisted_telemetry(self,tank):
        received_at=tank.telemetry_received_at
        now=datetime.now(received_at.tzinfo)
        age=max(0,(now-received_at).total_seconds())
        try: freshness=max(1,int(os.environ.get("SWIMS_DEVICE_STALE_SECONDS","60")))
        except ValueError: freshness=60
        state=tank.telemetry_status or "UNKNOWN"
        distance="Unavailable" if tank.telemetry_distance_cm is None else f"{float(tank.telemetry_distance_cm):.1f} cm"
        percentage="Unavailable" if tank.telemetry_level_percentage is None else f"{float(tank.telemetry_level_percentage):.1f}%"
        stale=" · STALE" if age>freshness else ""
        saved=received_at.astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
        self.live_reading.setText(f"Last saved reading · {tank.telemetry_device_id}  |  {distance}  |  {percentage}  |  {state}{stale}")
        self._live_received_text=saved
        self._live_tank_code=tank.name
        self._database_save_text=f"persisted at {saved}"
        self._render_live_details()

    def update_live_persistence(self, saved, error=""):
        if saved:
            stamp=datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
            self._database_save_text=f"committed at {stamp}"
        else:
            self._database_save_text="failed" + (f" · {error}" if error else "")
        self._render_live_details()

    def _render_live_details(self):
        self.live_details.setText(f"Last received: {self._live_received_text}  ·  Tank: {self._live_tank_code}  ·  Database save: {self._database_save_text}")

    def refresh_live_freshness(self):
        if self._live_received_monotonic is None: return
        age=max(0,int(time.monotonic()-self._live_received_monotonic))
        self.live_details.setToolTip(f"Latest telemetry received {age} seconds ago. This is separate from database connection status.")


class TanksPage(QWidget):
    def __init__(self, repo: AssetRepository, changed):
        super().__init__(); self.repo,self.changed=repo,changed; root=QVBoxLayout(self); root.setContentsMargins(0,0,0,0); root.setSpacing(14)
        self._live_telemetry={}
        self.status_options=["ACTIVE","MAINTENANCE"] if isinstance(repo,PostgresRepository) else ["Normal","Warning","Critical"]
        head=QHBoxLayout(); head.addWidget(section_heading("Tank management","Monitor levels, flow and connected equipment.")); head.addStretch(); self.search=QLineEdit(); self.search.setPlaceholderText("⌕  Search tanks..."); self.search.setMaximumWidth(220); self.filter=QComboBox(); self.filter.addItem("All communities"); self.filter.addItems([c.name for c in repo.communities()]); add=make_button("＋  Add tank",True); add.clicked.connect(self.add_tank); head.addWidget(self.search); head.addWidget(self.filter); head.addWidget(add); root.addLayout(head)
        summary=QHBoxLayout()
        self.summary_values=[]
        for text,detail,color in [("0 tanks","Registered network tanks",PALETTE["blue"]),("0% average","Stored tank-volume records",PALETTE["green"]),("0 critical","Immediate follow-up",PALETTE["red"])]:
            f=card(); l=QVBoxLayout(f); l.setContentsMargins(15,12,15,12); v=label(text); v.setStyleSheet(f"font-size:17px;font-weight:700;color:{color};"); l.addWidget(v); l.addWidget(label(detail,"muted")); summary.addWidget(f); self.summary_values.append(v)
        root.addLayout(summary)
        self.table=QTableWidget(0,7); self.table.setHorizontalHeaderLabels(["TANK / COMMUNITY","TANK RECORD / LIVE SENSOR","CAPACITY","FLOW","VALVE","STATUS","ACTIONS"]); self.table.verticalHeader().setVisible(False); self.table.setShowGrid(False); self.table.setAlternatingRowColors(True); self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows); self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers); self.table.setWordWrap(False); self.table.horizontalHeader().setDefaultAlignment(Qt.AlignmentFlag.AlignLeft|Qt.AlignmentFlag.AlignVCenter); self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch); self.table.horizontalHeader().setSectionResizeMode(6,QHeaderView.ResizeMode.Fixed); self.table.horizontalHeader().resizeSection(6,164)
        root.addWidget(self.table,1); self.search.textChanged.connect(self.refresh); self.filter.currentTextChanged.connect(self.refresh); self.refresh()

    def update_live_telemetry(self,payload):
        device_id=str(payload.get("deviceId","")).strip()
        if device_id:
            self._live_telemetry[device_id]={"status":normalize_device_status(payload.get("status")),
                "distance":payload.get("distanceCm"),"percentage":payload.get("levelPercentage"),
                "received_at":datetime.now().astimezone(),"persisted":False}

    @staticmethod
    def _style_level_bar(level_bar):
        dark=bool(QApplication.instance().property("swimsDarkMode")); track="#344958" if dark else "#E9EFF3"
        level_bar.setStyleSheet(f"QProgressBar{{background:{track};border:0;border-radius:3px}} QProgressBar::chunk{{background:{level_bar.property('fillColor')};border-radius:3px}}")

    def refresh(self, all_tanks=None):
        all_tanks=self.repo.tanks() if all_tanks is None else all_tanks
        query=self.search.text().lower(); community=self.filter.currentText(); tanks=[t for t in all_tanks if (not query or query in t.name.lower() or query in t.community.lower()) and (community=="All communities" or t.community==community)]
        sensor_tanks={fields[0]:fields[2] for _,fields in self.repo.records("sensors") if len(fields)>2}
        live_by_tank={t.name:{"status":t.telemetry_status,"distance":t.telemetry_distance_cm,
            "percentage":t.telemetry_level_percentage,"received_at":t.telemetry_received_at,"persisted":True}
            for t in all_tanks if t.telemetry_received_at is not None}
        live_by_tank.update({sensor_tanks[device]:reading for device,reading in self._live_telemetry.items()
                             if device in sensor_tanks})
        try: freshness_seconds=max(1,int(os.environ.get("SWIMS_DEVICE_STALE_SECONDS","60")))
        except ValueError: freshness_seconds=60
        average=round(sum(t.percentage for t in all_tanks)/len(all_tanks)) if all_tanks else 0
        for widget,value in zip(self.summary_values,(f"{len(all_tanks):02d} tanks",f"{average}% average",f"{sum(t.health=='Critical' for t in all_tanks):02d} critical")): widget.setText(value)
        self.table.setRowCount(len(tanks))
        for r,t in enumerate(tanks):
            c=QWidget(); cl=QVBoxLayout(c); cl.setContentsMargins(8,5,8,5); cl.addWidget(label(t.name)); cl.addWidget(label(f"{t.community} · Updated {t.updated}","muted")); self.table.setCellWidget(r,0,c)
            bar=QWidget(); bl=QVBoxLayout(bar); bl.setContentsMargins(8,5,8,5); stored=label(f"Tank record: {t.percentage}%"); stored.setObjectName("storedTankLevel"); stored.setStyleSheet(f"color:{PALETTE['red'] if t.percentage<30 else PALETTE['orange'] if t.percentage<50 else PALETTE['green']};font-weight:700;"); bl.addWidget(stored)
            level_bar=QProgressBar(); level_bar.setObjectName("tankLevelBar"); level_bar.setRange(0,100); level_bar.setValue(round(t.percentage)); level_bar.setTextVisible(False); level_bar.setFixedHeight(7); level_bar.setToolTip(f"Stored tank record: {t.percentage}% capacity"); level_bar.setProperty("fillColor",PALETTE['red'] if t.percentage<30 else PALETTE['orange'] if t.percentage<50 else PALETTE['green']); self._style_level_bar(level_bar)
            bl.addWidget(level_bar)
            live=live_by_tank.get(t.name)
            if live is None:
                live_text="ESP32: no live reading"
            elif live["percentage"] is None:
                live_text=f"ESP32: unavailable · {live['status']}"
            else:
                distance_text=f" · {float(live['distance']):.1f} cm" if live["distance"] is not None else ""
                live_text=f"ESP32: {float(live['percentage']):.1f}%{distance_text} · {live['status']}"
            if live is not None and live.get("persisted") and live.get("received_at") is not None:
                received_at=live["received_at"]
                age=max(0,(datetime.now(received_at.tzinfo)-received_at).total_seconds())
                live_text+=f" · Last saved {received_at.astimezone().strftime('%Y-%m-%d %H:%M:%S %Z')}"
                if age>freshness_seconds: live_text+=" · STALE"
            sensor_level=label(live_text,"muted"); sensor_level.setObjectName("liveSensorReading"); bl.addWidget(sensor_level); self.table.setCellWidget(r,1,bar)
            self.table.setItem(r,2,QTableWidgetItem(f"{format_litres(t.capacity)} L")); self.table.setItem(r,3,QTableWidgetItem(f"{t.flow:g} L/min")); self.table.setItem(r,4,QTableWidgetItem("●  "+t.valve))
            badge=QLabel("  "+t.status.replace("_"," ").title()+"  "); color=PALETTE["green"] if t.health=="Normal" else PALETTE["orange"] if t.health=="Warning" else PALETTE["red"]; badge.setStyleSheet(f"color:{color};background:#18{color[1:]};border-radius:8px;padding:5px;font-weight:600;"); badge.setAlignment(Qt.AlignmentFlag.AlignCenter); self.table.setCellWidget(r,5,badge)
            actions=QWidget(); ar=QHBoxLayout(actions); ar.setContentsMargins(3,4,3,4); ar.setSpacing(5); edit=QPushButton("Edit"); delete=QPushButton("Delete"); edit.setMinimumWidth(56); delete.setMinimumWidth(72); delete.setObjectName("danger"); edit.clicked.connect(lambda checked=False,x=t:self.edit_tank(x)); delete.clicked.connect(lambda checked=False,x=t:self.delete_tank(x)); ar.addWidget(edit); ar.addWidget(delete); self.table.setCellWidget(r,6,actions); self.table.setRowHeight(r,80)

    def add_tank(self):
        dlg=TankDialog(self.repo.communities(),self.status_options)
        if dlg.exec():
            try:
                tank=self.repo.save_tank(dlg.value()); self._show_tank(tank); self.changed()
            except Exception as exc: QMessageBox.warning(self,"Could not save tank",str(exc))
    def edit_tank(self,tank):
        dlg=TankDialog(self.repo.communities(),self.status_options,tank)
        if dlg.exec():
            try:
                tank=self.repo.save_tank(dlg.value()); self._show_tank(tank); self.changed()
            except Exception as exc: QMessageBox.warning(self,"Could not save tank",str(exc))
    def _show_tank(self,tank):
        self.search.blockSignals(True); self.filter.blockSignals(True)
        self.search.clear(); self.filter.setCurrentIndex(0)
        self.search.blockSignals(False); self.filter.blockSignals(False)
        self.refresh()
        for row,current in enumerate(self.repo.tanks()):
            if current.asset_id==tank.asset_id:
                self.table.selectRow(row); self.table.scrollToItem(self.table.item(row,2)); break
    def delete_tank(self,tank):
        if QMessageBox.question(self,"Delete tank",f"Delete {tank.name}? Tanks with linked operational records cannot be deleted.")==QMessageBox.StandardButton.Yes:
            try: self.repo.delete_tank(tank.asset_id); self.refresh(); self.changed()
            except Exception as exc: QMessageBox.critical(self,"Delete failed",str(exc))


class CommunityDialog(QDialog):
    def __init__(self, community: Optional[Community] = None):
        super().__init__(); self.community_id = community.community_id if community else 0
        self.setWindowTitle("Community details"); self.setMinimumWidth(440)
        root=QVBoxLayout(self); root.setContentsMargins(24,22,24,18); root.setSpacing(16)
        root.addWidget(label("Community information","sectionTitle")); form=QFormLayout(); form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow); form.setHorizontalSpacing(18); form.setVerticalSpacing(12)
        self.name=QLineEdit(community.name if community else ""); self.name.setPlaceholderText("e.g. Brookside")
        self.location=QLineEdit(community.location if community else ""); self.location.setPlaceholderText("District or service area")
        self.households=QLineEdit(str(community.households) if community else "0"); self.households.setPlaceholderText("Number of households")
        form.addRow("Community name",self.name); form.addRow("Location",self.location); form.addRow("Households",self.households); root.addLayout(form)
        buttons=QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel|QDialogButtonBox.StandardButton.Save); buttons.accepted.connect(self._validate); buttons.rejected.connect(self.reject); root.addWidget(buttons)
    def _validate(self):
        try:
            if not self.name.text().strip() or not self.location.text().strip(): raise ValueError("Enter a community name and location.")
            if int(self.households.text()) < 0: raise ValueError("Households cannot be negative.")
        except ValueError as exc: QMessageBox.warning(self,"Check community details",str(exc)); return
        self.accept()
    def value(self): return Community(self.community_id,self.name.text().strip(),self.location.text().strip(),0,int(self.households.text()))


class CommunityPage(QWidget):
    def __init__(self, repo: AssetRepository, changed):
        super().__init__(); self.repo,self.changed=repo,changed
        root=QVBoxLayout(self); root.setContentsMargins(0,0,0,0); root.setSpacing(16)
        top=QHBoxLayout(); top.setSpacing(14); top.addWidget(section_heading("Communities","Manage service areas and connected households.")); top.addStretch()
        self.search=QLineEdit(); self.search.setPlaceholderText("Search communities…"); self.search.setMaximumWidth(260); top.addWidget(self.search)
        add=make_button("＋  Add community",True); add.clicked.connect(self.add_community); top.addWidget(add); root.addLayout(top)
        summary=QHBoxLayout(); summary.setSpacing(10); self.summary_values=[]
        for title,caption in (("Communities","Service areas"),("Linked tanks","Across all areas"),("Households","Registered connections")):
            frame=card(); frame.setMinimumHeight(82); box=QVBoxLayout(frame); box.setContentsMargins(14,10,14,10); box.addWidget(label(title,"muted")); value=label("—","summaryValue"); box.addWidget(value); box.addWidget(label(caption,"muted")); summary.addWidget(frame); self.summary_values.append(value)
        root.addLayout(summary)
        frame=card(); layout=QVBoxLayout(frame); layout.setContentsMargins(8,8,8,8)
        self.table=QTableWidget(0,5)
        self.table.setHorizontalHeaderLabels(["COMMUNITY","LOCATION","TANKS","HOUSEHOLDS","ACTIONS"])
        self.table.verticalHeader().setVisible(False)
        self.table.setShowGrid(False)
        self.table.setAlternatingRowColors(True)
        self.table.setWordWrap(False)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.horizontalHeader().setDefaultAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        )
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(4,QHeaderView.ResizeMode.Fixed)
        self.table.horizontalHeader().resizeSection(4,164)
        layout.addWidget(self.table)
        root.addWidget(frame,1)
        self.search.textChanged.connect(self._filter); self.refresh()
    def refresh(self):
        communities=self.repo.communities(); self.table.setRowCount(len(communities))
        for widget,value in zip(self.summary_values,(len(communities),sum(c.tanks for c in communities),sum(c.households for c in communities))): widget.setText(f"{value:,}")
        for row,item in enumerate(communities):
            values=[item.name,item.location,str(item.tanks),f"{item.households:,}"]
            for col,value in enumerate(values): self.table.setItem(row,col,QTableWidgetItem(value))
            cell=QWidget(); cell_layout=QHBoxLayout(cell); cell_layout.setContentsMargins(4,4,4,4); cell_layout.setSpacing(6)
            edit=QPushButton("Edit"); delete=QPushButton("Delete"); edit.setMinimumWidth(56); delete.setMinimumWidth(72); delete.setObjectName("danger"); edit.clicked.connect(lambda checked=False,c=item:self.edit_community(c)); delete.clicked.connect(lambda checked=False,c=item:self.delete_community(c)); cell_layout.addWidget(edit); cell_layout.addWidget(delete); self.table.setCellWidget(row,4,cell); self.table.setRowHeight(row,56)
        self._filter(self.search.text())
    def _filter(self,query):
        query=query.casefold()
        for row in range(self.table.rowCount()):
            visible=any(query in (self.table.item(row,col).text().casefold() if self.table.item(row,col) else "") for col in range(4))
            self.table.setRowHidden(row,bool(query) and not visible)
    def add_community(self):
        dialog=CommunityDialog()
        if dialog.exec()==QDialog.DialogCode.Accepted: self._save(dialog.value())
    def edit_community(self,community):
        dialog=CommunityDialog(community)
        if dialog.exec()==QDialog.DialogCode.Accepted: self._save(dialog.value())
    def _save(self,community):
        try: self.repo.save_community(community); self.refresh(); self.changed()
        except Exception as exc: QMessageBox.critical(self,"Save failed",str(exc))
    def delete_community(self,community):
        if QMessageBox.question(self,"Delete community",f"Delete {community.name}? Reassign or delete its tanks first.")==QMessageBox.StandardButton.Yes:
            try: self.repo.delete_community(community.community_id); self.refresh(); self.changed()
            except Exception as exc: QMessageBox.critical(self,"Delete failed",str(exc))


class GenericRecordDialog(QDialog):
    """Consistent validated form used by database-backed operations lists."""
    def __init__(self, title: str, headers: tuple[str, ...], values: Optional[list[str]] = None,
                 required_fields: tuple[int, ...] = (), choices: Optional[dict[int,list[str]]] = None):
        super().__init__(); self.setWindowTitle(title); self.setMinimumWidth(440)
        self.fields: list[QWidget] = []; self.required_fields=required_fields; choices=choices or {}
        root=QVBoxLayout(self); root.setContentsMargins(24,22,24,18); root.setSpacing(16)
        root.addWidget(label(title,"sectionTitle")); form=QFormLayout(); form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow); form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft|Qt.AlignmentFlag.AlignVCenter); form.setHorizontalSpacing(18); form.setVerticalSpacing(12)
        for index, header in enumerate(headers):
            current=values[index] if values and index<len(values) else ""
            if index in choices:
                field=QComboBox(); field.setMinimumWidth(250); field.addItems(choices[index]); field.setCurrentText(current)
                if current and field.currentText()!=current: field.addItem(current); field.setCurrentText(current)
            else:
                field=QLineEdit(current); field.setMinimumWidth(250)
                hint="YYYY-MM-DD" if "date" in header.lower() else "Optional; leave blank until a real reading arrives (e.g. 84 %)" if "reading" in header.lower() else f"Enter {header.lower()}"
                field.setPlaceholderText(hint)
            form.addRow(header,field); self.fields.append(field)
        root.addLayout(form); buttons=QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel|QDialogButtonBox.StandardButton.Save)
        buttons.accepted.connect(self._validate); buttons.rejected.connect(self.reject); root.addWidget(buttons)
    def _validate(self):
        if any(index>=len(self.fields) or not self._text(self.fields[index]).strip() for index in self.required_fields):
            QMessageBox.warning(self,"Required fields", "Complete all required fields before saving this record."); return
        self.accept()
    @staticmethod
    def _text(field: QWidget) -> str:
        return field.currentText() if isinstance(field,QComboBox) else field.text()
    def value(self) -> list[str]: return [self._text(field).strip() for field in self.fields]


class SettingsPage(QWidget):
    def __init__(self, theme_changed, username: str, logout):
        super().__init__(); root=QVBoxLayout(self); root.setContentsMargins(0,0,0,0); root.setSpacing(16)
        root.addWidget(section_heading("Profile & settings","Manage your operator account and application preferences."))
        account=card(); al=QVBoxLayout(account); al.setContentsMargins(20,18,20,18); al.addWidget(label("Operator profile","sectionTitle")); al.addWidget(label(f"{username} · System operator")); al.addWidget(label(f"{username.lower()}@swims.local","muted")); root.addWidget(account)
        prefs=card(); pl=QVBoxLayout(prefs); pl.setContentsMargins(20,18,20,18); pl.addWidget(label("Preferences","sectionTitle")); self.dark=QCheckBox("Use dark appearance"); self.dark.toggled.connect(theme_changed); pl.addWidget(self.dark); notifications=QCheckBox("Receive critical alert notifications"); notifications.setChecked(True); pl.addWidget(notifications); root.addWidget(prefs)
        self.logout_button=make_button("Log out"); self.logout_button.setObjectName("danger"); self.logout_button.clicked.connect(logout); root.addWidget(self.logout_button,0,Qt.AlignmentFlag.AlignLeft); root.addStretch()


class ReportsPage(QWidget):
    def __init__(self, repo: AssetRepository):
        super().__init__(); self.repo=repo; root=QVBoxLayout(self); root.setContentsMargins(0,0,0,0); root.setSpacing(16)
        heading=QHBoxLayout(); heading.addWidget(section_heading("Reports & exports","Build clear reports from your saved water operations data.")); heading.addStretch(); root.addLayout(heading)
        self.summary_values=[]; summary=QHBoxLayout(); summary.setSpacing(12)
        for title,color in [("Tanks",PALETTE["blue"]),("Transactions",PALETTE["aqua"]),("Open alerts",PALETTE["red"]),("Maintenance tasks",PALETTE["orange"])]:
            frame=card(); layout=QVBoxLayout(frame); layout.setContentsMargins(16,12,16,12); layout.addWidget(label(title,"muted")); value=label("0"); value.setStyleSheet(f"font-size:24px;font-weight:700;color:{color};"); layout.addWidget(value); summary.addWidget(frame); self.summary_values.append(value)
        root.addLayout(summary)
        root.addWidget(section_heading("Available reports","Choose PDF for a print-ready summary or Excel for data analysis."))
        self.grid=QGridLayout(); self.grid.setHorizontalSpacing(14); self.grid.setVerticalSpacing(14); root.addLayout(self.grid,1)
        self.report_rows=[
            ("Water usage","Transaction volumes, types, and timestamps","usage","↕"),
            ("Tank status","Water levels, capacity, valves, and sensor flow","tanks","◉"),
            ("Alerts & incidents","Alert messages, priority, and resolution state","alerts","!"),
            ("Maintenance history","Field tasks, technicians, dates, and notes","maintenance","⚙"),
        ]
        self.report_counts={}
        for index,(title,description,category,icon_text) in enumerate(self.report_rows):
            frame=card(); box=QVBoxLayout(frame); box.setContentsMargins(18,16,18,16); box.setSpacing(10)
            head=QHBoxLayout(); icon=label(icon_text); icon.setAlignment(Qt.AlignmentFlag.AlignCenter); icon.setFixedSize(38,38); icon.setStyleSheet("background:#EAF7FB;color:#1687D9;border-radius:11px;font-size:18px;font-weight:700;"); head.addWidget(icon); head.addWidget(label(title,"sectionTitle"),1); box.addLayout(head)
            detail=label(description,"muted"); detail.setWordWrap(True); detail.setMinimumHeight(38); box.addWidget(detail)
            foot=QHBoxLayout(); count=label("0 records","muted"); foot.addWidget(count); foot.addStretch()
            for format_name in ("PDF","Excel"):
                button=make_button(format_name); button.clicked.connect(lambda checked=False,c=category,f=format_name:self.export(c,f)); foot.addWidget(button)
            box.addLayout(foot); self.grid.addWidget(frame,index//2,index%2); self.report_counts[category]=count
        self.refresh()
    def _data_for(self,category):
        if category=="usage":
            return RECORD_SCHEMAS["transactions"],[fields for _,fields in self.repo.records("transactions")],"water_usage"
        if category=="maintenance":
            return RECORD_SCHEMAS["maintenance"],[fields for _,fields in self.repo.records("maintenance")],"maintenance"
        if category=="tanks":
            headers=("Tank code","Community","Capacity (L)","Current level (L)","Percentage","Flow (L/min)","Valve","Status")
            rows=[[tank.name,tank.community,tank.capacity,tank.level,tank.percentage,tank.flow,tank.valve,tank.status] for tank in self.repo.tanks()]
            return headers,rows,"tank_status"
        headers=("Alert","Tank","Severity","Time","Details","Resolved")
        rows=[[alert.title,alert.tank,alert.severity,alert.time,alert.detail,"Yes" if alert.resolved else "No"] for alert in self.repo.alerts()]
        return headers,rows,"alerts"
    def refresh(self):
        tanks=self.repo.tanks(); transactions=self.repo.records("transactions"); alerts=self.repo.alerts(); maintenance=self.repo.records("maintenance")
        counts=(len(tanks),len(transactions),sum(not alert.resolved for alert in alerts),len(maintenance))
        for widget,value in zip(self.summary_values,counts): widget.setText(str(value))
        for _,_,category,_ in self.report_rows:
            _,rows,_=self._data_for(category); self.report_counts[category].setText(f"{len(rows)} record"+("s" if len(rows)!=1 else ""))
    def export(self,category,format_name):
        headers,rows,name=self._data_for(category)
        if format_name=="Excel":
            path,_=QFileDialog.getSaveFileName(self,"Export Excel report",f"swims_{name}.xlsx","Excel workbook (*.xlsx)")
            if not path: return
            if not path.lower().endswith(".xlsx"): path+=".xlsx"
            try:
                from openpyxl import Workbook
                from openpyxl.styles import Alignment,Font,PatternFill
                workbook=Workbook(); sheet=workbook.active; sheet.title=name[:31]
                sheet.append([next(title for title,_,key,_ in self.report_rows if key==category)]); sheet.merge_cells(start_row=1,start_column=1,end_row=1,end_column=len(headers))
                sheet["A1"].font=Font(bold=True,size=16,color="102A43"); sheet.append(list(headers))
                for cell in sheet[2]: cell.font=Font(bold=True,color="FFFFFF"); cell.fill=PatternFill("solid",fgColor="1687D9"); cell.alignment=Alignment(vertical="center")
                for row in rows: sheet.append(list(row))
                sheet.freeze_panes="A3"; sheet.auto_filter.ref=sheet.dimensions
                from openpyxl.utils import get_column_letter
                for index,header in enumerate(headers,1):
                    values=[str(header),*(str(row[index-1] or "") for row in rows)]
                    sheet.column_dimensions[get_column_letter(index)].width=min(42,max(14,max(map(len,values))+2))
                workbook.save(path)
            except Exception as exc: QMessageBox.critical(self,"Excel export failed",f"{exc}\n\nInstall dependencies with: py -m pip install -r requirements.txt"); return
        else:
            path,_=QFileDialog.getSaveFileName(self,"Export PDF report",f"swims_{name}.pdf","PDF document (*.pdf)")
            if not path: return
            if not path.lower().endswith(".pdf"): path+=".pdf"
            try:
                from reportlab.lib import colors
                from reportlab.lib.enums import TA_LEFT
                from reportlab.lib.pagesizes import A4,landscape
                from reportlab.lib.styles import ParagraphStyle,getSampleStyleSheet
                from reportlab.lib.units import mm
                from reportlab.platypus import Paragraph,SimpleDocTemplate,Spacer,Table,TableStyle
                title=next(title for title,_,key,_ in self.report_rows if key==category)
                doc=SimpleDocTemplate(path,pagesize=landscape(A4),rightMargin=15*mm,leftMargin=15*mm,topMargin=15*mm,bottomMargin=15*mm)
                styles=getSampleStyleSheet(); story=[Paragraph("SWIMS · "+escape(title),styles["Title"]),Paragraph("Smart Water Infrastructure Management System · Generated "+datetime.now().strftime("%Y-%m-%d %H:%M"),styles["Normal"]),Spacer(1,8*mm)]
                body=ParagraphStyle("SWIMSBody",parent=styles["BodyText"],fontSize=8,leading=11,alignment=TA_LEFT)
                table_data=[[Paragraph(escape(str(value)),body) for value in headers]]+[[Paragraph(escape(str(value)),body) for value in row] for row in rows]
                table=Table(table_data,repeatRows=1,hAlign="LEFT")
                table.setStyle(TableStyle([("BACKGROUND",(0,0),(-1,0),colors.HexColor("#102A43")),("TEXTCOLOR",(0,0),(-1,0),colors.white),("FONTNAME",(0,0),(-1,0),"Helvetica-Bold"),("GRID",(0,0),(-1,-1),0.35,colors.HexColor("#D9E3EA")),("ROWBACKGROUNDS",(0,1),(-1,-1),[colors.white,colors.HexColor("#F3F8FB")]),("VALIGN",(0,0),(-1,-1),"TOP"),("LEFTPADDING",(0,0),(-1,-1),7),("RIGHTPADDING",(0,0),(-1,-1),7),("TOPPADDING",(0,0),(-1,-1),6),("BOTTOMPADDING",(0,0),(-1,-1),6)]))
                story.append(table); doc.build(story)
            except Exception as exc: QMessageBox.critical(self,"PDF export failed",f"{exc}\n\nInstall dependencies with: py -m pip install -r requirements.txt"); return
        QMessageBox.information(self,"Export complete",f"Report saved to:\n{path}")


class GenericPage(QWidget):
    """Searchable CRUD table backed by the selected repository category."""
    def __init__(self, repo: AssetRepository, category: str, title: str, description: str,
                 headers: tuple[str, ...]):
        super().__init__(); self.repo,self.category,self.title,self.headers=repo,category,title,headers
        root=QVBoxLayout(self); root.setContentsMargins(0,0,0,0); root.setSpacing(16)
        top=QHBoxLayout(); top.setSpacing(14); top.addWidget(section_heading(title,description)); top.addStretch()
        self.search=QLineEdit(); self.search.setPlaceholderText(f"Search {title.lower()}…"); self.search.setMaximumWidth(260); self.search.setClearButtonEnabled(True)
        add=make_button("＋  Add record",True); add.clicked.connect(self.add_record)
        export=make_button("Export CSV"); export.clicked.connect(self.export_csv)
        top.addWidget(self.search); top.addWidget(export); top.addWidget(add); root.addLayout(top)
        self.summary=QHBoxLayout(); self.summary.setSpacing(10); self.summary_values=[]
        summary_specs={
            "sensors":(("Registered devices","Active devices","Faulted devices"),("All registered sensors","Connected and reporting","Requiring inspection")),
            "transactions":(("Transactions","Recorded volume","Usage records"),("All saved entries","Litres across records","Consumption activity")),
            "equipment":(("Equipment assets","Operational","Needs service"),("Registered inventory","Ready for use","Maintenance or fault status")),
            "valves":(("Valves","Open","Closed or faulted"),("Registered infrastructure","Currently open","Require review")),
            "maintenance":(("Work orders","Scheduled","In progress / completed"),("Maintenance history","Upcoming work","Tracked work")),
            "technicians":(("Technicians","Assigned","Unassigned"),("Registered team","With recorded work","No linked work orders")),
        }
        titles,details=summary_specs.get(category,(("Records","Current entries","Status overview"),("Saved in SWIMS","Available for review","Based on saved data")))
        self.summary_titles=titles
        for title_text,detail_text in zip(titles,details):
            frame=card(); frame.setMinimumHeight(82); box=QVBoxLayout(frame); box.setContentsMargins(14,10,14,10); box.addWidget(label(title_text,"muted")); value=label("—","summaryValue"); box.addWidget(value); box.addWidget(label(detail_text,"muted")); self.summary.addWidget(frame); self.summary_values.append(value)
        root.addLayout(self.summary)
        filter_row=QHBoxLayout(); status_index={"sensors":4,"equipment":3,"valves":2,"maintenance":3,"transactions":1}.get(category)
        self.status_filter=QComboBox() if status_index is not None else None
        if self.status_filter:
            filter_row.addWidget(label("Filter by type" if category=="transactions" else "Filter by status","muted")); self.status_filter.addItem("All types" if category=="transactions" else "All statuses"); filter_row.addWidget(self.status_filter); self.status_filter.currentIndexChanged.connect(self._filter)
            filter_row.addStretch(); root.addLayout(filter_row)
        self.card_categories={"sensors","equipment","valves","maintenance","technicians"}
        self.table=None; self.card_items=[]
        if category in self.card_categories:
            self.records_scroll=QScrollArea(); self.records_scroll.setWidgetResizable(True); self.records_scroll.setFrameShape(QFrame.Shape.NoFrame); self.records_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            self.records_host=QWidget(); self.records_host.setObjectName("pageCanvas"); self.records_grid=QGridLayout(self.records_host); self.records_grid.setContentsMargins(2,2,8,8); self.records_grid.setHorizontalSpacing(12); self.records_grid.setVerticalSpacing(12); self.records_grid.setAlignment(Qt.AlignmentFlag.AlignTop|Qt.AlignmentFlag.AlignLeft); self.records_scroll.setWidget(self.records_host); root.addWidget(self.records_scroll,1)
        else:
            table_card=card(); card_layout=QVBoxLayout(table_card); card_layout.setContentsMargins(8,8,8,8)
            self.table=QTableWidget(0,len(headers)+1); self.table.setHorizontalHeaderLabels([*headers,"ACTIONS"])
            self.table.verticalHeader().setVisible(False); self.table.setShowGrid(False); self.table.setAlternatingRowColors(True); self.table.setWordWrap(False); self.table.horizontalHeader().setDefaultAlignment(Qt.AlignmentFlag.AlignLeft|Qt.AlignmentFlag.AlignVCenter)
            self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows); self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
            self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
            self.table.horizontalHeader().setSectionResizeMode(len(headers),QHeaderView.ResizeMode.Fixed); self.table.horizontalHeader().resizeSection(len(headers),164)
            card_layout.addWidget(self.table); root.addWidget(table_card,1)
        self.search.textChanged.connect(self._filter); self.refresh()
    def refresh(self):
        rows=self.repo.records(self.category)
        self._refresh_summary(rows)
        if self.status_filter:
            all_value="All types" if self.category=="transactions" else "All statuses"
            current=self.status_filter.currentText(); values=sorted({fields[status_index] for _,fields in rows if len(fields)>status_index and fields[status_index].strip()})
            self.status_filter.blockSignals(True); self.status_filter.clear(); self.status_filter.addItem(all_value); self.status_filter.addItems(values); self.status_filter.setCurrentText(current if current in values else all_value); self.status_filter.blockSignals(False)
        if self.table is None:
            self._refresh_cards(rows)
            self._filter(self.search.text())
            return
        self.table.setRowCount(len(rows))
        for row,(record_id,fields) in enumerate(rows):
            for column,value in enumerate(fields):
                item=QTableWidgetItem(str(value)); item.setData(Qt.ItemDataRole.UserRole,record_id); self.table.setItem(row,column,item)
            actions=self._record_actions(record_id,fields)
            self.table.setCellWidget(row,len(self.headers),actions); self.table.setRowHeight(row,56)
        self._filter(self.search.text())

    def _record_actions(self,record_id,fields):
        actions=QWidget(); actions.setObjectName("tableActions"); actions_layout=QHBoxLayout(actions); actions_layout.setContentsMargins(3,4,3,4); actions_layout.setSpacing(5)
        edit=QPushButton("Edit"); delete=QPushButton("Delete"); edit.setMinimumWidth(56); delete.setMinimumWidth(72); delete.setObjectName("danger"); edit.clicked.connect(lambda checked=False,i=record_id,f=list(fields):self.edit_record(i,f)); delete.clicked.connect(lambda checked=False,i=record_id:self.delete_record(i)); actions_layout.addWidget(edit); actions_layout.addWidget(delete)
        return actions

    def _refresh_cards(self,rows):
        while self.records_grid.count():
            item=self.records_grid.takeAt(0)
            if item.widget(): item.widget().hide(); item.widget().deleteLater()
        self.card_items=[]
        maintenance=self.repo.records("maintenance") if self.category=="technicians" else []
        if not rows:
            empty=card(); empty.setMinimumHeight(120); empty_box=QVBoxLayout(empty); empty_box.addWidget(label(f"No {self.title.lower()} records yet","sectionTitle")); empty_box.addWidget(label("Use the action above to add the first record.","muted")); self.records_grid.addWidget(empty,0,0); self.card_items.append((empty,"","")); return
        for record_id,fields in rows:
            frame=card(); frame.setMinimumHeight(168); frame.setSizePolicy(QSizePolicy.Policy.Expanding,QSizePolicy.Policy.Fixed)
            box=QVBoxLayout(frame); box.setContentsMargins(17,15,17,15); box.setSpacing(8)
            heading=QHBoxLayout(); heading.setSpacing(10); status_index={"sensors":4,"equipment":3,"valves":2,"maintenance":3}.get(self.category)
            title=fields[0] if fields else "Record"
            if self.category=="technicians":
                full_name=" ".join(fields[:2]).strip(); title=full_name or title
                initials="".join(part[0] for part in full_name.split()[:2]).upper() or "T"
                avatar=label(initials); avatar.setAlignment(Qt.AlignmentFlag.AlignCenter); avatar.setFixedSize(40,40); avatar.setStyleSheet("background:#DDF3F4;color:#087E8B;border-radius:20px;font-size:13px;font-weight:700;"); heading.addWidget(avatar)
            else:
                icon_text={"sensors":"◉","equipment":"▣","valves":"↔","maintenance":"⚒"}.get(self.category,"•")
                icon=label(icon_text); icon.setAlignment(Qt.AlignmentFlag.AlignCenter); icon.setFixedSize(36,36); icon.setStyleSheet("background:#EAF4FA;color:#1687D9;border-radius:11px;font-size:16px;font-weight:700;"); heading.addWidget(icon)
            title_label=label(title,"sectionTitle"); title_label.setWordWrap(True); heading.addWidget(title_label,1)
            state=fields[status_index].strip() if status_index is not None and len(fields)>status_index else ""
            if state:
                normalized=state.casefold(); state_color=PALETTE["green"] if normalized in {"active","online","open","operational","completed"} else PALETTE["red"] if any(word in normalized for word in ("fault","critical","overdue")) else PALETTE["orange"]
                badge=label(state.replace("_"," ").title()); badge.setAlignment(Qt.AlignmentFlag.AlignCenter); badge.setStyleSheet(f"color:{state_color};background:#18{state_color[1:]};border-radius:8px;padding:6px 8px;font-size:10px;font-weight:700;"); heading.addWidget(badge)
            box.addLayout(heading)
            details=QVBoxLayout(); details.setSpacing(4)
            if self.category=="sensors":
                details.addWidget(label(f"{fields[1]}  ·  {fields[2]}","muted"))
                reading=fields[3].strip() or "No readings recorded yet"
                details.addWidget(label(reading,"muted"))
            elif self.category=="equipment":
                details.addWidget(label(fields[1],"muted")); details.addWidget(label(f"Tank  ·  {fields[2]}","muted")); details.addWidget(label(f"Installed  ·  {fields[4]}","muted"))
            elif self.category=="valves":
                details.addWidget(label(f"Tank  ·  {fields[1]}","muted")); details.addWidget(label(f"Installed  ·  {fields[3]}","muted"))
            elif self.category=="maintenance":
                details.addWidget(label(f"{fields[0]}  ·  {fields[1]}","muted")); details.addWidget(label(f"Technician  ·  {fields[2]}","muted")); details.addWidget(label(f"Scheduled  ·  {fields[4]}","muted"))
                if len(fields)>5 and fields[5].strip():
                    notes=label(fields[5],"muted"); notes.setWordWrap(True); details.addWidget(notes)
            else:
                assigned=sum(len(row)>2 and row[2].strip().casefold()==title.casefold() for _,row in maintenance)
                details.addWidget(label(f"{fields[4] or 'Specialization not recorded'}","muted")); details.addWidget(label(f"Phone  ·  {fields[2]}","muted")); details.addWidget(label(f"Email  ·  {fields[3]}","muted")); details.addWidget(label(f"{assigned} linked work order"+("s" if assigned!=1 else ""),"muted"))
            box.addLayout(details,1)
            actions=self._record_actions(record_id,fields); box.addWidget(actions,0,Qt.AlignmentFlag.AlignRight)
            searchable=" ".join(str(value) for value in fields).casefold()
            self.card_items.append((frame,searchable,state.casefold()))
        self._layout_cards()

    def _layout_cards(self):
        columns=2 if self.records_scroll.viewport().width()>=860 else 1
        while self.records_grid.count(): self.records_grid.takeAt(0)
        for index,(frame,_,_) in enumerate(self.card_items): self.records_grid.addWidget(frame,index//columns,index%columns)
        for column in range(2): self.records_grid.setColumnStretch(column,1 if column<columns else 0)

    def resizeEvent(self,event):
        if self.table is None and hasattr(self,"records_scroll"): self._layout_cards()
        super().resizeEvent(event)
    def _filter(self,query):
        query=query.casefold() if isinstance(query,str) else self.search.text().casefold()
        selected=self.status_filter.currentText() if self.status_filter else ("All types" if self.category=="transactions" else "All statuses")
        status_index={"sensors":4,"equipment":3,"valves":2,"maintenance":3,"transactions":1}.get(self.category)
        if self.table is None:
            for frame,searchable,status in self.card_items:
                frame.setVisible((not query or query in searchable) and (selected in {"All statuses","All types"} or selected.casefold()==status))
            return
        for row in range(self.table.rowCount()):
            match=any(query in (self.table.item(row,col).text().casefold() if self.table.item(row,col) else "") for col in range(len(self.headers)))
            status_match=selected in {"All statuses","All types"} or status_index is None or (self.table.item(row,status_index) is not None and self.table.item(row,status_index).text()==selected)
            self.table.setRowHidden(row,not match or not status_match)

    def _refresh_summary(self,rows):
        records=[fields for _,fields in rows]
        if self.category=="sensors":
            active=sum(len(row)>4 and row[4].strip().upper() in {"ACTIVE","ONLINE","NORMAL"} for row in records)
            issue=sum(len(row)>4 and row[4].strip().upper() in {"FAULT","STALE","OFFLINE","INACTIVE"} for row in records)
            values=(len(records),active,issue)
        elif self.category=="transactions":
            total=0.0
            for row in records:
                try: total+=float(row[2])
                except (ValueError,IndexError): pass
            values=(len(records),f"{total:,.0f} L",sum(len(row)>1 and row[1].strip().upper()=="USAGE" for row in records))
        elif self.category=="equipment":
            states=[row[3].strip().upper() if len(row)>3 else "" for row in records]
            values=(len(records),sum(state in {"ACTIVE","OPERATIONAL","AVAILABLE"} for state in states),sum(state in {"FAULT","FAULTY","MAINTENANCE","SERVICE"} for state in states))
        elif self.category=="valves":
            states=[row[2].strip().upper() if len(row)>2 else "" for row in records]
            values=(len(records),sum(state=="OPEN" for state in states),sum(state in {"CLOSED","FAULT","FAULTY"} for state in states))
        elif self.category=="maintenance":
            states=[row[3].strip().casefold() if len(row)>3 else "" for row in records]
            values=(len(records),sum("schedul" in state or "pending" in state for state in states),sum("progress" in state or "complet" in state for state in states))
        elif self.category=="technicians":
            assigned={row[2].strip().casefold() for _,row in self.repo.records("maintenance") if len(row)>2 and row[2].strip()}
            team={f"{row[0]} {row[1]}".strip().casefold() for row in records if len(row)>1}
            values=(len(records),len(team&assigned),len(team-assigned))
        else: values=(len(records),len(records),"—")
        for widget,value in zip(self.summary_values,values): widget.setText(str(value))
    def add_record(self):
        dialog=GenericRecordDialog(f"Add {self.title.rstrip('s').lower()}",self.headers,required_fields=REQUIRED_RECORD_FIELDS[self.category],choices=self._choices())
        if dialog.exec()==QDialog.DialogCode.Accepted:
            self._save(0,dialog.value())
    def edit_record(self,record_id,values):
        dialog=GenericRecordDialog(f"Edit {self.title.rstrip('s').lower()}",self.headers,values,REQUIRED_RECORD_FIELDS[self.category],self._choices())
        if dialog.exec()==QDialog.DialogCode.Accepted: self._save(record_id,dialog.value())
    def _choices(self):
        tanks=[tank.name for tank in self.repo.tanks()]
        if self.category=="sensors": return {2:tanks,4:["ACTIVE","INACTIVE","FAULT"]}
        if self.category=="equipment": return {2:tanks,3:["OPERATIONAL","MAINTENANCE","FAULTY"]}
        if self.category=="transactions": return {0:tanks,1:["INFLOW","USAGE"]}
        if self.category=="valves": return {1:tanks,2:["OPEN","CLOSED","FAULT"]}
        if self.category=="maintenance":
            equipment=[fields[0] for _,fields in self.repo.records("equipment")]
            technicians=[f"{fields[0]} {fields[1]}" for _,fields in self.repo.records("technicians")]
            return {1:equipment,2:technicians,3:["Scheduled","In Progress","Completed"]}
        return {}
    def _save(self,record_id,values):
        try: self.repo.save_record(self.category,record_id,values); self.refresh()
        except Exception as exc: QMessageBox.critical(self,"Save failed",str(exc))
    def delete_record(self,record_id):
        if QMessageBox.question(self,"Delete record","Delete this record permanently?")==QMessageBox.StandardButton.Yes:
            try: self.repo.delete_record(self.category,record_id); self.refresh()
            except Exception as exc: QMessageBox.critical(self,"Delete failed",str(exc))
    def export_csv(self):
        import csv
        path,_=QFileDialog.getSaveFileName(self,"Export records",f"swims_{self.category}.csv","CSV files (*.csv)")
        if not path: return
        try:
            with open(path,"w",newline="",encoding="utf-8-sig") as output:
                writer=csv.writer(output); writer.writerow(self.headers)
                for _,fields in self.repo.records(self.category): writer.writerow(fields)
            QMessageBox.information(self,"Export complete",f"Saved {self.title.lower()} to:\n{path}")
        except OSError as exc: QMessageBox.critical(self,"Export failed",str(exc))


class AlertDetailsDialog(QDialog):
    def __init__(self, alert: Alert, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Alert details")
        self.resize(680,720)
        root=QVBoxLayout(self)
        scroll=QScrollArea(); scroll.setWidgetResizable(True); scroll.setFrameShape(QFrame.Shape.NoFrame)
        content=QWidget(); layout=QVBoxLayout(content); layout.setContentsMargins(8,8,12,8); layout.setSpacing(12)
        layout.addWidget(label("ALERT DETAILS","sectionTitle"))
        fields=QFormLayout(); fields.setHorizontalSpacing(18); fields.setVerticalSpacing(7)
        lifecycle="Resolved" if alert.resolved else "Acknowledged" if alert.acknowledged else "Active"
        for name,value in (("Alert",humanize_alert_type(alert.title)),("Alert type",humanize_alert_type(alert.alert_type or alert.title)),
            ("Severity",alert.severity),("Status",lifecycle),("Tank",alert.tank),
            ("Device",alert.device_id or "Unavailable"),("First triggered",alert.time),
            ("Last observed",display_timestamp(alert.last_observed_at)),
            ("Resolved at",display_timestamp(alert.resolved_at) if alert.resolved_at else "Not resolved"),
            ("Trigger telemetry record",str(alert.trigger_telemetry_id) if alert.trigger_telemetry_id is not None else "Unavailable for this historical alert"),
            ("Latest telemetry record",str(alert.latest_telemetry_id) if alert.latest_telemetry_id is not None else "Unavailable")):
            fields.addRow(f"{name}:",label(str(value),"muted"))
        layout.addLayout(fields)
        def add_snapshot(title,payload):
            layout.addWidget(label(title.upper(),"sectionTitle"))
            if not payload:
                layout.addWidget(label("Telemetry payload unavailable for this historical record.","muted"))
                return
            snapshot_fields=QFormLayout(); snapshot_fields.setHorizontalSpacing(18); snapshot_fields.setVerticalSpacing(5)
            device=payload.get("deviceId") or alert.device_id or "Unavailable"
            distance=payload.get("distanceCm")
            percentage=payload.get("levelPercentage")
            samples=payload.get("validSamples")
            state=str(payload.get("status") or "Unavailable").strip().upper()
            for name,value in (("Device ID",device),
                ("Distance",f"{float(distance):.1f} cm" if distance is not None else "Unavailable"),
                ("Tank level",f"{float(percentage):.1f}%" if percentage is not None else "Unavailable"),
                ("Valid samples",samples if samples is not None else "Unavailable"),
                ("ESP32 status",state)):
                snapshot_fields.addRow(f"{name}:",label(str(value),"muted"))
            layout.addLayout(snapshot_fields)
            toggle=QPushButton(f"Show {title.lower()} JSON")
            payload_view=QPlainTextEdit(); payload_view.setObjectName("telemetryPayload"); payload_view.setReadOnly(True); payload_view.setMaximumHeight(170)
            payload_view.setFont(QFont("Consolas",9))
            payload_view.setPlainText(json.dumps(payload,ensure_ascii=False,indent=2,default=str))
            payload_view.setVisible(False)
            toggle.clicked.connect(lambda checked=False,view=payload_view,button=toggle:
                                   (view.setVisible(not view.isVisible()),button.setText(
                                       f"Hide {title.lower()} JSON" if view.isVisible() else f"Show {title.lower()} JSON")))
            layout.addWidget(toggle); layout.addWidget(payload_view)

        add_snapshot("Triggering telemetry snapshot",alert.trigger_payload)
        add_snapshot("Latest observed telemetry snapshot",alert.latest_payload)
        scroll.setWidget(content); root.addWidget(scroll,1)
        close=QPushButton("Close"); close.clicked.connect(self.accept); root.addWidget(close,0,Qt.AlignmentFlag.AlignRight)


class AlertsPage(QWidget):
    def __init__(self, repo: AssetRepository, changed=None):
        super().__init__(); self.repo=repo; self.changed=changed
        root=QVBoxLayout(self); root.setContentsMargins(0,0,0,0); root.setSpacing(14)
        root.addWidget(section_heading("Alerts & incidents","Browse telemetry status history alongside active and resolved incidents."))
        summary=QHBoxLayout(); summary.setSpacing(10); self.summary_values={}
        for key,title,color in (("active","Active incidents",PALETTE["blue"]),("history","Total records",PALETTE["muted"])):
            frame=card(); frame.setMinimumHeight(82); box=QVBoxLayout(frame); box.setContentsMargins(14,10,14,10)
            box.addWidget(label(title,"muted")); value=label("—","summaryValue"); value.setProperty("tone",key); box.addWidget(value); summary.addWidget(frame); self.summary_values[key]=value
        root.addLayout(summary)
        filters=QHBoxLayout(); filters.setSpacing(10)
        self.status_filter=QComboBox(); self.status_filter.addItems(["All Events","Active incidents","Normal","Critical","Needs Attention","Resolved","Resolved history","All incidents","Sensor errors"])
        self.status_filter.currentIndexChanged.connect(self._filter_changed)
        self.alert_search=QLineEdit(); self.alert_search.setPlaceholderText("Search incident, tank or device…"); self.alert_search.setClearButtonEnabled(True); self.alert_search.textChanged.connect(self._filter_changed)
        filters.addWidget(self.status_filter); filters.addWidget(self.alert_search,1); root.addLayout(filters)
        self.table=QTableWidget(0,5); self.table.setObjectName("incidentTable")
        self.table.setHorizontalHeaderLabels(["INCIDENT","ESP32 RESPONSE","FIRST OCCURRED","STATE","ACTION"])
        self.table.verticalHeader().setVisible(False); self.table.setShowGrid(False); self.table.setAlternatingRowColors(True)
        self.table.setWordWrap(True); self.table.setTextElideMode(Qt.TextElideMode.ElideRight); self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows); self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        header=self.table.horizontalHeader(); header.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft|Qt.AlignmentFlag.AlignVCenter)
        header.setSectionResizeMode(QHeaderView.ResizeMode.Stretch); header.setSectionResizeMode(4,QHeaderView.ResizeMode.Fixed); header.resizeSection(4,104)
        header.setSectionResizeMode(2,QHeaderView.ResizeMode.ResizeToContents)
        self.table.cellDoubleClicked.connect(self._open_details_for_row); self._row_alerts={}
        root.addWidget(self.table,1); self._last_table_signature=None; self._event_offset=0
        paging=QHBoxLayout(); self.event_page_label=label("","muted"); paging.addWidget(self.event_page_label); paging.addStretch(); self.previous_page=QPushButton("Previous"); self.next_page=QPushButton("Next"); self.previous_page.clicked.connect(lambda:self._change_event_page(-1)); self.next_page.clicked.connect(lambda:self._change_event_page(1)); paging.addWidget(self.previous_page); paging.addWidget(self.next_page); root.addLayout(paging); self.refresh()
    def _filter_changed(self,*_): self._event_offset=0; self.refresh()
    def _change_event_page(self,delta): self._event_offset=max(0,self._event_offset+delta*50); self.refresh()
    def refresh(self, alerts=None):
        alerts=self.repo.alerts() if alerts is None else alerts
        active=[a for a in alerts if not a.resolved]
        grouped=self._group_active(active)
        self.summary_values["active"].setText(str(len(grouped)))
        _,telemetry_total=self.repo.telemetry_events(1,0)
        self.summary_values["history"].setText(str(len(alerts)+telemetry_total))
        status=self.status_filter.currentText(); query=self.alert_search.text().strip().casefold()
        event_status={"Normal":"NORMAL","Critical":"CRITICAL","Needs Attention":("LOW","SENSOR_ERROR","DEVICE_STALE")}.get(status)
        if status in {"All Events","Normal","Critical","Needs Attention"}:
            rows,total=self.repo.telemetry_events(50,self._event_offset,event_status,query)
            self.summary_values["history"].setText(str(total)); self.table.clearSpans(); self.table.setRowCount(max(1,len(rows))); self._row_alerts={}
            for index,event in enumerate(rows):
                state=str(event.get("status") or "UNKNOWN").upper()
                title={"NORMAL":"Normal water level","LOW":"Needs attention","CRITICAL":"Critical water level","FULL":"Full tank","SENSOR_ERROR":"Sensor error"}.get(state,state.replace("_"," ").title())
                stamp=display_timestamp(event.get("timestamp")); distance=event.get("distance"); level=event.get("percentage")
                details=f"{event.get('device','Unavailable')} · {state} · Distance: {float(distance):.1f} cm" if distance is not None else f"{event.get('device','Unavailable')} · {state} · Distance unavailable"
                if level is not None: details+=f" · Level: {float(level):.1f}%"
                reported=str(event.get("reported_status") or state).upper()
                if reported!=state: details+=f" · ESP32 reported {reported}; SWIMS classified {state}"
                for col,value in enumerate((f"{title} · {event.get('tank','Unlinked tank')}",details,stamp,state.replace("_"," ").title(),"")):
                    self.table.setItem(index,col,QTableWidgetItem(value))
                severity_color=PALETTE["green"] if state in {"NORMAL","FULL"} else PALETTE["red"] if state in {"CRITICAL","SENSOR_ERROR"} else PALETTE["orange"] if state in {"LOW","DEVICE_STALE"} else PALETTE["muted"]
                self.table.item(index,3).setForeground(QColor(severity_color))
                self.table.setRowHeight(index,58)
            if not rows:
                self.table.setRowCount(1); empty=QTableWidgetItem("No telemetry events match this page and filter."); self.table.setItem(0,0,empty); self.table.setSpan(0,0,1,5)
            first=self._event_offset+1 if total else 0
            self.event_page_label.setText(f"Telemetry events · {total} total · showing {first}–{min(self._event_offset+len(rows),total)}")
            self.previous_page.setEnabled(self._event_offset>0); self.next_page.setEnabled(self._event_offset+50<total); return
        self.event_page_label.setText(f"Alert records · {len(alerts)} total")
        self.previous_page.setEnabled(False); self.next_page.setEnabled(False)
        if status=="Active incidents": rows=grouped
        elif status in {"Resolved","Resolved history"}: rows=[(a,[a]) for a in sorted((a for a in alerts if a.resolved),key=alert_sort_key,reverse=True)]
        elif status=="Sensor errors": rows=[group for group in grouped if "SENSOR ERROR" in group[0].title.upper() or "SENSOR_ERROR" in group[0].detail.upper()]
        else: rows=grouped+[(a,[a]) for a in alerts if a.resolved]
        rows.sort(key=lambda group:alert_sort_key(group[0]),reverse=True)
        if query: rows=[group for group in rows if query in (group[0].title+" "+group[0].tank+" "+group[0].detail).casefold()]
        signature=(tuple((a.alert_id,a.title,a.tank,a.severity,a.time,a.detail,a.resolved,a.acknowledged,
            a.trigger_telemetry_id,a.latest_telemetry_id) for a in alerts),status,query,
            tuple(tuple(a.alert_id for a in group[1]) for group in rows))
        if signature==self._last_table_signature: return
        self._last_table_signature=signature
        self.table.clearSpans(); self.table.setRowCount(len(rows)); self._row_alerts={}
        for index,(incident,members) in enumerate(rows):
            title=humanize_alert_type(incident.title)+(f"  ·  {len(members)} matching records" if len(members)>1 else "")
            incident_item=QTableWidgetItem(title); incident_item.setToolTip("Double-click to inspect the stored alert telemetry."); self.table.setItem(index,0,incident_item)
            response_text,response_tooltip=self._response_summary(incident)
            response_item=QTableWidgetItem(response_text); response_item.setToolTip(response_tooltip); self.table.setItem(index,1,response_item)
            self.table.setItem(index,2,QTableWidgetItem(incident.time))
            state="Resolved" if incident.resolved else "Active"
            state_item=QTableWidgetItem(state); state_item.setForeground(QColor(PALETTE["muted"] if incident.resolved else PALETTE["green"])); self.table.setItem(index,3,state_item)
            actions=QWidget(); actions_layout=QHBoxLayout(actions); actions_layout.setContentsMargins(4,4,4,4); actions_layout.setSpacing(4)
            if not incident.resolved:
                resolve=QPushButton("Resolve"); resolve.setFixedWidth(82); resolve.setObjectName("primary"); resolve.clicked.connect(lambda checked=False,items=list(members):self.resolve_group(items)); actions_layout.addWidget(resolve)
            self.table.setCellWidget(index,4,actions); self.table.setRowHeight(index,72); self._row_alerts[index]=incident
        if not rows:
            self.table.setRowCount(1); empty=QTableWidgetItem("No incidents match these filters."); empty.setForeground(QColor(PALETTE["muted"])); self.table.setItem(0,0,empty); self.table.setSpan(0,0,1,5); self.table.setRowHeight(0,64)

    @staticmethod
    def _response_summary(alert):
        payload=alert.latest_payload or alert.trigger_payload
        if not payload:
            return "ESP32 response unavailable for this historical alert", "No linked telemetry payload is stored for this alert."
        device=payload.get("deviceId") or alert.device_id or "Unavailable"
        distance=payload.get("distanceCm")
        level=payload.get("levelPercentage")
        samples=payload.get("validSamples")
        status=str(payload.get("status") or "Unavailable").strip().upper()
        distance_text=f"{float(distance):.1f} cm" if distance is not None else "Unavailable"
        level_text=f"{float(level):.1f}%" if level is not None else "Unavailable"
        response=f"{device} · {status}\nDistance: {distance_text}   Level: {level_text}   Samples: {samples if samples is not None else 'Unavailable'}"
        return response,json.dumps(payload,ensure_ascii=False,indent=2,default=str)

    def _open_details_for_row(self,row,_column):
        alert=self._row_alerts.get(row)
        if alert is not None: self.show_details(alert)

    def show_details(self,alert):
        AlertDetailsDialog(alert,self).exec()

    @staticmethod
    def _group_active(alerts):
        groups={}
        for alert in alerts:
            device=re.search(r"Device\s+([\w.-]+)\s+reported",alert.detail,re.IGNORECASE)
            title=alert.title.casefold().strip()
            if "low water" in title or title in {"low","water level low"}: title="low water"
            elif "critical water" in title or title in {"critical","water level critical"}: title="critical water"
            fingerprint=(title,alert.tank.casefold(),"tank-level" if title in {"low water","critical water"} else device.group(1).casefold() if device else alert.detail.strip().casefold())
            groups.setdefault(fingerprint,[]).append(alert)
        ordered=[]
        for members in groups.values():
            members.sort(key=alert_sort_key,reverse=True)
            ordered.append((members[0],members))
        return sorted(ordered,key=lambda group:alert_sort_key(group[0]),reverse=True)

    def resolve(self,alert):
        try:
            self.repo.resolve_alert(alert.alert_id); self.refresh()
            if self.changed: self.changed()
        except Exception as exc: QMessageBox.critical(self,"Could not resolve alert",str(exc))

    def resolve_group(self,alerts):
        try:
            for alert in alerts: self.repo.resolve_alert(alert.alert_id)
            self.refresh()
            if self.changed: self.changed()
        except Exception as exc: QMessageBox.critical(self,"Could not resolve incident",str(exc))

    def acknowledge(self,alert):
        try:
            self.repo.acknowledge_alert(alert.alert_id); self.refresh()
            if self.changed: self.changed()
        except Exception as exc: QMessageBox.critical(self,"Could not acknowledge alert",str(exc))

    def acknowledge_group(self,alerts):
        try:
            for alert in alerts: self.repo.acknowledge_alert(alert.alert_id)
            self.refresh()
            if self.changed: self.changed()
        except Exception as exc: QMessageBox.critical(self,"Could not acknowledge incident",str(exc))


class SwimsWindow(QMainWindow):
    def __init__(self, repo: AssetRepository, demo: bool, username: str = "Michael"):
        super().__init__(); self.repo=repo; self.demo=demo; self.username=username; self.setWindowTitle("SWIMS · Smart Water Infrastructure Management System")
        available=QApplication.primaryScreen().availableGeometry(); width=max(760,min(1440,available.width()-32)); height=max(620,min(900,available.height()-48))
        self.setMinimumSize(min(760,width),min(660,height)); self.resize(width,height)
        shell=QWidget(); self.setCentralWidget(shell); outer=QHBoxLayout(shell); outer.setContentsMargins(0,0,0,0); outer.setSpacing(0)
        sidebar=QFrame(); self.sidebar=sidebar; sidebar.setObjectName("sidebar"); sidebar.setFixedWidth(226); sl=QVBoxLayout(sidebar); sl.setContentsMargins(15,22,15,16); sl.setSpacing(5)
        brand=QHBoxLayout(); mark=QLabel("≈"); mark.setAlignment(Qt.AlignmentFlag.AlignCenter); mark.setFixedSize(38,38); mark.setStyleSheet("background:#1687D9;color:white;border-radius:12px;font-size:27px;font-weight:700;"); brand.addWidget(mark); names=QVBoxLayout(); n=QLabel("SWIMS"); n.setStyleSheet("color:white;font-size:17px;font-weight:800;letter-spacing:1px;"); names.addWidget(n); sub=QLabel("WATER OPERATIONS"); sub.setStyleSheet("color:#91A9BB;font-size:8px;letter-spacing:1px;"); names.addWidget(sub); self.sidebar_brand_labels=(n,sub); brand.addLayout(names); brand.addStretch(); sl.addLayout(brand); sl.addSpacing(26)
        cap=QLabel("WORKSPACE"); self.sidebar_caption=cap; cap.setStyleSheet("color:#7891A5;font-size:9px;font-weight:700;letter-spacing:1.2px;padding-left:12px;"); sl.addWidget(cap); sl.addSpacing(7)
        self.stack=QStackedWidget(); self.nav_buttons=[]; self.pages=[]; self.nav_icons={}
        names=[("⌂","Dashboard"),("▤","Communities"),("◉","Tank management"),("◌","Sensors"),("!","Alerts"),("↕","Transactions"),("⚙","Equipment"),("◍","Valves"),("▣","Maintenance"),("♙","Technicians"),("▥","Reports"),("●","Profile & settings")]
        for icon,title in names:
            b=QPushButton(f"{icon}    {title}"); b.setObjectName("nav"); b.setProperty("navIcon",icon); b.setProperty("selected",title=="Dashboard"); b.clicked.connect(lambda checked=False,x=title:self.navigate(x)); sl.addWidget(b); self.nav_buttons.append((title,b)); self.nav_icons[title]=icon
        sl.addStretch(); profile=QFrame(); self.sidebar_profile=profile; profile.setStyleSheet("background:#1B3A53;border-radius:12px;"); pl=QHBoxLayout(profile); pl.setContentsMargins(10,10,10,10); avatar=QLabel(username[:2].upper()); avatar.setAlignment(Qt.AlignmentFlag.AlignCenter); avatar.setFixedSize(34,34); avatar.setStyleSheet("background:#2E607D;color:white;border-radius:17px;font-weight:700;"); pl.addWidget(avatar); ptxt=QVBoxLayout(); pn=QLabel(username); pn.setStyleSheet("color:white;font-size:11px;font-weight:600;"); pr=QLabel("System operator"); pr.setStyleSheet("color:#91A9BB;font-size:10px;"); ptxt.addWidget(pn); ptxt.addWidget(pr); self.sidebar_profile_labels=(pn,pr); pl.addLayout(ptxt); sl.addWidget(profile); outer.addWidget(sidebar)
        body=QWidget(); bl=QVBoxLayout(body); bl.setContentsMargins(27,20,27,20); bl.setSpacing(18)
        top=QHBoxLayout(); breadcrumb=QLabel("Operations  /  <b>Dashboard</b>"); breadcrumb.setStyleSheet("color:#8295A6;"); top.addWidget(breadcrumb); top.addStretch(); self.conn=QLabel("●  DEMO DATA" if demo else "●  POSTGRESQL CONNECTED"); self.conn.setStyleSheet("color:#14835F;background:#E5F6EF;border-radius:9px;padding:7px 10px;font-size:10px;font-weight:700;"); top.addWidget(self.conn); self.theme_button=QPushButton("◐  Dark mode"); self.theme_button.setCheckable(True); self.theme_button.toggled.connect(self.toggle_theme); top.addWidget(self.theme_button); self.alert_button=QPushButton("♧  0"); self.alert_button.clicked.connect(lambda:self.navigate("Alerts")); top.addWidget(self.alert_button); bl.addLayout(top)
        self.device_conn=QLabel("ESP32 DISCONNECTED"); self.device_conn.setStyleSheet("color:#B7791F;background:#FFF4DE;border-radius:9px;padding:7px 10px;font-size:10px;font-weight:700;"); top.insertWidget(2,self.device_conn)
        self._connection_text=self.conn.text(); self._device_status_text=self.device_conn.text()
        self.telemetry_details_button=QPushButton("Telemetry details"); self.telemetry_details_button.clicked.connect(self.show_telemetry_diagnostics); top.insertWidget(3,self.telemetry_details_button)
        self.page_stack=QStackedWidget(); bl.addWidget(self.page_stack,1); outer.addWidget(body,1); self.breadcrumb=breadcrumb
        self.dashboard=DashboardPage(repo,username); self.dashboard.view_all_button.clicked.connect(self._view_all_events); self.tanks=TanksPage(repo,self.refresh_dashboard); self.alerts=AlertsPage(repo,self.update_alert_badge)
        profile=SettingsPage(self.toggle_theme,username,self.logout); self.settings=profile
        self.page_map={"Dashboard":self.dashboard,
            "Communities":CommunityPage(repo,self.community_changed),
            "Tank management":self.tanks,
            "Sensors":GenericPage(repo,"sensors","Sensor monitoring","Live health and readings from connected field devices.",RECORD_SCHEMAS["sensors"]),
            "Alerts":self.alerts,
            "Transactions":GenericPage(repo,"transactions","Water transactions","Inflow and consumption records from across the network.",RECORD_SCHEMAS["transactions"]),
            "Equipment":GenericPage(repo,"equipment","Equipment","Pumps, valves, flow meters and control units.",RECORD_SCHEMAS["equipment"]),
            "Valves":GenericPage(repo,"valves","Valves","Manage valve status and installation records.",RECORD_SCHEMAS["valves"]),
            "Maintenance":GenericPage(repo,"maintenance","Maintenance","Track field work and upcoming service activities.",RECORD_SCHEMAS["maintenance"]),
            "Technicians":GenericPage(repo,"technicians","Technicians","Field team directory and assigned responsibilities.",RECORD_SCHEMAS["technicians"]),
            "Reports":ReportsPage(repo),
            "Profile & settings":profile}
        for _, title in names: self.page_stack.addWidget(self.page_map[title])
        footer=QHBoxLayout(); footer.addWidget(label("SWIMS ready · device and database status shown above","muted")); footer.addStretch(); footer.addWidget(label("SWIMS v1.0.0  ·  Water services dashboard","muted")); bl.addLayout(footer)
        self.navigate("Dashboard")
        self.toggle_theme(QSettings("SWIMS","SWIMS").value("dark_mode",False,type=bool))

        self._device_saved_at={}; self._device_saved_state={}; self._device_last_received={}; self._device_save_errors={}
        self._last_telemetry_diagnostic=None; self._last_parser_diagnostic=""; self._last_serial_diagnostic=""
        try: self._device_freshness_seconds=max(1,int(os.environ.get("SWIMS_DEVICE_STALE_SECONDS","60")))
        except ValueError: self._device_freshness_seconds=60
        self._telemetry_ui_timer=QTimer(self); self._telemetry_ui_timer.setSingleShot(True)
        self._telemetry_ui_timer.setInterval(2500); self._telemetry_ui_timer.timeout.connect(self.refresh_telemetry_pages)
        self.persistence_worker=None
        if isinstance(self.repo,PostgresRepository):
            self.persistence_worker=TelemetryPersistenceWorker(self.repo._connection_config)
            self.persistence_worker.result.connect(self.handle_persistence_result)
            self.persistence_worker.connection_changed.connect(self.handle_persistence_connection)
            self.persistence_worker.start()
        self._serial_state="starting"
        serial_port=os.environ.get("SWIMS_SERIAL_PORT","COM6").strip()
        try: serial_baud=int(os.environ.get("SWIMS_SERIAL_BAUD","115200"))
        except ValueError: serial_baud=115200
        self.serial_worker=SerialWorker(serial_port,serial_baud)
        self.serial_worker.telemetry_received.connect(self.handle_telemetry)
        self.serial_worker.connection_changed.connect(self.handle_device_connection)
        self.serial_worker.parser_diagnostic.connect(self.handle_parser_diagnostic)
        self.serial_worker.start()
        self.device_status_timer=QTimer(self); self.device_status_timer.setInterval(1000)
        self.device_status_timer.timeout.connect(self.refresh_device_status); self.device_status_timer.start()
        self._stale_alert_count=0
        self.stale_check_timer=QTimer(self); self.stale_check_timer.setInterval(10000)
        self.stale_check_timer.timeout.connect(self.check_stale_devices); self.stale_check_timer.start()

    def check_stale_devices(self):
        try:
            count=self.repo.mark_stale_devices(self._device_freshness_seconds)
            if count!=self._stale_alert_count:
                self._stale_alert_count=count
                self._schedule_telemetry_refresh()
        except Exception as exc:
            self._device_save_errors["monitor"] = f"Stale-device check failed: {exc}"

    def handle_persistence_connection(self,connected,message):
        if not connected:
            self._connection_text="●  DATABASE WRITER RECONNECTING"
            self.conn.setStyleSheet("color:#B93F49;background:#FFF2F3;border-radius:9px;padding:7px 10px;font-size:10px;font-weight:700;")
            logging.getLogger("swims.telemetry").error("Telemetry writer connection state: %s",message)
        else:
            self._connection_text="●  POSTGRESQL CONNECTED"
            self.conn.setStyleSheet("color:#14835F;background:#E5F6EF;border-radius:9px;padding:7px 10px;font-size:10px;font-weight:700;")
        self._sync_header_responsive()
        self.conn.setToolTip(message)

    def handle_persistence_result(self,payload,saved,saved_monotonic,diagnostic):
        device_id=str(payload.get("deviceId","")).strip()
        if saved:
            self._device_saved_at[device_id]=saved_monotonic
            self._device_saved_state[device_id]=normalize_device_status(payload.get("status"))
            self._device_save_errors.pop(device_id,None)
            self._last_telemetry_diagnostic=None
            self.dashboard.update_live_persistence(True)
            self._connection_text="â—  POSTGRESQL CONNECTED"
            self.conn.setStyleSheet("color:#14835F;background:#E5F6EF;border-radius:9px;padding:7px 10px;font-size:10px;font-weight:700;")
            self.conn.setToolTip("Telemetry event committed successfully to PostgreSQL.")
            self._schedule_telemetry_refresh(normalize_device_status(payload.get("status")) in {"CRITICAL","SENSOR_ERROR"})
        else:
            self._last_telemetry_diagnostic=diagnostic
            self._device_save_errors[device_id]=f"{diagnostic['category']}: {diagnostic['message']}"
            self.dashboard.update_live_persistence(False,diagnostic["category"])
            self._connection_text="â—  POSTGRESQL CONNECTED · TELEMETRY SAVE ERROR"
            self.conn.setStyleSheet("color:#B93F49;background:#FFF2F3;border-radius:9px;padding:7px 10px;font-size:10px;font-weight:700;")
            self.conn.setToolTip(f"PostgreSQL connection succeeded, but this telemetry transaction failed: {diagnostic['category']}. Retry is pending.")
            logging.getLogger("swims.telemetry").error("Telemetry persistence failed: %s",diagnostic)
        self._sync_header_responsive()
        self.refresh_device_status()

    def _schedule_telemetry_refresh(self, immediate=False):
        if immediate:
            self._telemetry_ui_timer.stop(); self._telemetry_ui_timer.start(0)
        elif not self._telemetry_ui_timer.isActive(): self._telemetry_ui_timer.start()

    def refresh_telemetry_pages(self):
        try:
            data={"tanks":self.repo.tanks(),"alerts":self.repo.alerts(),"communities":self.repo.communities()}
            if self.demo:
                self._connection_text="●  DEMO DATA"
            elif self._last_telemetry_diagnostic:
                self._connection_text="●  POSTGRESQL CONNECTED · TELEMETRY SAVE ERROR"
            else:
                self._connection_text="●  POSTGRESQL CONNECTED"
            self._sync_header_responsive()
            self.dashboard.refresh(include_non_telemetry=False,data=data)
            self.alerts.refresh(data["alerts"])
            self.update_alert_badge(data["alerts"])
            current=self.page_stack.currentWidget()
            if current is self.tanks: self.tanks.refresh(data["tanks"])
            sensors=self.page_map.get("Sensors")
            if current is sensors and isinstance(sensors,GenericPage): sensors.refresh()
        except Exception:
            self._connection_text="●  DATABASE REFRESH ERROR"; self._sync_header_responsive()
            self.conn.setStyleSheet("color:#B93F49;background:#FFF2F3;border-radius:9px;padding:7px 10px;font-size:10px;font-weight:700;")
            logging.getLogger("swims.telemetry").exception("Telemetry page refresh failed")

    def set_device_status(self, text, message, active=False, error=False):
        color="#14835F" if active else "#B93F49" if error else "#B7791F"
        background="#E5F6EF" if active else "#FFF2F3" if error else "#FFF4DE"
        self._device_status_text=text; self.device_conn.setText(text)
        self.device_conn.setStyleSheet(f"color:{color};background:{background};border-radius:9px;padding:7px 10px;font-size:10px;font-weight:700;")
        self.device_conn.setToolTip(message)
        self._sync_header_responsive()

    def handle_device_connection(self, state, message):
        self._serial_state=state
        if state in {"disconnected","unavailable"}:
            self._last_serial_diagnostic=message
            logging.getLogger("swims.telemetry").warning("Serial listener %s: %s",state,message)
        self.refresh_device_status(message)

    def handle_parser_diagnostic(self,message):
        self._last_parser_diagnostic=message
        logging.getLogger("swims.telemetry").warning("Rejected malformed serial telemetry: %s",message)

    def show_telemetry_diagnostics(self):
        diagnostic=self._last_telemetry_diagnostic
        if diagnostic:
            summary=(f"Category: {diagnostic['category']}\nException: {diagnostic['exception_type']}\n"
                     f"PostgreSQL SQLSTATE: {diagnostic['sqlstate']}\n\n{diagnostic['message']}\n\n"
                     f"Suggested action: {diagnostic['suggested_action']}")
        else:
            summary="No telemetry persistence error has been recorded in this session."
        details=(f"Serial listener: {self._last_serial_diagnostic or 'No listener failure recorded.'}\n\n"
                 f"Last parser diagnostic: {self._last_parser_diagnostic or 'None.'}")
        box=QMessageBox(self); box.setWindowTitle("Telemetry diagnostics"); box.setIcon(QMessageBox.Icon.Information)
        box.setText(summary); box.setDetailedText(details); box.exec()

    def refresh_device_status(self, listener_message=""):
        device_id=""; age=None; saved=False
        if self._device_last_received:
            device_id,last_received=max(self._device_last_received.items(),key=lambda item:item[1])
            age=max(0,int(time.monotonic()-last_received))
            saved=self._device_saved_at.get(device_id,-1)>=last_received
        text,message,active,error=device_status_presentation(
            self._serial_state,device_id,age,self._device_freshness_seconds,saved,
            self._device_save_errors.get(device_id,""),listener_message)
        self.set_device_status(text,message,active,error)
        self.dashboard.refresh_live_freshness()

    def handle_telemetry(self, payload):
        device_id=""
        try:
            device_id=str(payload.get("deviceId", "")).strip()
            if not device_id: raise ValueError("Telemetry is missing deviceId.")
            status=normalize_device_status(payload.get("status"))
            now=time.monotonic()
            self._device_last_received[device_id]=now
            # Receipt and database persistence are separate states. Update the
            # live display immediately; only report saved after the repository commits.
            self.dashboard.update_live_telemetry(payload)
            self.tanks.update_live_telemetry(payload)
            if self.persistence_worker:
                if not self.persistence_worker.submit(payload):
                    raise RuntimeError("Telemetry persistence queue is full; this packet was not saved.")
                self.refresh_device_status()
                return
            self.repo.ingest_telemetry(payload)
            self._device_saved_at[device_id]=time.monotonic(); self._device_saved_state[device_id]=status
            self.dashboard.update_live_persistence(True)
            self._device_save_errors.pop(device_id,None)
            self._last_telemetry_diagnostic=None
            self._schedule_telemetry_refresh(status in {"CRITICAL","SENSOR_ERROR"})
            self.refresh_device_status()
        except Exception as exc:
            diagnostic=telemetry_error_diagnostic(exc)
            self._last_telemetry_diagnostic=diagnostic
            if device_id:
                self._device_save_errors[device_id]=f"{diagnostic['category']}: {diagnostic['message']}"
            self.dashboard.update_live_persistence(False,diagnostic["category"])
            logging.getLogger("swims.telemetry").error("Telemetry persistence failed: %s",diagnostic)
            self.refresh_device_status()

    def stop_serial_worker(self):
        worker=getattr(self,"serial_worker",None)
        if worker and worker.isRunning(): worker.stop(); worker.wait(2500)

    def stop_persistence_worker(self):
        worker=getattr(self,"persistence_worker",None)
        if worker and worker.isRunning(): worker.stop(); worker.wait(10000)

    def closeEvent(self, event):
        self.device_status_timer.stop(); self.stale_check_timer.stop(); self._telemetry_ui_timer.stop()
        self.stop_serial_worker(); self.stop_persistence_worker(); super().closeEvent(event)

    def _view_all_events(self):
        self.alerts.status_filter.setCurrentText("All Events")
        self.navigate("Alerts")

    def navigate(self,title):
        index=list(self.page_map).index(title); self.page_stack.setCurrentIndex(index); self.breadcrumb.setText(f"Operations  /  <b>{title}</b>")
        for name,button in self.nav_buttons: button.setProperty("selected",name==title); button.style().unpolish(button); button.style().polish(button)
        if title=="Dashboard": self.dashboard.refresh()
        if title=="Alerts": self.alerts.refresh()
        if title=="Tank management": self.tanks.refresh()
        if title=="Communities": self.page_map[title].refresh()
        if isinstance(self.page_map[title],GenericPage): self.page_map[title].refresh()
        if title=="Reports": self.page_map[title].refresh()
        self.update_alert_badge()
    def logout(self):
        self.stop_serial_worker()
        self.hide()
        login=LoginDialog()
        if login.exec()==QDialog.DialogCode.Accepted:
            self.next_window=SwimsWindow(self.repo,self.demo,login.username.text())
            self.next_window.show()
        self.close()
    def update_alert_badge(self,alerts=None):
        alerts=self.repo.alerts() if alerts is None else alerts
        self.alert_button.setText(f"♧  {active_alert_count(alerts)}")
    def refresh_dashboard(self):
        self.dashboard.refresh(); self.update_alert_badge()
    def community_changed(self):
        self.dashboard.refresh()
        self.tanks.filter.blockSignals(True)
        current=self.tanks.filter.currentText()
        available=[community.name for community in self.repo.communities()]
        self.tanks.filter.clear(); self.tanks.filter.addItem("All communities")
        self.tanks.filter.addItems(available)
        self.tanks.filter.setCurrentText(current if current in ["All communities"]+available else "All communities")
        self.tanks.filter.blockSignals(False); self.tanks.refresh()
    def toggle_theme(self, dark: bool):
        app=QApplication.instance(); app.setProperty("swimsDarkMode",bool(dark)); app.setStyleSheet(DARK_STYLE if dark else APP_STYLE)
        QSettings("SWIMS","SWIMS").setValue("dark_mode",bool(dark))
        self.theme_button.setText("☼  Light mode" if dark else "◐  Dark mode")
        self.theme_button.blockSignals(True); self.theme_button.setChecked(bool(dark)); self.theme_button.blockSignals(False)
        self._sync_header_responsive()
        self.dashboard.level_chart.update(); self.dashboard.water_level_chart.update()
        for level_bar in self.findChildren(QProgressBar): TanksPage._style_level_bar(level_bar)
        if hasattr(self,"settings") and self.settings.dark.isChecked()!=dark:
            self.settings.dark.blockSignals(True); self.settings.dark.setChecked(dark); self.settings.dark.blockSignals(False)

    def resizeEvent(self,event):
        compact=self.width()<1120
        self.sidebar.setFixedWidth(72 if compact else 226)
        self.sidebar_caption.setVisible(not compact)
        self.sidebar_profile.layout().setContentsMargins(5 if compact else 10,8,5 if compact else 10,8)
        for widget in (*self.sidebar_brand_labels,*self.sidebar_profile_labels): widget.setVisible(not compact)
        for title,button in self.nav_buttons:
            button.setText(self.nav_icons[title] if compact else f"{self.nav_icons[title]}    {title}")
            button.setToolTip(title if compact else "")
            button.setProperty("compact",compact); button.style().unpolish(button); button.style().polish(button)
        self._sync_header_responsive()
        super().resizeEvent(event)

    def _sync_header_responsive(self):
        compact=self.width()<1120
        if compact:
            self.conn.setText("●  DEMO" if self._connection_text.endswith("DEMO DATA") else "●  DB" if "CONNECTED" in self._connection_text else "●  DB !")
        else: self.conn.setText(self._connection_text)
        self.conn.setToolTip(self._connection_text)
        if compact:
            self.device_conn.setText("ESP32 ●" if getattr(self,"_serial_state","starting") in {"receiving","waiting"} else "ESP32 !")
            self.telemetry_details_button.setText("Details")
            self.theme_button.setText("☼" if self.theme_button.isChecked() else "◐")
        else:
            self.device_conn.setText(self._device_status_text); self.telemetry_details_button.setText("Telemetry details")
            self.theme_button.setText("☼  Light mode" if self.theme_button.isChecked() else "◐  Dark mode")
        self.device_conn.setToolTip(self._device_status_text)


def load_local_environment(path: Optional[Path] = None) -> None:
    """Read simple KEY=VALUE entries; process-level variables take precedence."""
    path=path or Path(__file__).resolve().parent/".env"
    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8-sig").splitlines():
        line=raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line=line[7:].lstrip()
        if "=" not in line:
            continue
        key,value=line.split("=",1); key=key.strip(); value=value.strip()
        if len(value)>=2 and value[0]==value[-1] and value[0] in ("'",'"'):
            value=value[1:-1]
        if key and key not in os.environ:
            os.environ[key]=value


def main() -> int:
    app=QApplication(sys.argv); app.setApplicationName("SWIMS"); app.setStyle("Fusion"); app.setStyleSheet(APP_STYLE)
    load_local_environment()
    configure_telemetry_logging()
    requested_mode=os.environ.get("SWIMS_MODE","").strip()
    if requested_mode.casefold() not in {"", "demo", "production"}:
        QMessageBox.critical(None,"Invalid application mode","SWIMS_MODE must be 'demo' or 'production'."); return 1
    dsn=os.environ.get("SWIMS_DATABASE_URL","").strip()
    db_keys=("DB_HOST","DB_PORT","DB_NAME","DB_USER")
    if requested_mode.casefold()=="demo":
        database_config: str | dict[str, object] = ""
    elif dsn:
        database_config: str | dict[str, object] = dsn
    elif any(os.environ.get(key,"").strip() for key in (*db_keys,"DB_PASSWORD")):
        missing=[key for key in db_keys if not os.environ.get(key,"").strip()]
        if missing:
            QMessageBox.critical(None,"Incomplete database settings","Add these values to .env: " + ", ".join(missing)); return 1
        try:
            database_config = {"host":os.environ["DB_HOST"].strip(),"port":int(os.environ["DB_PORT"].strip()),
                               "dbname":os.environ["DB_NAME"].strip(),"user":os.environ["DB_USER"].strip(),
                               "password":os.environ.get("DB_PASSWORD","")}
        except ValueError:
            QMessageBox.critical(None,"Invalid database settings","DB_PORT in .env must be a number."); return 1
    else:
        database_config = ""
    try: demo=resolve_demo_mode(requested_mode,bool(database_config))
    except ValueError as exc:
        QMessageBox.critical(None,"Production database required",str(exc)); return 1
    try: repo=PostgresRepository(database_config) if not demo else DemoRepository()
    except Exception as exc:
        QMessageBox.critical(None,"Database connection failed",f"SWIMS could not connect to the configured PostgreSQL schema.\n\n{exc}\n\nCheck DB_* values in .env and confirm the database is available."); return 1
    login=LoginDialog()
    if login.exec()!=QDialog.DialogCode.Accepted: return 0
    window=SwimsWindow(repo,demo,login.username.text()); window.show(); return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
