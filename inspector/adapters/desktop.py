from __future__ import annotations

import dataclasses
import io
import time

from ..config import Config
from ..models import ActionType, Element
from ..sandbox import E2BSandbox
from .base import InputAction, SurfaceAdapter


class DesktopAdapter(SurfaceAdapter):
    """Shared E2B-desktop behavior for the Linux plane (web + Electron).

    Subclasses implement `launch` and `is_ready`; everything else is the same
    sandbox-backed screenshot/input/logs path.
    """

    cdp_port: int

    def __init__(self, config: Config):
        self.config = config
        self.sandbox = E2BSandbox(config)
        self.project = None
        self._window_id: str | None = None
        self._window_rect: tuple[int, int, int, int] | None = None
        self._last_crop: tuple[int, int, int, int] | None = None

    def _window_geometry(self) -> tuple[int, int, int, int] | None:
        if not self._window_id:
            return None
        res = self.sandbox.run_sync(
            f"xdotool getwindowgeometry --shell {self._window_id} 2>/dev/null || true"
        )
        if not (res and getattr(res, "stdout", "")):
            return None
        vals: dict[str, str] = {}
        for line in res.stdout.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                vals[k.strip()] = v.strip()
        try:
            return int(vals["X"]), int(vals["Y"]), int(vals["WIDTH"]), int(vals["HEIGHT"])
        except (KeyError, ValueError):
            return None

    def screenshot(self) -> bytes:
        """Crop the full-desktop screenshot to just the app window."""
        png = self.sandbox.screenshot()
        geo = self._window_geometry() or self._window_rect
        self._last_crop = None
        if geo is None:
            return png
        x, y, w, h = geo
        from PIL import Image  # lazy

        im = Image.open(io.BytesIO(png)).convert("RGB")
        box = (max(x, 0), max(y, 0), min(x + w, im.width), min(y + h, im.height))
        if box[2] <= box[0] or box[3] <= box[1]:
            return png
        self._window_rect = geo
        self._last_crop = (box[0], box[1], box[2] - box[0], box[3] - box[1])
        out = io.BytesIO()
        im.crop(box).save(out, format="PNG")
        return out.getvalue()

    def screen_size(self) -> tuple[int, int]:
        # Coordinates are computed against the cropped image, so report its size.
        if self._last_crop:
            return self._last_crop[2], self._last_crop[3]
        return self.sandbox.screen_size()

    def detect_elements(self, screenshot: bytes) -> list[Element] | None:
        from .cdp import dom_elements

        if not self._last_crop or not self._window_rect:
            return None
        return dom_elements(self.sandbox, self.cdp_port, self._window_rect, self._last_crop) or None

    def rendered_elements(self) -> list[str]:
        return [e.label for e in self.detect_elements(b"") or [] if e.label]

    def logs(self) -> list[str]:
        return self.sandbox.drain_logs()

    def teardown(self) -> None:
        self.sandbox.kill()

    def input(self, action: InputAction) -> None:
        # Translate crop-relative coords back to absolute desktop coords.
        if self._last_crop:
            x0, y0, _, _ = self._last_crop
            action = dataclasses.replace(
                action,
                x=None if action.x is None else action.x + x0,
                y=None if action.y is None else action.y + y0,
                to_x=None if action.to_x is None else action.to_x + x0,
                to_y=None if action.to_y is None else action.to_y + y0,
            )
        t = action.type
        if t == ActionType.CLICK:
            self.sandbox.left_click(action.x, action.y)
        elif t == ActionType.DOUBLE_CLICK:
            self.sandbox.double_click(action.x, action.y)
        elif t == ActionType.TYPE:
            # focus the target field first — typing without focus drops the keystrokes,
            # so form inputs never fill and form-dependent bugs never trigger.
            if action.x is not None and action.y is not None:
                self.sandbox.left_click(action.x, action.y)
                time.sleep(0.15)
            self.sandbox.write(action.text or "")
        elif t == ActionType.KEY:
            self.sandbox.press(action.key or "")
        elif t == ActionType.SCROLL:
            self.sandbox.scroll(action.direction, action.amount)
        elif t == ActionType.DRAG:
            self.sandbox.drag((action.x, action.y), (action.to_x, action.to_y))
        elif t == ActionType.WAIT:
            pass
