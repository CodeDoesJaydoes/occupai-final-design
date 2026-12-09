from __future__ import annotations
import concurrent.futures
import json
import sys
import ssl
import socket
import tempfile
import threading
import unittest
import uuid
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT / "src"))
from occupancy_counter.hardware.server import create_hardware_server
from occupancy_counter.hardware.store import Store


class HardwareAPITests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.path=Path(self.temp.name)
        # Explicit two-node fixture; a new installation now starts with one node.
        (self.path / "credentials.json").write_text(json.dumps({"admin_token":"test-admin", "devices":{
            f"node-{n}":{"door_id":f"door-{n}","token":f"test-token-{n}"} for n in (1,2)}}))
        self.server=create_hardware_server(self.path,port=0)
        self.store=self.server.RequestHandlerClass.store
        self.credentials=self.store.credentials
        self.url=f"http://127.0.0.1:{self.server.server_port}"
        self.thread=threading.Thread(target=self.server.serve_forever,daemon=True)
        self.thread.start()
        self.boot=str(uuid.uuid4())
        self.config=str(uuid.uuid4())
        self.request("/configurations",self.configuration(),"node-1")

    def tearDown(self):
        self.server.shutdown();self.server.server_close();self.thread.join();self.temp.cleanup()

    def request(self,path,payload=None,identity="admin",raw=None,kind="application/json"):
        token=self.credentials["admin_token"] if identity=="admin" else self.credentials["devices"][identity]["token"] if identity in self.credentials["devices"] else "invalid"
        data=raw if raw is not None else json.dumps(payload).encode() if payload is not None else None
        request=Request(self.url+"/api/v1"+path,data=data,headers={"Authorization":f"Bearer {token}","Content-Type":kind})
        try:
            with urlopen(request,timeout=5) as response:return response.status,json.load(response)
        except HTTPError as response:return response.code,json.load(response)

    def configuration(self,node="node-1",version=None):
        return {"node_id":node,"config_version":version or self.config,"parameters":{"resolution":64,"frequency_hz":15,"baseline_mm":[2500]*64}}

    def event(self,sequence=1,direction="ENTER",node="node-1"):
        return {"event_id":str(uuid.uuid4()),"node_id":node,"door_id":"door-1" if node=="node-1" else "door-2","boot_id":self.boot,"sequence":sequence,"direction":direction,"crossing_started_monotonic_ms":100,"crossing_ended_monotonic_ms":500,"device_time_utc":None,"confidence":0.5,"quality_flags":["TIME_UNSYNCED"],"sensor_config_version":self.config,"firmware_version":"test-only","payload_schema_version":"1"}

    def initialise(self,count=0):
        self.assertEqual(self.request("/reconciliations",{"room_id":"room-1","count":count,"reason":"Controlled software test"})[0],200)

    def test_initial_occupancy_is_unknown_not_zero(self):
        state=self.request("/state")[1]
        self.assertIsNone(state["rooms"][0]["count"])
        self.assertIn("INITIAL_COUNT_REQUIRED",state["rooms"][0]["quality_flags"])
        self.assertEqual(state["ai_training"],"paused")

    def test_live_entry_exit_updates_persisted_count(self):
        self.initialise(2)
        self.assertEqual(self.request("/events",self.event(),"node-1")[0],200)
        self.assertEqual(self.request("/state")[1]["rooms"][0]["count"],3)
        self.request("/events",self.event(2,"EXIT"),"node-1")
        self.assertEqual(self.request("/state")[1]["rooms"][0]["count"],2)

    def test_1000_http_retries_have_one_side_effect(self):
        self.initialise()
        event=self.event()
        for i in range(1000):
            status,result=self.request("/events",event,"node-1")
            self.assertEqual(status,200)
            self.assertEqual(result["duplicate"],i>0)
        state=self.request("/state")[1]
        self.assertEqual(state["total_events"],1)
        self.assertEqual(state["rooms"][0]["count"],1)

    def test_reused_id_or_sequence_with_changed_payload_is_conflict(self):
        event=self.event();self.request("/events",event,"node-1")
        changed=event | {"direction":"EXIT"}
        self.assertEqual(self.request("/events",changed,"node-1")[0],409)
        changed=event | {"event_id":str(uuid.uuid4())}
        self.assertEqual(self.request("/events",changed,"node-1")[0],409)

    def test_reordered_delivery_flags_then_clears_sequence_gap(self):
        self.initialise(2)
        self.request("/events",self.event(2,"EXIT"),"node-1")
        self.assertTrue(self.request("/state")[1]["devices"][0]["sequence_gap"])
        self.request("/events",self.event(1,"ENTER"),"node-1")
        state=self.request("/state")[1]
        self.assertFalse(state["devices"][0]["sequence_gap"])
        self.assertEqual(state["rooms"][0]["count"],2)

    def test_two_devices_cannot_double_count_concurrent_retries(self):
        self.initialise()
        self.request("/configurations",self.configuration("node-2","config-two"),"node-2")
        events=[self.event(i+1) for i in range(10)]+[self.event(i+1,node="node-2") | {"sensor_config_version":"config-two"} for i in range(10)]
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            results=list(pool.map(lambda e:self.request("/events",e,e["node_id"]),events+events))
        self.assertTrue(all(code==200 for code,_ in results))
        self.assertEqual(self.request("/state")[1]["rooms"][0]["count"],20)
        self.assertEqual(self.request("/state")[1]["total_events"],20)

    def test_boot_id_allows_sequence_restart(self):
        self.initialise()
        self.request("/events",self.event(),"node-1")
        self.boot=str(uuid.uuid4());self.request("/events",self.event(),"node-1")
        self.assertEqual(self.request("/state")[1]["total_events"],2)

    def test_restart_rebuilds_count_and_deduplication(self):
        self.initialise(4);event=self.event();self.request("/events",event,"node-1")
        restored=Store(self.path / "tablepulse.sqlite3",self.credentials)
        self.assertEqual(restored.state()["rooms"][0]["count"],5)
        self.assertTrue(restored.ingest(event,"node-1")["duplicate"])

    def test_device_credentials_cannot_read_operator_state_or_correct_count(self):
        self.assertEqual(self.request("/state",identity="node-1")[0],401)
        self.assertEqual(self.request("/reconciliations",{"room_id":"room-1","count":0,"reason":"bad"},"node-1")[0],401)
        self.assertEqual(self.request("/events",self.event(),"invalid")[0],401)

    def test_device_cannot_impersonate_other_node_or_door(self):
        self.assertEqual(self.request("/events",self.event(node="node-2"),"node-1")[0],403)
        self.assertEqual(self.request("/events",self.event() | {"door_id":"door-2"},"node-1")[0],403)

    def test_uncalibrated_events_rejected_and_config_is_immutable(self):
        self.assertEqual(self.request("/events",self.event() | {"sensor_config_version":"missing"},"node-1")[0],409)
        changed=self.configuration();changed["parameters"]["baseline_mm"][0]=2000
        self.assertEqual(self.request("/configurations",changed,"node-1")[0],409)
        self.assertEqual(self.request("/configurations",self.configuration(),"node-1")[0],200)

    def test_invalid_events_never_reach_ledger(self):
        for change in ({"sequence":True},{"sequence":-1},{"sequence":2**65},{"direction":"AMBIGUOUS"},{"confidence":2},{"event_id":"x"},{"crossing_ended_monotonic_ms":1},{"quality_flags":[]},{"device_time_utc":"2026-01-01T00:00:00"},{"payload_schema_version":"99"}):
            self.assertEqual(self.request("/events",self.event() | change,"node-1")[0],400,change)
        self.assertEqual(self.request("/state")[1]["total_events"],0)

    def test_bad_json_content_type_and_size_are_rejected(self):
        for raw,kind,code in ((b"{","application/json",400),(b"[]","application/json",400),(b'{"x":NaN}',"application/json",400),(b"{}","text/plain",415),(b"x"*17000,"application/json",413)):
            self.assertEqual(self.request("/heartbeat",identity="node-1",raw=raw,kind=kind)[0],code)

    def test_underflow_retains_signed_balance_and_flags_error(self):
        self.initialise();self.request("/events",self.event(direction="EXIT"),"node-1")
        room=self.request("/state")[1]["rooms"][0]
        self.assertEqual(room["count"],0);self.assertEqual(room["raw_balance"],-1)
        self.assertIn("COUNT_OUT_OF_BOUNDS",room["quality_flags"])
        self.request("/events",self.event(2),"node-1")
        room=self.request("/state")[1]["rooms"][0]
        self.assertEqual(room['count'],1);self.assertEqual(room['raw_balance'],0)
        self.assertIn('COUNT_OUT_OF_BOUNDS',room['quality_flags'])

    def test_heartbeat_offline_fault_and_lost_events_are_visible(self):
        self.initialise()
        health={"node_id":"node-1","state":"queue_full","firmware_version":"test","diagnostics":{"lost_events":1}}
        self.assertEqual(self.request("/heartbeat",health,"node-1")[0],200)
        state=self.request("/state")[1]
        self.assertTrue(state["devices"][0]["online"])
        self.assertIn("LOST_EVENTS:node-1",state["rooms"][0]["quality_flags"])
        with self.store.connect() as db:db.execute("UPDATE device_health SET observed_at='2000-01-01T00:00:00Z'")
        self.assertFalse(self.request("/state")[1]["devices"][0]["online"])

    def test_manual_corrections_leave_event_audit_intact(self):
        self.initialise();self.request("/events",self.event(),"node-1")
        self.initialise(5)
        self.assertEqual(self.request("/state")[1]["rooms"][0]["count"],5)
        self.assertEqual(self.request("/state")[1]["total_events"],1)
        with self.store.connect() as db:self.assertEqual(db.execute("SELECT COUNT(*) FROM reconciliations").fetchone()[0],2)

    def test_pending_events_prevent_manual_reconciliation(self):
        health={"node_id":"node-1","state":"ready","firmware_version":"test","diagnostics":{"queued_events":2}}
        self.request("/heartbeat",health,"node-1")
        self.assertEqual(self.request("/reconciliations",{"room_id":"room-1","count":0,"reason":"Counted"})[0],409)
        health["diagnostics"]["queued_events"]=0;self.request("/heartbeat",health,"node-1")
        self.initialise()
        self.request("/events",self.event(2),"node-1")
        self.assertEqual(self.request("/reconciliations",{"room_id":"room-1","count":2,"reason":"Counted"})[0],409)

    def test_lan_requires_explicit_bench_mode_or_tls(self):
        with self.assertRaisesRegex(ValueError,"TLS"):
            create_hardware_server(self.path,host="0.0.0.0",port=0)

    def test_dashboard_and_health_respond(self):
        self.assertEqual(self.request("/health",identity="invalid")[0],200)
        with urlopen(self.url,timeout=5) as response:
            self.assertIn(b"Doorway nodes",response.read())
            self.assertIn("frame-ancestors 'none'",response.headers["Content-Security-Policy"])

    def test_tls_accepts_trusted_certificate_and_rejects_untrusted(self):
        cert=ROOT / "data/hardware/tls/server.crt"
        key=ROOT / "data/hardware/tls/server.key"
        if not cert.exists():self.skipTest("No local lab TLS certificate provisioned")
        server=create_hardware_server(self.path,port=0,cert=str(cert),key=str(key))
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        try:
            url=f"https://127.0.0.1:{server.server_port}/api/v1/health"
            context=ssl.create_default_context(cafile=str(cert))
            with urlopen(url,context=context,timeout=5) as response:self.assertTrue(json.load(response)["ok"])
            with self.assertRaises(URLError):urlopen(url,timeout=5)
        finally:server.shutdown();server.server_close();thread.join()

    def test_unfinished_tls_handshake_does_not_block_other_clients(self):
        cert=ROOT / "data/hardware/tls/server.crt"
        key=ROOT / "data/hardware/tls/server.key"
        if not cert.exists():self.skipTest("No local lab TLS certificate provisioned")
        server=create_hardware_server(self.path,port=0,cert=str(cert),key=str(key))
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        stalled=socket.create_connection(("127.0.0.1",server.server_port),timeout=2)
        try:
            url=f"https://127.0.0.1:{server.server_port}/api/v1/health"
            context=ssl.create_default_context(cafile=str(cert))
            with urlopen(url,context=context,timeout=2) as response:
                self.assertTrue(json.load(response)["ok"])
        finally:
            stalled.close();server.shutdown();server.server_close();thread.join()


if __name__=="__main__":unittest.main()
