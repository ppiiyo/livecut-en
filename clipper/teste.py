"""Teste de ponta a ponta com qualquer canal ao vivo (grava ~75s e gera um clipe).

Uso:  python -m clipper.teste twitch:alanzoka:pt
"""
from __future__ import annotations

import asyncio
import logging
import sys
import threading
import time

from .chat import chat_task
from .detector import ChatDetector, Moment
from .main import _probe_duration
from .recorder import Recorder
from .settings import CLIPS_DIR, Channel, load
from .telegram import Telegram, clip_caption

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)-9s %(message)s", datefmt="%H:%M:%S")
for n in ("httpx", "websockets", "faster_whisper", "streamlink"):
    logging.getLogger(n).setLevel(logging.WARNING)
log = logging.getLogger("teste")

SECONDS = 75


async def run(spec: str) -> None:
    p = spec.split(":")
    ch = Channel(name=p[1], platform=p[0], slug=p[1].lower(), language=p[2] if len(p) > 2 else "pt")
    s = load()
    rec, det = Recorder(ch, s), ChatDetector(ch, s)
    src = await asyncio.to_thread(rec._source)
    if not src:
        sys.exit(f"{ch.slug} não está ao vivo")
    for f in rec.segments():
        f.unlink(missing_ok=True)
    threading.Thread(target=rec._record, args=(src,), daemon=True).start()
    chat = asyncio.create_task(chat_task(ch.platform, ch.slug, det.add))
    log.info("gravando %ss de %s...", SECONDS, ch.url)
    t_begin = time.time()
    await asyncio.sleep(SECONDS)
    rec.stop()
    chat.cancel()
    log.info("chat: %d mensagens em %ss", det.total_msgs, SECONDS)

    from .curator import curate
    from .render import render
    from .transcribe import transcribe

    work = CLIPS_DIR / "teste"
    work.mkdir(parents=True, exist_ok=True)
    now = time.time()
    m = Moment(ch, now - 30, now - 10, 0, 0, det.recent(t_begin), manual=True)
    res = rec.cut(t_begin, now, work / "bruto.mp4")
    assert res, "corte falhou"
    raw, raw_start = res
    dur = _probe_duration(raw)
    log.info("bruto: %.1fs", dur)

    t = time.time()
    words = transcribe(raw, ch.language)
    log.info("whisper: %d palavras em %.1fs -> %s", len(words), time.time() - t,
             " ".join(w.text for w in words[:25]))
    t = time.time()
    dec = curate(m, raw_start, dur, words)
    log.info("IA (%.1fs): nota %d, %.1f-%.1fs, gancho=%r, %d legendas, motivo=%s", time.time() - t, dec.score,
             dec.start, dec.end, dec.hook, len(dec.captions), dec.reason)
    t = time.time()
    out = render(raw, dec, ch, s.tiktok_handle, work / f"teste_{ch.slug}.mp4")
    log.info("render: %.1fs, %.1fMB -> %s", time.time() - t, out.stat().st_size / 1e6, out)

    tg = Telegram(s.telegram_token, s.telegram_chat_id)
    cap = clip_caption(ch.name, dec.score, dec.reason, dec.hook, dec.post_caption, dec.hashtags, dec.ai_ok, True)
    await tg.send_clip(out, "🧪 TESTE\n" + cap, 0, dec.end - dec.start)
    log.info("enviado ao Telegram ✅")


if __name__ == "__main__":
    asyncio.run(run(sys.argv[1] if len(sys.argv) > 1 else "twitch:alanzoka:pt"))
