"""Carrega config.toml + .env."""
from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")
# config.toml é o seu (fica fora do git); sem ele, usa o exemplo versionado
CONFIG = ROOT / "config.toml" if (ROOT / "config.toml").exists() else ROOT / "config.example.toml"


def _data_dir() -> Path:
    """Pasta dos dados pesados (buffer, clipes, log, histórico): pasta_dados no config.toml."""
    try:
        with open(CONFIG, "rb") as f:
            custom = tomllib.load(f).get("geral", {}).get("pasta_dados", "")
    except (OSError, tomllib.TOMLDecodeError):
        custom = ""
    return Path(custom) if custom else ROOT / "data"


DATA_DIR = _data_dir()
BUFFER_DIR = DATA_DIR / "buffer"
CLIPS_DIR = DATA_DIR / "clips"
DB_PATH = DATA_DIR / "clips.db"


@dataclass
class Channel:
    name: str
    platform: str  # twitch | kick
    slug: str
    language: str = "pt"  # pt | en
    layout: str = "auto"  # auto | facecam
    facecam: list[float] | None = None
    min_msgs: int = 15
    detection: str = "chat"  # chat | audio | ambos
    chat_youtube: str | None = None  # lê o chat de uma live simultânea no YouTube (@handle)

    @property
    def key(self) -> str:
        return f"{self.platform}_{self.slug.lstrip('@')}"

    @property
    def url(self) -> str:
        if self.platform == "twitch":
            return f"https://www.twitch.tv/{self.slug}"
        if self.platform == "youtube":
            h = self.slug if self.slug.startswith("@") else f"@{self.slug}"
            return f"https://www.youtube.com/{h}/live"
        return f"https://kick.com/{self.slug}"


@dataclass
class Settings:
    tiktok_handle: str
    quality: str
    buffer_minutes: int
    keep_days: float
    caption_style: str
    hook_secs: float
    video_layout: str
    news_theme: str
    news_position: str
    news_full: bool
    window: int
    ratio_min: float
    ratio_strong: float
    reaction_min: float
    audio_alone_db: float
    clips_window: int
    clips_min: int
    clips_mult: float
    preview_gap: int
    min_words_preview: int
    big_chat: float
    big_ratio: float
    big_reaction: float
    cooldown: int
    pre_roll: int
    post_roll: int
    min_score: int
    send_rejected: bool
    max_per_hour: int
    daily_budget: float
    min_words: int
    manual_approval: bool
    audio_db: float = 10.0
    channels: list[Channel] = field(default_factory=list)

    telegram_token: str = ""
    telegram_chat_id: str = ""


def kick_official_configured() -> bool:
    return all(os.getenv(k, "").strip() for k in ("KICK_CLIENT_ID", "KICK_CLIENT_SECRET",
                                                     "NGROK_AUTHTOKEN", "NGROK_DOMAIN"))


def _default_detection(platform: str) -> str:
    """Kick: chat oficial + áudio quando as chaves existem; senão só áudio."""
    if platform == "kick":
        return "ambos" if kick_official_configured() else "audio"
    return "chat"


def load(path: Path | None = None) -> Settings:
    path = path or CONFIG
    with open(path, "rb") as f:
        c = tomllib.load(f)
    g, d, ia = c.get("geral", {}), c.get("detector", {}), c.get("ia", {})
    channels = [
        Channel(
            name=ch["nome"],
            platform=ch["plataforma"].lower(),
            slug=ch["canal"].lower(),
            language=ch.get("idioma", "pt"),
            layout=ch.get("layout", "auto"),
            facecam=ch.get("facecam"),
            min_msgs=int(ch.get("min_msgs", 15)),
            detection=ch.get("deteccao", _default_detection(ch["plataforma"].lower())),
            chat_youtube=ch.get("chat_youtube") or None,
        )
        for ch in c.get("canais", [])
    ]
    s = Settings(
        tiktok_handle=g.get("perfil_tiktok", ""),
        quality=g.get("qualidade", "720p60,720p,best"),
        buffer_minutes=int(g.get("buffer_minutos", 10)),
        keep_days=float(g.get("dias_guardar_clipes", 3)),
        caption_style=g.get("estilo_legenda", "classico"),
        hook_secs=float(g.get("titulo_segundos", 3)),
        video_layout=g.get("layout_video", "noticia"),
        news_theme=g.get("tema_noticia", "por_do_sol"),
        news_position=g.get("posicao_noticia", "baixo"),
        news_full=bool(g.get("clipe_inteiro", True)),
        window=int(d.get("janela_segundos", 10)),
        ratio_min=float(d.get("multiplicador_minimo", 2.5)),
        ratio_strong=float(d.get("multiplicador_forte", 4.0)),
        reaction_min=float(d.get("reacao_minima", 0.25)),
        audio_alone_db=float(d.get("audio_sozinho_db", 24)),
        clips_window=int(d.get("clipes_janela_segundos", 90)),
        clips_min=int(d.get("clipes_minimo", 8)),
        clips_mult=float(d.get("clipes_multiplicador", 3)),
        preview_gap=int(d.get("intervalo_previas_segundos", 180)),
        min_words_preview=int(d.get("min_palavras_previa", 20)),
        big_chat=float(d.get("chat_grande_msgs_s", 5)),
        big_ratio=float(d.get("chat_grande_multiplicador", 1.3)),
        big_reaction=float(d.get("chat_grande_reacao", 0.35)),
        cooldown=int(d.get("cooldown_segundos", 60)),
        pre_roll=int(d.get("pre_roll", 45)),
        post_roll=int(d.get("post_roll", 10)),
        min_score=int(ia.get("nota_minima", 6)),
        send_rejected=bool(ia.get("enviar_reprovados", False)),
        max_per_hour=int(ia.get("limite_analises_hora", 20)),
        daily_budget=float(ia.get("orcamento_diario_usd", 5.0)),
        min_words=int(ia.get("min_palavras", 4)),
        manual_approval=bool(ia.get("aprovacao_manual", False)),
        audio_db=float(d.get("audio_db_acima", 10.0)),
        channels=channels,
        telegram_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
        telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID", "").strip(),
    )
    for d_ in (BUFFER_DIR, CLIPS_DIR):
        d_.mkdir(parents=True, exist_ok=True)
    return s
