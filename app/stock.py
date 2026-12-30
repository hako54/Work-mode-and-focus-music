"""Temaya uygun stok video/fotoğraf (Pexels) ve bunlardan dikişsiz dönen kolaj videosu.

Pexels içerikleri ücretsizdir ve ticari kullanıma izin verir (atıf zorunlu değil;
açıklamaya yine de "Footage: Pexels" eklenir). PEXELS_API_KEY yoksa ya da yeterli
içerik bulunamazsa None döner; pipeline şömine/görsel yedeğine geçer.
"""
from __future__ import annotations

import logging
import random
import subprocess
import shutil
from dataclasses import dataclass
from pathlib import Path

import requests

from . import media
from .config import CONFIG
from .themes import Theme

log = logging.getLogger(__name__)

API = "https://api.pexels.com"
SEGMENT_SEC = 14.0     # kolajdaki her klip/fotoğrafın süresi (sakin: uzun sahneler)
XFADE_SEC = 3.0        # aralarındaki yumuşak geçiş
N_VIDEOS = 5
N_PHOTOS = 2
SLOW_DEFAULT = 1.25    # 24-30 fps kliplerde hafif ağır çekim
SLOW_MAX = 2.0         # 50-60 fps kliplerde akıcı 2x ağır çekim
NO_SPEEDUP = ("timelapse", "time lapse", "hyperlapse", "fast motion", "speed")


@dataclass(frozen=True)
class StockItem:
    provider_id: str   # "v123" / "p456"
    kind: str          # video | photo
    path: Path
    slow: float = 1.0  # ağır çekim katsayısı (2.0 = yarı hız)


def available() -> bool:
    return bool(CONFIG.pexels_api_key)


def _get(path: str, params: dict) -> dict:
    r = requests.get(API + path, params=params, headers={"Authorization": CONFIG.pexels_api_key}, timeout=30)
    r.raise_for_status()
    return r.json()


def _download(url: str, out: Path) -> Path:
    with requests.get(url, stream=True, timeout=120) as r:
        r.raise_for_status()
        with open(out, "wb") as fh:
            for chunk in r.iter_content(1 << 20):
                fh.write(chunk)
    return out


def _best_file(files: list[dict]) -> dict | None:
    mp4 = [f for f in files if f.get("file_type") == "video/mp4" and f.get("width") and f.get("height")]
    landscape = [f for f in mp4 if f["width"] >= f["height"]] or mp4
    if not landscape:
        return None
    # 1920 genişliğe yakın (4K gereksiz) ve mümkünse 50-60 fps (akıcı ağır çekim için)
    return min(landscape, key=lambda f: (abs(f["width"] - 1920) // 400, -(f.get("fps") or 30), -f["width"]))


def slow_factor(f: dict) -> float:
    """60 fps klip 2x ağır çekime akıcı dayanır; 24-30 fps klipler hafifçe yavaşlatılır."""
    fps = float(f.get("fps") or 30)
    return min(SLOW_MAX, round(fps / media.FPS, 1)) if fps >= 45 else SLOW_DEFAULT


def _calm(v: dict) -> bool:
    """Hızlandırılmış (timelapse vb.) klipleri ele."""
    text = " ".join(str(v.get(k, "")) for k in ("url", "tags")).lower()
    return not any(w in text for w in NO_SPEEDUP)


def fetch(theme: Theme, dest: Path, used: set[str], rng: random.Random) -> list[StockItem]:
    """Temaya uygun klip ve fotoğrafları indir (daha önce kullanılanları atla)."""
    if not available():
        return []
    dest.mkdir(parents=True, exist_ok=True)
    items: list[StockItem] = []
    try:
        vids: list[dict] = []
        for q in rng.sample(list(theme.video_queries), len(theme.video_queries)):
            res = _get("/videos/search", {"query": q, "orientation": "landscape", "per_page": 15,
                                          "size": "medium"})
            vids += [v for v in res.get("videos", []) if v.get("duration", 0) >= SEGMENT_SEC / SLOW_DEFAULT + 1
                     and f"v{v['id']}" not in used and _calm(v)]
        rng.shuffle(vids)
        seen: set[str] = set()
        for v in vids:
            if len([i for i in items if i.kind == "video"]) >= N_VIDEOS:
                break
            pid = f"v{v['id']}"
            f = _best_file(v.get("video_files", []))
            if pid in seen or not f:
                continue
            seen.add(pid)
            try:
                items.append(StockItem(pid, "video", _download(f["link"], dest / f"{pid}.mp4"), slow_factor(f)))
            except requests.RequestException as e:
                log.warning("Pexels video indirilemedi (%s): %s", pid, e)
        photos: list[dict] = []
        for q in theme.photo_queries:
            res = _get("/v1/search", {"query": q, "orientation": "landscape", "per_page": 15})
            photos += [p for p in res.get("photos", []) if f"p{p['id']}" not in used]
        rng.shuffle(photos)
        for p in photos[:N_PHOTOS]:
            pid = f"p{p['id']}"
            url = p.get("src", {}).get("large2x") or p.get("src", {}).get("original")
            if not url:
                continue
            try:
                items.append(StockItem(pid, "photo", _download(url, dest / f"{pid}.jpg")))
            except requests.RequestException as e:
                log.warning("Pexels fotoğraf indirilemedi (%s): %s", pid, e)
    except (requests.RequestException, ValueError, KeyError) as e:
        log.warning("Pexels araması başarısız (%s): %s", theme.key, e)
    return items


def fetch_photos(queries: tuple[str, ...], dest: Path, used: set[str], rng: random.Random,
                 n: int = 3) -> list[StockItem]:
    """Kapak adayları: her aramadan bir tane olacak şekilde n fotoğraf (yatay, daha önce kullanılmamış)."""
    if not available():
        return []
    dest.mkdir(parents=True, exist_ok=True)
    out: list[StockItem] = []
    seen: set[str] = set()
    try:
        pools = []
        for q in queries:
            res = _get("/v1/search", {"query": q, "orientation": "landscape", "per_page": 15})
            pools.append([p for p in res.get("photos", []) if f"p{p['id']}" not in used])
        while len(out) < n and any(pools):
            for pool in pools:
                if len(out) >= n:
                    break
                while pool:
                    p = pool.pop(rng.randrange(min(len(pool), 5)))  # en alakalı ilk sonuçlardan
                    pid = f"p{p['id']}"
                    url = p.get("src", {}).get("large2x") or p.get("src", {}).get("original")
                    if pid in seen or not url:
                        continue
                    seen.add(pid)
                    try:
                        out.append(StockItem(pid, "photo", _download(url, dest / f"{pid}.jpg")))
                    except requests.RequestException as e:
                        log.warning("Kapak fotoğrafı indirilemedi (%s): %s", pid, e)
                        continue
                    break
    except (requests.RequestException, ValueError, KeyError) as e:
        log.warning("Pexels kapak araması başarısız: %s", e)
    return out


def fetch_scene(queries: tuple[str, ...], dest: Path, used: set[str], rng: random.Random,
                allow_photo: bool = False) -> StockItem | None:
    """Tek sahneli video için temaya uygun TEK bir klip indir (allow_photo: yoksa tek fotoğraf)."""
    if not available():
        return None
    dest.mkdir(parents=True, exist_ok=True)
    try:
        for q in queries:  # önce en uygun arama
            res = _get("/videos/search", {"query": q, "orientation": "landscape", "per_page": 15, "size": "medium"})
            vids = [v for v in res.get("videos", []) if v.get("duration", 0) >= 12 and f"v{v['id']}" not in used
                    and _calm(v)]
            for v in rng.sample(vids[:6], min(6, len(vids))):  # en alakalı ilk sonuçlardan biri
                f = _best_file(v.get("video_files", []))
                if f:
                    pid = f"v{v['id']}"
                    return StockItem(pid, "video", _download(f["link"], dest / f"{pid}.mp4"), slow_factor(f))
        for q in (queries if allow_photo else ()):
            res = _get("/v1/search", {"query": q, "orientation": "landscape", "per_page": 15})
            photos = [p for p in res.get("photos", []) if f"p{p['id']}" not in used]
            if photos:
                p = rng.choice(photos[:6])
                url = p.get("src", {}).get("large2x") or p.get("src", {}).get("original")
                if url:
                    return StockItem(f"p{p['id']}", "photo", _download(url, dest / f"p{p['id']}.jpg"))
    except (requests.RequestException, ValueError, KeyError) as e:
        log.warning("Pexels sahne araması başarısız: %s", e)
    return None


def festive_score(path: Path) -> float:
    """Noel ışıkları ölçüsü: akşam/gece karesinde sıcak, parlak ışık noktalarının oranı (3 karenin ortancası).

    Işıksız yol/manzara ve gündüz çekimleri ~0 alır; süslü evler, ışıklı sokaklar, Noel pazarları yüksek."""
    import numpy as np
    total = media.duration(path)
    vals = []
    for frac in (0.2, 0.5, 0.8):
        proc = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{total * frac:.2f}", "-i", str(path), "-frames:v", "1",
                               "-vf", "scale=640:360", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], capture_output=True)
        if proc.returncode != 0 or len(proc.stdout) < 640 * 360 * 3:
            continue
        a = np.frombuffer(proc.stdout[:640 * 360 * 3], np.uint8).reshape(360, 640, 3).astype(np.float32) / 255
        lum = a.mean(axis=2)
        # küçük peri ışıkları da sayılsın: sıcak (kırmızı > mavi), parlak ve çevresinden belirgin noktalar
        warm = (a[..., 0] > 0.62) & (a[..., 0] >= a[..., 2] + 0.08) & (lum > 0.45)
        night = 1.0 if lum.mean() < 0.42 else 0.3      # akşam/gece çekimi tercih
        green = (a[..., 1] > a[..., 0] + 0.05) & (a[..., 1] > a[..., 2] + 0.03) & (lum > 0.2)
        if green.mean() > SUMMER_GREEN:                # yemyeşil yapraklar/çimen: yaz çekimi, Noel'e uymaz
            vals.append(0.0)
            continue
        vals.append(float(warm.mean()) * night)
    return sorted(vals)[len(vals) // 2] if vals else 0.0


def fire_fill(path: Path) -> float:
    """Karede alev/kor rengi oranı (3 karenin ortancası): yakın plan, ekranı dolduran şömine ateşi yüksek alır."""
    import numpy as np
    total = media.duration(path)
    vals = []
    for frac in (0.2, 0.5, 0.8):
        proc = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{total * frac:.2f}", "-i", str(path), "-frames:v", "1",
                               "-vf", "scale=320:180", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], capture_output=True)
        if proc.returncode != 0 or len(proc.stdout) < 320 * 180 * 3:
            continue
        a = np.frombuffer(proc.stdout[:320 * 180 * 3], np.uint8).reshape(180, 320, 3).astype(np.float32) / 255
        r, g, b = a[..., 0], a[..., 1], a[..., 2]
        fire = (r > 0.45) & (r > g + 0.06) & (g >= b - 0.02) & ((r + g + b) / 3 > 0.22)
        vals.append(float(fire.mean()))
    return sorted(vals)[len(vals) // 2] if vals else 0.0


# Şöminenin kendisi görünsün: ateş karenin bir kısmı (çerçeve, taş/tuğla, oda da görünür), tamamı değil.
FIRE_FILL_MIN = 0.04   # ateş belirgin olsun (karenin en az ~%4'ü)
FIRE_FILL_MAX = 0.30   # ama ekranı kaplamasın (yakın plan "sadece alev" çekimleri elenir)


def fire_motion(path: Path) -> float:
    """Gerçekten yanan ateş: parlak, sıcak renkli VE kıpırdayan piksellerin oranı (0,25 sn arayla iki kare).
    Turuncu tuğla, lamba, ahşap gibi duran sıcak renkler sayılmaz."""
    import numpy as np
    total = media.duration(path)
    vals = []
    for frac in (0.25, 0.5, 0.75):
        frames = []
        for dt in (0.0, 0.25):
            proc = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{total * frac + dt:.2f}", "-i", str(path),
                                   "-frames:v", "1", "-vf", "scale=320:180", "-f", "rawvideo", "-pix_fmt", "rgb24",
                                   "-"], capture_output=True)
            if proc.returncode != 0 or len(proc.stdout) < 320 * 180 * 3:
                break
            frames.append(np.frombuffer(proc.stdout[:320 * 180 * 3], np.uint8).reshape(180, 320, 3)
                          .astype(np.float32) / 255)
        if len(frames) < 2:
            continue
        a, b = frames
        warm = (a[..., 0] > 0.6) & (a[..., 0] > a[..., 1] + 0.05) & (a.mean(axis=2) > 0.35)
        moving = np.abs(a - b).mean(axis=2) > 0.06
        vals.append(float((warm & moving).mean()))
    return sorted(vals)[len(vals) // 2] if vals else 0.0


FIRE_MOTION_MIN = 0.005   # karenin en az ~%0,5'i titreyen alev olmalı (ateşsiz şömine elenir)


def fireplace_framing(path: Path, fill_max: float = FIRE_FILL_MAX) -> bool:
    """Ateş gerçekten yanıyor (titreyen alev var) ama kareyi doldurmuyor: şömine gövdesi ve çevresi de kadrajda."""
    return FIRE_FILL_MIN <= fire_fill(path) <= fill_max and fire_motion(path) >= FIRE_MOTION_MIN


SUMMER_GREEN = 0.12  # karenin %12'sinden fazlası canlı yeşilse yaz çekimi sayılır
FESTIVE_MIN = 0.003   # karenin en az ~%0,3'ü sıcak ışık (süs ışıkları, aydınlık pencereler)


def fetch_scene_clips(queries: tuple[str, ...], dest: Path, used: set[str], rng: random.Random,
                      n: int = 3, require_words: tuple[str, ...] = (),
                      accept=None, max_downloads: int | None = None, exclude_words: tuple[str, ...] = (),
                      same_shoot: bool = False) -> list[StockItem]:
    """Aynı temadan farklı çekimler, en fazla n video. Her aramadan en fazla birkaç klip alınır ki
    sahneler çeşitlensin; aramalar biterse ikinci turda kalanlardan tamamlanır.

    require_words: Pexels açıklamasında (url) bu kelimelerden biri olmalı. accept: indirilen klibi kontrol eden
    fonksiyon (False ise atılır, sıradaki denenir); en fazla max_downloads indirme."""
    if not available():
        return []
    dest.mkdir(parents=True, exist_ok=True)
    out: list[StockItem] = []
    per_query = max(2, -(-n // max(1, len(queries))))
    pools: list[list[dict]] = []
    leftovers: list[dict] = []
    for q in queries:
        try:
            res = _get("/videos/search", {"query": q, "orientation": "landscape", "per_page": 20, "size": "medium"})
        except (requests.RequestException, ValueError) as e:
            log.warning("Pexels sahne araması başarısız (%s): %s", q, e)
            continue
        vids = [v for v in res.get("videos", []) if v.get("duration", 0) >= 12 and f"v{v['id']}" not in used
                and _calm(v) and (not require_words
                                  or any(w in str(v.get("url", "")).lower() for w in require_words))
                and not any(w in str(v.get("url", "")).lower() for w in exclude_words)]
        vids = rng.sample(vids[:12], min(12, len(vids)))
        pools.append(vids[:per_query])
        leftovers += vids[per_query:]
    # aramalar arasında sırayla (çift sahnesi, mekân, çift, mekân…), sonra kalanlar
    order = [pool[i] for i in range(per_query) for pool in pools if i < len(pool)] + leftovers
    if same_shoot:  # devamlılık: önce aynı çekimcinin aynı gün çektiği klipler (aynı yer, aynı hava, aynı ışık)
        order = _shoot_first(order)
    seen: set[int] = set()
    downloads = 0
    limit = max_downloads or n * 3
    for v in order:
        if len(out) >= n or downloads >= limit:
            break
        if v.get("id") in seen:
            continue
        seen.add(v.get("id"))
        f = _best_file(v.get("video_files", []))
        if not f:
            continue
        pid = f"v{v['id']}"
        try:
            path = _download(f["link"], dest / f"{pid}.mp4")
            downloads += 1
        except requests.RequestException as e:
            log.warning("Sahne klibi indirilemedi (%s): %s", pid, e)
            continue
        if accept is not None and not accept(path):
            log.info("Klip elendi (%s): aranan görüntü yok", pid)
            path.unlink(missing_ok=True)
            continue
        out.append(StockItem(pid, "video", path, slow_factor(f)))
    return out


CINEMA_MIN = 0.35


def ember_score(path: Path) -> float:
    """Karanlık, sade, geniş ateşli şömine (0-1): oda loş, alev yatayda geniş yer kaplıyor."""
    import numpy as np
    total = media.duration(path)
    p = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{total * 0.5:.2f}", "-i", str(path), "-frames:v", "1",
                        "-vf", "scale=160:90:flags=area", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                       capture_output=True)
    if p.returncode != 0 or len(p.stdout) < 160 * 90 * 3:
        return 0.0
    f = np.frombuffer(p.stdout[:160 * 90 * 3], np.uint8).reshape(90, 160, 3).astype(np.float32) / 255
    hot = (f[..., 0] > 0.6) & (f[..., 0] > f[..., 2] + 0.2)
    if hot.mean() < 0.01:
        return 0.0
    room_lum = float(f.mean(axis=2)[~hot].mean())
    width = float(hot.any(axis=0).mean())
    return 0.6 * (1 - min(room_lum / 0.35, 1.0)) + 0.4 * min(width / 0.55, 1.0)


def cinema_score(path: Path) -> float:
    """Şömine çekiminin güzelliği (0-1): kamera sabit, oda seçiliyor (kapkara değil), sıcak ışık, dokulu çevre.
    Kamera oynuyorsa 0: döngünün geçişinde görüntü kayar."""
    import numpy as np
    total = media.duration(path)
    fr = []
    for frac in (0.08, 0.5, 0.9):
        p = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{total * frac:.2f}", "-i", str(path), "-frames:v", "1",
                            "-vf", "scale=160:90:flags=area", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                           capture_output=True)
        if p.returncode != 0 or len(p.stdout) < 160 * 90 * 3:
            return 0.0
        fr.append(np.frombuffer(p.stdout[:160 * 90 * 3], np.uint8).reshape(90, 160, 3).astype(np.float32) / 255)
    hot = np.zeros((90, 160), bool)      # alev ve çevresi: sabitlik ölçüsüne girmez
    for f in fr:
        hot |= (f[..., 0] > 0.55) & (f[..., 0] > f[..., 2] + 0.15)
    for ax in (0, 1):
        hot |= np.roll(hot, 3, ax) | np.roll(hot, -3, ax)
    room = ~hot[1:, 1:]
    if room.mean() < 0.2:
        return 0.0
    edges = []
    for f in fr:
        g = np.sqrt(f.mean(axis=2))      # karanlık köşelerdeki doku da sayılsın
        edges.append((np.abs(np.diff(g, axis=0))[:, 1:] + np.abs(np.diff(g, axis=1))[1:, :])[room])
    if min(e.std() for e in edges) < 1e-3:
        return 0.0                       # ateşin çevresi düz siyah
    steady = min(float(np.corrcoef(edges[0], e)[0, 1]) for e in edges[1:])
    if steady < 0.6:
        return 0.0
    mid = fr[1]
    light = float(np.median(np.sqrt(mid.mean(axis=2))[1:, 1:][room]))       # ateş dışındaki ortamın aydınlığı
    light_s = min(1.0, light / 0.30) if light < 0.65 else 0.4               # gündüz gibi parlak oda da istenmez
    detail = min(1.0, float(edges[1].mean()) / 0.06)
    warm = min(1.0, max(0.0, float((mid[..., 0] - mid[..., 2]).mean()) / 0.12))
    return 0.2 * steady + 0.35 * light_s + 0.25 * detail + 0.2 * warm


def _uhd_file(files: list[dict]) -> dict | None:
    """Gerçek 4K (3840x2160) yatay mp4; yoksa None."""
    ok = [f for f in files if f.get("file_type") == "video/mp4" and (f.get("width") or 0) >= 3840
          and (f.get("height") or 0) >= 2000 and f["width"] / f["height"] >= 1.6]
    return min(ok, key=lambda f: f["width"]) if ok else None


def fetch_uhd_fireplaces(queries: tuple[str, ...], dest: Path, used: set[str], n: int,
                         require_words: tuple[str, ...], exclude_words: tuple[str, ...],
                         max_checks: int = 40, bonus_words: tuple[str, ...] = (),
                         need_uhd: bool = True, prefer_dark: bool = False) -> list[StockItem]:
    """En güzel n gerçek 4K şömine çekimi. Elemeler küçük kopyada yapılır, 4K yalnızca seçilenlerde iner."""
    if not available():
        return []
    dest.mkdir(parents=True, exist_ok=True)
    pools: list[list[dict]] = []
    seen: set[int] = set()
    for q in queries:
        try:
            res = _get("/videos/search", {"query": q, "orientation": "landscape", "per_page": 80, "size": "large"})
        except (requests.RequestException, ValueError) as e:
            log.warning("Pexels 4K araması başarısız (%s): %s", q, e)
            continue
        pool = []
        for v in res.get("videos", []):
            url = str(v.get("url", "")).lower()
            if (v.get("id") in seen or f"v{v.get('id')}" in used or v.get("duration", 0) < 15 or not _calm(v)
                    or not any(w in url for w in require_words) or any(w in url for w in (*exclude_words, "ai-generated", "generated", "artificial"))
                    or (need_uhd and not _uhd_file(v.get("video_files", [])))):
                continue
            seen.add(v["id"])
            pool.append(v)
        pools.append(pool)
    order = [p[i] for i in range(max(map(len, pools), default=0)) for p in pools if i < len(p)]
    scored: list[tuple[float, dict]] = []
    for v in order[:max_checks]:
        small = [f for f in v["video_files"] if f.get("file_type") == "video/mp4" and (f.get("width") or 0) >= 640]
        probe = dest / f"probe_{v['id']}.mp4"
        try:
            _download(min(small, key=lambda f: f["width"])["link"], probe)
            # alevin aydınlattığı kızıl tuğla da "ateş rengi" sayılır: odanın görünmesini cinema_score denetler
            score = cinema_score(probe) if fireplace_framing(probe, fill_max=0.45) else 0.0
            if score and prefer_dark:            # loş, sade oda + geniş alev öne
                score += 0.5 * ember_score(probe)
        except (requests.RequestException, media.MediaError, ValueError) as e:
            log.warning("4K aday incelenemedi (v%s): %s", v["id"], e)
            continue
        finally:
            probe.unlink(missing_ok=True)
        if score >= CINEMA_MIN:
            url = str(v.get("url", "")).lower()
            bonus = 0.35 if any(w in url for w in bonus_words) else 0.0      # ör. şarap, mum, çift: romantik
            scored.append((score + bonus + 0.15 * min(1.0, v["duration"] / 40), v))   # uzun çekim: tekrar daha az belli
    scored.sort(key=lambda x: -x[0])
    log.info("4K şömine: %d aday, %d uygun", len(order), len(scored))
    out: list[StockItem] = []
    for _, v in scored:
        if len(out) >= n:
            break
        pid = f"v{v['id']}"
        try:
            best = (_uhd_file(v["video_files"]) if need_uhd else None) or _best_hd(v["video_files"])
            out.append(StockItem(pid, "video", _download(best["link"], dest / f"{pid}.mp4")))
        except requests.RequestException as e:
            log.warning("4K çekim indirilemedi (%s): %s", pid, e)
    return out


def _shoot_first(vids: list[dict]) -> list[dict]:
    """Klipleri çekim gruplarına ayır (aynı çekimci + yakın yükleme kimliği); büyük gruplar önce."""
    by_user: dict[object, list[dict]] = {}
    for v in vids:
        by_user.setdefault((v.get("user") or {}).get("id", f"anon{v.get('id')}"), []).append(v)
    clusters: list[list[dict]] = []
    for group in by_user.values():
        group = sorted({v["id"]: v for v in group}.values(), key=lambda v: v["id"])
        cur = [group[0]]
        for v in group[1:]:
            if v["id"] - cur[-1]["id"] <= SAME_SHOOT_GAP:
                cur.append(v)
            else:
                clusters.append(cur)
                cur = [v]
        clusters.append(cur)
    clusters.sort(key=len, reverse=True)
    return [v for c in clusters for v in c]


def _look(path: Path) -> tuple[float, float, float]:
    """Klibin ortasındaki karenin ortalama rengi (r, g, b) — benzer görünenleri art arda dizmek için."""
    import numpy as np
    total = media.duration(path)
    proc = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{total / 2:.2f}", "-i", str(path), "-frames:v", "1",
                           "-vf", "scale=64:36", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], capture_output=True)
    if proc.returncode != 0 or len(proc.stdout) < 64 * 36 * 3:
        return (0.0, 0.0, 0.0)
    a = np.frombuffer(proc.stdout[:64 * 36 * 3], np.uint8).reshape(-1, 3).astype(np.float32) / 255
    return tuple(float(x) for x in a.mean(axis=0))


def order_by_look(items: list[StockItem]) -> list[StockItem]:
    """Renk ve parlaklığı birbirine en yakın çekimleri art arda diz: geçişler göze 'devam' gibi gelsin."""
    if len(items) < 3:
        return items
    looks = {it.provider_id: _look(it.path) for it in items}
    rest = list(items)
    out = [rest.pop(0)]
    while rest:
        last = looks[out[-1].provider_id]
        nxt = min(rest, key=lambda it: sum((a - b) ** 2 for a, b in zip(looks[it.provider_id], last)))
        rest.remove(nxt)
        out.append(nxt)
    return out


SAME_SHOOT_GAP = 3000   # aynı çekim gününden yüklenen kliplerin Pexels kimlikleri birbirine yakındır


def _same_people_group(vids: list[dict], rng: random.Random, max_n: int) -> list[dict]:
    """Aynı kişileri gösteren klipler: aynı çekimci + birbirine yakın yükleme kimliği (aynı çekim)."""
    by_user: dict[object, list[dict]] = {}
    for v in vids:
        uid = (v.get("user") or {}).get("id")
        if uid is not None:
            by_user.setdefault(uid, []).append(v)
    clusters: list[list[dict]] = []
    for group in by_user.values():
        group = sorted({v["id"]: v for v in group}.values(), key=lambda v: v["id"])
        cur = [group[0]]
        for v in group[1:]:
            if v["id"] - cur[-1]["id"] <= SAME_SHOOT_GAP:
                cur.append(v)
            else:
                clusters.append(cur)
                cur = [v]
        clusters.append(cur)
    best = max((len(c) for c in clusters), default=0)
    if best >= 2:
        pick = rng.choice([c for c in clusters if len(c) == best])
        return pick[:max_n]
    return vids[:1]   # aynı kişiden ikinci çekim yoksa yalnızca tek insanlı çekim (farklı kişiler görünmesin)


def fetch_people_scene(people_q: tuple[str, ...], place_q: tuple[str, ...], dest: Path, used: set[str],
                       rng: random.Random, n: int = 8) -> tuple[list[StockItem], list[StockItem]]:
    """İnsanlı tek sahne: tüm insanlı çekimler AYNI kişilerden (aynı çekimden), kalanı insansız mekân çekimi.

    Döner: (sıralı tüm klipler, yalnızca insanlı klipler)."""
    if not available():
        return [], []
    dest.mkdir(parents=True, exist_ok=True)
    found: list[dict] = []
    for q in people_q:
        try:
            res = _get("/videos/search", {"query": q, "orientation": "landscape", "per_page": 40, "size": "medium"})
        except (requests.RequestException, ValueError) as e:
            log.warning("Pexels insanlı arama başarısız (%s): %s", q, e)
            continue
        found += [v for v in res.get("videos", []) if v.get("duration", 0) >= 10 and f"v{v['id']}" not in used
                  and _calm(v)]
    people: list[StockItem] = []
    for v in _same_people_group(found, rng, max_n=max(1, n // 2)):
        f = _best_file(v.get("video_files", []))
        if not f:
            continue
        pid = f"v{v['id']}"
        try:
            people.append(StockItem(pid, "video", _download(f["link"], dest / f"{pid}.mp4"), slow_factor(f)))
        except requests.RequestException as e:
            log.warning("İnsanlı klip indirilemedi (%s): %s", pid, e)
    skip = used | {p.provider_id for p in people} | {f"v{v['id']}" for v in found}  # başka kişiler girmesin
    places = fetch_scene_clips(place_q, dest, skip, rng, n=max(0, n - len(people)))
    order: list[StockItem] = []
    pi = iter(people)
    for k, pl in enumerate(places):  # mekân, kişi, mekân, kişi…
        order.append(pl)
        if k % max(1, len(places) // max(1, len(people))) == 0:
            nxt = next(pi, None)
            if nxt:
                order.append(nxt)
    order += list(pi)
    return order, people


_ENC = ["-c:v", "libx264", "-preset", "medium", "-crf", "23", "-g", str(media.FPS * 2), "-pix_fmt", "yuv420p"]


def pingpong_loop(src: Path, out: Path, size: tuple[int, int], chunk: float = 3.0) -> Path:
    """Bumerang döngüsü: ileri + geri; sonu başına doğal akar, hiç 'başa sarma' olmaz, süre iki katına çıkar.

    Tüm klibi tek seferde ters çevirmek çok RAM ister; kısa parçalar ayrı ayrı ters çevrilip birleştirilir."""
    w, h = size
    work = out.parent / f"_pp_{out.stem}"
    work.mkdir(parents=True, exist_ok=True)
    try:
        fwd = work / "fwd.mp4"
        media.run(["ffmpeg", "-y", "-i", str(src), "-vf",
                   f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},fps={media.FPS},"
                   "format=yuv420p,setsar=1", "-an", *_ENC, str(fwd)])
        length = media.duration(fwd)
        parts: list[Path] = []
        start, n = 0.0, 0
        while start < length - 0.05:
            seg = work / f"rev_{n:03d}.mp4"
            media.run(["ffmpeg", "-y", "-ss", f"{start:.3f}", "-t", f"{min(chunk, length - start):.3f}",
                       "-i", str(fwd), "-vf", "reverse", "-an", *_ENC, str(seg)])
            parts.append(seg)
            start += chunk
            n += 1
        playlist = work / "list.txt"
        playlist.write_text("".join(f"file '{p}'\n" for p in [fwd, *reversed(parts)]))
        tmp = out.with_name(out.stem + ".part.mp4")
        media.run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(playlist), "-c", "copy",
                   "-movflags", "+faststart", str(tmp)])
        tmp.replace(out)
        return out
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _segment(item: StockItem, out: Path, size: tuple[int, int], seg_sec: float | None = None) -> Path:
    w, h = size
    SEGMENT = seg_sec or SEGMENT_SEC
    frames = int(SEGMENT * media.FPS)
    if item.kind == "video":
        dur = media.duration(item.path)
        slow = max(1.0, min(item.slow, dur / (SEGMENT + 0.5)))  # kısa klipte süre yetmezse daha az yavaşlat
        src_len = SEGMENT / slow
        start = max(0.0, (dur - src_len) / 2)
        vf = (f"setpts={slow:.4f}*PTS,scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},"
              f"fps={media.FPS},format=yuv420p,setsar=1")
        media.run(["ffmpeg", "-y", "-ss", f"{start:.2f}", "-t", f"{src_len + 0.5:.2f}", "-i", str(item.path),
                   "-vf", vf, "-an", "-frames:v", str(frames), "-c:v", "libx264", "-preset", "veryfast",
                   "-crf", "20", str(out)])
    else:  # fotoğraf: yavaş Ken Burns yakınlaşması
        vf = (f"scale={w * 2}:{h * 2}:force_original_aspect_ratio=increase,crop={w * 2}:{h * 2},"
              f"zoompan=z='1.0+0.04*on/{frames}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d=1:"
              f"s={w}x{h}:fps={media.FPS},format=yuv420p,setsar=1")
        media.run(["ffmpeg", "-y", "-loop", "1", "-framerate", str(media.FPS), "-t", f"{SEGMENT:.2f}",
                   "-i", str(item.path), "-vf", vf, "-frames:v", str(frames), "-c:v", "libx264",
                   "-preset", "veryfast", "-crf", "20", str(out)])
    return out


def slow_down(item: StockItem, out: Path, max_out: float = 40.0) -> Path:
    """Tek sahne klibini ağır çekime al (setpts); en fazla max_out saniyelik çıktı."""
    dur = media.duration(item.path)
    slow = max(1.0, item.slow)
    src_len = min(dur, max_out / slow)
    media.run(["ffmpeg", "-y", "-t", f"{src_len:.2f}", "-i", str(item.path),
               "-vf", f"setpts={slow:.4f}*PTS,fps={media.FPS},format=yuv420p", "-an",
               "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", str(out)])
    return out


def build_collage(items: list[StockItem], out: Path, size: tuple[int, int] = (1920, 1080),
                  seg_sec: float | None = None, xfade: float | None = None, min_items: int = 3) -> Path:
    """Klip ve fotoğrafları yumuşak geçişlerle birleştir; sonu başına bindirilerek atlamasız döner.

    seg_sec/xfade: her çekimin süresi ve geçiş (tek sahnenin çoklu çekimi için daha uzun)."""
    from .fireplace import seamless_video_loop

    seg_len = seg_sec or SEGMENT_SEC
    xf = xfade or XFADE_SEC
    if len(items) < min_items:
        raise media.MediaError(f"En az {min_items} klip/fotoğraf gerekli")
    work = out.parent / f"_segs_{out.stem}"
    work.mkdir(parents=True, exist_ok=True)
    try:
        # fotoğrafları videoların arasına dağıt
        vids = [i for i in items if i.kind == "video"]
        photos = [i for i in items if i.kind == "photo"]
        order: list[StockItem] = []
        step = max(1, len(vids) // (len(photos) + 1)) if photos else 0
        for n, v in enumerate(vids, 1):
            order.append(v)
            if photos and n % step == 0:
                order.append(photos.pop(0))
        order += photos
        segs = [_segment(it, work / f"s{n:02d}.mp4", size, seg_len) for n, it in enumerate(order)]

        cmd = ["ffmpeg", "-y"]
        for s in segs:
            cmd += ["-i", str(s)]
        parts, prev, acc = [], "[0:v]", seg_len
        for n in range(1, len(segs)):
            label = f"[x{n}]"
            parts.append(f"{prev}[{n}:v]xfade=transition=fade:duration={xf}:offset={acc - xf:.3f}"
                         f"{label}")
            prev, acc = label, acc + seg_len - xf
        raw = work / "raw.mp4"
        cmd += ["-filter_complex", ";".join(parts), "-map", prev, "-an", "-c:v", "libx264", "-preset", "veryfast",
                "-crf", "20", "-pix_fmt", "yuv420p", str(raw)]
        media.run(cmd)
        return seamless_video_loop(raw, out, size, max_seconds=acc + 1, xfade=xf)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def credits_line() -> str:
    return "Footage: Pexels (pexels.com)"


def _best_hd(files: list[dict]) -> dict:
    """4K yoksa en iyi 1080p (canlı yayın 1080p yayınlanır)."""
    mp4 = [f for f in files if f.get("file_type") == "video/mp4" and (f.get("width") or 0) >= 1280]
    fhd = [f for f in mp4 if (f.get("width") or 0) <= 2560] or mp4
    return max(fhd, key=lambda f: f.get("width") or 0)
