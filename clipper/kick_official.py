"""Chat da Kick pela API oficial (docs.kick.com): evento `chat.message.sent` via webhook.

Fluxo:
  1. token de app (client_credentials) com KICK_CLIENT_ID / KICK_CLIENT_SECRET;
  2. descobre o broadcaster_user_id de cada canal (GET /public/v1/channels?slug=);
  3. abre um túnel ngrok no domínio fixo (NGROK_DOMAIN) apontando para o servidor local;
  4. inscreve cada canal no evento `chat.message.sent` (sem duplicar inscrições);
  5. recebe os POSTs, confere a assinatura RSA da Kick e entrega a mensagem ao detector.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import time
from typing import Callable

import httpx
from aiohttp import web
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

from . import settings as _settings  # noqa: E402,F401  (carrega o .env)

log = logging.getLogger("kick")

API = "https://api.kick.com/public/v1"
TOKEN_URL = "https://id.kick.com/oauth/token"
PORT = int(os.getenv("KICK_WEBHOOK_PORT", "8787"))
PATH = "/kick/webhook"
_EMOTE = re.compile(r"\[emote:\d+:([^\]]+)\]")

OnMessage = Callable[[str, str], None]


def configured() -> bool:
    return all(os.getenv(k, "").strip() for k in ("KICK_CLIENT_ID", "KICK_CLIENT_SECRET",
                                                     "NGROK_AUTHTOKEN", "NGROK_DOMAIN"))


class KickChatHub:
    def __init__(self) -> None:
        self.client_id = os.getenv("KICK_CLIENT_ID", "").strip()
        self.client_secret = os.getenv("KICK_CLIENT_SECRET", "").strip()
        self.domain = os.getenv("NGROK_DOMAIN", "").strip()
        self.http = httpx.AsyncClient(timeout=20)
        self.token = ""
        self.token_exp = 0.0
        self.public_key = None
        self.handlers: dict[int, OnMessage] = {}  # broadcaster_user_id -> callback
        self.slugs: dict[str, OnMessage] = {}
        self.seen: dict[str, float] = {}
        self.received = 0
        self.listener = None

    def register(self, slug: str, on_msg: OnMessage) -> None:
        self.slugs[slug.lower()] = on_msg

    # ------------------------------------------------------------ API
    async def _token(self) -> str:
        if time.time() < self.token_exp - 300:
            return self.token
        for attempt in range(4):  # o servidor de login às vezes responde 400/5xx de forma passageira
            r = await self.http.post(TOKEN_URL, data={"grant_type": "client_credentials",
                                                      "client_id": self.client_id,
                                                      "client_secret": self.client_secret})
            if r.status_code == 200:
                break
            log.warning("[kick] token: HTTP %s (%s), tentando de novo", r.status_code, r.text[:200])
            await asyncio.sleep(3 * (attempt + 1))
        r.raise_for_status()
        j = r.json()
        self.token = j["access_token"]
        self.token_exp = time.time() + int(j.get("expires_in", 3600))
        return self.token

    async def _api(self, method: str, path: str, **kw) -> dict:
        headers = {"Authorization": f"Bearer {await self._token()}", "Accept": "application/json"}
        r = await self.http.request(method, f"{API}{path}", headers=headers, **kw)
        if r.status_code >= 400:
            raise RuntimeError(f"Kick API {method} {path}: {r.status_code} {r.text[:300]}")
        return r.json() if r.content else {}

    async def _load_public_key(self) -> None:
        r = await self.http.get(f"{API}/public-key")
        r.raise_for_status()
        pem = r.json()["data"]["public_key"]
        self.public_key = serialization.load_pem_public_key(pem.encode())

    async def _broadcaster_ids(self) -> None:
        for slug, cb in self.slugs.items():
            j = await self._api("GET", "/channels", params={"slug": slug})
            data = j.get("data") or []
            if not data:
                log.error("[kick:%s] canal não encontrado na API oficial", slug)
                continue
            self.handlers[int(data[0]["broadcaster_user_id"])] = cb
            log.info("[kick:%s] broadcaster_user_id=%s", slug, data[0]["broadcaster_user_id"])

    async def _subscribe(self) -> None:
        existing = await self._api("GET", "/events/subscriptions")
        have = {int(s.get("broadcaster_user_id", 0)) for s in existing.get("data") or []
                if s.get("event") == "chat.message.sent"}
        for uid in self.handlers:
            if uid in have:
                continue
            await self._api("POST", "/events/subscriptions", json={
                "broadcaster_user_id": uid,
                "events": [{"name": "chat.message.sent", "version": 1}],
                "method": "webhook",
            })
            log.info("[kick] inscrito no chat do broadcaster %s", uid)

    # ------------------------------------------------------------ webhook
    def _verify(self, request_headers, body: bytes) -> bool:
        sig = request_headers.get("Kick-Event-Signature", "")
        mid = request_headers.get("Kick-Event-Message-Id", "")
        ts = request_headers.get("Kick-Event-Message-Timestamp", "")
        if not (sig and mid and ts and self.public_key):
            return False
        signed = f"{mid}.{ts}.".encode() + body
        try:
            self.public_key.verify(base64.b64decode(sig), signed, padding.PKCS1v15(), hashes.SHA256())
            return True
        except (InvalidSignature, ValueError):
            return False

    async def _handle(self, request: web.Request) -> web.Response:
        body = await request.read()
        if not self._verify(request.headers, body):
            log.warning("[kick] webhook com assinatura inválida descartado")
            return web.Response(status=401)
        mid = request.headers.get("Kick-Event-Message-Id", "")
        now = time.time()
        if mid in self.seen:  # a Kick pode reenviar: ignora duplicadas
            return web.Response(status=200)
        self.seen[mid] = now
        if len(self.seen) > 20000:
            self.seen = {k: v for k, v in self.seen.items() if now - v < 600}
        if request.headers.get("Kick-Event-Type") == "chat.message.sent":
            try:
                p = json.loads(body)
                uid = int((p.get("broadcaster") or {}).get("user_id", 0))
                cb = self.handlers.get(uid)
                if cb:
                    user = ((p.get("sender") or {}).get("username") or "").lower()
                    cb(user, _EMOTE.sub(r" \1 ", p.get("content") or ""))
                    self.received += 1
            except (ValueError, TypeError) as e:
                log.warning("[kick] payload inesperado: %s", e)
        return web.Response(status=200)

    async def _health(self, request: web.Request) -> web.Response:
        return web.Response(text="ok")

    # ------------------------------------------------------------ run
    async def run(self) -> None:
        if not self.slugs:
            return
        import ngrok

        app = web.Application()
        app.router.add_post(PATH, self._handle)
        app.router.add_get("/kick/health", self._health)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", PORT).start()

        while True:
            try:
                await self._load_public_key()
                self.listener = await asyncio.to_thread(
                    ngrok.forward, f"127.0.0.1:{PORT}", authtoken_from_env=True, domain=self.domain)
                log.info("[kick] túnel ativo: https://%s%s", self.domain, PATH)
                await self._broadcaster_ids()
                await self._subscribe()
                log.info("[kick] chat oficial pronto para %s", ", ".join(self.slugs))
                break
            except Exception as e:  # noqa: BLE001
                log.error("[kick] falha ao iniciar chat oficial: %s (tentando de novo em 60s)", e)
                await asyncio.sleep(60)

        while True:  # renova a chave pública e confere inscrições de hora em hora
            await asyncio.sleep(3600)
            try:
                await self._load_public_key()
                await self._subscribe()
            except Exception as e:  # noqa: BLE001
                log.warning("[kick] manutenção: %s", e)
