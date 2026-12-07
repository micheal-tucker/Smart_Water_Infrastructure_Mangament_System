import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import main
from PyQt6.QtWidgets import QApplication, QLabel
from PyQt6.QtTest import QSignalSpy, QTest


class FakeTelemetryCursor:
    def __init__(self, connection):
        self.connection=connection
        self.result=None

    def __enter__(self): return self
    def __exit__(self,*args): return False

    def execute(self,sql,params=None):
        self.connection.calls.append((sql,params))
        if sql.startswith("SELECT device_timestamp,sequence_number FROM sensor_telemetry"):
            prior=self.connection.telemetry[-1] if self.connection.telemetry else None
            self.result=(prior[2],prior[7]) if prior else None
        elif "SELECT s.sensor_id,s.sensor_code,w.tank_id,w.tank_code,c.community_name" in sql:
            self.rows=self.connection.stale_rows
            self.result=None
        elif "SELECT MAX(received_at) FROM sensor_telemetry" in sql:
            self.result=(self.connection.last_received,)
        elif "SELECT COUNT(*) FROM alerts WHERE alert_type='DEVICE_STALE'" in sql:
            self.result=(sum(a["kind"]=="DEVICE_STALE" and not a["resolved"] for a in self.connection.alerts),)
        elif "SELECT sensor_id,status,tank_id FROM sensors" in sql:
            self.result=(self.connection.sensor_id,self.connection.sensor_status,self.connection.tank_id) if self.connection.registered else None
        elif "SELECT tank_code,capacity_litres,current_level,status FROM water_tanks" in sql:
            self.result=(self.connection.tank_code,25000,10000,self.connection.tank_status) if self.connection.tank_exists else None
        elif "SELECT MAX(reading_time)" in sql:
            self.result=(None,)
        elif sql.startswith("UPDATE sensors SET status='STALE'"):
            self.connection.sensor_status="STALE"
        elif sql.startswith("UPDATE sensors SET status="):
            self.connection.sensor_status=params[0]
        elif sql.startswith("UPDATE water_tanks SET status=%s"):
            self.connection.tank_status=params[0]
        elif sql.startswith("UPDATE water_tanks SET status='SENSOR_ERROR'"):
            self.connection.tank_status="SENSOR_ERROR"
        elif sql.startswith("UPDATE alerts SET resolved=TRUE"):
            if "alert_id=ANY(%s)" in sql:
                for index,alert in enumerate(self.connection.alerts,1):
                    if alert.get("alert_id",index) in params[2]:
                        alert["resolved"]=True; alert["resolved_at"]="now"; alert["latest_telemetry_id"]=params[0]
                self.connection.last_result=self.result
                return
            for alert in self.connection.alerts:
                if "alert_type='DEVICE_STALE'" in sql:
                    tank_id,pattern=params[1],params[2]
                    if alert["tank_id"]==tank_id and not alert["resolved"] and pattern.replace("%","") in alert["message"]:
                        alert["resolved"]=True; alert["resolved_at"]="now"; alert["latest_telemetry_id"]=params[0]
                elif "alert_message=%s" in sql:
                    if alert["tank_id"]!=params[0] or alert["resolved"]: continue
                    if alert["kind"]=="LOW_WATER" and alert["message"]==params[1]: alert["resolved"]=True
                elif "DEVICE_STALE" in sql and alert["kind"]=="DEVICE_STALE":
                    if alert["tank_id"]!=params[0] or alert["resolved"]: continue
                    if params[1].replace("%","") in alert["message"]: alert["resolved"]=True
                elif "IN ('SENSOR_ERROR'" in sql:
                    pattern=params[-1].replace("%","")
                    if alert["tank_id"]!=params[1]: continue
                    if pattern in alert["message"] and alert["kind"] in {"SENSOR_ERROR","WATER_LEVEL_LOW","WATER_LEVEL_CRITICAL","WATER_LEVEL_FULL"}:
                        excluded=params[2] if "alert_type<>%s" in sql else None
                        if alert["kind"]!=excluded:
                            alert["resolved"]=True; alert["resolved_at"]="now"; alert["latest_telemetry_id"]=params[0]
        elif sql.startswith("SELECT alert_id FROM alerts WHERE tank_id="):
            prefix=params[2].replace("%","")
            self.rows=[(a.get("alert_id",index),) for index,a in enumerate(self.connection.alerts,1)
                       if a["tank_id"]==params[0] and a["kind"]==params[1] and not a["resolved"] and a["message"].startswith(prefix)]
        elif sql.startswith("SELECT 1 FROM alerts WHERE tank_id="):
            message_pattern=params[-1].replace("%","")
            expected_kind="DEVICE_STALE" if "DEVICE_STALE" in sql else params[1]
            self.result=(1,) if any(a["tank_id"]==params[0] and a["kind"]==expected_kind and not a["resolved"] and a["message"].startswith(message_pattern) for a in self.connection.alerts) else None
        elif sql.startswith("INSERT INTO sensor_telemetry"):
            if any(row[-1]==params[-1] for row in self.connection.telemetry): self.result=None
            else:
                self.connection.telemetry.append(params); self.result=(len(self.connection.telemetry),)
        elif sql.startswith("UPDATE alerts SET alert_message=%s,latest_telemetry_id=%s"):
            for alert in self.connection.alerts:
                if alert["tank_id"]==params[2] and alert.get("alert_id")==params[3] and not alert["resolved"]:
                    alert["message"]=params[0]; alert["latest_telemetry_id"]=params[1]
        elif sql.startswith("INSERT INTO alerts"):
            if self.connection.fail_on_alert_insert:
                raise RuntimeError("simulated alert insert failure")
            if "DEVICE_STALE" in sql:
                tank_id,kind,message=params[0],"DEVICE_STALE",params[1]
                trigger_id,latest_id=None,params[2]
            else:
                tank_id,kind,message,trigger_id,latest_id=params
            self.connection.alerts.append({"tank_id":tank_id,"kind":kind,"message":message,"resolved":False,
                "alert_id":len(self.connection.alerts)+1,"trigger_telemetry_id":trigger_id,
                "latest_telemetry_id":latest_id,"resolved_at":None})
        self.connection.last_result=self.result

    def fetchone(self): return self.result
    def fetchall(self): return getattr(self,"rows",[])


class FakeTelemetryConnection:
    def __init__(self):
        self.autocommit=True
        self.sensor_id=14
        self.sensor_code="GUMA-DEVICE-001"
        self.sensor_status="ACTIVE"
        self.tank_id=16
        self.tank_code="GUMA-TANK-001"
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
        self.fail_on_alert_insert=False
        self.stale_rows=[]
        self.last_received=datetime.now(timezone.utc)-timedelta(seconds=120)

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

    def test_postgres_persistence_worker_emits_success_only_after_repository_commit(self):
        class WriterConnection:
            def close(self): pass
        class WriterRepository:
            def __init__(self): self.committed=False; self._db=WriterConnection()
            def ingest_telemetry(self,payload): self.committed=True
        repository=WriterRepository()
        payload={"deviceId":"GUMA-DEVICE-001","status":"NORMAL","distanceCm":12.0,
                 "levelPercentage":50.0,"validSamples":7}
        with patch.object(main,"PostgresRepository",return_value=repository):
            worker=main.TelemetryPersistenceWorker({})
            results=QSignalSpy(worker.result)
            worker.start()
            self.assertTrue(worker.submit(payload))
            self.assertTrue(results.wait(2000))
            result=results[0]
            worker.stop(); worker.wait(2000)

        self.assertTrue(repository.committed)
        self.assertTrue(result[1])
        self.assertIsNone(result[3])

    def test_postgres_persistence_worker_retries_same_ingest_id_after_failure(self):
        class WriterConnection:
            def close(self): pass
        class WriterRepository:
            def __init__(self): self.calls=[]; self._db=WriterConnection()
            def ingest_telemetry(self,payload):
                self.calls.append(payload["_ingestId"])
                if len(self.calls)==1: raise RuntimeError("temporary write failure")
        repository=WriterRepository()
        payload={"deviceId":"GUMA-DEVICE-001","status":"NORMAL","distanceCm":12.0,
                 "levelPercentage":50.0,"validSamples":7}
        with patch.object(main,"PostgresRepository",return_value=repository):
            worker=main.TelemetryPersistenceWorker({})
            results=QSignalSpy(worker.result)
            worker.start()
            self.assertTrue(worker.submit(payload))
            self.assertTrue(results.wait(2000))
            self.assertFalse(results[0][1])
            self.assertTrue(results.wait(3000))
            worker.stop(); worker.wait(2000)

        self.assertTrue(results[1][1])
        self.assertEqual(results[0][0]["_ingestId"],results[1][0]["_ingestId"])
        self.assertEqual(repository.calls,[results[0][0]["_ingestId"]]*2)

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
        self.assertEqual(tank_lookup[1],(16,))
        self.assertEqual(params[0],14)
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
        self.assertIn("Sensor ID: 14",connection.alerts[0]["message"])
        self.assertIn("GUMA-TANK-001",connection.alerts[0]["message"])

    def test_postgres_sensor_error_keeps_null_measurements_and_commits(self):
        connection=FakeTelemetryConnection()
        repository=self.postgres_repository(connection)
        payload={"deviceId":"GUMA-DEVICE-001","distanceCm":None,"levelPercentage":None,
                 "validSamples":0,"status":"SENSOR_ERROR"}

        repository.ingest_telemetry({**payload,"_rawPayload":payload})

        _,params=next(call for call in connection.calls if call[0].startswith("INSERT INTO sensor_telemetry"))
        self.assertEqual(params[0],14)
        self.assertEqual(params[1],"GUMA-DEVICE-001")
        self.assertIsNone(params[3])
        self.assertIsNone(params[4])
        self.assertEqual(params[5],"SENSOR_ERROR")
        self.assertEqual(params[6],0)
        self.assertFalse(any("INSERT INTO sensor_readings" in sql for sql,_ in connection.calls))
        self.assertEqual(connection.commits,1)
        self.assertEqual([a["kind"] for a in connection.alerts], ["SENSOR_ERROR"])

    def test_delayed_device_timestamp_is_persisted_without_replacing_current_status(self):
        connection=FakeTelemetryConnection()
        connection.tank_status="CRITICAL"
        connection.telemetry.append((14,"GUMA-DEVICE-001",datetime(2026,12,7,12,tzinfo=timezone.utc),
            8.0,10.0,"CRITICAL",7,22,None,None))
        repository=self.postgres_repository(connection)
        payload={"deviceId":"GUMA-DEVICE-001","distanceCm":42.0,"levelPercentage":70.0,
            "validSamples":7,"status":"NORMAL","deviceTimestamp":"2026-12-07T11:00:00Z","sequenceNumber":21}

        self.assertTrue(repository.ingest_telemetry({**payload,"_rawPayload":payload}))

        self.assertEqual(connection.tank_status,"CRITICAL")
        self.assertEqual(len(connection.telemetry),2)
        self.assertFalse(any(sql.startswith("UPDATE water_tanks SET status=%s") for sql,_ in connection.calls))

    def test_postgres_status_transitions_create_and_resolve_deduplicated_alerts(self):
        connection=FakeTelemetryConnection()
        repository=self.postgres_repository(connection)
        connection.alerts.append({"tank_id":16,"kind":"WATER_LEVEL_CRITICAL",
            "message":"Operator investigation required; manually created alert.","resolved":False})
        def send(status,level=35.0):
            payload={"deviceId":"GUMA-DEVICE-001","distanceCm":10.0,"levelPercentage":level,
                     "validSamples":7,"status":status}
            return repository.ingest_telemetry({**payload,"_rawPayload":payload})

        send("LOW"); send("LOW")
        active=[a["kind"] for a in connection.alerts if not a["resolved"] and a["message"].startswith("Device GUMA-DEVICE-001")]
        self.assertEqual(active,["WATER_LEVEL_LOW"])
        send("CRITICAL",0.0); send("CRITICAL",0.0)
        active=[a["kind"] for a in connection.alerts if not a["resolved"] and a["message"].startswith("Device GUMA-DEVICE-001")]
        self.assertEqual(active,["WATER_LEVEL_CRITICAL"])
        error={"deviceId":"GUMA-DEVICE-001","distanceCm":None,"levelPercentage":None,
               "validSamples":0,"status":"SENSOR_ERROR"}
        repository.ingest_telemetry({**error,"_rawPayload":error})
        repository.ingest_telemetry({**error,"_rawPayload":error})
        active=[a["kind"] for a in connection.alerts if not a["resolved"] and a["message"].startswith("Device GUMA-DEVICE-001")]
        self.assertEqual(active,["SENSOR_ERROR"])
        send("NORMAL",50.0)
        self.assertEqual([a["kind"] for a in connection.alerts if not a["resolved"] and a["message"].startswith("Device GUMA-DEVICE-001")],[])
        self.assertFalse(connection.alerts[0]["resolved"])
        alert_sql=[(sql,params) for sql,params in connection.calls if "alerts" in sql.casefold()]
        self.assertTrue(alert_sql)
        for sql,_ in alert_sql: self.assertNotIn("sensor_id",sql.casefold())
        alert_inserts=[(sql,params) for sql,params in alert_sql if sql.lstrip().startswith("INSERT")]
        self.assertTrue(all("tank_id,alert_type,alert_message,alert_date,resolved" in sql for sql,_ in alert_inserts))
        self.assertTrue(all(params[0]==16 for _,params in alert_inserts))
        self.assertEqual(connection.commits,7)

    def test_postgres_reconciles_legacy_threshold_duplicates_without_deleting_history(self):
        connection=FakeTelemetryConnection()
        connection.alerts.extend({"tank_id":16,"kind":"LOW_WATER","message":"Tank level below 35%","resolved":False} for _ in range(5))
        connection.alerts.append({"tank_id":16,"kind":"LOW_WATER","message":"Operator reported low water manually.","resolved":False})
        repository=self.postgres_repository(connection)
        payload={"deviceId":"GUMA-DEVICE-001","distanceCm":12.0,"levelPercentage":40.0,
                 "validSamples":7,"status":"LOW"}

        repository.ingest_telemetry({**payload,"_rawPayload":payload})

        self.assertEqual(len(connection.alerts),7)
        self.assertTrue(all(alert["resolved"] for alert in connection.alerts[:5]))
        self.assertFalse(connection.alerts[5]["resolved"])
        active_device=[a for a in connection.alerts if not a["resolved"] and a["message"].startswith("Device GUMA-DEVICE-001")]
        self.assertEqual([a["kind"] for a in active_device],["WATER_LEVEL_LOW"])

    def test_postgres_collapses_existing_duplicate_alerts_for_same_device_state(self):
        connection=FakeTelemetryConnection()
        connection.alerts.extend({"tank_id":16,"kind":"WATER_LEVEL_LOW",
            "message":f"Device GUMA-DEVICE-001 reported LOW water level for tank GUMA-TANK-001. {index}",
            "resolved":False,"alert_id":index} for index in (1,2,3))
        repository=self.postgres_repository(connection)
        payload={"deviceId":"GUMA-DEVICE-001","distanceCm":12.0,"levelPercentage":40.0,
                 "validSamples":7,"status":"LOW"}

        repository.ingest_telemetry({**payload,"_rawPayload":payload})

        active=[alert for alert in connection.alerts if not alert["resolved"] and alert["kind"]=="WATER_LEVEL_LOW"]
        self.assertEqual(len(active),1)
        self.assertEqual(len(connection.alerts),3)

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

    def test_postgres_stale_alert_uses_tank_id_and_deduplicates(self):
        connection=FakeTelemetryConnection()
        connection.stale_rows=[(14,"GUMA-DEVICE-001",16,"GUMA-TANK-001","GUMA COMMUNITY",connection.last_received,91)]
        repository=self.postgres_repository(connection)

        self.assertEqual(repository.mark_stale_devices(60),1)
        self.assertEqual(repository.mark_stale_devices(60),1)

        stale=[a for a in connection.alerts if a["kind"]=="DEVICE_STALE" and not a["resolved"]]
        self.assertEqual(len(stale),1)
        self.assertEqual(stale[0]["tank_id"],16)
        self.assertIn("GUMA-DEVICE-001",stale[0]["message"])
        alert_sql=[sql for sql,_ in connection.calls if "alerts" in sql.casefold()]
        self.assertTrue(alert_sql)
        self.assertTrue(all("sensor_id" not in sql.casefold() for sql in alert_sql))
        self.assertEqual(connection.commits,2)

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

    def test_failure_after_telemetry_insert_rolls_back_the_transaction(self):
        connection=FakeTelemetryConnection(); connection.fail_on_alert_insert=True
        repository=self.postgres_repository(connection)
        payload={"deviceId":"GUMA-DEVICE-001","distanceCm":8.0,"levelPercentage":10.0,
                 "validSamples":7,"status":"CRITICAL"}

        with self.assertRaisesRegex(RuntimeError,"alert insert failure"):
            repository.ingest_telemetry({**payload,"_rawPayload":payload})

        self.assertTrue(any(sql.startswith("INSERT INTO sensor_telemetry") for sql,_ in connection.calls))
        self.assertTrue(any(sql.startswith("INSERT INTO alerts") for sql,_ in connection.calls))
        self.assertEqual(connection.commits,0)
        self.assertEqual(connection.rollbacks,1)

    def test_parser_accepts_json_after_device_startup_text(self):
        payload = {"deviceId": "SEN-UL-001", "status": "FULL", "distanceCm": 42.5,
                   "levelPercentage": 75, "validSamples": 5}

        parsed = main.parse_telemetry_line("ESP32 boot complete\n" + json.dumps(payload))

        self.assertEqual(parsed["deviceId"], "SEN-UL-001")
        self.assertEqual(parsed["status"], "FULL")
        self.assertEqual(parsed["distanceCm"], 42.5)

    def test_normal_device_response_below_existing_low_threshold_is_classified_as_low(self):
        payload={"deviceId":"SEN-UL-001","status":"NORMAL","distanceCm":8.0,
            "levelPercentage":15.9,"validSamples":7}

        parsed=main.parse_telemetry_line(json.dumps(payload))
        repository=main.DemoRepository()
        repository.ingest_telemetry(parsed)

        self.assertEqual(parsed["status"],"LOW")
        self.assertEqual(parsed["_rawPayload"]["status"],"NORMAL")
        self.assertEqual(next(t for t in repository.tanks() if t.name=="TNK-001").status,"Warning")
        self.assertTrue(any(not a.resolved and a.title=="ESP32 water level low" for a in repository.alerts()))
        low_events,count=repository.telemetry_events(10,status="LOW")
        self.assertEqual(count,1)
        self.assertEqual(low_events[0]["reported_status"],"NORMAL")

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
        self.assertEqual(parsed["status"],"FULL")
        self.assertEqual(parsed["_rawPayload"]["status"],"FULL")

    def test_postgres_full_status_creates_one_informational_incident_and_normal_resolves_it(self):
        connection=FakeTelemetryConnection()
        repository=self.postgres_repository(connection)
        full={"deviceId":"GUMA-DEVICE-001","status":"FULL","distanceCm":2.3,
              "levelPercentage":100,"validSamples":7}
        normal={**full,"status":"NORMAL","distanceCm":3.6,"levelPercentage":90.3}

        repository.ingest_telemetry(full)
        repeated={**full,"distanceCm":2.1}
        repository.ingest_telemetry(repeated)
        active=[alert for alert in connection.alerts if not alert["resolved"]]
        self.assertEqual(len(active),1)
        self.assertEqual(active[0]["kind"],"WATER_LEVEL_FULL")
        self.assertEqual(active[0]["trigger_telemetry_id"],1)
        self.assertEqual(active[0]["latest_telemetry_id"],2)
        self.assertEqual(connection.tank_status,"FULL")
        repository.ingest_telemetry(normal)
        self.assertTrue(connection.alerts[0]["resolved"])
        self.assertEqual(connection.alerts[0]["trigger_telemetry_id"],1)
        self.assertEqual(connection.alerts[0]["latest_telemetry_id"],3)
        self.assertIsNotNone(connection.alerts[0]["resolved_at"])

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

    def test_demo_alert_acknowledgement_is_preserved_and_does_not_resolve(self):
        repository=main.DemoRepository()
        alert=next(alert for alert in repository.alerts() if not alert.resolved)

        repository.acknowledge_alert(alert.alert_id)

        self.assertTrue(alert.acknowledged)
        self.assertFalse(alert.resolved)

    def test_demo_low_water_incident_uses_recovery_hysteresis(self):
        repository=main.DemoRepository()
        repository.ingest_telemetry({"deviceId":"SEN-UL-001","status":"LOW","distanceCm":10,
            "levelPercentage":30,"validSamples":7})
        active=[a for a in repository.alerts() if not a.resolved and "water level low" in a.title]
        repository.ingest_telemetry({"deviceId":"SEN-UL-001","status":"NORMAL","distanceCm":10,
            "levelPercentage":37,"validSamples":7})

        self.assertEqual(len([a for a in repository.alerts() if not a.resolved and "water level low" in a.title]),1)
        self.assertFalse(active[0].resolved)
        repository.ingest_telemetry({"deviceId":"SEN-UL-001","status":"NORMAL","distanceCm":10,
            "levelPercentage":40,"validSamples":7})
        self.assertFalse(active[0].resolved)
        repository.ingest_telemetry({"deviceId":"SEN-UL-001","status":"NORMAL","distanceCm":10,
            "levelPercentage":41,"validSamples":7})
        self.assertTrue(active[0].resolved)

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
            QTest.qWait(2600)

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
