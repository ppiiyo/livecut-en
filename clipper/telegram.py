"""Bot do Telegram: envia clipes, recebe botões e comandos (/status, /clip)."""
from __future__ import annotations

import asyncio
import html
import json
import logging
import os
from pathlib import Path
from typing import Awaitable, Callable

import httpx

log = logging.getLogger("telegram")

CommandHandler = Callable[[str, list[str]], Awaitable[str | None]]



def _dims(path: Path) -> tuple[int, int]:
    """Largura/altura reais do vídeo (9:16 antigo ou 4:5 notícia) para o Telegram não distorcer a prévia."""
    import subprocess
    from .recorder import FFMPEG, NO_WINDOW
    probe = str(Path(FFMPEG).with_name("ffprobe.exe" if FFMPEG.lower().endswith(".exe") else "ffprobe"))
    try:
        r = subprocess.run([probe, "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height",
                            "-of", "csv=p=0", str(path)], capture_output=True, text=True, timeout=20,
                           creationflags=NO_WINDOW)
        w, h = (int(x) for x in r.stdout.strip().split(",")[:2])
        return w, h
    except Exception:  # noqa: BLE001
        return 1080, 1920


class Telegram:
    def __init__(self, token: str, chat_id: str):
        self.base = f"https://api.telegram.org/bot{token}"
        self.chat_id = str(chat_id)
        # TELEGRAM_PROXY (opcional, ex: socks5://127.0.0.1:1080 ou http://host:porta) contorna
        # rotas lentas da operadora até o Telegram sem afetar o resto do sistema.
        proxy = os.getenv("TELEGRAM_PROXY", "").strip() or None
        self.client = httpx.AsyncClient(timeout=httpx.Timeout(120, connect=20), proxy=proxy)
        self.direct = httpx.AsyncClient(timeout=httpx.Timeout(120, connect=20)) if proxy else self.client
        if proxy:
            log.info("Telegram via proxy %s", proxy.split("@")[-1])
        self.on_command: CommandHandler | None = None
        self.on_button: Callable[[str, list[str]], Awaitable[str]] | None = None

    async def _call(self, method: str, **kw) -> dict:
        try:
            r = await self.client.post(f"{self.base}/{method}", **kw)
        except (httpx.ProxyError, httpx.ConnectError) as e:
            if self.direct is self.client:
                raise
            log.warning("proxy do Telegram indisponível (%s). O WARP está ligado? Enviando direto.", e)
            r = await self.direct.post(f"{self.base}/{method}", **kw)
        j = r.json()
        if not j.get("ok"):
            raise RuntimeError(f"Telegram {method}: {j.get('description')}")
        return j["result"]

    async def send_text(self, text: str) -> None:
        try:
            await self._call("sendMessage", data={"chat_id": self.chat_id, "text": text, "parse_mode": "HTML",
                                                  "disable_web_page_preview": "true"})
        except Exception as e:  # noqa: BLE001
            log.error("falha ao enviar mensagem: %s", e)

    async def send_photo(self, image: bytes, caption: str, markup: dict | None = None) -> None:
        data = {"chat_id": self.chat_id, "caption": caption[:1024], "parse_mode": "HTML"}
        if markup:
            data["reply_markup"] = json.dumps(markup)
        await self._call("sendPhoto", data=data, files={"photo": ("quadro.jpg", image, "image/jpeg")},
                         timeout=httpx.Timeout(300, connect=30))

    async def send_preview(self, path: Path, caption: str, clip_id: int) -> None:
        """Prévia leve do trecho bruto, para você decidir antes de gastar IA."""
        markup = {"inline_keyboard": [[{"text": "✅ Analisar com IA", "callback_data": f"ia:{clip_id}"},
                                       {"text": "🗑 Descartar", "callback_data": f"skip:{clip_id}"}],
                                      [{"text": "🎬 Usar o trecho inteiro (IA só legenda)",
                                        "callback_data": f"iafull:{clip_id}"}]]}
        await self._call("sendVideo",
                         data={"chat_id": self.chat_id, "caption": caption, "parse_mode": "HTML",
                               "supports_streaming": "true", "reply_markup": json.dumps(markup)},
                         files={"video": (path.name, path.read_bytes(), "video/mp4")},
                         timeout=httpx.Timeout(300, connect=30))

    async def send_clip(self, path: Path, caption: str, clip_id: int, duration: float) -> None:
        """Manda o vídeo com a legenda do TikTok e os botões, numa mensagem só."""
        markup = {"inline_keyboard": [
            [{"text": "✅ Postei", "callback_data": f"posted:{clip_id}"},
             {"text": "🗑 Descartar", "callback_data": f"discard:{clip_id}"}],
            [{"text": "📷 Câmera errada", "callback_data": f"cam:{clip_id}"}],
        ]}
        video = path.read_bytes()
        vw, vh = _dims(path)
        for attempt in range(3):
            try:
                await self._call(
                    "sendVideo",
                    data={"chat_id": self.chat_id, "caption": caption, "parse_mode": "HTML",
                          "supports_streaming": "true", "width": str(vw), "height": str(vh),
                          "duration": str(int(duration)), "reply_markup": json.dumps(markup)},
                    files={"video": (path.name, video, "video/mp4")},
                    timeout=httpx.Timeout(900, connect=30),
                )
                return
            except Exception as e:  # noqa: BLE001
                log.warning("envio falhou (tentativa %d): %s", attempt + 1, e)
                await asyncio.sleep(5 * (attempt + 1))
        raise RuntimeError("não foi possível enviar o vídeo ao Telegram")

    async def poll(self) -> None:
        """Escuta comandos e cliques nos botões (apenas do seu chat)."""
        offset = 0
        while True:
            try:
                updates = await self._call("getUpdates", data={"offset": offset, "timeout": 50},
                                           timeout=httpx.Timeout(70))
            except Exception as e:  # noqa: BLE001
                log.warning("getUpdates: %s", e)
                await asyncio.sleep(5)
                continue
            for u in updates:
                offset = u["update_id"] + 1
                try:
                    await self._handle(u)
                except Exception as e:  # noqa: BLE001
                    log.exception("erro tratando update: %s", e)

    async def _handle(self, u: dict) -> None:
        if cq := u.get("callback_query"):
            if str(cq["message"]["chat"]["id"]) != self.chat_id or not self.on_button:
                return
            action, *args = cq.get("data", "").split(":")
            if action == "noop":
                await self._call("answerCallbackQuery", data={"callback_query_id": cq["id"]})
                return
            label = await self.on_button(action, args)
            await self._call("answerCallbackQuery", data={"callback_query_id": cq["id"], "text": label})
            await self._call("editMessageReplyMarkup", data={
                "chat_id": self.chat_id, "message_id": cq["message"]["message_id"],
                "reply_markup": json.dumps({"inline_keyboard": [[{"text": label, "callback_data": "noop:0"}]]}),
            })
            return
        msg = u.get("message") or {}
        if str(msg.get("chat", {}).get("id")) != self.chat_id:
            return
        text = (msg.get("text") or "").strip()
        if text.startswith("/") and self.on_command:
            parts = text.split()
            cmd = parts[0][1:].split("@")[0].lower()
            reply = await self.on_command(cmd, parts[1:])
            if reply:
                await self.send_text(reply)


def clip_caption(channel: str, score: int, reason: str, hook: str, post: str, tags: list[str],
                 ai_ok: bool, approved: bool, cost: float = 0.0) -> str:
    """Legenda da mensagem do Telegram (limite de 1024 caracteres visíveis)."""
    e = html.escape
    status = "" if approved else "⚠️ <b>REPROVADO PELA IA</b>\n"
    tag_line = " ".join(f"#{t}" for t in tags)
    if len(reason) > 220:
        reason = reason[:217] + "..."
    return (
        f"{status}🎬 <b>{e(channel)}</b> · nota <b>{score}/10</b>{'' if ai_ok else ' (sem IA)'}"
        f"{f' · 💰 US$ {cost:.3f}' if cost else ''}\n"
        f"<i>{e(reason)}</i>\n\n"
        f"📋 <b>Legenda pro TikTok</b> (toque para copiar):\n"
        f"<code>{e(post[:400])}\n\n{e(tag_line)}</code>"
    )
