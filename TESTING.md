# Testing Inspector with a real agent

How to do tasks **#6** (validate the real agent loop in Claude Code) and **#7**
(run on real-world web apps).

## Prereqs (once)

```bash
cd /path/to/Inspector
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
inspector-mcp doctor             # local DOM and accessibility detection need no keys
pytest -q
```

The local web test needs Chrome or Chromium, Node.js and npm. The server reads
optional settings from the nearest `.env` or the path in `INSPECTOR_ENV_FILE`.
See [the setup guide](README.md#optional-vision-fallback) for vision backends.

## Four-surface benchmark

Run the shipped fixtures with the local heuristic driver. The benchmark copies mobile sources to a temporary directory, builds them and runs them on a simulator or emulator. Use disposable devices. Native test data may persist between runs.

```bash
python scripts/benchmark.py --surface web --replay
python scripts/benchmark.py --surface all --gate
```

Use `--surface android`, `ios` or `electron` for a single platform. Install the Electron sample dependencies before running it. All four platforms together require a Mac with Xcode, the mobile tools below, Chrome and Node.js. The default limit is 45 actions per fixture. The MCP server also applies its session guard, which defaults to 30 actions.

Open `replays/benchmark/<surface>.json` for matched and unmatched IDs, missed screens, per-round counts and each replay verdict. The session directory named in that report contains `index.html` and `campaign.json`. The explorer never gets the planted bug list. Scoring uses one-to-one signature matches. Findings absent from the manifest, including legitimate accessibility reports, lower the measured precision. Only matched findings are replayed.

The gate reruns the matched cases on the same build. It requires recall ≥80%, precision ≥90%, replay reproduction ≥90%, screen coverage ≥90% and zero false verifications on **each** requested surface. A missing metric, launch failure or unmet target makes the command exit nonzero. Use `--replay` without `--gate` to collect results during development. These samples measure progress on known cases. They do not estimate accuracy on arbitrary apps.

## Regressions and pull requests

- Run `inspector-mcp run . --dist dist --steps 45 --video --annotations` to serve an existing static web build on loopback. Use `--surface electron` without `--dist` for a local Electron project. The CLI uses no model provider. Add `--fail-on-findings` to make findings fail CI. An empty run with no actions or findings exits with code 2.
- Use the [composite action](action.yml) on an Ubuntu runner with Chrome. Check out the PR and build its static output first. In another repository, use `wlu03/Inspector@<reviewed-commit>` with the `dist` input once that commit is on GitHub. This repository's [sample workflow](.github/workflows/review.yml) tests the deliberately buggy fixture, uploads HTML, video and JSON, and comments with the run link on same-repository PRs. Fork PRs run without comment permissions. Keep sensitive builds and live accounts out of these artifacts.
- Save the `content` from `export_regression` using its `filename`. Run browser tests with `BASE_URL=http://localhost:3000 npx playwright test regression.spec.ts` in a project with `@playwright/test` and Chromium installed. Set `APP_PATH` for Electron. Use `maestro test regression.yaml` with the matching test app installed on a device. Inspect exported input values before committing. Smoke-only output covers crashes. Behavioral checks require a supported recorded assertion.
- For a reusable MCP suite, call `set_plan` with replayable steps and explicit assertions. `list_plans`, `get_plan` and `run_plan` let the host inspect and replay it. A step that cannot be executed blocks a verdict. A missing or malformed assertion leaves the scenario inconclusive.

## Distribution

`uvx --from . inspector-mcp serve` runs a checkout. The plain `uvx inspector-mcp serve` command requires the package to be available on PyPI. The manual [publish workflow](.github/workflows/release.yml) expects a matching version tag, the PyPI trusted publisher for this repository, workflow and `pypi` environment, and GitHub OIDC permission for the MCP namespace. The workflow builds and checks the package, publishes to PyPI, registers `server.json` and creates a GitHub prerelease. Running tests, opening a PR and pushing a branch never trigger it.

## Run the native samples locally

From the checkout with the virtual environment active, run either demo on an
idle emulator or simulator. Both scripts build the sample, use numbered controls
without a model, print the trace directory and shut down devices they booted.

- `python scripts/demo_android.py` taps Save and checks the logcat stack for
  the planted crash in `MainActivity.java`. Use JDK 17, Android SDK 34 with
  build tools and an AVD. Set `ANDROID_HOME` to your SDK root and
  `INSPECTOR_ANDROID_AVD` to select an AVD.
- `python scripts/demo_ios.py` scrolls to About, taps it and checks for
  “Clear wishlist” on the next screen. Use macOS with Xcode, XcodeGen, an
  iPhone simulator, idb and idb_companion. Set `INSPECTOR_IDB_BIN` to the
  idb executable if it lives in a separate environment. Inspector prefers a
  running iPhone. Set `INSPECTOR_IOS_UDID` to choose a specific simulator.

---

## #6 — Validate the real agent loop in Claude Code

The point: let an **actual Claude model** read the Set-of-Mark screenshot, pick
the element, drive the loop, and fix the code — instead of our script that
already knows the answer.

### 1. Register Inspector as an MCP server

```bash
claude mcp add --transport stdio --scope user inspector \
  -- /path/to/Inspector/.venv/bin/inspector-mcp
```

(Or, if you open Claude Code with this folder as the project root, copy
`.mcp.json.example` to `.mcp.json` with `inspector-mcp` on your PATH.) Restart Claude Code so it connects, then
confirm with `/mcp` — you should see `inspector` with tools
`launch_app, observe, act, check, get_findings, stop`.

### 2. Prompt the agent to drive the loop

In a Claude Code session, paste:

> Use the **inspector** MCP tools to test the app at
> `/path/to/Inspector/examples/sample-buggy-app`.
> Call `launch_app`, then `observe`. Click **Settings** with `act`, observe
> again and click **Save** by its new ID. Use `check` and `get_findings`
> to check whether a "Saved" confirmation appears. If it doesn't, read the app
> source, find the bug, fix it, then **stop, re-launch, and re-verify** that Save
> now works. Report what you found and fixed.

### 3. What you're actually validating (watch for these)

- Does the model **pick the right element** (#N = Save) from the screenshot/element list?
- Does it **drive the multi-step loop** (observe → act → verify) without hand-holding?
- Does it **locate and fix** the bug in `examples/sample-buggy-app/main.js`?
- Does it **re-verify** correctly after the fix?

> When using E2B, Inspector uploads the app into the sandbox at `launch_app`,
> so editing the local file does not change the *running* sandbox app. To confirm
> a fix, the agent must **stop and `launch_app` again** (re-upload). A future
> enhancement is hot-syncing the changed file; for now, re-launch.

If the agent does all of the above unattended, the core product is validated.
If it stumbles, note exactly where (element-picking vs. planning vs. fix-verify) —
that tells you what to harden next.

---

## #7 — Run on real-world web apps

Goal: prove launch/readiness/detection survive real apps (auth, routing, dense UIs).

### Quick smoke test (launch + detection only)

```bash
. .venv/bin/activate
python scripts/run_app.py /path/to/a/real/nextjs-app
python scripts/run_app.py /path/to/a/real/dashboard
```

This prints the detected elements and writes a replay (`replays/<id>/index.html`)
so you can eyeball detection quality on a real UI. Good starter apps: a fresh
`npx create-next-app`, an open-source admin dashboard, a Vite + React app.

### Full agentic test

Point the **#6** Claude Code prompt at the real app's path instead of the sample,
and give it a concrete goal ("verify the login flow", "add an item to the cart").

### What tends to break first (fix these as they show up)

- **Readiness**: a framework whose ready signal / port differs (see
  `inspector/launch/detect.py` `_FRAMEWORKS` and `web.py` `_host_port_args`).
- **Auth walls**: a login page blocks everything — the agent must log in first
  (computer-use can type credentials), or seed a session.
- **Dense detection**: many elements → noisier Set-of-Mark; see task #15.
- **Multi-page nav**: state across routes; the loop must re-observe after navigation.
