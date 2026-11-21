"""Detector por áudio: dispara quando o volume fica muito acima do normal (gritos, risadas, rage).

Usado nos canais sem leitura de chat (ex.: Kick). Analisa a própria gravação, segmento por segmento.
"""
from __future__ import annotations

import statistics
import subprocess
from collections import deque
from pathlib import Path

import numpy as np

from .detector import Moment
from .recorder import FFMPEG, NO_WINDOW, Recorder, _seg_start
from .settings import Channel, Settings

STEP = 0.5  # segundos por amostra de volume
RATE = 8000


def _levels(path: Path) -> list[float]:
    r = subprocess.run([FFMPEG, "-nostdin", "-loglevel", "error", "-i", str(path), "-vn", "-ac", "1",
                        "-ar", str(RATE), "-f", "s16le", "-"], capture_output=True, creationflags=NO_WINDOW)
    pcm = np.frombuffer(r.stdout, np.int16).astype(np.float32) / 32768.0
    n = int(RATE * STEP)
    out = []
    for i in range(0, len(pcm) - n + 1, n):
        rms = float(np.sqrt(np.mean(pcm[i:i + n] ** 2)) + 1e-9)
        out.append(20 * np.log10(rms))
    return out


class AudioDetector:
    def __init__(self, ch: Channel, s: Settings, rec: Recorder):
        self.ch, self.s, self.rec = ch, s, rec
        self.levels: deque[tuple[float, float]] = deque(maxlen=int(300 / STEP))  # 5 min
        self.done: deque[str] = deque(maxlen=300)
        self.last_end = 0.0
        self.last_delta = 0.0

    def baseline(self) -> float | None:
        if len(self.levels) < int(60 / STEP):  # 1 min de histórico antes de disparar
            return None
        return statistics.median(db for _, db in self.levels)

    def poll(self) -> Moment | None:
        """Chamado periodicamente (em thread). Processa segmentos fechados novos."""
        segs = self.rec.segments()[:-1]
        new: list[tuple[float, float]] = []
        for p in segs[-3:]:
            if p.name in self.done:
                continue
            self.done.append(p.name)
            try:
                t0 = _seg_start(p)
            except ValueError:
                continue
            new += [(t0 + i * STEP, db) for i, db in enumerate(_levels(p))]
        if not new:
            return None
        base = self.baseline()
        self.levels.extend(new)
        if base is None:
            return None

        thr = base + self.s.audio_db
        run: list[tuple[float, float]] = []
        best: list[tuple[float, float]] = []
        for t, db in new:
            if db >= thr:
                run.append((t, db))
                if len(run) > len(best):
                    best = list(run)
            else:
                run = []
        self.last_delta = max((db for _, db in new), default=base) - base
        need = int(1.5 / STEP)  # pelo menos 1,5s acima do limite
        if len(best) < need or best[0][0] - self.last_end < self.s.cooldown:
            return None
        start, end = best[0][0], best[-1][0] + STEP
        self.last_end = end
        peak = max(db for _, db in best) - base
        return Moment(channel=self.ch, start=start, end=end, peak_ratio=peak, reaction_frac=0.0,
                      messages=[], source="audio")
