from __future__ import annotations

import sys
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from occupancy_counter.vision.crossing import (  # noqa: E402
    CrossingCounter,
    parse_source,
    source_kind,
)


class SourceParsingTests(unittest.TestCase):
    def test_numeric_source_is_webcam(self) -> None:
        self.assertEqual(parse_source("0"), 0)
        self.assertEqual(source_kind(parse_source("2")), "webcam")

    def test_media_sources_are_classified(self) -> None:
        self.assertEqual(source_kind(parse_source("sample.JPG")), "image")
        self.assertEqual(source_kind(parse_source("doorway.mp4")), "video")
        self.assertEqual(source_kind(parse_source("rtsp://camera.local/feed")), "stream")


class CrossingCounterTests(unittest.TestCase):
    def test_top_to_bottom_is_entry_by_default(self) -> None:
        counter = CrossingCounter(line_y=0.5, margin=0.05)
        self.assertIsNone(counter.update(7, 0.3, 0))
        self.assertIsNone(counter.update(7, 0.52, 1))
        event = counter.update(7, 0.7, 2)
        self.assertIsNotNone(event)
        assert event is not None
        self.assertEqual(event.camera_decision, "entry")
        self.assertEqual(event.direction, "top_to_bottom")
        self.assertEqual(counter.entries, 1)
        self.assertEqual(counter.exits, 0)

    def test_bottom_to_top_is_exit_by_default(self) -> None:
        counter = CrossingCounter(line_y=0.5, margin=0.05)
        counter.update(4, 0.8, 0)
        event = counter.update(4, 0.2, 8)
        self.assertIsNotNone(event)
        assert event is not None
        self.assertEqual(event.camera_decision, "exit")
        self.assertEqual(counter.exits, 1)

    def test_dead_band_jitter_does_not_count(self) -> None:
        counter = CrossingCounter(line_y=0.5, margin=0.08)
        for frame, y_value in enumerate((0.3, 0.48, 0.51, 0.46, 0.54, 0.4)):
            self.assertIsNone(counter.update(1, y_value, frame))
        self.assertEqual(counter.entries + counter.exits, 0)

    def test_entry_direction_can_be_reversed(self) -> None:
        counter = CrossingCounter(entry_direction="bottom_to_top")
        counter.update(3, 0.2, 0)
        event = counter.update(3, 0.8, 20)
        self.assertIsNotNone(event)
        assert event is not None
        self.assertEqual(event.camera_decision, "exit")

    def test_cooldown_suppresses_rapid_recount(self) -> None:
        counter = CrossingCounter(cooldown_frames=10)
        counter.update(9, 0.2, 0)
        self.assertIsNotNone(counter.update(9, 0.8, 2))
        self.assertIsNone(counter.update(9, 0.2, 5))
        self.assertEqual(counter.entries + counter.exits, 1)

    def test_movement_outside_doorway_gate_does_not_count(self) -> None:
        counter = CrossingCounter(gate_x_min=0.35, gate_x_max=0.65)
        counter.update(12, 0.2, 0, 0.10)
        self.assertIsNone(counter.update(12, 0.8, 8, 0.12))
        self.assertEqual(counter.entries + counter.exits, 0)

    def test_crossing_inside_doorway_gate_counts(self) -> None:
        counter = CrossingCounter(gate_x_min=0.35, gate_x_max=0.65)
        counter.update(12, 0.2, 0, 0.50)
        event = counter.update(12, 0.8, 8, 0.52)
        self.assertIsNotNone(event)
        self.assertEqual(counter.entries, 1)

    def test_sideways_walk_across_frame_does_not_count(self) -> None:
        counter = CrossingCounter(
            gate_x_min=0.20,
            gate_x_max=0.80,
            minimum_normal_motion_ratio=1.0,
        )
        counter.update(21, 0.38, 0, 0.22)
        event = counter.update(21, 0.62, 8, 0.72)
        self.assertIsNone(event)
        self.assertEqual(counter.entries + counter.exits, 0)

    def test_mostly_forward_doorway_motion_still_counts(self) -> None:
        counter = CrossingCounter(
            gate_x_min=0.20,
            gate_x_max=0.80,
            minimum_normal_motion_ratio=1.0,
        )
        counter.update(22, 0.25, 0, 0.42)
        event = counter.update(22, 0.75, 8, 0.55)
        self.assertIsNotNone(event)
        self.assertEqual(counter.entries, 1)

    def test_short_vertical_drift_does_not_count(self) -> None:
        counter = CrossingCounter(line_y=0.5, margin=0.04, minimum_travel=0.18)
        counter.update(2, 0.45, 0, 0.5)
        self.assertIsNone(counter.update(2, 0.56, 5, 0.5))
        self.assertEqual(counter.entries + counter.exits, 0)


if __name__ == "__main__":
    unittest.main()
