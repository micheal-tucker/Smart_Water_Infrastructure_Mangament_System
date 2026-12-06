import json
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

import main
from PyQt6.QtWidgets import QApplication, QLabel


class FakeTelemetryCursor:
    def __init__(self, connection):
        self.connection=connection
        self.result=None

    def __enter__(self): return self
    def __exit__(self,*args): return False

    def execute(self,sql,params=None):
        self.connection.calls.append((sql,params))
        if "SELECT sensor_id,status,tank_id FROM sensors" in sql:
            self.result=(self.connection.sensor_id,self.connection.sensor_status,self.connection.tank_id) if self.connection.registered else None
        elif "SELECT tank_code,capacity_litres,current_level,status FROM water_tanks" in sql:
            self.result=(self.connection.tank_code,25000,10000,self.connection.tank_status) if self.connection.tank_exists else None
        elif "SELECT MAX(reading_time)" in sql:
            self.result=(None,)
        elif sql.startswith("UPDATE sensors SET status="):
            self.connection.sensor_status=params[0]
        elif sql.startswith("UPDATE water_tanks SET status=%s"):
            self.connection.tank_status=params[0]
        elif sql.startswith("UPDATE water_tanks SET status='SENSOR_ERROR'"):
            self.connection.tank_status="SENSOR_ERROR"
        elif sql.startswith("UPDATE alerts SET resolved=TRUE"):
            for alert in self.connection.alerts:
                if alert["sensor_id"]==params[0] and not alert["resolved"]:
                    if "DEVICE_STALE" in sql and alert["kind"]=="DEVICE_STALE": alert["resolved"]=True
                    if "IN ('SENSOR_ERROR'" in sql and alert["kind"] in {"SENSOR_ERROR","WATER_LEVEL_LOW","WATER_LEVEL_CRITICAL"}: alert["resolved"]=True
        elif sql.startswith("INSERT INTO sensor_telemetry"):
            self.connection.telemetry.append(params)
        elif sql.startswith("INSERT INTO alerts"):
            self.connection.alerts.append({"tank_id":params[0],"sensor_id":params[1],"kind":params[2],"detail":params[3],"resolved":False})
        self.connection.last_result=self.result

    def fetchone(self): return self.result


class FakeTelemetryConnection:
    def __init__(self):
        self.autocommit=True
        self.sensor_id=314
        self.sensor_code="GUMA-DEVICE-001"
        self.sensor_status="ACTIVE"
        self.tank_id=27
        self.tank_code="TNK-027"
        self.tank_status="ACTIVE"
        self.registered=True
        self.tank_exists=True
        self.calls=[]
        self.telemetry=[]
        self.alerts=[]
        self.commits=0
        self.rollbacks=0
        self.last_result=None
        self.fail_commit=False

    def cursor(self): return FakeTelemetryCursor(self)
    def commit(self):
        self.commits+=1
        if self.fail_commit: raise RuntimeError("simulated commit failure")
    def rollback(self): self.rollbacks+=1


class TelemetryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    @staticmethod
    def postgres_repository(connection=None):
        repository=main.PostgresRepository.__new__(main.PostgresRepository)
        repository._db=connection or FakeTelemetryConnection()
        return repository

    def test_postgres_ingestion_uses_internal_sensor_id_and_preserves_device_json(self):
        from psycopg2.extras import Json
        connection=FakeTelemetryConnection()
        repository=self.postgres_repository(connection)
        original={"deviceId":"GUMA-DEVICE-001","distanceCm":53.6,"levelPercentage":0.0,
                  "validSamples":7,"status":"CRITICAL","sequenceNumber":12,
                  "deviceTimestamp":"2026-12-06T12:34:56Z"}

        self.assertTrue(repository.ingest_telemetry({**original,"_rawPayload":original}))

        insert_sql,params=next(call for call in connection.calls if call[0].startswith("INSERT INTO sensor_telemetry"))
        self.assertIn("sensor_id,device_id,received_at",insert_sql)
        self.assertNotIn("device_code",insert_sql)
        sensor_lookup=next(call for call in connection.calls if "FROM sensors WHERE sensor_code=%s" in call[0])
        self.assertEqual(sensor_lookup[1],("GUMA-DEVICE-001",))
        tank_lookup=next(call for call in connection.calls if "FROM water_tanks WHERE tank_id=%s" in call[0])
        self.assertEqual(tank_lookup[1],(27,))
        self.assertEqual(params[0],314)
        self.assertIsInstance(params[0],int)
        self.assertEqual(params[1],"GUMA-DEVICE-001")
        self.assertEqual(params[2],"2026-12-06T12:34:56Z")
        self.assertEqual(params[3],53.6)
        self.assertEqual(params[4],0.0)
        self.assertEqual(params[5],"CRITICAL")
        self.assertEqual(params[6],7)
        self.assertEqual(params[7],12)
        self.assertIsInstance(params[8],Json)
        self.assertEqual(json.loads(params[8].dumps(params[8].adapted)),original)
        self.assertEqual(connection.commits,1)
        self.assertTrue(connection.autocommit)
        self.assertIn("Sensor ID: 314; tank: TNK-027",connection.alerts[0]["detail"])

    def test_postgres_sensor_error_keeps_null_measurements_and_commits(self):
        connection=FakeTelemetryConnection()
        repository=self.postgres_repository(connection)
        payload={"deviceId":"GUMA-DEVICE-001","distanceCm":None,"levelPercentage":None,
                 "validSamples":0,"status":"SENSOR_ERROR"}

        repository.ingest_telemetry({**payload,"_rawPayload":payload})

        _,params=next(call for call in connection.calls if call[0].startswith("INSERT INTO sensor_telemetry"))
        self.assertEqual(params[0],314)
        self.assertEqual(params[1],"GUMA-DEVICE-001")
        self.assertIsNone(params[3])
        self.assertIsNone(params[4])
        self.assertEqual(params[5],"SENSOR_ERROR")
        self.assertEqual(params[6],0)
        self.assertFalse(any("INSERT INTO sensor_readings" in sql for sql,_ in connection.calls))
        self.assertEqual(connection.commits,1)
        self.assertEqual([a["kind"] for a in connection.alerts], ["SENSOR_ERROR"])

    def test_postgres_status_transitions_create_and_resolve_deduplicated_alerts(self):
        connection=FakeTelemetryConnection()
        repository=self.postgres_repository(connection)
        def send(status,level=35.0):
            payload={"deviceId":"GUMA-DEVICE-001","distanceCm":10.0,"levelPercentage":level,
                     "validSamples":7,"status":status}
            return repository.ingest_telemetry({**payload,"_rawPayload":payload})

        send("LOW"); send("LOW")
        active=[a["kind"] for a in connection.alerts if not a["resolved"]]
        self.assertEqual(active,["WATER_LEVEL_LOW"])
        send("CRITICAL",0.0); send("CRITICAL",0.0)
        active=[a["kind"] for a in connection.alerts if not a["resolved"]]
        self.assertEqual(active,["WATER_LEVEL_CRITICAL"])
        error={"deviceId":"GUMA-DEVICE-001","distanceCm":None,"levelPercentage":None,
               "validSamples":0,"status":"SENSOR_ERROR"}
        repository.ingest_telemetry({**error,"_rawPayload":error})
        repository.ingest_telemetry({**error,"_rawPayload":error})
        active=[a["kind"] for a in connection.alerts if not a["resolved"]]
        self.assertEqual(active,["SENSOR_ERROR"])
        send("NORMAL",50.0)
        self.assertEqual([a["kind"] for a in connection.alerts if not a["resolved"]],[])
        self.assertEqual(connection.commits,7)

    def test_postgres_unregistered_sensor_rolls_back_with_actionable_error(self):
        connection=FakeTelemetryConnection(); connection.registered=False
        repository=self.postgres_repository(connection)
        payload={"deviceId":"UNKNOWN-DEVICE","distanceCm":10.0,"levelPercentage":50.0,
                 "validSamples":7,"status":"NORMAL"}

        with self.assertRaisesRegex(ValueError,"not registered"):
            repository.ingest_telemetry(payload)

        self.assertEqual(connection.commits,0)
        self.assertEqual(connection.rollbacks,1)
        self.assertEqual(connection.telemetry,[])

    def test_postgres_missing_tank_and_commit_failure_do_not_report_saved(self):
        connection=FakeTelemetryConnection(); connection.tank_exists=False
        repository=self.postgres_repository(connection)
        payload={"deviceId":"GUMA-DEVICE-001","distanceCm":10.0,"levelPercentage":50.0,
                 "validSamples":7,"status":"NORMAL"}
        with self.assertRaisesRegex(ValueError,"references missing tank"):
            repository.ingest_telemetry(payload)
        self.assertEqual(connection.rollbacks,1)

        connection=FakeTelemetryConnection(); connection.fail_commit=True
        repository=self.postgres_repository(connection)
        with self.assertRaisesRegex(RuntimeError,"commit failure"):
            repository.ingest_telemetry(payload)
        self.assertEqual(connection.commits,1)
        self.assertEqual(connection.rollbacks,1)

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
        schema=main.telemetry_error_diagnostic(UndefinedColumn("column sensor_telemetry.device_id does not exist"))
        self.assertEqual(schema["category"],"postgres_schema_mismatch")
        self.assertEqual(schema["sqlstate"],"42703")
        secret=main.telemetry_error_diagnostic(RuntimeError("password=hunter2"))
        self.assertNotIn("hunter2",secret["message"])
        commit=main.telemetry_error_diagnostic(RuntimeError("PostgreSQL transaction commit failed"))
        self.assertEqual(commit["category"],"transaction_failure")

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
        stored_litres=next(t.level for t in repository.tanks() if t.name=="TNK-001")
        with patch.object(main.SerialWorker, "start", lambda self: None):
            window = main.SwimsWindow(repository, True, "Test operator")
        try:
            window.navigate("Tank management")
            initial_live=window.tanks.table.cellWidget(0,1).findChild(QLabel,"liveSensorReading")
            self.assertEqual(initial_live.text(),"ESP32: no live reading")
            window.handle_telemetry({"deviceId": "SEN-UL-001", "distanceCm": 42.5,
                                     "levelPercentage": 40, "status": "NORMAL", "validSamples":7})

            level_cell=window.tanks.table.cellWidget(0,1)
            stored_level=level_cell.findChild(QLabel,"storedTankLevel")
            live_level=level_cell.findChild(QLabel,"liveSensorReading")
            self.assertEqual(stored_level.text(),"Tank record: 82%")
            self.assertEqual(live_level.text(),"ESP32: 40.0% · 42.5 cm · NORMAL")
            self.assertEqual(window.tanks.table.cellWidget(0,5).text().strip(),"Normal")
            self.assertEqual(next(t.level for t in repository.tanks() if t.name=="TNK-001"),stored_litres)
        finally:
            window.close()


if __name__ == "__main__":
    unittest.main()
