"""Geometry shared by DOM and native Set-of-Mark detectors."""

from __future__ import annotations

import math


def visible_bbox(
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    width: int,
    height: int,
) -> list[float] | None:
    """Clip to the frame before normalizing so even a partial control is tappable."""
    if width <= 0 or height <= 0 or not all(map(math.isfinite, (x1, y1, x2, y2))):
        return None
    x1, y1 = max(0, x1), max(0, y1)
    x2, y2 = min(width, x2), min(height, y2)
    if x2 <= x1 or y2 <= y1:
        return None
    return [x1 / width, y1 / height, x2 / width, y2 / height]
