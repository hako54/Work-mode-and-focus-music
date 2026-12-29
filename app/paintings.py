"""Tablo sahneleri (ör. karlı Noel köyü resmi): kamera sabit, kar yağar, ışıklar pırıldar.

Resimler /tablo <link> ile ya da Telegram'dan 'tablo' açıklamalı fotoğrafla eklenir ve
DATA_DIR/assets/paintings altında saklanır. Döngüler önbelleğe alınır (her resim + boyut için bir kez).
"""
from __future__ import annotations

import hashlib
import logging
import random
from pathlib import Path

import requests
from PIL import Image

from . import fireplace, fx
from .config import CONFIG

log = logging.getLogger(__name__)

IMAGE_EXT = {".png", ".jpg", ".jpeg", ".webp"}
BUNDLED_DIR = Path(__file__).resolve().parent.parent / "assets" / "paintings"   # repoya eklenen tablolar
UA = {"User-Agent": "EvermoreRomanceBot/1.0"}


def paint_dir() -> Path:
    d = CONFIG.data_dir / "assets" / "paintings"
    d.mkdir(parents=True, exist_ok=True)
    return d


def bundled() -> list[Path]:
    return sorted(p for p in BUNDLED_DIR.iterdir() if p.suffix.lower() in IMAGE_EXT) if BUNDLED_DIR.exists() else []


def paintings() -> list[Path]:
    """Kullanılan tablolar: Telegram'dan eklenenler + repodaki hazır tablolar (/tablo sil ile gizlenebilir)."""
    hidden = set((paint_dir() / ".hidden").read_text().split()) if (paint_dir() / ".hidden").exists() else set()
    own = [p for p in paint_dir().iterdir() if p.suffix.lower() in IMAGE_EXT]
    return sorted([*own, *(p for p in bundled() if p.name not in hidden)], key=lambda p: p.name)


def _save_image(src: Path, hint: str = "tablo") -> Path:
    with Image.open(src) as im:
        im = im.convert("RGB")
        if im.width < 800 or im.height < 400:
            raise ValueError(f"Resim çok küçük ({im.width}x{im.height}); en az 1280x720 önerilir")
        digest = hashlib.sha1(im.tobytes()[:2_000_000]).hexdigest()[:10]
        out = paint_dir() / f"{hint}_{digest}.png"
        im.save(out)
    return out


def add_from_url(url: str, hint: str = "tablo") -> Path:
    tmp = paint_dir() / "_download.tmp"
    try:
        with requests.get(url.strip(), headers=UA, stream=True, timeout=120) as r:
            r.raise_for_status()
            if "image" not in r.headers.get("Content-Type", "image"):
                raise ValueError("Bu link bir resim değil (sayfa döndü). Resmin doğrudan linkini gönderin.")
            with tmp.open("wb") as fh:
                for chunk in r.iter_content(1 << 16):
                    fh.write(chunk)
        return _save_image(tmp, hint)
    finally:
        tmp.unlink(missing_ok=True)


def add_file(path: Path, hint: str = "tablo") -> Path:
    return _save_image(path, hint)


def remove(name: str) -> bool:
    for p in paintings():
        if p.name == name or p.stem == name:
            if p.parent == BUNDLED_DIR:   # repodaki tablo silinmez, gizlenir
                f = paint_dir() / ".hidden"
                f.write_text((f.read_text() if f.exists() else "") + p.name + "\n")
            else:
                p.unlink()
            return True
    return False


def loop_for(image: Path, size: tuple[int, int] = (1920, 1080)) -> Path:
    """Resmin (önbellekli) kar + pırıltı döngüsü."""
    w, h = size
    indoor = is_room(image)
    key = hashlib.sha1(f"{image.name}:{image.stat().st_size}:{w}x{h}:v2:{indoor}".encode()).hexdigest()[:12]
    out = fireplace.cache_dir() / f"paint_{key}.mp4"
    if out.exists():
        out.touch()
        return out
    fx.painting_loop(image, out, size, indoor=indoor)
    return out


def is_room(image: Path) -> bool:
    """Kar yağan pencereli oda sahnesi mi (kar yalnız pencerede, ateş titrer)."""
    return image.name.startswith("room_")


def rooms() -> list[Path]:
    return [p for p in paintings() if is_room(p)]


ROOM_PROMPTS = (
    "romantic living room at night, a stone fireplace with a warm crackling fire, two glasses of red wine and a "
    "bottle on a low table in front of the fire, many lit candles, rose petals, a soft fur rug and cushions, "
    "large window with gentle snowfall outside, dim warm golden light",
    "cozy romantic cabin at night, fireplace glowing, two wine glasses clinking on a wooden tray, candles on the "
    "mantel, heart-shaped candle light, plush blanket on a sofa facing the fire, dark blue night outside the window",

    "cozy wooden cabin living room at night, a large window showing heavy snowfall over a snowy village with warm "
    "glowing windows, a black wood stove with a crackling fire, a Christmas tree with warm fairy lights, candles, "
    "cream sofa with knitted blankets, coffee cups on a round table",
    "cozy living room at night, a stone fireplace with a crackling fire on the right, floor-to-ceiling windows with "
    "gentle snowfall over snowy trees and street lamps, a glowing Christmas tree, fairy lights, candles, plush "
    "armchair and blankets, books and a teapot on a wooden table",
    "cozy cabin interior in winter night, a cast iron stove with a warm fire, big panoramic window with falling snow "
    "and a snowy forest with distant cabin lights, string lights along the beams, a decorated Christmas tree, "
    "candles, soft cushions, hot cocoa",
    "cozy reading nook by a large snowy window at night, a small fireplace with flames, snow falling over a quiet "
    "village with lantern-lit houses, Christmas garland with warm lights, candles, wool blankets, a cup of tea",
)
ROOM_STYLE = (", photorealistic, warm cinematic lighting, wide angle, highly detailed, peaceful and inviting, "
              "no people, no text, no logos")


def make_room(index: int, seed: int | None = None) -> Path | None:
    """Yapay zeka ile özgün kar yağan pencereli şömineli oda görseli (Stability). Anahtar yoksa None."""
    from . import visuals
    prompt = ROOM_PROMPTS[index % len(ROOM_PROMPTS)] + ROOM_STYLE
    out = paint_dir() / f"room_{index}_{seed or 0}.png"
    img = visuals.generate_image(prompt, out, "16:9", seed=seed, fallback=False)
    return img


def pick(rng: random.Random, avoid: str | None = None) -> Path | None:
    pool = paintings()
    if len(pool) > 1 and avoid:
        pool = [p for p in pool if p.name != avoid] or pool
    return rng.choice(pool) if pool else None


STREET_PROMPTS = (
    "a snowy New England-style small town street at night, glowing Christmas cafe with warm windows, wreaths, "
    "garlands and red bows, old brick houses with fairy lights, vintage street lamps, snow-covered trees",
    "a winding snowy lane into a quiet village at Christmas, white picket fences with garlands and lanterns, a lit "
    "church steeple, houses with warm glowing windows, a decorated Christmas tree by a little shop",
    "a cozy Christmas bookshop and cafe on a snowy old street at night, arched windows glowing warm, garlands, a bench "
    "under a lamp post, trees wrapped in golden lights, gentle snowfall",
    "a glowing Christmas cafe beside a frozen pond in a snowy village at night, string lights, wreaths, warm windows, "
    "snow-covered trees with fairy lights, lanterns along the water",
)
STREET_STYLE = (", detailed painterly illustration, warm golden lights, soft falling snow, magical and peaceful, "
                "wide 16:9 composition, no people, no text, no logos")


def make_street(index: int, seed: int | None = None) -> Path | None:
    """Yapay zeka ile özgün karlı Noel kasabası tablosu (Stability). Anahtar yoksa None."""
    from . import visuals
    prompt = STREET_PROMPTS[index % len(STREET_PROMPTS)] + STREET_STYLE
    out = paint_dir() / f"christmas_ai_{index}_{seed or 0}.png"
    return visuals.generate_image(prompt, out, "16:9", seed=seed, fallback=False)
