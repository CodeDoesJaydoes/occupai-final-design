"""Small, dependency-free helpers for camera-only crossing diagnostics."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class CrossingEvent:
    """One tracked centre crossing a configured horizontal line."""

    frame_index: int
    track_id: int
    direction: str
    camera_decision: str


@dataclass
class _TrackState:
    stable_side: int
    origin_y: float
    origin_x: float | None
    last_event_frame: int | None = None


def parse_source(raw_source: str) -> int | str:
    """Interpret a non-negative integer as a webcam index; retain paths/URLs."""

    stripped = raw_source.strip()
    if stripped.isdigit():
        return int(stripped)
    return stripped


class CrossingCounter:
    """Count stable line crossings for tracked people.

    This counter uses hysteresis: a tracked point must leave the dead band on the
    opposite side of the line before a crossing is accepted. When x coordinates
    are supplied, it also rejects tracks whose sideways travel exceeds their
    motion normal to the line. It is a camera-only diagnostic and is not the
    project's final fused occupancy logic.
    """

    def __init__(
        self,
        *,
        line_y: float = 0.5,
        margin: float = 0.04,
        gate_x_min: float = 0.0,
        gate_x_max: float = 1.0,
        minimum_travel: float = 0.18,
        minimum_normal_motion_ratio: float = 1.0,
        entry_direction: str = "top_to_bottom",
        cooldown_frames: int = 12,
    ) -> None:
        if not 0.0 < line_y < 1.0:
            raise ValueError("line_y must be between 0 and 1")
        if not 0.0 <= margin < 0.5:
            raise ValueError("margin must be in [0, 0.5)")
        if line_y - margin <= 0.0 or line_y + margin >= 1.0:
            raise ValueError("line_y plus/minus margin must remain inside the frame")
        if not 0.0 <= gate_x_min < gate_x_max <= 1.0:
            raise ValueError("gate_x_min and gate_x_max must define a valid frame region")
        if not 0.0 < minimum_travel <= 1.0:
            raise ValueError("minimum_travel must be greater than 0 and at most 1")
        if not 0.0 <= minimum_normal_motion_ratio <= 10.0:
            raise ValueError("minimum_normal_motion_ratio must be between 0 and 10")
        if entry_direction not in {"top_to_bottom", "bottom_to_top"}:
            raise ValueError("entry_direction must be top_to_bottom or bottom_to_top")
        if cooldown_frames < 0:
            raise ValueError("cooldown_frames cannot be negative")
        self.line_y = line_y
        self.margin = margin
        self.gate_x_min = gate_x_min
        self.gate_x_max = gate_x_max
        self.minimum_travel = minimum_travel
        self.minimum_normal_motion_ratio = minimum_normal_motion_ratio
        self.entry_direction = entry_direction
        self.cooldown_frames = cooldown_frames
        self.entries = 0
        self.exits = 0
        self._tracks: dict[int, _TrackState] = {}

    def side(self, y_normalized: float) -> int:
        """Return -1 above, +1 below, or 0 inside the hysteresis band."""

        if y_normalized < self.line_y - self.margin:
            return -1
        if y_normalized > self.line_y + self.margin:
            return 1
        return 0

    def update(
        self,
        track_id: int,
        y_normalized: float,
        frame_index: int,
        x_normalized: float | None = None,
    ) -> CrossingEvent | None:
        """Update one track and return a doorway crossing, if any.

        When an x coordinate is supplied, observations outside the configured
        doorway gate are discarded and cannot seed a later crossing. The x/y
        displacement is also used to reject motion primarily across the frame.
        """

        if x_normalized is not None:
            if not 0.0 <= x_normalized <= 1.0:
                raise ValueError("x_normalized must be between 0 and 1")
            if not self.gate_x_min <= x_normalized <= self.gate_x_max:
                self._tracks.pop(track_id, None)
                return None

        current_side = self.side(y_normalized)
        if current_side == 0:
            return None
        state = self._tracks.get(track_id)
        if state is None:
            self._tracks[track_id] = _TrackState(
                stable_side=current_side,
                origin_y=y_normalized,
                origin_x=x_normalized,
            )
            return None
        if state.stable_side == current_side:
            if current_side == -1:
                if y_normalized < state.origin_y:
                    state.origin_y = y_normalized
                    state.origin_x = x_normalized
            else:
                if y_normalized > state.origin_y:
                    state.origin_y = y_normalized
                    state.origin_x = x_normalized
            return None

        previous_side = state.stable_side
        state.stable_side = current_side
        travel = abs(y_normalized - state.origin_y)
        lateral_travel = (
            abs(x_normalized - state.origin_x)
            if x_normalized is not None and state.origin_x is not None
            else 0.0
        )
        state.origin_y = y_normalized
        state.origin_x = x_normalized
        if travel < self.minimum_travel:
            return None
        if travel < lateral_travel * self.minimum_normal_motion_ratio:
            return None
        if (
            state.last_event_frame is not None
            and frame_index - state.last_event_frame < self.cooldown_frames
        ):
            return None

        physical_direction = "top_to_bottom" if previous_side == -1 else "bottom_to_top"
        camera_decision = (
            "entry" if physical_direction == self.entry_direction else "exit"
        )
        if camera_decision == "entry":
            self.entries += 1
        else:
            self.exits += 1
        state.last_event_frame = frame_index
        return CrossingEvent(
            frame_index=frame_index,
            track_id=track_id,
            direction=physical_direction,
            camera_decision=camera_decision,
        )

    @property
    def tracked_ids(self) -> set[int]:
        """Return IDs observed by the counter."""

        return set(self._tracks)


def source_kind(source: int | str) -> str:
    """Classify a source for output and validation behaviour."""

    if isinstance(source, int):
        return "webcam"
    lowered = source.casefold()
    if lowered.startswith(("rtsp://", "rtmp://", "http://", "https://")):
        return "stream"
    suffix = Path(source).suffix.casefold()
    if suffix in {".bmp", ".jpeg", ".jpg", ".png", ".tif", ".tiff", ".webp"}:
        return "image"
    return "video"
