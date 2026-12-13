"""Keyless command line runner for local builds and pull-request previews."""

from __future__ import annotations

import argparse
import json
import os
import re
from contextlib import contextmanager
from pathlib import Path

from .autopilot import run_autopilot
from .config import Config
from .driver import HeuristicDriver
from .models import Surface
from .replay import write_replay_html, write_replay_video
from .session import Session


def _escape(text: str) -> str:
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def annotation(finding: dict, workspace: Path, project: Path) -> str:
    """Only annotate a real file in this checkout. Keep app output on one line."""
    summary = _escape(finding["summary"][:300])
    match = re.fullmatch(r"(.+):([1-9]\d*)", finding.get("suspected_area") or "")
    if match:
        for base in (project, workspace):
            try:
                path = (base / match[1]).resolve()
                if path.is_file() and path.is_relative_to(workspace):
                    name = (
                        _escape(str(path.relative_to(workspace)))
                        .replace(",", "%2C")
                        .replace(":", "%3A")
                    )
                    return f"::warning file={name},line={match[2]},title=Inspector::{summary}"
            except (ValueError, OSError, RuntimeError):
                continue
    return f"::warning title=Inspector::{summary}"


@contextmanager
def preview_environment(dist: Path | None):
    """A CLI invocation with an explicit build takes precedence over any live URL."""
    if dist is None:
        yield
        return
    previous = {k: os.environ.get(k) for k in ("INSPECTOR_WEB_URL", "INSPECTOR_WEB_DIST")}
    os.environ.pop("INSPECTOR_WEB_URL", None)
    os.environ["INSPECTOR_WEB_DIST"] = str(dist)
    try:
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def main(argv=None):
    parser = argparse.ArgumentParser(prog="inspector-mcp run", description=__doc__)
    parser.add_argument("repo", nargs="?", type=Path, default=Path.cwd())
    parser.add_argument(
        "--dist", type=Path, help="Static directory relative to repo containing index.html"
    )
    parser.add_argument("--surface", choices=["web", "electron"], default="web")
    parser.add_argument("--goal", default="Exercise the main user flows and find bugs")
    parser.add_argument("--steps", type=int, default=45)
    parser.add_argument("--out", default="replays/review", type=Path)
    parser.add_argument("--video", action="store_true")
    parser.add_argument(
        "--annotations", action="store_true", help="Emit GitHub Actions annotations"
    )
    parser.add_argument("--fail-on-findings", action="store_true")
    args = parser.parse_args(argv)
    repo = args.repo.resolve()
    if not repo.is_dir() or args.steps < 1:
        parser.error("Provide an existing repository and a positive step count")
    dist = None
    if args.dist:
        dist = (repo / args.dist).resolve()
        if args.surface != "web" or not (dist / "index.html").is_file():
            parser.error("--dist requires a static web build with index.html")
    config = Config(
        trace_root=str(args.out.resolve()), max_iterations=args.steps, heartbeat_screenshot_s=0
    )
    session = Session(str(repo), Surface(args.surface), config, goal=args.goal)
    try:
        with preview_environment(dist):
            if not session.launch():
                parser.error("App did not become ready")
            result = run_autopilot(session, HeuristicDriver(), args.goal, args.steps)
    finally:
        session.teardown()
    folder = Path(session.trace.dir)
    (folder / "report.json").write_text(json.dumps(result, indent=2) + "\n")
    if args.video:
        write_replay_video(str(folder), seconds_per_frame=0.7)
    print(f"Replay at {write_replay_html(str(folder))}")
    if args.annotations:
        workspace = Path(os.environ.get("GITHUB_WORKSPACE", os.getcwd())).resolve()
        for finding in result["findings"]:
            print(
                annotation(finding, workspace, (repo / args.dist).resolve() if args.dist else repo)
            )
    count = len(result["findings"])
    print(f"{count} findings in {result['steps']} steps")
    if not result["steps"] and not count:
        print("No controls exercised. Inspect the trace before accepting this run.")
        return 2
    return int(bool(args.fail_on_findings and count))
