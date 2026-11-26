"""Orquestrador: monitora canais, detecta momentos, corta, edita e envia ao Telegram.

Uso:
    python -m clipper.main                       # canais do config.toml
    python -m clipper.main --canal twitch:xqc:en # testar com qualquer canal ao vivo
"""
from __future__ import annotations

import argparse
import html
import re
import asyncio
import json
import logging
import os
import shutil
import subprocess
import sys
import time
from collections import deque
from dataclasses import asdict, replace
from datetime import datetime
from pathlib import Path

import cv2

from . import db
from .audio_detector import AudioDetector
from .facecam import FaceRefs, FacecamTracker, candidates, crop_rect, locate_in_clip
from .chat import chat_task
from .detector import ChatDetector, Moment
from .recorder import Recorder
from .settings import BUFFER_DIR, CLIPS_DIR, DATA_DIR, ROOT, Channel, Settings, _default_detection, load
from .telegram import Telegram, clip_caption

log = logging.getLogger("main")


def fixed_tags(streamer: str) -> list[str]:
    """TikTok aceita 5 hashtags: streamer, gta, gta6, fyp, foryou (nessa ordem)."""
    return ["".join(c for c in streamer.lower() if c.isalnum()), "gta6", "gta", "fyp", "shorts"]



def _kill_orphan_recorders() -> None:
    """Se o programa caiu/foi fechado, o streamlink+ffmpeg da execução anterior podem
    continuar gravando no buffer. Na partida ainda não gravamos nada, então qualquer
    gravador apontando para as nossas pastas é órfão e pode ser encerrado."""
    if sys.platform != "win32":
        return
    ps = ("Get-CimInstance Win32_Process -Filter \"name='ffmpeg.exe' or name='streamlink.exe' or "
          "name='python.exe'\" | ForEach-Object { \"$($_.ProcessId)`t$($_.CommandLine)\" }")
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True,
                             text=True, timeout=30, creationflags=subprocess.CREATE_NO_WINDOW).stdout
    except Exception as e:  # noqa: BLE001
        log.warning("não consegui procurar gravadores antigos: %s", e)
        return
    venv_sl = str(ROOT / ".venv" / "Scripts" / "streamlink").lower()
    buf = str(BUFFER_DIR).lower().replace("/", "\\")
    killed = 0
    for line in out.splitlines():
        pid, _, cmd = line.partition("	")
        c = cmd.lower().replace("/", "\\")
        if pid.strip().isdigit() and int(pid) != os.getpid() and (buf in c or venv_sl in c):
            subprocess.run(["taskkill", "/F", "/T", "/PID", pid.strip()], capture_output=True,
                           creationflags=subprocess.CREATE_NO_WINDOW)
            killed += 1
    if killed:
        log.info("encerrei %d gravador(es) que ficaram abertos da execução anterior", killed)
        time.sleep(1)

# fala do streamer que indica sorteio/propaganda (precisa aparecer 2+ vezes no trecho)
SPOKEN_JUNK_RE = re.compile(
    r"sorte(?:io|ar|ando|ado|ada|ados)|sortei|giveaway|ganhador|ganhadora|vencedor|pr[eê]mio|premiad|"
    r"ganhando|ganhou o|cupom|c[oó]digo promocional|link na bio|"
    r"patrocin|publi\b|\bpix\b|se inscrev|inscreva|resgat|digit(?:a|em|e) (?:no|aí no) chat|"
    r"\bwinner\b|\bsubscrib\w*|\buse code\b|\bpromo code\b|\bdiscount code\b|\bmerch\b|\blink in bio\b|\bhit the bell\b|\bsponsored\b",
    re.IGNORECASE,
)

class App:
    def __init__(self, s: Settings):
        self.s = s
        self.tg = Telegram(s.telegram_token, s.telegram_chat_id)
        self.tg.on_command = self.on_command
        self.tg.on_button = self.on_button
        self.recorders = {c.key: Recorder(c, s) for c in s.channels}
        self.detectors = {c.key: ChatDetector(c, s) for c in s.channels}
        self.audio = {c.key: AudioDetector(c, s, self.recorders[c.key]) for c in s.channels}
        self.refs = {c.key: FaceRefs(c.slug) for c in s.channels}  # fotos em rostos/<canal>/
        self.facecams = {c.key: FacecamTracker(self.refs[c.key]) for c in s.channels}
        self.cam_choices: dict[int, tuple] = {}  # correções de câmera em andamento
        self.queue: asyncio.Queue = asyncio.Queue()
        self.send_queue: asyncio.Queue = asyncio.Queue()
        self.preview_queue: asyncio.Queue = asyncio.Queue()
        self.pending: dict[int, tuple] = {}  # trechos esperando sua aprovação (aprovacao_manual)
        self.kick = None  # KickChatHub (chat oficial da Kick), criado sob demanda
        self.last_window: dict[str, dict] = {}
        self.last_preview: dict[str, float] = {}
        self.clip_status: dict[str, dict] = {}
        self.chat_warned: dict[str, float] = {}
        self.ai_calls: deque[float] = deque()  # horários das chamadas à IA (limite por hora)
        self.ai_warned = 0.0
        self.processed = 0

    # ------------------------------------------------------------------ loops
    async def run(self) -> None:
        # segmentos de execuções anteriores não servem mais (o buffer é só dos últimos minutos)
        _kill_orphan_recorders()
        if BUFFER_DIR.exists():
            mine = {r.dir for r in self.recorders.values()}
            for old in BUFFER_DIR.iterdir():
                if old in mine:  # a pasta do gravador fica, só os segmentos antigos saem
                    for f in old.iterdir():
                        try:
                            f.unlink(missing_ok=True)
                        except OSError:  # ainda preso por algum processo: o buffer descarta sozinho depois
                            pass
                elif old.is_dir():  # canais de teste que não estão mais no config
                    shutil.rmtree(old, ignore_errors=True)
        freed = self._purge_old_clips()
        log.info("disco: %.1f GB livres%s", self._free_gb(),
                 f" · {freed / 1e6:.0f} MB de clipes antigos apagados" if freed else "")
        tasks = [asyncio.create_task(self.tg.poll()), asyncio.create_task(self.worker()),
                 asyncio.create_task(self.sender()), asyncio.create_task(self.preview_sender()), asyncio.create_task(self.housekeeping()),
                 asyncio.create_task(self.facecam_loop())]
        for ch in self.s.channels:
            det = self.detectors[ch.key]
            tasks.append(asyncio.create_task(self.recorders[ch.key].run()))
            rec = self.recorders[ch.key]
            if ch.detection in ("chat", "ambos"):
                if ch.chat_youtube or ch.platform == "youtube":
                    # YouTube entrega o chat em lotes: o detector olha uma janela atrasada do mesmo tanto
                    from .youtube import youtube_chat
                    det.lag = 15.0
                    tasks.append(asyncio.create_task(youtube_chat(
                        ch.chat_youtube or ch.slug, det.add, lambda r=rec: r.live,
                        lambda w, d=det: setattr(d, "lag", w + 5))))
                elif ch.platform == "kick":
                    if self.kick is None:
                        from .kick_official import KickChatHub
                        self.kick = KickChatHub()
                        tasks.append(asyncio.create_task(self.kick.run()))
                    self.kick.register(ch.slug, det.add)
                else:
                    tasks.append(asyncio.create_task(
                        chat_task(ch.platform, ch.slug, det.add, lambda r=rec: r.live)))
                tasks.append(asyncio.create_task(self.detect_loop(ch)))
            if ch.detection in ("audio", "ambos"):
                tasks.append(asyncio.create_task(self.audio_loop(ch)))
            if ch.platform == "twitch":
                from .twitch_clips import clip_watch
                self.clip_status[ch.key] = {}
                tasks.append(asyncio.create_task(clip_watch(
                    ch.slug, lambda r=rec: r.live, lambda *a, c=ch: self._on_clip_rain(c, *a),
                    self.s.clips_window, self.s.clips_min, self.s.clips_mult, self.clip_status[ch.key])))
        names = ", ".join(f"{c.name} ({c.platform})" for c in self.s.channels)
        await self.tg.send_text(f"🤖 <b>Clipper online</b>\nMonitoring: {names}\nCommands: /status /clip /saldo /ajuda")
        log.info("Monitorando: %s", names)
        try:
            await asyncio.gather(*tasks)
        finally:
            for r in self.recorders.values():
                r.stop()

    async def _on_clip_rain(self, ch: Channel, n: int, normal: float, t0: float, t1: float,
                            titles: list[str]) -> None:
        """Muitos viewers clipando ao mesmo tempo: sinal forte, vira corte direto (sem confirmar no áudio)."""
        if not self.recorders[ch.key].live:
            return
        log.info("[%s] 🎬 momento detectado: chuva de clipes (%d clipes, normal %.1f)", ch.name, n, normal)
        msgs = self.detectors[ch.key].recent(t0 - 20)
        # títulos que os viewers deram aos clipes: ótimo contexto para a IA
        msgs += [(t1, "📎clipe", t) for t in titles[:40] if t.strip()]
        await self.capture(Moment(ch, t0, t1, float(n), normal, msgs, source="clips"))

    async def detect_loop(self, ch: Channel) -> None:
        det, rec = self.detectors[ch.key], self.recorders[ch.key]
        while True:
            await asyncio.sleep(1)
            m = det.tick()
            if m and rec.live:
                log.info("[%s] 🔥 momento detectado: chat %.1fx, reação %.0f%%",
                         ch.name, m.peak_ratio, m.reaction_frac * 100)
                asyncio.create_task(self.capture(m))

    async def audio_loop(self, ch: Channel) -> None:
        aud, rec = self.audio[ch.key], self.recorders[ch.key]
        while True:
            await asyncio.sleep(3)
            if not rec.live:
                continue
            try:
                m = await asyncio.to_thread(aud.poll)
            except Exception as e:  # noqa: BLE001
                log.warning("[%s] detector de áudio: %s", ch.name, e)
                continue
            if m:
                log.info("[%s] 🔊 momento detectado pelo áudio: +%.0f dB acima do normal", ch.name, m.peak_ratio)
                asyncio.create_task(self._audio_confirm(ch, m))

    def _chat_dead(self, ch: Channel) -> bool:
        """Live rolando há 5+ min e nenhuma mensagem do chat há 5+ min = o chat parou de chegar
        (ex.: limite do ngrok, inscrição da Kick caiu). Avisa no Telegram 1x por hora."""
        rec, det = self.recorders[ch.key], self.detectors[ch.key]
        now = time.time()
        dead = rec.live and rec.since and now - rec.since > 300 and now - det.last_msg_at > 300
        if dead and now - self.chat_warned.get(ch.key, 0) > 3600:
            self.chat_warned[ch.key] = now
            log.warning("[%s] o chat não está chegando: usando só o áudio para detectar", ch.name)
            asyncio.create_task(self.tg.send_text(
                f"⚠️ <b>{ch.name}</b>: o chat parou de chegar (na Kick, geralmente é o limite do ngrok). "
                "Enquanto isso, os cortes desse canal saem só pelo áudio."))
        return bool(dead)

    async def _audio_confirm(self, ch: Channel, m: Moment) -> None:
        """Grito sozinho gera muito corte sem contexto. Em canais com chat, só vale se o chat
        reagir junto (o chat reage 5-15s depois) ou se o grito for muito forte."""
        if ch.detection != "ambos" or m.peak_ratio >= self.s.audio_alone_db:
            await self.capture(m)
            return
        if self._chat_dead(ch):  # chat não está chegando: sem como confirmar, vale só o áudio
            await self.capture(m)
            return
        det, best_r, best_q = self.detectors[ch.key], 0.0, 0.0
        if det.lag > 1:  # chat chega atrasado (YouTube em lotes): espera ele alcançar o grito
            await asyncio.sleep(det.lag)
        for _ in range(8):  # ~16s olhando o chat
            _, ratio, react, _ = det.stats()
            best_r, best_q = max(best_r, ratio), max(best_q, react)
            if best_r >= 1.5 or (best_r >= 1.2 and best_q >= 0.3):
                log.info("[%s] chat confirmou o grito (%.1fx, reação %.0f%%)", ch.name, best_r, best_q * 100)
                await self.capture(m)
                return
            await asyncio.sleep(2)
        log.info("[%s] grito ignorado: o chat não reagiu (%.1fx, reação %.0f%%)", ch.name, best_r, best_q * 100)

    async def facecam_loop(self) -> None:
        """Olha quadros de cada live para aprender onde fica a webcam do streamer.
        Até ficar pronto: uma amostra a cada ~10s (aprende em ~80s). Depois: a cada 30s."""
        last: dict[str, float] = {}
        seen_seg: dict[str, str] = {}
        while True:
            now = time.time()
            for ch in self.s.channels:
                rec, tr = self.recorders[ch.key], self.facecams[ch.key]
                if ch.layout != "auto" or not rec.live:
                    continue
                if now - last.get(ch.key, 0) < (10 if not tr.ready() else 30):
                    continue
                segs = rec.segments()
                if len(segs) < 2 or segs[-2].name == seen_seg.get(ch.key):
                    continue
                try:
                    was_ready = tr.ready()
                    await asyncio.to_thread(tr.add_segment, segs[-2])
                    last[ch.key], seen_seg[ch.key] = now, segs[-2].name
                    if tr.ready() and not was_ready:
                        log.info("[%s] 📷 %s %s", ch.name, tr.status(), tr.position() or "")
                except Exception as e:  # noqa: BLE001
                    log.debug("[%s] amostra de câmera falhou: %s", ch.name, e)
            await asyncio.sleep(2)

    def _purge_old_clips(self) -> int:
        """Apaga pastas de clipes mais antigas que dias_guardar_clipes (o vídeo continua no Telegram)."""
        limit = time.time() - self.s.keep_days * 86400
        freed = 0
        for work in CLIPS_DIR.glob("*/*"):
            try:
                files = [f for f in work.iterdir() if f.is_file()] if work.is_dir() else []
                if files and max(f.stat().st_mtime for f in files) < limit:
                    freed += sum(f.stat().st_size for f in files)
                    shutil.rmtree(work, ignore_errors=True)
            except OSError:
                pass
        for day in CLIPS_DIR.glob("*"):
            if day.is_dir() and not any(day.iterdir()):
                day.rmdir()
        return freed

    def _ai_blocked(self, manual: bool, n_words: int) -> str | None:
        """Travas de gasto. Retorna o motivo para NÃO chamar a IA, ou None."""
        if not manual and n_words < self.s.min_words:
            return f"só {n_words} palavras faladas"
        now = time.time()
        while self.ai_calls and now - self.ai_calls[0] > 3600:
            self.ai_calls.popleft()
        spent = db.costs()["day"]
        reason = None
        if spent >= self.s.daily_budget:
            reason = f"orçamento diário atingido (US$ {spent:.2f} de {self.s.daily_budget:.2f} nas últimas 24h)"
        elif not manual and len(self.ai_calls) >= self.s.max_per_hour:
            reason = f"limite de {self.s.max_per_hour} análises por hora atingido"
        if reason and now - self.ai_warned > 3600:
            self.ai_warned = now
            asyncio.get_running_loop().create_task(self.tg.send_text(
                f"🛑 <b>IA pausada</b>: {reason}. Momentos novos estão sendo ignorados. "
                "Ajuste em config.toml → [ia] se quiser."))
        return reason

    def _free_gb(self) -> float:
        return shutil.disk_usage(DATA_DIR).free / 1e9

    async def housekeeping(self) -> None:
        n = 0
        warned = 0.0
        while True:
            for r in self.recorders.values():
                await asyncio.to_thread(r.cleanup)
            if n % 20 == 0:  # a cada ~10 min
                freed = await asyncio.to_thread(self._purge_old_clips)
                if freed:
                    log.info("limpeza: %.0f MB de clipes antigos apagados", freed / 1e6)
                free = self._free_gb()
                if free < 5 and time.time() - warned > 3600:
                    warned = time.time()
                    await self.tg.send_text(f"💾 <b>Disco quase cheio</b>: só {free:.1f} GB livres no PC. "
                                            "A gravação das lives pode falhar. Libere espaço no disco da pasta de dados.")
                # apaga brutos com mais de 6h (não dá mais para corrigir)
                limit = time.time() - 6 * 3600
                for raw in CLIPS_DIR.glob("*/*/bruto.mp4"):
                    try:
                        if raw.stat().st_mtime < limit:
                            raw.unlink()
                    except OSError:
                        pass
            if n % 2 == 0:  # a cada ~1 min: resumo da atividade
                for ch in self.s.channels:
                    if not self.recorders[ch.key].live:
                        continue
                    if ch.detection in ("chat", "ambos"):
                        msgs, ratio, react, base = self.detectors[ch.key].stats()
                        log.info("[%s] chat: %d msgs/%ds (normal %.1f/s) · %.1fx · reação %.0f%%",
                                 ch.name, msgs, self.s.window, base, ratio, react * 100)
                    cs = self.clip_status.get(ch.key)
                    if cs:
                        log.info("[%s] clipes: %d numa janela de %ds de 3 min atrás (normal %.1f; dispara em %.0f)", ch.name,
                                 cs["recent"], self.s.clips_window, cs["normal"],
                                 max(self.s.clips_min, self.s.clips_mult * cs["normal"]))
                    if ch.detection in ("audio", "ambos"):
                        aud = self.audio[ch.key]
                        b = aud.baseline()
                        log.info("[%s] áudio: pico recente +%.1f dB (normal %s dB, dispara em +%.0f)",
                                 ch.name, aud.last_delta, f"{b:.0f}" if b is not None else "calibrando",
                                 self.s.audio_db)
            n += 1
            await asyncio.sleep(30)

    # ------------------------------------------------------------ pipeline
    async def capture(self, m: Moment) -> None:
        """Espera o pós-pico entrar no buffer e corta o bruto (rápido, sem reencode)."""
        rec = self.recorders[m.channel.key]
        t0, t1 = m.start - self.s.pre_roll, m.end + self.s.post_roll
        # chat e áudio disparam várias vezes no mesmo lance: um lance = um corte só.
        # Se o corte anterior ainda está gravando, estica ele; se já fechou, só aceita
        # um corte novo que divida no máximo 15s com o anterior (senão é o mesmo vídeo).
        last = self.last_window.get(m.channel.key)
        if not m.manual and last and t0 < last["t1"] - 15:
            if last["open"] and t1 - last["t0"] <= 180:
                last["t1"] = max(last["t1"], t1)
                log.info("[%s] novo pico no mesmo lance (%s): estiquei o corte atual", m.channel.name, m.source)
            else:
                log.info("[%s] momento já coberto pelo clipe anterior (%s), ignorando", m.channel.name, m.source)
            return
        gap = self.s.preview_gap
        if not m.manual and m.source != "clips" and gap and time.time() - self.last_preview.get(m.channel.key, 0) < gap:
            log.info("[%s] momento ignorado: prévia desse canal há menos de %ds", m.channel.name, gap)
            return
        self.last_preview[m.channel.key] = time.time()
        win = {"t0": t0, "t1": t1, "open": True}
        self.last_window[m.channel.key] = win
        started = time.time()
        try:
            while rec.last_segment_time() < win["t1"] and time.time() < started + 90 + (win["t1"] - t1):
                await asyncio.sleep(2)
        finally:
            win["open"] = False
        t1 = win["t1"]
        if rec.last_segment_time() < m.end:  # live travou/caiu: o momento nem chegou a ser gravado
            log.warning("[%s] buffer não cobre o momento (live travada?), ignorando", m.channel.name)
            return
        clip_id = db.new_clip(m.channel.name, m.manual)
        work = CLIPS_DIR / datetime.now().strftime("%Y-%m-%d") / f"{clip_id:04d}_{m.channel.slug}"
        work.mkdir(parents=True, exist_ok=True)
        res = await asyncio.to_thread(rec.cut, t0, t1, work / "bruto.mp4")
        if not res:
            db.update(clip_id, status="erro_corte")
            log.error("[%s] não consegui cortar o trecho (buffer vazio?)", m.channel.name)
            return
        if self.s.manual_approval and not m.manual:  # você decide antes de gastar IA
            self.pending[clip_id] = (m, res[0], res[1], work)
            db.update(clip_id, status="aguardando_aprovacao", path=str(work / "bruto.mp4"))
            await self.preview_queue.put(clip_id)
            return
        await self.queue.put((clip_id, m, res[0], res[1], work))

    async def preview_sender(self) -> None:
        """Manda a prévia leve (480p) de cada trecho detectado, com os botões Analisar/Descartar."""
        while True:
            clip_id = await self.preview_queue.get()
            item = self.pending.get(clip_id)
            if not item:
                continue
            m, raw, raw_start, work = item
            prev = work / "previa.mp4"
            try:
                # transcreve já aqui (Whisper local, sem custo) para filtrar lixo e mostrar a fala
                from .transcribe import Word, transcribe
                words = await asyncio.to_thread(transcribe, raw, m.channel.language)
                (work / "words.json").write_text(json.dumps([asdict(w) for w in words]), encoding="utf-8")
                text = " ".join(w.text.strip() for w in words)
                junk = len(SPOKEN_JUNK_RE.findall(text))
                why_skip = (f"o streamer quase não falou ({len(words)} palavras)" if len(words) < self.s.min_words_preview
                            else "fala de sorteio/propaganda" if junk >= 2 else None)
                if why_skip:
                    log.info("[%s] #%d prévia descartada sozinha: %s", m.channel.name, clip_id, why_skip)
                    self.pending.pop(clip_id, None)
                    db.update(clip_id, status="descartado_auto", reason=why_skip)
                    shutil.rmtree(work, ignore_errors=True)
                    continue
                peak_t = m.start - raw_start
                near = [w.text.strip() for w in words if peak_t - 20 <= w.start <= peak_t + 25]
                said = " ".join(near or [w.text.strip() for w in words])
                said = (said[:260] + "…") if len(said) > 260 else said
                await asyncio.to_thread(_make_preview, raw, prev)
                if m.source == "clips":
                    why = f"🎬 chuva de clipes ({m.peak_ratio:.0f} clipes; normal {m.reaction_frac:.1f})"
                elif m.source == "audio":
                    why = f"🔊 pico de áudio +{m.peak_ratio:.0f} dB"
                else:
                    why = f"🔥 chat {m.peak_ratio:.1f}x · reação {m.reaction_frac:.0%}"
                peak = max(0, m.start - raw_start)
                await self.tg.send_preview(prev, (
                    f"👀 <b>{m.channel.name}</b> · {why}\n"
                    f"O momento começa em ~{int(peak) // 60}:{int(peak) % 60:02d} do vídeo.\n"
                    f"💬 <i>“{html.escape(said)}”</i>\n"
                    f"<i>Analyzing costs ~$0.04. Discarding is free.</i>"), clip_id)
                log.info("[%s] #%d prévia enviada, aguardando sua aprovação", m.channel.name, clip_id)
            except Exception as e:  # noqa: BLE001
                log.error("[%s] #%d prévia falhou: %s", m.channel.name, clip_id, e)
            finally:
                prev.unlink(missing_ok=True)

    async def worker(self) -> None:
        # imports pesados só aqui (Whisper/CUDA)
        from .curator import curate
        from .render import render
        from .transcribe import transcribe

        while True:
            clip_id, m, raw, raw_start, work = await self.queue.get()
            ch = m.channel
            try:
                dur = await asyncio.to_thread(_probe_duration, raw)
                log.info("[%s] #%d transcrevendo %.0fs...", ch.name, clip_id, dur)
                wf = work / "words.json"
                if wf.exists():
                    from .transcribe import Word
                    words = [Word(**w) for w in json.loads(wf.read_text(encoding="utf-8"))]
                else:
                    words = await asyncio.to_thread(transcribe, raw, ch.language)
                block = self._ai_blocked(m.manual, len(words))
                if block:
                    log.info("[%s] #%d sem análise da IA: %s", ch.name, clip_id, block)
                    db.update(clip_id, status="sem_ia", reason=block)
                    shutil.rmtree(work, ignore_errors=True)
                    continue
                self.ai_calls.append(time.time())
                log.info("[%s] #%d curadoria IA...", ch.name, clip_id)
                dec = await asyncio.to_thread(curate, m, raw_start, dur, words)
                ok = m.manual or (dec.approved and dec.score >= self.s.min_score)
                db.update(clip_id, score=dec.score, hook=dec.hook, reason=dec.reason,
                          caption=dec.post_caption, cost=dec.cost_usd)
                log.info("[%s] #%d nota %d (%s) - %s", ch.name, clip_id, dec.score,
                         "aprovado" if ok else "reprovado", dec.reason)
                if not ok and not self.s.send_rejected:
                    db.update(clip_id, status="reprovado_ia")
                    shutil.rmtree(work, ignore_errors=True)
                    continue
                out = work / f"{clip_id:04d}_{ch.slug}.mp4"
                cam = await asyncio.to_thread(self._camera_for, ch, raw, dec)
                await asyncio.to_thread(render, raw, dec, ch, self.s.tiktok_handle, out, cam,
                                        self.s.caption_style, self.s.hook_secs, self._news())
                cap = clip_caption(ch.name, dec.score, dec.reason, dec.hook, dec.post_caption,
                                   fixed_tags(ch.name), dec.ai_ok, ok, cost=dec.cost_usd)
                # guarda o necessário para refazer o vídeo se a câmera vier errada
                (work / "job.json").write_text(json.dumps(
                    {"channel": ch.key, "decision": asdict(dec), "caption": cap, "ok": ok}), encoding="utf-8")
                db.update(clip_id, status="na_fila_envio", path=str(out))
                log.info("[%s] #%d pronto: %s (subindo pro Telegram...)", ch.name, clip_id, out.name)
                await self.send_queue.put((clip_id, ch, out, cap, dec.end - dec.start, ok))
            except Exception as e:  # noqa: BLE001
                log.exception("[%s] #%d falhou: %s", ch.name, clip_id, e)
                db.update(clip_id, status="erro")
                await self.tg.send_text(f"⚠️ Clipe #{clip_id} de {ch.name} falhou: {html.escape(str(e))[:300]}")
            finally:
                self.queue.task_done()

    async def sender(self) -> None:
        """Sobe os vídeos pro Telegram um por vez, sem travar o processamento."""
        while True:
            clip_id, ch, out, cap, dur, ok = await self.send_queue.get()
            try:
                t = time.time()
                await self.tg.send_clip(out, cap, clip_id, dur)
                db.update(clip_id, status="enviado" if ok else "reprovado_enviado")
                self.processed += 1
                log.info("[%s] #%d ✅ enviado ao Telegram (%.0fs)", ch.name, clip_id, time.time() - t)
            except Exception as e:  # noqa: BLE001
                log.error("[%s] #%d envio falhou: %s (arquivo salvo em %s)", ch.name, clip_id, e, out)
                db.update(clip_id, status="erro_envio")
            finally:
                self.send_queue.task_done()

    def _camera_for(self, ch: Channel, raw: Path, dec) -> list[float] | None:
        """Posição da câmera para este clipe: correção manual > rosto reconhecido no clipe > aprendizado."""
        tr = self.facecams[ch.key]
        if tr.override or tr.override_none:
            return tr.override
        if ch.layout == "auto" and self.refs[ch.key]:
            try:
                rect = locate_in_clip(raw, dec.start, dec.end, self.refs[ch.key])
                if rect:
                    return rect
            except Exception as e:  # noqa: BLE001
                log.warning("[%s] reconhecimento facial falhou: %s", ch.name, e)
        return tr.position()

    def _news(self) -> dict | None:
        if self.s.video_layout != "noticia":
            return None
        return {"theme": self.s.news_theme, "position": self.s.news_position, "full": self.s.news_full}

    def _load_job(self, clip_id: int):
        from .curator import Caption, Decision
        row = db.get(clip_id)
        if not row or not row.get("path"):
            return None
        work = Path(row["path"]).parent
        jf, raw = work / "job.json", work / "bruto.mp4"
        if not jf.exists() or not raw.exists():
            return None
        j = json.loads(jf.read_text(encoding="utf-8"))
        d = j["decision"]
        d["captions"] = [Caption(**c) for c in d["captions"]]
        ch = next((c for c in self.s.channels if c.key == j["channel"]), None)
        if not ch:
            return None
        return {"work": work, "raw": raw, "dec": Decision(**d), "ch": ch, "caption": j["caption"], "ok": j["ok"]}

    # ------------------------------------------------------------ telegram
    async def on_button(self, action: str, args: list[str]) -> str:
        clip_id = int(args[0]) if args and args[0].isdigit() else 0
        if action in ("posted", "discard"):
            db.update(clip_id, status="postado" if action == "posted" else "descartado")
            row = db.get(clip_id)
            if row and row.get("path"):  # bruto não é mais necessário
                (Path(row["path"]).parent / "bruto.mp4").unlink(missing_ok=True)
            return "✅ Marcado como postado" if action == "posted" else "🗑 Descartado"

        if action in ("ia", "iafull", "skip"):
            item = self.pending.pop(clip_id, None)
            if not item or not item[1].exists():
                return "Esse trecho expirou (o clipador reiniciou ou passou de 6h)."
            if action == "skip":
                db.update(clip_id, status="descartado_previa")
                shutil.rmtree(item[3], ignore_errors=True)
                return "🗑 Descartado (sem gastar IA)"
            m, raw, raw_start, work = item
            # aprovado por você: a IA só escolhe o corte e faz as legendas (não reprova)
            await self.queue.put((clip_id, replace(m, manual=True, keep_all=action == "iafull"), raw, raw_start, work))
            what = "🎬 Trecho inteiro, IA só legenda" if action == "iafull" else "🤖 Na IA"
            return f"{what}... o vídeo chega em ~1-2 min (fila: {self.queue.qsize()})"

        if action == "cam":
            job = self._load_job(clip_id)
            if not job:
                return "Esse clipe é antigo demais para corrigir (o trecho bruto já foi apagado)."
            dec = job["dec"]
            annotated, base, boxes = await asyncio.to_thread(candidates, job["raw"], dec.start, dec.end)
            if annotated is None:
                return "Não consegui ler o vídeo desse clipe."
            self.cam_choices[clip_id] = (base, boxes)
            ok, jpg = cv2.imencode(".jpg", annotated)
            row = [{"text": f"{i}", "callback_data": f"camset:{clip_id}:{i - 1}"} for i in range(1, len(boxes) + 1)]
            markup = {"inline_keyboard": ([row] if row else []) + [
                [{"text": "🖼 Sem câmera (vídeo inteiro)", "callback_data": f"camset:{clip_id}:none"}],
                [{"text": "↩️ Cancelar", "callback_data": f"camset:{clip_id}:cancel"}],
            ]}
            msg = (f"📷 <b>{job['ch'].name}</b>: qual é a câmera do streamer?"
                   if boxes else f"📷 <b>{job['ch'].name}</b>: não encontrei rostos neste clipe.")
            await self.tg.send_photo(jpg.tobytes(), msg, markup)
            return "📷 Escolha a câmera certa na foto abaixo"

        if action == "camset":
            choice = args[1] if len(args) > 1 else "cancel"
            if choice == "cancel":
                self.cam_choices.pop(clip_id, None)
                return "Cancelado"
            job = self._load_job(clip_id)
            base, boxes = self.cam_choices.pop(clip_id, (None, []))
            if not job:
                return "Não encontrei mais esse clipe."
            ch = job["ch"]
            rect = None
            if choice != "none":
                i = int(choice)
                if i >= len(boxes):
                    return "Opção inválida, toque em 📷 Câmera errada de novo."
                rect = crop_rect(boxes[i])
                if base is not None:  # aprende o rosto do streamer para os próximos clipes
                    await asyncio.to_thread(self.refs[ch.key].add_from_frame, base, boxes[i])
            self.facecams[ch.key].set_override(rect)
            asyncio.create_task(self._rerender(clip_id, job, rect))
            return "✅ Corrigindo e reenviando o vídeo..."
        return "ok"

    async def _rerender(self, clip_id: int, job: dict, rect: list[float] | None,
                        label: str = "♻️ <b>Câmera corrigida</b>") -> None:
        ch, dec = job["ch"], job["dec"]
        out = job["work"] / f"{clip_id:04d}_{ch.slug}_corrigido.mp4"
        try:
            from .render import render
            ch_r = replace(ch, layout="fundo") if rect is None else replace(ch, layout="auto", facecam=None)
            await asyncio.to_thread(render, job["raw"], dec, ch_r, self.s.tiktok_handle, out, rect,
                                    self.s.caption_style, self.s.hook_secs, self._news())
            db.update(clip_id, path=str(out))
            log.info("[%s] #%d câmera corrigida, reenviando", ch.name, clip_id)
            await self.send_queue.put((clip_id, ch, out, label + "\n" + job["caption"],
                                       dec.end - dec.start, job["ok"]))
        except Exception as e:  # noqa: BLE001
            log.exception("[%s] #%d correção falhou: %s", ch.name, clip_id, e)
            await self.tg.send_text(f"⚠️ Não consegui refazer o clipe #{clip_id}: {html.escape(str(e))[:300]}")

    def _cost_text(self) -> str:
        c = db.costs()
        lines = ["💰 <b>Créditos da IA (Anthropic)</b>",
                 f"Últimas 24h: US$ {c['day']:.2f} em {c['n_day']} análises"
                 + (f" ({c['sent_day']} clipes enviados)" if c['sent_day'] else ""),
                 f"Média por análise: US$ {c['avg']:.3f}",
                 f"Total desde o início: US$ {c['total']:.2f}"]
        if c["balance"] is not None:
            b = c["balance"]
            left = f" (~{int(b / c['avg'])} análises)" if c["avg"] > 0 and b > 0 else ""
            lines.append(f"Saldo estimado: <b>US$ {b:.2f}</b>{left}" + (" ⚠️ recarregue!" if b < 2 else ""))
        else:
            lines.append("Saldo: informe com /saldo 25.00 (valor do Console da Anthropic)")
        return "\n".join(lines)

    async def on_command(self, cmd: str, args: list[str]) -> str | None:
        if cmd in ("start", "ajuda", "help"):
            return ("<b>Comandos</b>\n/status: canais ao vivo e atividade do chat\n"
                    "/clip &lt;nome&gt;: corta agora os últimos ~60s do canal (ex: /clip kai)\n"
                    "/refazer 25: refaz o vídeo do clipe 25 (câmera/legenda) sem gastar IA\n"
                    "/saldo: gastos com a IA e saldo estimado\n"
                    "/saldo 25.00: informa o saldo atual do Console da Anthropic\n"
                    "/ajuda: esta mensagem")
        if cmd == "status":
            lines = ["<b>Status</b>"]
            for ch in self.s.channels:
                rec, det = self.recorders[ch.key], self.detectors[ch.key]
                live = "🔴 AO VIVO" if rec.live else "⚫ offline"
                if rec.live and ch.layout == "auto":
                    live += f" · 📷 {self.facecams[ch.key].status()}"
                if ch.detection == "audio":
                    lines.append(f"{live} <b>{ch.name}</b>: áudio, pico recente +{self.audio[ch.key].last_delta:.0f} dB")
                else:
                    n, ratio, react, base = det.stats()
                    cs = self.clip_status.get(ch.key) or {}
                    lines.append(f"{live} <b>{ch.name}</b>: {n} msgs/{self.s.window}s · {ratio:.1f}x · "
                                 f"reação {react:.0%}"
                                 + (f" · 🎬 {cs['recent']} clipes/{self.s.clips_window}s" if "recent" in cs else ""))
            c = db.today_counts()
            lines.append(f"\nÚltimas 24h: {c.get('enviado', 0)} enviados · {c.get('postado', 0)} postados · "
                         f"{c.get('reprovado_ia', 0)} reprovados pela IA")
            lines.append(f"Na fila: {self.queue.qsize()} processando · {self.send_queue.qsize()} subindo"
                         + (f" · {len(self.pending)} esperando sua aprovação" if self.pending else ""))
            lines.append(f"💾 Disco: {self._free_gb():.1f} GB livres · clipes guardados por {self.s.keep_days:g} dias")
            lines.append("\n" + self._cost_text())
            return "\n".join(lines)
        if cmd in ("saldo", "custo", "creditos"):
            if args:
                try:
                    value = float(args[0].replace("$", "").replace(",", "."))
                except ValueError:
                    return "Use assim: /saldo 25.00 (o valor que aparece no Console da Anthropic)"
                db.set_balance(value)
                return f"✅ Saldo registrado: US$ {value:.2f}. Vou descontando o gasto de cada clipe.\n\n" + self._cost_text()
            return self._cost_text()
        if cmd == "refazer":
            if not args or not args[0].lstrip("#").isdigit():
                return "Use /refazer 25 (o número do clipe). Refaz o vídeo sem gastar IA."
            clip_id = int(args[0].lstrip("#"))
            job = self._load_job(clip_id)
            if not job:
                return (f"Não dá para refazer o #{clip_id}: o trecho bruto já foi apagado "
                        "(clipe marcado como postado/descartado ou com mais de 6h).")
            rect = await asyncio.to_thread(self._camera_for, job["ch"], job["raw"], job["dec"])
            asyncio.create_task(self._rerender(clip_id, job, rect, "♻️ <b>Refeito</b>"))
            return f"♻️ Refazendo o #{clip_id} (sem gastar IA)... chega em ~1 min."
        if cmd == "clip":
            live = [c for c in self.s.channels if self.recorders[c.key].live]
            q = " ".join(args).lower()
            cands = [c for c in live if q and (q in c.name.lower() or q in c.slug)] if q else live
            if not cands:
                return "Nenhum canal ao vivo com esse nome." if q else "Nenhum canal ao vivo agora."
            if len(cands) > 1:
                return "Qual canal? " + ", ".join(c.name for c in cands)
            ch = cands[0]
            now = time.time()
            m = Moment(ch, now - 20, now - 5, 0, 0, self.detectors[ch.key].recent(now - 60), manual=True)
            asyncio.create_task(self.capture(m))
            return f"✂️ Cortando {ch.name}... chega em ~1 min."
        return None


def _make_preview(raw: Path, out: Path) -> None:
    """Versão leve do bruto (480p, ~5MB) para subir rápido no Telegram."""
    from .recorder import FFMPEG, NO_WINDOW
    base = [FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-i", str(raw), "-vf", "fps=30,scale=-2:480"]
    tail = ["-c:a", "aac", "-b:a", "64k", "-ac", "1", "-movflags", "+faststart", str(out)]
    for v in (["-c:v", "h264_nvenc", "-preset", "p4", "-b:v", "700k", "-maxrate", "900k", "-bufsize", "2M"],
              ["-c:v", "libx264", "-preset", "ultrafast", "-b:v", "700k", "-maxrate", "900k", "-bufsize", "2M"]):
        if subprocess.run(base + v + ["-pix_fmt", "yuv420p"] + tail, capture_output=True,
                          creationflags=NO_WINDOW).returncode == 0:
            return
    raise RuntimeError("não consegui gerar a prévia")


def _probe_duration(path) -> float:
    import subprocess

    from .recorder import NO_WINDOW
    ffprobe = shutil.which("ffprobe") or "ffprobe"
    r = subprocess.run([ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                       capture_output=True, text=True, creationflags=NO_WINDOW)
    return float(r.stdout.strip() or 0)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--canal", action="append",
                    help="plataforma:canal[:idioma[:deteccao]] para testar (substitui os do config). "
                         "Ex: twitch:xqc:en ou kick:brkk:pt:audio")
    ap.add_argument("--config", help="arquivo de configuração alternativo")
    args = ap.parse_args()

    DATA_DIR.mkdir(exist_ok=True)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)-9s %(message)s", datefmt="%H:%M:%S",
        handlers=[logging.StreamHandler(sys.stdout), logging.FileHandler(DATA_DIR / "clipper.log", encoding="utf-8")],
    )
    for noisy in ("httpx", "httpx2", "websockets", "faster_whisper"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    logging.getLogger("streamlink").setLevel(logging.CRITICAL)  # "live offline" a cada minuto

    s = load(Path(args.config) if args.config else None)
    if args.canal:
        s.channels = []
        for spec in args.canal:
            p = spec.split(":")
            s.channels.append(Channel(name=p[1], platform=p[0], slug=p[1].lower(),
                                      language=p[2] if len(p) > 2 else "pt", min_msgs=10,
                                      detection=p[3] if len(p) > 3 else _default_detection(p[0])))
    if not s.telegram_token or not s.telegram_chat_id:
        sys.exit("Faltando TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID no .env")
    try:
        asyncio.run(App(s).run())
    except KeyboardInterrupt:
        log.info("encerrado")


if __name__ == "__main__":
    main()
