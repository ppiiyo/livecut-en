"""Transcrição com faster-whisper (GPU se disponível, senão CPU)."""
from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("whisper")

# DLLs do CUDA instaladas via pip (nvidia-cublas-cu12 / nvidia-cudnn-cu12)
_nv = Path(sys.prefix) / "Lib" / "site-packages" / "nvidia"
if _nv.exists():
    for b in _nv.glob("*/bin"):
        os.environ["PATH"] = str(b) + os.pathsep + os.environ["PATH"]
        if hasattr(os, "add_dll_directory"):
            os.add_dll_directory(str(b))

import numpy as np  # noqa: E402
from faster_whisper import WhisperModel  # noqa: E402

_model: WhisperModel | None = None
_lock = threading.Lock()


@dataclass
class Word:
    start: float
    end: float
    text: str


def _load() -> WhisperModel:
    global _model
    if _model is None:
        try:
            _model = WhisperModel("large-v3-turbo", device="cuda", compute_type="float16")
            log.info("Whisper carregado na GPU (large-v3-turbo)")
        except Exception as e:  # noqa: BLE001
            log.warning("GPU indisponível para Whisper (%s); usando CPU (small)", e)
            _model = WhisperModel("small", device="cpu", compute_type="int8")
    return _model


def _audio(path: Path) -> np.ndarray:
    """Decodifica o áudio com ffmpeg em 16kHz mono float32 (formato do Whisper)."""
    from .recorder import FFMPEG, NO_WINDOW
    r = subprocess.run([FFMPEG, "-nostdin", "-loglevel", "error", "-i", str(path), "-vn", "-ac", "1",
                        "-ar", "16000", "-f", "s16le", "-"], capture_output=True, creationflags=NO_WINDOW)
    return np.frombuffer(r.stdout, np.int16).astype(np.float32) / 32768.0


def transcribe(path: Path, language: str) -> list[Word]:
    audio = _audio(path)
    if audio.size < 16000:
        return []
    with _lock:
        model = _load()
        segments, _ = model.transcribe(
            audio,
            language=language,
            word_timestamps=True,
            vad_filter=True,
            vad_parameters={"min_silence_duration_ms": 400},
            condition_on_previous_text=False,
            beam_size=5,
        )
        words: list[Word] = []
        for seg in segments:
            for w in seg.words or []:
                t = w.word.strip()
                if t:
                    words.append(Word(round(w.start, 2), round(w.end, 2), t))
        return words
