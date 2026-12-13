"""Scroll the local SwiftUI sample and open About using a numbered idb target."""

from pathlib import Path

from inspector.config import Config
from inspector.models import ActionType, Surface
from inspector.session import Session

APP = Path(__file__).resolve().parents[1] / "examples" / "sample-buggy-ios"


def main() -> None:
    env = Config.from_env()
    config = Config(ios_idb_bin=env.ios_idb_bin, macos_ios_udid=env.macos_ios_udid,
                    heartbeat_screenshot_s=0)
    session = Session(str(APP), Surface.IOS, config)
    print(f"Building {APP.name} for the local simulator. Trace in {session.trace.dir}")
    ready = session.launch()
    try:
        if not ready or session.adapter.bundle_id != "com.inspector.SampleBuggyApp":
            raise SystemExit("Could not launch the iOS sample. Check Xcode and xcodegen.")
        for _ in range(4):
            _, controls, _ = session.observe()
            about = next((e for e in controls if e.label == "About" and e.interactivity), None)
            if about:
                break
            session.act(ActionType.SCROLL, direction="down")
        else:
            raise SystemExit("Could not find About in the accessibility tree. Check idb.")
        print(f"Tapping About (#{about.id})")
        session.act(ActionType.CLICK, target_id=about.id)
        if not any(e.label == "Clear wishlist" for e in session.last_elements):
            raise SystemExit("The About screen did not appear.")
        print("Verified the About screen.")
    finally:
        session.teardown()


if __name__ == "__main__":
    main()
