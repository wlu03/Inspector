"""Replay a reproduction and require evidence before signing off a fix."""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass

from .autopilot import collect_findings
from .models import ActionType


def load_actions(session_dir: str, *, strict=False) -> list[dict]:
    """Recorded actions from a prior session's actions.jsonl (the re-run script)."""
    path = os.path.join(session_dir, "actions.jsonl")
    out: list[dict] = []
    if os.path.exists(path):
        with open(path) as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        item = json.loads(line)
                        out.append(item if isinstance(item, dict) else {"type": "invalid"})
                    except ValueError:
                        if strict:
                            out.append({"type": "invalid"})
    return out


def replay_actions(session, actions: list[dict], *, strict=False) -> int:
    """Re-drive recorded actions by coordinate against a fresh session. Returns the
    number of actions replayed (skips ones with no usable coordinate).

    Everything the recorder wrote about an action is handed back: a drag's destination,
    a scroll's aim, a navigate's url. Replaying only the origin coordinate turned a drag
    into a click and every scroll into a downward one, so the re-run script drifted from
    the run it was supposed to be a copy of.
    """
    n = 0
    for a in actions:
        try:
            t = ActionType(a.get("type"))
        except ValueError:
            if strict:
                break
            continue
        coords = a.get("coords")
        if t in (ActionType.CLICK, ActionType.DOUBLE_CLICK, ActionType.DRAG) and not coords:
            if strict:
                break
            continue  # can't replay a click with no recorded coordinate
        try:
            session.act(
                t, coords=coords, text=a.get("text"), key=a.get("key"),
                to_coords=a.get("to_coords"), direction=a.get("direction") or "down",
                amount=a.get("amount") or 3, url=a.get("url") or "",
            )
            n += 1
        except Exception:
            if strict:
                break
            continue
    return n


def _norm_summary(s: str) -> str:
    # The unified iOS log prefixes every crash with a fresh PID and hex thread ID.
    s = re.sub(r"^\d{4}-\d\d-\d\d\s+[\d:.]+\s+\w+\s+[^[]+\[\d+:[\da-fA-F]+\]\s*", "", s or "")
    return re.sub(r"\d+", "#", s).strip()[:120]


def signature_present(findings: list[dict], target_summary: str) -> bool:
    """Did a finding matching the target (digit-normalized summary) resurface?"""
    target = _norm_summary(target_summary)
    return any(_norm_summary(f.get("summary", "")) == target for f in findings)


def verify_fix(config, repo_path: str, prior_session_dir: str, target_summary: str,
               surface=None, dev_command=None) -> dict:
    """Legacy traces can confirm a recurrence but carry no behavioral assertion."""
    actions = load_actions(prior_session_dir, strict=True)
    if not actions or any(a.get("result") == "error" or not isinstance(a.get("type"), str)
                          or a["type"] not in {t.value for t in ActionType} for a in actions):
        return {"status": "inconclusive", "actions_replayed": 0,
                "detail": "Missing, failed or malformed reproduction steps"}
    from .session import SessionManager
    mgr = SessionManager(config)
    session = mgr.create(repo_path, surface, goal=f"re-verify: {target_summary[:60]}")
    sid = session.record.id
    try:
        if not (session.launch(dev_command) if dev_command else session.launch()):
            return {"status": "not_run", "detail": "app did not become ready", "session_id": sid}
        replayed = replay_actions(session, actions, strict=True)
        new = collect_findings(session)
        present = signature_present(new, target_summary)
        return {
            "status": "still_present" if present and replayed == len(actions) else "inconclusive",
            "actions_total": len(actions), "detail": "Legacy replay has no behavioral oracle",
            "reproduced": present,
            "actions_replayed": replayed,
            "new_findings": len(new),
            "session_id": sid,
        }
    except Exception as exc:
        return {"status": "not_run", "detail": str(exc)[:200], "session_id": sid}
    finally:
        mgr.stop(sid)


_POINT = re.compile(r"^\((\d+),\s*(\d+)\)$")


def _find_by_label(elements, locator: str):
    """Re-find an element by its semantic label (unique exact match). None if absent."""
    if not locator:
        return None
    t = locator.strip().lower()
    exact = [e for e in elements if (e.label or "").strip().lower() == t]
    return exact[0] if len(exact) == 1 else None


def _endpoint(session, locator: str) -> tuple[int | None, list[int] | None]:
    """One endpoint of a pointer step as `(element id, coordinates)`; both None if it is
    gone from this build.

    A locator the log could only record as a raw point (`(640, 480)` — a gesture that was
    driven by coordinates, so there was never a label) replays as that point. Everything
    else is re-found by label on the live screen, because the build under test has its own
    layout and a remembered coordinate would land on whatever moved into that spot.
    """
    m = _POINT.match((locator or "").strip())
    if m:
        return None, [int(m.group(1)), int(m.group(2))]
    el = _find_by_label(session.last_elements, locator)
    return (el.id, None) if el is not None else (None, None)


@dataclass(frozen=True)
class ReplayOutcome:
    """What a replay achieved: how far through the steps it got, and whether it ever
    got to the screen the steps belong to.

    `unreachable` is the case that used to be invisible. A finding recorded two routes
    deep came back as "diverged at step 1", which reads as evidence about the app — the
    button is missing! — when the truth was that we never left the landing page. Those
    two have to be told apart before anything is judged, because only one of them says
    anything at all about the bug.
    """

    completed: int
    total: int
    unreachable: str = ""

    @property
    def reached(self) -> bool:
        """Whether the scenario's starting screen was actually reached."""
        return not self.unreachable

    @property
    def complete(self) -> bool:
        """Whether every step ran — the only state in which a verdict is worth reading."""
        return self.reached and self.completed >= self.total


def _preconditions(spec) -> dict[str, str]:
    """A spec's `k=v` preconditions as a mapping.

    `build_repro_spec` writes them as flat strings ("surface=web", "route=http://..."),
    and free-text ones are dropped here rather than guessed at: a precondition nothing
    can check must not silently become a precondition that was met.
    """
    out: dict[str, str] = {}
    for item in getattr(spec, "preconditions", None) or []:
        key, sep, value = str(item).partition("=")
        if sep and key.strip():
            out.setdefault(key.strip().lower(), value.strip())
    return out


def _current_url(session) -> str:
    """Where the fresh session actually is, as the browser sees it; '' when unreadable."""
    cdp = getattr(getattr(session, "adapter", None), "cdp", None)
    if cdp is None:
        return ""
    try:
        v = cdp.evaluate("window.location.href")
    except Exception:
        return ""
    return v.strip('"') if isinstance(v, str) else (v or "")


def _norm_url(url: str) -> str:
    return (url or "").strip().rstrip("#").rstrip("/")


def _base(url: str) -> str:
    """A URL without its query strings — path plus hash-route, which is what identifies
    a screen. The fragment keeps its own path because on an SPA the fragment IS the route."""
    head, _, frag = (url or "").strip().partition("#")
    head = head.split("?", 1)[0].rstrip("/")
    frag = frag.split("?", 1)[0].rstrip("/")
    return f"{head}#{frag}" if frag else head


def _route_step(current: str, route: str) -> str:
    """What to navigate to from where we are; '' means we are already there.

    A route that differs from the current document only by its fragment is turned into a
    bare '#...' move. That is what the app's own router listens for, it costs no page
    load — and it is the only navigation a packaged Electron shell survives, because
    there the document IS the app and replacing it kills the router that would route.
    """
    if _norm_url(current) == _norm_url(route):
        return ""
    if current and current.split("#", 1)[0] == route.split("#", 1)[0]:
        return "#" + (route.split("#", 1)[1] if "#" in route else "")
    return route


def _arrived(current: str, route: str) -> bool:
    """Whether the app really is on `route` after being sent there.

    Deliberately lenient: a query string the app appended, a trailing slash, a relative
    route recorded by hand all count as arrival. What it catches is the one case worth
    catching — being sent somewhere else entirely, which in practice means a guarded
    route bouncing an unauthenticated replay to the login screen. Replaying the steps
    there would judge a screen the finding was never about.
    """
    if not current:
        return False
    here, there = _base(current), _base(route)
    if here == there or _norm_url(current) == _norm_url(route):
        return True
    return "://" not in route and here.endswith(there)


def reach_route(session, spec) -> str:
    """Put a freshly-launched session on the screen the finding was recorded on.

    Returns '' once we are there, else the reason we are not. ReproSpec has captured
    `route` since it was written and nothing ever used it, so any finding that wasn't on
    the landing page began replaying from the wrong screen: step 1 diverged, and
    re-verification reported `not_run` — an honest answer to a question nobody asked.
    Navigating first is what makes the rest of the replay mean anything.

    A surface that cannot navigate (a phone, an Electron file:// shell being sent to a
    different document) reports that it could not be reached instead of replaying where
    it happens to be, because a confident verdict from the wrong screen is worse than no
    verdict at all — it closes a bug that is still there.
    """

    pre = _preconditions(spec)
    want_surface = (getattr(spec, "surface", "") or "").strip() or pre.get("surface", "")
    here_surface = getattr(getattr(getattr(session, "record", None), "surface", None),
                           "value", "") or ""
    if want_surface and here_surface and want_surface != here_surface:
        return f"recorded on surface {want_surface!r}, replaying on {here_surface!r}"

    route = (getattr(spec, "route", "") or "").strip() or pre.get("route", "")
    if not route:
        return ""  # nothing was captured — replay from wherever the app boots, as before
    current = _current_url(session)
    # Inspector serves static sites on an ephemeral loopback port each launch.
    from urllib.parse import urlsplit
    old, live = urlsplit(route), urlsplit(current)
    if old.hostname in ("localhost", "127.0.0.1", "::1") and live.hostname == old.hostname:
        route = old._replace(netloc=live.netloc).geturl()
    target = _route_step(current, route)
    if not target:
        return ""  # the app already boots on that screen
    try:
        session.act(ActionType.NAVIGATE, url=target)
    except Exception as exc:  # noqa: BLE001 - reported to the caller, never raised
        return f"{route} could not be opened on this surface ({str(exc)[:160]})"
    if not _arrived(_current_url(session), route):
        return f"navigating to {route} landed on {_current_url(session)} instead"
    return ""


def replay_spec(session, spec) -> ReplayOutcome:
    """Replay a ReproSpec on the current build: go to its route, then re-drive its steps
    by SEMANTIC locator (re-finding each element by label from the live observation)
    rather than by raw coordinates.

    Stops early when a step's element can't be found — the scenario diverged, and the
    outcome says how far it got so the caller can report that instead of a verdict.

    Every action type the recorder can write has a branch here. One that fell off the end
    of the chain would be counted as replayed without being performed, and the oracle
    would then be judged on a screen the scenario never reached — the exact shape of a
    bug being closed while it is still there.
    """

    steps = list(getattr(spec, "steps", []) or [])
    unreachable = reach_route(session, spec)
    if unreachable:
        return ReplayOutcome(0, len(steps), unreachable)
    pointer = (ActionType.CLICK, ActionType.DOUBLE_CLICK, ActionType.RIGHT_CLICK,
               ActionType.HOVER)
    valid = {t.value for t in ActionType}
    done = 0
    for step in steps:
        if step.action not in valid or not step.has_parameters():
            break
        at = ActionType(step.action)
        try:
            if at in pointer or (at in (ActionType.TYPE, ActionType.KEY) and (step.locator or step.selector)):
                session.observe()
                tid, pt = _endpoint(session, step.locator)
                if step.selector:
                    matches = [e for e in session.last_elements
                               if e.selector == step.selector and e.interactivity]
                    if len(matches) != 1:
                        break
                    tid, pt = matches[0].id, None
                if tid is None and pt is None:
                    break  # scenario diverged -> not fully reached
                session.act(at, target_id=tid, coords=pt, text=step.text, key=step.key)
            elif at == ActionType.DRAG:
                session.observe()
                tid, pt = _endpoint(session, step.locator)
                to_id, to_pt = _endpoint(session, step.to_locator)
                if (tid is None and pt is None) or (to_id is None and to_pt is None):
                    break  # either end of the gesture is gone -> the drag is not this drag
                session.act(at, target_id=tid, coords=pt, to_id=to_id, to_coords=to_pt)
            elif at == ActionType.SCROLL:
                session.act(at, direction=step.direction or "down", amount=step.amount)
            elif at == ActionType.TYPE:
                session.act(at, text=step.text)
            elif at == ActionType.KEY:
                session.act(at, key=step.key)
            elif at == ActionType.NAVIGATE:
                if not step.url:
                    break  # a navigate with nowhere to go can't be replayed
                session.act(at, url=step.url)
            elif at in (ActionType.BACK, ActionType.FORWARD, ActionType.RELOAD, ActionType.WAIT):
                session.act(at)
            done += 1
        except Exception:
            break
    return ReplayOutcome(done, len(steps))


def _judge(session, oracle, target_summary: str) -> dict:
    from .assertions import evaluate_assertions, summarize
    checks = {}
    if oracle:
        labels = {a.on for a in oracle if a.on}
        prior = getattr(session, "last_network", None)
        if all(a.kind.value == "validation" for a in oracle):
            from .probes import snapshot
            context = {"notice": snapshot(session).get("notices")}
        else:
            context = session.observation_context(labels)
        if any(a.kind.value == "activation" for a in oracle):
            cdp = getattr(session.adapter, "cdp", None)
            if cdp and hasattr(cdp, "inert_buttons"):
                context["inert"] = cdp.inert_buttons()
        if isinstance(context.get("network"), list) and prior:
            context["network"] = prior + context["network"]
        if any(a.kind.value in ("text", "role", "count") and
               (not a.target.strip() or not (context.get("texts") or context.get("elements")))
               for a in oracle):
            return dict(checks, status="inconclusive", detail="No usable UI evidence")
        results = evaluate_assertions(oracle, **context)
        checks = {"oracle": True, "assertions": [r.model_dump(mode="json") for r in results]}
        overall = summarize(results)["overall"]
        if overall == "fail":
            return dict(checks, status="still_present")
        if overall != "pass" or not results:
            return dict(checks, status="inconclusive", detail="Required evidence unavailable")
    new = collect_findings(session)
    if signature_present(new, target_summary):
        return dict(checks, status="still_present", reproduced=True)
    if not oracle:
        return {"status": "inconclusive", "reproduced": False,
                "detail": "No behavioral assertions were recorded"}
    return dict(checks, status="verified")


def verify_fix_spec(config, repo_path: str, spec, target_summary: str, surface=None,
                    dev_command=None) -> dict:
    """Only a complete reproduction and a passing oracle can verify a fix."""
    from .session import SessionManager

    if not spec.steps:
        return {"status": "inconclusive", "steps_replayed": 0, "steps_total": 0,
                "detail": "No reproduction steps were recorded"}
    mgr = SessionManager(config)
    session = mgr.create(repo_path, surface, goal=f"re-verify: {target_summary[:60]}")
    result = {"session_id": session.record.id, "route": spec.route, "steps_replayed": 0,
              "steps_total": len(spec.steps)}
    try:
        if not (session.launch(dev_command) if dev_command else session.launch()):
            return dict(result, status="not_run", detail="App did not become ready")
        outcome = replay_spec(session, spec)
        result["steps_replayed"] = outcome.completed
        if not outcome.reached:
            return dict(result, status="not_run",
                        detail=f"could not reach the scenario: {outcome.unreachable}")
        if not outcome.complete:
            return dict(result, status="inconclusive",
                        detail=f"Replay diverged at step {outcome.completed + 1}")
        return {**result, **_judge(session, spec.oracle, target_summary)}
    except Exception as exc:
        return dict(result, status="inconclusive" if result["steps_replayed"] else "not_run",
                    detail=str(exc)[:200])
    finally:
        mgr.stop(session.record.id)
