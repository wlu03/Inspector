from __future__ import annotations

import json

from ..models import Element
from .cdp_client import DOM_AUDIT_EXPR, DOM_WINDOW_JS, parse_dom_elements

_NODE = "/home/user/node/bin/node"

# Both Chromium surfaces run these same in-page expressions over CDP.
# Use the Node version installed by the adapter (it includes WebSocket).
_CDP_RUNNER = r"""
const PORT = process.argv[2] || '9222';
const EXPR = `__EXPR__`;
async function main() {
  let page = null;
  for (let i = 0; i < 20 && !page; i++) {
    try {
      const r = await fetch('http://localhost:' + PORT + '/json');
      const ts = await r.json();
      page = ts.find(t => t.type === 'page' && t.webSocketDebuggerUrl);
    } catch (e) {}
    if (!page) await new Promise(r => setTimeout(r, 250));
  }
  if (!page) { console.log('{}'); return; }
  const ws = new WebSocket(page.webSocketDebuggerUrl);
  const done = (out) => {
    clearTimeout(timer);
    try { ws.close(); } catch (e) {}
    process.stdout.write(out + '\n', () => process.exit(0));
  };
  ws.addEventListener('open', () => ws.send(JSON.stringify(
    { id: 1, method: 'Runtime.evaluate',
      params: { expression: EXPR, returnByValue: true, awaitPromise: true } })));
  ws.addEventListener('message', (ev) => {
    let m; try { m = JSON.parse(ev.data); } catch (e) { return; }
    if (m.id === 1) { try { done(m.result.result.value || '{}'); } catch (e) { done('{}'); } }
  });
  ws.addEventListener('error', () => done('{}'));
  const timer = setTimeout(() => done('{}'), 15000);
}
main();
"""
DOM_AUDIT_JS = _CDP_RUNNER.replace("__EXPR__", DOM_AUDIT_EXPR)
DOM_DUMP_JS = _CDP_RUNNER.replace("__EXPR__", DOM_WINDOW_JS)


def _run_cdp(sandbox, port: int, path: str, script: str) -> dict:
    try:
        sandbox.write_file(path, script)
        res = sandbox.run_sync(f"{_NODE} {path} {port}", timeout=25)
        out = res.stdout if res and res.stdout else ""
        line = next((ln for ln in reversed(out.splitlines()) if ln.startswith("{")), "{}")
        data = json.loads(line)
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def audit_dom(sandbox, port: int) -> dict:
    """Run the shared axe, image and input checks inside the sandbox."""
    return _run_cdp(sandbox, port, "/home/user/dom_audit.cjs", DOM_AUDIT_JS)


def dom_elements(sandbox, port: int, window, crop) -> list[Element]:
    """Map CSS pixels to the cropped X11 screenshot, accounting for window chrome."""
    data = _run_cdp(sandbox, port, "/home/user/dom_dump.cjs", DOM_DUMP_JS)
    try:
        scale = float(data["scale"])
        height = float(data["height"]) * scale
        if not (scale > 0 and height > 0):
            return []
        # The content viewport ends at the bottom of the app-mode client window.
        # Its top may sit below Chrome's title bar or Electron's menu.
        x, y, _, h = window
        left, top, width, frame_height = crop
        dx, dy = x - left, y + h - height - top
        rects = [
            dict(e, x=dx + scale * e["x"], y=dy + scale * e["y"],
                 w=scale * e["w"], h=scale * e["h"])
            for e in data["elements"]
        ]
    except (TypeError, KeyError, ValueError, OverflowError):
        return []
    return parse_dom_elements(rects, width, frame_height)
