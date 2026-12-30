"""Sinematik işleme (isteğe bağlı): sıcak renk tonu, vinyet, film greni,
temaya göre süzülen parçacıklar (şöminede kıvılcım, kışta kar, diğerlerinde ışık tozu) ve
mum/şömine sahnelerinde hafif ışık titreşimi.

Her hareket döngü süresine (L) tam bölünen periyotlarla tanımlanır: klip sonsuz tekrarlandığında
ne kayma ne de parçacıklar atlar. Parçacıklar numpy ile düşük çözünürlükte çizilip ffmpeg'e boru
ile verilir ve "screen" karışımıyla eklenir (siyah = etkisiz).
"""
from __future__ import annotations

import math
import subprocess
import threading
from pathlib import Path

import numpy as np

from . import media

PW, PH = 640, 360          # parçacık katmanı çözünürlüğü (yumuşak ışık için büyütülür)
PARTICLE_FPS = 15          # parçacık katmanı kare hızı (ana video 30 fps; araya kare tekrar edilir)
IMAGE_LOOP_SEC = 40.0      # yapay zeka görselinden yapılan döngünün süresi

# tema -> parçacık türü
THEME_PARTICLES = {"fireplace": "embers", "candlelight": "embers", "winter": "snow",
                   "rain": None, "rainy_bar": None, "christmas": "snow",
                   "city_night": "dust"}
FLICKER_THEMES = {"fireplace", "candlelight"}
# parçacık türü -> (renk çarpanları r, g, b)
TINT = {"embers": (1.0, 0.55, 0.18), "snow": (0.95, 0.97, 1.0), "dust": (1.0, 0.86, 0.62)}


def particles_for(theme_key: str | None) -> str | None:
    return THEME_PARTICLES.get(theme_key or "", "dust")


def _sprite(radius: float) -> np.ndarray:
    r = max(1, int(math.ceil(radius * 2.5)))
    yy, xx = np.mgrid[-r:r + 1, -r:r + 1]
    return np.exp(-(xx ** 2 + yy ** 2) / (2 * radius ** 2)).astype(np.float32)


class _Particles:
    """Periyodik (L saniyede bir aynı hâle dönen) parçacık alanı."""

    def __init__(self, kind: str, length: float, seed: int = 7, size: tuple[int, int] = (PW, PH),
                 lights: np.ndarray | None = None):
        rng = np.random.default_rng(seed)
        self.kind, self.L = kind, length
        self.w, self.h = size
        PW, PH = size  # noqa: N806 — bu katmanın çözünürlüğü
        if kind == "snow":
            n, travel, sizes, bright = 140, (10.0, 22.0), (0.8, 2.6), (0.35, 0.85)
        elif kind == "xmas_snow":   # tablo sahnesi: belirgin, bol kar (yakındaki iri, uzaktaki ince taneler)
            n, travel, sizes, bright = 320, (7.0, 16.0), (1.0, 3.4), (0.55, 1.0)
        elif kind == "embers":
            n, travel, sizes, bright = 40, (7.0, 14.0), (1.0, 2.0), (1.0, 1.6)
        else:  # dust: büyük, soluk, yavaş bokeh
            n, travel, sizes, bright = 40, (25.0, 60.0), (1.5, 5.0), (0.08, 0.28)
        self.n = n
        self.x0 = rng.uniform(0, PW, n)
        self.y0 = rng.uniform(0, PH, n)
        # bir geçişin süresi -> döngüde tam sayı kadar geçiş (periyodiklik)
        self.cycles = np.maximum(1, np.round(length / rng.uniform(*travel, n))).astype(int)
        self.sway_k = rng.integers(1, 4, n)                       # yatay salınım (tam sayı periyot)
        self.sway_a = rng.uniform(4, 18, n) * (2.0 if kind == "dust" else 1.0)
        self.phase = rng.uniform(0, 2 * math.pi, n)
        self.off = rng.uniform(0, 1, n)                           # her parçacık geçişin farklı yerinde
        self.flick_k = rng.integers(3, 12, n)                     # parlaklık titreşimi
        self.bright = rng.uniform(*bright, n)
        self.radius = rng.uniform(*sizes, n)
        self.sprites = [_sprite(r) for r in self.radius]
        if kind == "embers":  # kıvılcımlar alttan doğar ve sönerek yükselir
            self.x0 = rng.uniform(PW * 0.15, PW * 0.85, n)
        if kind == "dust":    # toz yönü rastgele (yukarı/aşağı), çok yavaş: döngüde en fazla bir tur
            self.dy = rng.choice([-1, 1], n)
            self.cycles = np.ones(n, dtype=int)
        # pırıltı: resimdeki ışık noktalarında yerinde yanıp sönen küçük yıldızlar (kayma yok)
        self.lights = lights if lights is not None else np.zeros((0, 2))
        m = len(self.lights)
        self.tw_k = rng.integers(2, 9, m)                # döngüde tam sayı kez parlar (periyodik)
        self.tw_phase = rng.uniform(0, 2 * math.pi, m)
        self.tw_bright = rng.uniform(0.8, 1.4, m)
        self.tw_sprites = [_sprite(r) for r in rng.uniform(1.0, 2.0, m)]

    def _stamp(self, img: np.ndarray, s: np.ndarray, x: float, y: float, b: float) -> None:
        PW, PH = self.w, self.h  # noqa: N806
        r = s.shape[0] // 2
        xi, yi = int(round(x)), int(round(y))
        x1, y1, x2, y2 = xi - r, yi - r, xi + r + 1, yi + r + 1
        if x2 <= 0 or y2 <= 0 or x1 >= PW or y1 >= PH:
            return
        sx1, sy1 = max(0, -x1), max(0, -y1)
        sx2, sy2 = s.shape[1] - max(0, x2 - PW), s.shape[0] - max(0, y2 - PH)
        img[max(0, y1):min(PH, y2), max(0, x1):min(PW, x2)] += b * s[sy1:sy2, sx1:sx2]

    def frame(self, t: float) -> np.ndarray:
        PW, PH = self.w, self.h  # noqa: N806
        img = np.zeros((PH, PW), np.float32)
        u = t / self.L
        tau = 2 * math.pi * u
        for j in range(len(self.lights)):   # pırıltılar: kısa, keskin parlamalar
            sp = max(0.0, math.sin(self.tw_k[j] * tau + self.tw_phase[j])) ** 6
            if sp > 0.02:
                self._stamp(img, self.tw_sprites[j], self.lights[j][0], self.lights[j][1], self.tw_bright[j] * sp)
        for i in range(self.n):
            prog = (u * self.cycles[i] + self.off[i]) % 1.0
            sway = self.sway_a[i] * math.sin(self.sway_k[i] * tau + self.phase[i])
            b = self.bright[i]
            if self.kind in ("snow", "xmas_snow"):
                y = (self.y0[i] + prog * (PH + 20)) % (PH + 20) - 10
                x = (self.x0[i] + sway) % PW
            elif self.kind == "embers":
                y = PH + 10 - prog * (PH * 0.75)
                x = self.x0[i] + sway * 1.5
                b *= (1 - prog) ** 1.5 * (0.75 + 0.25 * math.sin(self.flick_k[i] * tau + self.phase[i]))
            else:
                x = (self.x0[i] + sway) % PW
                y = (self.y0[i] + self.dy[i] * prog * PH) % PH
                b *= 0.6 + 0.4 * math.sin(self.flick_k[i] * tau / 2 + self.phase[i]) ** 2
            self._stamp(img, self.sprites[i], x, y, b)
        return (np.clip(img, 0, 1) * 255).astype(np.uint8)


def _fit(size: tuple[int, int]) -> str:
    """Sabit kadraj: kamera hareketi yok (yalnızca boyuta oturt)."""
    w, h = size
    return f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h}"


GRADE = ("colorbalance=rs=0.035:gs=0.008:bs=-0.04:rm=0.03:gm=0.005:bm=-0.03:rh=0.02:bh=-0.02,"
         "eq=contrast=1.04:saturation=1.06")


def cinematic(src: Path, out: Path, size: tuple[int, int] = (1920, 1080), theme_key: str | None = None,
              length: float | None = None, seed: int = 7) -> Path:
    """Video ya da görselden sinematik, dikişsiz döngü klibi üret (sessiz)."""
    w, h = size
    is_image = src.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp")
    L = length or (IMAGE_LOOP_SEC if is_image else media.duration(src))
    L = round(L * media.FPS) / media.FPS
    kind = particles_for(theme_key)
    flicker = (theme_key in FLICKER_THEMES)
    inp = (["-loop", "1", "-framerate", str(media.FPS), "-t", f"{L:.3f}", "-i", str(src)] if is_image
           else ["-i", str(src)])
    chain = (f"[0:v]fps={media.FPS},trim=0:{L:.3f},setpts=PTS-STARTPTS,{_fit(size)},{GRADE}"
             + (f",eq=brightness='0.012*sin(2*PI*7*t/{L:.3f})+0.008*sin(2*PI*17*t/{L:.3f})':eval=frame"
                if flicker else "")
             + ",format=gbrp[base]")
    if kind:
        r, g, b = TINT[kind]
        chain += (f";[1:v]fps={media.FPS},scale={w}:{h}:flags=bicubic,format=gbrp,"
                  f"colorchannelmixer=rr={r}:gg={g}:bb={b}[parts];"
                  "[base][parts]blend=all_mode=screen[mix];[mix]")
    else:
        chain += ";[base]"
    chain += "vignette=PI/5,noise=alls=4:allf=t,format=yuv420p[out]"
    cmd = ["ffmpeg", "-y", *inp]
    if kind:
        cmd += ["-f", "rawvideo", "-pix_fmt", "gray", "-s", f"{PW}x{PH}", "-r", str(PARTICLE_FPS), "-i", "-"]
    tmp = out.with_name(out.stem + ".part.mp4")
    cmd += ["-filter_complex", chain, "-map", "[out]", "-an", "-t", f"{L:.3f}", "-c:v", "libx264",
            "-preset", "veryfast", "-crf", "19", "-g", str(media.FPS * 2), "-pix_fmt", "yuv420p", str(tmp)]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE if kind else subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    err: list[bytes] = []
    reader = threading.Thread(target=lambda: err.append(proc.stderr.read()), daemon=True)
    reader.start()
    try:
        if kind:
            field = _Particles(kind, L, seed)
            try:
                for k in range(int(round(L * PARTICLE_FPS))):
                    proc.stdin.write(field.frame(k / PARTICLE_FPS).tobytes())
            except BrokenPipeError:
                pass
            finally:
                proc.stdin.close()
        rc = proc.wait()
        reader.join(timeout=5)
        if rc != 0:
            raise media.MediaError("Sinematik işleme başarısız:\n" + (err[0] if err else b"").decode(
                errors="replace")[-1500:])
        tmp.replace(out)
    finally:
        tmp.unlink(missing_ok=True)
    return out


PAINT_W, PAINT_H = 960, 540   # tablo katmanı: pırıltılar keskin kalsın diye daha yüksek çözünürlük
PAINTING_LOOP_SEC = 30.0


def light_points(image: Path, n: int = 320, seed: int = 3) -> np.ndarray:
    """Tablodaki sıcak ışık noktaları (pencereler, peri ışıkları, fenerler): pırıltı yerleri."""
    from PIL import Image
    im = Image.open(image).convert("RGB")
    W, H = im.size  # noqa: N806
    scale = max(PAINT_W / W, PAINT_H / H)   # _fit ile aynı: kapla ve ortadan kırp
    im = im.resize((round(W * scale), round(H * scale)))
    left, top = (im.width - PAINT_W) // 2, (im.height - PAINT_H) // 2
    a = np.asarray(im.crop((left, top, left + PAINT_W, top + PAINT_H)), dtype=np.float32) / 255.0
    lum = a.mean(axis=2)
    warm = (a[..., 0] >= a[..., 2]) & (a[..., 0] > 0.75)
    thr = np.quantile(lum, 0.985)
    ys, xs = np.nonzero((lum >= thr) & warm)
    if len(xs) == 0:
        ys, xs = np.nonzero(lum >= thr)
    if len(xs) == 0:
        return np.zeros((0, 2))
    idx = np.random.default_rng(seed).choice(len(xs), size=min(n, len(xs)), replace=False)
    return np.stack([xs[idx], ys[idx]], axis=1).astype(np.float32)


def _image_layer(image: Path) -> np.ndarray:
    """Resmi tablo katmanı boyutuna (kapla + ortadan kırp) getir: 0..1 RGB."""
    from PIL import Image
    im = Image.open(image).convert("RGB")
    W, H = im.size  # noqa: N806
    scale = max(PAINT_W / W, PAINT_H / H)
    im = im.resize((round(W * scale), round(H * scale)))
    left, top = (im.width - PAINT_W) // 2, (im.height - PAINT_H) // 2
    return np.asarray(im.crop((left, top, left + PAINT_W, top + PAINT_H)), dtype=np.float32) / 255.0


def _blur2d(a: np.ndarray, r: int) -> np.ndarray:
    from PIL import Image, ImageFilter
    im = Image.fromarray((np.clip(a, 0, 1) * 255).astype(np.uint8))
    return np.asarray(im.filter(ImageFilter.GaussianBlur(r)), dtype=np.float32) / 255.0


def indoor_masks(image: Path) -> tuple[np.ndarray, np.ndarray]:
    """İç mekân sahnesi: (pencere/dışarı maskesi, ateş maskesi). Dışarısı serin-gri karlı, içerisi sıcak tonlu;
    ateş en sıcak ve en parlak bölge. Kar yalnız pencerede yağar, ateş yerinde titrer."""
    a = _image_layer(image)
    r, g, b = a[..., 0], a[..., 1], a[..., 2]
    lum = a.mean(axis=2)
    # dışarısı resmin en serin (mavi/gri, az sarı) ve aydınlık bölümü: eşik resme göre (sıcak renk filtresi olsa da)
    # gece penceresi koyu lacivert, gündüz karlı pencere açık gri-mavi: ikisi de içerideki sıcak tonlardan
    # (kırmızı > mavi) ayrılır. Krem/beyaz kumaş (r >= b) dışarı sayılmaz.
    cool = b - r
    cand = lum > 0.06
    thr = max(0.02, float(np.percentile(cool[cand], 60))) if cand.any() else 1.0
    outside = (cand & (cool >= thr) & (np.abs(r - g) < 0.15)).astype(np.float32)
    outside = np.clip((_blur2d(outside, 12) - 0.35) * 3.0, 0, 1)      # pencere gibi bütün bölgeler
    fire = ((r > 0.82) & (g > 0.35) & (g < 0.85) & (b < 0.45) & (r - b > 0.4)).astype(np.float32)
    fire = np.clip(_blur2d(fire, 3) * 2.0, 0, 1)
    return outside, fire


class _IndoorField:
    """İç mekân katmanı: pencerede kar + ateş titremesi + ağaç/mum pırıltısı (periyodik, dikişsiz)."""

    def __init__(self, image: Path, L: float, seed: int):
        self.outside, self.fire = indoor_masks(image)
        self.snow = _Particles("xmas_snow", L, seed, size=(PAINT_W, PAINT_H))            # yalnız kar
        self.sparkle = _Particles("xmas_snow", L, seed + 1, size=(PAINT_W, PAINT_H),
                                  lights=light_points(image))                          # yalnız pırıltı
        self.sparkle.n = 0
        rng = np.random.default_rng(seed)
        self.L = L
        # ateş titremesi: iki yumuşak gürültü alanı, döngüde tam sayı kez salınan ağırlıklarla
        self.n1 = _blur2d(rng.random((PAINT_H, PAINT_W)).astype(np.float32), 4)
        self.n2 = _blur2d(rng.random((PAINT_H, PAINT_W)).astype(np.float32), 4)
        self.k = rng.integers(9, 17, 3)
        self.ph = rng.uniform(0, 2 * math.pi, 3)

    def frame(self, t: float) -> np.ndarray:
        snow = self.snow.frame(t).astype(np.float32) / 255.0 * self.outside    # kar yalnız pencerenin dışında
        sparkle = self.sparkle.frame(t).astype(np.float32) / 255.0
        tau = 2 * math.pi * t / self.L
        w1 = 0.5 + 0.5 * math.sin(self.k[0] * tau + self.ph[0])
        w2 = 0.5 + 0.5 * math.sin(self.k[1] * tau + self.ph[1])
        glow = 0.5 + 0.5 * math.sin(self.k[2] * tau + self.ph[2])
        flicker = self.fire * (0.10 + 0.22 * (w1 * self.n1 + w2 * self.n2) + 0.06 * glow)
        out = np.maximum(np.maximum(snow, flicker), sparkle)
        return (np.clip(out, 0, 1) * 255).astype(np.uint8)


def painting_loop(image: Path, out: Path, size: tuple[int, int] = (1920, 1080), length: float | None = None,
                  snow: bool = True, seed: int = 7, indoor: bool = False) -> Path:
    """Tablo gibi duran sahne: kamera sabit, yalnızca kar yağar ve ışıklar pırıldar (dikişsiz döngü).

    indoor: kar yağan pencereli oda — kar yalnız pencerede, ateş yerinde titrer."""
    w, h = size
    L = round((length or PAINTING_LOOP_SEC) * media.FPS) / media.FPS
    if indoor:
        field = _IndoorField(image, L, seed)
    else:
        field = _Particles("xmas_snow", L, seed, size=(PAINT_W, PAINT_H), lights=light_points(image))
        if not snow:
            field.n = 0
    chain = (f"[0:v]fps={media.FPS},{_fit(size)},format=gbrp[base];"
             f"[1:v]fps={media.FPS},scale={w}:{h}:flags=bicubic,format=gbrp,"
             "colorchannelmixer=rr=1.0:gg=0.96:bb=0.86[parts];"
             "[base][parts]blend=all_mode=screen,format=yuv420p[out]")
    cmd = ["ffmpeg", "-y", "-loop", "1", "-framerate", str(media.FPS), "-t", f"{L:.3f}", "-i", str(image),
           "-f", "rawvideo", "-pix_fmt", "gray", "-s", f"{PAINT_W}x{PAINT_H}", "-r", str(PARTICLE_FPS), "-i", "-",
           "-filter_complex", chain, "-map", "[out]", "-an", "-t", f"{L:.3f}", "-c:v", "libx264", "-preset",
           "medium", "-crf", "21", "-maxrate", "3000k", "-bufsize", "6000k", "-g", str(media.FPS * 2),
           "-pix_fmt", "yuv420p"]
    tmp = out.with_name(out.stem + ".part.mp4")
    proc = subprocess.Popen([*cmd, str(tmp)], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                            stderr=subprocess.PIPE)
    err: list[bytes] = []
    reader = threading.Thread(target=lambda: err.append(proc.stderr.read()), daemon=True)
    reader.start()
    try:
        try:
            for k in range(int(round(L * PARTICLE_FPS))):
                proc.stdin.write(field.frame(k / PARTICLE_FPS).tobytes())
        except BrokenPipeError:
            pass
        finally:
            proc.stdin.close()
        rc = proc.wait()
        reader.join(timeout=5)
        if rc != 0:
            raise media.MediaError("Tablo animasyonu başarısız:\n" + (err[0] if err else b"").decode(
                errors="replace")[-1500:])
        tmp.replace(out)
    finally:
        tmp.unlink(missing_ok=True)
    return out


def ai_scene_prompt(scene_text: str, people: bool = True) -> str:
    who = ("a loving couple seen softly from behind or in gentle silhouette, " if people else "")
    return (f"{scene_text}, {who}cinematic film still, warm golden light, soft depth of field, cozy and romantic "
            "atmosphere, highly detailed, photorealistic, 35mm film, no text")


def _components(m: np.ndarray) -> list[tuple[float, int, int, int, int]]:
    """Küçük ikili maskede bağlı bölgeler: (ağırlık, x0, y0, x1, y1)."""
    H, W = m.shape  # noqa: N806
    seen = np.zeros_like(m, dtype=bool)
    out = []
    for y in range(H):
        for x in range(W):
            if m[y, x] and not seen[y, x]:
                stack, seen[y, x] = [(y, x)], True
                n, x0, y0, x1, y1 = 0, x, y, x, y
                while stack:
                    cy, cx = stack.pop()
                    n += 1
                    x0, x1, y0, y1 = min(x0, cx), max(x1, cx), min(y0, cy), max(y1, cy)
                    for ny, nx in ((cy + 1, cx), (cy - 1, cx), (cy, cx + 1), (cy, cx - 1)):
                        if 0 <= ny < H and 0 <= nx < W and m[ny, nx] and not seen[ny, nx]:
                            seen[ny, nx] = True
                            stack.append((ny, nx))
                out.append((n, x0, y0, x1, y1))
    return out


def _fire_box(mask: np.ndarray, pad: float = 0.06) -> tuple[float, float, float, float] | None:
    """Ateş maskesindeki en büyük bağlı bölgenin (şömine ateşi; mumlar küçük kalır) kutusu: oran (x, y, w, h)."""
    if mask.max() < 0.2:
        return None
    H, W = mask.shape  # noqa: N806
    k = 4
    small = mask[: H // k * k, : W // k * k].reshape(H // k, k, W // k, k).max(axis=(1, 3)) > 0.3
    comps = _components(small)
    if not comps:
        return None
    n, x0, y0, x1, y1 = max(comps)
    if n < 6:
        return None
    x0, y0, x1, y1 = x0 * k, y0 * k, (x1 + 1) * k, (y1 + 1) * k
    bw, bh = x1 - x0, y1 - y0
    x0, x1 = max(x0 - bw * pad, 0), min(x1 + bw * pad, W)
    y0, y1 = max(y0 - bh * pad * 3, 0), min(y1 + bh * pad, H)          # alevler yukarı uzar
    return x0 / W, y0 / H, (x1 - x0) / W, (y1 - y0) / H


def flame_box(video: Path) -> tuple[float, float, float, float]:
    """Gerçek ateş çekiminde yalnızca alevlerin bulunduğu dar kutu (oran). Bulunamazsa ortanın alt kısmı."""
    tmp = video.with_name(video.stem + "_probe.png")
    try:
        media.run(["ffmpeg", "-y", "-ss", "1", "-i", str(video), "-frames:v", "1", "-vf", f"scale={PAINT_W}:-2",
                   str(tmp)])
        from PIL import Image
        a = np.asarray(Image.open(tmp).convert("RGB").resize((PAINT_W, PAINT_H)), dtype=np.float32) / 255.0
    finally:
        tmp.unlink(missing_ok=True)
    r, g, b = a[..., 0], a[..., 1], a[..., 2]
    m = ((r > 0.8) & (g > 0.3) & (b < 0.5) & (r - b > 0.4)).astype(np.float32)
    box = _fire_box(m, pad=0.02)
    return box or (0.25, 0.3, 0.5, 0.5)


def fire_composite(base: Path, fire: Path, image: Path, out: Path, size: tuple[int, int] = (1920, 1080)) -> Path:
    """Oda görselinin şöminesine gerçek alev çekimini yerleştir: ateş gerçekten yanar (yumuşak kenarlı).

    base: oda döngüsü (kar + pırıltı), fire: gerçek ateş çekimi (döngü). Çıktı base ile aynı uzunlukta."""
    from PIL import Image, ImageDraw, ImageFilter
    _, fmask = indoor_masks(image)
    box = _fire_box(fmask)
    if box is None:
        raise media.MediaError("Görselde şömine ateşi bulunamadı")
    w, h = size
    tx, ty, tw, th = (int(box[0] * w), int(box[1] * h), max(int(box[2] * w) // 2 * 2, 16),
                      max(int(box[3] * h) // 2 * 2, 16))
    sx, sy, sw, sh = flame_box(fire)
    # yumuşak kenarlı maske: görseldeki ateş bölgesi + elips, kenarlar bulanık
    m = Image.new("L", (tw, th), 0)
    ImageDraw.Draw(m).ellipse((tw * 0.12, th * 0.08, tw * 0.88, th * 0.98), fill=200)
    crop = Image.fromarray((np.clip(fmask, 0, 1) * 255).astype(np.uint8)).resize((w, h)).crop(
        (tx, ty, tx + tw, ty + th)).filter(ImageFilter.MaxFilter(9))
    m = Image.fromarray(np.maximum(np.asarray(m) * 0.55, np.asarray(crop, dtype=np.float32) * 0.95).astype(np.uint8))
    m = m.filter(ImageFilter.GaussianBlur(max(tw, th) * 0.05))
    mask_png = out.with_name(out.stem + "_mask.png")
    m.save(mask_png)
    L = media.duration(base)
    # Resmin kendi şöminesi kalır: o bölge biraz karartılır, üstüne gerçek çekimden YALNIZ parlak alevler
    # "lighten" ile eklenir (taş, odun, şömine içi gibi koyu kısımlar gelmez) -> alevler resmin içinde oynar.
    chain = (f"[0:v]split[b0][b1];[b1]crop={tw}:{th}:{tx}:{ty},colorchannelmixer=rr=0.62:gg=0.55:bb=0.5[dark];"
             f"[1:v]fps={media.FPS},crop=iw*{sw:.4f}:ih*{sh:.4f}:iw*{sx:.4f}:ih*{sy:.4f},"
             f"scale={tw}:{th}:flags=bicubic,colorchannelmixer=rr=1.0:gg=0.82:bb=0.55,"
             f"curves=all='0/0 0.35/0.05 0.7/0.75 1/1'[fl];"
             f"[dark]format=gbrp[d2];[fl]format=gbrp[f2];[d2][f2]blend=all_mode=lighten,format=rgba[mix];"
             f"[2:v]format=gray,scale={tw}:{th}[m];[mix][m]alphamerge[fa];"
             f"[b0][fa]overlay={tx}:{ty}:shortest=1,format=yuv420p[out]")
    tmp = out.with_name(out.stem + ".part.mp4")
    try:
        media.run(["ffmpeg", "-y", "-i", str(base), "-stream_loop", "-1", "-i", str(fire), "-loop", "1", "-i",
                   str(mask_png), "-filter_complex", chain, "-map", "[out]", "-an", "-t", f"{L:.3f}",
                   "-c:v", "libx264", "-preset", "medium", "-crf", "20", "-maxrate", "3500k", "-bufsize", "7000k",
                   "-g", str(media.FPS * 2), "-pix_fmt", "yuv420p", str(tmp)])
        tmp.replace(out)
    finally:
        tmp.unlink(missing_ok=True)
        mask_png.unlink(missing_ok=True)
    return out
