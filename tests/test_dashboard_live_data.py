import os
import unittest
from datetime import date, timedelta

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication, QLabel

import main


class DashboardLiveDataTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_demo_usage_groups_only_today_usage_transactions(self):
        repository = main.DemoRepository()
        today = date.today().isoformat()
        yesterday = (date.today() - timedelta(days=1)).isoformat()
        repository._records["transactions"] = [
            [1, ["TNK-001", "USAGE", "12.5", f"{today} 07:10", ""]],
            [2, ["TNK-001", "USAGE", "3.5", f"{today} 07:45", ""]],
            [3, ["TNK-001", "INFLOW", "100", f"{today} 07:30", ""]],
            [4, ["TNK-001", "USAGE", "9", f"{yesterday} 07:30", ""]],
        ]

        self.assertEqual(repository.hourly_usage_today(), [(7, 16.0)])

    def test_usage_chart_starts_empty_and_accepts_recorded_values(self):
        chart = main.UsageChart()

        self.assertFalse(chart.has_data)
        chart.set_hourly_values([(6, 12.0), (9, 8.5)])

        self.assertTrue(chart.has_data)
        self.assertEqual(chart.values[6], 12.0)
        self.assertEqual(chart.values[9], 8.5)
        self.assertEqual(chart.values[8], 0.0)

    def test_dashboard_maintenance_rows_come_from_repository_records(self):
        page = main.DashboardPage(main.DemoRepository(), "Test operator")

        self.assertEqual(page.maintenance_list.count(), 2)

    def test_telemetry_refresh_skips_unrelated_dashboard_queries(self):
        repository = main.DemoRepository()
        calls = {"usage": 0, "maintenance": 0}
        original_usage = repository.hourly_usage_today
        original_records = repository.records

        def usage():
            calls["usage"] += 1
            return original_usage()

        def records(category):
            if category == "maintenance":
                calls["maintenance"] += 1
            return original_records(category)

        repository.hourly_usage_today = usage
        repository.records = records
        page = main.DashboardPage(repository, "Test operator")
        before = calls.copy()
        page.refresh(include_non_telemetry=False)

        self.assertEqual(calls, before)

    def test_empty_alert_state_and_active_alert_count(self):
        repository = main.DemoRepository()
        repository._alerts = []
        page = main.DashboardPage(repository, "Test operator")

        self.assertEqual(page.alert_list.count(), 1)
        self.assertEqual(main.active_alert_count(repository.alerts()), 0)
        self.assertEqual(main.active_alert_count([
            main.Alert(1, "Open", "TNK-001", "Warning", "now", "detail"),
            main.Alert(2, "Closed", "TNK-002", "Info", "then", "detail", True),
        ]), 1)

    def test_alert_page_exposes_sensor_error_filter_and_live_active_count(self):
        repository=main.DemoRepository()
        repository._alerts=[main.Alert(10,"Sensor Error","TNK-001 · Brookside","Critical","now",
            "Device GUMA-DEVICE-001 reported measurement failure."),
            main.Alert(11,"Manual notice","TNK-002 · Hillview","Warning","then","Operator note.",True)]

        page=main.AlertsPage(repository)

        self.assertIn("Sensor Error",[page.alert_filter.itemText(i) for i in range(page.alert_filter.count())])
        self.assertEqual(page.alert_count.text(),"1 active alerts  ·  2 total")
        page.alert_filter.setCurrentText("Sensor Error")
        self.assertEqual(page.list.count(),2)  # one matching alert card plus the stretch item
        self.assertIn("Sensor Error",[widget.text() for widget in page.list_host.findChildren(QLabel)])

    def test_demo_tank_deletion_preserves_linked_records(self):
        repository = main.DemoRepository()
        reading_count = len(repository.records("sensors"))
        alert_count = len(repository.alerts())

        with self.assertRaisesRegex(ValueError, "linked demo records"):
            repository.delete_tank(1)

        self.assertEqual(len(repository.tanks()), 5)
        self.assertEqual(len(repository.records("sensors")), reading_count)
        self.assertEqual(len(repository.alerts()), alert_count)

    def test_device_status_does_not_equate_listener_with_device(self):
        waiting = main.device_status_presentation("waiting")
        disconnected = main.device_status_presentation("disconnected")

        self.assertEqual(waiting[0], "LISTENER READY · WAITING FOR TELEMETRY")
        self.assertFalse(waiting[2])
        self.assertEqual(disconnected[0], "SERIAL DISCONNECTED")
        self.assertFalse(disconnected[2])
        self.assertTrue(disconnected[3])

    def test_device_status_reports_saved_stale_and_failed_samples(self):
        saved = main.device_status_presentation("receiving", "sensor-1", 2, 60, True)
        stale = main.device_status_presentation("waiting", "sensor-1", 61, 60, True)
        failed = main.device_status_presentation("receiving", "sensor-1", 2, 60, False, "write failed")

        self.assertEqual(saved[0], "DEVICE ACTIVE · DATA SAVED")
        self.assertTrue(saved[2])
        self.assertEqual(stale[0], "DEVICE STALE")
        self.assertEqual(failed[0], "TELEMETRY NOT SAVED")
        self.assertTrue(failed[3])


if __name__ == "__main__":
    unittest.main()
