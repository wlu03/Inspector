from __future__ import annotations

import json
import os
import shlex
import threading
import uuid

from ..config import Config
from ..models import ActionType, Element, Surface
from ..perception.geometry import visible_bbox
from ..planes.macos import MacOSPlane
from .base import InputAction, SurfaceAdapter

# Roles (lowercased, AX-prefix-stripped) that count as interactive for the a11y tree.
_INTERACTIVE_ROLES = {
    "button", "textfield", "securetextfield", "searchfield", "switch", "cell",
    "link", "slider", "stepper", "segmentedcontrol", "tab", "tabbar", "menuitem",
    "checkbox", "radiobutton", "textview", "picker", "pickerwheel", "keyboard",
    "popupbutton",
}
# HID usage codes for `idb ui key`.
_HID_KEYS = {
    "enter": 40, "return": 40, "tab": 43, "space": 44, "delete": 42,
    "backspace": 42, "escape": 41, "up": 82, "down": 81, "left": 80, "right": 79,
}
_DEFAULT_POINTS = (393, 852)  # iPhone 15-class default until idb describe refines it


# ---------------- pure helpers (unit-tested) ----------------

def ios_build_command(framework: str, flutter_bin: str = "flutter") -> str:
    """Build command (run in the remote app dir) for the simulator build."""
    if framework == "flutter":
        return f"{flutter_bin} build ios --simulator --debug"
    if framework in ("expo", "react-native", "rn"):
        return "npx react-native run-ios --simulator 2>/dev/null || npx expo run:ios"
    # apple-native (xcodeproj / Package.swift): xcodebuild auto-detects the project
    return (
        "xcodebuild -sdk iphonesimulator -configuration Debug "
        "-derivedDataPath ./build CODE_SIGNING_ALLOWED=NO build"
    )


def locate_app_command(framework: str) -> str:
    """Shell command that prints the built .app path (first match).

    Emits an ABSOLUTE path ($PWD) — later install/plutil commands run in a fresh
    subprocess without the build dir as cwd, so a relative ./build path would break.
    Output dir differs per framework: flutter → build/ios; RN → ios/build (run-ios
    self-installs, but we still locate the .app to read its bundle id); else ./build.
    """
    if framework == "flutter":
        root = "$PWD/build/ios"
    elif framework in ("expo", "react-native", "rn"):
        root = "$PWD/ios/build $PWD/build"
    else:
        root = "$PWD/build"
    return f"find {root} -maxdepth 6 -name '*.app' -type d 2>/dev/null | head -1"


def first_scheme(list_json: str) -> str | None:
    """First scheme from `xcodebuild -list -json`. Pure.

    xcodebuild needs -scheme when -derivedDataPath is set; the scheme is project-
    specific (= the xcodegen target name), so we detect it rather than guess.
    """
    try:
        d = json.loads(list_json)
        for key in ("project", "workspace"):
            schemes = (d.get(key) or {}).get("schemes") or []
            if schemes:
                return schemes[0]
    except Exception:
        pass
    return None


def parse_screen_points(describe_json: str) -> tuple[int, int]:
    """Device POINT dimensions from `idb describe --json`. Pure.

    Critical for the point-vs-pixel contract: idb taps use POINTS, simctl screenshots
    are PIXELS. screen_size() must return points so ratio*size lands a correct tap.
    """
    try:
        d = json.loads(describe_json)
        sd = d.get("screen_dimensions") or d.get("screen") or {}
        wp, hp = sd.get("width_points"), sd.get("height_points")
        if wp and hp:
            return int(wp), int(hp)
        w, h, dens = sd.get("width"), sd.get("height"), sd.get("density") or 1
        if w and h and dens:
            return int(w / dens), int(h / dens)
    except Exception:
        pass
    return _DEFAULT_POINTS


def first_iphone_udid(list_devices_json: str) -> str | None:
    """First available iPhone simulator UDID from `simctl list devices available -j`."""
    return (all_iphone_udids(list_devices_json) or [None])[0]


def all_iphone_udids(list_devices_json: str) -> list[str]:
    """Prefer booted iPhones, preserving simulator order within each group."""
    running: list[str] = []
    idle: list[str] = []
    try:
        data = json.loads(list_devices_json)
        for _runtime, devices in (data.get("devices") or {}).items():
            for dev in devices:
                if dev.get("isAvailable", True) and "iPhone" in (dev.get("name") or ""):
                    if dev.get("udid"):
                        group = running if dev.get("state") == "Booted" else idle
                        group.append(dev["udid"])
    except Exception:
        pass
    return running + idle


# Distinct simulators handed out one-per-agent so a parallel/multi-agent run boots a
# FLEET of simulators instead of colliding on the first available one (thread-safe).
_sim_lock = threading.Lock()
_sim_claimed: set[str] = set()


def _frame_of(node: dict) -> tuple[float, float, float, float] | None:
    """Extract (x, y, w, h) in points from an idb a11y node, defensively."""
    fr = node.get("frame")
    if isinstance(fr, dict):
        try:
            return float(fr["x"]), float(fr["y"]), float(fr["width"]), float(fr["height"])
        except (KeyError, TypeError, ValueError):
            pass
    ax = node.get("AXFrame")  # "{{x, y}, {w, h}}"
    if isinstance(ax, str):
        nums = [t for t in ax.replace("{", " ").replace("}", " ").replace(",", " ").split() if t]
        try:
            x, y, w, h = (float(nums[0]), float(nums[1]), float(nums[2]), float(nums[3]))
            return x, y, w, h
        except (IndexError, ValueError):
            pass
    return None


def _visible_nodes(describe_all_json: str, w_pts: int, h_pts: int):
    """Marks and value read-back share the same filtered node order."""
    try:
        nodes = json.loads(describe_all_json)
    except (TypeError, ValueError):
        return
    if not isinstance(nodes, list):
        return
    for node in nodes:
        if not isinstance(node, dict):
            continue
        frame = _frame_of(node)
        if not frame:
            continue
        x, y, w, h = frame
        bbox = visible_bbox(x, y, x + w, y + h, w_pts, h_pts)
        if bbox:
            yield node, bbox


def parse_describe_all(describe_all_json: str, w_pts: int, h_pts: int) -> list[Element]:
    """Parse idb accessibility frames relative to the simulator's point dimensions."""
    out: list[Element] = []
    for node, bbox in _visible_nodes(describe_all_json, w_pts, h_pts):
        label = (node.get("AXLabel") or node.get("AXValue") or node.get("title")
                 or node.get("help") or "")
        role = str(node.get("type") or node.get("role_description") or node.get("role") or "")
        role = role.lower().replace("ax", "").strip()
        enabled = bool(node.get("enabled", True))
        interactive = enabled and (role in _INTERACTIVE_ROLES)
        out.append(Element(
            id=len(out), label=str(label).strip(), role=role,
            bbox=bbox,
            interactivity=interactive, source="a11y",
            selector=str(node.get("AXUniqueId") or node.get("identifier") or ""),
        ))
    return out


def describe_value_at(
    describe_all_json: str, index: int, point_size: tuple[int, int] = _DEFAULT_POINTS,
) -> dict:
    """Read the control at a Set-of-Mark index for the input-integrity check."""
    for i, (node, _) in enumerate(_visible_nodes(describe_all_json, *point_size)):
        if i == index:
            return {
                "value": str(node.get("AXValue") or ""),
                "label": str(node.get("AXLabel") or ""),
                "role": str(node.get("type") or node.get("role") or ""),
            }
    return {}


def idb_tap_cmd(idb: str, udid: str, x: int, y: int) -> str:
    return f"{idb} ui tap --udid {shlex.quote(udid)} {x} {y}"


def idb_text_cmd(idb: str, udid: str, text: str) -> str:
    return f"{idb} ui text --udid {shlex.quote(udid)} {shlex.quote(text)}"


def idb_swipe_cmd(idb: str, udid: str, x1: int, y1: int, x2: int, y2: int, duration: float = 0.3) -> str:
    # --duration makes the swipe a deterministic drag, not a momentum flick.
    return f"{idb} ui swipe --udid {shlex.quote(udid)} {x1} {y1} {x2} {y2} --duration {duration}"


def idb_key_cmd(idb: str, udid: str, code: int) -> str:
    return f"{idb} ui key --udid {shlex.quote(udid)} {code}"


# ---------------- the adapter ----------------

class IOSAdapter(SurfaceAdapter):
    """Drive a simulator over simctl + idb, locally or over SSH."""

    surface = Surface.IOS
    REMOTE_APP_DIR = "/tmp/inspector-app"


    def __init__(self, config: Config):
        self.config = config
        self.LOG_FILE = f"/tmp/inspector_ios_{uuid.uuid4().hex}.log"
        self._stderr_seen = 0
        self._application = ""
        self.plane = MacOSPlane(
            base_image=config.macos_base_image, host=config.macos_host,
            user=config.macos_user, ssh_key=config.macos_ssh_key,
            local=(config.execution == "local"),
        )
        self.udid: str | None = config.macos_ios_udid
        self._booted_here = False
        self._claimed_here = False
        self.bundle_id: str | None = None
        self._idb = config.ios_idb_bin  # idb client binary (py3.10-3.12; not 3.14)
        self._flutter_bin = config.flutter_bin  # flutter binary for Flutter builds
        self._app_dir: str | None = None
        self._app_process: str | None = None  # executable name → log-stream predicate
        self._point_size: tuple[int, int] = _DEFAULT_POINTS
        self._log_seen = 0
        self.project = None

    # --- lifecycle ---
    def launch(self, repo_path: str, dev_command: str | None = None) -> None:
        self.plane.start()
        self.project = _detect_ios_project(repo_path)
        if self.plane.local:
            self._app_dir = repo_path  # build in place on the host — no upload
        else:
            self.plane.run_sync(f"rm -rf {self.REMOTE_APP_DIR}", timeout=30)
            self.plane.upload(repo_path, self.REMOTE_APP_DIR)
            self._app_dir = self.REMOTE_APP_DIR
        self._ensure_device()
        # build the app for the simulator (scheme-aware for apple-native projects)
        if dev_command:
            build = dev_command
        elif self.project.framework == "apple-native":
            build = self._apple_build_cmd(self._app_dir)
        else:
            build = ios_build_command(self.project.framework, self._flutter_bin)
        # In a parallel fleet the app is built ONCE up front; INSPECTOR_IOS_PREBUILT=1
        # makes each agent skip xcodebuild (which would otherwise collide on the shared
        # derivedData) and just install + launch the existing .app.
        if os.environ.get("INSPECTOR_IOS_PREBUILT") != "1":
            self.plane.run_sync(
                f"cd {shlex.quote(self._app_dir)} && {build}", timeout=1200,
            )
        # locate + install + launch (skip when the builder already installs, e.g. RN)
        r = self.plane.run_sync(
            f"cd {shlex.quote(self._app_dir)} && {locate_app_command(self.project.framework)}", timeout=30,
        )
        app_path = (r.stdout.strip() if r and r.stdout else "")
        if app_path:
            self.plane.run_sync(
                f"xcrun simctl install {self.udid} {shlex.quote(app_path)}", timeout=180,
            )
            self.bundle_id = self._bundle_id_of(app_path)
            # process name = CFBundleExecutable (the .app dir name differs for RN /
            # renamed / spaces-in-name apps, which would make the log predicate match
            # nothing); fall back to the bundle basename if the plist read fails.
            self._app_process = (self._app_executable(app_path)
                                 or app_path.rsplit("/", 1)[-1].removesuffix(".app"))
            if self.bundle_id:
                self.plane.run_sync(
                    f"xcrun simctl launch --stderr={self.LOG_FILE}.stderr {self.udid} {shlex.quote(self.bundle_id)}", timeout=60,
                )

    def is_ready(self, timeout_s: float = 180.0) -> bool:
        if not self.udid:
            return False
        # refine the point size from idb (the point-vs-pixel contract)
        r = self.plane.run_sync(f"{self._idb} describe --udid {self.udid} --json", timeout=30)
        if r and r.stdout:
            self._point_size = parse_screen_points(r.stdout)
        self.plane.run_sync(f"{self._idb} connect {self.udid} 2>/dev/null || true", timeout=30)
        self._start_log_capture()
        return True

    # --- perception / action ---
    def screenshot(self) -> bytes:
        # simctl returns ONLY the device framebuffer — no desktop chrome, no crop.
        return self.plane.screenshot(self.udid) if self.udid else b""

    def screen_size(self) -> tuple[int, int]:
        # POINTS, not the screenshot's pixels — so center_px maps ratios to idb taps.
        return self._point_size

    def input(self, action: InputAction) -> None:
        if not self.udid:
            raise RuntimeError("No simulator selected")

        def dispatch(cmd):
            result = self.plane.run_sync(cmd)
            if result is None or result.exit_code:
                raise RuntimeError("idb did not deliver the input")

        t = action.type
        idb = self._idb
        if t == ActionType.CLICK:
            dispatch(idb_tap_cmd(idb, self.udid, action.x, action.y))
        elif t == ActionType.DOUBLE_CLICK:
            dispatch(idb_tap_cmd(idb, self.udid, action.x, action.y))
            dispatch(idb_tap_cmd(idb, self.udid, action.x, action.y))
        elif t == ActionType.TYPE:
            if action.x is not None and action.y is not None:
                dispatch(idb_tap_cmd(idb, self.udid, action.x, action.y))  # focus first
            dispatch(idb_text_cmd(idb, self.udid, action.text or ""))
        elif t == ActionType.KEY:
            code = _HID_KEYS.get((action.key or "").lower())
            if code is None:
                raise ValueError("Unsupported iOS key")
            dispatch(idb_key_cmd(idb, self.udid, code))
        elif t == ActionType.SCROLL:
            w, h = self._point_size
            cx, cy = w // 2, h // 2
            dy = h // 3 if action.direction == "down" else -h // 3
            dispatch(idb_swipe_cmd(idb, self.udid, cx, cy, cx, cy - dy))
        elif t == ActionType.DRAG:
            dispatch(idb_swipe_cmd(idb, self.udid, action.x, action.y, action.to_x, action.to_y))
        elif t == ActionType.WAIT:
            pass

    def detect_elements(self, screenshot: bytes) -> list[Element] | None:
        if not self.udid:
            return None
        r = self.plane.run_sync(f"{self._idb} ui describe-all --udid {self.udid} --json", timeout=30)
        if not r or not r.stdout:
            return None
        elements = parse_describe_all(r.stdout, *self._point_size)
        app = next((e for e in elements if e.role == "application"), None)
        if app:
            identity = app.selector or app.label
            if (app.label.casefold() in {"springboard", "home screen"} or
                    identity == "com.apple.springboard" or
                    (self._application and identity != self._application)):
                return []
            self._application = identity
        return elements or None

    def rendered_elements(self) -> list[str]:
        elements = self.detect_elements(b"") or []
        return [e.label for e in elements if e.interactivity and e.label]

    def control_state(self, element_id: int) -> dict:
        """Live AXValue/AXLabel of the element at element_id — the read-back source for
        the input-integrity oracle (e.g. typed '007', field holds '7')."""
        if not self.udid:
            return {}
        r = self.plane.run_sync(f"{self._idb} ui describe-all --udid {self.udid} --json", timeout=30)
        if r is None or not (r.stdout or "").strip():
            return {}
        return describe_value_at(r.stdout, element_id, self._point_size)

    def logs(self) -> list[str]:
        r = self.plane.run_sync(f"cat {self.LOG_FILE} 2>/dev/null || true", timeout=15)
        text = r.stdout if r and r.stdout else ""
        lines = text.splitlines()
        if len(lines) < self._log_seen:  # rotated/truncated
            self._log_seen = 0
        new = lines[self._log_seen:]
        self._log_seen = len(lines)
        if self.bundle_id:
            err = self.plane.run_sync(f"cat {self.LOG_FILE}.stderr 2>/dev/null || true", timeout=10)
            lines = (err.stdout if err and err.stdout else "").splitlines()
            new.extend(lines[self._stderr_seen:])
            self._stderr_seen = len(lines)
        return new

    def teardown(self) -> None:
        if self.udid and self._booted_here:
            self.plane.run_sync(f"xcrun simctl shutdown {shlex.quote(self.udid)}", timeout=30)
            self._booted_here = False
        if self.udid and self._claimed_here:
            with _sim_lock:
                _sim_claimed.discard(self.udid)   # return it to the pool
            self._claimed_here = False
        if self.udid:
            self.plane.run_sync(f"rm -f {self.LOG_FILE} {self.LOG_FILE}.stderr", timeout=10)
        self.plane.stop()

    # --- helpers ---
    def _claim_udid(self) -> str | None:
        """Claim a simulator no other agent in this process is using, so a parallel run
        boots a FLEET. Creates a fresh sim if the available pool is exhausted."""
        with _sim_lock:
            if self.udid:
                if self.udid in _sim_claimed:
                    raise RuntimeError(f"Simulator {self.udid} is already in use by Inspector")
                _sim_claimed.add(self.udid)
                return self.udid
            r = self.plane.run_sync("xcrun simctl list devices available -j", timeout=30)
            for u in all_iphone_udids(r.stdout if r and r.stdout else ""):
                if u not in _sim_claimed:
                    _sim_claimed.add(u)
                    return u
            # pool exhausted → create a dedicated sim for this agent
            name = f"Inspector-{len(_sim_claimed)}"
            self.plane.run_sync(f'xcrun simctl create "{name}" "iPhone 15" 2>/dev/null || true', timeout=60)
            r = self.plane.run_sync("xcrun simctl list devices available -j", timeout=30)
            for u in all_iphone_udids(r.stdout if r and r.stdout else ""):
                if u not in _sim_claimed:
                    _sim_claimed.add(u)
                    return u
        return None

    def _ensure_device(self) -> None:
        self.udid = self._claim_udid()
        if not self.udid:
            raise RuntimeError("No iPhone simulator available. Install an iOS runtime in Xcode.")
        self._claimed_here = True
        udid = shlex.quote(self.udid)
        # simctl boot fails on an already-booted phone. Only a successful boot
        # gives this session ownership. Wait before installing the app in either case.
        boot = self.plane.run_sync(f"xcrun simctl boot {udid}", timeout=120)
        self._booted_here = boot is not None and boot.exit_code == 0
        status = self.plane.run_sync(f"xcrun simctl bootstatus {udid}", timeout=180)
        if not status or status.exit_code:
            raise RuntimeError(f"Simulator {udid} did not finish booting")
        if os.environ.get("INSPECTOR_SHOW_SIMULATOR") == "1":
            self.plane.run_sync("open -a Simulator", timeout=30)

    def _apple_build_cmd(self, app_dir: str) -> str:
        """Regenerate the xcodegen project (if any), detect the scheme, and build.

        -derivedDataPath requires -scheme; -destination needs a real simulator
        (a runtime must be installed). Both learned from the fixture's run.sh.
        """
        self.plane.run_sync(
            f"cd {shlex.quote(app_dir)} && (test -f project.yml && xcodegen generate || true)",
            timeout=120,
        )
        r = self.plane.run_sync(
            f"cd {shlex.quote(app_dir)} && xcodebuild -list -json 2>/dev/null", timeout=60,
        )
        scheme = first_scheme(r.stdout if r and r.stdout else "")
        sflag = f"-scheme {shlex.quote(scheme)} " if scheme else ""
        return (
            f"xcodebuild {sflag}-sdk iphonesimulator -configuration Debug "
            f"-destination 'generic/platform=iOS Simulator' -derivedDataPath ./build "
            f"CODE_SIGNING_ALLOWED=NO build"
        )

    def _bundle_id_of(self, app_path: str) -> str | None:
        r = self.plane.run_sync(
            f"plutil -extract CFBundleIdentifier raw {shlex.quote(app_path)}/Info.plist 2>/dev/null",
            timeout=30,
        )
        bid = (r.stdout.strip() if r and r.stdout else "")
        return bid or None

    def _app_executable(self, app_path: str) -> str | None:
        """CFBundleExecutable — the actual process name `log stream` matches on."""
        r = self.plane.run_sync(
            f"plutil -extract CFBundleExecutable raw {shlex.quote(app_path)}/Info.plist 2>/dev/null",
            timeout=30,
        )
        name = (r.stdout.strip() if r and r.stdout else "")
        return name or None

    def _start_log_capture(self) -> None:
        # Scope the stream to the app's process — otherwise simctl streams the WHOLE
        # simulator (hundreds of fitcored/backboardd/locationd daemon errors swamp the
        # app's own NSLog/os_log signal). logs() drains the file; scan_logs filters errors.
        self.plane.run_sync(f": > {self.LOG_FILE} || true", timeout=15)
        self._log_seen = 0
        # Scope to the app's process AND drop com.apple.* framework subsystems (UIKit
        # UIEvent chatter etc.) — only the app's own os_log/NSLog lines remain.
        pred = ""
        if self._app_process:
            pred = ("--predicate 'process == \"%s\" AND NOT subsystem BEGINSWITH \"com.apple\"' "
                    % self._app_process)
        self.plane.run_bg(
            f"xcrun simctl spawn {self.udid} log stream --style compact --level error "
            f"{pred}> {self.LOG_FILE} 2>&1"
        )


def _detect_ios_project(repo_path: str):
    """Detect the iOS build kit. Falls back to apple-native; never raises."""
    from ..launch.detect import detect_project

    try:
        return detect_project(repo_path)  # handles JS (RN/expo) + the native arm
    except Exception:
        from ..launch.detect import ProjectInfo
        return ProjectInfo(Surface.IOS, "apple-native", "none", "", None)
