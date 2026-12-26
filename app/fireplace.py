"""Şömine modu: arka plan döngüsü + ateş çıtırtısı sesi.

Arka plan kaynakları (öncelik sırasıyla, her videoda rastgele biri seçilir):
1. Telegram'dan gönderilen şömine VİDEOLARI  -> dikişsiz döngüye çevrilir (en gerçekçi)
2. Telegram'dan gönderilen şömine FOTOĞRAFLARI ve repodaki `assets/fireplace/` fotoğrafları
   -> alevler dalgalanan, ışığı titreyen, korları nabız gibi atan dikişsiz animasyona çevrilir

Ateş sesi kaynakları (öncelik sırasıyla):
1. Gönderilen şömine videosunun kendi sesi (sessiz değilse)
2. ElevenLabs ses efekti (ELEVENLABS_API_KEY varsa bir kez üretilip saklanır)
3. Prosedürel çıtırtı sentezi (her zaman çalışır)

Hazırlanan dosyalar `DATA_DIR/assets/cache` içinde saklanır; her videoda yeniden üretilmez.
"""
from __future__ import annotations

import hashlib
import json
import math
import logging
import os
import random
import shutil
import subprocess
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

import numpy as np
import requests
from PIL import Image, ImageFilter

from . import media
from .config import CONFIG

log = logging.getLogger(__name__)

BUNDLED_DIR = Path(__file__).resolve().parent.parent / "assets" / "fireplace"
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp"}
VIDEO_EXT = {".mp4", ".mov", ".m4v", ".webm", ".mkv"}
FIRE_LOOP_SECONDS = 12
LOOP_CRF = 27  # ateş çok detaylı; 23'te 3 saatlik video ~4,7 GB olur, 27'de ~2,5 GB
# 4K'dan gelen ateş videoları CRF 27'de bile ~9 Mbps olabiliyor (3 saat ≈ 12 GB, 5 GB diske sığmaz):
# döngülerin bit hızı sınırlanır. 2 Mbps'de 3 saatlik uzun video ≈ 2,7 GB.
LOOP_MAXRATE = ["-maxrate", "2000k", "-bufsize", "4000k"]
CRACKLE_SECONDS = 60
SR = 44100


def user_dir() -> Path:
    d = CONFIG.data_dir / "assets" / "fireplace"
    d.mkdir(parents=True, exist_ok=True)
    return d


def cache_dir() -> Path:
    d = CONFIG.data_dir / "assets" / "cache"
    d.mkdir(parents=True, exist_ok=True)
    return d


@dataclass(frozen=True)
class Background:
    kind: str   # "video" | "image"
    path: Path

    @property
    def name(self) -> str:
        return self.path.name


def backgrounds() -> list[Background]:
    """Kullanılabilir arka planlar: kullanıcı videoları varsa yalnızca onlar, yoksa fotoğraflar."""
    videos = sorted(p for p in user_dir().iterdir() if p.suffix.lower() in VIDEO_EXT)
    if BUNDLED_DIR.exists():  # GitHub'a assets/fireplace/ altına yüklenen videolar
        videos += sorted(p for p in BUNDLED_DIR.iterdir() if p.suffix.lower() in VIDEO_EXT)
    if videos:
        return [Background("video", p) for p in videos]
    photos = sorted(p for p in user_dir().iterdir() if p.suffix.lower() in IMAGE_EXT)
    if BUNDLED_DIR.exists():
        photos += sorted(p for p in BUNDLED_DIR.iterdir() if p.suffix.lower() in IMAGE_EXT)
    return [Background("image", p) for p in photos]


RATING_WEIGHT = {0: 0.0, 1: 0.25, 2: 0.5, 3: 1.0, 4: 2.0, 5: 4.0}  # 5 yıldız ≈ 3 yıldızın 4 katı sık


def bg_id(bg: Background) -> str:
    """Telegram düğmeleri için kısa, kalıcı kimlik."""
    return hashlib.sha1(bg.name.encode()).hexdigest()[:10]


def find_by_id(bid: str) -> Background | None:
    return next((b for b in backgrounds() if bg_id(b) == bid), None)


def _weights(pool: list[Background], ratings: dict[str, int] | None) -> list[float]:
    ratings = ratings or {}
    return [RATING_WEIGHT.get(ratings.get(b.name, 3), 1.0) for b in pool]


def pick_background(rng: random.Random, avoid: str | None = None,
                    ratings: dict[str, int] | None = None) -> Background | None:
    """Puana göre ağırlıklı seçim (🚫 = 0 puanlılar hiç seçilmez; hepsi 0 ise yine de biri seçilir)."""
    pool = backgrounds()
    if len(pool) > 1 and avoid:
        pool = [b for b in pool if b.name != avoid] or pool
    if not pool:
        return None
    weights = _weights(pool, ratings)
    if sum(weights) <= 0:
        return rng.choice(pool)
    return rng.choices(pool, weights=weights, k=1)[0]


def weighted_order(pool: list[Background], rng: random.Random, ratings: dict[str, int] | None) -> list[Background]:
    """Puanı yüksek olanlar daha önde olacak şekilde ağırlıklı karıştır; 0 puanlılar dışarıda."""
    items = [(b, w) for b, w in zip(pool, _weights(pool, ratings)) if w > 0]
    # Efraimidis–Spirakis: anahtar = u^(1/w), büyükten küçüğe
    keyed = sorted(items, key=lambda bw: rng.random() ** (1.0 / bw[1]), reverse=True)
    return [b for b, _ in keyed]


def find_background(name: str) -> Background | None:
    return next((b for b in backgrounds() if b.name == name), None)


def _key(path: Path, *extra: object) -> str:
    st = path.stat()
    raw = f"{path.resolve()}|{st.st_size}|{st.st_mtime_ns}|{'|'.join(map(str, extra))}"
    return hashlib.sha1(raw.encode()).hexdigest()[:12]


# ---------------------------------------------------------------------------- görsel
def cover(image: Path, size: tuple[int, int]) -> Image.Image:
    img = Image.open(image).convert("RGB")
    w, h = size
    scale = max(w / img.width, h / img.height)
    img = img.resize((round(img.width * scale), round(img.height * scale)), Image.LANCZOS)
    left, top = (img.width - w) // 2, (img.height - h) // 2
    return img.crop((left, top, left + w, top + h))


def still_frame(bg: Background, out: Path, size: tuple[int, int] = (1920, 1080), at: float = 0.4) -> Path:
    """Küçük resim ve dikey kesit için tek kare (at: videonun hangi oranındaki kare)."""
    out.parent.mkdir(parents=True, exist_ok=True)
    if bg.kind == "image":
        cover(bg.path, size).save(out)
        return out
    dur = media.duration(bg.path)
    tmp = out.with_suffix(".frame.png")
    media.run(["ffmpeg", "-y", "-ss", f"{dur * at:.2f}", "-i", str(bg.path), "-frames:v", "1", str(tmp)])
    cover(tmp, size).save(out)
    tmp.unlink(missing_ok=True)
    return out


BG_SLOW = 1.0  # şömine videolarının ağır çekim katsayısı (ayar: bg_slow; pipeline/bot günceller)


def loop_for(bg: Background, size: tuple[int, int]) -> Path:
    """Arka plan için (önbellekli) dikişsiz döngü klibi; videolara BG_SLOW kadar ağır çekim uygulanır."""
    w, h = size
    slow = round(max(1.0, BG_SLOW), 2) if bg.kind == "video" else 1.0
    extra = ("flicker-v2", "cap2000") if slow == 1.0 else ("flicker-v2", f"slow{slow}", "cap2000")
    out = cache_dir() / f"loop_{_key(bg.path, w, h, LOOP_CRF, *extra)}.mp4"
    if out.exists():
        os.utime(out)  # kullanıldı: eski döngü temizliğinde silinmesin
        return out
    tmp = out.with_suffix(".tmp.mp4")
    if bg.kind == "video":
        src = bg.path
        slowed = out.with_suffix(".slow.mp4")
        try:
            if slow > 1.0:  # sakin: ateşi hafifçe yavaşlat (40 sn'lik döngüye yetecek kadar kaynak)
                src_len = min(media.duration(bg.path), 41.5 / slow)
                media.run(["ffmpeg", "-y", "-t", f"{src_len:.2f}", "-i", str(bg.path),
                           "-vf", f"setpts={slow:.4f}*PTS,fps={media.FPS},format=yuv420p", "-an",
                           "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", str(slowed)])
                src = slowed
            seamless_video_loop(src, tmp, size)
        finally:
            slowed.unlink(missing_ok=True)
    else:
        animate_fire(bg.path, tmp, size)
    tmp.rename(out)
    return out


FIRE_GRADE = "eq=saturation=1.02"   # doğal kalsın: renk/keskinlik/vinyet oynaması yok
FIRE_MAXRATE = ["-maxrate", "2400k", "-bufsize", "4800k"]


def enhanced_fire_loop(src: Path, size: tuple[int, int] = (1920, 1080)) -> Path:
    """Gerçek şömine çekiminden dikişsiz döngü: doğal renkler, kamera sabit, normal hız (önbellekli)."""
    w, h = size
    out = cache_dir() / f"firehd_{_key(src, w, h, 'v2')}.mp4"
    if out.exists():
        os.utime(out)
        return out
    base = out.with_name(out.stem + ".base.mp4")
    try:
        seamless_video_loop(src, base, size, max_seconds=40, xfade=2.0)
        tmp = out.with_name(out.stem + ".part.mp4")
        media.run(["ffmpeg", "-y", "-i", str(base), "-vf", f"{FIRE_GRADE},format=yuv420p", "-an", "-c:v", "libx264",
                   "-preset", "slow", "-crf", "21", *FIRE_MAXRATE, "-g", str(media.FPS * 2), "-pix_fmt", "yuv420p",
                   str(tmp)])
        tmp.replace(out)
    finally:
        base.unlink(missing_ok=True)
    return out


def has_crackle_audio(src: Path) -> bool:
    """Çekimin kendi sesinde gerçek ateş çıtırtısı var mı (varsa görüntüyle birebir uyumlu ses o olur)."""
    has_audio = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=index",
                                "-of", "csv=p=0", str(src)], capture_output=True, text=True)
    if not has_audio.stdout.strip():
        return False
    return crackle_stats(src)[0] >= MIN_CRACKLES_PER_SEC


UHD = (3840, 2160)
UHD_MAXRATE = ["-maxrate", "12000k", "-bufsize", "24000k"]   # 2 saat ≈ 11 GB


def is_uhd(path: Path) -> bool:
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width",
                          "-of", "csv=p=0", str(path)], capture_output=True, text=True).stdout.strip().strip(",")
    return out.isdigit() and int(out) >= 3840


def native_fps(src: Path) -> Fraction:
    """Çekimin kendi kare hızı (24 fps sinema çekimi 30'a çevrilince takılır); 50-60 fps yarıya iner."""
    raw = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=r_frame_rate",
                          "-of", "csv=p=0", str(src)], capture_output=True, text=True).stdout.strip().strip(",")
    try:
        fps = Fraction(raw)
    except (ValueError, ZeroDivisionError):
        return Fraction(media.FPS)
    if fps > 40:
        fps /= 2
    return fps if 20 <= fps <= 31 else Fraction(media.FPS)


def bed_kind() -> str:
    """Hazır ateş sesinin türü: real (gerçek kayıt) | ai (ElevenLabs) | synth."""
    path = ambience_bed()
    if path in (user_fire_sound(), cache_dir() / f"{AUTO_CACHE}.m4a"):
        return "real"
    return "ai" if path.name.startswith("fire_elevenlabs") else "synth"


def fire_av_loop(src: Path, size: tuple[int, int] = (1920, 1080), max_seconds: float = 40.0,
                 xfade: float = 2.0) -> tuple[Path, bool]:
    """Şömine çekiminden dikişsiz döngü; çekimin kendi çıtırtısı varsa ses de aynı şekilde döngülenir (senkron).

    Döner: (döngü, kendi_sesi_var_mı). Doğal renkler, kamera sabit, normal hız (önbellekli)."""
    w, h = size
    own = has_crackle_audio(src)
    out = cache_dir() / f"fireav_{_key(src, w, h, 'v4' if w >= UHD[0] else 'v3', 'a' if own else 'n')}.mp4"
    if out.exists():
        os.utime(out)
        return out, own
    uhd = w >= UHD[0]
    fps = native_fps(src) if uhd else Fraction(media.FPS)
    length = float(math.floor(min(max_seconds, media.duration(src)) * fps) / fps)   # kare sınırına oturt: ses-görüntü
    if length < 6:                                                          # uzunluğu birebir aynı olsun
        raise media.MediaError("Çekim çok kısa")
    x = float(round(min(xfade, length / 4) * fps) / fps)
    v = (f"[0:v]trim=0:{length:.6f},setpts=PTS-STARTPTS,scale={w}:{h}:force_original_aspect_ratio=increase,"
         f"crop={w}:{h},fps={fps},{FIRE_GRADE},format=yuv420p,split=3[a][b][c];"
         f"[a]trim={x:.6f}:{length - x:.6f},setpts=PTS-STARTPTS,fps={fps}[mid];"
         f"[b]trim={length - x:.6f}:{length:.6f},setpts=PTS-STARTPTS,fps={fps}[tail];"
         f"[c]trim=0:{x:.6f},setpts=PTS-STARTPTS,fps={fps}[head];"
         f"[tail][head]xfade=transition=fade:duration={x:.6f}:offset=0[blend];[mid][blend]concat=n=2:v=1:a=0[vout]")
    maps = ["-map", "[vout]"]
    if own:   # ses de aynı noktalardan kesilip aynı süreyle bindirilir: görüntüyle tam aynı uzunlukta döngü
        v += (f";[0:a]atrim=0:{length:.6f},asetpts=PTS-STARTPTS,aformat=sample_rates=44100:channel_layouts=stereo,"
              "asplit=3[aa][ab][ac];"
              f"[aa]atrim={x:.6f}:{length - x:.6f},asetpts=PTS-STARTPTS[amid];"
              f"[ab]atrim={length - x:.6f}:{length:.6f},asetpts=PTS-STARTPTS[atail];"
              f"[ac]atrim=0:{x:.6f},asetpts=PTS-STARTPTS[ahead];"
              f"[atail][ahead]acrossfade=d={x:.6f}:c1=qsin:c2=qsin[ablend];[amid][ablend]concat=n=2:v=0:a=1[aout]")
        maps += ["-map", "[aout]", "-c:a", "aac", "-b:a", "192k"]
    else:
        maps += ["-an"]
    tmp = out.with_name(out.stem + ".part.mp4")
    try:
        media.run(["ffmpeg", "-y", "-i", str(src), "-filter_complex", v, *maps, "-c:v", "libx264", "-preset",
                   "medium" if uhd else "slow", "-crf", "20" if uhd else "21", *(UHD_MAXRATE if uhd else FIRE_MAXRATE),
                   "-g", str(round(fps * 2)), "-pix_fmt", "yuv420p", str(tmp)])
        tmp.replace(out)
    finally:
        tmp.unlink(missing_ok=True)
    return out, own


def loop_audio_exact(loop: Path, out: Path) -> Path:
    """Döngünün kendi sesini, görüntü akışıyla AYNI uzunlukta wav olarak çıkar (saatlerce döngüde kayma olmasın)."""
    vdur = float(subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                                 "stream=duration", "-of", "csv=p=0", str(loop)], capture_output=True,
                                text=True).stdout.strip() or media.duration(loop))
    media.run(["ffmpeg", "-y", "-i", str(loop), "-vn", "-af", f"apad,atrim=0:{vdur:.6f}", "-ar", "44100", "-ac", "2",
               str(out)])
    return out


def preview_of(bg: Background, seconds: float = 20.0) -> Path:
    """Arka plan döngüsünün Telegram için küçük önizlemesi (sessiz)."""
    loop = loop_for(bg, (1920, 1080))
    return media.make_video_preview(loop, loop.with_name(f"preview_{loop.stem}.mp4"), start=0.0,
                                    seconds=min(seconds, media.duration(loop)), height=480)


def seamless_video_loop(src: Path, out: Path, size: tuple[int, int], max_seconds: float = 40.0,
                        xfade: float = 1.5) -> Path:
    """Videonun sonunu başına yumuşakça bindirerek atlamasız tekrar eden bir döngü yap (sessiz)."""
    w, h = size
    length = min(max_seconds, media.duration(src))
    if length < 4:
        raise media.MediaError("Video çok kısa (en az 4 sn olmalı)")
    x = min(xfade, length / 4)
    fc = (
        f"[0:v]trim=0:{length:.3f},setpts=PTS-STARTPTS,"
        f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},fps={media.FPS},format=yuv420p,"
        "split=3[a][b][c];"
        # ffmpeg 7+: setpts kare hızını "bilinmiyor" yapar, xfade sabit kare hızı ister -> fps tekrar verilir
        f"[a]trim={x:.3f}:{length - x:.3f},setpts=PTS-STARTPTS,fps={media.FPS}[mid];"
        f"[b]trim={length - x:.3f}:{length:.3f},setpts=PTS-STARTPTS,fps={media.FPS}[tail];"
        f"[c]trim=0:{x:.3f},setpts=PTS-STARTPTS,fps={media.FPS}[head];"
        f"[tail][head]xfade=transition=fade:duration={x:.3f}:offset=0[blend];"
        "[mid][blend]concat=n=2:v=1:a=0[out]"
    )
    tmp = out.with_name(out.stem + ".part.mp4")  # başarısız olursa yarım dosya geride kalmasın
    try:
        media.run(["ffmpeg", "-y", "-i", str(src), "-filter_complex", fc, "-map", "[out]", "-an",
                   "-c:v", "libx264", "-preset", "slow", "-crf", str(LOOP_CRF), *LOOP_MAXRATE, "-g", str(media.FPS * 2),
                   "-pix_fmt", "yuv420p", str(tmp)])
        tmp.replace(out)
    finally:
        tmp.unlink(missing_ok=True)
    return out


def _blur(arr: np.ndarray, radius: float) -> np.ndarray:
    """0..1 float diziyi PIL ile bulanıklaştır (2B ya da 3 kanallı)."""
    if arr.ndim == 2:
        im = Image.fromarray(np.clip(arr * 255, 0, 255).astype(np.uint8), "L")
        return np.asarray(im.filter(ImageFilter.GaussianBlur(radius)), dtype=np.float32) / 255
    im = Image.fromarray(np.clip(arr * 255, 0, 255).astype(np.uint8), "RGB")
    return np.asarray(im.filter(ImageFilter.GaussianBlur(radius)), dtype=np.float32) / 255


def _smoothstep(a: float, b: float, x: np.ndarray) -> np.ndarray:
    t = np.clip((x - a) / (b - a), 0, 1)
    return t * t * (3 - 2 * t)


def animate_fire(image: Path, out: Path, size: tuple[int, int] = (1920, 1080),
                 seconds: int | None = None, seed: int = 7) -> Path:
    """Şömine fotoğrafını canlandır: alevler yukarı doğru dalgalanır, ışık titrer, korlar nabız atar.

    Tüm hareketler döngü süresinin tam katı frekanslarla yapılır; klip atlamasız tekrar eder.
    """
    w, h = size
    seconds = seconds or FIRE_LOOP_SECONDS
    rng = np.random.default_rng(seed)
    img = np.asarray(cover(image, size), dtype=np.float32) / 255
    r, g, b = img[..., 0], img[..., 1], img[..., 2]
    lum = 0.299 * r + 0.587 * g + 0.114 * b
    warm = np.clip(r - b, 0, 1)

    flame = _smoothstep(0.35, 0.8, lum) * _smoothstep(0.05, 0.3, warm)        # parlak sarı-turuncu alev
    ember = _smoothstep(0.25, 0.55, r) * _smoothstep(0.15, 0.45, r - g)       # kırmızı korlar
    flame_soft = _blur(flame, max(4, w / 300))
    glow = _blur(img * flame[..., None], max(30, w / 30))                    # odaya vuran sıcak ışık

    frames = seconds * media.FPS
    ys, xs = np.mgrid[0:h, 0:w].astype(np.float32)
    s = h / 1080  # çözünürlükten bağımsız ölçek
    ph = rng.uniform(0, 2 * np.pi, 12)

    cmd = ["ffmpeg", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{w}x{h}", "-r", str(media.FPS),
           "-i", "-", "-c:v", "libx264", "-preset", "slow", "-crf", str(LOOP_CRF), *LOOP_MAXRATE, "-g", str(media.FPS * 2),
           "-pix_fmt", "yuv420p", str(out)]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        for n in range(frames):
            p = 2 * np.pi * n / frames  # 0..2π, döngü boyunca
            # Alevler: yukarı akan dalgalar (y ile faz kayar) -> yükselme hissi
            frame = img  # alevler bükülmez (yapay görünüyordu); yalnızca ışık titrer, korlar parlar

            flick = (0.5 * np.sin(p * 11 + ph[4]) + 0.3 * np.sin(p * 23 + ph[5]) + 0.2 * np.sin(p * 37 + ph[6]))
            flick2 = (0.6 * np.sin(p * 17 + ph[7]) + 0.4 * np.sin(p * 31 + ph[8]))
            pulse = 0.5 + 0.5 * np.sin(xs / (70 * s) + p * 5 + ph[9]) * np.sin(ys / (40 * s) - p * 4 + ph[10])
            gain = (1 + 0.05 * flick + flame_soft * (0.12 * flick2) + ember * (0.22 * (pulse - 0.5)))[..., None]
            frame = frame * gain + glow * (0.35 + 0.15 * flick)
            proc.stdin.write((np.clip(frame, 0, 1) * 255).astype(np.uint8).tobytes())
        proc.stdin.close()
        err = proc.stderr.read().decode(errors="replace")
        if proc.wait() != 0:
            raise media.MediaError(f"Ateş animasyonu kodlanamadı:\n{err[-1200:]}")
    finally:
        if proc.poll() is None:
            proc.kill()
    return out


# ---------------------------------------------------------------------------- ses
FIRE_SOUND_EXT = {".mp3", ".m4a", ".wav", ".ogg", ".oga", ".flac", ".aac", ".opus", ".mp4", ".mov", ".webm"}
UA = {"User-Agent": "EvermoreRomanceBot/1.0 (YouTube music automation; fireplace ambience)"}
MIN_CRACKLES_PER_SEC = 1.5    # gerçek odun çıtırtısı: saniyede birkaç belirgin "çıt"; ince çızırtı ~0
AUTO_CACHE = "fire_auto_v3"   # otomatik seçilen gerçek kayıt (eski Wikimedia seçimleri kullanılmaz)


def user_fire_sound() -> Path:
    return cache_dir() / "fire_user.m4a"


def _meta(path: Path) -> dict:
    info = path.with_suffix(".json")
    try:
        return json.loads(info.read_text()) if info.exists() else {}
    except ValueError:
        return {}


def fire_sound_source() -> str:
    """Şu an kullanılan ateş sesinin kaynağı (Telegram'da gösterilir)."""
    for path, label in ((user_fire_sound(), "seçtiğin/yüklediğin ses"),
                        (cache_dir() / f"{AUTO_CACHE}.m4a", "otomatik seçilen gerçek kayıt")):
        if path.exists():
            m = _meta(path)
            return f"{label}" + (f": {m['title']} ({m['source']})" if m.get("title") else "")
    if (cache_dir() / "fire_elevenlabs_v2.m4a").exists():
        return "ElevenLabs ses efekti (gerçek kayıt bulunamadı)"
    return "sentezlenmiş çıtırtı (gerçek kayıt bulunamadı)"


def ambience_bed() -> Path:
    """Müziğin altına döşenecek, dikişsiz tekrar eden GERÇEK ateş sesi (önbellekli).

    Şömine videolarının kendi sesi hiç kullanılmaz. Sıra: 1) /atessesi ara ile seçtiğin ya da yüklediğin ses
    2) otomatik: Freesound (CC0) + Pexels şömine videolarının gerçek sesi arasından en çıtırtılısı
    3) ElevenLabs ses efekti  4) sentez."""
    if user_fire_sound().exists():
        return user_fire_sound()
    auto = cache_dir() / f"{AUTO_CACHE}.m4a"
    if auto.exists():
        return auto
    if not CONFIG.dry_run:
        try:
            from . import firesound
            got = firesound.auto_best(auto)
            if got:
                return got
        except Exception as e:  # noqa: BLE001
            log.warning("Gerçek ateş sesi bulunamadı: %s", e)
    out = cache_dir() / "fire_elevenlabs_v2.m4a"
    if out.exists():
        return out
    if CONFIG.elevenlabs_api_key and not CONFIG.dry_run:
        try:
            return _elevenlabs_fire(out)
        except Exception as e:  # noqa: BLE001
            log.warning("ElevenLabs ateş sesi üretilemedi (%s), sentez kullanılacak", e)
    out = cache_dir() / "fire_procedural_v2.m4a"
    if not out.exists():
        synth_crackle(out)
    return out


def crackle_stats(path: Path, seconds: float = 60.0) -> tuple[float, float]:
    """(saniyedeki belirgin çıtırtı sayısı, spektral ağırlık merkezi Hz). Çızırtı/hışırtı: ~0 çıtırtı."""
    sr = 22050
    proc = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-t", str(seconds), "-ac", "1", "-ar", str(sr),
                           "-f", "f32le", "-"], capture_output=True)
    if proc.returncode != 0:   # ör. sessiz (ses kanalı olmayan) video
        return 0.0, 0.0
    x = np.frombuffer(proc.stdout, "<f4").astype(np.float64)
    if x.size < sr * 5:
        return 0.0, 0.0
    hop = int(sr * 0.005)
    hp = np.diff(x, prepend=0.0)
    n = hp.size // hop
    e = np.sqrt((hp[:n * hop].reshape(n, hop) ** 2).mean(1)) + 1e-9
    k = 100  # 0,5 sn'lik yerel ortanca: sürekli hışırtının üstüne çıkan anlık "çıt"lar
    padded = np.pad(e, (k // 2, k - k // 2 - 1), mode="edge")
    med = np.median(np.lib.stride_tricks.sliding_window_view(padded, k), axis=1)
    peaks = (e > 2.5 * med) & np.r_[False, e[1:] > e[:-1]]
    m = min(x.size, sr * 30)
    spec = np.abs(np.fft.rfft(x[:m] * np.hanning(m))) ** 2
    freqs = np.fft.rfftfreq(m, 1 / sr)
    return float(peaks.sum() / (x.size / sr)), float((spec * freqs).sum() / max(spec.sum(), 1e-12))


def crackle_score(stats: tuple[float, float]) -> float:
    eps, centroid = stats
    return min(eps, 10.0) - max(0.0, centroid - 3000.0) / 1000.0   # bol çıtırtı iyi, tiz/ince ses kötü


# Sıcak şömine tınısı: tiz hışırtıyı kıs, alçak gürlemeyi biraz artır
WARM_FIRE = "highpass=f=40,lowshelf=f=180:g=3,highshelf=f=4500:g=-6,lowpass=f=9000"


def prepare_fire_sound(src: Path, out: Path) -> bool:
    """Ses (ya da videonun sesi) -> en fazla 120 sn, dikişsiz döngü, normalize. Uygun değilse False."""
    has_audio = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries",
                                "stream=index", "-of", "csv=p=0", str(src)], capture_output=True, text=True)
    if not has_audio.stdout.strip():
        return False
    wav = out.with_name(out.stem + ".raw.wav")
    try:
        media.run(["ffmpeg", "-y", "-i", str(src), "-vn", "-af", WARM_FIRE, "-ac", "2", "-ar", str(SR), "-t", "120",
                   str(wav)])
        if media.duration(wav) < 15 or _mean_volume(wav) < -50:
            return False
        tmp = out.with_name(out.stem + ".part.m4a")
        seamless_audio_loop(wav, tmp, xfade=3.0)
        tmp.replace(out)
        return True
    finally:
        wav.unlink(missing_ok=True)


def save_fire_sound(src: Path) -> Path:
    """Telegram'dan gelen ateş sesini (ses ya da video dosyası) kullanılacak ses yap."""
    if not prepare_fire_sound(src, user_fire_sound()):
        raise media.MediaError("Ses en az 15 saniye olmalı ve duyulabilir olmalı")
    user_fire_sound().with_suffix(".json").write_text(json.dumps({"title": "yüklediğin kayıt", "source": "Telegram"}))
    return user_fire_sound()


def reset_fire_sound() -> None:
    """Yüklenen/indirilen ateş sesini sil; bir sonraki videoda gerçek kayıt yeniden aranır."""
    for name in ("fire_user.m4a", "fire_user.json", f"{AUTO_CACHE}.m4a", f"{AUTO_CACHE}.json"):
        (cache_dir() / name).unlink(missing_ok=True)


RAIN_THEMES = frozenset({"rain", "rainy_bar"})


def rain_bed() -> Path:
    """Yağmurlu temalar için dikişsiz GERÇEK yağmur sesi (önbellekli); bulunamazsa ElevenLabs efekti, en son sentez."""
    from . import rainsound
    if rainsound.user_rain().exists():        # 1) Telegram'dan seçilen / yüklenen gerçek kayıt
        return rainsound.user_rain()
    auto = cache_dir() / f"{rainsound.AUTO_CACHE}.m4a"
    if auto.exists():                          # 2) otomatik seçilen gerçek kayıt (Freesound / Pexels)
        return auto
    if not CONFIG.dry_run:
        try:
            got = rainsound.auto_best(auto)
            if got:
                return got
        except Exception as e:  # noqa: BLE001
            log.warning("Gerçek yağmur sesi bulunamadı: %s", e)
    out = cache_dir() / "rain_bed_v1.m4a"     # 3) ElevenLabs efekti, 4) sentez
    if out.exists():
        return out
    if CONFIG.elevenlabs_api_key and not CONFIG.dry_run:
        try:
            resp = requests.post(
                "https://api.elevenlabs.io/v1/sound-generation",
                headers={"xi-api-key": CONFIG.elevenlabs_api_key, "Content-Type": "application/json"},
                json={"text": "Steady soft rain falling on a window and a quiet street at night, gentle continuous "
                              "rain ambience, distant soft drops, no thunder, no music, no voices",
                      "duration_seconds": 22, "prompt_influence": 0.6},
                timeout=180)
            if resp.status_code == 200 and resp.content:
                raw = out.with_suffix(".raw.mp3")
                raw.write_bytes(resp.content)
                try:
                    seamless_audio_loop(raw, out, xfade=3.0)
                    return out
                finally:
                    raw.unlink(missing_ok=True)
            log.warning("ElevenLabs yağmur sesi üretilemedi: %s", resp.status_code)
        except Exception as e:  # noqa: BLE001
            log.warning("ElevenLabs yağmur sesi üretilemedi: %s", e)
    synth = out.with_name("rain_synth_v1.m4a")
    if not synth.exists():   # yumuşak yağmur: pembe + kahverengi gürültü, tizler kısık, hafif dalgalanma
        raw = synth.with_suffix(".raw.wav")
        media.run(["ffmpeg", "-y", "-f", "lavfi", "-i", "anoisesrc=d=40:c=pink:a=0.5", "-f", "lavfi",
                   "-i", "anoisesrc=d=40:c=brown:a=0.4", "-filter_complex",
                   "[0][1]amix=inputs=2,highpass=f=200,lowpass=f=6000,"
                   "volume='0.85+0.15*sin(2*PI*t/9)':eval=frame,aformat=channel_layouts=stereo", str(raw)])
        try:
            seamless_audio_loop(raw, synth, xfade=3.0)
        finally:
            raw.unlink(missing_ok=True)
    return synth


def _mean_volume(path: Path) -> float:
    proc = subprocess.run(["ffmpeg", "-i", str(path), "-af", "volumedetect", "-f", "null", "-"],
                          capture_output=True, text=True)
    for line in proc.stderr.splitlines():
        if "mean_volume" in line:
            return float(line.split("mean_volume:")[1].split("dB")[0])
    return -99.0


def _elevenlabs_fire(out: Path) -> Path:
    resp = requests.post(
        "https://api.elevenlabs.io/v1/sound-generation",
        headers={"xi-api-key": CONFIG.elevenlabs_api_key, "Content-Type": "application/json"},
        json={"text": "Close-up recording of thick oak logs burning in a stone fireplace: clear distinct wood "
                      "crackles and pops every second, warm deep low flame rumble, no hiss, no wind, no music, "
                      "no voices",
              "duration_seconds": 20, "prompt_influence": 0.6},
        timeout=180,
    )
    if resp.status_code != 200 or not resp.content:
        raise RuntimeError(f"ElevenLabs {resp.status_code}: {resp.text[:200]}")
    raw = out.with_suffix(".raw.mp3")
    raw.write_bytes(resp.content)
    try:
        if not prepare_fire_sound(raw, out):
            raise RuntimeError("ElevenLabs ateş sesi kullanılamadı")
    finally:
        raw.unlink(missing_ok=True)
    return out


def seamless_audio_loop(src: Path, out: Path, xfade: float = 2.0) -> Path:
    """Sesin sonunu başına bindirerek tekrarında atlama olmayan döngü yap; -20 LUFS'e normalize et."""
    length = media.duration(src)
    x = min(xfade, length / 4)
    fc = (
        f"[0:a]asplit=3[a][b][c];"
        f"[a]atrim={x:.3f}:{length - x:.3f},asetpts=PTS-STARTPTS[mid];"
        f"[b]atrim={length - x:.3f}:{length:.3f},asetpts=PTS-STARTPTS[tail];"
        f"[c]atrim=0:{x:.3f},asetpts=PTS-STARTPTS[head];"
        f"[tail][head]acrossfade=d={x:.3f}:c1=qsin:c2=qsin[blend];"
        "[mid][blend]concat=n=2:v=0:a=1,loudnorm=I=-20:TP=-2:LRA=11[out]"
    )
    media.run(["ffmpeg", "-y", "-i", str(src), "-filter_complex", fc, "-map", "[out]", "-ar", str(SR),
               "-ac", "2", "-c:a", "aac", "-b:a", "160k", str(out)])
    return out


def _fft_filter(x: np.ndarray, lo: float | None, hi: float | None, slope: float = 0.0) -> np.ndarray:
    spec = np.fft.rfft(x)
    f = np.fft.rfftfreq(len(x), 1 / SR)
    gain = np.ones_like(f)
    if lo:
        gain *= 1 / (1 + (lo / np.maximum(f, 1)) ** 4)
    if hi:
        gain *= 1 / (1 + (f / hi) ** 4)
    if slope:
        gain *= (np.maximum(f, 20) / 1000) ** slope
    return np.fft.irfft(spec * gain, len(x))


def synth_crackle(out: Path, seconds: int | None = None, seed: int = 11) -> Path:
    """Prosedürel şömine sesi: alçak alev uğultusu + hafif hışırtı + rastgele odun çıtırtıları ve patlamaları."""
    seconds = seconds or CRACKLE_SECONDS
    rng = np.random.default_rng(seed)
    pad = 3
    n = (seconds + pad) * SR
    t = np.arange(n) / SR
    period = 2 * np.pi / seconds

    def slow_mod(k: int, depth: float) -> np.ndarray:
        m = np.ones(n)
        for i in range(1, k + 1):
            m += depth / i * np.sin(period * (i * 3) * t + rng.uniform(0, 6.3))
        return np.clip(m, 0.2, None)

    out_lr = np.zeros((n, 2))
    for ch in range(2):
        roar = _fft_filter(rng.standard_normal(n), 30, 280, slope=-1.0)
        roar *= 0.22 / np.std(roar) * slow_mod(4, 0.35)
        hiss = _fft_filter(rng.standard_normal(n), 1800, 6500)
        hiss *= 0.01 / np.std(hiss) * slow_mod(3, 0.5)
        out_lr[:, ch] = roar + hiss

    def add_event(at: int, sig: np.ndarray, pan: float) -> None:
        end = min(n, at + len(sig))
        out_lr[at:end, 0] += sig[: end - at] * (1 - pan) / 2
        out_lr[at:end, 1] += sig[: end - at] * (1 + pan) / 2

    count = int(seconds * rng.uniform(4.5, 6.5))
    for at in rng.uniform(0, seconds + pad - 0.2, count):
        amp = min(1.0, 0.07 * (rng.pareto(2.2) + 1))
        pan = rng.uniform(-0.7, 0.7)
        group = 1 if rng.random() > 0.3 else rng.integers(2, 7)
        for k in range(group):
            start = int((at + (k * rng.uniform(0.004, 0.05) if k else 0)) * SR)
            ln = int(SR * rng.uniform(0.002, 0.02))
            env = np.exp(-np.arange(ln) / (SR * rng.uniform(0.0008, 0.005)))
            burst = rng.standard_normal(ln) * env
            burst = np.diff(burst, prepend=0) * 0.25 + burst * 0.75  # yumuşak "pıt" (tizi az)
            add_event(start, burst * amp * (0.6 if k else 1.0), pan)
        if amp > 0.25 and rng.random() < 0.5:  # büyük odun patlaması: kısa gövde sesi
            ln = int(SR * 0.06)
            tt = np.arange(ln) / SR
            body = np.sin(2 * np.pi * rng.uniform(180, 600) * tt) * np.exp(-tt / 0.012) * amp * 0.5
            add_event(int(at * SR), body, pan)

    # Dikişsiz döngü: son `pad` saniyeyi başa bindir
    x = pad * SR
    fade = np.linspace(0, 1, x)[:, None]
    head = out_lr[:x] * fade + out_lr[-x:] * (1 - fade)
    loop = np.concatenate([head, out_lr[x:-x]])[: seconds * SR]
    loop /= np.max(np.abs(loop)) * 1.05
    raw = out.with_suffix(".f32")
    loop.astype("<f4").tofile(raw)
    try:
        media.run(["ffmpeg", "-y", "-f", "f32le", "-ar", str(SR), "-ac", "2", "-i", str(raw),
                   "-af", "lowpass=f=4500,highshelf=f=2500:g=-4,loudnorm=I=-20:TP=-2:LRA=11", "-ar", str(SR),
                   "-c:a", "aac", "-b:a", "160k", str(out)])
    finally:
        raw.unlink(missing_ok=True)
    return out


# ---------------------------------------------------------------------------- yükleme (Telegram)
KEEP_SECONDS = 45            # arka plan videosundan saklanan süre (döngü ilk 40 sn'yi kullanır)
MAX_DOWNLOAD = 3 * 1024 ** 3  # bağlantıdan indirmede üst sınır (3 GB)


def normalize_video(src: Path, out: Path) -> Path:
    """4K/HEVC/uzun videoyu 1080p, 30 fps, H.264 ve en fazla KEEP_SECONDS saniyeye indir (ses korunur)."""
    media.run(["ffmpeg", "-y", "-t", str(KEEP_SECONDS), "-i", str(src),
               "-vf", "scale=w=1920:h=1080:force_original_aspect_ratio=decrease:force_divisible_by=2,"
                      f"fps={media.FPS},format=yuv420p",
               "-c:v", "libx264", "-preset", "medium", "-crf", "20", "-c:a", "aac", "-b:a", "160k",
               "-movflags", "+faststart", str(out)])
    return out


def _file_hash(path: Path) -> str:
    h = hashlib.sha1(str(path.stat().st_size).encode())
    with open(path, "rb") as fh:
        h.update(fh.read(8 * 1024 * 1024))  # büyük dosyalarda yalnızca ilk 8 MB
    return h.hexdigest()[:6]


def save_upload(src: Path, original_name: str) -> Background:
    """Gelen dosyayı (Telegram, bağlantı) arka plan kütüphanesine kaydet ve doğrula."""
    ext = Path(original_name).suffix.lower() or src.suffix.lower()
    if ext not in IMAGE_EXT | VIDEO_EXT:
        raise ValueError("Desteklenmeyen dosya türü (jpg/png/webp ya da mp4/mov gönderin)")
    stem = "".join(c if c.isalnum() else "_" for c in Path(original_name).stem)[:30] or "upload"
    if ext in VIDEO_EXT:  # her videoyu küçült: 4K 300 MB -> 1080p ~30 MB
        dest = user_dir() / f"{stem}_{_file_hash(src)}.mp4"
        try:
            normalize_video(src, dest)
        except Exception:
            dest.unlink(missing_ok=True)
            raise
        finally:
            src.unlink(missing_ok=True)
        ext = ".mp4"
    else:
        dest = user_dir() / f"{stem}_{_file_hash(src)}{ext}"
        shutil.move(str(src), dest)
    bg = Background("video" if ext in VIDEO_EXT else "image", dest)
    try:
        loop_for(bg, (1920, 1080))  # şimdi hazırla (önbelleğe girer); hatalıysa hemen söyle
    except Exception:
        dest.unlink(missing_ok=True)
        raise
    return bg


# ---------------------------------------------------------------------------- uzun videoda arka plan değişimi
ROTATE_XFADE = 2.0  # iki arka plan arasındaki yumuşak geçiş (sn); döngülerin GOP'u (2 sn) ile uyumlu


def _transition(a_loop: Path, b_loop: Path, out: Path, x: float = ROTATE_XFADE) -> Path:
    """A'nın başından (A döngüsü yeni bitti) B'nin sonuna (B döngüsü birazdan başlayacak) yumuşak geçiş."""
    lb = media.duration(b_loop)
    fps = media.FPS
    fc = (f"[0:v]trim=0:{x:.3f},setpts=PTS-STARTPTS,fps={fps}[a];"
          f"[1:v]trim={lb - x:.3f}:{lb:.3f},setpts=PTS-STARTPTS,fps={fps}[b];"
          f"[a][b]xfade=transition=fade:duration={x:.3f}:offset=0,format=yuv420p[o]")
    media.run(["ffmpeg", "-y", "-i", str(a_loop), "-i", str(b_loop), "-filter_complex", fc, "-map", "[o]", "-an",
               "-c:v", "libx264", "-preset", "slow", "-crf", str(LOOP_CRF), "-g", str(fps * 2),
               "-pix_fmt", "yuv420p", str(out)])
    return out


def rotation_playlist(order: list[Background], total_sec: float, seg_range: tuple[float, float],
                      rng: random.Random, workdir: Path, size: tuple[int, int] = (1920, 1080),
                      loops: list[Path] | None = None) -> Path:
    """Arka planları seg_range (sn) aralığında değiştiren concat listesi; her değişimde yumuşak geçiş.

    Her arka plan kendi döngüsünün tam katı kadar oynar (sonu = başı), geçiş de sonraki arka planın
    döngü sonundan başına akar; böylece hiçbir yerde atlama olmaz ve uzun video yeniden kodlanmaz.
    """
    workdir.mkdir(parents=True, exist_ok=True)
    # Not: parçalar MP4 olarak birleştirilir; MPEG-TS ile concat ffmpeg 7.0'da çöküyor.
    loops = loops or [loop_for(b, size) for b in order]   # hazır döngüler verilirse yeniden kodlanmaz
    lens = [media.duration(lp) for lp in loops]
    lines: list[str] = []
    t, i = 0.0, 0
    while True:
        k = max(1, round(rng.uniform(*seg_range) / lens[i]))
        lines += [f"file '{loops[i]}'"] * k
        t += k * lens[i]
        if t >= total_sec:
            break
        if len(order) < 2:  # tek arka plan: geçişsiz tekrar
            continue
        j = (i + 1) % len(order)
        tr = workdir / f"x_{i}_{j}.mp4"
        if not tr.exists():
            _transition(loops[i], loops[j], tr)
        lines.append(f"file '{tr}'")
        t += ROTATE_XFADE
        i = j
    playlist = workdir / "background.txt"
    playlist.write_text("\n".join(lines) + "\n")
    return playlist


def direct_url(url: str) -> str:
    """Google Drive / Dropbox paylaşım linkini doğrudan indirme linkine çevir."""
    import re
    url = url.strip()
    m = re.search(r"drive\.google\.com/(?:file/d/|open\?id=|uc\?(?:export=download&)?id=)([\w-]{10,})", url)
    if m:
        return f"https://drive.usercontent.google.com/download?id={m.group(1)}&export=download&confirm=t"
    if "dropbox.com" in url:
        url = url.replace("dl=0", "dl=1")
        return url if "dl=1" in url else url + ("&" if "?" in url else "?") + "dl=1"
    return url


def import_url(url: str) -> Background:
    """Bağlantıdaki (Drive, Dropbox ya da doğrudan .mp4/.mov) videoyu indirip arka plan olarak ekle."""
    import re
    link = direct_url(url)
    tmp = cache_dir() / f"download_{hashlib.sha1(link.encode()).hexdigest()[:8]}.bin"
    try:
        with requests.get(link, stream=True, timeout=(20, 120), allow_redirects=True) as r:
            r.raise_for_status()
            ctype = r.headers.get("Content-Type", "").lower()
            if "text/html" in ctype:
                raise ValueError("Link bir dosya değil, bir web sayfası açıyor. Google Drive'da dosyayı "
                                 "'Bağlantıya sahip olan herkes' ile paylaşın ve o linki gönderin.")
            name = "linked_video.mp4"
            m = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)', r.headers.get("Content-Disposition", ""))
            if m:
                name = m.group(1)
            elif Path(link.split("?")[0]).suffix.lower() in VIDEO_EXT | IMAGE_EXT:
                name = Path(link.split("?")[0]).name
            if Path(name).suffix.lower() not in VIDEO_EXT | IMAGE_EXT:
                name = Path(name).stem + (".mov" if "quicktime" in ctype else ".mp4")
            size = 0
            with open(tmp, "wb") as fh:
                for chunk in r.iter_content(4 << 20):
                    size += len(chunk)
                    if size > MAX_DOWNLOAD:
                        raise ValueError("Dosya 3 GB'tan büyük; videoyu kısaltıp tekrar deneyin.")
                    fh.write(chunk)
        return save_upload(tmp, name)
    finally:
        tmp.unlink(missing_ok=True)


def remove(name: str) -> bool:
    p = user_dir() / name
    if p.exists() and p.parent == user_dir():
        p.unlink()
        return True
    return False
