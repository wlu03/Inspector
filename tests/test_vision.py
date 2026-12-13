import json

import pytest

from inspector.config import Config
from inspector.perception import vision
from inspector.perception.detector import OmniParserDetector

PNG = b"\x89PNG\r\n\x1a\n"


@pytest.mark.parametrize("backend", ["openai", "anthropic", "gemini", "mlx"])
def test_explicit_vision_provider(monkeypatch, backend):
    cfg = Config(
        detector_backend=backend,
        vision_model="model",
        openai_api_key="o",
        anthropic_api_key="a",
        gemini_api_key="g",
    )
    text = json.dumps(
        [
            {"content": "Yes", "bbox": [0.1, 0.2, 0.4, 0.8]},
            {"content": "No", "bbox": [-1, 0, 1, 1]},
            {"bbox": [0, 1]},
        ]
    )
    calls = []

    def post(url, **kwargs):
        calls.append((url, kwargs["headers"]))
        return vision.httpx.Response(
            200,
            request=vision.httpx.Request("POST", url),
            json={
                "anthropic": {"content": [{"type": "text", "text": text}]},
                "openai": {"output": [{"content": [{"type": "output_text", "text": text}]}]},
                "gemini": {"candidates": [{"content": {"parts": [{"text": text}]}}]},
                "mlx": {"choices": [{"message": {"content": text}}]},
            }[backend],
        )

    monkeypatch.setattr(vision.httpx, "post", post)
    (el,) = OmniParserDetector(cfg).detect(PNG)
    assert el.source == backend and el.label == "Yes"
    assert len(calls) == 1
    url, headers = calls[0]
    if backend == "mlx":
        assert not headers and url.startswith("http://127.0.0.1:")
    else:
        assert headers and url.startswith("https://")


@pytest.mark.parametrize("backend", vision.PROVIDERS)
def test_unconfigured_provider_never_sends(monkeypatch, backend):
    monkeypatch.setattr(vision.httpx, "post", lambda *args, **kw: pytest.fail("unexpected request"))
    assert OmniParserDetector(Config(detector_backend=backend)).detect(PNG) == []


def test_mlx_is_loopback_only():
    cfg = Config(detector_backend="mlx", vision_model="test", mlx_endpoint="https://remote.example")
    assert "loopback" in vision.configuration_error(cfg)
