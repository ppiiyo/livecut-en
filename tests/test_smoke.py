"""Offline unit smoke tests (no network, no secrets)."""
from __future__ import annotations

import html
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def test_clip_caption_under_1024():
    from clipper.telegram import clip_caption

    long_post = "x" * 2000
    long_reason = "r" * 500
    tags = ["gta6", "fyp", "shorts", "ishowspeed", "viral"]
    text = clip_caption("IShowSpeed", 9, long_reason, "HOOK", long_post, tags, True, True, 0.04)
    assert len(text) <= 1024
    assert "IShowSpeed" in text or "IShowSpeed" in html.unescape(text)


def test_db_kv_and_offsets(tmp_path, monkeypatch):
    monkeypatch.setenv("LIVECUT_DATA", str(tmp_path))
    import clipper.settings as settings
    settings.DB_PATH = tmp_path / "clipper.db"
    import importlib
    import clipper.db as db
    importlib.reload(db)

    db.kv_set("k1", "v1")
    assert db.kv_get("k1") == "v1"
    db.telegram_offset_set(42)
    assert db.telegram_offset_get() == 42
    n = db.youtube_quota_add(5)
    assert n >= 5
    assert db.youtube_quota_today() >= 5


def test_curator_system_english():
    from clipper import curator
    assert "English-language" in curator.SYSTEM


def test_config_loads():
    from clipper.settings import load
    s = load(ROOT / "config.toml")
    assert s.daily_budget > 0


def test_render_max_mb():
    from clipper import render
    assert render.MAX_MB <= 50
