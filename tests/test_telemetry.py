import json
import unittest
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
        parsed = main.parse_telemetry_line(json.dumps({"deviceId": "SEN-UL-001", "status": "SENSOR_ERROR"}))

        self.assertIsNone(parsed["distanceCm"])
        self.assertIsNone(parsed["levelPercentage"])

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

    def test_successful_telemetry_refreshes_visible_tank_page(self):
        repository = main.DemoRepository()
        with patch.object(main.SerialWorker, "start", lambda self: None):
            window = main.SwimsWindow(repository, True, "Test operator")
        try:
            window.navigate("Tank management")
            window.handle_telemetry({"deviceId": "SEN-UL-001", "distanceCm": 42.5,
                                     "levelPercentage": 40, "status": "NORMAL"})

            level_cell = window.tanks.table.cellWidget(0, 1)
            self.assertEqual(level_cell.layout().itemAt(0).widget().text(), "40%")
        finally:
            window.close()


if __name__ == "__main__":
    unittest.main()
