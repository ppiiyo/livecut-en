"""Histórico de clipes em SQLite."""
from __future__ import annotations

import sqlite3
import threading
import time

from .settings import DB_PATH

_lock = threading.Lock()
DB_PATH.parent.mkdir(parents=True, exist_ok=True)
_conn = sqlite3.connect(DB_PATH, check_same_thread=False)
_conn.execute(
    """CREATE TABLE IF NOT EXISTS clips (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        created_at REAL, channel TEXT, status TEXT, score INTEGER,
        hook TEXT, reason TEXT, caption TEXT, path TEXT, manual INTEGER DEFAULT 0
    )"""
)
if "cost" not in {r[1] for r in _conn.execute("PRAGMA table_info(clips)")}:
    _conn.execute("ALTER TABLE clips ADD COLUMN cost REAL DEFAULT 0")
_conn.execute("CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT)")
_conn.commit()


def set_balance(usd: float) -> None:
    """Saldo informado pelo usuário (do Console da Anthropic) e o momento em que foi informado."""
    with _lock:
        _conn.execute("INSERT OR REPLACE INTO kv(k, v) VALUES ('saldo', ?)", (f"{usd}|{time.time()}",))
        _conn.commit()


def costs() -> dict:
    """Gastos com a IA: últimas 24h, total, média por clipe e saldo estimado."""
    since = time.time() - 24 * 3600
    with _lock:
        day, n_day = _conn.execute(
            "SELECT COALESCE(SUM(cost),0), COUNT(*) FROM clips WHERE created_at>=? AND cost>0", (since,)).fetchone()
        total, n_total = _conn.execute(
            "SELECT COALESCE(SUM(cost),0), COUNT(*) FROM clips WHERE cost>0").fetchone()
        sent_day = _conn.execute(
            "SELECT COUNT(*) FROM clips WHERE created_at>=? AND status IN ('enviado','postado','descartado')",
            (since,)).fetchone()[0]
        row = _conn.execute("SELECT v FROM kv WHERE k='saldo'").fetchone()
        balance = None
        if row:
            usd, ts = row[0].split("|")
            spent = _conn.execute("SELECT COALESCE(SUM(cost),0) FROM clips WHERE created_at>=?",
                                  (float(ts),)).fetchone()[0]
            balance = float(usd) - spent
    return {"day": day, "n_day": n_day, "total": total, "n_total": n_total,
            "avg": total / n_total if n_total else 0.0, "sent_day": sent_day, "balance": balance}


def new_clip(channel: str, manual: bool) -> int:
    with _lock:
        cur = _conn.execute(
            "INSERT INTO clips(created_at, channel, status, manual) VALUES (?,?,?,?)",
            (time.time(), channel, "processando", int(manual)),
        )
        _conn.commit()
        return int(cur.lastrowid)


def update(clip_id: int, **fields) -> None:
    if not fields:
        return
    cols = ", ".join(f"{k}=?" for k in fields)
    with _lock:
        _conn.execute(f"UPDATE clips SET {cols} WHERE id=?", (*fields.values(), clip_id))
        _conn.commit()


def get(clip_id: int) -> dict | None:
    with _lock:
        cur = _conn.execute("SELECT * FROM clips WHERE id=?", (clip_id,))
        row = cur.fetchone()
        return dict(zip([d[0] for d in cur.description], row)) if row else None


def today_counts() -> dict[str, int]:
    since = time.time() - 24 * 3600
    with _lock:
        rows = _conn.execute(
            "SELECT status, COUNT(*) FROM clips WHERE created_at>=? GROUP BY status", (since,)
        ).fetchall()
    return {s: n for s, n in rows}
