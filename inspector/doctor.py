from __future__ import annotations

import shutil
from urllib.parse import urlparse

from .config import Config
from .perception.detector import SUPPORTED_BACKENDS
from .perception.vision import PROVIDERS, configuration_error
from .planes.android import _sdk_bin


def _check(label: str, ok: bool, detail: str = "") -> bool:
    mark = "OK" if ok else "XX"
    print(f"  [{mark}] {label}" + (f" — {detail}" if detail else ""))
    return ok


def _info(label: str, ok: bool, detail: str = "") -> None:
    """Report an optional/informational check — never fails the run."""
    mark = "OK" if ok else "--"
    print(f"  [{mark}] {label}" + (f" — {detail}" if detail else ""))


def main() -> int:
    """Check the core install and the dependencies of the selected vision fallback."""
    print("Inspector doctor\n")
    cfg = Config.from_env()
    required_ok = True

    print("Detection and credentials:")
    needs_replicate = cfg.detector_backend == "replicate" or cfg.driver_backend == "replicate"
    if cfg.detector_backend == "local":
        _info("Local DOM/accessibility detection (no key needed)", True)
    elif cfg.detector_backend == "http":
        try:
            url = urlparse(cfg.omniparser_endpoint or "")
            valid = url.scheme in ("http", "https") and bool(url.hostname)
        except ValueError:
            valid = False
        required_ok &= _check("INSPECTOR_OMNIPARSER_URL is an HTTP(S) base URL", valid)
    elif cfg.detector_backend in PROVIDERS:
        problem = configuration_error(cfg)
        required_ok &= _check(f"{cfg.detector_backend} settings", not problem, problem)
    elif cfg.detector_backend not in SUPPORTED_BACKENDS:
        required_ok &= _check("INSPECTOR_DETECTOR", False, "choose " + ", ".join(SUPPORTED_BACKENDS))
    if needs_replicate:
        required_ok &= _check("REPLICATE_API_TOKEN set", bool((cfg.replicate_api_token or "").strip()))
    _info("E2B_API_KEY set (optional — only for the sandbox plane)", bool(cfg.e2b_api_key))
    _info("ANTHROPIC_API_KEY set (optional — autopilot brain)", bool(cfg.anthropic_api_key))
    print(f"\n  detector backend: {cfg.detector_backend}")
    print(f"  execution:        {cfg.execution}  (local = run on host; vm/e2b = sandbox)")
    print(f"  trace root:       {cfg.trace_root}")

    print("\nSDK imports (required):")
    required = ["fastmcp", "PIL", "httpx", "pydantic", "dotenv"]
    if needs_replicate:
        required.append("replicate")
    for mod in required:
        try:
            __import__(mod)
            _check(f"import {mod}", True)
        except Exception as exc:  # noqa: BLE001
            detail = (str(exc).splitlines() or ["missing"])[0]
            if mod == "replicate":
                detail = "install inspector-mcp[replicate]"
            required_ok &= _check(f"import {mod}", False, detail)
    print("\nSDK imports (optional — only for that capability):")
    for mod, why in (("e2b_desktop", "sandbox"), ("anthropic", "autopilot")):
        try:
            __import__(mod)
            _info(f"import {mod} ({why})", True)
        except Exception:  # noqa: BLE001
            _info(f"import {mod} ({why})", False, "not installed")

    print("\nSurface toolchains (optional — only needed for that surface):")
    from .adapters.local_web import chrome_bin
    _info("Chrome or Chromium (local web)", bool(shutil.which(chrome_bin())))
    _info("node (dev servers and local Electron)", bool(shutil.which("node")))
    _info("docker (Android Redroid)", bool(shutil.which("docker")))
    _info("tart or a remote Mac (macOS/iOS VM)", bool(shutil.which("tart") or cfg.macos_host))
    _info("adb + emulator (android)",
          bool(shutil.which(_sdk_bin("platform-tools", "adb")))
          and bool(shutil.which(_sdk_bin("emulator", "emulator"))))
    idb = shutil.which(cfg.ios_idb_bin or "idb")
    ios_ok = bool(shutil.which("xcrun")) and bool(idb) and bool(shutil.which("idb_companion"))
    _info("xcrun + idb + idb_companion (ios)", ios_ok,
          "" if ios_ok else f"INSPECTOR_IDB_BIN={cfg.ios_idb_bin}")

    print()
    if required_ok:
        print("All required checks passed. Start the server with: inspector-mcp serve")
    else:
        print("Some required checks failed — fix the above, then re-run: inspector-mcp doctor")
    return 0 if required_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
