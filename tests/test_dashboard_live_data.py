import os
import unittest
from datetime import date, timedelta

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication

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


if __name__ == "__main__":
    unittest.main()
