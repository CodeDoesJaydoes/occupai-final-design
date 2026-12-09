"""Stable room-occupancy counts derived from per-frame person detections."""

from __future__ import annotations

from collections import deque
from statistics import median_low


class StableRoomCounter:
    """Reduce single-frame detector flicker without accumulating crossing error.

    The first observation is reported immediately. Later values are the median
    of a short, odd-sized rolling window, so one missed or extra detection does
    not make the public room count jump.
    """

    def __init__(self, window_size: int = 5) -> None:
        if window_size < 1 or window_size % 2 == 0:
            raise ValueError("window_size must be a positive odd integer")
        self.window_size = window_size
        self._samples: deque[int] = deque(maxlen=window_size)
        self._count = 0

    @property
    def count(self) -> int:
        """Return the current stabilised people count."""

        return self._count

    def update(self, visible_people: int) -> int:
        """Add one raw frame count and return the stabilised room count."""

        if isinstance(visible_people, bool) or not isinstance(visible_people, int):
            raise TypeError("visible_people must be an integer")
        if visible_people < 0:
            raise ValueError("visible_people cannot be negative")
        self._samples.append(visible_people)
        self._count = int(median_low(self._samples))
        return self._count

    def reset(self) -> None:
        """Clear all temporal state and return the count to zero."""

        self._samples.clear()
        self._count = 0
