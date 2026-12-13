"""Map a browser stack frame through a local v3 source map. No network requests."""

from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import unquote, urlsplit

_DIGITS = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
_FRAME = re.compile(r"((?:https?|file)://[^\s()]+?\.(?:[cm]?js|bundle)(?:\?[^()\s]*)?):(\d+):(\d+)")


def _values(segment):
    value = shift = 0
    for char in segment:
        digit = _DIGITS.index(char)
        value |= (digit & 31) << shift
        if digit & 32:
            shift += 5
            if shift > 35:
                raise ValueError("oversize VLQ")
        else:
            yield -(value >> 1) if value & 1 else value >> 1
            value = shift = 0
    if shift:
        raise ValueError("incomplete VLQ")


def original_position(data, line, column):
    """One-based browser location to a source filename and one-based line."""
    if data.get("version") != 3 or line < 1 or column < 1:
        return None
    source = source_line = 0
    for number, row in enumerate(data["mappings"].split(";", line), 1):
        generated, found = 0, None
        for segment in row.split(","):
            if not segment:
                continue
            fields = list(_values(segment))
            generated += fields[0]
            if number == line and generated >= column:
                break
            if len(fields) == 1:
                found = None
                continue
            if len(fields) not in (4, 5):
                return None
            source += fields[1]
            source_line += fields[2]
            if source < 0 or source >= len(data["sources"]) or source_line < 0:
                return None
            found = (source, source_line + 1)
        if number == line:
            return (data["sources"][found[0]], found[1]) if found else None
    return None


def resolve_stack(repo: str, logs: list[str]) -> str:
    """Return only existing in-repo sources. Ignore unsupported maps and stale paths."""
    root = Path(repo).resolve()
    for frame in _FRAME.finditer("\n".join(logs)):
        try:
            url = urlsplit(frame[1])
            path = unquote(url.path)
            if url.scheme == "file":
                path = str(Path(path).resolve().relative_to(root))
            for base in (root, root / "dist", root / "build", root / ".next"):
                relative = path.lstrip("/").removeprefix("_next/")
                mapping = (base / (relative + ".map")).resolve()
                if not mapping.is_relative_to(root) or not mapping.is_file():
                    continue
                if mapping.stat().st_size > 8_000_000:
                    continue
                data = json.loads(mapping.read_bytes())
                position = original_position(data, int(frame[2]), int(frame[3]))
                if not position:
                    continue
                name, line = position
                name = re.sub(r"^webpack://[^/]*/", "", name)
                for folder in (mapping.parent / (data.get("sourceRoot") or ""), root):
                    actual = (folder / name).resolve()
                    if actual.is_relative_to(root) and actual.is_file():
                        return f"{actual.relative_to(root)}:{line}"
        except (ValueError, IndexError, OSError, KeyError, TypeError, AttributeError, RuntimeError):
            continue
    return ""
