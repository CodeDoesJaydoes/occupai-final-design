from __future__ import annotations

import sys
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from occupancy_counter.vision.room_count import StableRoomCounter


class StableRoomCounterTests(unittest.TestCase):
    def test_reports_first_frame_immediately(self) -> None:
        counter = StableRoomCounter()
        self.assertEqual(counter.update(4), 4)

    def test_ignores_one_frame_missed_detection(self) -> None:
        counter = StableRoomCounter()
        self.assertEqual([counter.update(value) for value in (3, 3, 2, 3, 3)], [3] * 5)

    def test_changes_after_a_sustained_new_count(self) -> None:
        counter = StableRoomCounter(window_size=5)
        values = [counter.update(value) for value in (2, 2, 2, 3, 3, 3)]
        self.assertEqual(values[-2:], [2, 3])

    def test_reset_clears_history(self) -> None:
        counter = StableRoomCounter()
        counter.update(7)
        counter.reset()
        self.assertEqual(counter.count, 0)
        self.assertEqual(counter.update(1), 1)

    def test_rejects_invalid_values_and_window(self) -> None:
        with self.assertRaises(ValueError):
            StableRoomCounter(window_size=4)
        counter = StableRoomCounter()
        with self.assertRaises(ValueError):
            counter.update(-1)
        with self.assertRaises(TypeError):
            counter.update(1.5)  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
