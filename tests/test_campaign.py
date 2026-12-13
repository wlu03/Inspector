import json
from types import SimpleNamespace

import pytest

from inspector.assertions import Assertion, evaluate_assertion
from inspector.autopilot import _confine
from inspector.campaign import Campaign
from inspector.driver import HeuristicDriver, control_key
from inspector.loop import LoopGuard
from inspector.models import Element, Surface
from inspector.probes import arithmetic, screen_id
from inspector.runner import annotation
from scripts.benchmark import score


def el(i, label, role="button", **kwargs):
    return Element(
        id=i,
        label=label,
        role=role,
        bbox=[0, 0.1, 1, 0.2],
        interactivity=True,
        source="dom",
        **kwargs,
    )


def test_goal_precedes_screen_order_then_fields_before_submit():
    driver = HeuristicDriver()
    items = [el(0, "Dashboard", "link"), el(1, "Settings", "link")]
    assert driver.decide(b"", items, "save in Settings", [], []).target_id == 1
    form = [*items, el(2, "Save"), el(3, "Name", "input", selector="#name")]
    driver.screen = "/settings"
    assert driver.decide(b"", form, "save in Settings", [], []).action == "type"
    form[-1] = el(9, "Alex Lee", "input", selector="#name")
    assert driver.decide(b"", form, "save in Settings", [], []).target_id == 2


def test_navigation_and_volatile_mark_ids():
    a = el(1, "Off", selector="#toggle")
    b = el(7, "On", selector="#toggle")
    assert control_key(a) == control_key(b)
    assert screen_id([a], {}) == screen_id([b], {})
    assert screen_id([a], {"path": "/tasks"}) != screen_id([b], {"path": "/reports"})
    names = ["Next", "Done", "Delete", "+"]
    assert [e.label for e in _confine([el(i, n) for i, n in enumerate(names)])] == names


def test_untrusted_controls_excluded():
    items = [
        el(0, "Account", "link", href="external"),
        el(1, "Password", "input", input_type="password"),
        el(2, "Delete"),
    ]
    assert HeuristicDriver().decide(b"", items, "delete", [], []).is_done


def test_three_rounds_budget_and_saved_coverage(tmp_path):
    session = SimpleNamespace(
        guard=LoopGuard(2),
        record=SimpleNamespace(surface=Surface.WEB, findings=[]),
        trace=SimpleNamespace(dir=tmp_path, _frame_n=0),
        adapter=SimpleNamespace(),
        last_elements=[el(1, "Team", "link", href="/team")],
        audit=lambda: ({"axe_ran": True}, []),
    )
    suite = Campaign(session, "Team", [{"step": 0}], 1)
    suite.scan()
    suite.scan()
    result = suite.finish()
    assert not suite.can_act()
    assert result == json.loads((tmp_path / "campaign.json").read_text())
    assert [r["name"] for r in result["rounds"]] == ["functional", "adversarial", "coverage"]
    assert all(r["scenarios"] for r in result["rounds"])
    assert result["coverage"]["screens_audited"] == 1
    assert result["coverage"]["routes_discovered"] == ["/team"]
    assert result["coverage"]["routes_visited"] == []
    assert result["rounds"][2]["counts"] == {"pass": 1, "skipped": 2}


def test_business_checks_require_unambiguous_itemized_evidence():
    facts = {}
    rows = [{"checked": True}, {"checked": False}, {"checked": True}]
    assert list(arithmetic({"lists": [rows], "text": "3 active"}, facts))[0][1:3] == ("1", "3")
    assert list(arithmetic({"text": "100% completion"}, facts))[0][1:3] == ("67", "100")
    assert not list(arithmetic({"text": "100% completion"}, {}))
    cart = {"lists": [[{"text": "$4.50 - 2 +"}]], "text": "Total $8.00"}
    assert list(arithmetic(cart, {}))[0][1:3] == ("9.00", "8.00")
    cart["text"] += " after discount"
    assert not list(arithmetic(cart, {}))


@pytest.mark.parametrize(
    ("notice", "status"),
    [
        ("Invite sent", "fail"),
        ("Invalid email", "pass"),
        (None, "inconclusive"),
        ("Loading", "inconclusive"),
    ],
)
def test_validation_requires_explicit_response(notice, status):
    a = Assertion(kind="validation", target="Invite sent")
    assert evaluate_assertion(a, notice=notice).status.value == status


def test_pr_annotations_require_real_paths(tmp_path):
    app = tmp_path / "app"
    app.mkdir()
    (app / "main.js").touch()
    finding = {"summary": "hello\n::error::test%", "suspected_area": "main.js:2"}
    text = annotation(finding, tmp_path, app)
    assert "file=app/main.js,line=2" in text and "%0A" in text and "\n" not in text
    finding["suspected_area"] = "/etc/hosts:1"
    assert "file=" not in annotation(finding, tmp_path, app)


def test_gate_needs_actual_replays_and_zero_false_verification():
    manifest = {"bugs": [{"id": "bug", "screen": "Settings", "log_signature": "crashed"}]}
    result = {
        "findings": [{"id": "f", "summary": "crashed"}],
        "coverage": {"screens": ["Settings"], "titles": [], "routes_visited": []},
    }
    assert not score("electron", manifest, result, [])["gate"]
    assert not score("electron", manifest, result, [{"status": "verified"}])["gate"]
    assert score("electron", manifest, result, [{"status": "still_present"}])["gate"]
