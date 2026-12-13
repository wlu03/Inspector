"""Opt-in end-to-end test against a real, isolated Chrome process."""

import os
import shutil
from pathlib import Path

import pytest

from inspector.assertions import Assertion
from inspector.autopilot import run_autopilot
from inspector.config import Config
from inspector.driver import HeuristicDriver
from inspector.models import ReproSpec, Surface
from inspector.reverify import verify_fix_spec
from inspector.session import Session


@pytest.mark.skipif(os.getenv("INSPECTOR_BROWSER_TESTS") != "1", reason="needs Chrome")
def test_settings_defect_and_verified_repair(tmp_path, monkeypatch):
    source = Path(__file__).resolve().parents[1] / "examples" / "sample-buggy-app"
    app = tmp_path / "app"
    shutil.copytree(source, app, ignore=shutil.ignore_patterns("node_modules", "build", ".git"))
    monkeypatch.delenv("INSPECTOR_WEB_URL", raising=False)
    monkeypatch.setenv("INSPECTOR_WEB_DIST", str(app))
    config = Config(trace_root=str(tmp_path / "traces"), heartbeat_screenshot_s=0)
    session = Session(str(app), Surface.WEB, config)
    try:
        assert session.launch()
        result = run_autopilot(session, HeuristicDriver(), "Save a name in Settings", 9)
    finally:
        session.teardown()

    assert [r["name"] for r in result["rounds"]] == ["functional", "adversarial", "coverage"]
    finding = next(f for f in result["findings"] if f["suspected_area"] == "main.js:89")
    spec = ReproSpec.model_validate(finding["repro_spec"])
    assert [step.action for step in spec.steps] == ["click", "type", "click"]
    spec.oracle = [Assertion(kind="text", target="Saved")]

    def verdict():
        return verify_fix_spec(config, str(app), spec, finding["summary"], Surface.WEB)

    assert verdict()["status"] == "still_present"
    # Remove the intentional exception only in this temporary copy.
    script = app / "main.js"
    script.write_text(
        "".join(
            line
            for line in script.read_text().splitlines(keepends=True)
            if "result.show();" not in line
            and "const result = undefined;" not in line
            and 'console.error("query not invalidated' not in line
        )
    )
    fixed = verdict()
    assert fixed["steps_replayed"] == 3
    assert fixed["status"] == "verified", fixed
