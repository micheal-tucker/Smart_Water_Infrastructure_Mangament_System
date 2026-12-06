import json
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

import main
from PyQt6.QtWidgets import QApplication


class TelemetryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_parser_accepts_json_after_device_startup_text(self):
        payload = {"deviceId": "SEN-UL-001", "status": "FULL", "distanceCm": 42.5,
                   "levelPercentage": 75, "validSamples": 5}

        parsed = main.parse_telemetry_line("ESP32 boot complete\n" + json.dumps(payload))

        self.assertEqual(parsed["deviceId"], "SEN-UL-001")
        self.assertEqual(parsed["status"], "NORMAL")
        self.assertEqual(parsed["distanceCm"], 42.5)

    def test_parser_rejects_missing_identity_and_invalid_measurements(self):
        invalid_payloads = [
            {"status": "NORMAL", "distanceCm": 4, "levelPercentage": 20},
            {"deviceId": "SEN-UL-001", "status": "NORMAL", "distanceCm": True, "levelPercentage": 20},
            {"deviceId": "SEN-UL-001", "status": "NORMAL", "distanceCm": 4, "levelPercentage": 101},
            {"deviceId": "SEN-UL-001", "status": "UNKNOWN", "distanceCm": 4, "levelPercentage": 20},
        ]
        for payload in invalid_payloads:
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                main.parse_telemetry_line(json.dumps(payload))

    def test_sensor_error_does_not_require_fake_measurements(self):
        parsed = main.parse_telemetry_line(json.dumps({"deviceId": "SEN-UL-001", "status": "SENSOR_ERROR",
            "distanceCm":None,"levelPercentage":None,"validSamples":0}))

        self.assertIsNone(parsed["distanceCm"])
        self.assertIsNone(parsed["levelPercentage"])
        self.assertEqual(parsed["validSamples"],0)

    def test_parser_enforces_sample_count_and_finite_values(self):
        base={"deviceId":"SEN-UL-001","status":"NORMAL","distanceCm":2.4,
              "levelPercentage":69.1,"validSamples":7}
        for field,value in (("validSamples",True),("validSamples",2),("validSamples",8),
                            ("distanceCm",-1),("distanceCm",float("nan")),
                            ("levelPercentage",101),("levelPercentage",float("inf"))):
            bad=dict(base); bad[field]=value
            with self.subTest(field=field,value=value),self.assertRaises(ValueError):
                main.parse_telemetry_line(json.dumps(bad))

    def test_full_raw_device_status_is_preserved(self):
        original={"deviceId":"SEN-UL-001","status":"FULL","distanceCm":2.9,
                  "levelPercentage":100,"validSamples":7}
        parsed=main.parse_telemetry_line("boot noise "+json.dumps(original))
        self.assertEqual(parsed["status"],"NORMAL")
        self.assertEqual(parsed["_rawPayload"]["status"],"FULL")

    def test_persistence_diagnostics_classify_registration_and_schema_errors(self):
        registration=main.telemetry_error_diagnostic(ValueError("Sensor GUMA-DEVICE-001 is not registered in SWIMS."))
        self.assertEqual(registration["category"],"device_registration")
        class UndefinedColumn(Exception):
            pgcode="42703"
        schema=main.telemetry_error_diagnostic(UndefinedColumn("column sensor_telemetry.device_code does not exist"))
        self.assertEqual(schema["category"],"postgres_schema_mismatch")
        self.assertEqual(schema["sqlstate"],"42703")
        secret=main.telemetry_error_diagnostic(RuntimeError("password=hunter2"))
        self.assertNotIn("hunter2",secret["message"])

    def test_sensor_registration_does_not_require_a_fabricated_reading(self):
        self.assertNotIn(3,main.REQUIRED_RECORD_FIELDS["sensors"])

    def test_demo_repository_does_not_duplicate_sensor_error_alerts(self):
        repository = main.DemoRepository()
        starting_alerts = len(repository.alerts())

        repository.apply_telemetry("SEN-UL-001", None, None, "SENSOR_ERROR")
        repository.apply_telemetry("SEN-UL-001", None, None, "SENSOR_ERROR")

        self.assertEqual(len(repository.alerts()), starting_alerts + 1)
        self.assertEqual(len(repository.level_history()), 0)
        repository.apply_telemetry("SEN-UL-001", 42.5, 75, "NORMAL")
        self.assertTrue(next(alert for alert in repository.alerts() if alert.title.startswith("ESP32 sensor error")).resolved)

    def test_demo_repository_rejects_unregistered_devices(self):
        repository = main.DemoRepository()

        with self.assertRaisesRegex(ValueError, "not registered"):
            repository.apply_telemetry("unknown-device", 20, 50, "NORMAL")

    def test_demo_telemetry_does_not_convert_uncalibrated_percent_to_litres(self):
        repository=main.DemoRepository()
        tank=next(t for t in repository.tanks() if t.name=="TNK-001")
        initial=tank.level
        repository.ingest_telemetry({"deviceId":"SEN-UL-001","status":"LOW","distanceCm":4.9,
            "levelPercentage":69.1,"validSamples":7})
        self.assertEqual(tank.level,initial)
        active=[a for a in repository.alerts() if not a.resolved and "water level low" in a.title]
        self.assertEqual(len(active),1)

    def test_demo_stale_alert_is_deduplicated_and_resolved_on_recovery(self):
        repository=main.DemoRepository()
        repository.ingest_telemetry({"deviceId":"SEN-UL-001","status":"NORMAL","distanceCm":4.9,
            "levelPercentage":69.1,"validSamples":7})
        repository._last_received["SEN-UL-001"]=datetime.now()-timedelta(seconds=120)
        self.assertEqual(repository.mark_stale_devices(60),1)
        self.assertEqual(repository.mark_stale_devices(60),1)
        stale=[a for a in repository.alerts() if a.title=="Device Stale" and not a.resolved]
        self.assertEqual(len(stale),1)
        repository.ingest_telemetry({"deviceId":"SEN-UL-001","status":"NORMAL","distanceCm":4.8,
            "levelPercentage":70,"validSamples":7})
        self.assertTrue(stale[0].resolved)

    def test_successful_telemetry_refreshes_visible_tank_page(self):
        repository = main.DemoRepository()
        with patch.object(main.SerialWorker, "start", lambda self: None):
            window = main.SwimsWindow(repository, True, "Test operator")
        try:
            window.navigate("Tank management")
            window.handle_telemetry({"deviceId": "SEN-UL-001", "distanceCm": 42.5,
                                     "levelPercentage": 40, "status": "NORMAL", "validSamples":7})

            level_cell = window.tanks.table.cellWidget(0, 1)
            self.assertEqual(level_cell.layout().itemAt(0).widget().text(), "40%")
        finally:
            window.close()


if __name__ == "__main__":
    unittest.main()
