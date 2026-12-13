from __future__ import annotations

import io
import re
import subprocess
import time
from xml.etree import ElementTree

from ..config import Config
from ..models import ActionType, Element, Surface
from ..perception.geometry import visible_bbox
from .base import InputAction, SurfaceAdapter

# Android keyevent codes for the keys the loop emits (input keyevent <code>).
_KEYCODES = {
    "Return": 66, "Enter": 66, "Tab": 61, "Escape": 111, "Back": 4,
    "Backspace": 67, "Home": 3, "Space": 62, "Delete": 67,
}

# uiautomator classes that are interactive even without clickable="true".
_INTERACTIVE_CLASSES = ("Button", "EditText", "CheckBox", "Switch", "SeekBar", "Spinner")
_BOUNDS = re.compile(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]")
# A fresh file per dump prevents stale taps after a failed dump and isolates
# concurrent sessions. Keep the hierarchy off shared storage.
_DUMP_UI = (
    'xml=$(mktemp /data/local/tmp/inspector-XXXXXX) || exit 1; '
    "trap 'rm -f \"$xml\"' EXIT; "
    'uiautomator dump "$xml" >/dev/null && cat "$xml"'
)


class AndroidAdapter(SurfaceAdapter):
    """Drive a local emulator or attached Android device over adb.

    Same SurfaceAdapter contract as web/Electron — only the transport changes:
    screencap = eyes, `input` = hands, logcat = ears, uiautomator = the "DOM".
    The device-touching calls go through AdbTransport (mockable); the parsing/command
    helpers are pure and unit-tested with no device.
    """

    surface = Surface.ANDROID

    def __init__(self, config: Config, adb=None):
        self.config = config
        self.adb = adb           # AdbTransport; created in launch() if not injected
        self.plane = None
        self.package: str | None = None
        self._last_pid: str | None = None
        self.activity: str | None = None
        self._size: tuple[int, int] | None = None
        self.screen_title = ""
        self._field_values = {}

    # --- lifecycle ---
    def launch(self, repo_path: str, dev_command: str | None = None) -> None:
        # ATTACH mode: an already-installed app on a running (or AVD-bootable) emulator.
        # Skips the source build entirely — drive what's already on the device.
        if getattr(self.config, "android_package", None):
            self._launch_attached()
            return

        # 1) build the APK from source (gradle / expo prebuild), locally
        from ..android_build import AndroidBuilder

        build = AndroidBuilder(self.config).build(repo_path)
        self.package, self.activity = build.package, build.activity

        # 2) boot the local Android Emulator (no remote host / SSH / kernel modules)
        #    and get a LOCAL adb transport to it.
        self.plane = self._make_runtime()
        serial = self.plane.start()                 # emulator -avd … → "emulator-5554"
        self.adb = self.adb or self._make_transport(serial)
        self.adb.wait_for_device()

        # 3) keep the screen awake, install + launch; clear logcat first
        self._wake()
        self.adb.install(build.apk_path)
        self.adb.shell("logcat -c")
        self.adb.shell(f"am start -n {self.package}/{self.activity}")

    def _launch_attached(self) -> None:
        """Attach to an already-installed package — no build, no install.

        Picks a device (configured serial → first running emulator → boot the AVD),
        resolves the app's launch activity, wakes the screen, and starts it. Only boots
        (and therefore later stops) the emulator if none was already running.
        """
        self.package = self.config.android_package
        serial = self._resolve_serial()
        if serial:
            self.adb = self.adb or self._make_transport(serial)  # attach to existing
        else:
            self.plane = self._make_runtime()                    # boot the AVD ourselves
            serial = self.plane.start()
            self.adb = self.adb or self._make_transport(serial)
        self.adb.wait_for_device()

        self._wake()
        component = self.config.android_activity or resolve_component(
            self.adb.shell(f"cmd package resolve-activity --brief {self.package}")
        )
        self.activity = component
        self.adb.shell("logcat -c")
        if component:
            self.adb.shell(f"am start -n {component}")
        else:  # no resolvable activity → launcher intent
            self.adb.shell(
                f"monkey -p {self.package} -c android.intent.category.LAUNCHER 1"
            )

    def _resolve_serial(self) -> str | None:
        """The device to attach to: configured serial, else the first running one.
        None means 'nothing running' → the caller boots an AVD."""
        if self.config.android_serial:
            return self.config.android_serial
        try:
            from ..planes.android import _sdk_bin
            out = subprocess.run(
                [_sdk_bin("platform-tools", "adb"), "devices"],
                capture_output=True, text=True, timeout=15,
            ).stdout
        except Exception:
            return None
        return first_device_serial(out)

    def is_ready(self, timeout_s: float = 60.0) -> bool:
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            out = self.adb.shell("dumpsys activity activities | grep -E 'mResumedActivity|ResumedActivity'")
            if self.package and self.package in out:
                self._wake()        # display ON before the first screencap
                time.sleep(1.0)     # let the first frame paint
                return True
            time.sleep(1.0)
        return False

    def _wake(self) -> None:
        """Keep the display on + unlocked so screencap never returns an empty (asleep)
        frame — the failure that made OmniParser reject the image. Idempotent."""
        self.adb.shell("svc power stayon true")
        self.adb.shell("input keyevent KEYCODE_WAKEUP")
        self.adb.shell("wm dismiss-keyguard")

    # --- eyes ---
    def screenshot(self) -> bytes:
        # PNG straight from SurfaceFlinger's framebuffer — no desktop, no crop
        return self.adb.exec_out("screencap -p")

    def screen_size(self) -> tuple[int, int]:
        if self._size is None:
            self._size = parse_wm_size(self.adb.shell("wm size")) or (1080, 1920)
        return self._size

    # --- hands ---
    def input(self, action: InputAction) -> None:
        t = action.type
        # guard against None coords interpolating the literal "None" into the shell cmd
        if t in (ActionType.CLICK, ActionType.DOUBLE_CLICK, ActionType.DRAG):
            if action.x is None or action.y is None:
                return
        if t == ActionType.DRAG and (action.to_x is None or action.to_y is None):
            return
        if t in (ActionType.CLICK, ActionType.DOUBLE_CLICK):
            self.adb.shell(f"input tap {action.x} {action.y}")
            if t == ActionType.DOUBLE_CLICK:
                self.adb.shell(f"input tap {action.x} {action.y}")
        elif t == ActionType.TYPE:
            if action.x is not None and action.y is not None:
                self.adb.shell(f"input tap {action.x} {action.y}")
            self.adb.shell(f"input text {escape_text(action.text or '')}")
        elif t == ActionType.KEY:
            code = keycode(action.key)
            if code is None:
                raise ValueError("Unsupported Android key")
            self.adb.shell(f"input keyevent {code}")
        elif t == ActionType.SCROLL:
            cx, cy = self._center()
            dist = 600 if action.direction != "up" else -600
            self.adb.shell(f"input swipe {cx} {cy} {cx} {cy - dist} 300")
        elif t == ActionType.DRAG:
            if None not in (action.x, action.y, action.to_x, action.to_y):
                self.adb.shell(f"input swipe {action.x} {action.y} {action.to_x} {action.to_y} 300")
        elif t == ActionType.WAIT:
            time.sleep(1.0)

    # --- ears (the deterministic crash/error signal) ---
    def logs(self) -> list[str]:
        # A crash removes the process before we read its stack. Keep its last PID
        # so logcat still selects the app instead of every AndroidRuntime process.
        pid = self.adb.shell(f"pidof -s {self.package}").strip() if self.package else ""
        if pid.isdigit():
            self._last_pid = pid
        raw = self.adb.logcat("crash,main", pid=self._last_pid)
        lines = [ln for ln in raw.splitlines() if ln.strip()]
        if not self._last_pid and self.package:
            lines = filter_app_logs(lines, self.package)
        return lines

    def _hierarchy(self) -> str:
        try:
            return self.adb.shell(_DUMP_UI, timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            return ""

    def detect_elements(self, screenshot: bytes) -> list[Element] | None:
        # wm size reports the natural orientation even when the display rotates.
        # Both uiautomator and input tap use the current framebuffer coordinates.
        from PIL import Image

        try:
            with Image.open(io.BytesIO(screenshot)) as frame:
                self._size = frame.size
        except (OSError, ValueError):
            pass  # use the last known size or wm size
        self.screen_title = ""
        self._field_values = {}
        root = _parse_hierarchy(self._hierarchy())
        if root is None:
            return None
        foreground = root.find("node")
        if self.package and foreground is not None and foreground.get("package") not in (
            None, "", self.package,
        ):
            return []  # e.g. launcher icons after the activity crashed
        content = root.find(".//node[@resource-id='android:id/content']")
        headings = content if content is not None else root
        self.screen_title = next((n.get("text") for n in headings.iter("node")
                                  if not n.get("resource-id", "").endswith("/action_bar_title")
                                  and n.get("class", "").endswith("TextView")
                                  and n.get("text") and n.get("password") != "true"), "")
        return _tap_targets(root, *self.screen_size(), self._field_values) or None

    def control_state(self, element_id: int) -> dict:
        if element_id in self._field_values:
            return {"value": self._field_values[element_id]}
        return {}

    def rendered_elements(self) -> list[str]:
        return parse_uiautomator_labels(self._hierarchy())

    def teardown(self) -> None:
        try:
            if self.adb and self.package:
                self.adb.shell(f"am force-stop {self.package}")
        finally:
            if self.plane:
                self.plane.stop()

    # --- helpers ---
    def _center(self) -> tuple[int, int]:
        w, h = self.screen_size()
        return w // 2, h // 2

    def _make_runtime(self):
        """Pick the Android runtime. Default = local emulator (this machine); set
        ANDROID_RUNTIME=redroid for the remote container plane."""
        from ..planes.android import LocalEmulatorRuntime, RedroidRuntime
        if getattr(self.config, "android_runtime", "local") == "redroid":
            return RedroidRuntime(self.config)
        return LocalEmulatorRuntime(self.config)

    def _make_transport(self, serial: str):
        from ..adb import AdbTransport
        # local emulator → local adb (no SSH); SSH is only for the remote redroid plane.
        if getattr(self.config, "android_runtime", "local") == "redroid":
            return AdbTransport(
                serial=serial,
                ssh_host=getattr(self.config, "android_ssh_host", None),
                ssh_user=getattr(self.config, "android_ssh_user", None),
                ssh_key=getattr(self.config, "android_ssh_key", None),
            )
        from ..planes.android import _sdk_bin

        return AdbTransport(serial=serial, adb_bin=_sdk_bin("platform-tools", "adb"))


# --- pure helpers (unit-tested, no device) ---

def first_device_serial(out: str) -> str | None:
    """First ready device serial from `adb devices` output (skips offline/unauthorized).
    Pure — used by attach mode to find a running emulator without booting one."""
    for line in (out or "").splitlines():
        line = line.strip()
        if not line or line.startswith("List of devices"):
            continue
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "device":
            return parts[0]
    return None


def resolve_component(out: str) -> str | None:
    """The `pkg/activity` component from `cmd package resolve-activity --brief`. Pure.
    The component is the last non-empty line that looks like `a.b.c/.Activity`."""
    for line in reversed((out or "").splitlines()):
        line = line.strip()
        if "/" in line and " " not in line and "=" not in line:
            return line
    return None


def filter_app_logs(lines: list[str], package: str) -> list[str]:
    """Keep only the app's lines + crash markers when no pid is available (app crashed).
    Drops unrelated background-process noise. Pure."""
    out = []
    for ln in lines:
        if (package and package in ln) or "AndroidRuntime" in ln or "FATAL" in ln:
            out.append(ln)
    return out


def keycode(key: str | None) -> int | None:
    if not key:
        return None
    if key in _KEYCODES:
        return _KEYCODES[key]
    return int(key) if str(key).isdigit() else None


def escape_text(text: str) -> str:
    """Quote text for `adb shell input text`: spaces become %s, then shell-quote."""
    import shlex
    return shlex.quote(text.replace(" ", "%s"))


def parse_wm_size(out: str) -> tuple[int, int] | None:
    """Parse `wm size` → (w, h). Prefers an Override size over Physical if present."""
    matches = re.findall(r"(\d+)x(\d+)", out or "")
    if not matches:
        return None
    w, h = matches[-1]  # Override line (if any) is printed last
    return int(w), int(h)


def _parse_hierarchy(xml: str) -> ElementTree.Element | None:
    xml = _extract_hierarchy(xml)
    if not xml:
        return None
    try:
        return ElementTree.fromstring(xml)
    except ElementTree.ParseError:
        return None


def _controls(root: ElementTree.Element):
    """Yield interactive nodes in tree order, including controls with no text."""
    for node in root.iter("node"):
        a = node.attrib
        if a.get("visible-to-user") == "false":
            continue
        role = a.get("class", "").rsplit(".", 1)[-1]
        if (role.endswith(_INTERACTIVE_CLASSES) or a.get("clickable") == "true"
                or a.get("checkable") == "true" or a.get("long-clickable") == "true"):
            yield node, role.lower()


def _label(node: ElementTree.Element) -> str:
    # Compose often exposes a clickable parent with text on a child node.
    for child in node.iter("node"):
        a = child.attrib
        text = "" if a.get("password") == "true" else a.get("text", "")
        label = text.strip() or a.get("content-desc", "").strip() or a.get("hint", "").strip()
        if label:
            return label
    return ""


def parse_uiautomator_labels(xml: str) -> list[str]:
    """Distinct visible labels for the missing-element check, even on disabled controls."""
    root = _parse_hierarchy(xml)
    if root is None:
        return []
    return list(dict.fromkeys(label for node, _ in _controls(root) if (label := _label(node))))


def _tap_targets(root: ElementTree.Element, width: int, height: int, values=None) -> list[Element]:
    """Turn visible Android controls into numbered, screen-relative tap targets."""
    if width <= 0 or height <= 0:
        return []
    elements = []
    for node, role in _controls(root):
        bounds = _BOUNDS.fullmatch(node.get("bounds", ""))
        if not bounds or node.get("enabled") == "false":
            continue
        x1, y1, x2, y2 = map(int, bounds.groups())
        bbox = visible_bbox(x1, y1, x2, y2, width, height)
        if not bbox:
            continue
        label = _label(node) or node.get("resource-id", "").rsplit("/", 1)[-1]
        if values is not None and role.endswith("edittext") and node.get("password") != "true":
            values[len(elements)] = node.get("text", "")
        elements.append(Element(
            id=len(elements), label=label, role=role,
            bbox=bbox,
            interactivity=True, source="uiautomator", selector=node.get("resource-id", ""),
            caption=node.get("content-desc", "") or node.get("hint", ""),
            input_type="password" if node.get("password") == "true" else "",
        ))
    return elements


def _extract_hierarchy(xml: str) -> str | None:
    """Strip uiautomator's trailing 'dumped to:' chatter to the <hierarchy> span."""
    if not xml:
        return None
    start = xml.find("<hierarchy")
    end = xml.rfind("</hierarchy>")
    if start == -1 or end == -1:
        return None
    return xml[start : end + len("</hierarchy>")]
