"""Run the native Android sample locally and verify its planted Save crash."""

from pathlib import Path

from inspector.autopilot import collect_findings
from inspector.config import Config
from inspector.models import ActionType, Surface
from inspector.session import Session

APP = Path(__file__).resolve().parents[1] / "examples" / "sample-buggy-android-native"


def main() -> None:
    # Never pick up an installed app or a paid detector from the user's .env.
    config = Config(android_avd=Config.from_env().android_avd, heartbeat_screenshot_s=0)
    session = Session(str(APP), Surface.ANDROID, config)
    print(f"Building {APP.name} and starting a local AVD. Trace in {session.trace.dir}")
    ready = session.launch()
    try:
        if not ready:
            raise SystemExit("Android sample did not become ready.")
        _, controls, _ = session.observe()
        save = next((e for e in controls if e.label.casefold() == "save"), None)
        if save is None:
            raise SystemExit("UI Automator could not see Save. Check the first trace frame.")
        print(f"Tapping {save.label} (#{save.id})")
        session.act(ActionType.CLICK, target_id=save.id)
        if not session.record.findings:
            session.observe()  # allow for a delayed crash report
        for finding in collect_findings(session):
            if (finding["suspected_area"].startswith("MainActivity.java:")
                    and "NullPointerException" in "\n".join(finding["logs"])):
                print(f"Reproduced the Save crash at {finding['suspected_area']}")
                return
        raise SystemExit("Expected the sample's NullPointerException in logcat.")
    finally:
        session.teardown()


if __name__ == "__main__":
    main()
