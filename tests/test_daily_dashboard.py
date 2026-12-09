"""Daily dashboard projections over an isolated ledger; no physical sensor use."""
from datetime import datetime
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import URLError
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from occupancy_counter.hardware.store import ReadOnlyStore, Store
from occupancy_counter.ui.sensors import sensor_snapshot


class DailyDashboardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / "data/hardware/tablepulse.sqlite3"
        self.credentials = {"admin_token": "fixture-admin", "devices": {
            "node-1": {"door_id": "door-1", "token": "fixture-device"}}}
        self.store = Store(self.path, self.credentials)
        self.store.configuration({"node_id": "node-1", "config_version": "fixture",
                                  "parameters": {"resolution": 16, "frequency_hz": 10,
                                                 "baseline_mm": [2500] * 16}}, "node-1")
        self.boot = str(uuid.uuid4())
        clock = patch("occupancy_counter.hardware.store.datetime", wraps=datetime)
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        receiver = patch("occupancy_counter.ui.sensors.build_opener")
        receiver.start().return_value.open.side_effect = URLError("fixture offline")
        self.addCleanup(receiver.stop)
        self.at("2026-11-03T21:59:59.999Z")  # 23:59:59.999 SAST

    def at(self, value):
        self.clock.now.return_value = datetime.fromisoformat(value.replace("Z", "+00:00"))

    def event(self, sequence, direction="ENTER", **changes):
        value = dict(event_id=str(uuid.uuid4()), node_id="node-1", door_id="door-1",
                     boot_id=self.boot, sequence=sequence, direction=direction,
                     crossing_started_monotonic_ms=0, crossing_ended_monotonic_ms=20,
                     device_time_utc=None, confidence=0.5, quality_flags=["TIME_UNSYNCED"],
                     sensor_config_version="fixture", firmware_version="fixture",
                     payload_schema_version="1") | changes
        self.store.ingest(value, "node-1")
        return value

    def reconcile(self, count):
        self.store.reconcile({"room_id": "room-1", "count": count, "reason": "Fixture"})

    def room(self):
        return sensor_snapshot(self.root)["rooms"][0]

    def totals(self):
        room = self.room()
        return room["count"], room["entries"], room["exits"]

    def test_resets_at_exact_sast_midnight_without_any_write_or_restart(self):
        self.reconcile(4)
        self.event(1)
        self.event(2, "EXIT")
        before = self.room()
        self.assertEqual(self.totals(), (4, 1, 1))
        self.at("2026-11-03T22:00:00.000Z")
        after = self.room()
        self.assertEqual(self.totals(), (0, 0, 0))
        self.assertEqual(after["counting_day"], "2026-11-04")
        self.assertEqual(after["count_reset_at_utc"], "2026-11-03T22:00:00.000Z")
        self.assertEqual(after["count_reset_timezone"], "Africa/Johannesburg")
        self.assertEqual(after["count_basis"], "daily_reset")
        self.assertNotEqual(before["ledger_session"], after["ledger_session"])
        # The projection performs no reset writes or history deletions.
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM door_events").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM reconciliations").fetchone()[0], 1)
        self.assertEqual(self.store.state()["rooms"][0]["count"], 4)

    def test_first_event_at_midnight_counts_once_and_utc_midnight_does_not_reset(self):
        previous = self.event(1)
        self.at("2026-11-03T22:00:00.000Z")
        current = self.event(2)
        self.event(3)
        self.event(4, "EXIT")
        self.assertTrue(self.store.ingest(previous, "node-1")["duplicate"])
        self.assertTrue(self.store.ingest(current, "node-1")["duplicate"])
        self.assertEqual(self.totals(), (1, 2, 1))
        session = self.room()["ledger_session"]
        self.at("2026-11-04T00:00:00.000Z")
        self.assertEqual(self.totals(), (1, 2, 1))
        self.assertEqual(self.room()["ledger_session"], session)

    def test_manual_starting_count_applies_for_today_and_expires_next_midnight(self):
        self.at("2026-11-03T22:00:00.000Z")
        self.event(1)
        self.event(2)
        session = self.room()["ledger_session"]
        self.at("2026-11-04T08:00:00.000Z")
        self.reconcile(7)
        self.event(3)
        self.event(4, "EXIT")
        self.assertEqual(self.totals(), (7, 3, 1))
        self.assertEqual(self.room()["count_basis"], "reconciliation")
        self.assertNotEqual(self.room()["ledger_session"], session)
        self.at("2026-11-04T22:00:00.000Z")
        self.assertEqual(self.totals(), (0, 0, 0))

    def test_reopening_after_days_offline_uses_current_day_and_retains_recent_history(self):
        self.reconcile(9)
        self.event(1)
        self.at("2026-11-07T07:00:00.000Z")
        self.store = Store(self.path, self.credentials)
        self.assertEqual(self.totals(), (0, 0, 0))
        state = sensor_snapshot(self.root)
        self.assertFalse(state["receiver_online"])
        self.assertEqual(state["total_events"], 1)
        self.assertEqual(len(state["events"]), 1)
        self.event(2)
        self.assertEqual(self.totals(), (1, 1, 0))
        again = ReadOnlyStore(self.path).state(daily=True)["rooms"][0]
        self.assertEqual(again["count"], 1)

    def test_event_day_uses_laptop_receipt_time_including_buffered_events(self):
        self.at("2026-11-03T22:00:00.000Z")
        self.event(1, device_time_utc="2026-11-03T21:59:00Z", quality_flags=[])
        self.assertEqual(self.totals(), (1, 1, 0))

    def test_underflow_keeps_signed_balance_and_quality_flags(self):
        self.at("2026-11-03T22:00:00.000Z")
        self.event(1, "EXIT")
        room = self.room()
        self.assertEqual(room["count"], 0)
        self.assertEqual(room["raw_balance"], -1)
        self.assertIn("COUNT_OUT_OF_BOUNDS", room["quality_flags"])
        self.event(2)
        self.assertEqual(self.totals(), (1, 1, 1))
        self.assertEqual(self.room()['raw_balance'],0)
        self.assertEqual(self.room()['boundary_adjustments'],1)
        self.assertIn('COUNT_OUT_OF_BOUNDS',self.room()['quality_flags'])

    def test_repeated_empty_exits_do_not_absorb_later_entries_or_duplicate_them(self):
        self.at('2026-11-03T22:00:00.000Z')
        self.event(1,'EXIT');self.event(2,'EXIT')
        entry=self.event(3)
        self.assertEqual(self.totals(),(1,1,2))
        self.assertTrue(self.store.ingest(entry,'node-1')['duplicate'])
        self.assertEqual(self.room()['count'],1)
        self.event(4)
        room=self.room()
        self.assertEqual(room['count'],2);self.assertEqual(room['raw_balance'],0)
        self.assertEqual(room['count_adjustment'],2)
        self.event(5,'EXIT');self.assertEqual(self.room()['count'],1)
        self.event(6,'EXIT');self.assertEqual(self.room()['count'],0)
        self.event(7,'EXIT');self.assertEqual(self.room()['count'],0)
        self.event(8);self.assertEqual(self.room()['count'],1)
        self.assertEqual(ReadOnlyStore(self.path).state(daily=True)['rooms'][0]['count'],1)

    def test_exits_reduce_visible_count_immediately_after_capacity_overflow(self):
        self.at('2026-11-03T22:00:00.000Z');self.reconcile(99)
        self.event(1);self.event(2)
        self.assertEqual(self.room()['count'],100)
        self.event(3,'EXIT')
        self.assertEqual(self.room()['count'],99);self.assertEqual(self.room()['raw_balance'],100)
        self.assertIn('COUNT_OUT_OF_BOUNDS',self.room()['quality_flags'])

    def test_new_verified_baseline_resets_boundary_adjustments_without_erasing_events(self):
        self.at('2026-11-03T22:00:00.000Z');self.event(1,'EXIT');self.event(2)
        self.assertEqual(self.room()['count'],1)
        self.reconcile(4)
        self.assertEqual(self.room()['boundary_adjustments'],0)
        self.event(3);self.assertEqual(self.room()['count'],5)
        self.event(4,'EXIT');self.assertEqual(self.room()['count'],4)
        with self.store.connect() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM door_events').fetchone()[0],4)


if __name__ == "__main__":
    unittest.main()
