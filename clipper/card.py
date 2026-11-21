"""Layout "notícia" (estrutura de post de portal de notícias).

Vídeo 1080x1350 (4:5), com as medidas de um post de notícia:
  - o clipe sangra de borda a borda nos 820px de cima (recortado ~4:3);
  - borda grossa na divisa clipe/texto; selo redondo da logo "mordendo" a divisa à direita;
  - etiqueta inclinada com contorno ("GTA 6 · STREAMER") por cima do clipe;
  - bloco sólido com a manchete grande (palavras *entre asteriscos* ganham destaque) e o rodapé
    "@seu_perfil · Live: <streamer>".
Posições: "baixo" = clipe em cima, manchete embaixo · "cima" = manchete em cima, clipe embaixo.

Gera duas camadas para o ffmpeg: fundo (o vídeo entra por cima, em `box`) e frente (por cima do vídeo).
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

W, H = 1080, 1350        # 4:5, formato de post de notícia
VID_W, VID_H = 1080, 812  # mídia de 820px com a borda de 8px (o 16:9 perde ~13% de cada lateral)
FULL_H = 608              # clipe inteiro: 16:9 na largura toda, sem corte
SEAM = 8
FONTS = Path(__file__).resolve().parent.parent / "assets" / "fontes"
ARCHIVO = FONTS / "ArchivoBlack-Regular.ttf"
ANTON = FONTS / "Anton-Regular.ttf"
EMOJI_FONT = Path("C:/Windows/Fonts/seguiemj.ttf")
EMOJI_RE = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\uFE0F\u200D]+")

ROXO, VIOLETA, ROSA, PINK, LARANJA = "#2B0F54", "#8A2BE2", "#FF4F9A", "#FF2D78", "#FF9940"
AMARELO, VERDE, PRETO, CREME, CIANO = "#FFE500", "#00A651", "#0B0B10", "#FFF6E9", "#2CE6C3"


@dataclass(frozen=True)
class Theme:
    name: str
    bg: str           # bloco da manchete
    text: str
    hl_bg: str | None  # fundo do destaque (None = destaque só na cor do texto)
    hl_text: str
    line: str          # borda da divisa e contornos
    tag_bg: str
    tag_text: str
    badge: str         # anel do selo da logo
    foot: str          # cor do rodapé
    font: Path = ARCHIVO
    upper: bool = False
    tag_tilt: float = -3


THEMES: dict[str, Theme] = {t.name: t for t in (
    # creme + rosa, como posts de notícia, com o roxo da logo no lugar do preto
    Theme("por_do_sol", bg=CREME, text="#1A0B2E", hl_bg=PINK, hl_text="#1A0B2E", line=ROXO,
          tag_bg=AMARELO, tag_text=ROXO, badge=PINK, foot="#1A0B2E"),
    # escuro com o amarelo do visor
    Theme("visor", bg=PRETO, text="#FFFFFF", hl_bg=AMARELO, hl_text=PRETO, line=AMARELO,
          tag_bg=PINK, tag_text="#FFFFFF", badge=AMARELO, foot="#D9D4E6"),
    # roxo da logo + destaque rosa
    Theme("vice", bg=ROXO, text="#FFFFFF", hl_bg=PINK, hl_text="#FFFFFF", line=PINK,
          tag_bg=AMARELO, tag_text=ROXO, badge=LARANJA, foot="#E6D9FF"),
    # amarelo forte, estilo tabloide
    Theme("tabloide", bg=AMARELO, text=PRETO, hl_bg=PINK, hl_text=PRETO, line=PRETO,
          tag_bg=PRETO, tag_text=AMARELO, badge=PINK, foot=PRETO),
    # branco + verde/amarelo do "BR"
    Theme("tropical_br", bg="#FFFFFF", text="#0B2E1A", hl_bg=AMARELO, hl_text="#0B2E1A", line=VERDE,
          tag_bg=VERDE, tag_text="#FFFFFF", badge=VERDE, foot="#0B2E1A"),
    # "plantão": preto, Anton em caixa alta, destaque só na cor (estilo plantão de notícia)
    Theme("plantao", bg=PRETO, text="#FFFFFF", hl_bg=None, hl_text=AMARELO, line=PINK,
          tag_bg=PINK, tag_text="#FFFFFF", badge=PINK, foot="#D9D4E6", font=ANTON, upper=True, tag_tilt=0),
)}


def _rgb(c: str) -> tuple[int, int, int]:
    c = c.lstrip("#")
    return tuple(int(c[i:i + 2], 16) for i in (0, 2, 4))  # type: ignore[return-value]


def _gradient(size: tuple[int, int], colors: tuple[str, ...]) -> Image.Image:
    w, h = size
    line = Image.new("RGBA", (h, 1))
    stops = [_rgb(c) for c in colors]
    for i in range(h):
        f = i / max(1, h - 1) * (len(stops) - 1)
        k = min(int(f), len(stops) - 2)
        t = f - k
        a, b = stops[k], stops[k + 1]
        line.putpixel((i, 0), tuple(round(a[j] + (b[j] - a[j]) * t) for j in range(3)) + (255,))
    return line.rotate(-90, expand=True).resize((w, h))


def _font(path: Path, size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(path), size)


# ----------------------------------------------------------------------------- logo
AVATAR = Path(__file__).resolve().parent.parent / "assets" / "avatar.png"


def logo(size: int) -> Image.Image:
    """Foto de perfil redonda (assets/avatar.png); sem ela, desenha o selo antigo do 6."""
    if AVATAR.exists():
        av = Image.open(AVATAR).convert("RGBA")
        side = min(av.size)
        av = av.crop(((av.width - side) // 2, (av.height - side) // 2,
                      (av.width + side) // 2, (av.height + side) // 2))
        s = size * 4
        bg = Image.new("RGBA", (s, s), PRETO)
        bg.alpha_composite(av.resize((s, s), Image.LANCZOS))
        mask = Image.new("L", (s, s), 0)
        ImageDraw.Draw(mask).ellipse((0, 0, s - 1, s - 1), fill=255)
        bg.putalpha(mask)
        return bg.resize((size, size), Image.LANCZOS)
    s = size * 4
    im = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    mask = Image.new("L", (s, s), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, s - 1, s - 1), fill=255)
    im.paste(_gradient((s, s), (AMARELO, ROSA, LARANJA)), (0, 0), mask)
    pad = int(s * 0.05)
    m2 = Image.new("L", (s, s), 0)
    ImageDraw.Draw(m2).ellipse((pad, pad, s - pad, s - pad), fill=255)
    im.paste(_gradient((s, s), (ROXO, VIOLETA, ROSA, LARANJA)), (0, 0), m2)
    d = ImageDraw.Draw(im)
    b, L, t = s * 0.22, s * 0.12, max(2, int(s * 0.04))
    for cx, cy, sx, sy in ((b, b, 1, 1), (s - b, b, -1, 1), (b, s - b, 1, -1), (s - b, s - b, -1, -1)):
        d.line((cx, cy, cx + sx * L, cy), fill=AMARELO, width=t)
        d.line((cx, cy, cx, cy + sy * L), fill=AMARELO, width=t)
    f = _font(ANTON, int(s * 0.52))
    d.text((s / 2 + s * 0.025, s * 0.52 + s * 0.025), "6", font=f, fill=ROXO, anchor="mm")
    d.text((s / 2, s * 0.52), "6", font=f, fill="#FFFFFF", anchor="mm")
    return im.resize((size, size), Image.LANCZOS)


def _badge(fg: Image.Image, cx: int, cy: int, th: Theme, size: int = 120) -> None:
    """Selo redondo na divisa: anel na cor do tema + contorno + a logo dentro."""
    d = ImageDraw.Draw(fg)
    r = size // 2
    d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=th.badge, outline=th.line if th.line != th.badge else PRETO,
              width=6)
    inner = size - 26
    fg.alpha_composite(logo(inner), (cx - inner // 2, cy - inner // 2))


# ----------------------------------------------------------------------------- manchete
def _tokens(headline: str, upper: bool) -> list[tuple[str, bool]]:
    out: list[tuple[str, bool]] = []
    hl = False
    for part in re.split(r"(\*)", headline.strip()):
        if part == "*":
            hl = not hl
            continue
        for w in (part.upper() if upper else part).split():
            if out and EMOJI_RE.fullmatch(w):  # emoji gruda na palavra anterior
                out[-1] = (out[-1][0] + "\u00a0" + w, out[-1][1])
            else:
                out.append((w, hl))
    return out


def _runs(word: str) -> list[tuple[str, bool]]:
    out, i = [], 0
    for m in EMOJI_RE.finditer(word):
        if m.start() > i:
            out.append((word[i:m.start()], False))
        out.append((m.group(), True))
        i = m.end()
    if i < len(word):
        out.append((word[i:], False))
    return out


def _wrap(tokens, f, fe, max_w):
    space = f.getlength(" ")
    width = lambda w: sum((fe if e else f).getlength(t) for t, e in _runs(w))  # noqa: E731
    lines, cur, cw = [], [], 0.0
    for w, hl in tokens:
        ww = width(w)
        if cur and cw + space + ww > max_w:
            lines.append(cur)
            cur, cw = [], 0.0
        cw += ww if not cur else space + ww
        cur.append((w, hl, ww))
    if cur:
        lines.append(cur)
    return lines, space


def draw_headline(img: Image.Image, headline: str, box: tuple[int, int, int, int], th: Theme,
                  max_size: int = 78) -> None:
    """Manchete alinhada à esquerda e ao topo da caixa, no maior tamanho que couber."""
    x0, y0, x1, y1 = box
    toks = _tokens(headline, th.upper)
    lh_k = 1.02 if th.font == ANTON else 1.06
    for size in range(max_size, 40, -2):
        f = _font(th.font, size)
        fe = _font(EMOJI_FONT, int(size * 0.82))
        lines, space = _wrap(toks, f, fe, x1 - x0 - 16)
        lh = int(size * lh_k)
        if len(lines) * lh <= y1 - y0:
            break
    d = ImageDraw.Draw(img)
    y = y0
    for line in lines:
        x = x0
        pos = []
        for w, hl, ww in line:
            pos.append((x, w, hl, ww))
            x += ww + space
        if th.hl_bg:  # um bloco por sequência de palavras destacadas (como o <span> do post)
            i = 0
            while i < len(pos):
                if not pos[i][2]:
                    i += 1
                    continue
                j = i
                while j + 1 < len(pos) and pos[j + 1][2]:
                    j += 1
                d.rectangle((pos[i][0] - 12, y + lh * 0.04, pos[j][0] + pos[j][3] + 12, y + lh * 1.0),
                            fill=th.hl_bg)
                i = j + 1
        for xx, w, hl, _ in pos:
            for t, e in _runs(w):
                if e:
                    d.text((xx, y + lh * 0.54), t, font=fe, anchor="lm", embedded_color=True)
                    xx += fe.getlength(t)
                else:
                    d.text((xx, y + lh * 0.54), t, font=f, fill=th.hl_text if hl else th.text, anchor="lm")
                    xx += f.getlength(t)
        y += lh


def _tag(fg: Image.Image, xy: tuple[int, int], text: str, th: Theme, size: int = 34) -> None:
    """Etiqueta "pílula" com contorno grosso, levemente inclinada (como "A VIZINHA VIU")."""
    f = _font(ARCHIVO if th.font == ARCHIVO else ANTON, size)
    w = int(f.getlength(text)) + 60
    h = size + 30
    pad = 20
    t = Image.new("RGBA", (w + pad * 2, h + pad * 2), (0, 0, 0, 0))
    d = ImageDraw.Draw(t)
    if th.tag_tilt:
        d.rounded_rectangle((pad, pad, pad + w, pad + h), h // 2, fill=th.tag_bg, outline=th.line if th.line !=
                            th.tag_bg else PRETO, width=5)
    else:  # plantão: tarja reta
        d.rectangle((pad, pad, pad + w, pad + h), fill=th.tag_bg)
    d.text((pad + w / 2, pad + h / 2 + 1), text, font=f, fill=th.tag_text, anchor="mm")
    if th.tag_tilt:
        t = t.rotate(-th.tag_tilt, resample=Image.BICUBIC, expand=True)
    fg.alpha_composite(t, (xy[0] - pad, xy[1] - pad))


# ----------------------------------------------------------------------------- montagem
def platform_icon(platform: str, size: int) -> Image.Image | None:
    """Ícone simples da plataforma (para indicar a origem do clipe no rodapé)."""
    s = size * 4
    p = platform.lower()
    if p == "youtube":
        im = Image.new("RGBA", (int(s * 1.42), s), (0, 0, 0, 0))
        d = ImageDraw.Draw(im)
        w = im.width
        d.rounded_rectangle((0, s * 0.06, w - 1, s * 0.94), int(s * 0.24), fill="#FF0000")
        d.polygon([(w * 0.40, s * 0.30), (w * 0.40, s * 0.70), (w * 0.68, s * 0.50)], fill="#FFFFFF")
    elif p == "twitch":
        im = Image.new("RGBA", (s, s), (0, 0, 0, 0))
        d = ImageDraw.Draw(im)
        d.rounded_rectangle((0, 0, s - 1, s - 1), int(s * 0.22), fill="#9146FF")
        u = lambda pts: [(x * s, y * s) for x, y in pts]  # noqa: E731
        d.polygon(u([(.22, .15), (.84, .15), (.84, .58), (.64, .78), (.5, .78), (.38, .9), (.38, .78), (.22, .78)]),
                  fill="#FFFFFF")
        d.polygon(u([(.31, .24), (.75, .24), (.75, .54), (.6, .69), (.31, .69)]), fill="#9146FF")
        d.rectangle(u([(.48, .34), (.55, .53)]), fill="#FFFFFF")
        d.rectangle(u([(.62, .34), (.69, .53)]), fill="#FFFFFF")
    elif p == "kick":
        im = Image.new("RGBA", (s, s), (0, 0, 0, 0))
        d = ImageDraw.Draw(im)
        d.rounded_rectangle((0, 0, s - 1, s - 1), int(s * 0.22), fill="#53FC18")
        d.text((s / 2, s * 0.52), "K", font=_font(ARCHIVO, int(s * 0.72)), fill="#000000", anchor="mm")
    else:
        return None
    return im.resize((round(im.width / 4), size), Image.LANCZOS)


def _draw_source(img: Image.Image, x_right: int, y: int, platform: str, channel: str, color: str) -> None:
    """Rodapé "[ícone] canal", alinhado à direita em x_right e centrado em y."""
    d = ImageDraw.Draw(img)
    f = _font(ARCHIVO, 24)
    name = channel.lstrip("@").lower()
    tw = f.getlength(name)
    d.text((x_right, y), name, font=f, fill=color, anchor="rm")
    icon = platform_icon(platform, 34)
    if icon:
        img.alpha_composite(icon, (int(x_right - tw - 12 - icon.width), int(y - icon.height / 2)))
    else:
        d.text((x_right - tw - 10, y), f"{platform.lower()}:", font=f, fill=color, anchor="rm")


def build(theme: str, position: str, headline: str, streamer: str, handle: str, inteiro: bool = False,
          source: tuple[str, str] | None = None) -> tuple[Image.Image, Image.Image, tuple[int, int, int, int], int]:
    """(fundo, frente, caixa_do_video (x,y,w,h), y_da_legenda_falada). Medidas de post de notícia.
    inteiro=True: o clipe entra completo em 16:9 (1080x608), sem cortar as laterais."""
    th = THEMES.get(theme, THEMES["por_do_sol"])
    bg = Image.new("RGBA", (W, H), th.bg)
    fg = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(bg)
    fd = ImageDraw.Draw(fg)
    tag = f"GTA 6 · {streamer.upper()}"
    vh = FULL_H if inteiro else VID_H
    text_h = H - vh - SEAM  # 530 (recortado) ou 734 (inteiro)
    if position == "cima":  # bloco de texto em cima, clipe embaixo
        vy = text_h + SEAM
        seam_y = text_h
        text_top = 0
    else:                   # clipe em cima, texto embaixo (igual ao post)
        vy = 0
        seam_y = vh
        text_top = vh + SEAM
    fd.rectangle((0, seam_y, W, seam_y + SEAM), fill=th.line)
    _badge(fg, W - 56 - 60, seam_y + SEAM // 2, th)
    # padding 64 64 48; etiqueta no topo do bloco de texto (fora do clipe, para não tapar o jogo),
    # manchete logo abaixo e rodapé 24px embaixo
    foot_y = text_top + text_h - 48 - 14
    pad_top = 56 if position != "cima" else 48
    _tag(bg, (58, text_top + pad_top), tag, th)
    head_top = text_top + pad_top + 96
    draw_headline(bg, headline, (64, head_top, W - 64,
                                 foot_y - 40), th, max_size=88 if inteiro else 78)
    d.text((64, foot_y), handle, font=_font(ARCHIVO, 26), fill=th.foot, anchor="lm")
    src_x = W - (200 if position == "cima" else 64)
    if source:  # (plataforma, canal) -> [ícone] canal
        _draw_source(bg, src_x, foot_y, *source, th.foot)
    else:
        d.text((src_x, foot_y), f"Live: {streamer}", font=_font(ARCHIVO, 22), fill=th.foot, anchor="rm")
    return bg, fg, (0, vy, VID_W, vh), vy + vh - 70


def mockup(frame: Path, theme: str, position: str, headline: str, streamer: str, handle: str,
           caption: str | None = None, inteiro: bool = False,
           source: tuple[str, str] | None = None) -> Image.Image:
    """Quadro de exemplo com um frame real do clipe recortado em 4:3 (+ legenda falada simulada)."""
    bg, fg, (x, y, w, h), cap_y = build(theme, position, headline, streamer, handle, inteiro, source)
    fr = Image.open(frame).convert("RGBA")
    fw, fh = fr.size
    cw = int(fh * w / h)
    fr = fr.crop(((fw - cw) // 2, 0, (fw + cw) // 2, fh)).resize((w, h), Image.LANCZOS)
    bg.alpha_composite(fr, (x, y))
    bg.alpha_composite(fg)
    if caption:
        f = _font(Path("C:/Windows/Fonts/ariblk.ttf"), 46)
        ImageDraw.Draw(bg).text((W / 2, cap_y), caption, font=f, fill="#FFFFFF", anchor="mm",
                                stroke_width=7, stroke_fill="#000000")
    return bg.convert("RGB")
