import json
from types import SimpleNamespace

import pytest

from inspector.assertions import Assertion
from inspector.detection import scan_logs
from inspector.driver import HeuristicDriver
from inspector.models import ReproSpec, ReproStep
from inspector.regression import export
from inspector.reverify import _judge, verify_fix, verify_fix_spec
from inspector.sourcemap import original_position, resolve_stack
from inspector.verify import verify_findings


def test_v3_map_uses_one_based_lines_and_column_boundaries(tmp_path):
    data = {"version": 3, "sources": ["../src/page.tsx"], "mappings": "AAAA;AACA,IACA"}
    assert original_position(data, 2, 4) == ("../src/page.tsx", 2)
    assert original_position(data, 2, 5) == ("../src/page.tsx", 3)
    (tmp_path / "src").mkdir()
    (tmp_path / "src/page.tsx").touch()
    (tmp_path / "dist").mkdir()
    path = tmp_path / "dist/bundle.js.map"
    path.write_text(json.dumps(data))
    frames = ["TypeError at render (http://localhost:123/bundle.js:2:5)"]
    assert resolve_stack(str(tmp_path), frames) == "src/page.tsx:3"
    for source in ("/etc/hosts", "../missing.tsx", "../../outside"):
        path.write_text(json.dumps({**data, "sources": [source]}))
        assert not resolve_stack(str(tmp_path), frames)
    path.write_bytes(b"corrupt")
    assert not resolve_stack(str(tmp_path), frames)


def test_empty_and_malformed_traces_do_not_launch(tmp_path):
    assert verify_fix_spec(None, "", ReproSpec(), "crash")["status"] == "inconclusive"
    for payload in (
        "",
        "[]",
        "broken",
        '{"type":"wait"}\ninvalid',
        '{"type":"click","result":"error"}',
    ):
        (tmp_path / "actions.jsonl").write_text(payload)
        assert verify_fix(None, "", str(tmp_path), "x")["status"] == "inconclusive"


@pytest.mark.parametrize(
    ("texts", "target", "summary", "status"),
    [
        (["Saved"], "Saved", "", "verified"),
        (["Saved"], "Saved", "crash", "still_present"),
        ([], "Saved", "", "inconclusive"),
        (["Idle"], "", "", "inconclusive"),
        (["Idle"], "Saved", "", "still_present"),
    ],
)
def test_replay_demands_evidence(monkeypatch, texts, target, summary, status):
    monkeypatch.setattr("inspector.reverify.collect_findings", lambda s: [{"summary": summary}])
    session = SimpleNamespace(observation_context=lambda _: {"texts": texts})
    verdict = _judge(session, [Assertion(kind="text", target=target)], "crash")
    assert verdict["status"] == status
    if not summary:
        assert _judge(session, [], "crash")["status"] == "inconclusive"


def test_heuristic_does_not_confirm_or_close_judgments(tmp_path):
    session = SimpleNamespace(trace=SimpleNamespace(findings_dir=tmp_path))
    path = tmp_path / "finding.json"
    path.write_text('{"status":"open","summary":"doubtful"}')
    result = verify_findings(session, HeuristicDriver())
    assert result["verified"] == 0 and result["unreviewed"] == 1
    assert json.loads(path.read_text()) == {"status": "open", "summary": "doubtful"}


def test_ios_fatal_and_android_warning():
    logs = [
        "12-13 02:04:59.052 2828 2828 W FrameTracker: PREDICTION_ERROR",
        "View.swift:84: Fatal error: Index out of range",
    ]
    (finding,) = scan_logs(logs)
    assert finding.suspected_area == "View.swift:84"
    assert finding.severity.value == "critical"


def test_regression_export_escapes_data_and_rebases_origin():
    value = '"\n$' + "{expression()}"
    spec = ReproSpec(
        surface="web",
        route="http://localhost:56321/#/cart",
        steps=[ReproStep(action="type", locator="Name", selector="#name", text=value)],
        oracle=[Assertion(kind="value", op="equals", on="#name", expected=value)],
    )
    out = export(spec, "quotes ' \"")
    assert "56321" not in out["content"]
    assert "/#/cart" in out["content"]
    assert json.dumps(value) in out["content"] and "toHaveValue" in out["content"]
    spec.surface = "electron"
    assert "_electron.launch" in export(spec, "title")["content"]
    spec.surface = "ios"
    with pytest.raises(ValueError, match="expressions"):
        export(spec, "title", "com.demo.app")


def test_export_maestro_and_unsupported():
    spec = ReproSpec(
        surface="android",
        steps=[ReproStep(action="click", locator="A+B")],
        oracle=[Assertion(kind="text", target="Added!")],
    )
    out = export(spec, "", "com.demo")
    assert out["format"] == "maestro" and "assertVisible" in out["content"]
    assert 'tapOn: "A\\\\+B"' in out["content"]
    spec.steps[0].action = "unknown"
    with pytest.raises(ValueError):
        export(spec, "", "com.demo")
    with pytest.raises(ValueError):
        export(ReproSpec(surface="web"), "")


@pytest.mark.parametrize(
    "step",
    [
        ReproStep(action="key"),
        ReproStep(action="type"),
        ReproStep(action="scroll", direction="sideways"),
    ],
)
def test_invalid_recorded_actions_cannot_be_signed_off_or_exported(step):
    from inspector.reverify import replay_spec

    spec = ReproSpec(surface="web", steps=[step])
    session = SimpleNamespace(act=lambda *args, **kwargs: pytest.fail("unexpected dispatch"))
    assert not replay_spec(session, spec).complete
    with pytest.raises(ValueError):
        export(spec, "invalid")


def test_missing_or_negated_url():
    from inspector.assertions import evaluate_assertion

    assert evaluate_assertion(Assertion(kind="url"), url="/home").status == "inconclusive"
    check = Assertion(kind="url", target="/login", op="absent")
    assert evaluate_assertion(check, url="/login").status == "fail"
    assert evaluate_assertion(check, url="/home").status == "pass"


def test_invalid_plan_assertions_cannot_be_ignored():
    from inspector.plan import build_plan, run_scenario

    plan = build_plan(
        "ses_123",
        "save",
        [
            {
                "steps": ["click Save"],
                "assertions": [{"kind": "text", "target": "Saved"}, {"kind": "invalid"}],
            }
        ],
    )
    session = SimpleNamespace(record=SimpleNamespace(id="ses_123"))
    assert run_scenario(session, plan.scenarios[0]).status == "inconclusive"
