"""Exercise the real adapter → session → Set-of-Mark path with fake transports."""

from __future__ import annotations

import io
import json
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PIL import Image

from inspector import doctor
from inspector.config import Config
from inspector.models import ActionType, Surface
from inspector.perception.detector import OmniParserDetector
from inspector.session import Session


@pytest.fixture
def png():
    buf = io.BytesIO()
    Image.new("RGB", (200, 100), "white").save(buf, "PNG")
    return buf.getvalue()


@pytest.fixture
def no_vision(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("unexpected vision call")

    monkeypatch.setattr(OmniParserDetector, "_detect_replicate", forbidden)
    monkeypatch.setattr(OmniParserDetector, "_detect_http", forbidden)


def test_key_and_endpoint_alone_never_enable_vision(monkeypatch, png, no_vision):
    monkeypatch.setenv("REPLICATE_API_TOKEN", "test")
    monkeypatch.setenv("INSPECTOR_OMNIPARSER_URL", "http://localhost:8000")
    monkeypatch.delenv("INSPECTOR_DETECTOR", raising=False)
    monkeypatch.setattr("inspector.config._load_dotenv", lambda: None)
    cfg = Config.from_env()
    assert cfg.detector_backend == Config().detector_backend == "local"
    assert OmniParserDetector(cfg).detect(png) == []


def test_keyless_android_observe_tap_and_empty_after_frame(tmp_path, monkeypatch, png, no_vision):
    monkeypatch.setattr("inspector.session.time.sleep", lambda _: None)
    s = Session(str(tmp_path), Surface.ANDROID, Config(trace_root=str(tmp_path)))
    adb = s.adapter.adb = Mock()
    adb.exec_out.return_value = png
    adb.logcat.return_value = ""
    adb.shell.side_effect = [
        '<hierarchy><node class="android.widget.Button" text="Save" '
        'bounds="[40,20][120,40]"/></hierarchy>',
        "",  # input tap
        "<hierarchy></hierarchy>",  # custom rendering after click
    ]
    marked, elements, _ = s.observe()
    assert Image.open(io.BytesIO(marked)).getpixel((40, 20)) == (255, 0, 0)
    s.act(ActionType.CLICK, target_id=elements[0].id)
    adb.shell.assert_any_call("input tap 80 30")
    assert s.last_elements == []


def test_launcher_after_crash_suppresses_even_opted_in_vision(tmp_path, png, no_vision):
    cfg = Config(trace_root=str(tmp_path), detector_backend="replicate", replicate_api_token="test")
    s = Session(str(tmp_path), Surface.ANDROID, cfg)
    s.adapter.package = "com.sample"
    s.adapter.adb = Mock()
    s.adapter.adb.shell.return_value = (
        '<hierarchy><node package="com.android.launcher" clickable="true" '
        'bounds="[0,0][50,50]" text="Phone"/></hierarchy>'
    )
    s._mark_frame(png)
    assert s.last_elements == []


@pytest.mark.parametrize("surface", [Surface.WEB, Surface.ELECTRON])
def test_local_chromium_unavailable_or_empty_dom(tmp_path, png, no_vision, surface):
    s = Session(str(tmp_path), surface, Config(trace_root=str(tmp_path)))
    s.adapter.cdp = Mock()
    s.adapter.cdp.evaluate.side_effect = [None, "[]", "invalid JSON"]
    for _ in range(3):
        assert s._mark_frame(png).startswith(b"\x89PNG")
        assert s.last_elements == []


def test_http_fallback_only_when_ios_has_no_actionable_control(monkeypatch, tmp_path, png):
    import httpx

    cfg = Config(
        trace_root=str(tmp_path),
        detector_backend="http",
        omniparser_endpoint="http://localhost:8000/",
        macos_ios_udid="sim",
    )
    s = Session(str(tmp_path), Surface.IOS, cfg)
    s.adapter.plane = Mock()
    node = {"AXFrame": "{{20, 30}, {60, 20}}", "AXLabel": "Next", "type": "Button"}
    s.adapter.plane.run_sync.side_effect = [
        SimpleNamespace(stdout=json.dumps([node])),
        SimpleNamespace(stdout=json.dumps([dict(node, type="StaticText")])),
        SimpleNamespace(stdout="[]"),
    ]
    response = Mock()
    response.json.return_value = {
        "parsed_content_list": [
            {"type": "icon", "bbox": [0.5, 0.5, 0.6, 0.6], "content": "Go"},
        ]
    }
    post = Mock(side_effect=[response, httpx.ConnectError("down")])
    monkeypatch.setattr(httpx, "post", post)
    s._mark_frame(png)
    assert s.last_elements[0].interactivity
    post.assert_not_called()
    s._mark_frame(png)
    assert [(e.id, e.label) for e in s.last_elements] == [(0, "Next"), (1, "Go")]
    assert post.call_args.args[0] == "http://localhost:8000/parse"
    s._mark_frame(png)
    assert s.last_elements == [] and post.call_count == 2


def test_explicit_replicate_uses_configured_token(monkeypatch, tmp_path, png):
    client = Mock()
    client.return_value.run.return_value = {
        "elements": [
            {"type": "icon", "bbox": [0.1, 0.1, 0.3, 0.2], "content": "Go"},
        ]
    }
    monkeypatch.setitem(sys.modules, "replicate", SimpleNamespace(Client=client))
    cfg = Config(trace_root=str(tmp_path), detector_backend="replicate", replicate_api_token="test")
    s = Session(str(tmp_path), Surface.WEB, cfg)
    s._mark_frame(png)
    client.assert_called_once_with(api_token="test")
    assert s.last_elements[0].label == "Go"


@pytest.mark.parametrize(
    "cfg,expected",
    [
        (Config(), 0),
        (Config(detector_backend="replicate"), 1),
        (Config(detector_backend="replicate", replicate_api_token="test"), 1),
        (Config(detector_backend="http"), 1),
        (Config(detector_backend="http", omniparser_endpoint="http://localhost:8000"), 0),
        (Config(detector_backend="typo"), 1),
    ],
)
def test_doctor_without_replicate_sdk(cfg, expected, monkeypatch):
    monkeypatch.setitem(sys.modules, "replicate", None)
    monkeypatch.setattr(Config, "from_env", lambda: cfg)
    assert doctor.main() == expected


def test_ios_stops_when_foreground_app_changes(tmp_path, png, no_vision):
    cfg = Config(trace_root=str(tmp_path), detector_backend="replicate")
    s = Session(str(tmp_path), Surface.IOS, cfg)
    s.adapter.udid = "TEST"
    s.adapter.plane = Mock()
    for app in ("Sample App", "SpringBoard"):
        s.adapter.plane.run_sync.return_value.stdout = json.dumps(
            [
                {"type": "Application", "AXLabel": app, "AXFrame": "{{0,0},{100,150}}"},
                {"type": "Button", "AXLabel": "Open", "AXFrame": "{{0,0},{50,30}}"},
            ]
        )
        s._mark_frame(png)
    assert s.guard.exhausted() == "left_app"
    assert not s.last_elements
    with pytest.raises(RuntimeError, match="left_app"):
        s.act(ActionType.CLICK, coords=[12, 15])


@pytest.mark.parametrize("surface", [Surface.IOS, Surface.ANDROID])
def test_native_fatal_stops_before_another_mark_or_action(tmp_path, png, surface):
    s = Session(str(tmp_path), surface, Config(trace_root=str(tmp_path)))
    s.adapter = Mock(cdp=None)
    assert s._ingest_findings(["Fatal error: Index out of range"]) == 1
    assert s.guard.exhausted() == "app_crash"
    assert s._mark_frame(png) == png
    s.adapter.detect_elements.assert_not_called()
    with pytest.raises(RuntimeError, match="app_crash"):
        s.act(ActionType.SCROLL)
