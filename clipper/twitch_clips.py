"""Twitch: "chuva de clipes" — quando muitos viewers clipam ao mesmo tempo, aconteceu algo bom.

API oficial (Helix "Get Clips"), com token de app (client credentials). Requer no .env:
    TWITCH_CLIENT_ID=...      TWITCH_CLIENT_SECRET=...
(app gratuito criado em https://dev.twitch.tv/console). Sem as chaves, fica desligado.

Como decide (limite adaptativo, porque canais de 30 mil+ pessoas recebem clipes o tempo todo):
  - a API mostra os clipes com atraso, então conta os criados numa janela de `janela` segundos que
    terminou 3 min atrás (pelo horário de criação de cada clipe);
  - dispara se a contagem for >= `minimo` E >= `multiplicador` x o normal do canal
    (mediana do que foi visto, na mesma idade, nas consultas dos últimos 30 min).
Cada clipe cobre ~30s antes de ser criado, então o momento é [primeiro clipe - 30s, último clipe].
Os títulos que os viewers deram aos clipes vão junto para a IA como contexto (ajudam muito).
Não gasta nada da API da Anthropic.
"""
from __future__ import annotations

import asyncio
import logging
import os
import statistics
import time
from collections import deque
from datetime import datetime, timedelta, timezone

import httpx

log = logging.getLogger("twitch_clips")

HELIX = "https://api.twitch.tv/helix"
POLL = 30          # segundos entre consultas
HISTORY = 30 * 60  # média "normal" dos últimos 30 min
CLIP_LEN = 30      # um clipe de viewer cobre ~30s antes do horário de criação
AGE = 180          # olha a janela que terminou 3 min atrás (a API demora a mostrar os clipes)


def configured() -> bool:
    return bool(os.getenv("TWITCH_CLIENT_ID", "").strip() and os.getenv("TWITCH_CLIENT_SECRET", "").strip())


class _Auth:
    """Token de app compartilhado por todos os canais (renova sozinho quando expira)."""

    def __init__(self) -> None:
        self.cid = os.getenv("TWITCH_CLIENT_ID", "").strip()
        self.secret = os.getenv("TWITCH_CLIENT_SECRET", "").strip()
        self.token: str | None = None
        self.expires = 0.0
        self.lock = asyncio.Lock()

    async def headers(self, http: httpx.AsyncClient, force: bool = False) -> dict:
        async with self.lock:
            if force or not self.token or time.time() > self.expires - 300:
                r = await http.post("https://id.twitch.tv/oauth2/token", data={
                    "client_id": self.cid, "client_secret": self.secret, "grant_type": "client_credentials"})
                r.raise_for_status()
                j = r.json()
                self.token, self.expires = j["access_token"], time.time() + float(j.get("expires_in", 3600))
        return {"Client-Id": self.cid, "Authorization": f"Bearer {self.token}"}


_auth: _Auth | None = None


class ClipRain:
    """Contador de clipes de um canal; `check()` devolve (n, normal, primeiro, último, títulos) ao disparar.

    A Twitch mostra os clipes na API com atraso (de segundos a 20+ min; mediana ~8 min, medido em 19/11).
    Então não dá para contar "os últimos 90s": eles sempre parecem vazios. Em vez disso, olhamos a janela de
    90s que terminou AGE segundos atrás e comparamos com o que vimos, na MESMA idade, nas consultas anteriores
    (mediana dos últimos 30 min). Os dois lados sofrem o mesmo atraso, então a comparação é justa.
    """

    def __init__(self, window: int, minimum: int, mult: float, age: int = AGE) -> None:
        self.window, self.minimum, self.mult, self.age = window, minimum, mult, age
        self.clips: dict[str, tuple[float, str]] = {}  # id -> (criado_em, título)
        self.seen: deque[float] = deque(maxlen=HISTORY // POLL)  # contagem de cada consulta (mesma idade)
        self.since = time.time()
        self.last_fire = 0.0

    def add(self, clip_id: str, created: float, title: str) -> None:
        self.clips.setdefault(clip_id, (created, title))

    def _in_window(self, now: float) -> list[tuple[float, str]]:
        end = now - self.age
        return sorted((t, ti) for t, ti in self.clips.values() if end - self.window <= t < end)

    def normal(self) -> float:
        if len(self.seen) < 10:  # pouco histórico (~5 min): só vale o mínimo
            return 0.0
        return statistics.median(self.seen)

    def count(self, now: float) -> int:
        return len(self._in_window(now))

    def check(self, now: float):
        for k in [k for k, (t, _) in self.clips.items() if t < now - HISTORY - 600]:
            del self.clips[k]
        win = self._in_window(now)
        n, normal = len(win), self.normal()
        self.seen.append(n)
        if not normal and len(self.seen) <= 10:  # ainda aprendendo o normal do canal (~5 min): não dispara
            return None
        need = max(self.minimum, self.mult * normal)
        if n < need or now - self.last_fire < self.window + 30:
            return None
        self.last_fire = now
        # títulos: os da janela + os que chegaram depois (o mesmo lance costuma ter mais clipes atrasados)
        titles = [ti for _, ti in win] + [ti for t, ti in self.clips.values() if t >= now - self.age]
        return n, normal, win[0][0], win[-1][0], titles


def _ts(s: str) -> float:
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


async def clip_watch(login: str, is_live, on_rain, window: int = 90, minimum: int = 8, mult: float = 3.0,
                     status: dict | None = None) -> None:
    """Consulta os clipes do canal a cada 30s enquanto `is_live()`; chama `on_rain(...)` na chuva."""
    global _auth
    if not configured():
        log.info("[twitch:%s] chuva de clipes desligada (sem TWITCH_CLIENT_ID/SECRET no .env)", login)
        return
    _auth = _auth or _Auth()
    http = httpx.AsyncClient(timeout=20)
    rain = ClipRain(window, minimum, mult)
    bid: str | None = None
    warned = False
    while True:
        try:
            if not is_live():
                await asyncio.sleep(30)
                continue
            if not bid:
                h = await _auth.headers(http)
                r = await http.get(f"{HELIX}/users", params={"login": login}, headers=h)
                r.raise_for_status()
                bid = r.json()["data"][0]["id"]
                rain.since = time.time()
                log.info("[twitch:%s] de olho na chuva de clipes (dispara com %d+ clipes em %ds e %.0fx o normal)",
                         login, minimum, window, mult)
            started = (datetime.now(timezone.utc) - timedelta(minutes=12)).strftime("%Y-%m-%dT%H:%M:%SZ")
            cursor, pages = None, 0
            while pages < 10:  # até 1000 clipes por consulta (chuva grande)
                params = {"broadcaster_id": bid, "started_at": started, "first": 100}
                if cursor:
                    params["after"] = cursor
                h = await _auth.headers(http)
                r = await http.get(f"{HELIX}/clips", params=params, headers=h)
                if r.status_code == 401:
                    await _auth.headers(http, force=True)
                    continue
                r.raise_for_status()
                j = r.json()
                for c in j.get("data", []):
                    rain.add(c["id"], _ts(c["created_at"]), c.get("title", ""))
                cursor = j.get("pagination", {}).get("cursor")
                pages += 1
                if not cursor or not j.get("data"):
                    break
            now = time.time()
            if status is not None:
                status.update(recent=rain.count(now), normal=rain.normal())
            hit = rain.check(now)
            if hit:
                n, normal, first, last, titles = hit
                log.info("[twitch:%s] 🎬 chuva de clipes: %d em %ds (normal %.1f)", login, n, window, normal)
                await on_rain(n, normal, first - CLIP_LEN, last, titles)
            warned = False
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            if not warned:
                log.warning("[twitch:%s] clipes: %s", login, e)
                warned = True
            if isinstance(e, httpx.HTTPStatusError) and e.response.status_code in (400, 403):
                bid = None
            await asyncio.sleep(60)
            continue
        await asyncio.sleep(POLL)
