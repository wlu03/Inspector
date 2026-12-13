"""Pure tests for the Android adapter — no device, no Redroid.

Covers adb command construction (local + SSH), the input→adb mapping via a fake
transport, and the uiautomator/wm-size/keycode parsers.
"""
from __future__ import annotations

from unittest.mock import Mock

import pytest

from inspector.adapters.android import (
    AndroidAdapter,
    escape_text,
    keycode,
    parse_uiautomator_labels,
    parse_wm_size,
)
from inspector.adb import AdbTransport
from inspector.config import Config
from inspector.models import ActionType
from inspector.adapters.base import InputAction


# --- AdbTransport argv (pure) ---

def test_local_argv():
    t = AdbTransport(serial="localhost:5555")
    assert t.build_argv(["shell", "input tap 1 2"]) == [
        "adb", "-s", "localhost:5555", "shell", "input tap 1 2",
    ]


def test_ssh_argv_wraps_adb_as_remote_command():
    t = AdbTransport(serial="emulator-5554", ssh_host="host", ssh_user="ubuntu", ssh_key="/k")
    argv = t.build_argv(["exec-out", "screencap -p"])
    assert argv[:2] == ["ssh", "-o"]
    assert "-i" in argv and "/k" in argv and "ubuntu@host" in argv
    # the whole adb command travels as one quoted remote arg
    assert argv[-1] == "adb -s emulator-5554 exec-out 'screencap -p'"


# --- input → adb command mapping (fake transport records shell calls) ---

class _FakeAdb:
    def __init__(self):
        self.calls: list[str] = []

    def shell(self, cmd, timeout=60):
        self.calls.append(cmd)
        return ""

    def exec_out(self, cmd, timeout=60):
        self.calls.append(cmd)
        return b"PNGBYTES"

    def logcat(self, buffers="crash,main", pid=None, timeout=30):
        return "F/libc: Fatal signal 11\nI/Chatty: ok\n"


def _adapter():
    a = AndroidAdapter(Config(), adb=_FakeAdb())
    a._size = (1080, 1920)
    return a


def test_click_taps_at_coords():
    a = _adapter()
    a.input(InputAction(ActionType.CLICK, x=540, y=960))
    assert a.adb.calls == ["input tap 540 960"]


def test_double_click_taps_twice():
    a = _adapter()
    a.input(InputAction(ActionType.DOUBLE_CLICK, x=10, y=20))
    assert a.adb.calls == ["input tap 10 20", "input tap 10 20"]


def test_type_escapes_spaces():
    a = _adapter()
    a.input(InputAction(ActionType.TYPE, text="hello world"))
    assert a.adb.calls == ["input text hello%sworld"]


def test_key_maps_to_keyevent():
    a = _adapter()
    a.input(InputAction(ActionType.KEY, key="Return"))
    assert a.adb.calls == ["input keyevent 66"]


def test_scroll_swipes_from_center():
    a = _adapter()
    a.input(InputAction(ActionType.SCROLL, direction="down"))
    assert a.adb.calls == ["input swipe 540 960 540 360 300"]


def test_screenshot_uses_exec_out_screencap():
    a = _adapter()
    assert a.screenshot() == b"PNGBYTES"
    assert a.adb.calls == ["screencap -p"]


def test_logs_filters_blank_lines():
    a = _adapter()
    assert a.logs() == ["F/libc: Fatal signal 11", "I/Chatty: ok"]


def test_filter_app_logs_keeps_app_and_crashes():
    from inspector.adapters.android import filter_app_logs
    lines = [
        "E ctbc: NullPointerException in some.other.app",       # background noise → dropped
        "E Inspector: query not invalidated  com.inspector.sample",  # our package → kept
        "E AndroidRuntime: FATAL EXCEPTION: main",              # crash marker → kept
        "I Chatty: unrelated",                                  # noise → dropped
    ]
    out = filter_app_logs(lines, "com.inspector.sample")
    assert len(out) == 2
    assert any("com.inspector.sample" in ln for ln in out)
    assert any("AndroidRuntime" in ln for ln in out)


def test_wake_keeps_screen_on():
    a = _adapter()
    a._wake()
    assert "svc power stayon true" in a.adb.calls
    assert any("KEYCODE_WAKEUP" in c for c in a.adb.calls)
    assert any("dismiss-keyguard" in c for c in a.adb.calls)


# --- LOW-c: DRAG must not interpolate None into the shell string ---

def test_drag_with_missing_endpoints_is_noop():
    a = _adapter()
    a.input(InputAction(ActionType.DRAG, x=10, y=20))  # to_x/to_y default None
    assert a.adb.calls == []  # no "input swipe 10 20 None None 300"


def test_drag_swipes_when_endpoints_present():
    a = _adapter()
    a.input(InputAction(ActionType.DRAG, x=10, y=20, to_x=30, to_y=40))
    assert a.adb.calls == ["input swipe 10 20 30 40 300"]


# --- #3a: adb run() surfaces real failures, stays quiet on benign non-zero ---

class _CP:
    def __init__(self, rc, out=b"", err=b""):
        self.returncode, self.stdout, self.stderr = rc, out, err


def test_adb_run_warns_on_real_failure(monkeypatch, caplog):
    from inspector import adb as adbmod
    monkeypatch.setattr(adbmod.subprocess, "run", lambda *a, **k: _CP(1, b"", b"adb: device offline"))
    t = AdbTransport(serial="x")
    with caplog.at_level("WARNING", logger="inspector"):
        out = t.shell("dumpsys activity")
    assert out == ""  # still returns (empty) stdout — callers unchanged
    assert any("device offline" in r.getMessage() for r in caplog.records)


def test_adb_run_silent_on_benign_nonzero(monkeypatch, caplog):
    # grep with no match -> returncode 1, empty stderr: NOT a failure, must not warn.
    from inspector import adb as adbmod
    monkeypatch.setattr(adbmod.subprocess, "run", lambda *a, **k: _CP(1, b"", b""))
    t = AdbTransport(serial="x")
    with caplog.at_level("WARNING", logger="inspector"):
        t.shell("ps | grep nothing")
    assert not any("failed" in r.getMessage() for r in caplog.records)


# --- parsers (pure) ---

def test_keycode_known_and_numeric_and_unknown():
    assert keycode("Return") == 66
    assert keycode("82") == 82
    assert keycode("Nonsense") is None
    assert keycode(None) is None


def test_escape_text_quotes_and_spaces():
    assert escape_text("a b") == "a%sb"          # no shell-special chars → no quoting
    assert escape_text("a&b") == "'a&b'"         # shell-special → quoted


def test_parse_wm_size_prefers_override():
    assert parse_wm_size("Physical size: 1080x1920\nOverride size: 720x1280") == (720, 1280)
    assert parse_wm_size("Physical size: 1080x1920") == (1080, 1920)
    assert parse_wm_size("garbage") is None


_UIA = """\
UI hierarchy dumped to: /sdcard/ui.xml
<?xml version='1.0'?>
<hierarchy rotation="0">
  <node class="android.widget.TextView" text="Settings" clickable="false"/>
  <node class="android.widget.Button" text="Save" clickable="true"/>
  <node class="android.widget.EditText" text="" content-desc="Your name" clickable="true"/>
  <node class="android.view.View" text="" clickable="false"/>
  <node class="android.widget.Button" text="Save" clickable="true"/>
</hierarchy>
"""


def test_parse_uiautomator_labels():
    labels = parse_uiautomator_labels(_UIA)
    # interactive only, de-duped, text or content-desc; the TextView is skipped
    assert labels == ["Save", "Your name"]


def test_parse_uiautomator_handles_garbage():
    assert parse_uiautomator_labels("not xml at all") == []
    assert parse_uiautomator_labels("") == []


# --- local emulator runtime (pure helpers) ---

def test_emulator_argv_is_headless_ephemeral():
    from inspector.planes.android import emulator_argv
    argv = emulator_argv("/sdk/emulator", "inspector", port=5554)
    assert argv[:5] == ["/sdk/emulator", "-avd", "inspector", "-port", "5554"]
    assert "-no-snapshot-save" in argv  # ephemeral
    assert "swiftshader_indirect" in argv  # software GL, works headless


def test_parse_avd_list_skips_warnings():
    from inspector.planes.android import parse_avd_list
    out = "INFO | Storage...\ninspector\nPixel_7_API_34\n"
    assert parse_avd_list(out) == ["inspector", "Pixel_7_API_34"]


def test_local_runtime_serial_matches_port():
    from inspector.planes.android import LocalEmulatorRuntime
    rt = LocalEmulatorRuntime(Config(), avd="inspector", port=5556)
    assert rt.serial == "emulator-5556"


def test_local_runtime_avoids_another_emulator_and_only_stops_its_child(monkeypatch):
    from inspector.planes import android

    monkeypatch.setattr(android, "_emu_port_seq", iter([5554, 5556, 5558]))
    run = Mock(side_effect=[
        Mock(stdout="List of devices attached\nemulator-5554\tdevice\nemulator-5556\toffline"),
        Mock(stdout="1\n"),
    ])
    popen = Mock()
    popen.return_value.poll.return_value = None
    monkeypatch.setattr(android.subprocess, "run", run)
    monkeypatch.setattr(android.subprocess, "Popen", popen)
    rt = android.LocalEmulatorRuntime(Config(), avd="inspector")
    assert rt.start() == "emulator-5558"
    assert "5558" in popen.call_args.args[0]
    assert "emulator-5558" in run.call_args.args[0]
    rt.stop()
    rt.stop()
    popen.return_value.terminate.assert_called_once_with()
    assert run.call_count == 2  # no adb emu kill on a potentially reused serial


def test_fixed_in_use_port_does_not_start_or_kill_a_device(monkeypatch):
    from inspector.planes import android

    run = Mock(return_value=Mock(stdout="emulator-5554\tdevice"))
    popen = Mock()
    monkeypatch.setattr(android.subprocess, "run", run)
    monkeypatch.setattr(android.subprocess, "Popen", popen)
    rt = android.LocalEmulatorRuntime(Config(), avd="inspector", port=5554)
    with pytest.raises(RuntimeError, match="already in use"):
        rt.start()
    rt.stop()
    popen.assert_not_called()
    assert run.call_count == 1


def test_android_adapter_defaults_to_local_transport():
    # default runtime is local → adb transport has no ssh host
    a = AndroidAdapter(Config())
    t = a._make_transport("emulator-5554")
    assert t.ssh_host is None and t.serial == "emulator-5554"


def test_android_marks_use_visible_frame_and_keep_repeated_labels(monkeypatch):
    import io

    from PIL import Image

    xml = """<hierarchy rotation="1">
      <node class="android.widget.Button" bounds="[0,0][30,40]" enabled="false"/>
      <node clickable="true" bounds="bad"/>
      <node clickable="true" bounds="[10,20][10,40]"/>
      <node clickable="true" bounds="[500,20][510,40]"/>
      <node clickable="true" bounds="[-20,10][40,30]">
        <node text="Edit"/>
      </node>
      <node class="android.widget.Button" bounds="[240,20][320,60]" text="Edit"/>
      <node class="android.widget.EditText" bounds="[80,90][120,110]"
            text="private" password="true" resource-id="com.example:id/pin"/>
      <node checkable="true" bounds="[200,100][300,230]" content-desc="Notify"/>
    </hierarchy>"""
    a = _adapter()
    monkeypatch.setattr(a.adb, "shell", lambda cmd, timeout: xml)
    frame = io.BytesIO()
    Image.new("RGB", (400, 200)).save(frame, "PNG")
    els = a.detect_elements(frame.getvalue())
    assert a.screen_size() == (400, 200)
    assert [(e.id, e.label) for e in els] == [(0, "Edit"), (1, "Edit"), (2, "pin"), (3, "Notify")]
    assert all(e.source == "uiautomator" and e.interactivity for e in els)
    assert [e.center_px(*a.screen_size()) for e in els] == [
        (20, 20), (280, 40), (100, 100), (250, 150),
    ]


def test_android_missing_or_timed_out_tree_allows_fallback(monkeypatch):
    import subprocess

    a = _adapter()
    assert a.detect_elements(b"") is None
    assert "uiautomator dump" in a.adb.calls[-1]

    def timeout(cmd, timeout):
        raise subprocess.TimeoutExpired(cmd, timeout)

    monkeypatch.setattr(a.adb, "shell", timeout)
    assert a.detect_elements(b"") is None
    assert a.rendered_elements() == []


def test_android_type_taps_marked_field_first():
    a = _adapter()
    a.input(InputAction(ActionType.TYPE, x=90, y=180, text="hi"))
    assert a.adb.calls == ["input tap 90 180", "input text hi"]


def test_android_crash_keeps_app_pid(monkeypatch):
    a = _adapter()
    a.package = "com.example"
    pids = iter(["123", ""])
    seen = []
    monkeypatch.setattr(a.adb, "shell", lambda cmd: next(pids))
    monkeypatch.setattr(a.adb, "logcat", lambda buffers, pid: seen.append(pid) or "")
    a.logs()
    a.logs()
    assert seen == ["123", "123"]
