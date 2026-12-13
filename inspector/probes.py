"""Read-only observations and deterministic checks. No fixture or source inputs."""

from __future__ import annotations

import json
import re
from decimal import Decimal

from .driver import control_key, is_nav

# Use the rendered UI, including text outside the interactive mark list. Do not
# collect form values here. Only targeted input checks read back their own field.
_SNAPSHOT = r"""JSON.stringify((() => {
  const visible = el => el && el.getClientRects().length && getComputedStyle(el).visibility==='visible'
      && getComputedStyle(el).opacity!=='0';
  const text = el => (el?.innerText || '').trim();
  const all = css => Array.from(document.querySelectorAll(css)).filter(visible);
  const main = document.querySelector('main,[role=main]') || document.body;
  const focus = document.activeElement;
  return {
    path: location.pathname + location.search + location.hash,
    heading: text(main.querySelector('h1,[role=heading]')).split('\n')[0].slice(0,80),
    text: text(main).slice(0,6000),
    notices: all('[role=status],[role=alert],.toast,.error').map(text).join(' ').slice(0,500),
    focus: focus && focus !== document.body && focus !== document.documentElement && visible(focus)
        ? focus.tagName : '',
    overflow: Math.max(0,document.documentElement.scrollWidth-innerWidth),
    lists: all('ul,ol,[role=list],tbody').map(l => [...l.children].filter(visible).map(row => ({
      text: text(row).slice(0,300),
      checked: row.querySelector('input[type=checkbox]')?.checked ?? null
    }))).filter(rows=>rows.length),
    dialog: all('dialog[open],[role=dialog]').length
  };
})())"""


def snapshot(session) -> dict:
    cdp = getattr(session.adapter, "cdp", None)
    if cdp:
        try:
            data = json.loads(cdp.evaluate(_SNAPSHOT))
            if isinstance(data, dict):
                return data
        except (TypeError, ValueError, OSError, RuntimeError):
            pass
    return {}


def screen_id(elements, data) -> str:
    """A route or a native heading plus a stable fingerprint of controls."""
    if data.get("path"):
        return data["path"]
    controls = [str(control_key(e)) for e in elements if e.interactivity and not is_nav(e)]
    title = next((e.label for e in elements if e.role in ("heading", "navigationbar")), "")
    return title or " | ".join(controls[:6])[:240] or "(no controls)"


def goal_score(goal, name):
    from .driver import words

    return len(words(name) & words(goal))


def arithmetic(data: dict, facts: dict):
    """Check explicit active counts, completion percentages and itemized totals."""
    text = data.get("text", "")
    groups = data.get("lists", [])
    checked = [
        [row["checked"] for row in rows]
        for rows in groups
        if all(row.get("checked") is not None for row in rows)
    ]
    if len(checked) == 1:
        states = checked[0]
        count = re.search(r"\b(\d+)\s+active\b", text, re.I)
        if count:
            done = sum(states)
            facts["completion"] = int(100 * done / len(states) + 0.5)
            yield (
                "active count",
                str(len(states) - done),
                count[1],
                f"{len(states) - done} active",
            )

    rate = re.search(r"(\d+)%\s*(?:task\s+)?completion\b", text, re.I)
    if rate and "completion" in facts:
        yield ("completion rate", str(facts["completion"]), rate[1], f"{facts['completion']}%")

    total = re.search(r"\btotal\s*([$€£])(\d+\.\d\d)\b", text, re.I)
    if not total or re.search(r"\b(shipping|tax|discount|fees?)\b", text, re.I):
        return
    rows = [row["text"] for group in groups for row in group if total[1] in row["text"]]
    prices = []
    for row in rows:
        price = re.findall(re.escape(total[1]) + r"(\d+\.\d\d)\b", row)
        qty = re.search(r"(?:[−-]|qty\s*:?)\s*(\d+)\s*(?:\+|$)", row, re.I)
        if len(price) != 1 or not qty:
            return
        prices.append(Decimal(price[0]) * int(qty[1]))
    if prices:
        expected = f"{sum(prices):.2f}"
        yield ("cart total", expected, total[2], total[1] + expected)
