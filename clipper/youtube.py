"""YouTube: chat ao vivo pela API oficial (YouTube Data API v3).

Requer YOUTUBE_API_KEY no .env (gratuita, criada no Google Cloud Console).

A cota diária é pequena (10.000 unidades por projeto; zera à meia-noite do Pacífico, ~05h de
Brasília) e é compartilhada por todos os canais lidos pelo YouTube. Para caber nela:
- o ID da live vem do streamlink (grátis), sem usar search.list (100 unidades cada);
- cada leitura do chat custa ~5 unidades e traz até 2.000 mensagens com o horário de cada uma,
  então dá para ler em lotes sem perder nada; o intervalo se ajusta sozinho para a cota
  durar até a meia-noite do Pacífico, dividida entre os canais ao vivo;
- se a cota acabar, para de tentar até ela zerar (em vez de insistir a cada minuto).
"""
from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime, timedelta
from datetime import timezone

import httpx

log = logging.getLogger("youtube")

API = "https://www.googleapis.com/youtube/v3"
PT = timezone(timedelta(hours=-8))  # Pacífico (PST); no horário de verão erra 1h, sem problema
COST = {"liveChat/messages": 5, "videos": 1, "channels": 1}
QUOTA = int(os.getenv("YOUTUBE_COTA_DIARIA", "9000"))  # folga de 10% sobre as 10.000
MIN_INTERVAL = float(os.getenv("YOUTUBE_CHAT_INTERVALO", "10"))
MAX_INTERVAL = 120.0

_used = {"day": None, "units": 0}
_active: set[str] = set()


class QuotaExceeded(RuntimeError):
    pass


def channel_url(handle: str) -> str:
    h = handle if handle.startswith("@") else f"@{handle}"
    return f"https://www.youtube.com/{h}/live"


def _secs_to_reset() -> float:
    now = datetime.now(PT)
    midnight = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return (midnight - now).total_seconds()


def _spend(units: int) -> None:
    today = datetime.now(PT).date()
    if _used["day"] != today:
        _used["day"], _used["units"] = today, 0
    _used["units"] += units


def _pace() -> float:
    """Intervalo entre leituras para a cota restante durar até zerar, dividida entre os canais."""
    _spend(0)
    calls_left = max(1.0, (QUOTA - _used["units"]) / COST["liveChat/messages"])
    per_channel = calls_left / max(1, len(_active))
    return min(MAX_INTERVAL, max(MIN_INTERVAL, _secs_to_reset() / per_channel))


def live_video_id(handle: str) -> str | None:
    """ID do vídeo da live atual pelo streamlink (não gasta cota). None se offline."""
    from streamlink import Streamlink
    s = Streamlink()
    _, cls, url = s.resolve_url(channel_url(handle))
    p = cls(s, url)
    return p.id if p.streams() else None


class YouTubeAPI:
    def __init__(self) -> None:
        self.key = os.getenv("YOUTUBE_API_KEY", "").strip()
        self.client = httpx.AsyncClient(timeout=20)

    async def _get(self, path: str, **params) -> dict:
        _spend(COST.get(path, 1))
        r = await self.client.get(f"{API}/{path}", params={**params, "key": self.key})
        j = r.json()
        if r.status_code != 200:
            err = j.get("error", {})
            reasons = {e.get("reason") for e in err.get("errors", [])}
            if r.status_code == 403 and reasons & {"quotaExceeded", "dailyLimitExceeded", "rateLimitExceeded"}:
                raise QuotaExceeded(err.get("message", "cota excedida"))
            raise RuntimeError(f"YouTube API {path}: {err.get('message', r.status_code)}")
        return j

    async def live_chat_id(self, handle: str) -> str | None:
        vid = await asyncio.to_thread(live_video_id, handle)
        if not vid:
            return None
        v = await self._get("videos", part="liveStreamingDetails", id=vid)
        items = v.get("items") or []
        return items[0].get("liveStreamingDetails", {}).get("activeLiveChatId") if items else None


async def youtube_chat(handle: str, on_msg, is_live, on_interval=None) -> None:
    """Lê o chat enquanto `is_live()` for verdadeiro. `on_interval(s)` avisa o atraso dos lotes
    (o detector precisa olhar uma janela atrasada desse tanto)."""
    yt = YouTubeAPI()
    if not yt.key:
        log.error("[youtube:%s] sem YOUTUBE_API_KEY no .env: chat desativado", handle)
        return
    while True:
        if not is_live():
            await asyncio.sleep(20)
            continue
        try:
            chat_id = await yt.live_chat_id(handle)
            if not chat_id:
                await asyncio.sleep(120)
                continue
            log.info("[youtube:%s] chat conectado (lendo em lotes para caber na cota)", handle)
            _active.add(handle)
            token = None
            try:
                while is_live():
                    params = {"liveChatId": chat_id, "part": "snippet,authorDetails", "maxResults": 2000}
                    if token:
                        params["pageToken"] = token
                    j = await yt._get("liveChat/messages", **params)
                    for it in j.get("items", []):
                        sn = it.get("snippet", {})
                        if sn.get("type") != "textMessageEvent":
                            continue
                        text = sn.get("displayMessage", "")
                        user = it.get("authorDetails", {}).get("displayName", "").lower()
                        try:
                            ts = datetime.fromisoformat(sn["publishedAt"].replace("Z", "+00:00")).timestamp()
                        except (KeyError, ValueError):
                            ts = None
                        if token:  # a 1ª página é histórico antigo: ignora
                            on_msg(user, text, ts)
                    token = j.get("nextPageToken")
                    wait = max(j.get("pollingIntervalMillis", 5000) / 1000, _pace())
                    if on_interval:
                        on_interval(wait)
                    await asyncio.sleep(wait)
            finally:
                _active.discard(handle)
        except asyncio.CancelledError:
            raise
        except QuotaExceeded:
            wait = _secs_to_reset() + 120
            log.warning("[youtube:%s] cota diária do YouTube acabou; volto a ler o chat em %.1fh "
                        "(quando ela zera, ~05h de Brasília)", handle, wait / 3600)
            await asyncio.sleep(wait)
        except Exception as e:  # noqa: BLE001
            log.warning("[youtube:%s] chat: %s", handle, e)
            await asyncio.sleep(60)
