# 04 — Core Loop

## The loop

```
launch → observe → [host decides] → act → verify-after-act → detect → report → (host fixes) → re-verify
```

1. **launch** — launch the app locally or in the configured sandbox, wait until genuinely interactive.
2. **observe** — screenshot → element detector → Set-of-Mark; return annotated image + element list + recent logs.
3. **host decides** — the host coding agent (frontier VLM) picks the next action, referencing element IDs.
4. **act** — map ID → bbox center → input event (per surface). Return the post-action screenshot + `changed`.
5. **verify-after-act** — host confirms the screen changed as expected; re-ground/retry if not.
6. **detect** — run detection channels (logs + visual). Emit candidate findings.
7. **report** — structured finding + replay trace handed back to the host.
8. **host fixes & re-verifies** — host edits code, calls the loop again until green.

## Set-of-Mark detection

`Session._mark_frame` asks the adapter for controls on every observation and
after each action. The adapter measures visible bounds in its input coordinates.
Inspector clips the boxes to the frame, converts them to ratios and draws a
number for each element. An ID is the position in the current element list.

The default `local` detector never sends a screenshot to a model. When an adapter
returns `None` or only static elements, an explicitly configured OmniParser
fallback can supply controls. An empty list suppresses fallback, for example
after the Android launcher replaces a crashed app. The agent can always provide
raw `coords` for custom rendering. See [configuration](12-accounts-and-services.md).

## Action space

| Surface | Bounds | Input | Capture | Logs |
| --- | --- | --- | --- | --- |
| Web and Electron | DOM rectangles | CDP mouse and keyboard | CDP screenshot | Renderer console and network |
| Android | UI Automator XML | adb input | adb screencap | logcat |
| iOS | idb accessibility frames | idb in points | simctl screenshot | Simulator log stream |

Sandboxed web and Electron sessions project DOM rectangles into a cropped
desktop screenshot and translate actions back into desktop coordinates.

## Surface adapters (the core IP)

Each surface — **web, Electron, Android, iOS** — is a `SurfaceAdapter` implementing one interface (`launch · is_ready · screenshot · input · logs · teardown`), so the core loop is identical across all four. Adapters detect the project, boot it in the right runtime, confirm readiness, then expose capture/input/logs. The per-surface backends are tabulated above (under Action space); the detection + readiness specifics follow.

### Framework / command detection
- Parse `package.json` scripts, lockfiles, config files (`vite.config`, `next.config`, Expo `app.json`, `electron` in deps).
- Explicit `dev_command` override always wins.
- Prior art to lean on: `npm-dev-mcp` auto-discovers package.json + dev scripts and tracks ports via `lsof`/`netstat`.

### Readiness detection (genuinely hard — many edge cases)
Compose multiple signals; only emit `READY` when the app is truly interactive:
- **web:** `wait-on` for HTTP 2xx on the dev port + `detect-port`.
- **Electron:** window mapped on the X display (`xdotool search --name`).
- **Android:** `adb wait-for-device` + focused activity.
- **all:** log-pattern matcher ("Local: http://…", "compiled successfully", "Metro waiting on…").

## Reliability strategy

1. **Grounding-by-ID** (SoM) over coordinate-guessing.
2. **Verify-after-act** on every action (the screen-changed check).
3. **Coarse, observable actions** — one at a time, observe between each.
4. **Log tap for the invisible** — silent errors the pixels can't show (see [05](05-detection-and-feedback.md)).
5. **No-progress detection** in the loop controller to stop thrashing.
