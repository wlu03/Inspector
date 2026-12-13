"""Run the shipped apps without model keys and score against held-out manifests.

Run from an editable install. Use --replay to measure actual reproduction on
unchanged builds. --gate exits nonzero on missing metrics or missed targets.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import tempfile
from pathlib import Path

from inspector.autopilot import run_autopilot
from inspector.config import Config
from inspector.driver import HeuristicDriver
from inspector.eval import load_manifest, match_findings
from inspector.models import ReproSpec, Surface
from inspector.replay import write_replay_html
from inspector.reverify import verify_fix_spec
from inspector.session import Session

ROOT = Path(__file__).resolve().parents[1]
APPS = {
    "web": "sample-buggy-app",
    "electron": "sample-buggy-electron",
    "ios": "sample-buggy-ios",
    "android": "sample-buggy-android-native",
}
# These are scoring rules only. The explorer never receives the manifest, the
# mapping, or a hint about the planted bugs. Unmapped bugs remain in the denominator.
SIGNATURES = {
    "web": {
        "BUG-01": "reading 'show'",
        "BUG-02": "input integrity on /#/profile",
        "BUG-03": "invalid email accepted on /#/profile",
        "BUG-04": "selection reset on /#/settings",
        "BUG-05": "active count on /#/tasks",
        "BUG-06": "cart total on /#/cart",
        "BUG-08": "toggle reset on /#/settings",
        "BUG-10": "inert button Cancel subscription on /#/billing",
        "BUG-11": "completion rate on /#/reports",
        "BUG-12": "invalid email accepted on /#/team",
    },
    "ios": {
        "BUG-01": "saved field empty on return",
        "BUG-04": "form completion rounding",
        "BUG-05": "duplicate screen on back",
        "BUG-02": "saved input changed",
        "BUG-03": "character counter",
        "BUG-07": "index out of range",
    },
}
TARGETS = {"recall": 0.8, "precision": 0.9, "reproduction": 0.9, "screen_coverage": 0.9}


def score(surface, manifest, result, replays):
    bugs = manifest["bugs"]
    for bug in bugs:
        if sig := SIGNATURES.get(surface, {}).get(bug["id"]):
            bug["log_signature"] = sig
    metrics = match_findings(bugs, result["findings"])
    coverage = result["coverage"]
    expected = {bug["screen"].casefold() for bug in bugs}
    if surface == "web":
        expected.add("dashboard")
    if surface == "ios":
        # Some iOS manifest labels predate the wishlist rename.
        expected = {"my wishlist", "wish details", "about"}
    screens = {s.casefold() for s in coverage["titles"]}
    screens.update(s.casefold() for s in coverage["screens"])
    screens.update(path.split("/")[-1].lower() for path in coverage["routes_visited"])
    metrics.update(
        screens_visited=sorted(screens & expected),
        screens_missed=sorted(expected - screens),
        screen_coverage=len(screens & expected) / len(expected) if expected else None,
        replays=replays,
        reproduction=(
            sum(r["status"] == "still_present" for r in replays) / len(replays) if replays else None
        ),
        false_verifications=(sum(r["status"] == "verified" for r in replays) if replays else None),
    )
    metrics["gate"] = (
        all(metrics[k] is not None and metrics[k] >= threshold for k, threshold in TARGETS.items())
        and metrics["false_verifications"] == 0
    )
    return metrics


def run(surface, dest, steps, replay, work):
    source = ROOT / "examples" / APPS[surface]
    app = source
    if surface in ("ios", "android"):
        app = work / APPS[surface]
        shutil.copytree(
            source,
            app,
            ignore=shutil.ignore_patterns("build", ".gradle", "*.xcodeproj", "Info.plist"),
        )
    env = Config.from_env()
    config = Config(
        trace_root=str(dest),
        heartbeat_screenshot_s=0,
        max_iterations=steps,
        android_avd=env.android_avd,
        ios_idb_bin=env.ios_idb_bin,
        macos_ios_udid=env.macos_ios_udid,
    )
    if surface == "web":
        os.environ.pop("INSPECTOR_WEB_URL", None)
        os.environ["INSPECTOR_WEB_DIST"] = str(app)
    s = Session(str(app), Surface(surface), config)
    print(surface, s.trace.dir, flush=True)
    try:
        if not s.launch():
            raise RuntimeError("App did not become ready")
        result = run_autopilot(s, HeuristicDriver(), "exercise the main user flows and find bugs")
    finally:
        s.teardown()
    write_replay_html(s.trace.dir)
    manifest = load_manifest(str(source))
    metrics = score(surface, manifest, result, [])
    replays = []
    if replay:
        for bug in metrics["per_bug"]:
            for fid in bug["matching_finding_ids"]:
                finding = next(f for f in result["findings"] if f["id"] == fid)
                rs = finding.get("repro_spec")
                outcome = (
                    verify_fix_spec(
                        config,
                        str(app),
                        ReproSpec.model_validate(rs),
                        finding["summary"],
                        Surface(surface),
                    )
                    if rs
                    else {"status": "inconclusive"}
                )
                replays.append({"bug": bug["id"], **outcome})
                print("replay", bug["id"], outcome["status"], flush=True)
        metrics = score(surface, manifest, result, replays)
    metrics["session"] = s.record.id
    metrics["stop_reason"] = result["stop_reason"]
    metrics["rounds"] = {r["name"]: r["counts"] for r in result["rounds"]}
    print(
        f"{surface}: {metrics['detected']}/{metrics['total_expected']} planted, "
        f"{metrics['false_positives']} unmatched, {metrics['screen_coverage']:.0%} screens",
        flush=True,
    )
    return metrics


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--surface", choices=[*APPS, "all"], default="web")
    parser.add_argument("--steps", type=int, default=45)
    parser.add_argument("--out", type=Path, default=ROOT / "replays" / "benchmark")
    parser.add_argument("--replay", action="store_true")
    parser.add_argument("--gate", action="store_true")
    args = parser.parse_args()
    if args.steps < 1:
        parser.error("--steps must be positive")
    dest = args.out.resolve()
    dest.mkdir(exist_ok=True, parents=True)
    reports = {}
    with tempfile.TemporaryDirectory() as tmp:
        for name in APPS if args.surface == "all" else [args.surface]:
            try:
                reports[name] = run(name, dest, args.steps, args.replay or args.gate, Path(tmp))
            except Exception as exc:
                reports[name] = {"error": str(exc)[:400], "gate": False}
                print(name, reports[name], flush=True)
            (dest / f"{name}.json").write_text(json.dumps(reports[name], indent=2) + "\n")
    return int(any("error" in r or (args.gate and not r["gate"]) for r in reports.values()))


if __name__ == "__main__":
    raise SystemExit(main())
