"""Gerçek yağmur sesi: Freesound (CC0) kayıtları + Pexels yağmur videolarının kendi sesi.

Müziğin içinde yapay yağmur olmaz (müzik talimatı ses efektini yasaklar); yağmur ayrı ve gerçek bir kayıttan
gelir. Adaylar "yağmurluk" ölçüsüyle sıralanır: geniş bantlı, düzgün, sürekli hışırtı/şıpırtı (müzik, konuşma,
trafik ya da tek tük damla değil). /yagmursesi ara ile Telegram'da dinleyip seçilir; seçilmezse en iyisi kullanılır.
"""
from __future__ import annotations

import json
import logging
import shutil
import subprocess
from pathlib import Path

import numpy as np
import requests

from . import fireplace, media, stock
from .config import CONFIG
from .firesound import FREESOUND_URL, _interleave, _smallest_file

log = logging.getLogger(__name__)

FREESOUND_QUERIES = ("rain on window", "steady rain", "rain on roof", "gentle rain")
PEXELS_QUERIES = ("rain on window", "rain falling night", "raindrops window", "heavy rain street")
BAD_WORDS = ("music", "voice", "talk", "song", "traffic", "car", "crowd", "synth", "drone", "thunderstorm siren",
             "people", "city noise", "train")
MAX_DOWNLOADS = 10
PICK_COUNT = 4
MIN_RAIN = 0.18          # yağmurluk ölçüsünün alt sınırı
RAIN_EQ = "highpass=f=70,lowshelf=f=200:g=2,highshelf=f=7000:g=-3"
AUTO_CACHE = "rain_auto_v2"


def user_rain() -> Path:
    return fireplace.cache_dir() / "rain_user.m4a"


def pick_dir() -> Path:
    d = fireplace.cache_dir() / "rain_pick"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _bad(title: str) -> bool:
    t = title.lower()
    return any(w in t for w in BAD_WORDS)


def rain_score(path: Path, seconds: float = 40.0) -> tuple[float, float, float]:
    """(skor, spektral düzlük, ses seviyesi dalgalanması dB). Gerçek sürekli yağmur: düz spektrum, sabit seviye."""
    sr = 22050
    proc = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-t", str(seconds), "-ac", "1", "-ar", str(sr),
                           "-f", "f32le", "-"], capture_output=True)
    if proc.returncode != 0:
        return 0.0, 0.0, 99.0
    x = np.frombuffer(proc.stdout, "<f4").astype(np.float64)
    if x.size < sr * 10 or np.sqrt((x ** 2).mean()) < 1e-4:
        return 0.0, 0.0, 99.0
    n = 2048
    frames = x[: (x.size // n) * n].reshape(-1, n) * np.hanning(n)
    spec = np.abs(np.fft.rfft(frames, axis=1)) ** 2 + 1e-12
    band = spec[:, 10:700]                                     # ~100 Hz – 7.5 kHz
    flat = float(np.mean(np.exp(np.log(band).mean(axis=1)) / band.mean(axis=1)))
    rms_db = 10 * np.log10((frames ** 2).mean(axis=1) + 1e-12)
    wobble = float(np.std(rms_db))
    score = flat - 0.02 * max(0.0, wobble - 2.0)
    return score, flat, wobble


def _freesound_sources() -> list[dict]:
    if not CONFIG.freesound_api_key:
        return []
    out: list[dict] = []
    for q in FREESOUND_QUERIES:
        try:
            r = requests.get(FREESOUND_URL, headers=fireplace.UA, timeout=30, params={
                "query": q, "filter": 'license:"Creative Commons 0" duration:[30 TO 900]',
                "fields": "id,name,previews,duration,username", "sort": "rating_desc", "page_size": 8,
                "token": CONFIG.freesound_api_key})
            r.raise_for_status()
        except requests.RequestException as e:
            log.warning("Freesound yağmur araması başarısız (%s): %s", q, e)
            continue
        for s in r.json().get("results", []):
            url = (s.get("previews") or {}).get("preview-hq-mp3")
            if url and not _bad(s.get("name", "")):
                out.append({"key": f"fs{s['id']}", "url": url, "ext": ".mp3", "source": "Freesound, CC0",
                            "title": f"{s.get('name', '')} — {s.get('username', '')}"})
    return out


def _pexels_sources() -> list[dict]:
    if not stock.available():
        return []
    out: list[dict] = []
    for q in PEXELS_QUERIES:
        try:
            res = stock._get("/videos/search", {"query": q, "per_page": 20, "size": "small"})
        except (requests.RequestException, ValueError) as e:
            log.warning("Pexels yağmur araması başarısız (%s): %s", q, e)
            continue
        for v in res.get("videos", []):
            f = _smallest_file(v.get("video_files", []))
            slug = str(v.get("url", "")).rstrip("/").rsplit("/", 1)[-1]
            if f and v.get("duration", 0) >= 20 and "rain" in slug and not _bad(slug):
                out.append({"key": f"px{v['id']}", "url": f["link"], "ext": ".mp4", "source": "Pexels video sesi",
                            "title": slug.replace("-", " ")[:80] or f"Pexels {v['id']}"})
    return out


def prepare(src: Path, out: Path) -> bool:
    """Ses (ya da videonun sesi) -> en fazla 120 sn, hafif EQ, dikişsiz döngü. Uygun değilse False."""
    wav = out.with_name(out.stem + ".raw.wav")
    try:
        media.run(["ffmpeg", "-y", "-i", str(src), "-vn", "-af", RAIN_EQ, "-ac", "2", "-ar", str(fireplace.SR),
                   "-t", "120", str(wav)])
        if media.duration(wav) < 15:
            return False
        tmp = out.with_name(out.stem + ".part.m4a")
        fireplace.seamless_audio_loop(wav, tmp, xfade=3.0)
        tmp.replace(out)
        return True
    except media.MediaError:
        return False
    finally:
        wav.unlink(missing_ok=True)


def find_candidates(n: int = PICK_COUNT, min_score: float = MIN_RAIN) -> list[dict]:
    sources = _interleave(_freesound_sources(), _pexels_sources())
    d = pick_dir()
    for old in d.iterdir():
        if old.is_file():
            old.unlink()
    work = d / "_dl"
    work.mkdir(exist_ok=True)
    scored = []
    try:
        for k, src in enumerate(sources[:MAX_DOWNLOADS]):
            raw = work / f"{k}{src['ext']}"
            try:
                stock._download(src["url"], raw)
            except (requests.RequestException, OSError) as e:
                log.warning("Yağmur sesi adayı alınamadı (%s): %s", src["title"], e)
                continue
            sc = rain_score(raw)
            log.info("Yağmur sesi adayı: %s [%s] — skor %.2f (düzlük %.2f, dalga %.1f dB)", src["title"],
                     src["source"], *sc)
            if sc[0] >= min_score:
                scored.append((sc[0], raw, src))
        scored.sort(key=lambda t: t[0], reverse=True)
        out: list[dict] = []
        for score, raw, src in scored:
            if len(out) >= n:
                break
            path = d / f"cand_{len(out) + 1}.m4a"
            if not prepare(raw, path):
                continue
            meta = {"title": src["title"], "source": src["source"], "score": round(score, 2), "path": str(path)}
            path.with_suffix(".json").write_text(json.dumps(meta))
            out.append(meta)
        return out
    finally:
        shutil.rmtree(work, ignore_errors=True)


def choose(i: int) -> Path:
    src = pick_dir() / f"cand_{i}.m4a"
    if not src.exists():
        raise ValueError("Bu aday artık yok; /yagmursesi ara ile yeniden arayın")
    shutil.copyfile(src, user_rain())
    shutil.copyfile(src.with_suffix(".json"), user_rain().with_suffix(".json"))
    return user_rain()


def auto_best(out: Path) -> Path | None:
    cands = find_candidates(n=1)
    if not cands:
        log.warning("Uygun gerçek yağmur kaydı bulunamadı")
        return None
    src = Path(cands[0]["path"])
    shutil.copyfile(src, out)
    shutil.copyfile(src.with_suffix(".json"), out.with_suffix(".json"))
    return out


def save_upload(src: Path) -> Path:
    if not prepare(src, user_rain()):
        raise media.MediaError("Ses en az 15 saniye olmalı")
    user_rain().with_suffix(".json").write_text(json.dumps({"title": "yüklediğin kayıt", "source": "Telegram"}))
    return user_rain()


def reset() -> None:
    for name in ("rain_user.m4a", "rain_user.json", f"{AUTO_CACHE}.m4a", f"{AUTO_CACHE}.json"):
        (fireplace.cache_dir() / name).unlink(missing_ok=True)


def source_label() -> str:
    for path, label in ((user_rain(), "seçtiğin/yüklediğin kayıt"),
                        (fireplace.cache_dir() / f"{AUTO_CACHE}.m4a", "otomatik seçilen gerçek kayıt")):
        if path.exists():
            meta = fireplace._meta(path)
            return label + (f": {meta['title']} ({meta['source']})" if meta.get("title") else "")
    return "yedek ses (gerçek kayıt bulunamadı)"
