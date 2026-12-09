"""Explicit camera-area exclusions for fixed photographs; no liveness inference."""

import math


def validate_regions(value) -> tuple[tuple[float, float, float, float], ...]:
    if not isinstance(value, (list, tuple)) or len(value) > 12:
        raise ValueError("Mark at most 12 photograph areas.")
    regions = []
    for rect in value:
        if not isinstance(rect, (list, tuple)) or len(rect) != 4:
            raise ValueError("Each photograph area must be a rectangle.")
        if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) for v in rect):
            raise ValueError("Photograph coordinates must be finite numbers.")
        x1, y1, x2, y2 = map(float, rect)
        if not (0 <= x1 < x2 <= 1 and 0 <= y1 < y2 <= 1):
            raise ValueError("Photograph areas must stay inside the camera view.")
        regions.append((x1, y1, x2, y2))
    return tuple(regions)


def person_is_ignored(box, regions) -> bool:
    """Exclude only when one marked area contains at least 90% of a person box."""
    x1, y1, x2, y2 = box
    area = max(0, x2 - x1) * max(0, y2 - y1)
    if area <= 0:
        return False
    return any(
        max(0, min(x2, rx2) - max(x1, rx1))
        * max(0, min(y2, ry2) - max(y1, ry1)) >= 0.9 * area
        for rx1, ry1, rx2, ry2 in regions
    )
