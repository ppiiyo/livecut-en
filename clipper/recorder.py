"""Grava cada live em segmentos de 6s (buffer circular em disco) e corta trechos."""
from __future__ import annotations

import asyncio
import logging
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from streamlink import Streamlink

from .settings import BUFFER_DIR, Channel, Settings

log = logging.getLogger("recorder")

SEG = 6  # segundos por segmento
FFMPEG = shutil.which("ffmpeg") or "ffmpeg"
STREAMLINK = str(Path(sys.executable).with_name("streamlink.exe"))
if not Path(STREAMLINK).exists():
    STREAMLINK = shutil.which("streamlink") or "streamlink"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _seg_start(p: Path) -> float:
    return datetime.strptime(p.stem, "%Y%m%d-%H%M%S").timestamp()


class Recorder:
    def __init__(self, ch: Channel, s: Settings):
        self.ch, self.s = ch, s
        self.dir = BUFFER_DIR / ch.key
        self.dir.mkdir(parents=True, exist_ok=True)
        self.live = False
        self.since: float | None = None
        self._procs: list[subprocess.Popen] = []
        self._fails = 0

    # ---------- descoberta da stream
    def _source(self) -> str | None:
        """URL que o streamlink deve abrir, ou None se offline."""
        session = Streamlink()
        streams = session.streams(self.ch.url)
        return self.ch.url if streams else None

    # ---------- loop principal
    async def run(self) -> None:
        while True:
            try:
                src = await asyncio.to_thread(self._source)
            except Exception as e:  # noqa: BLE001
                log.warning("[%s] erro ao checar live: %s", self.ch.name, e)
                src = None
            if not src:
                if self.live:
                    log.info("[%s] live encerrada", self.ch.name)
                self.live = False
                await asyncio.sleep(60)
                continue
            if not self._fails:
                log.info("[%s] AO VIVO - gravando buffer", self.ch.name)
            self.live, self.since = True, time.time()
            try:
                await asyncio.to_thread(self._record, src)
            except Exception as e:  # noqa: BLE001
                log.warning("[%s] gravação parou: %s", self.ch.name, e)
            self.live = False
            # a plataforma diz "ao vivo" mas o vídeo não vem (404/instável): espera cada vez mais
            if time.time() - self.since < 30:
                self._fails += 1
                wait = min(300, 15 * self._fails)
                if self._fails in (1, 5) or self._fails % 20 == 0:
                    log.warning("[%s] a transmissão cai logo ao abrir (live instável na plataforma); "
                                "tentando de novo em %ds", self.ch.name, wait)
                await asyncio.sleep(wait)
            else:
                self._fails = 0
                await asyncio.sleep(5)

    def _record(self, src: str) -> None:
        sl = subprocess.Popen(
            [STREAMLINK, "--stdout", "--loglevel", "error", "--hls-live-edge", "3",
             "--stream-segment-threads", "2", src, self.s.quality],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, creationflags=NO_WINDOW,
        )
        ff = subprocess.Popen(
            [FFMPEG, "-hide_banner", "-loglevel", "error", "-i", "pipe:0", "-map", "0:v:0", "-map", "0:a:0?",
             "-c", "copy", "-f", "segment", "-segment_time", str(SEG), "-reset_timestamps", "1",
             "-strftime", "1", str(self.dir / "%Y%m%d-%H%M%S.ts")],
            stdin=sl.stdout, stderr=subprocess.DEVNULL, creationflags=NO_WINDOW,
        )
        sl.stdout.close()  # type: ignore[union-attr]
        self._procs = [sl, ff]
        ff.wait()
        sl.kill()

    def stop(self) -> None:
        for p in self._procs:
            try:
                p.kill()
            except Exception:  # noqa: BLE001
                pass

    # ---------- buffer
    def segments(self) -> list[Path]:
        return sorted(self.dir.glob("*.ts"))

    def cleanup(self) -> None:
        limit = time.time() - self.s.buffer_minutes * 60
        segs = self.segments()
        for p in segs[:-1]:  # nunca apaga o segmento sendo escrito
            try:
                if _seg_start(p) < limit:
                    p.unlink()
            except (OSError, ValueError):
                pass

    def last_segment_time(self) -> float:
        segs = self.segments()
        return _seg_start(segs[-1]) if segs else 0.0

    def cut(self, t0: float, t1: float, out: Path) -> tuple[Path, float] | None:
        """Junta os segmentos que cobrem [t0, t1] em out (mp4). Retorna (arquivo, inicio_real)."""
        segs = self.segments()
        chosen: list[Path] = []
        for i, p in enumerate(segs):
            try:
                st = _seg_start(p)
            except ValueError:
                continue
            en = _seg_start(segs[i + 1]) if i + 1 < len(segs) else st + SEG
            if en > t0 and st < t1 and i + 1 < len(segs):  # ignora o segmento ainda aberto
                chosen.append(p)
        if not chosen:
            return None
        real_start = _seg_start(chosen[0])
        lst = out.with_suffix(".txt")
        lst.write_text("".join(f"file '{p.as_posix()}'\n" for p in chosen), encoding="utf-8")
        r = subprocess.run(
            [FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-f", "concat", "-safe", "0",
             "-i", str(lst), "-c", "copy", "-avoid_negative_ts", "make_zero", str(out)],
            capture_output=True, creationflags=NO_WINDOW,
        )
        lst.unlink(missing_ok=True)
        if r.returncode != 0 or not out.exists():
            log.error("[%s] falha no corte: %s", self.ch.name, r.stderr.decode(errors="ignore")[-400:])
            return None
        return out, real_start
