"""Edição final: vídeo vertical 1080x1920 com gancho, legendas e marca d'água."""
from __future__ import annotations

import logging
import subprocess
from dataclasses import replace
from pathlib import Path

from .curator import Caption, Decision
from .recorder import FFMPEG, NO_WINDOW
from .settings import Channel

log = logging.getLogger("render")

W, H = 1080, 1920
CAM_H = 730  # altura da facecam no layout "facecam"
# área segura do TikTok: o topo (~250px, "Seguindo | Para você"), a base (~420px, legenda do post) e a
# coluna da direita (~140px, curtir/comentar) ficam cobertos pela interface. O título fica abaixo do topo.
HOOK_SAFE_Y = 300
ZOOM = 1.25  # zoom do layout "auto" (corta um pouco as laterais pra ficar maior)
MAX_MB = 48  # limite do Telegram é 50MB


def _ts(t: float) -> str:
    t = max(0.0, t)
    h, rem = divmod(t, 3600)
    m, s = divmod(rem, 60)
    return f"{int(h)}:{int(m):02d}:{s:05.2f}"


def _esc(text: str) -> str:
    return text.replace("\\", "").replace("{", "(").replace("}", ")").replace("\n", " ")


# ---------------------------------------------------------------------------------------------
# Estilos de legenda (config.toml -> [geral] estilo_legenda). Cores ASS: &HAABBGGRR.
#   classico  : gancho na divisa câmera/jogo, legenda embaixo (o original)
#   por_do_sol: legenda na divisa em etiquetas rosa/laranja (cores da identidade)
#   neon      : legenda na divisa, texto branco com brilho rosa, destaque ciano
#   karaoke   : legenda na divisa, palavra falada acende em amarelo
#   faixa     : faixa preta na divisa com bordas pôr do sol, texto branco/amarelo
#   hq        : balão de quadrinho branco com borda preta, inclinado
# ---------------------------------------------------------------------------------------------
PINK, ORANGE, YELLOW, CYAN, PURPLE = "&H009A4FFF", "&H004099FF", "&H0000E5FF", "&H00FFE522", "&H0058143A"
MAGENTA, BLACK, WHITE = "&H00D02FFF", "&H00000000", "&H00FFFFFF"
STYLE_NAMES = ("classico", "por_do_sol", "neon", "karaoke", "faixa", "hq")
_FMT = ("Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, "
        "Shadow, Alignment, MarginL, MarginR, MarginV, Encoding")


def _st(name: str, size: int, text: str, outline: str, back: str = "&H80000000", box: bool = False,
        out_w: float = 7, shadow: float = 3, font: str = "Arial Black", spacing: float = 0) -> str:
    return (f"Style: {name},{font},{size},{text},{text},{outline},{back},1,0,0,0,100,100,{spacing},0,"
            f"{3 if box else 1},{out_w},{shadow},5,60,60,0,1")


def _styles(style: str) -> list[str]:
    mark = "Style: Mark,Arial,34,&H60FFFFFF,&H60FFFFFF,&H90000000,&H00000000,1,0,0,0,100,100,0,0,1,2,0,8,0,0,0,1"
    hook_white = _st("Hook", 60, BLACK, WHITE, BLACK, box=True, out_w=14, shadow=0)
    s = {
        "classico": [hook_white, _st("Cap", 76, WHITE, BLACK), _st("CapHi", 76, YELLOW, BLACK)],
        "por_do_sol": [_st("Hook", 56, BLACK, WHITE, PINK, box=True, out_w=14, shadow=6),
                       _st("Cap", 66, WHITE, PINK, PURPLE, box=True, out_w=16, shadow=7),
                       _st("CapHi", 66, WHITE, ORANGE, PURPLE, box=True, out_w=16, shadow=7)],
        "neon": [_st("Hook", 60, CYAN, MAGENTA, BLACK, out_w=5, shadow=0),
                 _st("Cap", 78, WHITE, MAGENTA, BLACK, out_w=6, shadow=0),
                 _st("CapHi", 78, CYAN, MAGENTA, BLACK, out_w=6, shadow=0)],
        # título em etiqueta rosa (identidade) com sombra roxa, para não parecer legenda
        "karaoke": [_st("Hook", 66, WHITE, PINK, PURPLE, box=True, out_w=18, shadow=8), _st("Cap", 74, WHITE, BLACK, out_w=8, shadow=4)],
        "faixa": [_st("Hook", 56, YELLOW, BLACK, BLACK, box=True, out_w=14, shadow=0),
                  _st("Cap", 64, WHITE, BLACK, out_w=0, shadow=0, spacing=1),
                  _st("CapHi", 64, YELLOW, BLACK, out_w=0, shadow=0, spacing=1),
                  _st("Band", 10, BLACK, BLACK, out_w=0, shadow=0)],
        "hq": [_st("Hook", 54, BLACK, YELLOW, BLACK, box=True, out_w=14, shadow=0),
               _st("HookB", 54, "&HFF000000", BLACK, BLACK, box=True, out_w=20, shadow=0),
               _st("Cap", 64, BLACK, WHITE, BLACK, box=True, out_w=16, shadow=0),
               _st("CapHi", 64, BLACK, YELLOW, BLACK, box=True, out_w=16, shadow=0),
               _st("CapB", 64, "&HFF000000", BLACK, BLACK, box=True, out_w=23, shadow=0)],
    }
    return s.get(style, s["classico"]) + [mark]


def _rect(w: int, h: int) -> str:
    return f"m 0 0 l {w} 0 {w} {h} 0 {h}"


def _ass(dec: Decision, ch: Channel, handle: str, style: str = "classico", hook_secs: float = 0) -> str:
    dur = dec.end - dec.start
    style = style if style in STYLE_NAMES else "classico"
    facecam = bool(ch.layout == "facecam" and ch.facecam)
    if facecam:
        seam, wm_y = CAM_H, 30
    else:
        fg_h = int(round(W * ZOOM * 9 / 16 / 2) * 2)
        top = (H - fg_h) // 2
        seam, wm_y = top + fg_h, top - 330
    if style == "classico":
        hook_y, cap_y = (CAM_H, 1380) if facecam else (top - 70, top + fg_h + 110)
    else:  # legenda na divisa câmera/jogo
        cap_y = seam
        # título temporário: no mesmo lugar da legenda (que só começa quando ele sai);
        # título fixo no vídeo todo: no topo, dentro da área segura do TikTok
        hook_y = cap_y if hook_secs > 0 else (HOOK_SAFE_Y if facecam else top - 70)
    # enquanto o título ocupa a divisa, a legenda espera
    cap_from = hook_secs if (style != "classico" and hook_secs > 0 and dec.hook.strip()) else 0.0

    lines = ["[Script Info]", "ScriptType: v4.00+", f"PlayResX: {W}", f"PlayResY: {H}", "WrapStyle: 0",
             "ScaledBorderAndShadow: yes", "", "[V4+ Styles]", _FMT, *_styles(style), "",
             "[Events]", "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text"]
    span = f"{_ts(0)},{_ts(dur)}"
    # título: só nos primeiros hook_secs segundos (some com fade); 0 = o vídeo todo
    hspan = f"{_ts(0)},{_ts(min(dur, hook_secs))}" if hook_secs > 0 else span
    fade = "\\fad(0,300)\\fscx75\\fscy75\\t(0,140,\\fscx100\\fscy100)" if hook_secs > 0 else ""
    hook = _esc(dec.hook).strip() if hook_secs >= 0 else ""  # -1 = sem título
    hpos = "{\\pos(540,%d)%s}"
    if not hook:
        pass
    elif style == "hq":
        lines.append(f"Dialogue: 3,{hspan},HookB,,0,0,0,,{hpos % (hook_y, '\\frz2' + fade)}{hook}")
        lines.append(f"Dialogue: 4,{hspan},Hook,,0,0,0,,{hpos % (hook_y, '\\frz2' + fade)}{hook}")
    elif style == "neon":
        lines.append(f"Dialogue: 4,{hspan},Hook,,0,0,0,,{hpos % (hook_y, '\\blur3' + fade)}{hook}")
    else:
        lines.append(f"Dialogue: 4,{hspan},Hook,,0,0,0,,{hpos % (hook_y, fade)}{hook}")
    if handle:
        lines.append(f"Dialogue: 1,{span},Mark,,0,0,0,,{{\\an8\\pos(540,{wm_y})}}{_esc(handle)}")
    if style == "faixa":  # faixa preta de 150px na divisa, com linhas pôr do sol em cima e embaixo
        bh = 150
        y0 = seam - bh // 2
        lines += [
            f"Dialogue: 0,{span},Band,,0,0,0,,{{\\an7\\pos(0,{y0})\\c&H000000&\\alpha&H18&\\p1}}{_rect(W, bh)}{{\\p0}}",
            f"Dialogue: 1,{span},Band,,0,0,0,,{{\\an7\\pos(0,{y0})\\c{PINK}\\p1}}{_rect(W, 6)}{{\\p0}}",
            f"Dialogue: 1,{span},Band,,0,0,0,,{{\\an7\\pos(0,{y0 + bh - 6})\\c{ORANGE}\\p1}}{_rect(W, 6)}{{\\p0}}",
        ]

    caps: list[Caption] = sorted(
        (c for c in dec.captions if c.end > dec.start and c.start < dec.end), key=lambda c: c.start
    )
    pop = r"\fscx85\fscy85\t(0,90,\fscx100\fscy100)"
    pos = f"\\pos(540,{cap_y})"
    for i, c in enumerate(caps):
        s = c.start - dec.start
        e = c.end - dec.start
        nxt = caps[i + 1].start - dec.start if i + 1 < len(caps) else dur
        e = min(max(e, s + 0.6), nxt)  # mínimo 0,6s na tela, sem sobrepor a próxima
        s = max(s, cap_from)
        if e - s < 0.3:
            continue
        text = _esc(c.text.upper())
        if style == "karaoke":  # divide o tempo do trecho entre as palavras e acende a da vez
            words = text.split()
            step = (e - s) / max(1, len(words))
            for k in range(len(words)):
                parts = [f"{{\\c{YELLOW}\\fscx112\\fscy112}}{w}{{\\r}}" if j == k else w
                         for j, w in enumerate(words)]
                anim = pop if k == 0 else ""
                lines.append(f"Dialogue: 2,{_ts(s + k * step)},{_ts(s + (k + 1) * step)},Cap,,0,0,0,,"
                             f"{{{pos}{anim}}}{' '.join(parts)}")
            continue
        name = "CapHi" if (i % 2 if style == "por_do_sol" else i % 3 == 2) else "Cap"
        extra = r"\blur3" if style == "neon" else ""
        if style == "hq":
            extra = f"\\frz{-2 if i % 2 else 2}"
            lines.append(f"Dialogue: 2,{_ts(s)},{_ts(e)},CapB,,0,0,0,,{{{pos}{extra}{pop}}}{text}")
        lines.append(f"Dialogue: 3,{_ts(s)},{_ts(e)},{name},,0,0,0,,{{{pos}{extra}{pop}}}{text}")
    return "\n".join(lines) + "\n"


def _filter(ch: Channel, dur: float) -> str:
    if ch.layout == "facecam" and ch.facecam:
        fx, fy, fw, fh = ch.facecam
        gh = H - CAM_H
        return (
            "[0:v]fps=30,split=2[a][b];"
            f"[a]crop=iw*{fw}:ih*{fh}:iw*{fx}:ih*{fy},scale={W}:{CAM_H}:force_original_aspect_ratio=increase,"
            f"crop={W}:{CAM_H},setsar=1[cam];"
            f"[b]crop=ih*{W}/{gh}:ih,scale={W}:{gh},setsar=1[game];"
            f"[cam][game]vstack[st];{_sunset(dur)};"
            f"[st][sun]overlay=0:{CAM_H - SUN_H // 2}:shortest=1,subtitles=subs.ass[v]"
        )
    fg_w = int(round(W * ZOOM / 2) * 2)
    fg_h = int(round(W * ZOOM * 9 / 16 / 2) * 2)
    return (
        "[0:v]fps=30,split=2[bg][fg];"
        f"[bg]scale={W // 4}:{H // 4}:force_original_aspect_ratio=increase,crop={W // 4}:{H // 4},"
        f"boxblur=8:2,eq=brightness=-0.12,scale={W}:{H},setsar=1[bgb];"
        f"[fg]scale={fg_w}:-2,crop={W}:ih,setsar=1[fgs];"
        f"[bgb][fgs]overlay=(W-w)/2:(H-h)/2[st];{_sunset(dur)};"
        f"[st][sun]overlay=0:{(H + fg_h) // 2 - SUN_H // 2}:shortest=1,subtitles=subs.ass[v]"
    )


SUN_H = 8  # faixa "pôr do sol" (detalhe da identidade visual)


def _sunset(dur: float) -> str:
    return (f"gradients=s={W}x{SUN_H}:c0=0xFF4F9A:c1=0xFF9940:nb_colors=2:x0=0:y0=0:x1={W}:y1=0:"
            f"speed=0:r=30:d={dur + 1:.2f},format=yuv420p[sun]")


def _headline(dec: Decision, ch: Channel) -> str:
    """Manchete da IA; sem ela (clipe antigo/sem IA), usa o gancho em letra normal."""
    if dec.headline.strip():
        return dec.headline.strip()
    h = (dec.hook or f"{ch.name} no GTA 6").strip()
    return h[:1].upper() + h[1:].lower() if h.isupper() else h


def _ass_news(dec: Decision, cap_y: int) -> str:
    """Legendas da fala (karaokê: a palavra da vez acende em amarelo) por cima do clipe, 4:5."""
    from .card import H as NH
    dur = dec.end - dec.start
    lines = ["[Script Info]", "ScriptType: v4.00+", f"PlayResX: {W}", f"PlayResY: {NH}", "WrapStyle: 0",
             "ScaledBorderAndShadow: yes", "", "[V4+ Styles]", _FMT,
             _st("Cap", 50, WHITE, BLACK, out_w=6, shadow=2), "",
             "[Events]", "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text"]
    caps = sorted((c for c in dec.captions if c.end > dec.start and c.start < dec.end), key=lambda c: c.start)
    pos = f"\\pos(540,{cap_y})"
    pop = r"\fscx88\fscy88\t(0,90,\fscx100\fscy100)"
    for i, c in enumerate(caps):
        s, e = c.start - dec.start, c.end - dec.start
        nxt = caps[i + 1].start - dec.start if i + 1 < len(caps) else dur
        e = min(max(e, s + 0.6), nxt)
        if e - s < 0.3:
            continue
        words = _esc(c.text.upper()).split()
        step = (e - s) / max(1, len(words))
        for k in range(len(words)):
            parts = [f"{{\\c{YELLOW}}}{w}{{\\r}}" if j == k else w for j, w in enumerate(words)]
            lines.append(f"Dialogue: 2,{_ts(s + k * step)},{_ts(s + (k + 1) * step)},Cap,,0,0,0,,"
                         f"{{{pos}{pop if k == 0 else ''}}}{' '.join(parts)}")
    return "\n".join(lines) + "\n"


def _render_news(raw: Path, dec: Decision, ch: Channel, handle: str, out: Path, news: dict) -> list[str]:
    """Layout notícia: camadas do card.py + clipe (inteiro 16:9 ou recortado) + legendas."""
    from .card import build
    work = out.parent
    bg, fg, (x, y, w, h), cap_y = build(news.get("theme", "por_do_sol"), news.get("position", "baixo"),
                                        _headline(dec, ch), ch.name, handle, bool(news.get("full", True)),
                                        (ch.platform, ch.slug))
    bg.save(work / "noticia_fundo.png")
    fg.save(work / "noticia_frente.png")
    (work / "subs.ass").write_text(_ass_news(dec, cap_y), encoding="utf-8")
    fit = (f"scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2"
           if news.get("full", True) else f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h}")
    dur = dec.end - dec.start
    return [FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
            "-ss", f"{dec.start:.2f}", "-t", f"{dur:.2f}", "-i", str(raw.resolve()),
            "-loop", "1", "-framerate", "30", "-i", "noticia_fundo.png",
            "-loop", "1", "-framerate", "30", "-i", "noticia_frente.png",
            "-filter_complex",
            f"[0:v]fps=30,{fit},setsar=1[clip];[1:v]format=rgba[bg];[2:v]format=rgba[fg];"
            f"[bg][clip]overlay={x}:{y}:shortest=1[a];[a][fg]overlay=0:0:shortest=1,"
            f"subtitles=subs.ass,format=yuv420p[v]",
            "-map", "[v]", "-map", "0:a:0?", "-t", f"{dur:.2f}"]


def render(raw: Path, dec: Decision, ch: Channel, handle: str, out: Path,
           facecam_hint: list[float] | None = None, style: str = "classico", hook_secs: float = 0,
           news: dict | None = None) -> Path:
    work = out.parent
    if news:  # layout notícia (4:5): a facecam não importa, o clipe entra inteiro
        return _encode(_render_news(raw, dec, ch, handle, out, news), out)
    # layout: "facecam" + coordenadas fixas = usa as coordenadas; "fundo" = sempre fundo desfocado;
    # "auto" (padrão) = posição da webcam aprendida durante a live (facecam_hint). Enquanto não
    # aprendeu, ou se não há webcam fixa, usa fundo desfocado (melhor que um rosto errado em cima).
    if not (ch.layout == "facecam" and ch.facecam) and ch.layout != "fundo":
        fc = facecam_hint
        ch = replace(ch, layout="facecam", facecam=fc) if fc else replace(ch, layout="fundo")
    (work / "subs.ass").write_text(_ass(dec, ch, handle, style, hook_secs), encoding="utf-8")
    dur = dec.end - dec.start
    base = [FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-ss", f"{dec.start:.2f}", "-t", f"{dur:.2f}",
            "-i", str(raw.resolve()), "-filter_complex", _filter(ch, dur), "-map", "[v]", "-map", "0:a:0?"]
    return _encode(base, out)


def _encode(base: list[str], out: Path) -> Path:
    """Codifica (GPU, senão CPU) e recomprime se passar do limite do Telegram."""
    work = out.parent
    audio = ["-c:a", "aac", "-b:a", "160k", "-ar", "44100", "-movflags", "+faststart", str(out.resolve())]

    def enc(vbit: str) -> list[list[str]]:
        return [
            ["-c:v", "h264_nvenc", "-preset", "p5", "-rc", "vbr", "-cq", "23", "-b:v", vbit,
             "-maxrate", vbit, "-bufsize", "10M", "-pix_fmt", "yuv420p"],
            ["-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-maxrate", vbit, "-bufsize", "10M",
             "-pix_fmt", "yuv420p"],
        ]

    for vbit in ("4500k", "3000k"):
        for v in enc(vbit):
            r = subprocess.run(base + v + audio, cwd=work, capture_output=True, creationflags=NO_WINDOW)
            if r.returncode == 0:
                break
            log.warning("encoder %s falhou: %s", v[1], r.stderr.decode(errors="ignore")[-300:])
        else:
            raise RuntimeError("render falhou")
        if out.stat().st_size / 1e6 <= MAX_MB:
            return out
        log.info("vídeo grande (%.0fMB), recomprimindo", out.stat().st_size / 1e6)
    return out
