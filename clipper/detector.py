"""Detector de momentos: analisa a velocidade e o tipo das mensagens do chat."""
from __future__ import annotations

import re
import statistics
import time
from collections import Counter, deque
from dataclasses import dataclass, field

from .settings import Channel, Settings

REACTION_RE = re.compile(
    "|".join([
        r"k{4,}", r"(?:ha){3,}", r"(?:rs){3,}", r"\blmf?a+o+\b", r"\blo+l\b", r"\bkekw\b",
        r"\bomegalul\b", r"\blul\b", r"\bicant\b", r"\bpog\w*\b", r"\bclip\w*\b", r"\bholy\b",
        r"\bna+h+\b", r"\bwtf\b", r"\bomg\b", r"\bbro\b", r"\bcaralho\b", r"\bcrlh\b", r"\bmds\b",
        r"\bnossa\b", r"\bkappa\b", r"\bsadge\b", r"\bmonka\w*\b", r"\bpepe\w*\b", r"\bjesus\b",
        r"\bdeadge\b", r"\bbruh\b", r"\bno way\b", r"\bcooked\b", r"\bnpc\b", r"\bcrash out\b", r"\btweakin\b", r"\bis this real\b", r"\bdeadass\b", r":(?:skull|face-with-tears-of-joy|rolling-on-the-floor-laughing|"
        r"loudly-crying-face|fire|face-screaming-in-fear|exploding-head):", r"\bai+n+\b", r"\?{3,}", r"!{3,}", r"\ba{4,}h*\b",
        "[\U0001F480\U0001F62D\U0001F602\U0001F923\U0001F525\U0001F631\U0001F633\U0001F92F\U0001F928]",
    ]),
    re.IGNORECASE,
)
# sorteio, propaganda e comandos de bot: chat lota mas não tem momento nenhum
GIVEAWAY_RE = re.compile(
    r"sorte(?:io|ar|ia|ando|ado|ados)|sortei|giveaway|ganhador|participa(?:r|ndo|ndo)?\b|\bpix\b|cupom|"
    r"\bc[oó]digo\b|\bpromo\b|link na bio|inscrev|\bresgat|\bwinner\b|\bsubscrib\w*|\buse code\b|\bpromo code\b|\bdiscount code\b|\bmerch\b|\blink in bio\b|\bhit the bell\b|\bsponsored\b",
    re.IGNORECASE,
)
EMOTE_RE = re.compile(r"^\s*(?:\[emote:\d+:[^\]]+\]\s*|:[\w-]+:\s*)+$")
WL_RE = re.compile(r"^\s*(?:w+|l+|ww+|ll+|dub|ratio)\s*$", re.IGNORECASE)


def is_reaction(text: str) -> bool:
    return bool(REACTION_RE.search(text) or WL_RE.match(text))


@dataclass
class Moment:
    channel: Channel
    start: float  # wall-clock (time.time())
    end: float
    peak_ratio: float
    reaction_frac: float
    messages: list[tuple[float, str, str]] = field(default_factory=list)  # (ts, user, text)
    manual: bool = False
    source: str = "chat"  # chat | audio | clips (chuva de clipes da Twitch)
    keep_all: bool = False  # você pediu o trecho inteiro: a IA não recorta


class ChatDetector:
    def __init__(self, ch: Channel, s: Settings):
        self.ch, self.s = ch, s
        self.msgs: deque[tuple[float, str, str, bool]] = deque()
        self.rates: deque[float] = deque(maxlen=300)  # amostras por segundo (~5 min)
        self.spike_start: float | None = None
        self.spike_peak = 0.0
        self.spike_react = 0.0
        self.last_end = 0.0
        self.spam_until = 0.0
        self.last_msg_at = time.time()
        self.total_msgs = 0
        # YouTube entrega o chat em lotes (API): analisa uma janela levemente atrasada
        self.lag = 10.0 if ch.platform == "youtube" else 0.0

    # -- chamado a cada mensagem
    def add(self, user: str, text: str, ts: float | None = None) -> None:
        now = min(ts, time.time()) if ts else time.time()
        self.msgs.append((now, user, text, is_reaction(text)))
        self.total_msgs += 1
        self.last_msg_at = time.time()

    def recent(self, since: float) -> list[tuple[float, str, str]]:
        return [(t, u, x) for t, u, x, _ in self.msgs if t >= since]

    def stats(self) -> tuple[int, float, float, float]:
        """(n_msgs_janela, ratio, frac_reacao, baseline)"""
        now = time.time() - self.lag
        while self.msgs and self.msgs[0][0] < now - 600:
            self.msgs.popleft()
        win = [m for m in self.msgs if now - self.s.window <= m[0] <= now
               and not m[2].lstrip().startswith("!")]  # !comando de bot (sorteio, etc.) não conta
        if win:
            texts = Counter(m[2].strip().lower() for m in win)
            # todo mundo digitando a MESMA coisa que não é risada/emote = sorteio/palavra-chave/spam
            spam = {t for t, c in texts.items() if c >= 4 and not is_reaction(t) and not EMOTE_RE.match(t)}
            giveaway = sum(1 for m in win if GIVEAWAY_RE.search(m[2]))
            if giveaway >= max(3, 0.15 * len(win)):
                self.spam_until = now + 90  # chat falando de sorteio: segura os cortes por 1min30
            win = [m for m in win if m[2].strip().lower() not in spam]
        n = len(win)
        rate = n / self.s.window
        baseline = statistics.median(self.rates) if len(self.rates) >= 30 else 0.0
        ratio = rate / max(baseline, 0.3)
        if n:
            react = sum(1 for m in win if m[3]) / n
            # copypasta/emote wall: muitas mensagens iguais
            top_t, top = Counter(m[2].strip().lower() for m in win).most_common(1)[0]
            dup = top / n if n >= 8 and (is_reaction(top_t) or EMOTE_RE.match(top_t)) else 0.0
            react = max(react, dup)
        else:
            react = 0.0
        return n, ratio, react, baseline

    # -- chamado a cada segundo
    def tick(self) -> Moment | None:
        now = time.time() - self.lag
        n, ratio, react, baseline = self.stats()
        warm = len(self.rates) >= 60  # 1 min de histórico antes de disparar
        self.rates.append(n / self.s.window)

        if self.spike_start is None:
            if not warm or now - self.last_end < self.s.cooldown or n < self.ch.min_msgs or now < self.spam_until:
                return None
            # chat grande já roda saturado e quase não acelera: lá vale a reação em massa
            big = baseline >= self.s.big_chat
            r_min, r_strong = (self.s.big_ratio, self.s.ratio_min) if big else (self.s.ratio_min, self.s.ratio_strong)
            react_min = self.s.big_reaction if big else self.s.reaction_min
            if ratio >= r_strong or (ratio >= r_min and react >= react_min):
                self.spike_start = now - self.s.window
                self.spike_peak, self.spike_react = ratio, react
            return None

        # dentro de um pico: acompanha até o chat esfriar (ou 40s)
        self.spike_peak = max(self.spike_peak, ratio)
        self.spike_react = max(self.spike_react, react)
        cool = 1.1 if baseline >= self.s.big_chat else 1.5  # chat grande esfria perto do normal
        if ratio < cool or now - self.spike_start > 40:
            m = Moment(
                channel=self.ch,
                start=self.spike_start,
                end=now,
                peak_ratio=self.spike_peak,
                reaction_frac=self.spike_react,
                messages=self.recent(self.spike_start - 5),
            )
            self.spike_start = None
            self.last_end = now
            return m
        return None
