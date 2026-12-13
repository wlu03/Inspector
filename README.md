# Inspector

<!-- mcp-name: io.github.wlu03/inspector-mcp -->

![Python](https://img.shields.io/badge/python-3.12+-blue.svg)
![MCP](https://img.shields.io/badge/protocol-MCP-6f42c1.svg)
![Surfaces](https://img.shields.io/badge/surfaces-web%20%7C%20electron%20%7C%20android%20%7C%20ios-0aa.svg)
![Status](https://img.shields.io/badge/status-alpha-orange.svg)
[![CI](https://github.com/wlu03/Inspector/actions/workflows/ci.yml/badge.svg)](https://github.com/wlu03/Inspector/actions/workflows/ci.yml)
![License](https://img.shields.io/badge/license-MIT-green.svg)

**Inspector lets an MCP coding agent open your app, click numbered controls and verify a fix.** It works with web, Electron, Android and iOS apps. Local element detection needs no API key, external model or GPU.

## Quickstart

From a checkout with Python 3.12+ and [uv](https://docs.astral.sh/uv/), run

```bash
uvx --from . inspector-mcp doctor
uvx --from . inspector-mcp serve
```

The server speaks MCP over stdio. To launch it from your coding agent, add this entry to the client's MCP configuration, replacing the path with your checkout.

```json
{
  "mcpServers": {
    "inspector": {
      "command": "uvx",
      "args": ["--from", "/absolute/path/to/Inspector", "inspector-mcp", "serve"]
    }
  }
}
```

For an editable install, run `pip install -e ".[dev]"` and use [the installed-command configuration](.mcp.json.example). You can skip `.env`. **Local execution runs project commands with your user privileges.** Only launch trusted projects. For optional web or Electron isolation, install `.[e2b]`, set `INSPECTOR_EXECUTION=vm` and supply `E2B_API_KEY`.

## Try a real bug

With Chrome, Node.js and npm installed, ask your agent to try the bundled [web sample](examples/sample-buggy-app).

> Use Inspector to launch `/absolute/path/to/Inspector/examples/sample-buggy-app` on web. Observe the screen, click Settings by its numbered ID, enter a display name and click Save. Check the console and the visible result. Report the reproduction steps and source location, then stop the session.

![Inspector numbers Settings controls, traces the failed Save to main.js line 89, and verifies the repair on a temporary copy](docs/assets/settings-replay.gif)

[Full-size numbered controls](docs/assets/settings-marks.png) · The animation uses recorded screens from the sample and a temporary repaired copy. The sample in this repository still contains the bug.

In this run, the MCP client clicked Settings **#6**, typed into **#9** and clicked Save **#10**. The console stack pointed to [main.js:89](examples/sample-buggy-app/main.js#L89).

The [native Android sample](examples/sample-buggy-android-native) has a shorter reproduction. Launch it with `surface="android"`, click Save and call `get_findings`. The app crashes in [MainActivity.java:29](examples/sample-buggy-android-native/app/src/main/java/com/inspector/sample/MainActivity.java#L29). Inspector attaches the logcat stack to the finding.

## How Inspector sees controls

`observe` and `act` both return a Set-of-Mark screenshot. Inspector measures visible controls and draws numbered boxes locally. Pass an ID from the latest frame as `target_id` to `act`. IDs can change after a scroll, resize or navigation.

| Surface | Element source | Local requirements |
| --- | --- | --- |
| Web | Chromium DOM rectangles | Chrome or Chromium, plus the project's dev tools. Set `INSPECTOR_WEB_URL` to use a running server or `INSPECTOR_WEB_DIST` for static files. |
| Electron | Renderer DOM rectangles | Node.js and a runnable Electron project |
| Android | UI Automator bounds in screen pixels | Android SDK, adb, an AVD and the project's build tools. Set `ANDROID_HOME` for a custom SDK or `INSPECTOR_ANDROID_PACKAGE` to attach to an installed app. |
| iOS | idb accessibility frames in simulator points | macOS, Xcode, an iPhone simulator, idb and idb_companion. Set `INSPECTOR_IDB_BIN` if idb lives in a separate environment. |

### Optional vision fallback

Canvas, WebGL and custom-rendered screens sometimes expose no interactive controls. The default `INSPECTOR_DETECTOR=local` still returns the screenshot and accepts `coords`. To enable automatic fallback on those screens, choose one of the following options.

| Setting | Additional setup |
| --- | --- |
| `INSPECTOR_DETECTOR=http` | Set `INSPECTOR_OMNIPARSER_URL` to the base URL of an OmniParser server, e.g. `http://127.0.0.1:8000`. Inspector posts to `/parse`. |
| `INSPECTOR_DETECTOR=replicate` | Install `pip install -e ".[replicate]"` or add `--with replicate` to uvx. Set `REPLICATE_API_TOKEN`. |
| `INSPECTOR_DETECTOR=onnx` | Install `onnxruntime` or add `--with onnxruntime` to uvx. Set `INSPECTOR_VISION_MODEL` to the local model file. Use fixed `[1,3,H,W]` RGB float32 input in 0–1 and post-NMS `[N,6]` or `[1,N,6]` pixel rows of x1, y1, x2, y2, confidence and class ID. |
| `INSPECTOR_DETECTOR=mlx` | Run a local vision server with an OpenAI-compatible `/v1/chat/completions` route. Set `INSPECTOR_MLX_URL` to its loopback HTTP base URL and `INSPECTOR_VISION_MODEL` to its model ID. |
| `openai`, `anthropic` or `gemini` | Set `INSPECTOR_DETECTOR` to the provider name, `INSPECTOR_VISION_MODEL` to a vision model ID and the corresponding `OPENAI_API_KEY`, `ANTHROPIC_API_KEY` or `GEMINI_API_KEY`. |

Network fallbacks send the full screenshot to the configured service when local detection finds no usable controls. A token alone leaves detection local. **Upgrading from the old example configuration?** Remove `INSPECTOR_DETECTOR=replicate` from your existing `.env` to use the new default.

The host agent chooses actions in the normal MCP loop. The separate `test_app` autopilot uses heuristic exploration without credentials. Its `auto` driver selects Anthropic when configured. Set `INSPECTOR_DRIVER=replicate` explicitly for the Replicate driver. Model drivers can send marked screenshots even when detection is local.

## Run the adversarial tests

Use a disposable instance with synthetic data. The runner edits fields, saves changes, follows links and can submit a form twice. Traces may contain form values, URLs, screenshots and logs.

```bash
uvx --from . inspector-mcp run examples/sample-buggy-app --dist . --steps 45 --video
```

The command serves the static preview on loopback, drives Chrome and writes a report under `replays/review`. Use the MCP tool `test_app` for the same three rounds with a host agent. A goal such as “Save changes in Settings” prioritizes relevant controls.

1. **Functional exploration** follows routes, fills fields and checks outcomes such as totals, counts and saved values.
2. **Adversarial checks** try malformed input, repeated submissions, persistence after navigation and interrupted edits where the controls and budget permit.
3. **Coverage checks** include per-screen accessibility audits, focus and narrow layouts on Chromium or accessibility and scrolling on mobile.

Every executed scenario records evidence. Unavailable checks are skipped or inconclusive. See the [benchmark instructions and thresholds](TESTING.md#four-surface-benchmark) and [sample results](docs/benchmark-results.md).

## From finding to fix

Use `get_findings` to inspect the evidence. Inspector looks for local v3 maps adjacent to bundles, then uses stack locations or React development metadata when available. Native findings can include Android logcat or iOS simulator log and stderr evidence. Source links depend on what the build exposes.

For agent-authored findings, pass an expected behavior to `report_issue`, e.g. `assertions=[{"kind":"text","target":"Saved"}]`. After editing the app, call `verify_fix(session_id, finding_id)`. A complete replay with passing assertions and no recurrence yields `verified`. A reproduced failure yields `still_present`. An unreachable prerequisite yields `not_run`. Missing proof or an incomplete replay yields `inconclusive`.

Call `export_regression(session_id, finding_id)` to obtain a Playwright test. For Maestro flows, pass the mobile `app_id` too. The exporter flags smoke-only traces and rejects unsupported assertions. See [regression suites and PR previews](TESTING.md#regressions-and-pull-requests).

The default profile exposes 23 tools. Set `INSPECTOR_PROFILE=full` for all 33. See the [tool reference](docs/tool-reference.md), [testing guide](TESTING.md), [configuration examples](.env.example) and [design docs](docs/).
