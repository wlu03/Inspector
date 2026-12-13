"""Generate standalone regression artifacts from typed reproduction steps."""

from __future__ import annotations

import json
import re
from urllib.parse import urlsplit

from .models import ReproSpec


def _quote(value):
    return json.dumps(value, ensure_ascii=True)


def _route(value):
    p = urlsplit(value)
    if p.scheme and p.scheme not in ("http", "https", "file"):
        raise ValueError("Only browser app routes can be exported")
    if value.startswith("//") or p.path.startswith("//") or "\\" in p.path:
        raise ValueError("Expected a relative application route")
    path = (p.path or "/") if p.scheme != "file" else ""
    return path + ("?" + p.query if p.query else "") + ("#" + p.fragment if p.fragment else "")


def _locator(label, selector=""):
    if selector:
        return f"page.locator({_quote(selector)})"
    if not label or re.fullmatch(r"\(\d+, ?\d+\)", label):
        raise ValueError("Re-record the gesture using a named control")
    return f"page.getByText({_quote(label)}, {{ exact: true }})"


def playwright(spec: ReproSpec, title: str) -> str:
    electron = spec.surface == "electron"
    out = ["import { test, expect } from '@playwright/test';"]
    if electron:
        out.append("import { _electron } from 'playwright';")
    out.append("test(" + _quote(title) + ", async (" + ("" if electron else "{ page }") + ") => {")
    if electron:
        out += [
            "  const app = await _electron.launch({args:[process.env.APP_PATH || '.']});",
            "  try {",
            "    const page = await app.firstWindow();",
        ]
    body = [
        "const errors: string[] = [];",
        "page.on('pageerror', error => errors.push(error.message));",
    ]
    route = _route(spec.route)
    if not electron:
        body.append(
            "await page.goto(new URL("
            + _quote(route)
            + ", process.env.BASE_URL || 'http://localhost:3000').href);"
        )
    elif "#" in route:
        body.append(
            "await page.evaluate(hash => { location.hash = hash; }, "
            + _quote(route[route.index("#") :])
            + ");"
        )
    for step in spec.steps:
        a = step.action
        if a in ("click", "double_click", "right_click", "hover", "drag"):
            loc = _locator(step.locator, step.selector)
            method = {
                "click": "click()",
                "double_click": "dblclick()",
                "hover": "hover()",
                "right_click": "click({button:'right'})",
            }.get(a)
            if a == "drag":
                method = f"dragTo({_locator(step.to_locator)})"
            body.append(f"await {loc}.{method};")
        elif a == "type":
            if step.selector or step.locator:
                body.append(f"await {_locator(step.locator, step.selector)}.click();")
            body.append(f"await page.keyboard.insertText({_quote(step.text or '')});")
        elif a == "key":
            key = "ControlOrMeta+a" if step.key == "SelectAll" else step.key
            receiver = (
                _locator(step.locator, step.selector)
                if step.locator or step.selector
                else "page.keyboard"
            )
            if key == "SelectNext":
                if receiver == "page.keyboard":
                    raise ValueError("SelectNext requires a targeted select")
                body.append(
                    f"await {receiver}.selectOption(await {receiver}.evaluate((el: HTMLSelectElement) => "
                    "[...el.options].find(o => !o.matches(':disabled') && o.value && "
                    "o.value !== el.value)!.value));"
                )
            else:
                body.append(f"await {receiver}.press({_quote(key)});")
        elif a == "navigate":
            path = _route(step.url)
            if electron and not path.startswith("#"):
                raise ValueError("Electron export supports hash routes only")
            body.append(f"await page.goto(new URL({_quote(path)}, page.url()).href);")
        elif a in ("back", "forward", "reload"):
            method = {"back": "goBack", "forward": "goForward", "reload": "reload"}[a]
            body.append(f"await page.{method}();")
        elif a == "scroll":
            n = step.amount * (-1 if step.direction == "up" else 1)
            body.append(f"await page.mouse.wheel(0, await page.evaluate(() => innerHeight*{n}/9));")
        elif a == "wait":
            body.append("await page.waitForTimeout(1000);")
        else:
            raise ValueError(f"Unsupported Playwright action: {a}")
    for check in spec.oracle:
        kind, op = check.kind.value, check.op.value
        neg = "not." if op == "absent" else ""
        if kind == "text" and op in ("present", "contains", "absent"):
            body.append(
                f"await expect(page.locator('body')).{neg}toContainText({_quote(check.target)});"
            )
        elif kind == "validation":
            body.append(
                "await expect(page.locator('[role=status],[role=alert],.toast,.error')"
                ".filter({hasText:/\\b(invalid|required|must be|not valid)\\b/i})"
                ".first()).toBeVisible();"
            )
        elif kind == "url" and op in ("contains", "present", "equals"):
            method = "toBe" if op == "equals" else "toContain"
            body.append(f"await expect.poll(() => page.url()).{method}({_quote(check.target)});")
        elif kind == "state" and check.target == "text" and op == "equals":
            selector = next((s.selector for s in spec.steps if s.selector == check.on), "")
            if not selector:
                raise ValueError("Missing state control selector")
            body.append(
                f"await expect(page.locator({_quote(selector)})).toHaveText({_quote(check.expected)});"
            )
        elif kind == "value" and op == "equals":
            field = next(
                (
                    s.selector
                    for s in reversed(spec.steps)
                    if s.selector and check.on in (s.locator, s.selector)
                ),
                "",
            )
            target = (
                _locator(check.on, field)
                if field
                else f"page.getByLabel({_quote(check.on)}, {{exact:true}})"
            )
            body.append(f"await expect({target}).toHaveValue({_quote(str(check.expected))});")
        else:
            raise ValueError(f"Cannot faithfully export {kind}/{op} as a Playwright assertion")
    body += ["await page.waitForTimeout(400);", "expect(errors).toEqual([]);"]
    out.extend(("    " if electron else "  ") + line for line in body)
    if electron:
        out.append("  } finally { await app.close(); }")
    return "\n".join([*out, "});", ""])


def _maestro_string(text):
    if "$" + "{" in text:
        raise ValueError("Maestro expressions are unsupported in recorded values")
    return _quote(text)


def maestro(spec: ReproSpec, app_id: str) -> str:
    if not re.fullmatch(r"[\w.-]+", app_id):
        raise ValueError("Provide the installed application ID for Maestro")
    out = [f"appId: {_quote(app_id)}", "---", "- launchApp"]
    for step in spec.steps:
        a = step.action
        if a in ("click", "double_click", "type"):
            if step.selector:
                out.extend(["- tapOn:", "    id: " + _maestro_string(re.escape(step.selector))])
            elif step.locator and not step.locator.startswith("("):
                out.append("- tapOn: " + _maestro_string(re.escape(step.locator)))
            elif a != "type" or step.locator:
                raise ValueError("Maestro needs an accessible label or resource ID")
            if a == "double_click":
                if not step.selector:
                    out[-1:] = ["- tapOn:", "    text: " + _maestro_string(re.escape(step.locator))]
                out.append("    repeat: 2")
            if a == "type":
                out.append("- inputText: " + _maestro_string(step.text or ""))
        elif a == "scroll":
            out.extend(
                ["- swipe:", "    direction: " + ("DOWN" if step.direction == "up" else "UP")]
            )
        elif a == "key" and step.key in ("Enter", "Return", "Back", "Backspace"):
            out.append(
                "- pressKey: "
                + {"Return": "Enter", "Backspace": "Backspace"}.get(step.key, step.key)
            )
        elif a == "wait":
            out.append("- waitForAnimationToEnd")
        else:
            raise ValueError(f"Cannot faithfully export {a} as a Maestro action")
    for check in spec.oracle:
        if check.kind.value == "value" and check.op.value == "equals" and check.on:
            selector = next(
                (
                    s.selector
                    for s in reversed(spec.steps)
                    if s.selector and check.on in (s.selector, s.locator)
                ),
                "",
            )
            if not selector or check.expected is None:
                raise ValueError("Maestro value checks need an explicit control ID and value")
            out.extend(
                [
                    "- assertVisible:",
                    "    id: " + _maestro_string(re.escape(selector)),
                    "    text: " + _maestro_string(re.escape(str(check.expected))),
                ]
            )
            continue
        if check.kind.value != "text" or check.op.value not in ("present", "contains", "absent"):
            raise ValueError("Maestro supports text and resource-ID value assertions")
        op = "assertNotVisible" if check.op.value == "absent" else "assertVisible"
        out.append(f"- {op}: " + _maestro_string(".*" + re.escape(check.target) + ".*"))
    return "\n".join(out) + "\n"


def export(spec: ReproSpec, title: str, app_id="") -> dict:
    if not spec.steps:
        raise ValueError("No reproduction steps available")
    for step in spec.steps:
        if not step.has_parameters():
            raise ValueError(f"Missing or invalid {step.action} parameters")
    if any(
        not a.target.strip() for a in spec.oracle if a.kind.value in ("text", "url", "validation")
    ):
        raise ValueError("Missing assertion target")
    if spec.surface in ("web", "electron"):
        fmt, name, content = "playwright", "regression.spec.ts", playwright(spec, title)
    elif spec.surface in ("android", "ios"):
        fmt, name, content = "maestro", "regression.yaml", maestro(spec, app_id)
    else:
        raise ValueError("Unsupported surface for regression export")
    return {
        "format": fmt,
        "filename": name,
        "content": content,
        "assertions": len(spec.oracle),
        "warning": ""
        if spec.oracle
        else "Crash smoke test only. No behavioral assertions recorded.",
    }
