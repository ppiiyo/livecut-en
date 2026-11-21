"""Leitores de chat em tempo real.

- Twitch: IRC anônimo (leitura pública).
- YouTube: API oficial (clipper/youtube.py).
- Kick: API oficial via webhook (clipper/kick_official.py), registrado pelo main.
"""
from __future__ import annotations

import asyncio
import logging
import random
from typing import Awaitable, Callable

import websockets

log = logging.getLogger("chat")

OnMessage = Callable[..., None]  # (usuario, texto[, ts])

BOTS = {
    "nightbot", "streamelements", "streamlabs", "moobot", "fossabot", "botrix",
    "kickbot", "sery_bot", "wizebot", "soundalerts", "pokemoncommunitygame",
}

TWITCH_WS = "wss://irc-ws.chat.twitch.tv:443"


async def twitch_chat(slug: str, on_msg: OnMessage) -> None:
    backoff = 2
    while True:
        try:
            async with websockets.connect(TWITCH_WS, ping_interval=60, max_size=2**22) as ws:
                await ws.send("PASS SCHMOOPIIE")
                await ws.send(f"NICK justinfan{random.randint(10000, 99999)}")
                await ws.send(f"JOIN #{slug}")
                log.info("[twitch:%s] chat conectado", slug)
                backoff = 2
                async for raw in ws:
                    for line in str(raw).split("\r\n"):
                        if not line:
                            continue
                        if line.startswith("PING"):
                            await ws.send("PONG :tmi.twitch.tv")
                        elif " PRIVMSG " in line and line.startswith(":"):
                            user = line[1:line.find("!")].lower()
                            rest = line.split(" PRIVMSG ", 1)[1]
                            text = rest.split(" :", 1)[1] if " :" in rest else ""
                            if user not in BOTS:
                                on_msg(user, text)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            log.warning("[twitch:%s] chat caiu (%s), reconectando em %ss", slug, e, backoff)
        await asyncio.sleep(backoff)
        backoff = min(backoff * 2, 60)


def chat_task(platform: str, slug: str, on_msg: OnMessage,
              is_live: Callable[[], bool] = lambda: True) -> Awaitable[None]:
    if platform == "twitch":
        return twitch_chat(slug, on_msg)
    if platform == "youtube":
        from .youtube import youtube_chat
        return youtube_chat(slug, on_msg, is_live)
    raise ValueError(f"chat de {platform} é tratado em outro módulo")
