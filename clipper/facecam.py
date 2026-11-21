"""Detecção automática da câmera do streamer.

Ordem de prioridade para decidir o painel de cima de um clipe:
1. Correção manual feita pelo Telegram (vale até o fim da live).
2. Reconhecimento facial: se existem fotos do streamer em rostos/<canal>/, o rosto dele é
   procurado nos quadros do PRÓPRIO clipe (modelo SFace) -> posição exata.
3. FacecamTracker: durante a live, a cada 10-30s olha um quadro e anota onde há rostos.
   A webcam fica no MESMO lugar (num canto) a live inteira; personagens do jogo, menus,
   cutscenes e vídeos assistidos mudam. A posição mais constante é a câmera.
4. Sem certeza: fundo desfocado (melhor que um rosto errado em cima).

Toda correção feita pelo Telegram salva o rosto escolhido em rostos/<canal>/, então o sistema
aprende o rosto do streamer sozinho.

Modelos (OpenCV Zoo): YuNet (detecção) e SFace (reconhecimento), em models/.
Recortes são [x, y, largura, altura] em frações da tela, na proporção do painel de cima.
"""
from __future__ import annotations

import logging
import subprocess
import threading
import time
from collections import deque
from pathlib import Path

import cv2
import numpy as np

from .settings import ROOT

log = logging.getLogger("facecam")

DET_MODEL = ROOT / "models" / "face_detection_yunet_2023mar.onnx"
REC_MODEL = ROOT / "models" / "face_recognition_sface_2021dec.onnx"
_ZOO = "https://github.com/opencv/opencv_zoo/raw/main/models"
# baixados do OpenCV Zoo na primeira execução; o hash garante que o arquivo é exatamente o esperado
MODEL_SOURCES = {
    DET_MODEL: (f"{_ZOO}/face_detection_yunet/{DET_MODEL.name}",
                "8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4"),
    REC_MODEL: (f"{_ZOO}/face_recognition_sface/{REC_MODEL.name}",
                "0ba9fbfa01b5270c96627c4ef784da859931e02f04419c829e83484087c34e79"),
}
REFS_DIR = ROOT / "rostos"
PANEL_ASPECT = 1080 / 730  # proporção do painel de cima no vídeo final
# Quanto abrir a câmera quando achamos a moldura da webcam: até N x a largura do rosto
# (mostra a webcam inteira na maioria dos streamers; sem moldura achada, usa 3,2x)
CAM_ZOOM_OUT = 7.0
MIN_SCORE = 0.85
MATCH = 0.40  # similaridade (cosseno) mínima para considerar "é o streamer" (SFace recomenda 0,363)
FRAME_W, FRAME_H = 960, 540
IMG_EXT = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}

_lock = threading.Lock()
_detector = None
_recognizer = None


# ---------------------------------------------------------------- detecção e reconhecimento
def _model(path: Path) -> str:
    """Caminho do modelo; baixa do OpenCV Zoo (com conferência de SHA-256) se ainda não existir."""
    if not path.exists():
        import hashlib

        import httpx
        url, sha = MODEL_SOURCES[path]
        log.info("baixando modelo %s...", path.name)
        r = httpx.get(url, follow_redirects=True, timeout=120)
        r.raise_for_status()
        if hashlib.sha256(r.content).hexdigest() != sha:
            raise RuntimeError(f"modelo {path.name} baixado com hash diferente do esperado; abortado")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(r.content)
    return str(path)


def _detect_rows(img: np.ndarray, score: float = MIN_SCORE) -> tuple[np.ndarray, list[np.ndarray]]:
    """(imagem reduzida, linhas YuNet [x,y,w,h, 5 pontos, score]) dos rostos não minúsculos."""
    global _detector
    H, W = img.shape[:2]
    scale = FRAME_W / W if W > FRAME_W else 1.0
    small = cv2.resize(img, (int(W * scale), int(H * scale))) if scale != 1.0 else img
    h, w = small.shape[:2]
    with _lock:
        if _detector is None:
            _detector = cv2.FaceDetectorYN.create(_model(DET_MODEL), "", (w, h), MIN_SCORE)
        _detector.setInputSize((w, h))
        _detector.setScoreThreshold(score)
        _, found = _detector.detect(small)
    rows = [f for f in (found if found is not None else []) if f[2] * f[3] >= (w * h) * 0.0015]
    return small, rows


def _norm(small: np.ndarray, row: np.ndarray) -> tuple[float, float, float, float]:
    h, w = small.shape[:2]
    return (float(row[0]) / w, float(row[1]) / h, float(row[2]) / w, float(row[3]) / h)


def _feature(small: np.ndarray, row: np.ndarray) -> np.ndarray:
    global _recognizer
    with _lock:
        if _recognizer is None:
            _recognizer = cv2.FaceRecognizerSF.create(_model(REC_MODEL), "")
        aligned = _recognizer.alignCrop(small, row)
        return _recognizer.feature(aligned).copy()


def _similarity(a: np.ndarray, b: np.ndarray) -> float:
    with _lock:
        return float(_recognizer.match(a, b, cv2.FaceRecognizerSF_FR_COSINE))


def faces(img: np.ndarray) -> list[tuple[float, float, float, float]]:
    small, rows = _detect_rows(img)
    return [_norm(small, r) for r in rows]


def crop_rect(box: tuple[float, float, float, float], W: int = 1920, H: int = 1080) -> list[float]:
    """Janela em volta do rosto (~3x a largura dele), na proporção do painel de cima."""
    x, y, w, h = box[0] * W, box[1] * H, box[2] * W, box[3] * H
    cw = min(W, w * 3.2)
    ch = cw / PANEL_ASPECT
    if ch > H:
        ch = H
        cw = ch * PANEL_ASPECT
    left = min(max(0.0, x + w / 2 - cw / 2), W - cw)
    top = min(max(0.0, y + h * 0.5 - ch * 0.42), H - ch)
    return [round(left / W, 4), round(top / H, 4), round(cw / W, 4), round(ch / H, 4)]


# ---------------------------------------------------------------- moldura da webcam
def find_overlay(frames, box):
    """Borda da webcam em volta do rosto. A moldura fica parada e o jogo se mexe, então a
    mediana do gradiente em vários quadros realça só as bordas fixas.
    frames: imagens BGR do mesmo tamanho; box: rosto (x,y,w,h) em fração.
    Retorna (L,T,R,B) em fração, ou None."""
    H, W = frames[0].shape[:2]
    gx, gy = [], []
    for f in frames:
        g = cv2.cvtColor(f, cv2.COLOR_BGR2GRAY).astype(np.float32)
        gx.append(np.abs(cv2.Sobel(g, cv2.CV_32F, 1, 0, ksize=3)))
        gy.append(np.abs(cv2.Sobel(g, cv2.CV_32F, 0, 1, ksize=3)))
    Gx, Gy = np.median(gx, axis=0), np.median(gy, axis=0)
    fx, fy, fw, fh = box[0] * W, box[1] * H, box[2] * W, box[3] * H

    def best(profile, lo, hi, prefer_far=False):
        lo, hi = int(max(0, lo)), int(min(len(profile) - 1, hi))
        if hi - lo < 3:
            return None
        seg = profile[lo:hi + 1]
        ref = np.median(profile) + 1e-3
        i = int(np.argmax(seg))
        return lo + i if seg[i] > 4 * ref and seg[i] > 12 else None

    # bordas verticais: precisam atravessar toda a altura do rosto (e um pouco mais)
    r0, r1 = int(max(0, fy - 0.3 * fh)), int(min(H, fy + 1.6 * fh))
    colp = Gx[r0:r1].mean(axis=0)
    L = best(colp, fx - 5 * fw, fx - 0.15 * fw)
    R = best(colp, fx + 1.15 * fw, fx + 6 * fw)
    L = 0 if L is None else L + 3
    R = W if R is None else R - 3
    # bordas horizontais: atravessando a largura da webcam achada
    c0, c1 = int(L), int(R)
    rowp = Gy[:, c0:c1].mean(axis=1)
    T = best(rowp, fy - 4 * fh, fy - 0.3 * fh)
    B = best(rowp, fy + 1.3 * fh, fy + 5 * fh)
    T = 0 if T is None else T + 3
    B = H if B is None else B - 4
    if (R - L) < 1.5 * fw or (B - T) < 1.5 * fh or (R - L) * (B - T) > 0.6 * W * H:
        return None
    return (L / W, T / H, R / W, B / H)


def fit_inside(crop, ov, box, aspect=PANEL_ASPECT, zoom_out=CAM_ZOOM_OUT):
    """Recorte dentro da moldura ov=(L,T,R,B): o mais aberto possível (mostra a webcam toda),
    mas no máximo `zoom_out` x a largura do rosto (webcam enorme não fica com o rosto minúsculo)."""
    W, H = 1920, 1080
    L, T, R, B = ov[0] * W, ov[1] * H, ov[2] * W, ov[3] * H
    w = min(R - L, (B - T) * aspect, max(crop[2] * W, box[2] * W * zoom_out))
    h = w / aspect
    fcx = (box[0] + box[2] / 2) * W
    fcy = (box[1] + box[3] / 2) * H
    x, y = fcx - w / 2, fcy - h * 0.42
    x = min(max(L, x), R - w)
    y = min(max(T, y), B - h)
    return [round(x / W, 4), round(y / H, 4), round(w / W, 4), round(h / H, 4)]


# ---------------------------------------------------------------- quadros via ffmpeg (silencioso)
def _grab(path: Path, t: float | None = None) -> np.ndarray | None:
    from .recorder import FFMPEG, NO_WINDOW
    cmd = [FFMPEG, "-nostdin", "-loglevel", "quiet"]
    if t is not None:
        cmd += ["-ss", f"{max(0.0, t):.2f}"]
    cmd += ["-i", str(path), "-frames:v", "1", "-vf", f"scale={FRAME_W}:{FRAME_H}",
            "-f", "rawvideo", "-pix_fmt", "bgr24", "-"]
    r = subprocess.run(cmd, capture_output=True, creationflags=NO_WINDOW)
    if len(r.stdout) != FRAME_W * FRAME_H * 3:
        return None
    return np.frombuffer(r.stdout, np.uint8).reshape(FRAME_H, FRAME_W, 3).copy()


# ---------------------------------------------------------------- rostos de referência
class FaceRefs:
    """Fotos do streamer em rostos/<canal>/ (colocadas por você ou salvas pelas correções)."""

    def __init__(self, slug: str):
        self.dir = REFS_DIR / slug.lstrip("@").lower()
        self.feats: list[np.ndarray] = []
        self.load()

    def load(self) -> None:
        self.feats = []
        if not self.dir.exists():
            return
        for p in sorted(self.dir.iterdir()):
            if p.suffix.lower() not in IMG_EXT:
                continue
            img = cv2.imdecode(np.fromfile(str(p), np.uint8), cv2.IMREAD_COLOR)
            if img is None:
                continue
            small, rows = _detect_rows(img, score=0.6)
            if not rows:
                log.warning("nenhum rosto encontrado na foto de referência %s", p.name)
                continue
            biggest = max(rows, key=lambda r: r[2] * r[3])
            self.feats.append(_feature(small, biggest))
        if self.feats:
            log.info("rostos de referência carregados para %s: %d", self.dir.name, len(self.feats))

    def __bool__(self) -> bool:
        return bool(self.feats)

    def score(self, small: np.ndarray, row: np.ndarray) -> float:
        if not self.feats:
            return 0.0
        f = _feature(small, row)
        return max(_similarity(f, r) for r in self.feats)

    def add_from_frame(self, img: np.ndarray, box: tuple[float, float, float, float]) -> None:
        """Salva o rosto escolhido numa correção como nova referência."""
        H, W = img.shape[:2]
        x, y, w, h = box[0] * W, box[1] * H, box[2] * W, box[3] * H
        pad = 0.6
        x0, y0 = int(max(0, x - w * pad)), int(max(0, y - h * pad))
        x1, y1 = int(min(W, x + w * (1 + pad))), int(min(H, y + h * (1 + pad)))
        crop = img[y0:y1, x0:x1]
        if crop.size == 0:
            return
        self.dir.mkdir(parents=True, exist_ok=True)
        ok, buf = cv2.imencode(".jpg", crop)
        if ok:
            (self.dir / f"auto_{int(time.time())}.jpg").write_bytes(buf.tobytes())
        self.load()


def locate_in_clip(raw: Path, start: float, end: float, refs: FaceRefs, samples: int = 7) -> list[float] | None:
    """Procura o rosto do streamer (pelas referências) nos quadros do próprio clipe."""
    if not refs:
        return None
    hits, frames = [], []
    for t in np.linspace(start + 0.5, max(start + 1, end - 0.5), samples):
        img = _grab(raw, float(t))
        if img is None:
            continue
        frames.append(img)
        small, rows = _detect_rows(img, score=0.7)
        scored = [(refs.score(small, r), r) for r in rows]
        if scored:
            s, r = max(scored, key=lambda x: x[0])
            if s >= MATCH:
                hits.append(_norm(small, r))
    if len(hits) < 2:
        return None
    box = tuple(float(np.median([b[i] for b in hits])) for i in range(4))
    rect = crop_rect(box)  # type: ignore[arg-type]
    # a janela em volta do rosto pode vazar da webcam (pegar jogo/alertas): encaixa na moldura
    ov = find_overlay(frames, box) if len(frames) >= 4 else None
    if ov:
        rect = fit_inside(rect, ov, box)
    log.info("rosto do streamer reconhecido em %d/%d quadros do clipe: %s%s", len(hits), samples, rect,
             " (dentro da moldura da webcam)" if ov else "")
    return rect


def candidates(raw: Path, start: float, end: float, max_n: int = 6):
    """Rostos encontrados no clipe para você escolher (correção pelo Telegram).
    Retorna (quadro anotado com números, quadro limpo, [caixas normalizadas])."""
    frames = [f for f in (_grab(raw, float(t)) for t in np.linspace(start + 1, max(start + 2, end - 1), 4))
              if f is not None]
    if not frames:
        return None, None, []
    boxes: list[tuple[float, float, float, float]] = []
    base = frames[len(frames) // 2]
    for img in [base] + [f for f in frames if f is not base]:
        small, rows = _detect_rows(img, score=0.6)
        for r in rows:
            b = _norm(small, r)
            cx, cy = b[0] + b[2] / 2, b[1] + b[3] / 2
            if all(abs(cx - (o[0] + o[2] / 2)) > o[2] * 0.6 or abs(cy - (o[1] + o[3] / 2)) > o[3] * 0.6
                   for o in boxes):
                boxes.append(b)
    boxes = sorted(boxes, key=lambda b: -b[2] * b[3])[:max_n]
    annotated = base.copy()
    for i, (x, y, w, h) in enumerate(boxes, 1):
        p0 = (int(x * FRAME_W), int(y * FRAME_H))
        p1 = (int((x + w) * FRAME_W), int((y + h) * FRAME_H))
        cv2.rectangle(annotated, p0, p1, (0, 229, 255), 3)
        label_org = (p0[0], max(28, p0[1] - 8))
        cv2.putText(annotated, str(i), label_org, cv2.FONT_HERSHEY_DUPLEX, 1.1, (0, 0, 0), 6)
        cv2.putText(annotated, str(i), label_org, cv2.FONT_HERSHEY_DUPLEX, 1.1, (0, 229, 255), 2)
    return annotated, base, boxes


# ---------------------------------------------------------------- aprendizado durante a live
def _cluster(samples: list[list[tuple]]) -> list[dict]:
    clusters: list[dict] = []
    for si, fs in enumerate(samples):
        for (x, y, w, h) in fs:
            cx, cy = x + w / 2, y + h / 2
            for c in clusters:
                if abs(c["cx"] - cx) < max(c["w"], w) * 0.6 and abs(c["cy"] - cy) < max(c["h"], h) * 0.6:
                    c["boxes"].append((x, y, w, h))
                    c["samples"].add(si)
                    n = len(c["boxes"])
                    c["cx"] += (cx - c["cx"]) / n
                    c["cy"] += (cy - c["cy"]) / n
                    break
            else:
                clusters.append({"cx": cx, "cy": cy, "w": w, "h": h, "boxes": [(x, y, w, h)], "samples": {si}})
    return clusters


def _median_box(boxes: list[tuple]) -> tuple[float, float, float, float]:
    return tuple(float(np.median([b[i] for b in boxes])) for i in range(4))  # type: ignore[return-value]


class FacecamTracker:
    """Aprende onde fica a webcam de um canal ao longo da live."""

    def __init__(self, refs: FaceRefs | None = None, window_s: int = 15 * 60, min_samples: int = 12,
                 presence: float = 0.6):
        self.refs = refs
        self.samples: deque[tuple[float, list[tuple]]] = deque()
        self.matched: deque[tuple[float, tuple]] = deque(maxlen=5)  # rosto reconhecido pelas referências
        self.window_s, self.min_samples, self.presence = window_s, min_samples, presence
        self.override: list[float] | None = None  # correção manual (vale até reiniciar)
        self.override_none = False  # correção manual "sem câmera"

    def set_override(self, rect: list[float] | None) -> None:
        self.override, self.override_none = rect, rect is None

    def add_frame(self, img: np.ndarray) -> None:
        now = time.time()
        small, rows = _detect_rows(img)
        self.samples.append((now, [_norm(small, r) for r in rows]))
        if self.refs and rows:
            s, r = max(((self.refs.score(small, r), r) for r in rows), key=lambda x: x[0])
            if s >= MATCH:
                self.matched.append((now, _norm(small, r)))
        while self.samples and self.samples[0][0] < now - self.window_s:
            self.samples.popleft()

    def add_segment(self, seg: Path) -> None:
        img = _grab(seg)
        if img is not None:
            self.add_frame(img)

    def ready(self) -> bool:
        return len(self.samples) >= self.min_samples or bool(self.matched)

    def position(self) -> list[float] | None:
        if self.override or self.override_none:
            return self.override
        recent = [b for t, b in self.matched if t > time.time() - 600]
        if recent:
            return crop_rect(_median_box(recent))
        if len(self.samples) < self.min_samples:
            return None
        samples = [fs for _, fs in self.samples]
        best = None
        for c in _cluster(samples):
            ratio = len(c["samples"]) / len(samples)
            # webcam de streamer fica num CANTO da tela; rostos no meio costumam ser vídeo
            # assistido (react) ou cena do jogo. Rosto central só vale se for fixo por muito tempo.
            corner = min(c["cx"], 1 - c["cx"]) < 0.35 and min(c["cy"], 1 - c["cy"]) < 0.35
            ok = ratio >= self.presence if corner else (ratio >= 0.9 and len(samples) >= 30)
            if ok and (best is None or (corner, ratio) > best[0]):
                best = ((corner, ratio), c)
        if not best:
            return None
        return crop_rect(_median_box(best[1]["boxes"]))

    def status(self) -> str:
        if self.override_none:
            return "sem câmera (escolha manual)"
        if self.override:
            return "câmera corrigida manualmente"
        if self.matched:
            return "rosto do streamer reconhecido"
        if self.position():
            return "câmera localizada"
        if len(self.samples) < self.min_samples:
            return f"aprendendo ({len(self.samples)}/{self.min_samples})"
        return "sem webcam fixa"
