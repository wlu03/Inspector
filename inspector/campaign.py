"""Bounded functional exploration, edge cases, and coverage checks."""

from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path

from .assertions import Assertion
from .driver import control_key, is_field, is_nav
from .findings import build_finding, build_repro_spec
from .models import ActionType, Confidence, Surface
from .probes import arithmetic, goal_score, screen_id, snapshot


class Campaign:
    def __init__(self, session, goal, history, max_steps):
        self.session = session
        self.goal = goal
        self.history = history
        self.limit = min(
            session.guard.max_iterations,
            max_steps if max_steps is not None else session.guard.max_iterations,
        )
        self.functional_limit = min(self.limit, max(4, min(18, self.limit * 3 // 5)))
        self.rounds = {r: [] for r in ("functional", "adversarial", "coverage")}
        self.screens = {}
        self.edges = []
        self.facts = {}
        self.routes = set()
        self.seen = set()
        self.used = set()
        self.screen = ""
        self.data = {}
        self.desktop = session.record.surface in (Surface.WEB, Surface.ELECTRON)
        self.coverage_budget = 2 if self.desktop else 1
        self.audit_count = 0
        self.shared = {}
        self.pending_input = None
        self.native_values = {}
        self.zero_progress = set()
        self.scanned_ids = set()

    @property
    def controls(self):
        from .autopilot import _confine

        return [
            e
            for e in _confine(self.session.last_elements)
            if e.interactivity and e.href != "external"
        ]

    def can_act(self, count=1, reserve=0):
        return (
            not self.session.guard.exhausted() and len(self.history) + count + reserve <= self.limit
        )

    def result(self, phase, name, status, evidence, ids=()):
        n = self.session.trace._frame_n
        self.rounds[phase].append(
            {
                "scenario": name,
                "screen": self.screen,
                "status": status,
                "evidence": str(evidence)[:400],
                "finding_ids": list(ids),
                "frame": f"frame_{n - 1:04d}.png" if n else None,
                "step": len(self.history),
            }
        )

    def check(self, phase, name, expected, actual, assertions, *, target=None):
        evidence = f"expected {expected}, observed {actual}"
        if expected == actual:
            self.result(phase, name, "pass", evidence)
            return
        key = (self.screen, name)
        if key not in self.shared:
            n = self.session.trace._frame_n
            f = build_finding(
                session_id=self.session.record.id,
                trace_id=self.session.record.trace_id,
                summary=f"{name} on {self.screen}: {evidence}"[:240],
                expected=str(expected),
                actual=str(actual),
                suspected_area=target.component if target else "",
                severity=self._severity(name),
                confidence=Confidence.HIGH,
                repro=self.session.action_log[-6:],
                bbox=target.bbox if target else [],
                screenshot_refs=[f"frame_{n - 1:04d}.png"] if n else [],
            )
            f.repro_spec = build_repro_spec(self.session, assertions)
            f.check = name
            self.session.trace.save_finding(f)
            self.session.record.findings.append(f.id)
            self.shared[key] = f.id
        self.result(phase, name, "fail", evidence, [self.shared[key]])

    @staticmethod
    def _severity(name):
        from .models import Severity

        return Severity.HIGH if name in ("cart total", "duplicate submission") else Severity.MEDIUM

    def scan(self, action="launch"):
        """Register actual transitions, measuring every distinct screen once."""
        self.data = snapshot(self.session)
        previous = self.screen
        self.screen = screen_id(self.session.last_elements, self.data)
        if previous and self.screen != previous:
            self.edges.append({"from": previous, "action": action, "to": self.screen})
        controls = self.controls
        for el in controls:
            self.seen.add((self.screen, control_key(el)))
            if is_nav(el) and el.href:
                self.routes.add(el.href)
        # Refresh cross-screen facts after mutations without double-reporting them.
        comparisons = list(arithmetic(self.data, self.facts))
        if self.session.record.surface == Surface.IOS:
            self.native_scan(previous)
        if self.screen in self.screens:
            return
        self.screens[self.screen] = {
            "title": self.data.get("heading", ""),
            "controls": len(controls),
            "fields": [e for e in controls if is_field(e) and e.input_type != "password"],
            "toggles": [
                e
                for e in controls
                if e.role in ("select", "switch")
                or (e.role != "input" and e.label.lower() in ("off", "on"))
            ],
        }
        before = len(self.session.record.findings)
        for name, expected, actual, text in comparisons:
            self.check("functional", name, expected, actual, [Assertion(kind="text", target=text)])
        if not self.desktop and controls:
            current = [e.label for e in self.session.last_elements if e.label]
            self.screens[self.screen]["title"] = (
                getattr(self.session.adapter, "screen_title", "")
                or next(
                    (
                        e.label
                        for e in self.session.last_elements
                        if e.role in ("heading", "navigationbar")
                    ),
                    "",
                )
                or next((x for x in current if len(x) > 1), "")
            )
        if self.desktop:
            try:
                audit, ids = self.session.audit()
                cdp = getattr(self.session.adapter, "cdp", None)
                if cdp and hasattr(cdp, "inert_buttons"):
                    for label in cdp.inert_buttons():
                        target = next((e for e in controls if e.label == label), None)
                        if target:
                            self.check(
                                "coverage",
                                f"inert button {label}",
                                "activation handler",
                                "no listener or default action",
                                [Assertion(kind="activation", target=label)],
                                target=target,
                            )
            except Exception as exc:
                self.result("coverage", "DOM audit", "inconclusive", exc)
                return
            self.scanned_ids.update(self.session.record.findings[before:])
            issues = sum(
                len(audit.get(k, []))
                for k in ("axe_violations", "broken_images", "unlabeled_inputs")
            )
            if audit.get("axe_ran"):
                self.audit_count += 1
            status = "fail" if issues else ("pass" if audit.get("axe_ran") else "inconclusive")
            self.result(
                "coverage",
                "DOM audit",
                status,
                f"{issues} issues. axe ran: {bool(audit.get('axe_ran'))}",
                ids,
            )
        else:
            unnamed = [e for e in controls if not e.label and not e.selector]
            self.result(
                "coverage",
                "accessible controls",
                ("fail" if unnamed else "pass") if controls else "inconclusive",
                f"{len(controls)} interactive controls, {len(unnamed)} unnamed",
            )

    def native_scan(self, previous):
        """Compare the same identified fields on return from a native form."""
        labels = {e.label for e in self.session.last_elements if e.role == "statictext"}
        if any(re.search(r"\b0%\s+complete\b", label, re.I) for label in labels):
            self.zero_progress.add(self.screen)
        if previous == self.screen or self.screen not in self.screens:
            return
        values = self.native_values.get(self.screen, {})
        for original in self.screens[self.screen]["fields"]:
            expected = values.get(original.selector)
            if not expected or expected not in labels:
                continue
            field = self.find(original)
            if not field or field.label != original.label:
                continue
            # A matching saved summary and an empty edit field must both be visible.
            state = self.session.adapter.control_state(field.id)
            if "value" in state and state["value"] in ("", original.label):
                self.check(
                    "functional",
                    "saved field empty on return",
                    expected,
                    "empty",
                    [Assertion(kind="value", on=field.selector, op="equals", expected=expected)],
                    target=field,
                )

    def native_progress(self, field, actual):
        if not field.selector or self.session.record.surface != Surface.IOS:
            return
        values = self.native_values.setdefault(self.screen, {})
        values[field.selector] = actual
        fields = self.screens[self.screen]["fields"]
        total = len(fields)
        if (
            self.screen not in self.zero_progress
            or total < 2
            or len({e.selector for e in fields if e.selector}) != total
        ):
            return
        percentages = [
            m[1]
            for e in self.session.last_elements
            if e.role == "statictext"
            if (m := re.search(r"\b(\d+)%\s+complete\b", e.label, re.I))
        ]
        if len(percentages) != 1:
            return
        expected = str(int(100 * len(values) / total + 0.5))
        if abs(int(expected) - int(percentages[0])) == 1:
            self.check(
                "functional",
                "form completion rounding",
                expected,
                percentages[0],
                [Assertion(kind="text", target=f"{expected}% complete")],
                target=field,
            )

    def after(self, phase, title, before, target, count, changed, error=""):
        ids = [i for i in self.session.record.findings[count:] if i not in self.scanned_ids]
        changed_screen = self.screen != before
        if target:
            self.used.add((before, control_key(target)))
        status = "fail" if ids else "inconclusive"
        detail = error or f"screen changed: {changed_screen}, pixels changed: {changed}"
        if not error and not ids and target and target.href:
            expected = target.href.rstrip("/")
            status = "pass" if expected == self.screen.rstrip("/") else "inconclusive"
            detail = f"requested {target.href}, reached {self.screen}"
        self.result(phase, title, status, detail, ids)
        if (
            target
            and not error
            and self.session.record.surface == Surface.IOS
            and target.role == "button"
            and before == self.screen == target.label
            and target.bbox[1] < 0.16
            and self.screen in self.native_values
        ):
            parent = next((edge["from"] for edge in self.edges if edge["to"] == before), "")
            if parent and any(e.role == "button" and e.label == parent for e in self.controls):
                self.check(
                    phase,
                    "duplicate screen on back",
                    parent,
                    self.screen,
                    [Assertion(kind="heading", target=parent)],
                    target=target,
                )
        if (
            self.pending_input
            and target
            and not changed_screen
            and re.match(r"^(add|save|submit)\b", target.label, re.I)
        ):
            el, value = self.pending_input
            self.pending_input = None
            field = self.find(el)
            if field and field.source == "a11y":
                observed = self.session.adapter.control_state(field.id).get("value")
                if observed and str(observed) != value:
                    self.check(
                        phase,
                        "saved input changed",
                        value,
                        str(observed),
                        [
                            Assertion(
                                kind="value",
                                on=field.selector or field.label,
                                op="equals",
                                expected=value,
                            )
                        ],
                        target=field,
                    )

    def act(self, phase, title, kind, el=None, **kwargs):
        if not self.can_act():
            self.result(phase, title, "skipped", "Step, time or progress limit reached")
            return False
        before = self.screen
        ids = len(self.session.record.findings)
        target = el.id if el else None
        error = ""
        changed = False
        try:
            _, changed, _ = self.session.act(ActionType(kind), target_id=target, **kwargs)
        except Exception as exc:
            error = str(exc)[:150]
        self.history.append(
            {
                "step": len(self.history),
                "action": kind,
                "target_id": target,
                "target_label": el.label if el else "",
                "text": kwargs.get("text"),
                "changed": changed,
                "reason": title,
                "error": error or None,
            }
        )
        if not error:
            self.scan(title)
        self.after(phase, title, before, el, ids, changed, error)
        return not error

    def find(self, el):
        items = [e for e in self.controls if control_key(e) == control_key(el)]
        return items[0] if len(items) == 1 else None

    def visit(self, path):
        if path == self.screen:
            return True
        link = next((e for e in self.controls if e.href == path), None)
        if link:
            self.act("adversarial", "return to form", "click", link)
        return self.screen == path

    def input_check(self, el, value):
        field = self.find(el)
        if not field or not value:
            return
        try:
            actual = self.session.adapter.control_state(field.id).get("value")
        except Exception:
            actual = None
        if actual is None or actual == "":
            self.result("functional", "input read-back", "inconclusive", "No readable field value")
            return
        self.pending_input = (field, str(actual))
        self.native_progress(field, str(actual))
        expected = value if value not in str(actual) else actual
        self.check(
            "functional",
            "input integrity",
            expected,
            actual,
            [
                Assertion(
                    kind="value", on=field.selector or field.label, op="equals", expected=value
                )
            ],
            target=field,
        )
        # Native character counters are often distinct accessibility labels.
        counters = [e for e in self.session.last_elements if re.fullmatch(r"\d+/\d+", e.label)]
        if len(counters) == 1 and str(actual).isascii() and value in str(actual):
            count, limit = counters[0].label.split("/")
            self.check(
                "functional",
                "character counter",
                str(len(actual)),
                count,
                [Assertion(kind="text", target=f"{len(actual)}/{limit}")],
                target=field,
            )

    def invalid_form(self, path, field):
        phase = "adversarial"
        if not self.can_act(4 + int(self.screen != path), self.coverage_budget):
            self.result(phase, "invalid input", "skipped", "Insufficient remaining steps")
            return
        if not self.visit(path) or not (field := self.find(field)):
            self.result(phase, "invalid input", "skipped", "Could not revisit the field")
            return
        if not self.act(phase, "focus field", "click", field):
            return
        if not self.act(phase, "select existing value", "key", key="SelectAll"):
            return
        if not self.act(phase, "malformed email", "type", text="invalid-address"):
            return
        submit = next(
            (
                e
                for e in self.controls
                if re.search(r"^(save|submit|continue|invite|apply)\b", e.label, re.I)
            ),
            None,
        )
        if not submit:
            self.result(phase, "validation", "skipped", "No matching form action")
            return
        current = self.find(field)
        state = self.session.adapter.control_state(current.id) if current else {}
        if (state or {}).get("value") != "invalid-address":
            self.result(phase, "validation", "inconclusive", "Could not confirm input value")
            return
        previous = self.data.get("notices", "")
        if not self.act(phase, "repeat submission", "double_click", submit):
            return
        notice = self.data.get("notices", "")
        success = re.search(r"\b(saved|sent|created|success(?:ful(?:ly)?)?|added)\b", notice, re.I)
        if (
            success
            and previous != notice
            and not re.search(r"\b(not|failed|invalid|error)\b", notice, re.I)
        ):
            self.check(
                phase,
                "invalid email accepted",
                "validation error",
                notice,
                [Assertion(kind="validation", target=notice)],
                target=submit,
            )
        elif re.search(r"\b(invalid|required|error)\b", notice, re.I):
            self.result(phase, "validation", "pass", notice)
        else:
            self.result(
                phase, "validation", "inconclusive", notice or "No explicit validation response"
            )
        writes = Counter(
            (r.get("method"), r.get("url"))
            for r in self.session.last_network
            if r.get("method") in ("POST", "PUT", "PATCH")
            and str(r.get("status", "")).startswith("2")
        )
        if any(n > 1 for n in writes.values()):
            self.result(
                phase,
                "duplicate submission",
                "inconclusive",
                "Repeated successful writes to the same endpoint. Check idempotency.",
            )

    def persistence(self, path, toggle):
        phase = "adversarial"
        select = toggle.role == "select"
        if not self.can_act(3 + int(self.screen != path), self.coverage_budget):
            self.result(phase, "state persistence", "skipped", "Insufficient remaining steps")
            return
        if not toggle.selector or not self.visit(path) or not (toggle := self.find(toggle)):
            self.result(phase, "state persistence", "skipped", "No route back to setting")
            return
        away = next((e for e in self.controls if e.href and e.href != path), None)
        if not away:
            self.result(phase, "state persistence", "skipped", "No stable return path or selector")
            return

        def read():
            current = self.find(toggle)
            if current:
                state = self.session.adapter.control_state(current.id)
                return state.get("value") if select else current.label
            return None

        initial = read()
        if select:
            if not self.act(phase, "select next option", "key", toggle, key="SelectNext"):
                return
        elif not self.act(phase, "change setting", "click", toggle):
            return
        changed = read()
        if not changed or changed == initial:
            self.result(phase, "state persistence", "inconclusive", "No measurable setting change")
            return
        away = self.find(away)
        if away and self.act(phase, "leave settings", "click", away) and self.screen != path:
            if self.visit(path) and (returned := read()) is not None:
                name = "selection reset" if select else "toggle reset"
                assertion = (
                    Assertion(kind="value", on=toggle.selector, op="equals", expected=changed)
                    if select
                    else Assertion(
                        kind="state",
                        target="text",
                        on=toggle.selector,
                        op="equals",
                        expected=changed,
                    )
                )
                self.check(phase, name, changed, returned, [assertion], target=toggle)
                return
        self.result(
            phase, "state persistence", "inconclusive", "Could not re-read the same setting"
        )

    def boundary(self, screens):
        """Exercise text limits without submitting generated content."""
        phase = "adversarial"
        for path, info in sorted(screens, key=lambda item: item[0] != self.screen):
            field = next(
                (
                    e
                    for e in info["fields"]
                    if e.input_type in ("text", "search", "")
                    and not re.search("card|password|email|@", e.label + e.caption, re.I)
                ),
                None,
            )
            if not field:
                continue
            if not self.can_act(4 + int(self.screen != path), self.coverage_budget):
                break
            if not self.visit(path) or not (current := self.find(field)):
                continue
            if not self.act(phase, "focus boundary field", "click", current):
                return
            for name, value in (("whitespace", "   "), ("length", "A" * 512), ("unicode", "Å東京")):
                if not self.can_act(3, self.coverage_budget):
                    break
                if not self.act(phase, "select contents", "key", key="SelectAll"):
                    return
                if not self.act(phase, name, "type", text=value):
                    return
                live = self.find(field)
                state = self.session.adapter.control_state(live.id) if live else {}
                actual = (state or {}).get("value")
                status = "pass" if actual == value else "inconclusive"
                self.result(
                    phase,
                    f"{name} read-back",
                    status,
                    f"sent {len(value)} characters, read {len(actual or '')}",
                )
            if self.can_act(1, self.coverage_budget):
                self.act(phase, "interrupt edit", "key", key="Escape")
            return
        self.result(phase, "boundary inputs", "skipped", "No eligible field or budget")

    def edge_cases(self):
        phase = "adversarial"
        if not self.desktop:
            if self.controls and self.can_act(1, self.coverage_budget):
                fields = [e for e in self.controls if is_field(e)]
                if fields:
                    self.act(phase, "boundary input", "type", fields[0], text="007")
                else:
                    self.act(
                        phase,
                        "interrupted flow",
                        "key",
                        key="Back" if self.session.record.surface == Surface.ANDROID else "Escape",
                    )
            return
        screens = sorted(
            list(self.screens.items()),
            key=lambda x: -goal_score(self.goal, x[0] + " " + x[1]["title"]),
        )
        for path, info in screens:
            for field in info["fields"]:
                if re.search("email|@", field.label + field.caption + field.input_type, re.I):
                    self.invalid_form(path, field)
        for path, info in screens:
            for toggle in sorted(info["toggles"], key=lambda t: t.role == "select"):
                self.persistence(path, toggle)
        self.boundary(screens)
        if self.can_act(1, self.coverage_budget) and self.data.get("dialog"):
            dialog = self.data.get("dialog")
            self.act(phase, "interrupt with Escape", "key", key="Escape")
            if dialog:
                self.result(
                    phase,
                    "dialog dismissed",
                    "pass" if not self.data.get("dialog") else "inconclusive",
                    "Checked dialog after Escape",
                )

    def coverage(self):
        phase = "coverage"
        if not self.desktop:
            if self.controls and self.can_act():
                self.act(phase, "scroll for more controls", "scroll", direction="down")
            return
        if self.can_act() and self.act(phase, "keyboard navigation", "key", key="Tab"):
            focus = self.data.get("focus")
            self.result(
                phase,
                "keyboard focus",
                "pass" if focus else "inconclusive",
                focus or "No visible focused control",
            )
        else:
            self.result(phase, "keyboard focus", "skipped", "No remaining step budget")
        if self.session.guard.exhausted() or not self.can_act():
            self.result(phase, "narrow viewport", "skipped", "No remaining step budget")
            return
        w, h = self.session.adapter.screen_size()
        if not self.session.set_viewport(375, 812):
            self.result(phase, "narrow viewport", "skipped", "Viewport resize unsupported")
            return
        try:
            self.session.observe()
            narrow = snapshot(self.session)
            if "overflow" in narrow:
                self.check(phase, "horizontal overflow at 375px", 0, narrow["overflow"], [])
            else:
                self.result(phase, "narrow viewport", "inconclusive", "No layout measurements")
        finally:
            if not self.session.set_viewport(w, h):
                self.result(phase, "restore viewport", "inconclusive", "Resize failed")
            self.session.observe()

    def finish(self):
        for phase, probe in (("adversarial", self.edge_cases), ("coverage", self.coverage)):
            try:
                probe()
            except Exception as exc:
                self.result(phase, phase, "inconclusive", exc)
        rounds = []
        for phase, cases in self.rounds.items():
            if not cases:
                self.result(phase, phase, "skipped", "No eligible controls or budget")
            rounds.append(
                {
                    "name": phase,
                    "counts": dict(Counter(c["status"] for c in cases)),
                    "scenarios": cases,
                }
            )
        coverage = {
            "screens": list(self.screens),
            "edges": self.edges,
            "titles": [v["title"] for v in self.screens.values()],
            "routes_discovered": sorted(self.routes),
            "routes_visited": sorted(self.routes.intersection(self.screens)),
            "controls_discovered": len(self.seen),
            "controls_exercised": len(self.used),
            "screens_audited": self.audit_count,
        }
        report = {"rounds": rounds, "coverage": coverage}
        (Path(self.session.trace.dir) / "campaign.json").write_text(json.dumps(report, indent=2))
        return report
