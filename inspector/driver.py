from __future__ import annotations

import io
import json
import re
from dataclasses import dataclass

from .config import Config
from .models import ActionType, Element

# Actions the driver may emit. "done" is a sentinel (not an ActionType) that ends
# the run; everything else maps 1:1 onto ActionType for `session.act`.
DONE = "done"
_VALID_ACTIONS = {a.value for a in ActionType} | {DONE}


@dataclass
class Decision:
    """One step the driver chose: the next action plus optional bug judgment."""

    action: str = "wait"
    target_id: int | None = None
    text: str | None = None
    key: str | None = None
    expectation: str = ""   # what the action is supposed to achieve
    reason: str = ""        # why the driver picked it (for the trace/history)
    bug: dict | None = None  # {summary, severity, expected, actual} when judged broken

    @property
    def is_done(self) -> bool:
        return self.action == DONE

    def action_type(self) -> ActionType:
        return ActionType(self.action)


_SYSTEM = (
    "You are the brain of an autonomous UI tester. Your job is to TRY TO BREAK the app, "
    "not to confirm it works. You are given a screenshot of a running app with NUMBERED "
    "boxes over the interactive elements, the element list, the goal, the actions taken "
    "so far, and the most recent logs. Decide the SINGLE next action that best STRESSES "
    "the app toward the goal and surfaces bugs — prefer adversarial moves (empty/invalid/"
    "overflow/injection input, rapid re-clicks, Escape and keyboard nav, empty states, "
    "bogus routes) over happy-path clicks. When you see something broken (a crash, an "
    "error toast or console error, an action that did nothing when it should have, a "
    "wrong screen, a missing element, layout overflow), report it in `bug`. When the app "
    "has been adversarially exercised enough to judge it, choose action \"done\".\n"
    "EXPLORE WIDE AND DEEP: never repeat an action that already returned changed=false in "
    "ACTIONS SO FAR — it will not work the second time. Cover every screen (navigate via "
    "the tab/nav elements), but also go DEEP: when a screen has a form or a multi-step "
    "flow, COMPLETE it end-to-end — fill EVERY field, submit/continue, read the result — "
    "then navigate AWAY and RE-ENTER the same screen to check whether the state persisted. "
    "The subtlest bugs (lost edits, stale or normalized values, wrong screen after Back, "
    "a counter/total that's off) only surface after a SPECIFIC multi-step sequence, not a "
    "single tap. Push several levels into nested navigation before backing out."
)

_PROTOCOL = (
    'Reply with ONLY a JSON object (no prose, no code fence):\n'
    '{"action": "click|double_click|type|scroll|key|wait|done", '
    '"target_id": <int id from the list, or null>, '
    '"text": <string for type, else null>, '
    '"key": <key name for key action, else null>, '
    '"expectation": "<what should happen after this action>", '
    '"reason": "<one short sentence>", '
    '"bug": {"summary": "...", "severity": "low|medium|high|critical", '
    '"expected": "...", "actual": "..."} or null}'
)

# The same contract as `_PROTOCOL`, expressed as a JSON schema so the Anthropic path
# can hand it to structured outputs and get a decision that CANNOT fail to parse.
# Schema rules: every object needs `additionalProperties: false` plus a full `required`
# list, and numeric/string bounds are unsupported — the parsers still clamp and drop
# hallucinated ids, so the schema only has to pin down the shape.
_DECISION_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "action": {
            "type": "string",
            "enum": sorted(_VALID_ACTIONS),
            "description": "the single next action; 'done' ends the run",
        },
        "target_id": {
            "anyOf": [{"type": "integer"}, {"type": "null"}],
            "description": "id from the element list, or null when the action needs no target",
        },
        "text": {"anyOf": [{"type": "string"}, {"type": "null"}],
                 "description": "text to type, else null"},
        "key": {"anyOf": [{"type": "string"}, {"type": "null"}],
                "description": "key name for a key action, else null"},
        "expectation": {"type": "string",
                        "description": "what should happen after this action"},
        "reason": {"type": "string", "description": "one short sentence"},
        "bug": {
            "anyOf": [
                {
                    "type": "object",
                    "properties": {
                        "summary": {"type": "string"},
                        "severity": {"type": "string",
                                     "enum": ["low", "medium", "high", "critical"]},
                        "expected": {"type": "string"},
                        "actual": {"type": "string"},
                    },
                    "required": ["summary", "severity", "expected", "actual"],
                    "additionalProperties": False,
                },
                {"type": "null"},
            ],
            "description": "the defect you just observed, else null",
        },
    },
    "required": ["action", "target_id", "text", "key", "expectation", "reason", "bug"],
    "additionalProperties": False,
}


def _format_elements(elements: list[Element], limit: int = 40) -> str:
    rows = []
    for el in elements[:limit]:
        label = (el.label or "").strip().replace("\n", " ")[:60]
        rows.append(f"  [{el.id}] {el.role or '?'}: {label!r} (interactive={el.interactivity})")
    if len(elements) > limit:
        rows.append(f"  … {len(elements) - limit} more")
    return "\n".join(rows) or "  (none detected)"


def _format_history(history: list[dict], limit: int = 8) -> str:
    if not history:
        return "  (nothing yet)"
    rows = []
    for h in history[-limit:]:
        rows.append(
            f"  #{h.get('step')}: {h.get('action')} target={h.get('target_id')} "
            f"({h.get('target_label', '')[:30]}) -> changed={h.get('changed')}"
        )
    return "\n".join(rows)


def build_decision_prefix() -> str:
    """The half of the decision prompt that is identical on every turn of every run.

    Split out from the per-turn state so the Anthropic path can put it FIRST and hang
    a cache breakpoint off it: prompt caching is a prefix match, so a single byte of
    per-turn data ahead of the marker would make every step a cache miss. Pure, and
    deliberately free of anything derived from the session.
    """
    from .adversarial import catalog_text

    return (
        f"{_SYSTEM}\n\n"
        f"ADVERSARIAL MOVES TO TRY (pick the one that fits what's on screen):\n"
        f"{catalog_text()}"
    )


def build_decision_state(
    goal: str, elements: list[Element], history: list[dict], logs: list[str]
) -> str:
    """The per-turn half: goal, what's on screen, what we already tried, fresh logs.

    Everything here changes step to step, so it must sit AFTER the cache breakpoint
    (and after the Set-of-Mark image, which changes too). Pure.
    """
    recent_logs = "\n".join(f"  {ln}" for ln in (logs or [])[-12:]) or "  (none)"
    return (
        f"GOAL: {goal}\n\n"
        f"ELEMENTS (id → role: label):\n{_format_elements(elements)}\n\n"
        f"ACTIONS SO FAR:\n{_format_history(history)}\n\n"
        f"RECENT LOGS:\n{recent_logs}"
    )


def build_decision_prompt(
    goal: str, elements: list[Element], history: list[dict], logs: list[str]
) -> str:
    """The whole decision prompt as ONE string, for backends that take plain text.

    The Replicate VLM has no content blocks and no structured outputs, so it needs
    the JSON protocol spelled out and gets everything concatenated. Pure.
    """
    return (
        f"{build_decision_prefix()}\n\n"
        f"{build_decision_state(goal, elements, history, logs)}\n\n"
        f"{_PROTOCOL}"
    )


def parse_decision(text: str, elements: list[Element] | None = None) -> Decision:
    """Extract a Decision from the model's raw text, defensively. Pure.

    Tolerates code fences and surrounding prose by grabbing the outermost JSON
    object. Unknown/empty actions fall back to a no-op `wait` so the loop never
    crashes on a malformed reply.
    """
    obj = _extract_json_object(text)
    if obj is None:
        return Decision(action="wait", reason="unparseable driver reply")

    action = str(obj.get("action", "wait")).strip().lower()
    if action not in _VALID_ACTIONS:
        action = "wait"

    target_id = _coerce_int(obj.get("target_id"))
    if target_id is not None and elements is not None:
        valid_ids = {e.id for e in elements}
        if target_id not in valid_ids:
            target_id = None  # hallucinated id → drop it rather than misclick

    bug = obj.get("bug")
    if not isinstance(bug, dict) or not str(bug.get("summary", "")).strip():
        bug = None

    return Decision(
        action=action,
        target_id=target_id,
        text=_coerce_str(obj.get("text")),
        key=_coerce_str(obj.get("key")),
        expectation=_coerce_str(obj.get("expectation")) or "",
        reason=_coerce_str(obj.get("reason")) or "",
        bug=bug,
    )


def _extract_json_object(text: str) -> dict | None:
    if not text:
        return None
    # direct parse first; then the outermost {...} span as a fallback.
    for candidate in (text, _outermost_braces(text)):
        if not candidate:
            continue
        try:
            obj = json.loads(candidate)
            if isinstance(obj, dict):
                return obj
        except Exception:
            continue
    return None


def _outermost_braces(text: str) -> str | None:
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1 or end <= start:
        return None
    return text[start : end + 1]


def _coerce_int(v) -> int | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, str):
        m = re.search(r"-?\d+", v)
        if m:
            return int(m.group())
    return None


def _coerce_str(v) -> str | None:
    if v is None:
        return None
    s = str(v).strip()
    return s or None


# --- code-aware "missing element" judgment (brain decides real-bug vs off-screen) ---

_MISSING_JUDGE = (
    "You are auditing a running UI against its source code. The source declares an "
    "interactive {kind} labeled {label!r} (at {source_ref}), but it is NOT among the "
    "elements currently rendered.\n\nCurrently rendered interactive elements:\n  {rendered}\n\n"
    "Look at the screenshot. Decide: is this element MISSING when it SHOULD be visible in "
    "the current state (a real bug), or is it legitimately not on this screen right now "
    "(behind a route/tab/modal, or a condition like an empty cart)?\n"
    'Reply with ONLY JSON: {{"is_bug": true|false, "severity": "low|medium|high", '
    '"reason": "<one short sentence>"}}'
)

_VERDICT_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "is_bug": {"type": "boolean",
                   "description": "true only when the element SHOULD be visible right now"},
        "severity": {"type": "string", "enum": ["low", "medium", "high"]},
        "reason": {"type": "string", "description": "one short sentence"},
    },
    "required": ["is_bug", "severity", "reason"],
    "additionalProperties": False,
}


def build_missing_judge_prompt(candidate, rendered: list[str]) -> str:
    """Prompt asking the brain whether a code-declared-but-absent element is a real
    bug or just off-screen (the conditional-rendering guard). Pure."""
    shown = ", ".join(rendered[:40]) or "(none)"
    return _MISSING_JUDGE.format(
        kind=candidate.kind, label=candidate.label,
        source_ref=candidate.source_ref, rendered=shown,
    )


def parse_verdict(text: str) -> dict:
    """Parse the brain's missing-element verdict, defensively. Pure."""
    obj = _extract_json_object(text) or {}
    return {
        "is_bug": bool(obj.get("is_bug", False)),
        "severity": (_coerce_str(obj.get("severity")) or "medium").lower(),
        "reason": _coerce_str(obj.get("reason")) or "",
    }


# --- adversarial verification: try to REFUTE a flagged finding ---

_REFUTE = (
    "A UI tester flagged a possible bug in the app shown. Your job is to REFUTE it: "
    "decide whether it is a REAL, reproducible defect or a FALSE POSITIVE (a benign log "
    "line, expected behavior, the tester misreading the screen, or a non-issue). Be "
    "skeptical — default to confirmed=false when uncertain or when there's no clear "
    "evidence of breakage in the screenshot.\n\n"
    "FLAGGED [{severity}]: {summary}\nexpected: {expected}\nactual: {actual}\n\n"
    'Reply with ONLY JSON: {{"confirmed": true|false, "reason": "<one sentence>"}}'
)

_REFUTE_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "confirmed": {"type": "boolean",
                      "description": "false unless the screenshot clearly evidences the defect"},
        "reason": {"type": "string", "description": "one sentence"},
    },
    "required": ["confirmed", "reason"],
    "additionalProperties": False,
}


def build_refute_prompt(finding: dict) -> str:
    """Adversarial prompt asking the brain to refute a flagged finding. Pure."""
    return _REFUTE.format(
        severity=finding.get("severity", ""), summary=finding.get("summary", ""),
        expected=finding.get("expected", ""), actual=finding.get("actual", ""),
    )


def parse_refute_verdict(text: str) -> dict:
    """Parse the refute verdict. Pure. Defaults to NOT confirmed (skeptical)."""
    obj = _extract_json_object(text) or {}
    return {"confirmed": bool(obj.get("confirmed", False)),
            "reason": _coerce_str(obj.get("reason")) or ""}


# --- the PLANNER: decompose the app into parts to test in parallel ---

_PLAN = (
    "You are PLANNING a parallel UI test. Given the app's first screen (the screenshot "
    "with numbered boxes) and the element list, identify the DISTINCT parts of this app "
    "that should each be tested by a separate agent — its screens, tabs, features, or "
    "flows (e.g. Settings, Profile, Checkout, Search). For each part give a short name "
    "and a focused, adversarial test goal. Aim for 2-6 parts; only include parts that are "
    "actually reachable from what you can see (nav tabs/links/buttons).\n\n"
    "ELEMENTS:\n{elements}\n\nOVERALL GOAL: {goal}\n\n"
    'Reply with ONLY JSON: {{"parts": [{{"name": "...", "goal": "test ..."}}]}}'
)

# `parse_plan` still caps the list at 6 and truncates the strings — array-length and
# string-length bounds aren't expressible in a structured-outputs schema.
_PLAN_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "parts": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "short name of the app part"},
                    "goal": {"type": "string", "description": "a focused, adversarial test goal"},
                },
                "required": ["name", "goal"],
                "additionalProperties": False,
            },
            "description": "2-6 distinct, reachable parts of the app",
        },
    },
    "required": ["parts"],
    "additionalProperties": False,
}


def build_plan_prompt(elements: list[Element], goal: str) -> str:
    """Prompt asking the brain to decompose the app into parallel-testable parts. Pure."""
    return _PLAN.format(elements=_format_elements(elements), goal=goal)


def parse_plan(text: str) -> list[dict]:
    """Parse the planner's decomposition into [{name, goal}]. Pure."""
    obj = _extract_json_object(text) or {}
    parts = obj.get("parts")
    out: list[dict] = []
    seen: set[str] = set()
    if isinstance(parts, list):
        for p in parts:
            if not isinstance(p, dict):
                continue
            name = _coerce_str(p.get("name"))
            if not name or name.lower() in seen:
                continue
            seen.add(name.lower())
            out.append({"name": name[:40],
                        "goal": (_coerce_str(p.get("goal")) or name)[:300]})
    return out[:6]


# --- the live Replicate-backed driver ---

class ReplicateDriver:
    """Calls a Replicate-hosted vision-language model to choose each next action.

    The frontier "brain" lives here (not in the host agent) so `test_app` is a
    single self-contained call. Replicate is lazy-imported so the package + pure
    tests still run without the cloud SDK.
    """

    def __init__(self, config: Config):
        self.config = config

    def decide(
        self,
        som: bytes,
        elements: list[Element],
        goal: str,
        history: list[dict],
        logs: list[str],
    ) -> Decision:
        prompt = build_decision_prompt(goal, elements, history, logs)
        text = self._run_model(som, prompt)
        return parse_decision(text, elements)

    def judge_missing_element(self, candidate, rendered: list[str], screenshot: bytes) -> dict:
        return parse_verdict(self._run_model(screenshot, build_missing_judge_prompt(candidate, rendered)))

    def verify_finding(self, finding: dict, screenshot: bytes) -> dict:
        return parse_refute_verdict(self._run_model(screenshot, build_refute_prompt(finding)))

    def plan(self, som: bytes, elements, goal: str) -> list[dict]:
        return parse_plan(self._run_model(som, build_plan_prompt(elements, goal)))

    def _run_model(self, image_bytes: bytes, prompt: str) -> str:
        import replicate  # lazy

        out = replicate.run(
            self.config.driver_ref,
            input={
                "image": io.BytesIO(image_bytes),
                "prompt": prompt,
                "max_tokens": 400,
                "temperature": 0.2,
            },
            use_file_output=False,
        )
        # Replicate VLMs stream either a string or a list of token strings.
        if isinstance(out, (list, tuple)):
            return "".join(str(x) for x in out)
        return str(out)


def words(label: str) -> set[str]:
    return set(re.findall(r"\w+", label.lower())) - {
        "a", "the", "and", "to", "on", "test", "app", "user", "button", "in", "it", "with"
    }


def is_field(el: Element) -> bool:
    if el.role == "input":
        return el.input_type in ("", "text", "search", "email", "tel", "number", "url")
    if el.role in ("textbox", "textarea", "textfield", "searchfield", "edittext", "textview"):
        return True
    return el.role in ("", "text", "icon") and bool(
        words(el.label) & {"name", "email", "search", "input", "message", "address"}
    )


def control_key(el: Element) -> tuple:
    """An ID only identifies a mark in one frame. Prefer durable app identifiers."""
    return (el.role, el.selector or el.href or el.caption or el.label.strip().casefold())


def is_nav(el: Element) -> bool:
    return el.role in ("a", "link", "tab") or bool(el.href)


def field_value(el: Element) -> str:
    hint = (el.caption + " " + el.label + " " + el.input_type).lower()
    if "email" in hint or "@" in hint:
        return "inspector@example.test"
    if words(hint) & {"price", "quantity", "amount", "qty"}:
        return "12"
    if el.input_type in ("number", "tel") or "name" in hint and el.source == "a11y":
        return "007"
    if el.input_type == "url":
        return "https://example.test"
    return "Alex Lee"


class HeuristicDriver:
    """Prioritize the requested route and finish its forms before leaving it."""

    def __init__(self):
        self._visited: set[tuple] = set()
        self.screen = ""
        self.destinations: set[str] = set()
        self._field_n = 0

    def decide(self, som, elements, goal, history, logs) -> Decision:
        from .adversarial import adversarial_value

        intent = words(goal)
        options = []
        occurrences = {}
        for el in elements:
            if not el.interactivity or el.href == "external":
                continue
            name = (el.caption + " " + el.label).lower()
            if el.input_type in ("password", "file") or el.role == "securetextfield":
                continue
            if re.search(r"\b(password|card number|sign out|log out|delete|remove|purchase|pay|place order|cancel subscription|clear|share)\b", name):
                continue
            identity = control_key(el)
            ordinal = occurrences[identity] = occurrences.get(identity, 0) + 1
            key = ("nav" if is_nav(el) else self.screen, identity, ordinal)
            if key in self._visited or (el.href and el.href in self.destinations):
                continue
            match = len(words(name) & intent)
            if is_nav(el):
                priority = 100 + match if match else 20
            elif is_field(el):
                priority = 70 + match
            elif re.search(r"\b(save|continue|submit|add|apply|next)\b", name):
                priority = 60 + match
            elif match:
                priority = 50 + match
            elif el.primary or (el.role == "button" and el.label.lower() in ("off", "on")):
                priority = 35
            elif re.search(r"\b(details|about|profile|settings)\b", name):
                priority = 30
            elif el.role in ("select", "switch") or el.input_type in ("checkbox","radio"):
                continue  # exercised by the state probes
            else:
                priority = 10
            options.append((priority, key, el))
        if not options:
            return Decision(action=DONE, reason="no eligible unvisited controls here")
        _, key, el = max(options, key=lambda x: x[0])
        self._visited.add(key)
        if is_field(el):
            value = field_value(el)
            if not el.source:  # unlabeled vision controls have no field type
                _, value = adversarial_value(self._field_n)
                self._field_n += 1
            return Decision(action="type", target_id=el.id, text=value,
                            reason=f"fill {el.label!r}", expectation="input is retained")
        return Decision(action="click", target_id=el.id, reason=f"open {el.label!r}")

    def judge_missing_element(self, candidate, rendered: list[str], screenshot: bytes) -> dict:
        # no model to reason about conditional rendering → don't surface (avoid noise).
        return {"is_bug": False, "severity": "low", "reason": "heuristic mode — no brain to judge"}

    def verify_finding(self, finding: dict, screenshot: bytes) -> dict:
        # no brain to refute → keep the finding as-is (don't silently drop evidence).
        return {"confirmed": None, "reason": "heuristic mode — not verified"}

    def plan(self, som: bytes, elements, goal: str) -> list[dict]:
        # no brain → one part per nav-ish element (links/tabs), else the whole app.
        parts = [{"name": (e.label or "").strip()[:40], "goal": f"test {e.label!r}"}
                 for e in elements
                 if getattr(e, "interactivity", False) and is_nav(e)
                 and (e.label or "").strip()]
        return parts[:6] or [{"name": "app", "goal": goal}]


def _is_degenerate(d: Decision) -> bool:
    """A primary decision that can't actually do anything → fall back to heuristic.

    Catches the dominant weak-VLM failures beyond a literal `wait`: a `type` with no
    text, a click/double-click with no target (a hallucinated id is dropped to None by
    `parse_decision`), or a `key` with no key. These otherwise pass straight through as
    no-ops and waste a step (the empty-type LLaVA emitted on the Electron run)."""
    if d.is_done:
        return False
    if d.action == "wait":
        return True
    if d.action == "type" and not (d.text or "").strip():
        return True
    if d.action in ("click", "double_click") and d.target_id is None:
        return True
    if d.action == "key" and not (d.key or "").strip():
        return True
    return False


class FallbackDriver:
    """Try the primary (VLM) driver; if it returns a no-op `wait` or a degenerate
    action (empty type, targetless click), fall back to deterministic heuristic
    exploration so the loop keeps making real progress."""

    def __init__(self, primary, fallback):
        self.primary = primary
        self.fallback = fallback

    def decide(self, som, elements, goal, history, logs) -> Decision:
        try:
            decision = self.primary.decide(som, elements, goal, history, logs)
        except Exception:
            # a raised error (rate-limit, token-limit, API failure) must ALSO fall back
            # to deterministic exploration — otherwise every erroring step is a wasted
            # no-op and the run does zero work.
            return self.fallback.decide(som, elements, goal, history, logs)
        if _is_degenerate(decision):
            return self.fallback.decide(som, elements, goal, history, logs)
        return decision

    def judge_missing_element(self, candidate, rendered: list[str], screenshot: bytes) -> dict:
        # judgment needs the brain — delegate to the primary (VLM/Claude) driver.
        return self.primary.judge_missing_element(candidate, rendered, screenshot)

    def verify_finding(self, finding: dict, screenshot: bytes) -> dict:
        return self.primary.verify_finding(finding, screenshot)

    def plan(self, som: bytes, elements, goal: str) -> list[dict]:
        return self.primary.plan(som, elements, goal)


# Prompt caching only kicks in above a per-model minimum prefix length; below it the
# breakpoint is silently a no-op (you pay the write premium and never read a hit), so
# we only mark a prefix that actually clears the bar. Models absent from the table get
# the conservative default rather than an optimistic guess.
_CACHE_MIN_TOKENS: dict[str, int] = {
    "claude-opus-5": 512,
    "claude-sonnet-5": 1024,
    "claude-sonnet-4-6": 1024,
    "claude-haiku-4-5": 4096,
}
_DEFAULT_CACHE_MIN_TOKENS = 1024


def _is_cacheable(text: str, model: str) -> bool:
    """Whether `text` is long enough that a cache breakpoint on it can ever hit.

    Deliberately arithmetic rather than a token-count API call: this runs on every
    step of every run, and a ~4-chars-per-token estimate is accurate enough to decide
    between "mark it" and "don't bother". Pure.
    """
    return len(text) // 4 >= _CACHE_MIN_TOKENS.get(model, _DEFAULT_CACHE_MIN_TOKENS)


class AnthropicDriver:
    """SoM-grounded Claude driver — the high-quality brain.

    Shares the prompt builders and the parsers with the Replicate driver, but takes a
    different route to them: where the Replicate path scrapes JSON out of free text,
    this one pins the reply with a per-call-site JSON schema (structured outputs), so a
    decision cannot come back malformed and quietly demote the run to heuristic
    exploration. Needs ANTHROPIC_API_KEY; `anthropic` is lazy-imported so the package +
    pure tests run without the SDK.
    """

    def __init__(self, config: Config, model: str | None = None):
        self.config = config
        # frontier-by-default, configurable via INSPECTOR_DRIVER_MODEL (see Config)
        self.model = model or config.driver_model

    def decide(
        self, som: bytes, elements: list[Element], goal: str,
        history: list[dict], logs: list[str],
    ) -> Decision:
        text = self._run_model(
            som,
            build_decision_state(goal, elements, history, logs),
            _DECISION_SCHEMA,
            prefix=build_decision_prefix(),
        )
        return parse_decision(text, elements)

    def judge_missing_element(self, candidate, rendered: list[str], screenshot: bytes) -> dict:
        return parse_verdict(self._run_model(
            screenshot, build_missing_judge_prompt(candidate, rendered), _VERDICT_SCHEMA))

    def verify_finding(self, finding: dict, screenshot: bytes) -> dict:
        return parse_refute_verdict(self._run_model(
            screenshot, build_refute_prompt(finding), _REFUTE_SCHEMA))

    def plan(self, som: bytes, elements, goal: str) -> list[dict]:
        return parse_plan(self._run_model(
            som, build_plan_prompt(elements, goal), _PLAN_SCHEMA))

    def _run_model(
        self,
        image_bytes: bytes,
        prompt: str,
        schema: dict,
        prefix: str | None = None,
    ) -> str:
        """One Messages call: optional cacheable prefix, the screenshot, then state.

        Block order is load-bearing. Caching is a prefix match, so the invariant
        instruction text has to precede both the Set-of-Mark image and the per-turn
        state — put the image first and every turn invalidates the cache.

        `output_config` carries the schema (guaranteeing parseable JSON) and a moderate
        effort level: thinking is on by default on this generation and `max_tokens` caps
        thinking PLUS response text together, so unbounded deliberation over a one-step
        UI decision could starve the answer it's meant to produce. `temperature`/`top_p`
        are not sent — the current models reject them.
        """
        import base64

        import anthropic  # lazy

        client = anthropic.Anthropic(api_key=self.config.anthropic_api_key)
        b64 = base64.standard_b64encode(image_bytes).decode()

        content: list[dict] = []
        if prefix:
            block: dict = {"type": "text", "text": prefix}
            if _is_cacheable(prefix, self.model):
                block["cache_control"] = {"type": "ephemeral"}
            content.append(block)
        content.append({"type": "image", "source": {
            "type": "base64", "media_type": "image/png", "data": b64}})
        content.append({"type": "text", "text": prompt})

        resp = client.messages.create(
            model=self.model,
            max_tokens=2048,
            output_config={
                "format": {"type": "json_schema", "schema": schema},
                "effort": "medium",
            },
            messages=[{"role": "user", "content": content}],
        )
        # thinking blocks may lead the response — take the first text block, which
        # structured outputs guarantees is the schema-valid JSON.
        return next((b.text for b in resp.content if b.type == "text"), "{}")


def get_driver(config: Config):
    backend = config.driver_backend
    if backend == "auto":  # prefer the Claude brain when a key is present
        backend = "anthropic" if config.anthropic_api_key else "heuristic"
    if backend == "anthropic":
        # Claude brain when it decides; heuristic exploration when it stalls.
        return FallbackDriver(AnthropicDriver(config), HeuristicDriver())
    if backend == "replicate":
        # VLM-guided when the model decides; heuristic exploration when it stalls.
        return FallbackDriver(ReplicateDriver(config), HeuristicDriver())
    if backend == "heuristic":
        return HeuristicDriver()
    raise NotImplementedError(f"driver backend {backend!r} not implemented")
