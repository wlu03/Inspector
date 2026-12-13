from inspector.detection import extract_location, finding_signature, scan_logs
from inspector.models import Severity

# the exact lines Inspector captured live from the buggy Save click
LINES = [
    "[console.error] query not invalidated after save",
    "[exception] TypeError: Cannot read properties of undefined (reading 'show')",
    "    at HTMLButtonElement.<anonymous> (http://localhost:5173/main.js:8:10)",
]


def test_extract_location():
    assert extract_location("at foo (http://localhost:5173/main.js:8:10)") == "main.js:8"
    assert extract_location("at App.onClick(MainActivity.java:42)") == "MainActivity.java:42"
    assert extract_location("[exception] TypeError: nope") is None


def test_scan_pulls_location_and_skips_frames():
    findings = scan_logs(LINES, "ses", "trc")
    # the bare 'at ...' stack frame is not its own finding
    assert all(not f.summary.strip().lower().startswith("at ") for f in findings)
    # the source location is attached (looked ahead from the stack frame)
    assert "main.js:8" in {f.suspected_area for f in findings}
    # the TypeError is flagged HIGH
    assert Severity.HIGH in {f.severity for f in findings}


def test_dedup_signature_stable():
    a = scan_logs(LINES)
    b = scan_logs(LINES)
    assert finding_signature(a[0]) == finding_signature(b[0])


def test_logcat_runtime_crash_is_one_finding_with_stack():
    lines = [
        "222 222 D AndroidRuntime: Calling main entry com.android.commands.uiautomator.Launcher",
        "222 222 D AndroidRuntime: Shutting down VM",
        "123 123 E AndroidRuntime: FATAL EXCEPTION: main",
        "123 123 E AndroidRuntime: Process: com.example, PID: 123",
        "123 123 E AndroidRuntime: java.lang.NullPointerException: null object reference",
        "123 123 E AndroidRuntime:   at com.example.MainActivity.onCreate(MainActivity.java:29)",
        "123 123 E AndroidRuntime:   at android.view.View.performClick(View.java:7659)",
    ]
    crash, other = scan_logs([*lines, "[console.error] another failure"])
    assert crash.severity == Severity.CRITICAL
    assert crash.suspected_area == "MainActivity.java:29"
    assert crash.logs == lines[2:]
    assert other.severity == Severity.MEDIUM
