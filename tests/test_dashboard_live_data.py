import os
import unittest
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication, QLabel, QPlainTextEdit, QPushButton

import main


class DashboardLiveDataTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_current_telemetry_status_overrides_old_stored_volume_classification(self):
        tank=main.WaterTank(9,"TNK-9","Brookside",1000,100,0,"Open","ACTIVE",
            telemetry_status="NORMAL",telemetry_level_percentage=72.0)

        self.assertEqual(tank.health,"Normal")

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

    def test_water_level_chart_starts_empty_and_uses_telemetry_percentages(self):
        chart = main.WaterLevelChart()

        self.assertEqual(chart.rows, [])
        chart.set_records([{"timestamp":datetime.now(timezone.utc),"tank":"TNK-1",
                            "device":"ESP-1","distance":12.0,"percentage":62.5,"status":"NORMAL"}])

        self.assertEqual(len(chart.rows), 1)
        self.assertEqual(chart.rows[0]["percentage"], 62.5)

    def test_dashboard_uses_full_width_for_latest_alerts_without_maintenance_card(self):
        page = main.DashboardPage(main.DemoRepository(), "Test operator")

        self.assertNotIn("Maintenance tasks",[widget.text() for widget in page.findChildren(QLabel)])
        self.assertIsNotNone(page.findChild(main.QScrollArea,"latestAlertScroll"))

    def test_alert_type_humanization_handles_database_styles_and_known_legacy_codes(self):
        cases={"tank_level_below_35":"Tank Level Below 35%",
            "tankLevelBelow35":"Tank Level Below 35%","DeviceWentOffline":"Device Went Offline",
            "sensorTelemetryCritical":"Sensor Telemetry Critical","WATER_LEVEL_CRITICAL":"Critical Tank Level",
            "FULL":"Full","CRITICAL":"Critical"}
        for raw,expected in cases.items():
            with self.subTest(raw=raw): self.assertEqual(main.humanize_alert_type(raw),expected)
        self.assertEqual(main.humanize_alert_type(None),"Unspecified Alert")
        self.assertEqual(main.humanize_alert_description("  tanklevelbelow35  "),"Tank Level Below 35%")
        self.assertEqual(main.humanize_alert_description("GUMA-DEVICE-001"),"GUMA-DEVICE-001")

    def test_dashboard_latest_alert_shows_persisted_telemetry_and_lifecycle(self):
        repository=main.DemoRepository()
        payload={"deviceId":"GUMA-DEVICE-001","distanceCm":16.8,"levelPercentage":0.0,
                 "validSamples":7,"status":"CRITICAL"}
        repository._alerts=[main.Alert(91,"WATER_LEVEL_CRITICAL","GUMA-TANK-001","Critical",
            "2026-12-07 09:00","Device GUMA-DEVICE-001 reported critical water level.",
            alert_type="WATER_LEVEL_CRITICAL",device_id="GUMA-DEVICE-001",trigger_telemetry_id=12,
            latest_telemetry_id=12,trigger_payload=payload,latest_payload=payload,
            last_observed_at=datetime.now(timezone.utc))]

        page=main.DashboardPage(repository,"Test operator")
        text=" ".join(widget.text() for widget in page.findChildren(QLabel))

        for expected in ("CRITICAL","Critical Tank Level","GUMA-DEVICE-001","16.8 cm","0.0%","7","Active","Triggered:"):
            self.assertIn(expected,text)
        self.assertEqual(len(page.findChildren(main.QWidget,"latestAlertTelemetry")),1)
        self.assertIn("ESP32 RESPONSE",text)
        self.assertNotIn("reported critical water level",text)

    def test_alert_detail_dialog_separates_trigger_and_latest_payloads(self):
        original={"deviceId":"GUMA-DEVICE-001","distanceCm":16.8,"levelPercentage":0.0,
                  "validSamples":7,"status":"CRITICAL"}
        latest={**original,"distanceCm":18.2}
        alert=main.Alert(92,"WATER_LEVEL_CRITICAL","GUMA-TANK-001","Critical","2026-12-07 09:00",
            "Device GUMA-DEVICE-001 reported critical water level.",trigger_telemetry_id=31,
            latest_telemetry_id=33,trigger_payload=original,latest_payload=latest,
            last_observed_at=datetime.now(timezone.utc))

        dialog=main.AlertDetailsDialog(alert)
        editors=dialog.findChildren(QPlainTextEdit)
        toggles=[button for button in dialog.findChildren(QPushButton) if button.text().startswith("Show")]
        self.assertEqual(len(editors),2)
        self.assertEqual(len(toggles),2)
        toggles[0].click()
        self.assertIn('"distanceCm": 16.8',editors[0].toPlainText())
        self.assertIn('"distanceCm": 18.2',editors[1].toPlainText())

    def test_dashboard_shows_last_persisted_telemetry_as_stale_after_restart(self):
        repository=main.DemoRepository()
        tank=repository.tanks()[0]
        tank.telemetry_device_id="GUMA-DEVICE-001"
        tank.telemetry_distance_cm=16.8
        tank.telemetry_level_percentage=0.0
        tank.telemetry_status="CRITICAL"
        tank.telemetry_received_at=datetime.now(timezone.utc)-timedelta(hours=1)

        page=main.DashboardPage(repository,"Test operator")

        self.assertIn("Last saved reading",page.live_reading.text())
        self.assertIn("16.8 cm",page.live_reading.text())
        self.assertIn("0.0%",page.live_reading.text())
        self.assertIn("STALE",page.live_reading.text())
        self.assertIn("persisted at",page.live_details.text())

    def test_tank_management_shows_persisted_sensor_snapshot_and_staleness(self):
        repository=main.DemoRepository()
        tank=repository.tanks()[0]
        tank.telemetry_device_id="GUMA-DEVICE-001"
        tank.telemetry_distance_cm=16.8
        tank.telemetry_level_percentage=0.0
        tank.telemetry_status="CRITICAL"
        tank.telemetry_received_at=datetime.now(timezone.utc)-timedelta(hours=1)

        page=main.TanksPage(repository,lambda:None)
        rows=[widget.text() for widget in page.findChildren(QLabel)
              if widget.objectName()=="liveSensorReading"]

        self.assertTrue(any("16.8 cm" in value and "0.0%" in value and "STALE" in value for value in rows))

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

        self.assertTrue(any(widget.text()=="No active incidents. The network is clear."
                            for widget in page.findChildren(QLabel)))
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

        self.assertIn("Sensor errors",[page.status_filter.itemText(i) for i in range(page.status_filter.count())])
        self.assertEqual(page.summary_values["active"].text(),"1")
        page.status_filter.setCurrentText("Sensor errors")
        self.assertEqual(page.table.rowCount(),1)
        self.assertTrue(page.table.item(0,0).text().startswith("Sensor Error"))

    def test_all_events_shows_normal_telemetry_as_status_history(self):
        repository=main.DemoRepository()
        repository.ingest_telemetry({"deviceId":"SEN-UL-001","status":"NORMAL","distanceCm":12.5,
            "levelPercentage":65.0,"validSamples":7})
        page=main.AlertsPage(repository)

        page.status_filter.setCurrentText("All Events")

        self.assertIn("Normal water level",page.table.item(0,0).text())
        self.assertIn("65.0%",page.table.item(0,1).text())
        self.assertIn("SEN-UL-001",page.table.item(0,1).text())

    def test_latest_status_explains_device_and_swims_classification_when_they_disagree(self):
        repository=main.DemoRepository()
        payload=main.parse_telemetry_line('{"deviceId":"SEN-UL-001","status":"NORMAL","distanceCm":8.0,"levelPercentage":15.9,"validSamples":7}')
        repository.ingest_telemetry(payload)
        dashboard=main.DashboardPage(repository,"Test operator")

        status_text=" ".join(widget.text() for widget in dashboard.findChildren(QLabel))

        self.assertIn("ESP32 NORMAL · SWIMS LOW",status_text)

    def test_alert_page_groups_duplicate_active_tank_incidents_but_resolves_all_records(self):
        repository=main.DemoRepository()
        first=main.Alert(40,"Low Water","TNK-001","Warning","09:00","Tank level below 35%")
        second=main.Alert(41,"Water Level Low","TNK-001","Warning","09:01","Device SEN-2 reported LOW water level")
        repository._alerts=[first,second]

        page=main.AlertsPage(repository)
        page.status_filter.setCurrentText("Active incidents")

        self.assertEqual(page.table.rowCount(),1)
        self.assertIn("2 matching records",page.table.item(0,0).text())
        page.resolve_group([first,second])
        self.assertTrue(first.resolved and second.resolved)

    def test_alert_tab_shows_persisted_response_and_only_resolve_action(self):
        repository=main.DemoRepository()
        payload={"deviceId":"GUMA-DEVICE-001","distanceCm":16.8,"levelPercentage":0.0,
                 "validSamples":7,"status":"CRITICAL"}
        alert=main.Alert(77,"WATER_LEVEL_CRITICAL","GUMA-TANK-001","Critical","09:00",
            "generated warning prose",alert_type="WATER_LEVEL_CRITICAL",device_id="GUMA-DEVICE-001",
            trigger_telemetry_id=12,latest_telemetry_id=12,trigger_payload=payload,latest_payload=payload)
        repository._alerts=[alert]

        page=main.AlertsPage(repository)
        page.status_filter.setCurrentText("Active incidents")
        response=page.table.item(0,1).text()
        self.assertIn("GUMA-DEVICE-001",response)
        self.assertIn("16.8 cm",response)
        self.assertIn("0.0%",response)
        self.assertIn("7",response)
        self.assertIn("CRITICAL",response)
        self.assertEqual(page.table.columnCount(),5)
        self.assertEqual([button.text() for button in page.table.cellWidget(0,4).findChildren(QPushButton)], ["Resolve"])
        self.assertNotIn("WARNING",[page.table.horizontalHeaderItem(i).text() for i in range(page.table.columnCount())])

    def test_dashboard_latest_alerts_are_contained_in_scroll_area(self):
        repository=main.DemoRepository()
        page=main.DashboardPage(repository,"Test operator")
        page.resize(1200,900); page.show(); self.app.processEvents()

        scroll=page.findChild(main.QScrollArea,"latestAlertScroll")
        self.assertIsNotNone(scroll)
        entries=page.findChildren(main.QWidget,"latestAlertEntry")
        self.assertGreater(len(entries),0)
        for first,second in zip(entries,entries[1:]):
            self.assertFalse(first.geometry().intersects(second.geometry()))
        page.close()

    def test_dashboard_and_alert_tab_order_incidents_newest_first(self):
        repository=main.DemoRepository()
        old=main.Alert(201,"DEVICE_STALE","TANK-1","Warning","2026-12-06 09:00","Device A reported offline")
        new=main.Alert(202,"WATER_LEVEL_CRITICAL","TANK-2","Critical","2026-12-07 09:00","Device B reported critical")
        repository._alerts=[old,new]

        dashboard=main.DashboardPage(repository,"Test operator")
        entries=dashboard.findChildren(main.QWidget,"latestAlertEntry")
        self.assertEqual([entry.property("alertId") for entry in entries],[202,201])
        alerts=main.AlertsPage(repository)
        alerts.status_filter.setCurrentText("Active incidents")
        self.assertEqual(alerts._row_alerts[0].alert_id,202)
        self.assertEqual(alerts._row_alerts[1].alert_id,201)

    def test_category_pages_show_live_record_summaries_and_status_filter(self):
        repository=main.DemoRepository()
        page=main.GenericPage(repository,"maintenance","Maintenance","Work orders",main.RECORD_SCHEMAS["maintenance"])

        self.assertEqual(page.summary_values[0].text(),str(len(repository.records("maintenance"))))
        self.assertIsNotNone(page.status_filter)
        self.assertIsNone(page.table)
        self.assertGreater(page.records_grid.count(),0)
        if page.status_filter.count()>1:
            page.status_filter.setCurrentIndex(1)
            self.assertTrue(any(frame.isHidden() for frame,_,_ in page.card_items))

    def test_asset_modules_use_domain_cards_and_transactions_keep_a_data_table(self):
        repository=main.DemoRepository()
        for category in ("sensors","equipment","valves","maintenance","technicians"):
            with self.subTest(category=category):
                page=main.GenericPage(repository,category,category.title(),"Operational records",main.RECORD_SCHEMAS[category])
                self.assertIsNone(page.table)
                self.assertGreater(len(page.card_items),0)
                page.search.setText("no matching item")
                self.assertTrue(all(frame.isHidden() for frame,_,_ in page.card_items))
        transactions=main.GenericPage(repository,"transactions","Transactions","Saved activity",main.RECORD_SCHEMAS["transactions"])
        self.assertIsNotNone(transactions.table)

    def test_card_modules_relayout_without_duplicate_grid_items(self):
        page=main.GenericPage(main.DemoRepository(),"sensors","Sensors","Field devices",main.RECORD_SCHEMAS["sensors"])
        count=len(page.card_items)
        old_frames=[frame for frame,_,_ in page.card_items]
        page.refresh()
        self.assertTrue(all(frame.isHidden() for frame in old_frames))
        count=len(page.card_items)
        page.resize(1200,800); self.app.processEvents(); page._layout_cards()
        self.assertEqual(page.records_grid.count(),count)
        page.resize(700,700); self.app.processEvents(); page._layout_cards()
        self.assertEqual(page.records_grid.count(),count)

    def test_window_collapses_navigation_and_applies_dark_styles_to_tank_controls(self):
        settings=main.QSettings("SWIMS","SWIMS"); prior=settings.value("dark_mode",False,type=bool)
        with patch.object(main.SerialWorker,"start",lambda self:None):
            window=main.SwimsWindow(main.DemoRepository(),True,"Test operator")
        try:
            window.show(); window.resize(820,700); self.app.processEvents()
            self.assertEqual(window.sidebar.width(),72)
            self.assertTrue(all(button.text()==window.nav_icons[title] for title,button in window.nav_buttons))
            window.navigate("Tank management"); window.toggle_theme(True); self.app.processEvents()
            self.assertTrue(self.app.property("swimsDarkMode"))
            bars=window.findChildren(main.QProgressBar)
            self.assertTrue(bars)
            self.assertIn("background:#344958",bars[0].styleSheet())
            window.resize(1300,760); self.app.processEvents()
            self.assertEqual(window.sidebar.width(),226)
        finally:
            window.toggle_theme(prior); window.close(); settings.setValue("dark_mode",prior)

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
