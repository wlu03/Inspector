from __future__ import annotations

import ast
import base64
import io
import json
import logging
import re
from typing import Protocol

from ..config import Config
from ..models import Element
from . import vision


def _is_image(image_bytes: bytes) -> bool:
    """Cheap magic-byte check for PNG/JPEG — guards against empty/garbage screenshots."""
    return bool(image_bytes) and (
        image_bytes[:8] == b"\x89PNG\r\n\x1a\n" or image_bytes[:3] == b"\xff\xd8\xff"
    )


class Detector(Protocol):
    def detect(self, image_bytes: bytes) -> list[Element]: ...


# The only values INSPECTOR_DETECTOR can take. Kept beside the dispatch so the guard
# and the error message can never drift apart — a misconfigured backend should tell
# the user what IS on offer rather than leaving them to guess from a bare
# "not implemented". Anything added here needs a matching `_detect_*` branch below.
SUPPORTED_BACKENDS = ("local", "replicate", "http", *vision.PROVIDERS)


class OmniParserDetector:
    """Element detector backed by OmniParser V2.

    Backends (config.detector_backend):
      - "local":     no vision fallback, use only the adapter's DOM or accessibility tree
      - "replicate": calls the pinned microsoft/omniparser-v2 (needs REPLICATE_API_TOKEN)
      - "http":      POSTs to a self-hosted OmniParser FastAPI server

    Returns elements; the Set-of-Mark index == the element's position in the list.

    Replicate output (CONFIRMED live against the pinned omniparser-v2) is
    `{"img": <annotated uri>, "elements": <string>}` where `elements` is a
    newline-delimited string of `"icon N: {python-dict-literal}"` lines. Each dict:
      {'type': 'text'|'icon', 'bbox': [x0, y0, x1, y1], 'interactivity': bool,
       'content': <label str>}
    The dicts are single-quoted Python literals (not JSON), so `_parse_elements`
    falls through to ast.literal_eval. `bbox` is RATIOS (0..1) — the pixel
    normalization in `_to_elements` is a safety fallback that does NOT trigger for
    this model. Text elements are returned without passing use_paddleocr.
    """

    def __init__(self, config: Config):
        self.config = config

    def detect(self, image_bytes: bytes) -> list[Element]:
        backend = self.config.detector_backend
        if backend not in SUPPORTED_BACKENDS:
            raise NotImplementedError(
                f"detector backend {backend!r} not implemented; "
                f"set INSPECTOR_DETECTOR to one of "
                f"{', '.join(SUPPORTED_BACKENDS)} (see README.md)"
            )
        # An empty/invalid screenshot (CDP/adb dropped, renderer mid-reload) means no
        # elements — never ship it to the backend (OmniParser errors on a non-image and
        # would crash the whole loop). Return [] and let the loop wind down gracefully.
        if backend == "local" or not _is_image(image_bytes):
            return []
        try:
            if backend in vision.PROVIDERS:
                raw = vision.detect(self.config, image_bytes)
            elif backend == "replicate":
                raw = self._detect_replicate(image_bytes)
            else:
                raw = self._detect_http(image_bytes)
            return self._to_elements(raw, image_bytes)
        except Exception as exc:
            # Keep the screenshot usable, without logging tokens or image data.
            logging.getLogger("inspector").warning(
                "%s vision fallback failed (%s). Check inspector-mcp doctor.",
                backend, type(exc).__name__,
            )
            return []

    def _detect_replicate(self, image_bytes: bytes) -> list[dict]:
        import replicate  # lazy

        if not self.config.replicate_api_token:
            raise ValueError("REPLICATE_API_TOKEN is required for Replicate")
        out = replicate.Client(api_token=self.config.replicate_api_token).run(
            self.config.omniparser_ref,
            input={
                "image": io.BytesIO(image_bytes),
                "imgsz": 640,
                "box_threshold": 0.05,
                "iou_threshold": 0.1,
            },
            use_file_output=False,
        )
        if isinstance(out, dict):
            return self._parse_elements(out.get("elements"))
        if isinstance(out, (list, tuple)):
            return list(out)
        return []

    def _detect_http(self, image_bytes: bytes) -> list[dict]:
        import httpx  # lazy

        endpoint = self.config.omniparser_endpoint
        if not endpoint:
            raise ValueError("INSPECTOR_OMNIPARSER_URL is required for HTTP")
        b64 = base64.b64encode(image_bytes).decode()
        resp = httpx.post(
            f"{endpoint.rstrip('/')}/parse",
            json={"base64_image": b64},
            timeout=60,
        )
        resp.raise_for_status()
        return resp.json().get("parsed_content_list", [])

    @staticmethod
    def _parse_elements(elements) -> list[dict]:
        """Parse OmniParser's `elements` output into a list of dicts, defensively.

        Handles: already-a-list; a JSON string; or a newline-delimited string of
        "icon N: {python-dict}" lines (OmniParser's common text serialization).
        """
        if elements is None:
            return []
        if isinstance(elements, list):
            return [e for e in elements if isinstance(e, dict)]
        text = str(elements)

        # whole-string JSON
        try:
            data = json.loads(text)
            if isinstance(data, list):
                return [e for e in data if isinstance(e, dict)]
            if isinstance(data, dict):
                return [data]
        except Exception:
            pass

        # line-by-line: optional "label N:" prefix, then a dict literal
        items: list[dict] = []
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            m = re.match(r"^\s*\w+\s*\d+\s*:\s*(\{.*\})\s*$", line)
            payload = m.group(1) if m else line
            for parser in (json.loads, ast.literal_eval):
                try:
                    obj = parser(payload)
                    if isinstance(obj, dict):
                        items.append(obj)
                        break
                except Exception:
                    continue
        return items

    @staticmethod
    def _to_elements(raw: list[dict], image_bytes: bytes | None = None) -> list[Element]:
        # 1) parse each bbox safely (pad/truncate to 4, tolerate non-numeric)
        parsed: list[tuple[dict, list[float]]] = []
        for el in raw:
            try:
                bbox = [float(v) for v in (el.get("bbox") or [])][:4]
            except (TypeError, ValueError):
                bbox = []
            bbox = (bbox + [0.0, 0.0, 0.0, 0.0])[:4]
            parsed.append((el, bbox))

        # 2) decide the coordinate unit ONCE for the whole detection (not per element).
        #    If any coord exceeds 1.5 the model emitted pixels — normalize to ratios.
        all_max = max((max(b) for _, b in parsed), default=0.0)
        w = h = None
        if all_max > 1.5 and image_bytes:
            try:
                import io as _io

                from PIL import Image

                w, h = Image.open(_io.BytesIO(image_bytes)).size
            except Exception:
                w = h = None

        elements: list[Element] = []
        for i, (el, bbox) in enumerate(parsed):
            if w and h:
                bbox = [bbox[0] / w, bbox[1] / h, bbox[2] / w, bbox[3] / h]
            el_type = str(el.get("type") or "")
            elements.append(
                Element(
                    id=i,
                    label=str(el.get("content") or ""),
                    role=el_type,
                    bbox=bbox,
                    interactivity=bool(el.get("interactivity", el_type == "icon")),
                    source=str(el.get("source") or ""),
                )
            )
        return elements


def _iou(a: list[float], b: list[float]) -> float:
    ax1, ay1, ax2, ay2 = a
    bx1, by1, bx2, by2 = b
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    iw, ih = max(0.0, ix2 - ix1), max(0.0, iy2 - iy1)
    inter = iw * ih
    if inter <= 0:
        return 0.0
    area_a = max(0.0, ax2 - ax1) * max(0.0, ay2 - ay1)
    area_b = max(0.0, bx2 - bx1) * max(0.0, by2 - by1)
    union = area_a + area_b - inter
    return inter / union if union > 0 else 0.0


def merge_elements(a11y: list[Element], vision: list[Element], iou_thresh: float = 0.3) -> list[Element]:
    """Keep native ids stable. A static label must not hide a detected control. Pure."""
    merged = list(a11y)
    for v in vision:
        if not any(
            (e.interactivity or not v.interactivity) and _iou(v.bbox, e.bbox) > iou_thresh
            for e in a11y
        ):
            merged.append(v)
    return [e.model_copy(update={"id": i}) for i, e in enumerate(merged)]
