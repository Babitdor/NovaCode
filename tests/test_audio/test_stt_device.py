"""Whisper picks the GPU from CTranslate2's own probe and falls back to the CPU."""

from __future__ import annotations

import sys
import types

import pytest

from novacode_cli.audio import stt


def _ctranslate2(gpus: int) -> types.ModuleType:
    module = types.ModuleType("ctranslate2")
    module.get_cuda_device_count = lambda: gpus  # type: ignore[attr-defined]
    return module


@pytest.mark.parametrize(
    ("gpus", "expected"), [(1, ("cuda", "int8_float16")), (0, ("cpu", "int8"))]
)
def test_auto_asks_ctranslate2(monkeypatch, gpus, expected):
    monkeypatch.setitem(sys.modules, "ctranslate2", _ctranslate2(gpus))
    assert stt._resolve_device("auto") == expected


class _Model:
    """A WhisperModel whose GPU libraries are missing, as on a plain Windows install."""

    loads: list[str] = []

    def __init__(self, size, *, device, compute_type):
        self.device = device
        _Model.loads.append(device)

    def transcribe(self, *_args, **_kwargs):
        if self.device == "cuda":
            raise RuntimeError("Library cublas64_12.dll is not found or cannot be loaded")
        return iter(()), None


def test_missing_gpu_libraries_fall_back_to_cpu(monkeypatch):
    monkeypatch.setitem(sys.modules, "ctranslate2", _ctranslate2(1))
    monkeypatch.setitem(sys.modules, "faster_whisper", types.SimpleNamespace(WhisperModel=_Model))
    monkeypatch.setattr(stt, "_load_cuda_libraries", lambda: None)
    monkeypatch.setattr(stt, "_gpu_hint", lambda: "install voice-gpu")
    _Model.loads = []

    transcriber = stt.Transcriber(model_size="base")
    transcriber._ensure_model()

    assert _Model.loads == ["cuda", "cpu"]
    assert transcriber._model.device == "cpu"


def test_an_explicit_gpu_request_reports_the_failure(monkeypatch):
    monkeypatch.setitem(sys.modules, "faster_whisper", types.SimpleNamespace(WhisperModel=_Model))
    monkeypatch.setattr(stt, "_load_cuda_libraries", lambda: None)

    with pytest.raises(RuntimeError, match="cublas"):
        stt.Transcriber(model_size="base", device="cuda")._ensure_model()
