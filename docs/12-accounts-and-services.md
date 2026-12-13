# 12 — Accounts & Services

Local testing needs no Inspector account or API key. Install the tools for the
[surface you want to run](https://github.com/wlu03/Inspector#how-inspector-sees-controls). Your MCP
client may have its own account requirements.

## Optional services

| Capability | Configuration | Data sent |
| --- | --- | --- |
| Self-hosted OmniParser | `INSPECTOR_DETECTOR=http` and `INSPECTOR_OMNIPARSER_URL` | A screenshot when the local tree has no interactive controls |
| Hosted OmniParser | `.[replicate]`, `INSPECTOR_DETECTOR=replicate` and `REPLICATE_API_TOKEN` | The same fallback screenshot to Replicate |
| Autonomous model driver | `.[anthropic]` and `ANTHROPIC_API_KEY`, or `.[replicate]`, `INSPECTOR_DRIVER=replicate` and `REPLICATE_API_TOKEN` | Screenshots and prompts for action selection and judgment |
| Isolated web or Electron session | `.[e2b]`, `INSPECTOR_EXECUTION=vm` and `E2B_API_KEY` | Project files and commands to the E2B sandbox |

Run `inspector-mcp doctor` to check local dependencies. It does not make a
test prediction. Set `INSPECTOR_DRIVER=heuristic` to keep the autonomous driver
local even if an Anthropic API key is present.

## Mobile development

Android uses a local Android Virtual Device by default. Set `ANDROID_HOME` to
your SDK root and create an AVD before the first run. To select a specific
AVD, set `INSPECTOR_ANDROID_AVD`. To use an installed app on a running device,
set `INSPECTOR_ANDROID_PACKAGE` and optionally `INSPECTOR_ANDROID_SERIAL`.

iOS uses Xcode's Simulator, `xcrun simctl`, `idb` and `idb_companion` on macOS.
Use `INSPECTOR_IDB_BIN` to select a separate idb installation and
`INSPECTOR_IOS_UDID` to select a simulator.

## Productization (v2 — hosted dashboard, paid tier)

| Platform | Purpose | Example |
|---|---|---|
| **PyPI** (pypi.org) | Publish the `inspector-mcp` package | free |
| **Object storage** | Store trace artifacts (frames/logs) in hosted mode | Cloudflare R2 / AWS S3 |
| **App hosting + DB** | Run the control-plane service + dashboard | Fly.io / Render / Railway + Neon / Supabase |
| **Auth** | Multi-user dashboard | Clerk / Supabase Auth |
| **Stripe** | Payments / the paid tier | stripe.com |
| **Cloudflare** | (optional) tunnel so cloud agents reach a local dev server (Swarm-style) | free tier |
