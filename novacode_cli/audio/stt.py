"""Faster-Whisper speech-to-text wrapper.

The model is loaded lazily and cached; transcription is blocking, so callers use
:meth:`Transcriber.transcribe`, which offloads to a worker thread via
``asyncio.to_thread`` to keep the event loop responsive. Imports cleanly without
``faster-whisper`` installed.
"""

from __future__ import annotations

import asyncio
import ctypes
import logging
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import numpy as np

logger = logging.getLogger("nova.audio.stt")

#: distil-large-v3 — near-large-v3 accuracy, much faster (good even on CPU).
_DEFAULT_MODEL = "distil-large-v3"
#: Default transcription language. Forcing a language avoids per-utterance
#: language mis-detection that garbles short push-to-talk clips.
_DEFAULT_LANGUAGE = "en"


def _hf_repo_for(model_size: str) -> str:
    """Map a Whisper model size to its HuggingFace repo (for cache detection).

    A full ``org/repo`` or local path is returned unchanged. Bare sizes map to
    the Systran faster-whisper conversions that faster-whisper downloads.
    """
    if "/" in model_size:
        return model_size
    if model_size.startswith("distil-"):
        # distil-large-v3 → Systran/faster-distil-whisper-large-v3
        suffix = model_size.removeprefix("distil-")
        return f"Systran/faster-distil-whisper-{suffix}"
    return f"Systran/faster-whisper-{model_size}"


def _resolve_device(device: str) -> tuple[str, str]:
    """Map a requested device to a concrete ``(device, compute_type)`` pair.

    ``"auto"`` uses CUDA when CTranslate2 sees an NVIDIA GPU, else CPU (int8).
    The probe asks CTranslate2 itself, not PyTorch: a CPU-only torch build (the
    common install) reported no GPU, and Whisper ran ~45x slower on the CPU.
    On the GPU, int8 weights with float16 maths: as accurate here, and faster
    and lighter than float16 on a laptop card.
    """
    if device in ("cuda", "gpu"):
        return "cuda", "int8_float16"
    if device == "cpu":
        return "cpu", "int8"
    try:
        import ctranslate2

        if ctranslate2.get_cuda_device_count() > 0:
            return "cuda", "int8_float16"
    except Exception:  # noqa: BLE001 — best-effort hardware probe; any failure ⇒ CPU
        logger.debug("CUDA probe failed; using CPU", exc_info=True)
    return "cpu", "int8"


def _load_cuda_libraries() -> None:
    """Make the NVIDIA wheels' cuBLAS and cuDNN (the ``voice-gpu`` extra) loadable.

    CTranslate2 opens them by name when it first runs on the GPU, which finds
    nothing inside a virtual environment: put their folders on the search path
    and load the main ones now, by full path. A no-op without the wheels.
    """
    try:
        import nvidia
    except ImportError:
        return
    windows = sys.platform == "win32"
    for root in map(Path, getattr(nvidia, "__path__", [])):
        for package in ("cublas", "cudnn"):
            folder = root / package / ("bin" if windows else "lib")
            if not folder.is_dir():
                continue
            if windows:
                os.environ["PATH"] = f"{folder}{os.pathsep}{os.environ.get('PATH', '')}"
                os.add_dll_directory(str(folder))
            pattern = "*64_*.dll" if windows else "lib*.so.*"
            main = ("cublas", "cudnn64") if windows else ("libcublas", "libcudnn.so")
            for library in sorted(folder.glob(pattern)):
                if not library.name.startswith(main):
                    continue
                if windows:
                    ctypes.WinDLL(str(library))
                else:
                    ctypes.CDLL(str(library), mode=ctypes.RTLD_GLOBAL)


def _gpu_hint() -> str:
    from novacode_cli.install_commands import install_command

    return install_command(["nvidia-cublas-cu12", "nvidia-cudnn-cu12"], "voice-gpu")


class Transcriber:
    """Transcribes 16 kHz int16 audio to text with Faster-Whisper."""

    def __init__(
        self,
        *,
        model_size: str = _DEFAULT_MODEL,
        device: str = "auto",
        language: str | None = _DEFAULT_LANGUAGE,
    ) -> None:
        """Configure the model; loading is deferred to first transcription.

        ``language`` forces the decode language (e.g. ``"en"``); pass ``None`` to
        auto-detect (less reliable on short utterances).
        """
        self._model_size = model_size
        self._device_pref = device
        self._language = language or None
        self._model: Any = None

    @property
    def needs_download(self) -> bool:
        """Whether the Whisper model isn't in the HF cache yet (cheap, fail-open).

        Stats the HuggingFace cache only — never loads the model. Any error
        returns ``False`` (assume present) so a detection failure can't show a
        "downloading" state that never clears.
        """
        try:
            from huggingface_hub import try_to_load_from_cache

            repo = _hf_repo_for(self._model_size)
            hit = try_to_load_from_cache(repo, "model.bin")
        except Exception:  # noqa: BLE001 — best-effort; assume present on any error
            logger.debug("Whisper cache probe failed; assuming present", exc_info=True)
            return False
        else:
            return hit is None

    def _ensure_model(self) -> None:
        if self._model is None:
            import numpy as np
            from faster_whisper import WhisperModel

            device, compute_type = _resolve_device(self._device_pref)
            if device == "cuda":
                try:
                    _load_cuda_libraries()
                    model = WhisperModel(self._model_size, device=device, compute_type=compute_type)
                    # The GPU libraries load at the first encode, not at load:
                    # run one on silence so a missing one shows up now.
                    silence = np.zeros(16_000, np.float32)
                    list(model.transcribe(silence, language=self._language, beam_size=1)[0])
                except Exception as exc:  # any GPU failure falls back to the CPU
                    if self._device_pref in ("cuda", "gpu"):
                        raise
                    logger.warning(
                        "Whisper cannot use the GPU (%s); transcribing on the CPU, which is "
                        "much slower. For the GPU, install NVIDIA's libraries: %s",
                        exc,
                        _gpu_hint(),
                    )
                    device, compute_type = "cpu", "int8"
                else:
                    logger.info("Loaded Faster-Whisper '%s' on the GPU", self._model_size)
                    self._model = model
                    return
            logger.info(
                "Loading Faster-Whisper '%s' on %s (%s)",
                self._model_size,
                device,
                compute_type,
            )
            self._model = WhisperModel(self._model_size, device=device, compute_type=compute_type)

    async def transcribe(self, pcm_int16: np.ndarray) -> str:
        """Return the transcript of an int16 utterance (off the event loop)."""
        return await asyncio.to_thread(self._transcribe_sync, pcm_int16)

    def _transcribe_sync(self, pcm_int16: np.ndarray) -> str:
        self._ensure_model()
        audio = pcm_int16.astype("float32") / 32768.0
        segments, _info = self._model.transcribe(
            audio,
            language=self._language,
            # Whisper's own VAD trims silence and suppresses phantom transcripts
            # it otherwise hallucinates from breath / room noise.
            vad_filter=True,
            # Wider beam = better accuracy on short clips (negligible cost here).
            beam_size=5,
            # One-shot utterances: don't let a prior segment bias the decode.
            condition_on_previous_text=False,
        )
        return " ".join(seg.text.strip() for seg in segments).strip()
