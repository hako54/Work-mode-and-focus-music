"""Üretim hattı: günlük video + Short, 15 günlük derleme, uzun mix (romantic), onay sonrası yükleme."""
from __future__ import annotations

import logging
import math
import random
import shutil
import time as time_mod
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

from . import fireplace, fx, harmony, media, paintings, metadata, profiles, stock, visuals
from . import series as series_mod
from .config import CONFIG
from .db import Database, iso, parse_iso, tags_of, utcnow
from .music import get_provider
from .styles import STYLE_BY_KEY, Style, active_styles, build_image_prompt, build_music_prompt, pick_style
from .themes import EN_LABEL, NOT_WINTER, SCENES, XMAS_LABEL, XMAS_REQUIRE, XMAS_TEXT, XMAS_VARIANTS, THEME_BY_KEY, Theme, people_queries, pick_theme

log = logging.getLogger(__name__)
MIX_XFADE = 6.0          # uzun mixte parçalar arası crossfade (sn)
RAIN_STYLES = {"rainy_jazz_night", "rainy_romance_piano", "sleep_piano_rain"}   # müzikte yağmur yok; gerçek kayıt eklenir
PAINTING_THEMES = {"christmas"}   # tablo kütüphanesi varsa bu temada önce tablo sahnesi
LONG_KINDS = ("compilation", "mix")  # çok parçalı, compilation_tracks kullanan türler
Progress = Callable[[str], None]


def _noop(_: str) -> None:
    pass


class Pipeline:
    def __init__(self, db: Database):
        self.db = db
        self.tz = ZoneInfo(CONFIG.timezone)

    # ------------------------------------------------------------------ helpers
    def _dir(self, name: str) -> Path:
        d = CONFIG.media_dir / name
        d.mkdir(parents=True, exist_ok=True)
        return d

    def recent_titles(self, n: int = 20) -> list[str]:
        return [r["title"] for r in self.db.query(
            "SELECT title FROM videos WHERE title IS NOT NULL AND kind != 'short' ORDER BY id DESC LIMIT ?", (n,))]

    def style_performance(self) -> dict[str, float]:
        rows = self.db.query(
            "SELECT style_key, AVG(views) v FROM videos WHERE kind IN ('daily', 'mix') AND status = 'published' "
            "GROUP BY style_key")
        return {r["style_key"]: float(r["v"] or 0) for r in rows}

    def disabled_styles(self) -> set[str]:
        raw = self.db.get_setting("disabled_styles")
        return {s for s in raw.split(",") if s}

    def boost_active(self, now: datetime | None = None) -> bool:
        """/yogun dönemi sürüyor mu (boost_until tarihine kadar, o gün dahil)."""
        raw = self.db.get_setting("boost_until")
        if not raw:
            return False
        try:
            until = datetime.strptime(raw, "%Y-%m-%d").date()
        except ValueError:
            return False
        return (now or utcnow()).astimezone(self.tz).date() <= until

    def _times(self, raw: str) -> list[time]:
        out = []
        for part in raw.split(","):
            try:
                hh, mm = (int(x) for x in part.strip().split(":"))
                out.append(time(hh, mm))
            except ValueError:
                continue
        return sorted(out)

    def publish_slots(self, now: datetime | None = None) -> list[time]:
        if self.boost_active(now):
            return self._times(self.db.get_setting("boost_publish_times")) or self._times("08:00,18:00")
        return self._times(self.db.get_setting("publish_time"))

    def next_publish_at(self, now: datetime | None = None) -> datetime | None:
        """Sıradaki boş yayın saati. Tek saat varsa: bugünkü saat geçtiyse (publish_roll=1) yarın, yoksa None.

        Birden fazla saat varsa (yoğun dönem) zaten zamanlanmış bir videonun 1 saat yakınındaki saatler atlanır;
        böylece günde 2 video aynı saate düşmez."""
        now = now or utcnow()
        local = now.astimezone(self.tz)
        slots = self.publish_slots(now)
        taken = [parse_iso(r["publish_at"]) for r in self.db.query(
            "SELECT publish_at FROM videos WHERE kind != 'short' AND status IN ('scheduled', 'uploading') "
            "AND publish_at IS NOT NULL")] if len(slots) > 1 else []
        roll = self.db.get_setting("publish_roll") == "1" or len(slots) > 1
        for day in range(0, 8 if roll else 1):
            for t in slots:
                target = datetime.combine(local.date() + timedelta(days=day), t, tzinfo=self.tz)
                # YouTube zamanlanmış yayın için en az birkaç dakika ileri bir zaman ister.
                if target - now <= timedelta(minutes=15):
                    continue
                if any(abs((target - x).total_seconds()) < 3600 for x in taken if x):
                    continue
                return target
        return None

    # ------------------------------------------------------------------ daily
    def create_daily(self, style_key: str | None = None, progress: Progress = _noop,
                     theme_key: str | None = None, auto: bool = False, visual: str | None = None,
                     series_key: str | None = None) -> int:
        self.ensure_space(self.DAILY_BYTES, "kısa video", progress)
        rng = random.Random()
        romantic = profiles.current().key == "romantic"
        ser = None
        if romantic:  # seri: elle seçilen > stilin serisi > sıradaki seri (romance → jazz → sleep → relax)
            ser = (series_mod.get(series_key) if series_key else
                   series_mod.of_style(style_key) if style_key else self.next_series())
        recent = [r["style_key"] for r in self.db.query(
            "SELECT style_key FROM videos WHERE kind = 'daily' ORDER BY id DESC LIMIT 5")]
        style = STYLE_BY_KEY[style_key] if style_key else pick_style(
            recent, self.style_performance(), rng, self.disabled_styles(), only=ser.styles if ser else None)
        lo, hi = self.db.get_int("daily_min_sec"), self.db.get_int("daily_max_sec")
        duration = rng.randint(lo, hi)

        theme = THEME_BY_KEY.get(theme_key or "") or (self._pick_theme(style, rng, ser) if romantic else None)
        track_id = self.db.add_track(style_key=style.key,
                                     prompt=build_music_prompt(style, rng, theme, purpose=ser.purpose if ser else ""),
                                     theme=theme.key if theme else None, series=ser.key if ser else None)
        video_id = self.db.add_video(kind="daily", track_id=track_id, style_key=style.key, status="building",
                                     source="auto" if auto else "manual", series=ser.key if ser else None)
        try:
            progress(f"🎵 Müzik üretiliyor: {style.label}" + (f" · {theme.emoji} {theme.label}" if theme else "")
                     + f" (~{duration // 60} dk {duration % 60} sn)")
            self._make_track_audio(track_id, duration)
            scene = self._daily_visuals(video_id, style, rng, progress, visual)
            progress("✍️ Başlık ve açıklama yazılıyor")
            self._write_meta(video_id, style, scene)
            progress("🎬 Video render ediliyor")
            self._render_daily(video_id)
            if self.db.get_setting("make_shorts") == "1":
                progress("📱 Short hazırlanıyor")
                self._make_short(video_id)
            self.db.update_video(video_id, status="pending")
        except Exception as e:
            self.db.update_video(video_id, status="failed", error=str(e)[:1000])
            raise
        return video_id

    def unused_tracks(self) -> list:
        """Sesi duran ama hiçbir videoda yayınlanmamış / onay beklemeyen parçalar (ör. yarıda kalan mixten)."""
        taken = {r["track_id"] for r in self.db.query(
            "SELECT track_id FROM videos WHERE track_id IS NOT NULL AND status NOT IN ('rejected', 'failed') "
            "UNION SELECT ct.track_id FROM compilation_tracks ct JOIN videos v ON v.id = ct.video_id "
            "WHERE v.status NOT IN ('rejected', 'failed')")}
        return [t for t in self.db.query("SELECT * FROM tracks WHERE audio_path IS NOT NULL "
                                         "AND duration_sec IS NOT NULL ORDER BY id")
                if t["id"] not in taken and Path(t["audio_path"]).exists()]

    def used_tracks(self) -> list[dict]:
        """Yayınlanmış/zamanlanmış ya da onay bekleyen videolarda kullanılan parçalar; en çok izlenen önce."""
        comp = {r["track_id"]: r["n"] for r in self.db.query(
            "SELECT ct.track_id, COUNT(DISTINCT ct.video_id) n FROM compilation_tracks ct JOIN videos v "
            "ON v.id = ct.video_id WHERE v.kind = 'compilation' AND v.status IN ('scheduled', 'published') "
            "GROUP BY ct.track_id")}
        out = []
        for r in self.db.query(
                "SELECT t.id, t.name, t.style_key, t.theme, t.duration_sec, t.audio_path, v.id vid, v.title, "
                "v.status, v.views, v.likes, v.youtube_id, v.publish_at, v.privacy FROM tracks t "
                "JOIN videos v ON v.track_id = t.id AND v.kind = 'daily' "
                "WHERE v.status IN ('pending', 'uploading', 'scheduled', 'published')"):
            d = dict(r)
            d["compilations"] = comp.get(r["id"], 0)
            out.append(d)
        out.sort(key=lambda d: (d["status"] not in ("scheduled", "published"), -(d["views"] or 0),
                                -(d["likes"] or 0), -d["id"]))
        return out

    def create_auto_daily(self, progress: Progress = _noop) -> int:
        """Otomatik üretim: önce kullanılmamış hazır parçalar (kredisiz), yoksa yeni parça."""
        unused = self.unused_tracks()
        if unused:
            progress(f"♻️ Hazır parça kullanılıyor (#{unused[0]['id']}, kalan {len(unused) - 1}) — kredi harcanmaz")
            return self.create_daily_from_track(unused[0]["id"], progress, auto=True)
        return self.create_daily(progress=progress, auto=True)

    def create_daily_from_track(self, track_id: int, progress: Progress = _noop, auto: bool = False) -> int:
        """Kütüphanedeki hazır bir parçadan video yap (yeni müzik üretmez, kredi harcamaz)."""
        self.ensure_space(self.DAILY_BYTES, "kısa video", progress)
        rng = random.Random()
        t = self.db.track(track_id)
        style = STYLE_BY_KEY.get(t["style_key"], active_styles()[0])
        ser = self.track_series(t)
        if not t["theme"] and profiles.current().key == "romantic":
            self.db.update_track(track_id, theme=self._pick_theme(style, rng, ser).key)
        if not t["series"]:
            self.db.update_track(track_id, series=ser.key)
        video_id = self.db.add_video(kind="daily", track_id=track_id, style_key=style.key, status="building",
                                     source="auto" if auto else "manual", series=ser.key)
        try:
            scene = self._daily_visuals(video_id, style, rng, progress)
            progress("✍️ Başlık ve açıklama yazılıyor")
            self._write_meta(video_id, style, scene)
            progress("🎬 Video render ediliyor")
            self._render_daily(video_id)
            if self.db.get_setting("make_shorts") == "1":
                progress("📱 Short hazırlanıyor")
                self._make_short(video_id)
            self.db.update_video(video_id, status="pending")
        except Exception as e:
            self.db.update_video(video_id, status="failed", error=str(e)[:1000])
            raise
        return video_id

    def discard_track(self, track_id: int) -> None:
        shutil.rmtree(CONFIG.media_dir / f"track_{track_id}", ignore_errors=True)
        self.db.update_track(track_id, audio_path=None, image_path=None)

    def _make_track_audio(self, track_id: int, duration: int) -> None:
        t = self.db.track(track_id)
        d = self._dir(f"track_{track_id}")
        raw = get_provider().compose(t["prompt"], duration, d / "raw.mp3")
        if self.db.get_setting("soft_master") == "1":  # romantic: uzun yumuşak giriş/çıkış, tizler kısık
            final = media.master_audio(raw, d / "track.mp3", fade_in=5.0, fade_out=10.0, soft=True)
        else:
            final = media.master_audio(raw, d / "track.mp3")
        raw.unlink(missing_ok=True)
        self.db.update_track(track_id, audio_path=str(final), duration_sec=media.duration(final))

    def _make_track_image(self, track_id: int, style: Style, rng: random.Random) -> str:
        prompt = build_image_prompt(style, rng=rng)
        d = self._dir(f"track_{track_id}")
        img = visuals.generate_image(prompt, d / "image.png", "16:9", seed=rng.randint(1, 2**31))
        self.db.update_track(track_id, image_path=str(img))
        return prompt.split(".")[0]

    FIRE_SCENE = "a cozy wood fireplace burning at night, warm flickering flames and glowing embers"

    def _pick_theme(self, style: Style, rng: random.Random, ser=None) -> Theme:
        recent = [r["theme"] for r in self.db.query(
            "SELECT theme FROM tracks WHERE theme IS NOT NULL ORDER BY id DESC LIMIT 5")]
        return pick_theme(style.key, recent, rng, allowed=ser.themes if ser else None, weights=self.theme_weights())

    def theme_weights(self) -> dict[str, float]:
        """Hangi tema daha çok izleniyor: ortalaması yüksek temalar 3 kata kadar daha sık seçilir;
        /benzer ile beğenilen temalar ayrıca 2 kat."""
        rows = self.db.query(
            "SELECT t.theme, AVG(v.views) AS avg_views, COUNT(*) AS n FROM videos v JOIN tracks t ON t.id = v.track_id "
            "WHERE v.kind = 'daily' AND v.status = 'published' AND t.theme IS NOT NULL GROUP BY t.theme")
        avgs = {r["theme"]: r["avg_views"] or 0.0 for r in rows if r["n"] >= 1}
        out: dict[str, float] = {}
        if avgs:
            med = sorted(avgs.values())[len(avgs) // 2] or 1.0
            out = {k: max(0.5, min(3.0, v / med)) for k, v in avgs.items()}
        if utcnow().month == 12 and self.db.get_setting("seasonal_themes") != "0":
            out["christmas"] = out.get("christmas", 1.0) * 4.0   # aralık: Noel köyü çok daha sık
        for k in (self.db.get_setting("fav_themes") or "").split(","):
            if k.strip():
                out[k.strip()] = out.get(k.strip(), 1.0) * 2.0
        return out

    # ------------------------------------------------------------------ beğenilen videodan: benzer / devam
    def find_video(self, ref: str):
        """YouTube linki/kimliği, #numara ya da başlıktan bir parça -> ana (kısa olmayan) video satırı."""
        import re
        ref = ref.strip()
        m = re.search(r"(?:youtu\.be/|v=|shorts/|live/)([\w-]{11})", ref) or re.fullmatch(r"([\w-]{11})", ref)
        row = None
        if m:
            row = self.db.one("SELECT * FROM videos WHERE youtube_id = ?", (m.group(1),))
        if row is None and re.fullmatch(r"#?\d+", ref):
            row = self.db.one("SELECT * FROM videos WHERE id = ?", (int(ref.lstrip("#")),))
        if row is None and not m:
            row = self.db.one("SELECT * FROM videos WHERE kind = 'daily' AND title LIKE ? "
                              "ORDER BY (youtube_id IS NOT NULL) DESC, id DESC LIMIT 1", (f"%{ref}%",))
        if row is not None and row["parent_id"]:
            row = self.db.video(row["parent_id"])
        if row is None or not row["track_id"]:
            raise ValueError("Video bulunamadı. YouTube linkini, #numarayı ya da başlıktan birkaç kelime yazın "
                             "(ör. /devam raindrops).")
        return row

    def _like(self, video) -> None:
        t = self.db.track(video["track_id"])
        favs = [x for x in (self.db.get_setting("fav_themes") or "").split(",") if x]
        if t["theme"] and t["theme"] not in favs:
            self.db.set_setting("fav_themes", ",".join([*favs, t["theme"]][-4:]))

    def create_similar(self, ref: str, progress: Progress = _noop) -> int:
        """Beğenilen videonun serisi, stili ve temasıyla yeni parça + video (aynı tür insanlı sahne)."""
        v = self.find_video(ref)
        t = self.db.track(v["track_id"])
        self._like(v)
        visual_file = CONFIG.media_dir / f"video_{v['id']}" / "visual.txt"
        visual = visual_file.read_text().strip() if visual_file.exists() else "people"
        visual = visual if visual in ("people", "own", "scene") else "people"
        progress(f"🎯 Beğendiğiniz videonun benzeri: {t['theme'] or '-'} teması, {STYLE_BY_KEY[t['style_key']].label}")
        return self.create_daily(t["style_key"], progress, theme_key=t["theme"], visual=visual,
                                 series_key=t["series"] or v["series"])

    CONT_MIN_MIN, CONT_MAX_MIN = 60, 120

    def create_continuation(self, ref: str, progress: Progress = _noop) -> int:
        """'Devamı': beğenilen parça + aynı seri/temadan benzerleri, 1-2 saat; aynı tür insanlı sahneler döner.

        Yeni müzik üretmez (kredisiz). Başlık: '<orijinal ad> • Part II …', açıklamalar birbirine link verir."""
        import re
        src = self.find_video(ref)
        st = self.db.track(src["track_id"])
        ser = series_mod.get(st["series"] or src["series"]) if (st["series"] or src["series"]) else \
            series_mod.of_style(st["style_key"])
        theme = THEME_BY_KEY.get(st["theme"] or "") or THEME_BY_KEY["rain"]
        self._like(src)
        rng = random.Random()
        x = float(self.db.get_setting("mix_crossfade_sec") or 6)
        rows = [r for r in self.db.query("SELECT * FROM tracks WHERE audio_path IS NOT NULL AND id != ?", (st["id"],))
                if Path(r["audio_path"]).exists()
                and (r["series"] or series_mod.of_style(r["style_key"]).key) == ser.key]
        views = {r["track_id"]: r["views"] or 0 for r in self.db.query(
            "SELECT track_id, MAX(views) AS views FROM videos WHERE track_id IS NOT NULL GROUP BY track_id")}
        rows.sort(key=lambda r: (r["theme"] != theme.key, -views.get(r["id"], 0)))
        base = [st, *rows[:9]]
        if len(base) < 2:
            raise ValueError(f"{ser.label} serisinde devam videosu için yeterli parça yok.")
        # disk: bu video ~1,1 MB/sn yer tutar (döngü bit hızı 2 Mbps ile sınırlı) + ses
        self.housekeeping()
        rate = 2.3e6 / 8 + self.AUDIO_BYTES_PER_SEC
        fit = (self.free_bytes() - 2 * self.SAFETY_BYTES) / rate * 0.9
        lo, hi = self.CONT_MIN_MIN * 60, self.CONT_MAX_MIN * 60
        hi = int(min(hi, fit))
        if hi < 30 * 60:
            self.ensure_space(int(30 * 60 * rate + self.SAFETY_BYTES), "devam videosu", progress)
        target = rng.randint(min(lo, hi), hi)
        chosen, total = self._sequence(base, target, x, rng, key="duration_sec")
        video_id = self.db.add_video(kind="compilation", style_key=st["style_key"], status="building",
                                     series=ser.key, ref_video_id=src["id"], source="manual")
        d = self._dir(f"video_{video_id}")
        try:
            progress(f"🎚 {len(base)} parça ({len(chosen)} bölüm) birleştiriliyor: ~{media.fmt_long(total)}")
            rain_vol = int(self.db.get_setting("rain_volume") or 0)
            bed, vol = None, 0.0
            if theme.key in fireplace.RAIN_THEMES and rain_vol > 0:
                bed, vol = fireplace.rain_bed(), rain_vol / 100
            elif theme.key == "fireplace" and self._fire_volume() > 0:
                bed, vol = fireplace.ambience_bed(), self._fire_volume() / 100
            paths = [Path(r["audio_path"]) for r in chosen]
            starts = media.crossfade_concat(paths, d / "mix.mp3", xfade=self._fades(paths, x), bed=bed, bed_volume=vol)
            with self.db.tx() as c:
                for pos, (r, s0) in enumerate(zip(chosen, starts)):
                    c.execute("INSERT INTO compilation_tracks(video_id, track_id, position, start_sec) "
                              "VALUES (?, ?, ?, ?)", (video_id, r["id"], pos, s0))
            progress(f"🎬 {theme.emoji} Aynı tür sahneler hazırlanıyor (aynı kişiler)")
            loop = self._continuation_visuals(video_id, theme, ser, rng)
            progress("✍️ Başlık ve açıklama yazılıyor")
            tracklist, total = self._compilation_tracklist(video_id)
            head = re.match(r"[A-Za-z0-9 ,'’&!?.\-]+", (src["title"] or "").split(" | ")[0])
            head = (head.group(0).strip() if head else "") or (st["name"] or "Rainy Night")
            focus = self.long_focus(ser.key)
            meta = metadata.generate(
                "compilation", STYLE_BY_KEY[st["style_key"]], total, SCENES.get(theme.key, SCENES["rain"]).text,
                self.recent_titles(), series_key=ser.key, focus=focus,
                extra=f"This is the extended continuation (Part II) of the channel's popular video \"{head}\", "
                      "with more of the same mood and visuals.")
            ambience = SCENES[theme.key].ambience if theme.key in SCENES else f"{ser.label} Ambience"
            title = f"{head} • Part II {theme.emoji} {media.fmt_long(total)} {ser.genre}" + \
                (" for Deep Focus" if focus else "") + f" | {ambience}"
            if len(title) > 100:
                title = f"{head} • Part II {theme.emoji} {media.fmt_long(total)} | {ambience}"
            links = (f"▶️ The original video: https://youtu.be/{src['youtube_id']}" if src["youtube_id"] else "")
            tags_line = ((metadata.FOCUS_HASHTAGS + " ") if focus else "") + ser.hashtags
            desc = metadata.full_description(meta.description, tracklist, extra_links=links, hashtags=tags_line)
            self.db.update_video(video_id, title=metadata.shorten(title, 100), description=desc, tags=meta.tags,
                                 thumbnail_text=meta.thumbnail_text)
            progress("🎬 Uzun video render ediliyor")
            out = media.mux(loop, d / "mix.mp3", d / "video.mp4")
            preview = media.make_preview(d / "mix.mp3", d / "preview.mp3", max_seconds=600)
            thumb = self._thumb_candidates(video_id, d / "image.png", meta.thumbnail_text or "PART II",
                                           media.fmt_long(total).upper(), ())
            self.db.update_video(video_id, video_path=str(out), preview_path=str(preview), thumb_path=str(thumb),
                                 status="pending")
        except Exception as e:
            self.db.update_video(video_id, status="failed", error=str(e)[:1000])
            self.housekeeping()
            raise
        return video_id

    XMAS_STYLES = ("candlelight_jazz_piano", "cozy_jazz_cafe", "fireside_love_ballad", "romantic_solo_piano")
    XMAS_MIX_THEMES = ("christmas", "winter", "fireplace", "candlelight", "cafe", "night_sky")
    XMAS_SEG_SEC = (600, 900)   # tablolar 10-15 dk'da bir yumuşak geçişle değişir

    def create_christmas(self, progress: Progress = _noop, new_tracks: int = 0, variant: str | None = None) -> int:
        """Noel uzun videosu: tablo sahneleri (kar + pırıltı, kamera sabit) + Noel/kış havasında parçalar.

        new_tracks: önce bu kadar yeni Noel parçası üretilir (kredi harcar); kalanı kütüphaneden (kredisiz)."""
        real = self.db.get_setting("xmas_visual") != "painting" and stock.available()
        imgs = paintings.paintings()
        if not imgs and not real:
            raise ValueError("Önce tablo ekleyin: /tablo <resim linki> ya da bota 'tablo' açıklamalı fotoğraf gönderin.")
        rng = random.Random()
        theme = THEME_BY_KEY["christmas"]
        for i in range(max(0, new_tracks)):
            style = STYLE_BY_KEY[self.XMAS_STYLES[i % len(self.XMAS_STYLES)]]
            ser = series_mod.of_style(style.key)
            dur = rng.randint(self.db.get_int("daily_min_sec"), self.db.get_int("daily_max_sec"))
            progress(f"🎵 {i + 1}/{new_tracks}. Noel parçası üretiliyor ({style.label}, ~{dur // 60} dk)")
            tid = self.db.add_track(style_key=style.key, theme="christmas", series=ser.key, exclusive=1,
                                    prompt=build_music_prompt(style, rng, theme=theme, purpose=ser.purpose),
                                    name=self.unique_track_name(rng))
            self._make_track_audio(tid, dur)
        x = float(self.db.get_setting("mix_crossfade_sec") or 6)
        views = {r["track_id"]: r["views"] or 0 for r in self.db.query(
            "SELECT track_id, MAX(views) AS views FROM videos WHERE track_id IS NOT NULL GROUP BY track_id")}
        rows = [r for r in self.db.query("SELECT * FROM tracks WHERE audio_path IS NOT NULL")
                if Path(r["audio_path"]).exists() and (r["theme"] or "") in self.XMAS_MIX_THEMES
                and (r["series"] or series_mod.of_style(r["style_key"]).key) in ("romance", "jazz")]
        rows.sort(key=lambda r: (r["theme"] != "christmas", -views.get(r["id"], 0), -r["id"]))
        base = rows[:14]
        if len(base) < 2:
            raise ValueError("Noel/kış havasında yeterli parça yok; /noel 3 ile önce 3 Noel parçası üretin.")
        self.housekeeping()
        loops = [] if real else [paintings.loop_for(p, (1920, 1080)) for p in imgs]
        rate = (2.3e6 / 8 if real else max(lp.stat().st_size / max(1.0, media.duration(lp)) for lp in loops) * 1.1) \
            + self.AUDIO_BYTES_PER_SEC
        fit = (self.free_bytes() - 2 * self.SAFETY_BYTES) / rate * 0.9
        hi = int(min(self.CONT_MAX_MIN * 60, fit))
        if hi < 30 * 60:
            self.ensure_space(int(30 * 60 * rate + self.SAFETY_BYTES), "Noel videosu", progress)
        target = rng.randint(min(self.CONT_MIN_MIN * 60, hi), hi)
        chosen, total = self._sequence(base, target, x, rng, key="duration_sec")
        lead = series_mod.of_style(base[0]["style_key"]) if not base[0]["series"] else series_mod.get(base[0]["series"])
        video_id = self.db.add_video(kind="compilation", style_key=base[0]["style_key"], status="building",
                                     series=lead.key, source="manual")
        d = self._dir(f"video_{video_id}")
        try:
            progress(f"🎚 {len(base)} parça birleştiriliyor: ~{media.fmt_long(total)}")
            paths = [Path(r["audio_path"]) for r in chosen]
            starts = media.crossfade_concat(paths, d / "mix.mp3", xfade=self._fades(paths, x))
            with self.db.tx() as c:
                for pos, (r, s0) in enumerate(zip(chosen, starts)):
                    c.execute("INSERT INTO compilation_tracks(video_id, track_id, position, start_sec) "
                              "VALUES (?, ?, ?, ?)", (video_id, r["id"], pos, s0))
            loop = None
            scene_text = SCENES["christmas"].text
            var0 = self.xmas_variant(variant) if real else None
            if var0 == "room" and paintings.rooms():   # kar yağan pencereli oda: tablo + animasyon
                real, imgs, loops = False, paintings.rooms(), [paintings.loop_for(p, (1920, 1080))
                                                               for p in paintings.rooms()]
                scene_text = XMAS_TEXT["room"]
                variant = "room"
            if real:
                var = var0 or self.xmas_variant(variant)
                progress(f"🎄 Gerçek çekimler indiriliyor: {XMAS_LABEL[var]} (aynı çekimden, 12 çekim)")
                loop = self._real_loop(d, XMAS_VARIANTS[var], rng, n=12, theme_key="christmas", variant=var)
                scene_text = XMAS_TEXT[var]
            if loop is not None:
                out = media.mux(loop, d / "mix.mp3", d / "video.mp4")
            else:
                if not loops:
                    if not imgs:
                        raise ValueError("Pexels'ten uygun Noel sokağı çekimi bulunamadı ve tablo yok.")
                    loops = [paintings.loop_for(p, (1920, 1080)) for p in imgs]
                progress(f"🎄 {len(imgs)} tablo sahnesi sırayla (10-15 dk'da bir) hazırlanıyor")
                work = d / "rotation"
                try:
                    order = [fireplace.Background("video", lp) for lp in rng.sample(loops, len(loops))]
                    playlist = fireplace.rotation_playlist(order, media.duration(d / "mix.mp3"), self.XMAS_SEG_SEC,
                                                           rng, work)
                    out = media.mux_concat(playlist, d / "mix.mp3", d / "video.mp4")
                finally:
                    shutil.rmtree(work, ignore_errors=True)
                fireplace.cover(imgs[0], (1920, 1080)).save(d / "image.png")   # kapak: tablonun kendisi
            progress("✍️ Başlık ve açıklama yazılıyor")
            tracklist, total = self._compilation_tracklist(video_id)
            focus = self.long_focus(lead.key)
            meta = metadata.generate("compilation", STYLE_BY_KEY[base[0]["style_key"]], total,
                                     scene_text,
                                     self.recent_titles(), series_key=lead.key, focus=focus,
                                     theme_key="christmas", theme_label="Christmas Village",
                                     extra="Cozy Christmas music video: a snowy Christmas scene, snow gently falling "
                                           "and lights twinkling. Write the title as an inviting little scene, like a "
                                           "short story moment (e.g. a walk through a snowy town, a seat in a glowing "
                                           "Christmas cafe, a quiet street by an old bookshop), then the music words "
                                           "('Soft Winter Jazz', 'Cozy Piano') and the ambience. Mention Christmas or "
                                           "winter. Original wording only.")
            title = meta.title
            if "christmas" not in title.lower():
                hook = "Cozy Christmas"
                title = metadata.shorten(f"{hook} {theme.emoji} {media.fmt_long(total)} {lead.genre} | "
                                         f"Snowy Christmas Village Ambience", 100)
            tags = list(dict.fromkeys([*meta.tags, "christmas music", "christmas jazz", "cozy christmas",
                                       "christmas ambience", "snowy village"]))
            hashtags = "#ChristmasMusic #CozyChristmas #ChristmasJazz " + ((metadata.FOCUS_HASHTAGS + " ") if focus
                                                                         else "") + lead.hashtags
            desc = metadata.full_description(meta.description, tracklist, hashtags=hashtags)
            self.db.update_video(video_id, title=title, description=desc, tags=tags,
                                 thumbnail_text=meta.thumbnail_text or "COZY CHRISTMAS")
            preview = media.make_preview(d / "mix.mp3", d / "preview.mp3", max_seconds=600)
            thumb = self._thumb_candidates(video_id, d / "image.png", meta.thumbnail_text or "COZY CHRISTMAS",
                                           media.fmt_long(total).upper(), ())
            self.db.update_video(video_id, video_path=str(out), preview_path=str(preview), thumb_path=str(thumb),
                                 status="pending")
        except Exception as e:
            self.db.update_video(video_id, status="failed", error=str(e)[:1000])
            self.housekeeping()
            raise
        return video_id

    def _real_loop(self, d: Path, queries: tuple[str, ...], rng: random.Random, n: int = 12,
                   theme_key: str = "", variant: str = "street") -> Path | None:
        """Pexels'ten n farklı gerçek çekim (25'er sn ağır çekim, yumuşak geçiş), ~5 dk'lık döngü; 2 Mbps sınırı."""
        used = {r["provider_id"] for r in self.db.query("SELECT provider_id FROM stock_used")}
        items = stock.fetch_scene_clips(queries, d / "stock", used, rng, n=n, **self._festive(theme_key, variant))
        raw, loop = d / "real_raw.mp4", d / "collage.mp4"
        try:
            if len(items) < 2:
                return None
            items = stock.order_by_look(items)   # renk/ışığı birbirine yakın çekimler art arda
            stock.build_collage(items, raw, (1920, 1080), seg_sec=self.SCENE_SHOT_SEC, xfade=self.SCENE_SHOT_XFADE,
                                min_items=2)
            media.run(["ffmpeg", "-y", "-i", str(raw), "-an", "-c:v", "libx264", "-preset", "medium", "-crf", "23",
                       *fireplace.LOOP_MAXRATE, "-g", str(media.FPS * 2), "-pix_fmt", "yuv420p", str(loop)])
            fireplace.still_frame(fireplace.Background("video", loop), d / "image.png")
            with self.db.tx() as c:
                for it in items:
                    c.execute("INSERT OR IGNORE INTO stock_used(provider_id, theme, used_at) VALUES (?, ?, ?)",
                              (it.provider_id, theme_key, iso(utcnow())))
            return loop
        finally:
            raw.unlink(missing_ok=True)
            shutil.rmtree(d / "stock", ignore_errors=True)

    @staticmethod
    def _festive(theme_key: str, variant: str = "street") -> dict:
        """Noel: kışlık, ışıklı, süslü çekimler; aynı çekimden olanlar önce (devamlılık), yaz çekimleri elenir."""
        if theme_key != "christmas":
            return {}
        return {"require_words": XMAS_REQUIRE[variant], "exclude_words": NOT_WINTER, "same_shoot": True,
                "accept": lambda p: stock.festive_score(p) >= stock.FESTIVE_MIN}

    def xmas_variant(self, wanted: str | None = None) -> str:
        """Noel görüntü seçeneği: street (süslü evler, karlı sokaklar) | room (şömineli süslü oda, dışarıda kar).

        xmas_visual: real/street, room ya da both (sırayla)."""
        if wanted in XMAS_VARIANTS:
            return wanted
        mode = self.db.get_setting("xmas_visual") or "real"
        if mode in XMAS_VARIANTS:
            return mode
        if mode == "both":
            v = "room" if self.db.get_setting("last_xmas_variant") == "street" else "street"
            self.db.set_setting("last_xmas_variant", v)
            return v
        return "street"

    def christmas_samples(self, dest: Path, variant: str = "street", n: int = 4) -> Path | None:
        """Telegram için örnek: o seçenekten n çekim, gerçek videodaki gibi art arda ve geçişli (~30 sn, 720p)."""
        dest.mkdir(parents=True, exist_ok=True)
        items = stock.fetch_scene_clips(XMAS_VARIANTS[variant], dest / "dl", set(), random.Random(), n=n,
                                        **self._festive("christmas", variant))
        out = dest / f"xmas_{variant}.mp4"
        raw = dest / f"xmas_{variant}_raw.mp4"
        try:
            if not items:
                return None
            items = stock.order_by_look(items)
            if len(items) >= 2:
                stock.build_collage(items, raw, (1280, 720), seg_sec=9.0, xfade=2.0, min_items=2)
            else:
                stock.slow_down(items[0], raw, max_out=20)
            media.run(["ffmpeg", "-y", "-i", str(raw), "-vf", "scale=-2:720", "-an", "-c:v", "libx264", "-preset",
                       "veryfast", "-crf", "26", "-movflags", "+faststart", str(out)])
            return out
        finally:
            raw.unlink(missing_ok=True)
            shutil.rmtree(dest / "dl", ignore_errors=True)

    FIRE_QUERIES = ("stone fireplace burning", "brick fireplace fire", "fireplace in living room",
                    "cozy fireplace room", "fireplace mantel fire", "rustic fireplace burning wood")
    FIRE_QUERIES_4K = ("cinematic fireplace", "fireplace at night", "cabin fireplace", "christmas fireplace",
                       "fireplace logs burning", "luxury fireplace interior", "fireplace",
                       "burning fireplace", "fire in fireplace", "hearth fire", "wood fireplace", "fireplace flames",
                       "living room fireplace evening", "winter fireplace", "old stone fireplace", "modern fireplace")
    FIRE_REQUIRE = ("fireplace", "hearth", "chimney", "mantel")   # şöminenin kendisi olmalı, yalnız ateş değil
    FIRE_EXCLUDE = ("candle", "wildfire", "forest-fire", "house-fire", "bonfire", "campfire", "beach", "match",
                    "lighter", "torch", "grill", "barbecue", "bbq", "fire-truck", "firefighter", "explosion",
                    "stove-top", "close-up", "closeup", "macro", "detail", "flames-only", "animation", "cgi",
                    "screen", "tv", "digital", "3d", "render")
    # canlı yayın için romantik gece şöminesi: şarap, mum, çift, sıcak loş oda
    ROMANTIC_FIRE_QUERIES = ("romantic fireplace", "wine by the fireplace", "fireplace wine glasses",
                             "couple by the fireplace", "romantic evening fireplace", "fireplace candles night",
                             "champagne fireplace", "valentine fireplace", "romantic dinner fireplace",
                             "fireplace night cozy room", "red wine fireplace", "love fireplace")
    # karanlık, sade, geniş ateşli şömine (yalnız ateş + çıtırtı yayınları için)
    EMBER_FIRE_QUERIES = ("modern fireplace", "linear fireplace", "fireplace dark room", "fireplace at night",
                          "long fireplace", "contemporary fireplace", "fireplace dark", "wide fireplace",
                          "fireplace in the dark", "luxury fireplace interior", "fireplace night")
    ROMANTIC_WORDS = ("romantic", "wine", "couple", "candle", "champagne", "valentine", "love", "date", "rose")
    FIRE_SEG_SEC = (1800, 2700)   # ateş çekimleri 30-45 dk'da bir yumuşak geçişle değişir

    def fire_clips(self, dest: Path, n: int = 3, rng: random.Random | None = None,
                   skip: set[str] | None = None, romantic: bool = False, ember: bool = False) -> list[dict]:
        """Şöminenin kendisi görünen, ateşi gerçekten yanan doğal çekimler -> dikişsiz döngüler.

        Kendi çıtırtı sesi olanlar öne (ses görüntüyle birebir uyumlu). Döner: [{loop, own_audio, pid}]."""
        rng = rng or random.Random()
        used = {r["provider_id"] for r in self.db.query("SELECT provider_id FROM stock_used")} | (skip or set())
        dl = CONFIG.work_dir / f"dl_{dest.parent.name}_{dest.name}"   # 4K indirmeler kalıcı diski doldurmasın
        items = []
        if ember:      # karanlık oda + geniş alev; yayın 1080p olduğu için 4K şart değil
            items = stock.fetch_uhd_fireplaces(self.EMBER_FIRE_QUERIES, dl, used, n, self.FIRE_REQUIRE,
                                               self.FIRE_EXCLUDE, need_uhd=False, prefer_dark=True, max_checks=50)
        if romantic and not items:   # önce romantik gece sahneleri (mum serbest; 1080p da olur: canlı yayın 1080p)
            items = stock.fetch_uhd_fireplaces(self.ROMANTIC_FIRE_QUERIES, dl, used, n, self.FIRE_REQUIRE,
                                               tuple(w for w in self.FIRE_EXCLUDE if w != "candle"),
                                               bonus_words=self.ROMANTIC_WORDS, need_uhd=False)
        if not items:
            items = stock.fetch_uhd_fireplaces(self.FIRE_QUERIES + self.FIRE_QUERIES_4K, dl, used, n,
                                               self.FIRE_REQUIRE, self.FIRE_EXCLUDE)
        if not items:   # 4K bulunamadı: eski yöntem (1080p); başlıkta 4K yazmaz
            items = stock.fetch_scene_clips(self.FIRE_QUERIES, dl, used, rng, n=n,
                                            require_words=self.FIRE_REQUIRE, exclude_words=self.FIRE_EXCLUDE,
                                            accept=stock.fireplace_framing, max_downloads=n * 5)
        out = []
        try:
            for it in items:
                try:
                    uhd = fireplace.is_uhd(it.path)
                    loop, own = (fireplace.fire_av_loop(it.path, fireplace.UHD, max_seconds=60) if uhd
                                 else fireplace.fire_av_loop(it.path))
                    it.path.unlink(missing_ok=True)
                    if self._scene_published(loop):     # kaydı olmasa da daha önce kullanılmış sahne tekrar gelmesin
                        with self.db.tx() as c:
                            c.execute("INSERT OR IGNORE INTO stock_used(provider_id, theme, used_at) VALUES (?, ?, ?)",
                                      (it.provider_id, "fireplace_hd", iso(utcnow())))
                        loop.unlink(missing_ok=True)
                        continue
                    out.append({"loop": loop, "own_audio": own, "pid": it.provider_id})
                except media.MediaError as e:
                    log.warning("Ateş döngüsü yapılamadı (%s): %s", it.provider_id, e)
        finally:
            shutil.rmtree(dl, ignore_errors=True)
        out.sort(key=lambda c: not c["own_audio"])
        return out

    def _scene_published(self, loop: Path) -> bool:
        """Bu döngünün karesi son uzun videoların karelerinden biriyle aynı mı (aynı çekim aynı kareyi verir)."""
        import numpy as np
        from PIL import Image

        def small(p: Path):
            return np.asarray(Image.open(p).convert("L").resize((160, 90)), np.float32).ravel()
        images = [CONFIG.media_dir / f"video_{r['id']}" / "image.png" for r in self.db.query(
            "SELECT id FROM videos WHERE kind = 'compilation' AND status IN ('pending', 'scheduled', 'published') "
            "ORDER BY id DESC LIMIT 30")]
        images = [p for p in images if p.exists()]
        if not images:
            return False
        frame = fireplace.still_frame(fireplace.Background("video", loop), loop.with_name(loop.stem + ".tmp.png"))
        try:
            a = small(frame)
            for p in images:
                b = small(p)
                if a.std() > 1 and b.std() > 1 and float(np.corrcoef(a, b)[0, 1]) > 0.97:
                    return True
            return False
        finally:
            frame.unlink(missing_ok=True)

    def chosen_fireplace(self) -> dict | None:
        """/somine ornek'te seçilen şömine (varsa)."""
        raw = self.db.get_setting("fire_hd_choice")
        if raw and Path(raw).exists():
            return {"loop": Path(raw), "own_audio": bool(int(self.db.get_setting("fire_hd_choice_audio") or 0)),
                    "pid": "chosen", "source": self.db.get_setting("fire_hd_choice_pid")}
        return None

    def choose_fireplace(self, k: int) -> Path:
        src = fireplace.cache_dir() / "fire_pick" / f"cand_{k}.mp4"
        if not src.exists():
            raise ValueError("Bu örnek artık yok; /somine ornek ile yeniden isteyin")
        dst = fireplace.cache_dir() / "fire_chosen.mp4"
        shutil.move(src, dst)
        own = (fireplace.cache_dir() / "fire_pick" / f"cand_{k}.own").exists()
        self.db.set_setting("fire_hd_choice", str(dst))
        self.db.set_setting("fire_hd_choice_audio", "1" if own else "0")
        info = fireplace.cache_dir() / "fire_pick" / f"cand_{k}.pid"
        self.db.set_setting("fire_hd_choice_pid", info.read_text() if info.exists() else "")
        return dst

    # (başlık, kapak yazısı, açıklamanın ilk cümlesi): her videoda sıradaki; son kullanılan tekrar gelmez
    # loş, sinematik şömine (gölgeler koyu, ateş parlak, kenarlar hafif karanlık)
    EMBER_GRADE = ("curves=all='0/0 0.18/0.08 0.5/0.42 0.8/0.82 1/1',eq=saturation=1.08:gamma_r=1.03:gamma_b=0.95,"
                   "vignette=PI/5")
    EMBER_TEXTS = (
        ("Dark Cozy Fireplace 🔥 {length} of Gentle Crackling Fire Sounds for Deep Sleep & Stress Relief",
         "DEEP SLEEP FIRE", "A dark, quiet room and one long, warm fire. No music, just the soft crackle of burning "
                            "wood."),
        ("Warm Fireplace Glow 🌙 {length} | Soft Crackling Fire for Sleep, Calm & Quiet Nights",
         "WARM GLOW", "Lights off, a slow fire glowing in the dark and nothing else to follow."),
        ("Calm Fireplace in the Dark 🔥 {length} | Real Fire Sounds for Relaxing, Reading & Sleep",
         "CALM FIRE", "A real fire burning slowly in a dim room, for long evenings and deep, restful sleep."),
    )
    FIRE_TEXTS = (
        ("Real Crackling Fireplace{q} 🔥 {length} | No Music, Just Fire Sounds", "REAL FIRE",
         "No music and no talking, just logs burning down slowly in a real hearth."),
        ("Fireplace Sounds for Sleep{q} 🌙 {length} | Real Fire, No Music, No Talking", "SLEEP BY THE FIRE",
         "Turn the lights off, lower the volume and let the last fire of the day put you to sleep."),
        ("Crackling Fire for Deep Focus{q} 📖 {length} | Real Fireplace, No Music", "FIRE FOR FOCUS",
         "A steady fire in the corner of your screen while you read, write or study."),
        ("Cozy Winter Fireplace{q} ❄️ {length} | Real Fire Sounds, No Music", "WINTER FIRE",
         "For a cold evening when you would like a fireplace in the room."),
        ("Quiet Evening by the Fireplace{q} 🪵 {length} | Burning Logs, No Music", "QUIET EVENING",
         "One fireplace, one long evening, nothing to follow and nowhere to be."),
        ("Fireplace for Your TV{q} 📺 {length} | Real Fire & Crackling Logs, No Music", "FIRE FOR YOUR TV",
         "Put it on the big screen and the living room gets a hearth."),
        ("Warm Hearth for Reading{q} ☕ {length} | Real Fireplace Sounds, No Music", "READ BY THE FIRE",
         "A chair, a book, something hot to drink and a real wood fire."),
        ("Late Night Fireplace{q} 🌌 {length} | Soft Crackling Fire, No Music", "LATE NIGHT FIRE",
         "Made for the hours when the house is already quiet."),
    )

    def _fire_text(self, length: str, q4: str) -> tuple[str, str, str]:
        recent = self.recent_titles(60)
        def last_use(t) -> int:     # kaç video önce kullanıldı (hiç kullanılmadıysa çok büyük)
            head = t[0].split("{q}")[0]
            return next((i for i, r in enumerate(recent) if r.startswith(head)), 10 ** 6)
        best = max(self.FIRE_TEXTS, key=last_use)
        return (metadata.shorten(best[0].format(q=q4, length=length), 100), best[1], best[2] + "\n\n")

    # ---- 4K videolar geçici diskte; yeniden başlatmada silinirse döngü + sesten tekrar kurulur
    WORK_BUDGET = int(40e9)

    @staticmethod
    def _work_file(video_id: int) -> Path:
        return CONFIG.work_dir / f"video_{video_id}.mp4"

    def work_free_bytes(self) -> int:
        CONFIG.work_dir.mkdir(parents=True, exist_ok=True)
        used = sum(f.stat().st_size for f in CONFIG.work_dir.rglob("*") if f.is_file())
        return int(min(shutil.disk_usage(CONFIG.work_dir).free - 1e9, self.WORK_BUDGET - used))

    def ensure_rendered(self, row, progress: Progress = _noop) -> None:
        """Onaylanan 4K videonun dosyası geçici diskten silinmişse yeniden kur."""
        path = Path(row["video_path"]) if row["video_path"] else None
        if path is None or path.exists() or path != self._work_file(row["id"]):
            return
        d = CONFIG.media_dir / f"video_{row['id']}"
        loop, mix = d / "loop_src.mp4", d / "mix.mp3"
        if not (loop.exists() and mix.exists()):
            raise ValueError(f"Video #{row['id']} dosyası kaybolmuş; reddedip yeniden üretin: /somine")
        progress("🎬 4K video yeniden kuruluyor (bot yeniden başlamıştı)")
        media.mux_big(loop, mix, path)

    def create_fireplace_long(self, progress: Progress = _noop, with_music: bool = False,
                              minutes: int | None = None, ember: bool = False) -> int:
        """2-3 saatlik yakın plan şömine videosu: gerçek ateş çekimleri (iyileştirilmiş) + gerçek çıtırtı sesi;
        with_music: altına yumuşak müzik (Noel/kış/şömine havasında kütüphane parçaları)."""
        rng = random.Random()
        lo = (minutes or self.db.get_int("fire_long_min_min")) * 60
        hi = (minutes or self.db.get_int("fire_long_max_min")) * 60
        self.housekeeping()
        rate = 2.4e6 / 8 * 1.1 + self.AUDIO_BYTES_PER_SEC
        fit = int((self.free_bytes() - 2 * self.SAFETY_BYTES) / rate * 0.9)
        if fit < 45 * 60:
            self.ensure_space(int(45 * 60 * rate + self.SAFETY_BYTES), "şömine videosu", progress)
        target = min(rng.randint(min(lo, hi), hi), fit)
        video_id = self.db.add_video(kind="compilation", style_key="fireside_love_ballad", status="building",
                                     series="romance", source="manual", ai_free=0 if with_music else 1)
        d = self._dir(f"video_{video_id}")
        try:
            scene = self.chosen_fireplace()
            if scene is None:
                progress("🔥 Gerçek şömine çekimi seçiliyor" + (" (loş oda, geniş ateş)" if ember else
                         " (şöminenin kendisi görünen, ateşi yanan, doğal renkli)"))
                found = self.fire_clips(d, n=3, rng=rng, ember=ember)
                if not found:   # Pexels'te uygun çekim yoksa kendi şömine videoların
                    own_bg = [b for b in fireplace.backgrounds() if b.kind == "video"]
                    found = [dict(zip(("loop", "own_audio"), fireplace.fire_av_loop(b.path)), pid=b.name)
                             for b in own_bg[:1]]
                if not found:
                    raise ValueError("Uygun şömine çekimi bulunamadı (Pexels anahtarı ya da kendi şömine videon gerekli).")
                scene = found[0]
            own_audio = scene["own_audio"]
            loop = d / "loop_src.mp4"     # video yeniden kurulabilsin diye onaya kadar saklanır
            if scene["pid"] == "chosen":  # üretim yarıda kalırsa seçim kaybolmasın
                shutil.copyfile(scene["loop"], loop)
            else:
                shutil.move(scene["loop"], loop)
            if ember:                     # 6 saate kadar: 1080p, sinematik koyu ayar, düşük bit hızı (karanlık sahne)
                graded = d / "loop_ember.mp4"
                media.run(["ffmpeg", "-y", "-i", str(loop), "-vf", "scale=-2:1080," + self.EMBER_GRADE,
                           "-c:v", "libx264", "-preset", "slow", "-crf", "22", "-maxrate", "1800k", "-bufsize",
                           "3600k", "-g", str(media.FPS * 2), "-pix_fmt", "yuv420p", "-c:a", "copy", str(graded)])
                graded.replace(loop)
            uhd = fireplace.is_uhd(loop)
            if uhd or ember:              # geçici diske sığan süre
                rate_big = loop.stat().st_size / media.duration(loop) + self.AUDIO_BYTES_PER_SEC
                target = min(rng.randint(min(lo, hi), hi), int(self.work_free_bytes() / rate_big * 0.9))
                if target < min(lo, 45 * 60):
                    raise ValueError("Geçici diskte 4K video için yer yok; bekleyen videoları onaylayın ya da reddedin.")
            # ses: çekimin kendi çıtırtısı (görüntüyle senkron) ya da gerçek ateş kaydı
            if own_audio:
                fire = fireplace.loop_audio_exact(loop, d / "fire_bed.wav")
            else:
                fire = d / "fire_bed.m4a"
                shutil.copyfile(fireplace.ambience_bed(), fire)
            mix = d / "mix.mp3"
            tracklist = ""
            if with_music:
                x = float(self.db.get_setting("mix_crossfade_sec") or 6)
                rows = [r for r in self.db.query("SELECT * FROM tracks WHERE audio_path IS NOT NULL")
                        if Path(r["audio_path"]).exists() and (r["theme"] or "") in
                        ("fireplace", "winter", "christmas", "candlelight", "autumn", "cafe")]
                rows.sort(key=lambda r: -r["id"])
                if len(rows) < 2:
                    raise ValueError("Şömine havasında yeterli parça yok; müziksiz deneyin: /somine")
                chosen, _ = self._sequence(rows[:20], target, x, rng, key="duration_sec")
                progress(f"🎚 {len(set(r['id'] for r in chosen))} parça + ateş çıtırtısı birleştiriliyor")
                starts = media.crossfade_concat([Path(r["audio_path"]) for r in chosen], mix,
                                                xfade=x, bed=fire, bed_volume=0.45)
                with self.db.tx() as c:
                    for pos, (r, s0) in enumerate(zip(chosen, starts)):
                        c.execute("INSERT INTO compilation_tracks(video_id, track_id, position, start_sec) "
                                  "VALUES (?, ?, ?, ?)", (video_id, r["id"], pos, s0))
                tracklist, _ = self._compilation_tracklist(video_id)
            else:
                progress(f"🔥 {media.fmt_long(target)} ateş çıtırtısı hazırlanıyor"
                         + (" (çekimin kendi sesi, görüntüyle senkron)" if own_audio else ""))
                fade = 8
                media.run(["ffmpeg", "-y", "-stream_loop", "-1", "-i", str(fire), "-t", f"{target:.0f}",
                           "-af", f"afade=t=in:d={fade},afade=t=out:st={target - fade:.0f}:d={fade},"
                                  "loudnorm=I=-18:TP=-1.5:LRA=7", "-ac", "2", "-ar", "44100", "-b:a", "160k",
                           str(mix)])
            total = media.duration(mix)
            progress("🎬 Tek sahne, baştan sona aynı şömine (sabit kamera) birleştiriliyor")
            out = (media.mux_big(loop, mix, self._work_file(video_id)) if uhd or ember
                   else media.mux(loop, mix, d / "video.mp4"))   # ses ve görüntü aynı periyotla döner: senkron kalır
            loops = [loop]
            fireplace.still_frame(fireplace.Background("video", loops[0]), d / "image.png")
            length = media.fmt_long(total)
            q4 = " 4K" if uhd else ""
            headline, subline, intro = "COZY FIREPLACE", length.upper() + (" · 4K" if uhd else ""), ""
            kind = "real" if own_audio else fireplace.bed_kind()
            if ember and not with_music:
                recent = self.recent_titles(30)
                best = min(self.EMBER_TEXTS, key=lambda t: sum(r.startswith(t[0].split("{length}")[0][:18])
                                                               for r in recent))
                title, headline, intro = (metadata.shorten(best[0].format(length=length), 100), best[1],
                                          best[2] + "\n\n")
                subline = f"{length.upper()} · NO MUSIC"
            elif not with_music and kind == "real":
                title, headline, intro = self._fire_text(length, q4)
                subline = f"{length.upper()}{' · 4K' if uhd else ''} · NO MUSIC"
            elif with_music:
                title = metadata.shorten(f"Cozy Fireplace & Soft Piano{q4} 🔥 {length} | Crackling Fire with Relaxing "
                                         "Music for Sleep, Study & Focus", 100)
            else:
                title = metadata.shorten(f"Cozy Fireplace{q4} 🔥 {length} of Crackling Fire Sounds | Relaxing Fireplace "
                                         "Ambience for Sleep, Study & Focus", 100)
            body = (intro + f"{length} of a warm, crackling wood fire in a real fireplace — real{q4} footage"
                    + (" and real fire sounds" if kind == "real" else " with crackling fire sounds") + (", with soft relaxing music" if with_music else ", no music") + ".\n\n"
                    "✨ Perfect for:\n• Deep sleep & insomnia relief\n• Studying, reading & deep work\n"
                    "• Cozy winter evenings\n• Relaxing after a long day\n• Meditation & stress relief\n"
                    "• A warm background for your home\n\nDim the lights, get cozy and let the fire crackle. 🔥\n\n"
                    + stock.credits_line())
            desc = metadata.full_description(body, tracklist, ai_music=with_music,
                                             hashtags="#Fireplace #CracklingFire #FireplaceSounds #CozyFireplace "
                                                      "#RelaxingSounds #SleepSounds #FireplaceAmbience")
            tags = ["fireplace", "crackling fire", "fireplace sounds", "cozy fireplace", "fireplace ambience",
                    "fire sounds for sleep", "relaxing fireplace", "burning logs", "fireplace 3 hours", "asmr fire"]
            self.db.update_video(video_id, title=title, description=desc, tags=tags,
                                 thumbnail_text=headline,
                                 ai_free=0 if with_music or kind == "ai" else 1)
            preview = media.make_preview(mix, d / "preview.mp3", max_seconds=600)
            thumb = self._thumb_candidates(video_id, d / "image.png", headline, subline, ())
            self.db.update_video(video_id, video_path=str(out), preview_path=str(preview), thumb_path=str(thumb),
                                 status="pending")
            # yalnızca videoda kullanılan sahne "kullanıldı" sayılır; gösterilip seçilmeyenler havuzda kalır
            if source := scene.get("source") or (scene["pid"] if scene["pid"] != "chosen" else ""):
                with self.db.tx() as c:
                    c.execute("INSERT OR IGNORE INTO stock_used(provider_id, theme, used_at) VALUES (?, ?, ?)",
                              (source, "fireplace_hd", iso(utcnow())))
            if scene["pid"] == "chosen":
                Path(scene["loop"]).unlink(missing_ok=True)
                self.db.set_setting("fire_hd_choice", "")   # aynı şömine ikinci videoda kullanılmaz
        except Exception as e:
            self.db.update_video(video_id, status="failed", error=str(e)[:1000])
            self.housekeeping()
            raise
        return video_id

    LIVE_MUSIC_THEMES = ("fireplace", "winter", "christmas", "candlelight", "autumn", "cafe", "rainy_bar")

    def live_music_mix(self, fire_src: Path, out: Path, hours: float = 3.0, progress: Progress = _noop) -> Path:
        """Canlı yayın sesi: kütüphanedeki parçalar (kredisiz) crossfade ile + altta gerçek şömine çıtırtısı.

        Ses dosyası yayında sonsuz döner; ~3 saatte bir başa sarar. Önce şömine/kış/caz havasındaki parçalar,
        yetmezse diğer parçalar."""
        rows = [r for r in self.db.query("SELECT * FROM tracks WHERE audio_path IS NOT NULL ORDER BY id DESC")
                if Path(r["audio_path"]).exists()]
        # canlı yayın: uyku/ambient değil, melodisi ve düzenlemesi zengin parçalar (önce caz, sonra romantik piyano)
        plain = ("deep_sleep", "sleep_piano", "dreamy_ambient", "ambient", "focus")
        rows = [r for r in rows if (r["series"] if "series" in r.keys() else "") != "sleep"
                and not any(w in (r["style_key"] or "") for w in plain)] or rows

        def rank(r) -> tuple:
            series = r["series"] if "series" in r.keys() else ""
            return (series != "jazz", (r["theme"] or "") not in self.LIVE_MUSIC_THEMES, -r["id"])
        base = sorted(rows, key=rank)
        if len(base) < 3:
            raise ValueError("Kütüphanede yeterli parça yok (en az 3 gerekli).")
        rng = random.Random()
        x = float(self.db.get_setting("mix_crossfade_sec") or 6)
        chosen, _ = self._sequence(base[:60], hours * 3600, x, rng, key="duration_sec")
        progress(f"🎚 {len(set(r['id'] for r in chosen))} parça + şömine çıtırtısı birleştiriliyor")
        bed = out.with_name("live_fire_bed.wav")
        media.run(["ffmpeg", "-y", "-i", str(fire_src), "-vn", "-ac", "2", "-ar", "44100", str(bed)])
        raw = out.with_name("live_music_raw.m4a")   # 3 saatlik wav ~2 GB olurdu
        try:
            media.crossfade_concat([Path(r["audio_path"]) for r in chosen], raw, xfade=x, bed=bed, bed_volume=0.45)
            # döngü dikişi yumuşak olsun: baş ve sonda kısa fade, ses seviyesi dengeli
            total = media.duration(raw)
            media.run(["ffmpeg", "-y", "-i", str(raw), "-af",
                       f"afade=t=in:d=3,afade=t=out:st={max(total - 4, 0):.2f}:d=4,loudnorm=I=-18:TP=-1.5:LRA=7",
                       "-ac", "2", "-ar", "44100", "-c:a", "aac", "-b:a", "160k", str(out)])
        finally:
            raw.unlink(missing_ok=True)
            bed.unlink(missing_ok=True)
        self.db.set_setting("live_tracks", ",".join(str(r["id"]) for r in chosen))
        return out

    def make_rooms(self, n: int = 4, progress: Progress = _noop) -> list[Path]:
        """Yapay zeka ile n özgün 'kar yağan pencereli şömineli oda' görseli (Stability anahtarı gerekir)."""
        if not CONFIG.stability_api_key:
            raise ValueError("Railway'e STABILITY_API_KEY eklenmeli (platform.stability.ai, görsel başına birkaç sent).")
        out = []
        start = len(paintings.rooms())
        for i in range(n):
            progress(f"🏡 Oda görseli {i + 1}/{n} çiziliyor")
            img = paintings.make_room(start + i, seed=random.randint(1, 2**31))
            if img:
                out.append(img)
        return out

    def fire_samples(self, dest: Path, n: int = 4) -> list[dict]:
        """Telegram için örnekler (20 sn): her biri seçilebilir aday olarak saklanır (fire_pick/cand_k.mp4)."""
        dest.mkdir(parents=True, exist_ok=True)
        pick = fireplace.cache_dir() / "fire_pick"
        shutil.rmtree(pick, ignore_errors=True)
        pick.mkdir(parents=True)
        shown = {s for s in self.db.get_setting("fire_hd_shown").split(",") if s}
        found = self.fire_clips(dest, n=n, skip=shown)     # önce daha önce gösterilmeyenler
        if shown and (not found or not fireplace.is_uhd(found[0]["loop"])):   # hepsi gösterildi: baştan
            shown = set()
            found = self.fire_clips(dest, n=n)
        self.db.set_setting("fire_hd_shown", ",".join(sorted(shown | {c["pid"] for c in found})))
        bed = None
        out = []
        for k, c in enumerate(found, 1):
            cand = pick / f"cand_{k}.mp4"
            shutil.move(c["loop"], cand)
            c = {**c, "loop": cand}
            (pick / f"cand_{k}.pid").write_text(c["pid"])
            if c["own_audio"]:
                (pick / f"cand_{k}.own").touch()
            f = dest / f"fire_sample_{k}.mp4"
            if c["own_audio"]:
                media.run(["ffmpeg", "-y", "-stream_loop", "-1", "-i", str(c["loop"]), "-t", "20", "-vf", "scale=-2:720",
                           "-c:v", "libx264", "-preset", "veryfast", "-crf", "24", "-c:a", "aac", "-b:a", "128k",
                           "-movflags", "+faststart", str(f)])
            else:
                bed = bed or fireplace.ambience_bed()
                media.run(["ffmpeg", "-y", "-stream_loop", "-1", "-i", str(c["loop"]), "-stream_loop", "-1", "-i",
                           str(bed), "-t", "20", "-map", "0:v", "-map", "1:a", "-vf", "scale=-2:720", "-c:v", "libx264",
                           "-preset", "veryfast", "-crf", "24", "-c:a", "aac", "-b:a", "128k", "-movflags",
                           "+faststart", str(f)])
            out.append({"file": f, "own_audio": c["own_audio"], "k": k, "uhd": fireplace.is_uhd(c["loop"])})
        return out

    def _continuation_visuals(self, video_id: int, theme: Theme, ser, rng: random.Random) -> Path:
        """12 farklı çekim (insanlı olanlar hep aynı kişiler), 25'er sn: ~5 dk'lık döngü; bit hızı 2 Mbps."""
        d = self._dir(f"video_{video_id}")
        used = {r["provider_id"] for r in self.db.query("SELECT provider_id FROM stock_used")}
        items, people_items = (stock.fetch_people_scene(people_queries(theme.key, ser.key),
                                                        SCENES.get(theme.key, SCENES["rain"]).queries,
                                                        d / "stock", used, rng, n=12)
                               if stock.available() else ([], []))
        raw = d / "collage_raw.mp4"
        loop = d / "collage.mp4"
        try:
            if len(items) >= 2:
                stock.build_collage(items, raw, (1920, 1080), seg_sec=self.SCENE_SHOT_SEC,
                                    xfade=self.SCENE_SHOT_XFADE, min_items=2)
                media.run(["ffmpeg", "-y", "-i", str(raw), "-an", "-c:v", "libx264", "-preset", "medium",
                           "-crf", "23", *fireplace.LOOP_MAXRATE, "-g", str(media.FPS * 2), "-pix_fmt", "yuv420p",
                           str(loop)])
                fireplace.still_frame(fireplace.Background("video", loop), d / "image.png")
                for n, it in enumerate(people_items[:3], 1):
                    fireplace.still_frame(fireplace.Background("video", it.path), d / f"people_frame_{n}.png")
                with self.db.tx() as c:
                    for it in items:
                        c.execute("INSERT OR IGNORE INTO stock_used(provider_id, theme, used_at) VALUES (?, ?, ?)",
                                  (it.provider_id, theme.key, iso(utcnow())))
                return loop
        finally:
            raw.unlink(missing_ok=True)
            shutil.rmtree(d / "stock", ignore_errors=True)
        # sahne bulunamazsa: şömine arka planı
        self._compilation_visuals(video_id, STYLE_BY_KEY[self.db.video(video_id)["style_key"]], rng, render=False)
        bg = self._background(video_id)
        return fireplace.loop_for(bg, (1920, 1080)) if bg else media.make_loop(d / "image.png", d / "loop.mp4")

    def next_series(self):
        """Otomatik sıradaki seri: son otomatik parçanın serisinden sonraki (ilk kez: romance)."""
        last = self.db.one("SELECT COALESCE(t.series, '') s, t.style_key FROM videos v JOIN tracks t "
                           "ON t.id = v.track_id WHERE v.kind = 'daily' AND COALESCE(v.source, 'auto') = 'auto' "
                           "AND v.status NOT IN ('rejected', 'failed') ORDER BY v.id DESC LIMIT 1")
        if not last:
            return series_mod.SERIES[0]
        return series_mod.next_after(last["s"] or series_mod.of_style(last["style_key"]).key)

    def track_series(self, track) -> "series_mod.Series":
        return series_mod.get(track["series"]) if track["series"] else series_mod.of_style(track["style_key"])

    def _theme_of(self, video_id: int) -> Theme | None:
        v = self.db.video(video_id)
        if not v["track_id"]:
            return None
        return THEME_BY_KEY.get(self.db.track(v["track_id"])["theme"] or "")

    def _collage(self, video_id: int, kind: str = "h") -> Path | None:
        p = CONFIG.media_dir / f"video_{video_id}" / ("collage.mp4" if kind == "h" else "collage_v.mp4")
        return p if p.exists() else None

    def _daily_visuals(self, video_id: int, style: Style, rng: random.Random, progress: Progress = _noop,
                       visual: str | None = None) -> str:
        """Kısa video görüntüsü.

        scene (varsayılan) sırası: kendi 4-5⭐ videon (şömine/sonbahar/kış/mum temalarında) → yapay zeka ile
        özgün sahne (Stability anahtarı varsa her ai_scene_every'de bir) → insanlı stok sahne → şömine/görsel.
        Hepsine sinematik işleme (sıcak ton, yavaş kayma, parçacık) uygulanır. daily_visual = both: sırayla
        bir tek sahne, bir kolaj. visual: own | ai | people | scene | collage | fireplace (/uret ile)."""
        mode = visual or self.db.get_setting("daily_visual") or ("fireplace" if self.fireplace_on() else "image")
        if mode == "both":
            mode = "collage" if self.db.get_setting("last_daily_visual") == "scene" else "scene"
        d = self._dir(f"video_{video_id}")
        for f in ("collage.mp4", "collage_v.mp4", "background.txt", "visual.txt", "scene_loop.txt"):
            (d / f).unlink(missing_ok=True)
        for f in d.glob("people_frame_*.png"):
            f.unlink()
        theme = self._theme_of(video_id)

        def attempt(label: str, build) -> bool:
            progress(label)
            try:
                if build():
                    return True
            except Exception as e:  # noqa: BLE001
                log.warning("%s hazırlanamadı, sıradakine geçiliyor: %s", label, str(e)[-600:])
            for f in ("collage.mp4", "collage_v.mp4", "visual.txt", "background.txt"):  # yarım kalan dosyalar
                (d / f).unlink(missing_ok=True)
            return False

        if theme and mode in ("scene", "own", "ai", "people", "painting"):
            plan = self._scene_plan(theme, mode)
            for kind in plan:
                if kind == "painting":
                    ok = attempt(f"🎨 {theme.emoji} Tablo sahnesi hazırlanıyor (kar + pırıltı)",
                                 lambda: self._build_painting(video_id, rng))
                elif kind == "room":
                    ok = attempt(f"🏡 {theme.emoji} Şömineli oda sahnesi hazırlanıyor (pencerede kar, ateş)",
                                 lambda: self._build_painting(video_id, rng, rooms_only=True))
                elif kind == "own":
                    ok = attempt(f"🎥 {theme.emoji} Kendi videon sinematik işleniyor",
                                 lambda: self._build_own(video_id, theme, rng))
                elif kind == "ai":
                    ok = attempt(f"🎨 {theme.emoji} Yapay zeka ile özgün sahne çiziliyor: {SCENES[theme.key].text[:50]}…",
                                 lambda: self._build_ai(video_id, theme, rng))
                else:
                    ok = stock.available() and attempt(
                        f"🎬 {theme.emoji} Tek sahne hazırlanıyor: {SCENES[theme.key].text[:60]}…",
                        lambda: self._build_scene(video_id, theme, rng, people=(kind == "people")))
                if ok:
                    self.db.set_setting("last_daily_visual", "scene")
                    self.db.set_setting("last_scene_source", kind)
                    if kind != "own":
                        self.db.set_setting("scene_counter", str(int(self.db.get_setting("scene_counter") or 0) + 1))
                    return SCENES[theme.key].text
            # "both" modunda kolaja, diğerlerinde şömine döngüsüne geç
            mode = "collage" if (visual or self.db.get_setting("daily_visual")) == "both" else "fireplace"
        if mode == "collage" and theme and stock.available():
            if attempt(f"🎞 {theme.emoji} {theme.label} temalı klipler hazırlanıyor",
                       lambda: self._build_collage(video_id, theme, rng)):
                self.db.set_setting("last_daily_visual", "collage")
                return theme.scene
        if mode in ("collage", "scene", "fireplace", "own", "ai", "people", "painting") and self.fireplace_on():
            progress("🔥 Şömine arka planı seçiliyor")
            self._daily_fireplace(video_id, rng)
            return theme.scene if theme else self.FIRE_SCENE
        progress("🖼 Görsel hazırlanıyor")
        scene = self._make_track_image(self.db.video(video_id)["track_id"], style, rng)
        return theme.scene if theme else scene

    def _build_painting(self, video_id: int, rng: random.Random, rooms_only: bool = False) -> bool:
        """Tablo gibi sahne: kamera sabit, kar yağar, ışıklar pırıldar (kendi tablo kütüphanen)."""
        if rooms_only:
            pool = [p for p in paintings.rooms() if p.name != self.db.get_setting("last_painting")] or paintings.rooms()
            img = rng.choice(pool) if pool else None
        else:
            img = paintings.pick(rng, avoid=self.db.get_setting("last_painting"))
        if img is None:
            return False
        d = self._dir(f"video_{video_id}")
        shutil.copyfile(paintings.loop_for(img, (1920, 1080)), d / "collage.mp4")
        if self.db.get_setting("make_shorts") == "1":
            shutil.copyfile(paintings.loop_for(img, (1080, 1920)), d / "collage_v.mp4")
        self._set_still(video_id, img, "photo")
        (d / "visual.txt").write_text("painting")
        self.db.set_setting("last_painting", img.name)
        return True

    def _own_min_rating(self, theme: Theme | None) -> int:
        """Şömine temasında puanı düşürülmemiş (3+) tüm kendi videoların; diğer temalarda own_video_min_rating."""
        try:
            min_rating = int(self.db.get_setting("own_video_min_rating") or 4)
        except ValueError:
            min_rating = 4
        return min(3, min_rating) if theme and theme.key == "fireplace" else min_rating

    def _own_videos(self, theme: Theme | None = None) -> list[fireplace.Background]:
        """Öncelikli kullanılacak kendi videoların (yalnızca video, fotoğraf değil)."""
        min_rating = self._own_min_rating(theme)
        ratings = self.bg_ratings()
        return [b for b in fireplace.backgrounds() if b.kind == "video" and ratings.get(b.name, 3) >= min_rating]

    def _scene_plan(self, theme: Theme, mode: str) -> list[str]:
        """Denenecek görüntü kaynakları (sırayla)."""
        people = "people" if self.db.get_setting("scene_people") != "0" else "stock"
        if mode == "own":
            return ["own", people]
        if mode == "ai":
            return ["ai", people]
        if mode == "people":
            return ["people", "stock"]
        if mode == "painting":
            return ["painting", people]
        plan: list[str] = []
        if theme.key == "christmas" and self.db.get_setting("xmas_visual") != "painting":
            if paintings.rooms() and self.xmas_variant() == "room":
                return ["room", "stock"]          # yapay zeka oda sahnesi (kar pencerede, ateş titrer)
            return ["stock", *(["painting"] if paintings.paintings() else [])]
        if theme.key in PAINTING_THEMES and paintings.paintings():
            plan.append("painting")
        own_themes = {x.strip() for x in (self.db.get_setting("own_video_themes") or "").split(",") if x.strip()}
        if (theme.key in own_themes or theme.key == "fireplace") and self._own_videos(theme):
            plan.append("own")
        every = self.db.get_int("ai_scene_every") if self.db.get_setting("ai_scene_every") else 0
        if CONFIG.stability_api_key and every > 0 and (int(self.db.get_setting("scene_counter") or 0) + 1) % every == 0:
            plan.append("ai")
        plan.append(people)
        if people == "people":
            plan.append("stock")
        return plan

    def _cinematic_on(self) -> bool:
        return self.db.get_setting("cinematic") != "0"

    def _finish_cinematic(self, video_id: int, theme: Theme) -> None:
        """Hazır döngülere (collage.mp4 / collage_v.mp4) sinematik işleme uygula."""
        if not self._cinematic_on():
            return
        d = self._dir(f"video_{video_id}")
        for name, size in (("collage.mp4", (1920, 1080)), ("collage_v.mp4", (1080, 1920))):
            src = d / name
            if src.exists():
                tmp = d / f"fx_{name}"
                fx.cinematic(src, tmp, size, theme_key=theme.key, seed=video_id)
                tmp.replace(src)

    def _set_still(self, video_id: int, src: Path, kind: str) -> None:
        v = self.db.video(video_id)
        still = self._dir(f"track_{v['track_id']}") / "image.png"
        if kind == "photo":
            fireplace.cover(src, (1920, 1080)).save(still)
        else:
            fireplace.still_frame(fireplace.Background("video", src), still)
        self.db.update_track(v["track_id"], image_path=str(still))

    def _build_own(self, video_id: int, theme: Theme, rng: random.Random) -> bool:
        """Kendi yüksek puanlı videon: ağırlıklı seçim, sinematik işleme; çıtırtı sesi de eklenir."""
        pool = self._own_videos(theme)
        if not pool:
            return False
        last = self.db.get_setting("last_own_video")
        pool = [b for b in pool if b.name != last] or pool          # art arda aynı video olmasın
        ratings = self.bg_ratings()
        bg = rng.choices(pool, weights=[fireplace.RATING_WEIGHT.get(ratings.get(b.name, 3), 1.0) for b in pool])[0]
        d = self._dir(f"video_{video_id}")
        shorts = self.db.get_setting("make_shorts") == "1"
        self._sync_bg_slow()
        sizes = [((1920, 1080), d / "collage.mp4")] + ([((1080, 1920), d / "collage_v.mp4")] if shorts else [])
        for size, out in sizes:
            loop = fireplace.loop_for(bg, size)
            if self._cinematic_on():
                fx.cinematic(loop, out, size, theme_key=theme.key, seed=video_id)
            else:
                shutil.copyfile(loop, out)
        (d / "background.txt").write_text(bg.name)  # çıtırtı sesi için
        (d / "visual.txt").write_text("own")
        self._set_still(video_id, d / "collage.mp4", "video")
        self.db.set_setting("last_own_video", bg.name)
        return True

    def _build_ai(self, video_id: int, theme: Theme, rng: random.Random) -> bool:
        """Yapay zeka ile özgün sahne (Stability; yalnızca /uret … ai ya da ai_scene_every ile). Kamera hareketi yok."""
        if not CONFIG.stability_api_key:
            return False
        d = self._dir(f"video_{video_id}")
        v = self.db.video(video_id)
        t = self.db.track(v["track_id"])
        people = self.db.get_setting("scene_people") != "0" and (t["series"] or "") != "sleep"
        prompt = fx.ai_scene_prompt(SCENES[theme.key].text, people=people)
        img = visuals.generate_image(prompt, d / "ai_scene.png", "16:9", seed=rng.randint(1, 2**31), fallback=False)
        if not img:
            return False
        fx.cinematic(img, d / "collage.mp4", (1920, 1080), theme_key=theme.key, seed=video_id)
        if self.db.get_setting("make_shorts") == "1":
            vimg = visuals.vertical_from(img, d / "ai_vertical.png")
            fx.cinematic(vimg, d / "collage_v.mp4", (1080, 1920), theme_key=theme.key, seed=video_id)
        self._set_still(video_id, img, "photo")
        (d / "visual.txt").write_text("ai")
        return True

    SCENE_SHOT_SEC = 25.0   # çoklu çekimli sahnede her çekimin süresi (ağır çekimle)
    SCENE_SHOT_XFADE = 4.0  # çekimler arası yumuşak geçiş
    SCENE_MIN_SHOTS = 4
    SCENE_MAX_SHOTS = 12

    def _scene_shots(self, video_id: int) -> int:
        """Parça boyunca hiçbir çekim tekrar etmesin diye gereken farklı klip sayısı (4-12)."""
        t = self.db.track(self.db.video(video_id)["track_id"])
        dur = float(t["duration_sec"] or 300)
        need = math.ceil(dur / (self.SCENE_SHOT_SEC - self.SCENE_SHOT_XFADE))
        return max(self.SCENE_MIN_SHOTS, min(self.SCENE_MAX_SHOTS, need))

    def _build_scene(self, video_id: int, theme: Theme, rng: random.Random, people: bool = False) -> bool:
        """Tek, sinematik bir sahne (ör. şömineli oda) — atlamasız döngü; yoksa tek fotoğraf + yavaş yakınlaşma.

        people: önce çift/kadın içeren klipler aranır (geriye akınca garip duracağından bumerang kullanılmaz)."""
        d = self._dir(f"video_{video_id}")
        used = {r["provider_id"] for r in self.db.query("SELECT provider_id FROM stock_used")}
        mode = self.db.get_setting("scene_loop") or "auto"
        if mode == "auto":  # hep çoklu çekim: aynı 1-2 görüntü dönüp durmasın (bumerang yalnızca istenirse)
            mode = "sequence"
        elif mode == "pingpong" and people:
            mode = "sequence"
        queries = SCENES[theme.key].queries
        people_items: list[stock.StockItem] = []
        for f in d.glob("people_frame_*.png"):
            f.unlink()
        if people and mode == "sequence":  # insanlı çekimler hep aynı kişilerden; kalanı insansız mekân
            t = self.db.track(self.db.video(video_id)["track_id"])
            items, people_items = stock.fetch_people_scene(people_queries(theme.key, t["series"]), queries,
                                                           d / "stock", used, rng, n=self._scene_shots(video_id))
        elif mode == "sequence":
            var = self.xmas_variant() if theme.key == "christmas" else "street"
            if theme.key == "christmas":
                queries = XMAS_VARIANTS[var]
            items = stock.fetch_scene_clips(queries, d / "stock", used, rng, n=self._scene_shots(video_id),
                                            **self._festive(theme.key, var))
            if theme.key == "christmas":
                items = stock.order_by_look(items)
        else:
            items = []
        if len(items) < 2:  # tek çekimle devam (bulunan tek klip ya da fotoğraf)
            if mode == "sequence":
                mode = "loop"
            item = items[0] if items else stock.fetch_scene(queries, d / "stock", used, rng)
            items = [item] if item else []
        try:
            if not items or items[0].kind != "video":  # tek sahne her zaman gerçek video (fotoğraf değil)
                return False
            item = items[0]
            shorts = self.db.get_setting("make_shorts") == "1"
            sizes = [((1920, 1080), d / "collage.mp4")] + ([((1080, 1920), d / "collage_v.mp4")] if shorts else [])
            if item.kind == "video" and mode == "sequence":
                # aynı mekândan 2-3 çekim, her biri ~25 sn ağır çekim, 4 sn geçiş: döngü 1,5-2 dk sürer
                for size, out in sizes:
                    stock.build_collage(items, out, size, seg_sec=self.SCENE_SHOT_SEC, xfade=self.SCENE_SHOT_XFADE,
                                        min_items=2)
            else:
                src = stock.slow_down(item, d / "slow.mp4", max_out=45)  # sakin: ağır çekim
                for size, out in sizes:
                    if mode == "pingpong":  # ileri + geri: başa sarma hissi yok, süre 2 katı
                        stock.pingpong_loop(src, out, size)
                    else:
                        fireplace.seamless_video_loop(src, out, size, max_seconds=45, xfade=3.0)
                src.unlink(missing_ok=True)
            self._finish_cinematic(video_id, theme)
            self._set_still(video_id, d / "collage.mp4", "video")
            for n, it in enumerate(people_items[:3], 1):  # kapak: videodaki aynı kişilerden kareler
                fireplace.still_frame(fireplace.Background("video", it.path), d / f"people_frame_{n}.png")
            (d / "visual.txt").write_text("people" if people else "scene")
            (d / "scene_loop.txt").write_text(mode)
            with self.db.tx() as c:
                for it in items:
                    c.execute("INSERT OR IGNORE INTO stock_used(provider_id, theme, used_at) VALUES (?, ?, ?)",
                              (it.provider_id, theme.key, iso(utcnow())))
            return True
        finally:
            shutil.rmtree(d / "stock", ignore_errors=True)

    def _build_collage(self, video_id: int, theme: Theme, rng: random.Random) -> bool:
        d = self._dir(f"video_{video_id}")
        used = {r["provider_id"] for r in self.db.query("SELECT provider_id FROM stock_used")}
        items = stock.fetch(theme, d / "stock", used, rng)
        try:
            if len(items) < 3:
                log.warning("Kolaj için yeterli içerik yok (%s): %s", theme.key, len(items))
                return False
            stock.build_collage(items, d / "collage.mp4", (1920, 1080))
            if self.db.get_setting("make_shorts") == "1":
                stock.build_collage(items, d / "collage_v.mp4", (1080, 1920))
            photo = next((i.path for i in items if i.kind == "photo"), None)
            v = self.db.video(video_id)
            still = self._dir(f"track_{v['track_id']}") / "image.png"
            if photo:
                fireplace.cover(photo, (1920, 1080)).save(still)
            else:
                fireplace.still_frame(fireplace.Background("video", d / "collage.mp4"), still)
            self.db.update_track(v["track_id"], image_path=str(still))
            with self.db.tx() as c:
                for i in items:
                    c.execute("INSERT OR IGNORE INTO stock_used(provider_id, theme, used_at) VALUES (?, ?, ?)",
                              (i.provider_id, theme.key, iso(utcnow())))
            return True
        finally:
            shutil.rmtree(d / "stock", ignore_errors=True)

    def _daily_fireplace(self, video_id: int, rng: random.Random) -> str:
        """Tek parçalık video için şömine arka planı seç; kareyi parçanın görseli yap."""
        v = self.db.video(video_id)
        marker = self._dir(f"video_{video_id}") / "background.txt"
        prev = marker.read_text().strip() if marker.exists() else None
        bg = fireplace.pick_background(rng, avoid=prev, ratings=self.bg_ratings())
        marker.write_text(bg.name)
        img = fireplace.still_frame(bg, self._dir(f"track_{v['track_id']}") / "image.png")
        self.db.update_track(v["track_id"], image_path=str(img))
        return self.FIRE_SCENE

    def _fire_volume(self) -> int:
        raw = self.db.get_setting("fire_volume")
        return int(raw) if raw else 0

    def _video_audio(self, video_id: int, track_audio: Path) -> Path:
        """Şömine modunda parçanın altına çıtırtı ekle (kütüphanedeki parça temiz kalır)."""
        theme = self._theme_of(video_id)
        out = self._dir(f"video_{video_id}") / "audio.mp3"
        soft = self.db.get_setting("soft_master") == "1"
        rain_vol = int(self.db.get_setting("rain_volume") or 0)
        style_key = self.db.video(video_id)["style_key"] or ""
        rainy = (theme is not None and theme.key in fireplace.RAIN_THEMES) or style_key in RAIN_STYLES
        if rainy and rain_vol > 0 and not self._background(video_id):
            return media.add_bed(track_audio, fireplace.rain_bed(), out, rain_vol / 100, soft=soft)
        fire_scene = theme is not None and theme.key == "fireplace"   # stok şömine sahnesinde de ateş sesi
        if not (self._background(video_id) or fire_scene) or self._fire_volume() <= 0:
            return track_audio
        return media.add_bed(track_audio, fireplace.ambience_bed(), out, self._fire_volume() / 100, soft=soft)

    def _write_meta(self, video_id: int, style: Style, scene: str) -> None:
        v = self.db.video(video_id)
        t = self.db.track(v["track_id"])
        theme = THEME_BY_KEY.get(t["theme"] or "")
        romantic = profiles.current().key == "romantic"
        ser = self.track_series(t) if romantic else None
        meta = metadata.generate("daily", style, t["duration_sec"], scene, self.recent_titles(),
                                 extra=(f"Theme of this track: {EN_LABEL[theme.key]}." if theme else ""),
                                 theme_label=EN_LABEL[theme.key] if theme else "",
                                 theme_key=theme.key if theme else "", series_key=ser.key if ser else "")
        self.db.update_track(t["id"], name=self.unique_track_name(random.Random(), meta.track_name))
        credits = stock.credits_line() if self._collage(video_id) else ""
        self.db.update_video(video_id, title=meta.title,
                             description=metadata.full_description(meta.description, extra_links=credits,
                                                                   hashtags=ser.hashtags if ser else ""),
                             tags=meta.tags, thumbnail_text=meta.thumbnail_text)
        self._refresh_short_text(video_id)

    def _render_daily(self, video_id: int) -> None:
        v = self.db.video(video_id)
        t = self.db.track(v["track_id"])
        d = self._dir(f"video_{video_id}")
        bg = self._background(video_id)
        collage = self._collage(video_id)
        audio = self._video_audio(video_id, Path(t["audio_path"]))
        if collage:
            loop = collage
        elif bg:
            loop = fireplace.loop_for(bg, (1920, 1080))
        else:
            loop = media.make_loop(Path(t["image_path"]), d / "loop.mp4")
        out = media.mux(loop, audio, d / "video.mp4")
        if not bg and not collage:  # şömine döngüleri önbellekte, kolaj klasörde kalır
            loop.unlink(missing_ok=True)
        ser_key = (t["series"] or v["series"]) if "series" in t.keys() else None
        painted = (d / "visual.txt").exists() and (d / "visual.txt").read_text().strip() == "painting"
        thumb = self._thumb_candidates(video_id, Path(t["image_path"]), v["thumbnail_text"] or "FOCUS",
                                       STYLE_BY_KEY[v["style_key"]].label, people_queries(t["theme"], ser_key)
                                       if profiles.current().key == "romantic" and not painted else ())
        preview = media.make_preview(audio, d / "preview.mp3")
        self.db.update_video(video_id, video_path=str(out), thumb_path=str(thumb), preview_path=str(preview))

    def _make_short(self, parent_id: int) -> int:
        parent = self.db.video(parent_id)
        for old in self.db.children(parent_id):
            self.db.update_video(old["id"], status="rejected")
        length = min(59, self.db.get_int("short_seconds"))
        if parent["track_id"]:
            t = self.db.track(parent["track_id"])
            audio, image, track_name = Path(t["audio_path"]), Path(t["image_path"]), t["name"]
            with_bed = CONFIG.media_dir / f"video_{parent_id}" / "audio.mp3"
            if self._background(parent_id) and with_bed.exists():
                audio = with_bed  # Short'ta da çıtırtı olsun
            start = max(0.0, min(t["duration_sec"] * 0.3, t["duration_sec"] - length - 1))
        else:  # uzun mix: ikinci parçanın (yoksa ilkinin) içinden bir kesit
            pd = CONFIG.media_dir / f"video_{parent_id}"
            audio, image = pd / "mix.mp3", pd / "image.png"
            rows = self.db.query("SELECT ct.start_sec, t.name FROM compilation_tracks ct JOIN tracks t "
                                 "ON t.id = ct.track_id WHERE ct.video_id = ? ORDER BY ct.position LIMIT 2",
                                 (parent_id,))
            pick = rows[-1] if rows else None
            track_name = pick["name"] if pick else None
            start = min((pick["start_sec"] if pick else 0.0) + 25.0, max(0.0, media.duration(audio) - length - 1))
        short_id = self.db.add_video(kind="short", track_id=parent["track_id"], parent_id=parent_id,
                                     style_key=parent["style_key"], status="building")
        d = self._dir(f"video_{short_id}")
        seg = media.cut_segment(audio, d / "segment.mp3", start, length)
        bg = self._background(parent_id)
        vcollage = self._collage(parent_id, "v")
        if vcollage:
            loop, bg = vcollage, True  # bg=True: döngü dosyası silinmesin
        elif bg:
            loop = fireplace.loop_for(bg, (1080, 1920))
        else:
            vimg = visuals.vertical_from(image, d / "vertical.png")
            loop = media.make_loop(vimg, d / "loop.mp4", size=(1080, 1920))
        out = media.mux(loop, seg, d / "video.mp4")
        seg.unlink(missing_ok=True)
        if not bg:
            loop.unlink(missing_ok=True)
        length = "" if parent["kind"] == "daily" else media.fmt_long(media.duration(audio))
        self.db.update_video(short_id, tags=[*tags_of(parent), "shorts"][:30], video_path=str(out), status="pending")
        self._refresh_short_text(parent_id, track_name=track_name, length=length)
        return short_id

    # Short açıklamasındaki bu satır, yüklemede ana videonun linkiyle değiştirilir.
    FULL_LINK_TOKEN = "[[FULL_VIDEO_LINK]]"

    def _refresh_short_text(self, parent_id: int, track_name: str | None = None, length: str | None = None) -> None:
        """Short başlık/açıklamasını ana videodan üret (kelime ortasından kesmeden, tam video linkiyle)."""
        parent = self.db.video(parent_id)
        for short in self.db.children(parent_id):
            if short["status"] != "pending":
                continue
            if track_name is None and parent["track_id"]:
                track_name = self.db.track(parent["track_id"])["name"]
            if length is None:
                old = short["description"] or ""
                length = old.split("🎧 Full ", 1)[1].split(" mix", 1)[0] if " mix: " in old else ""
            title = metadata.short_title(parent["title"] or "Romantic Love Music")
            first = (parent["description"] or "").split("\n\n", 1)[0].strip()
            body = (f"{track_name} — {metadata.shorten(first, 280)}" if track_name else metadata.shorten(first, 300))
            what = f"🎧 Full {length} mix: " if length else "🎧 Full song: "
            credits = stock.credits_line() if self._collage(parent_id) else ""
            tags = (series_mod.get(parent["series"]).hashtags if parent["series"] else profiles.current().hashtags)
            desc = metadata.full_description(f"{body}\n\n{what}{self.FULL_LINK_TOKEN}", extra_links=credits,
                                             hashtags="#Shorts " + tags)
            self.db.update_video(short["id"], title=title, description=desc)

    # --------------------------------------------------------------- regenerate
    def regenerate(self, video_id: int, part: str, progress: Progress = _noop) -> None:
        """part: music | image | meta"""
        v = self.db.video(video_id)
        style = STYLE_BY_KEY.get(v["style_key"] or "", active_styles()[0])
        rng = random.Random()
        if v["kind"] in LONG_KINDS:
            if part == "music":
                raise ValueError("Uzun videoda müzik yenilenmez; reddedip /uret ya da /derleme ile yeniden oluşturun. "
                                 "Reddedilen mixin parçaları bir sonraki mixte yeniden kullanılır.")
            if part == "image":
                progress("🖼 Yeni görsel hazırlanıyor")
                self._compilation_visuals(video_id, style, rng)
            else:
                progress("✍️ Metin yeniden yazılıyor")
                self._compilation_meta(video_id, style)
            return
        if part == "music":
            t = self.db.track(v["track_id"])
            self.db.update_track(t["id"], prompt=build_music_prompt(style, rng))
            progress("🎵 Müzik yeniden üretiliyor")
            self._make_track_audio(t["id"], int(t["duration_sec"] or self.db.get_int("daily_min_sec")))
        elif part == "image":
            self._daily_visuals(video_id, style, rng, progress)
        elif part == "meta":
            progress("✍️ Metin yeniden yazılıyor")
            theme = self._theme_of(video_id)
            self._write_meta(video_id, style, theme.scene if theme else
                             (self.FIRE_SCENE if self._background(video_id) else style.scenes[0]))
        progress("🎬 Video yeniden render ediliyor")
        self._render_daily(video_id)
        if self.db.get_setting("make_shorts") == "1" and part != "meta":
            self._make_short(video_id)

    # --------------------------------------------------------------- compilation
    def compilation_series(self, requested: str | None = None) -> str | None:
        """Derlemenin serisi: istenen ya da sıradaki (en az 2 yayınlanmış parçası olan) seri."""
        if profiles.current().key != "romantic":
            return None
        if requested:
            return requested
        counts: dict[str, int] = {}
        for r in self.db.query("SELECT t.series, t.style_key FROM tracks t JOIN videos v ON v.track_id = t.id "
                               "AND v.kind = 'daily' AND v.status IN ('published', 'scheduled') "
                               "WHERE t.audio_path IS NOT NULL"):
            key = r["series"] or series_mod.of_style(r["style_key"]).key
            counts[key] = counts.get(key, 0) + 1
        start = series_mod.next_after(self.db.get_setting("last_compilation_series") or None)
        order = list(series_mod.ORDER)
        i = order.index(start.key)
        for key in order[i:] + order[:i]:
            if counts.get(key, 0) >= self._min_tracks():
                return key
        return max(counts, key=counts.get) if counts else None

    def compilation_ready(self) -> bool:
        """Otomatik derleme için en az bir seride yeterli farklı parça var mı?"""
        if profiles.current().key != "romantic":
            return True
        key = self.compilation_series()
        if not key:
            return False
        return len({c["id"] for c in self.select_compilation_tracks(series_key=key)}) >= self._min_tracks()

    def _min_tracks(self) -> int:
        raw = self.db.get_setting("compilation_min_tracks")
        return int(raw) if raw else 2

    def compilation_range(self, series_key: str | None) -> tuple[int, int]:
        """Derleme süresi (sn): uyku serisinde daha uzun (3-4 saat)."""
        lo, hi = self.db.get_int("compilation_min_min"), self.db.get_int("compilation_max_min")
        if series_key == "sleep" and self.db.get_setting("sleep_compilation_min_min"):
            lo = self.db.get_int("sleep_compilation_min_min")
            hi = self.db.get_int("sleep_compilation_max_min")
        return lo * 60, max(lo, hi) * 60

    def select_compilation_tracks(self, now: datetime | None = None, series_key: str | None = None) -> list[dict]:
        """En çok dinlenen parçaları seç, sonra kulağa akıcı gelecek sırayla diz (series_key: yalnızca o seri)."""
        now = now or utcnow()
        every = self.db.get_int("compilation_every_days")
        max_sec = self.compilation_range(series_key)[1]
        rows = self.db.query(
            "SELECT t.*, v.views, v.likes, v.publish_at, v.created_at AS v_created FROM tracks t "
            "JOIN videos v ON v.track_id = t.id AND v.kind = 'daily' AND v.status IN ('published', 'scheduled') "
            "WHERE t.audio_path IS NOT NULL")
        recently_used = {r["track_id"] for r in self.db.query(
            "SELECT ct.track_id FROM compilation_tracks ct JOIN videos v ON v.id = ct.video_id "
            "WHERE v.status IN ('pending', 'scheduled', 'published') "
            "AND v.id IN (SELECT id FROM videos WHERE kind = 'compilation' ORDER BY id DESC LIMIT 2)")}

        scored = []
        for r in rows:
            if not Path(r["audio_path"]).exists():
                continue
            if series_key and (r["series"] or series_mod.of_style(r["style_key"]).key) != series_key:
                continue
            published = parse_iso(r["publish_at"]) or parse_iso(r["v_created"]) or now
            age_days = max(1.0, (now - published).total_seconds() / 86400)
            score = (r["views"] + 5 * r["likes"]) / age_days ** 0.5  # yaşa göre normalize popülerlik
            fresh = age_days <= every + 1
            scored.append({"id": r["id"], "style_key": r["style_key"], "name": r["name"],
                           "duration": r["duration_sec"], "audio_path": r["audio_path"],
                           "score": score, "fresh": fresh, "used": r["id"] in recently_used})

        # Önce son dönemin parçaları, sonra daha önce derlemeye girmemiş eski hitler.
        scored.sort(key=lambda x: (not x["fresh"], x["used"], -x["score"]))
        chosen, total = [], 0.0
        repeat = self.db.get_setting("compilation_fill") == "repeat"
        for s in scored:
            if s["used"] and not s["fresh"] and not repeat:
                continue
            if total + s["duration"] > max_sec:
                continue
            chosen.append(s)
            total += s["duration"] - 6
        return self._flow(chosen)

    def _flow(self, tracks: list[dict]) -> list[dict]:
        """Romantic: biten notaya en uyumlu başlayan parça gelsin (ses analizi); focus: enerjiye göre."""
        if profiles.current().key == "romantic":
            try:
                return harmony.order(tracks)
            except Exception as e:  # noqa: BLE001 — analiz başarısızsa eski sıralama
                log.warning("Armonik sıralama yapılamadı: %s", e)
        return order_for_flow(tracks)

    def _fades(self, paths: list[Path], base: float) -> list[float] | float:
        if profiles.current().key == "romantic":
            try:
                return harmony.transitions(paths, base)
            except Exception as e:  # noqa: BLE001
                log.warning("Geçiş uyumu ölçülemedi: %s", e)
        return base

    def create_compilation(self, progress: Progress = _noop, series_key: str | None = None) -> int:
        rng = random.Random()
        x = float(self.db.get_setting("mix_crossfade_sec") or 6)
        comp_series = self.compilation_series(series_key)
        min_sec, max_range = self.compilation_range(comp_series)
        n_tracks = len({c["id"] for c in self.select_compilation_tracks(series_key=comp_series)})
        if comp_series and n_tracks < self._min_tracks() and not series_key:
            raise ValueError(f"Henüz hiçbir seride {self._min_tracks()} farklı parça yok; uzun video için parça "
                             "birikmesi bekleniyor (/kullanilan).")
        if comp_series:
            ser = series_mod.get(comp_series)
            progress(f"{ser.emoji} {ser.label} serisinin en çok dinlenenleri derleniyor")
        chosen = self.select_compilation_tracks(series_key=comp_series)
        total = sum(c["duration"] - x for c in chosen)
        self.housekeeping()
        self.COMP_BYTES_PER_SEC = self._measured_bytes_per_sec()
        # diske sığan en uzun süre (parça sınırı hedefi biraz aşabildiği için %10 pay + güvenlik payı)
        fit = (self.free_bytes() - 2 * self.SAFETY_BYTES) / self.COMP_BYTES_PER_SEC * 0.9
        if fit < 3600:
            self.ensure_space(self.compilation_bytes(3600), "en az 1 saatlik uzun video", progress)
        if fit < max_range:
            log.info("Disk için derleme süresi %s ile sınırlandı", media.fmt_long(fit))
            max_range = int(fit)
            min_sec = min(min_sec, max_range)

        if total < min_sec and self.db.get_setting("compilation_fill") == "repeat":
            # Kredisiz: en çok dinlenenler sırasıyla tekrar edilerek hedef süreye tamamlanır.
            if not chosen:
                raise ValueError("Derlenecek yayınlanmış parça yok; önce birkaç parça videosu yayınlanmalı.")
            lo = min(min_sec, max_range)
            hi = max(lo, max_range)
            target = rng.randint(lo, hi)
            base = self._widen_pool(list(chosen), comp_series, target, x, progress, rng)
            chosen, total = self._sequence(base, target, x, rng, key="duration")
            plays = len(chosen) / max(1, len(base))
            progress(f"🎵 {len(base)} farklı parça, {media.fmt_long(total)}"
                     + (" (her parça en fazla 2 kez, farklı sırayla)" if plays > 1 else " (hiç tekrar yok)"))
        elif total < min_sec:  # yeterli parça yoksa en başarılı stilde ek "exclusive" parça üret
            perf = self.style_performance()
            style = STYLE_BY_KEY[max(perf, key=perf.get)] if perf else rng.choice(active_styles())
            while total < min_sec:
                dur = min(self.db.get_int("daily_max_sec"), int(min_sec - total) + 30)
                dur = max(dur, self.db.get_int("daily_min_sec"))
                progress(f"🎵 Derleme için ek parça üretiliyor ({style.label}, {dur // 60} dk)")
                tid = self.db.add_track(style_key=style.key, prompt=build_music_prompt(style, rng), exclusive=1,
                                        name=f"Exclusive {len(chosen) + 1}")
                self._make_track_audio(tid, dur)
                t = self.db.track(tid)
                chosen.append({"id": tid, "style_key": style.key, "name": t["name"], "duration": t["duration_sec"],
                               "audio_path": t["audio_path"], "score": 0.0, "fresh": True, "used": False})
                total += t["duration_sec"] - x
            chosen = self._flow(chosen)

        while total > max_range and len(chosen) > 1:   # diske sığmayan fazlalık parçalar çıkarılır
            total -= chosen.pop()["duration"] - x
        styles = [c["style_key"] for c in chosen]
        main_style = STYLE_BY_KEY[max(set(styles), key=styles.count)]
        self.ensure_space(self.compilation_bytes(total), "uzun video", progress)
        video_id = self.db.add_video(kind="compilation", style_key=main_style.key, status="building",
                                     series=comp_series)
        if comp_series:
            self.db.set_setting("last_compilation_series", comp_series)
        try:
            progress(f"🎚 {len(chosen)} parça crossfade ile birleştiriliyor")
            d = self._dir(f"video_{video_id}")
            vol = self._fire_volume() if self.fireplace_on() else 0
            bed = fireplace.ambience_bed() if vol > 0 else None
            paths = [Path(c["audio_path"]) for c in chosen]
            starts = media.crossfade_concat(paths, d / "mix.mp3", xfade=self._fades(paths, x),
                                            bed=bed, bed_volume=vol / 100)
            with self.db.tx() as c:
                for pos, (ch, st) in enumerate(zip(chosen, starts)):
                    c.execute("INSERT INTO compilation_tracks(video_id, track_id, position, start_sec) "
                              "VALUES (?, ?, ?, ?)", (video_id, ch["id"], pos, st))
            progress("🖼 Görsel hazırlanıyor")
            self._compilation_visuals(video_id, main_style, rng, render=False)
            progress("✍️ Başlık, açıklama ve zaman damgaları yazılıyor")
            self._compilation_meta(video_id, main_style)
            progress("🎬 Uzun video render ediliyor (birkaç dakika sürebilir)")
            self._compilation_render(video_id)
            self.db.update_video(video_id, status="pending")
        except Exception as e:
            self.db.update_video(video_id, status="failed", error=str(e)[:1000])
            self.housekeeping()  # yarım kalan dev dosyalar diski doldurmasın
            raise
        return video_id

    # ------------------------------------------------------------------ disk
    COMP_BYTES_PER_SEC = 2.6e9 / (3 * 3600)   # 3 saatlik şömine derlemesi ≈ 2,5 GB video + ses
    SAFETY_BYTES = 400e6
    DAILY_BYTES = int(600e6)                  # kısa video + Short + sahne klipleri

    AUDIO_BYTES_PER_SEC = 2 * 192_000 / 8    # mix.mp3 + videodaki ses

    def _measured_bytes_per_sec(self) -> float:
        """Gerçek döngü dosyalarından ölçülen bayt/sn (en büyük şömine videosu) + ses, %15 pay."""
        rates = []
        if self.fireplace_on():
            self._sync_bg_slow()
            for bg in fireplace.backgrounds():
                try:
                    loop = fireplace.loop_for(bg, (1920, 1080))
                    rates.append(loop.stat().st_size / max(1.0, media.duration(loop)))
                except Exception as e:  # noqa: BLE001
                    log.warning("Döngü boyutu ölçülemedi (%s): %s", bg.name, e)
        video = max(rates) if rates else type(self).COMP_BYTES_PER_SEC
        return video * 1.15 + self.AUDIO_BYTES_PER_SEC

    def free_bytes(self) -> int:
        return shutil.disk_usage(CONFIG.data_dir).free

    def compilation_bytes(self, seconds: float) -> int:
        return int(seconds * self.COMP_BYTES_PER_SEC + self.SAFETY_BYTES)

    def housekeeping(self) -> int:
        """Gereksiz büyük dosyaları sil; kazanılan bayt. Parça sesleri (track_*) derlemeler için kalır.

        - reddedilen / başarısız videoların klasörleri,
        - YouTube'a yüklenmiş videoların mp4'leri ve ara dosyaları,
        - yarım kalan render/indirme klasörleri ve geçici önbellek dosyaları."""
        before = self.free_bytes()
        media_dir = CONFIG.media_dir
        for row in self.db.query("SELECT id, kind, status, video_path FROM videos WHERE status IN "
                                 "('rejected', 'failed', 'scheduled', 'published')"):
            d = media_dir / f"video_{row['id']}"
            if not d.exists():
                continue
            if row["status"] in ("rejected", "failed"):
                shutil.rmtree(d, ignore_errors=True)
            else:
                self._cleanup_after_upload(row)
        for d in media_dir.glob("video_*/*"):
            if d.is_dir() and (d.name in ("rotation", "stock", "thumb_dl") or d.name.startswith(("_segs_", "_pp_"))):
                shutil.rmtree(d, ignore_errors=True)
        cache = fireplace.cache_dir()
        for pattern in ("upload_*", "sound_*", "*.part.*", "*.tmp.*", "preview_*.mp3", "*.raw.*"):
            for f in cache.glob(pattern):
                f.unlink(missing_ok=True)
        week2 = time_mod.time() - 3 * 86400    # 3 gündür kullanılmayan (ör. eski ayarlı) arka plan döngüleri
        for f in list(cache.glob("loop_*.mp4")) + list(cache.glob("fireav_*.mp4")) + list(cache.glob("preview_loop_*.mp4")):
            if f.stat().st_mtime < week2:
                f.unlink(missing_ok=True)
        keep = {self._work_file(r["id"]) for r in self.db.query(
            "SELECT id FROM videos WHERE status IN ('pending', 'uploading', 'building')")}
        for f in CONFIG.work_dir.glob("video_*.mp4"):
            if f not in keep:
                f.unlink(missing_ok=True)
        shutil.rmtree(cache / "fire_pick", ignore_errors=True)
        shutil.rmtree(cache / "fire_candidates", ignore_errors=True)
        freed = max(0, self.free_bytes() - before)
        if freed:
            log.info("Disk temizliği: %.0f MB boşaldı, boş alan %.2f GB", freed / 1e6, self.free_bytes() / 1e9)
        return freed

    def disk_report(self) -> str:
        """Diskte ne ne kadar yer tutuyor (GB)."""
        def size(p: Path) -> float:
            return sum(f.stat().st_size for f in p.rglob("*") if f.is_file()) / 1e9 if p.exists() else 0.0
        parts = {"videolar": sum(size(d) for d in CONFIG.media_dir.glob("video_*")),
                 "parçalar": sum(size(d) for d in CONFIG.media_dir.glob("track_*")),
                 "şömine videoların": size(fireplace.user_dir()),
                 "döngü önbelleği": size(fireplace.cache_dir())}
        return " · ".join(f"{k} {v:.1f}" for k, v in parts.items()) + f" · boş {self.free_bytes() / 1e9:.1f} GB"

    def big_pending(self) -> list[tuple[int, str, float]]:
        """Onay bekleyen ve yer tutan videolar: (id, tür, GB)."""
        out = []
        for row in self.db.query("SELECT id, kind, video_path FROM videos WHERE status = 'pending' "
                                 "AND video_path IS NOT NULL"):
            p = Path(row["video_path"])
            if p.exists():
                out.append((row["id"], row["kind"], p.stat().st_size / 1e9))
        return sorted(out, key=lambda x: -x[2])

    def ensure_space(self, need: int, what: str, progress: Progress = _noop) -> None:
        if self.free_bytes() >= need:
            return
        progress("🧹 Disk dolu, eski dosyalar temizleniyor")
        self.housekeeping()
        free = self.free_bytes()
        if free >= need:
            return
        pend = ", ".join(f"#{i} ({'uzun' if k in LONG_KINDS else 'kısa'}, {gb:.1f} GB)"
                         for i, k, gb in self.big_pending()[:4])
        raise ValueError(
            f"Diskte yer yok: {what} için ~{need / 1e9:.1f} GB gerekli, boş {free / 1e9:.1f} GB "
            f"(Railway diski 5 GB). " + (f"Onay bekleyen videolar yer tutuyor: {pend}. Yükleyin (/onayla) ya da "
                                         "reddedin (/reddet), sonra tekrar deneyin." if pend else
                                         "/ayar compilation_max_min ile süreyi kısaltın."))

    MAX_PLAYS = 2          # uzun videoda bir parça en fazla 2 kez çalar (ikinci turda farklı sırayla)

    def _sequence(self, base: list, target: float, x: float, rng: random.Random, key: str = "duration"):
        """Hedef süreye kadar parça dizisi: önce hepsi bir kez; yetmezse karışık sırayla bir tur daha (en fazla
        MAX_PLAYS). Yine yetmezse video kısalır — aynı parçaların 3. kez dönmesindense daha kısa ve temiz video."""
        chosen, total = [], 0.0
        order = list(base)
        for play in range(self.MAX_PLAYS):
            if play:
                order = rng.sample(base, len(base))
                if len(order) > 1 and order[0]["id"] == chosen[-1]["id"]:
                    order = order[1:] + order[:1]      # tur başında aynı parça art arda gelmesin
            for r in order:
                if total >= target:
                    return chosen, total
                chosen.append(dict(r) if not isinstance(r, dict) else r)
                total += (r[key] or 0) - x
        return chosen, total

    def _widen_pool(self, base: list[dict], series_key: str | None, target: float, x: float,
                    progress: Progress, rng: random.Random) -> list[dict]:
        """Az parça varsa: aynı serinin kütüphanedeki diğer parçalarını ekle; hâlâ azsa (kredi varsa) yeni parça üret."""
        have = {b["id"] for b in base}
        total = sum(b["duration"] - x for b in base)
        if series_key and total < target:
            for r in self.db.query("SELECT * FROM tracks WHERE audio_path IS NOT NULL ORDER BY id DESC"):
                if r["id"] in have or not Path(r["audio_path"]).exists():
                    continue
                if (r["series"] or series_mod.of_style(r["style_key"]).key) != series_key:
                    continue
                base.append({"id": r["id"], "style_key": r["style_key"], "name": r["name"], "duration": r["duration_sec"],
                             "audio_path": r["audio_path"], "score": 0.0, "fresh": False, "used": False})
                have.add(r["id"])
                total += (r["duration_sec"] or 0) - x
                if total >= target:
                    break
        want = int(self.db.get_setting("compilation_new_tracks") or 0)
        if series_key and total < target * 0.75 and want > 0 and self._credits_ok(want):
            ser = series_mod.get(series_key)
            for i in range(want):
                style = STYLE_BY_KEY[ser.styles[i % len(ser.styles)]]
                theme = THEME_BY_KEY.get(ser.themes[rng.randrange(len(ser.themes))])
                dur = rng.randint(self.db.get_int("daily_min_sec"), self.db.get_int("daily_max_sec"))
                progress(f"🎵 Tekrar olmasın diye yeni parça {i + 1}/{want} üretiliyor ({style.label})")
                tid = self.db.add_track(style_key=style.key, theme=theme.key if theme else None, series=ser.key,
                                        exclusive=1, prompt=build_music_prompt(style, rng, theme=theme,
                                                                               purpose=ser.purpose),
                                        name=self.unique_track_name(rng))
                self._make_track_audio(tid, dur)
                t = self.db.track(tid)
                base.append({"id": tid, "style_key": style.key, "name": t["name"], "duration": t["duration_sec"],
                             "audio_path": t["audio_path"], "score": 0.0, "fresh": True, "used": False})
        return self._flow(base) if len(base) > 2 else base

    def _credits_ok(self, n_tracks: int) -> bool:
        """ElevenLabs'te n yeni parça için yeterli kredi var mı (yedek eşiğin üstünde)."""
        if not CONFIG.elevenlabs_api_key or CONFIG.dry_run:
            return False
        try:
            import requests
            r = requests.get("https://api.elevenlabs.io/v1/user/subscription",
                             headers={"xi-api-key": CONFIG.elevenlabs_api_key}, timeout=15)
            r.raise_for_status()
            d = r.json()
            left = int(d.get("character_limit", 0)) - int(d.get("character_count", 0))
        except Exception as e:  # noqa: BLE001
            log.warning("ElevenLabs kredisi okunamadı: %s", e)
            return False
        return left >= int(self.db.get_setting("credit_reserve") or 0) + 6000 * n_tracks

    def unique_track_name(self, rng: random.Random, proposed: str | None = None) -> str:
        """Parça adları birbirine benzemesin: aynı ad ya da son 40 parçadaki bir ilk kelimeyle başlayan ad olmaz."""
        recent = [r["name"] for r in self.db.query(
            "SELECT name FROM tracks WHERE name IS NOT NULL ORDER BY id DESC LIMIT 40") if r["name"]]
        firsts = {n.split()[0].lower() for n in recent if n.split()}
        taken = set(recent)
        if proposed and proposed not in taken and proposed.split() and proposed.split()[0].lower() not in firsts:
            return proposed
        for _ in range(60):
            name = metadata.random_track_name(rng, taken)
            if name.split()[0].lower() not in firsts:
                return name
        return metadata.random_track_name(rng, taken)

    def fireplace_on(self) -> bool:
        return self.db.get_setting("fireplace") == "1" and bool(fireplace.backgrounds())

    def _sync_bg_slow(self) -> None:
        raw = self.db.get_setting("bg_slow")
        fireplace.BG_SLOW = float(raw) if raw else 1.0

    def _background(self, video_id: int) -> fireplace.Background | None:
        """Bu video için seçilmiş şömine arka planı (yoksa None = normal görsel)."""
        self._sync_bg_slow()
        f = CONFIG.media_dir / f"video_{video_id}" / "background.txt"
        return fireplace.find_background(f.read_text().strip()) if f.exists() else None

    def _compilation_visuals(self, video_id: int, style: Style, rng: random.Random, render: bool = True) -> None:
        d = self._dir(f"video_{video_id}")
        marker = d / "background.txt"
        if self.fireplace_on():
            prev = marker.read_text().strip() if marker.exists() else None
            bg = fireplace.pick_background(rng, avoid=prev, ratings=self.bg_ratings())
            marker.write_text(bg.name)
            fireplace.still_frame(bg, d / "image.png")
        else:
            marker.unlink(missing_ok=True)
            visuals.generate_image(build_image_prompt(style, rng=rng), d / "image.png", "16:9",
                                   seed=rng.randint(1, 2**31))
        if render:
            self._compilation_render(video_id)

    def _compilation_tracklist(self, video_id: int) -> tuple[str, float]:
        rows = self.db.query(
            "SELECT ct.start_sec, t.name, t.style_key FROM compilation_tracks ct JOIN tracks t ON t.id = ct.track_id "
            "WHERE ct.video_id = ? ORDER BY ct.position", (video_id,))
        lines = [f"{media.fmt_ts(r['start_sec'])} {r['name'] or STYLE_BY_KEY[r['style_key']].label}" for r in rows]
        mix = CONFIG.media_dir / f"video_{video_id}" / "mix.mp3"
        return "\n".join(lines), media.duration(mix)

    def _compilation_meta(self, video_id: int, style: Style) -> None:
        tracklist, total = self._compilation_tracklist(video_id)
        kind = self.db.video(video_id)["kind"]
        n = tracklist.count("\n") + 1
        v0 = self.db.video(video_id)
        ser = series_mod.get(v0["series"]) if profiles.current().key == "romantic" else None
        extra = ("This is a curated mix of the channel's most listened tracks from this series."
                 if kind == "compilation"
                 else f"One continuous {media.fmt_long(total)} mix of {n} pieces, smoothly crossfaded.")
        scene = style.scenes[0]
        if self._background(video_id):
            scene = "a cozy wood fireplace burning at night, warm flickering flames and glowing embers"
            if self.db.get_setting("fire_volume") not in ("", "0"):
                extra += " Soft crackling fireplace sounds play gently under the music."
        focus = self.long_focus(ser.key if ser else None)
        meta = metadata.generate(kind, style, total, scene, self.recent_titles(), extra=extra,
                                 series_key=ser.key if ser else "", focus=focus)
        tags_line = ser.hashtags if ser else ""
        if focus:
            tags_line = (metadata.FOCUS_HASHTAGS + " " + tags_line).strip()
        desc = metadata.full_description(meta.description, tracklist, hashtags=tags_line)
        self.db.update_video(video_id, title=meta.title, description=desc, tags=meta.tags,
                             thumbnail_text=meta.thumbnail_text)
        self._refresh_short_text(video_id)
        v = self.db.video(video_id)
        if v["video_path"]:  # yalnızca metin değiştiyse küçük resmi güncelle
            self._compilation_thumb(video_id)

    def long_focus(self, series_key: str | None) -> bool:
        """Uzun videoya odak/çalışma başlığı (Work Mode On, Deep Focus…) verilsin mi (uyku serisi hariç)."""
        if self.db.get_setting("long_focus_titles") != "1":
            return False
        allowed = {x.strip() for x in (self.db.get_setting("long_focus_series") or "").split(",") if x.strip()}
        return not series_key or series_key in allowed

    def _compilation_thumb(self, video_id: int) -> Path:
        v = self.db.video(video_id)
        d = self._dir(f"video_{video_id}")
        _, total = self._compilation_tracklist(video_id)
        style = STYLE_BY_KEY.get(v["style_key"] or "", active_styles()[0])
        sub = media.fmt_long(total).upper() + (" MIX" if v["kind"] == "compilation" else "")
        queries = people_queries("fireplace", v["series"]) if profiles.current().key == "romantic" else ()
        return self._thumb_candidates(video_id, d / "image.png", v["thumbnail_text"] or style.thumb_word, sub,
                                      queries)

    def _thumb_candidates(self, video_id: int, scene_image: Path, headline: str, subline: str,
                          queries: tuple[str, ...]) -> Path:
        """Kapak adayları: 0 = videodan kare, 1..3 = temaya uygun çift/kadın fotoğrafları (Pexels).

        Fotoğraflar bir kez indirilir (thumb_src_N.jpg); metin değişince yalnızca yazı yeniden basılır.
        Varsayılan kapak: thumb_style=people ise 1. aday, yoksa sahne.
        Kendi çektiğin şömine videosu kullanıldıysa: 4 aday da o videodan orijinal kareler (fotoğraf indirilmez)."""
        d = self._dir(f"video_{video_id}")
        own = self._own_background(video_id)
        if own:
            cands = []
            for n, at in enumerate((0.4, 0.15, 0.65, 0.85)):
                frame = fireplace.still_frame(own, d / f"thumb_frame_{n}.png", at=at)
                cands.append(visuals.make_thumbnail(frame, d / f"thumb_{n}.jpg", headline, subline))
            chosen_file = d / "thumb_choice.txt"
            choice = int(chosen_file.read_text()) if chosen_file.exists() else 0
            thumb = cands[choice] if choice < len(cands) else cands[0]
            self.db.update_video(video_id, thumb_path=str(thumb))
            return thumb
        cands = [visuals.make_thumbnail(scene_image, d / "thumb_0.jpg", headline, subline)]
        frames = sorted(d.glob("people_frame_*.png"))
        if frames:  # videodaki kişilerle aynı kişiler: başka fotoğraf indirilmez
            for f in frames:
                n = f.stem.rsplit("_", 1)[1]
                cands.append(visuals.make_thumbnail(f, d / f"thumb_{n}.jpg", headline, subline))
            chosen_file = d / "thumb_choice.txt"
            choice = int(chosen_file.read_text()) if chosen_file.exists() else 1
            thumb = cands[choice] if choice < len(cands) else cands[0]
            self.db.update_video(video_id, thumb_path=str(thumb))
            return thumb
        srcs = sorted(d.glob("thumb_src_*.jpg"))
        if not srcs and queries and stock.available() and self.db.get_setting("thumb_style") == "people":
            used = {r["provider_id"] for r in self.db.query("SELECT provider_id FROM stock_used")}
            items = stock.fetch_photos(queries, d / "thumb_dl", used, random.Random(video_id))
            for n, it in enumerate(items, 1):
                shutil.move(str(it.path), d / f"thumb_src_{n}.jpg")
            with self.db.tx() as c:
                for it in items:
                    c.execute("INSERT OR IGNORE INTO stock_used(provider_id, theme, used_at) VALUES (?, ?, ?)",
                              (it.provider_id, "thumb", iso(utcnow())))
            shutil.rmtree(d / "thumb_dl", ignore_errors=True)
            srcs = sorted(d.glob("thumb_src_*.jpg"))
        for src in srcs:
            n = src.stem.rsplit("_", 1)[1]
            cands.append(visuals.make_thumbnail(src, d / f"thumb_{n}.jpg", headline, subline))
        chosen_file = d / "thumb_choice.txt"
        choice = int(chosen_file.read_text()) if chosen_file.exists() else (1 if len(cands) > 1 else 0)
        thumb = cands[choice] if choice < len(cands) else cands[0]
        self.db.update_video(video_id, thumb_path=str(thumb))
        return thumb

    def _own_background(self, video_id: int) -> fireplace.Background | None:
        """Bu videoda (stok/yapay zeka sahnesi değil) kendi şömine videon kullanıldıysa o video."""
        d = CONFIG.media_dir / f"video_{video_id}"
        visual = (d / "visual.txt").read_text().strip() if (d / "visual.txt").exists() else "own"
        bg = self._background(video_id)
        return bg if bg and bg.kind == "video" and visual == "own" else None

    def thumb_options(self, video_id: int) -> list[Path]:
        d = CONFIG.media_dir / f"video_{video_id}"
        return [p for p in (d / f"thumb_{n}.jpg" for n in range(0, 4)) if p.exists()]

    def set_thumb(self, video_id: int, n: int) -> Path:
        opts = {int(p.stem.split("_")[1]): p for p in self.thumb_options(video_id)}
        if n not in opts:
            raise ValueError("Böyle bir kapak adayı yok")
        (CONFIG.media_dir / f"video_{video_id}" / "thumb_choice.txt").write_text(str(n))
        self.db.update_video(video_id, thumb_path=str(opts[n]))
        return opts[n]

    ROTATE_UNIT_SEC = 60  # bg_rotate_*_min ayarları dakika cinsinden (testlerde kısaltılır)

    def bg_ratings(self) -> dict[str, int]:
        """Arka plan puanları (ayar: bg_rating:<ad>, 0-5; puanlanmamış = 3)."""
        return {r["key"][len("bg_rating:"):]: int(r["value"]) for r in self.db.query(
            "SELECT key, value FROM settings WHERE key LIKE 'bg_rating:%'")}

    def set_bg_rating(self, name: str, score: int) -> None:
        self.db.set_setting(f"bg_rating:{name}", str(max(0, min(5, score))))

    def _rotation_order(self, first: fireplace.Background, rng: random.Random) -> list[fireplace.Background]:
        """Uzun videoda arka plan sırası: seçilen ilk, sonra puana göre ağırlıklı (yüksek puanlılar önde)."""
        others = [b for b in fireplace.backgrounds() if b.name != first.name]
        ordered = fireplace.weighted_order(others, rng, self.bg_ratings())
        if len(ordered) >= 2 and self.bg_ratings().get(first.name, 3) >= 4:
            ordered.insert(len(ordered) // 2 + 1, first)  # favori uzun videoda bir kez daha görünsün
        return [first, *ordered]

    def _compilation_render(self, video_id: int) -> None:
        d = self._dir(f"video_{video_id}")
        bg = self._background(video_id)
        audio = d / "mix.mp3"
        order = self._rotation_order(bg, random.Random(video_id)) if bg else []
        if len(order) > 1 and self.db.get_setting("bg_rotate") == "1":
            # Uzun videoda arka plan 20-30 dk'da bir yumuşak geçişle değişir (yeniden kodlama yok).
            lo = self.db.get_int("bg_rotate_min_min") * self.ROTATE_UNIT_SEC
            hi = max(lo, self.db.get_int("bg_rotate_max_min") * self.ROTATE_UNIT_SEC)
            work = d / "rotation"
            try:
                playlist = fireplace.rotation_playlist(order, media.duration(audio), (lo, hi),
                                                       random.Random(video_id), work)
                out = media.mux_concat(playlist, audio, d / "video.mp4")
            finally:
                shutil.rmtree(work, ignore_errors=True)
        else:
            loop = fireplace.loop_for(bg, (1920, 1080)) if bg else media.make_loop(d / "image.png", d / "loop.mp4")
            out = media.mux(loop, audio, d / "video.mp4")
            if not bg:  # şömine döngüleri önbellekte kalır, tekrar kullanılır
                loop.unlink(missing_ok=True)
        preview = media.make_preview(d / "mix.mp3", d / "preview.mp3", max_seconds=600)
        self.db.update_video(video_id, video_path=str(out), preview_path=str(preview))
        self._compilation_thumb(video_id)

    def daily_due(self, now: datetime | None = None) -> bool:
        """`daily_every_days` (varsayılan 1) geçtiyse yeni parça videosu zamanı."""
        now = now or utcnow()
        raw = self.db.get_setting("daily_every_days")
        every = int(raw) if raw else 1
        # Elle üretilen ekstra videolar (/uret, /parcalar) otomatik takvimi kaydırmaz.
        last = self.db.one("SELECT created_at FROM videos WHERE kind = 'daily' AND COALESCE(source, 'auto') = 'auto' "
                           "AND status NOT IN ('rejected', 'failed') ORDER BY id DESC LIMIT 1")
        return not last or now - parse_iso(last["created_at"]) >= timedelta(days=every) - timedelta(hours=2)

    def compilation_due(self, now: datetime | None = None) -> bool:
        now = now or utcnow()
        every = self.db.get_int("compilation_every_days")
        last = self.db.one("SELECT created_at FROM videos WHERE kind = 'compilation' "
                           "AND status NOT IN ('rejected', 'failed') ORDER BY id DESC LIMIT 1")
        if last:
            return now - parse_iso(last["created_at"]) >= timedelta(days=every) - timedelta(hours=2)
        first = self.db.one("SELECT created_at FROM videos WHERE kind = 'daily' AND status IN "
                            "('scheduled', 'published') ORDER BY id LIMIT 1")
        return bool(first) and now - parse_iso(first["created_at"]) >= timedelta(days=every) - timedelta(hours=2)

    # ------------------------------------------------------------------ long mix
    def mix_due(self, now: datetime | None = None) -> bool:
        now = now or utcnow()
        every = self.db.get_int("mix_every_days")
        last = self.db.one("SELECT created_at FROM videos WHERE kind = 'mix' "
                           "AND status NOT IN ('rejected', 'failed') ORDER BY id DESC LIMIT 1")
        return not last or now - parse_iso(last["created_at"]) >= timedelta(days=every) - timedelta(hours=2)

    def library_tracks(self, style_key: str) -> tuple[list[dict], list[dict]]:
        """Bu stilde sesi duran parçalar: (hiç yayınlanmamış, yayınlanmış ve tekrar kullanılabilir).

        Hiç yayınlanmamışlar (yarıda kalan / reddedilen mixlerden) öncelikli ve sınırsız kullanılır.
        Yayınlanmışlar az kullanılandan çok kullanılana sıralanır; son 3 mixte geçenler atlanır.
        """
        busy: set[int] = set()
        published: dict[int, list[int]] = {}
        recent_mixes = {r["id"] for r in self.db.query(
            "SELECT id FROM videos WHERE kind = 'mix' AND status IN ('scheduled', 'published') "
            "ORDER BY id DESC LIMIT 3")}
        recent: set[int] = set()
        for r in self.db.query("SELECT ct.track_id, v.id vid, v.status, v.views FROM compilation_tracks ct "
                               "JOIN videos v ON v.id = ct.video_id"):
            if r["status"] in ("pending", "building", "uploading"):
                busy.add(r["track_id"])
            elif r["status"] in ("scheduled", "published"):
                published.setdefault(r["track_id"], []).append(r["views"])
                if r["vid"] in recent_mixes:
                    recent.add(r["track_id"])
        for r in self.db.query("SELECT track_id, status, views FROM videos WHERE kind = 'daily' "
                               "AND track_id IS NOT NULL"):
            if r["status"] in ("pending", "building", "uploading"):
                busy.add(r["track_id"])
            elif r["status"] in ("scheduled", "published"):
                published.setdefault(r["track_id"], []).append(r["views"])

        unused, reusable = [], []
        for t in self.db.query("SELECT * FROM tracks WHERE style_key = ? AND audio_path IS NOT NULL "
                               "AND duration_sec IS NOT NULL ORDER BY id", (style_key,)):
            if t["id"] in busy or not Path(t["audio_path"]).exists():
                continue
            item = {"id": t["id"], "style_key": t["style_key"], "name": t["name"], "duration": t["duration_sec"],
                    "audio_path": t["audio_path"], "score": float(sum(published.get(t["id"], [0]))),
                    "uses": len(published.get(t["id"], []))}
            if t["id"] not in published:
                unused.append(item)
            elif t["id"] not in recent:
                reusable.append(item)
        reusable.sort(key=lambda x: (x["uses"], -x["score"]))
        return unused, reusable

    def create_mix(self, style_key: str | None = None, progress: Progress = _noop,
                   minutes: int | None = None) -> int:
        """1 sa 20 dk – 3 sa+ uzunluğunda, tek stilde, çok parçalı kesintisiz mix üret.

        minutes verilirse hedef süre odur (ör. /demo için 10 dk)."""
        rng = random.Random()
        recent = [r["style_key"] for r in self.db.query(
            "SELECT style_key FROM videos WHERE kind = 'mix' ORDER BY id DESC LIMIT 5")]
        style = STYLE_BY_KEY[style_key] if style_key else pick_style(
            recent, self.style_performance(), rng, self.disabled_styles())
        lo, hi = sorted((self.db.get_int("mix_min_min"), self.db.get_int("mix_max_min")))
        target = (minutes or rng.randint(lo, hi)) * 60
        tlo, thi = sorted((self.db.get_int("daily_min_sec"), self.db.get_int("daily_max_sec")))
        x = float(self.db.get_setting("mix_crossfade_sec") or MIX_XFADE)

        try:  # render öncesi disk açılsın (5 GB volume)
            pruned = self.prune_library()
            if pruned:
                log.info("Mix öncesi %s eski parça sesi silindi", pruned)
        except Exception as e:  # noqa: BLE001
            log.warning("Kütüphane temizliği başarısız: %s", e)
        unused, reusable = self.library_tracks(style.key)
        fresh: list[dict] = []
        reused: list[dict] = []
        total = 0.0
        for t in unused:
            if total >= target:
                break
            fresh.append(t)
            total += t["duration"] - x
        cap, used_cap = target * self.db.get_int("mix_reuse_pct") / 100, 0.0
        for t in reusable:
            if total >= target:
                break
            if used_cap + t["duration"] > cap:
                continue
            reused.append(t)
            used_cap += t["duration"]
            total += t["duration"] - x

        video_id = self.db.add_video(kind="mix", style_key=style.key, status="building")
        try:
            avg = (tlo + thi) / 2 - x
            est = max(0, math.ceil((target - total) / avg)) if total < target else 0
            progress(f"💕 {style.label} · hedef {media.fmt_long(target)} · "
                     f"hazır {len(fresh) + len(reused)} parça, ~{est} yeni parça üretilecek")
            taken = {t["name"] for t in fresh + reused if t["name"]}
            n = 0
            while total < target:
                need = target - total + x
                if need <= thi:
                    dur = max(tlo, math.ceil(need))
                else:  # son parçaya en az bir tam parça kadar yer bırak
                    dur = rng.randint(tlo, max(tlo, min(thi, int(need - tlo))))
                n += 1
                if n == 1 or n % 5 == 0 or n == est:
                    progress(f"🎵 Parça {n}/~{max(est, n)} üretiliyor ({media.fmt_long(total)} hazır)")
                name = metadata.random_track_name(rng, taken)
                taken.add(name)
                tid = self.db.add_track(style_key=style.key, prompt=build_music_prompt(style, rng), exclusive=1,
                                        name=name)
                self._make_track_audio(tid, dur)
                t = self.db.track(tid)
                fresh.append({"id": tid, "style_key": style.key, "name": name, "duration": t["duration_sec"],
                              "audio_path": t["audio_path"], "score": 0.0, "uses": 0})
                total += t["duration_sec"] - x

            chosen = spread_in(fresh, reused)
            if len(chosen) > 2 and not reused:  # yalnızca yeni parçalar: armonik sıraya diz
                chosen = self._flow(chosen)
            progress(f"🎚 {len(chosen)} parça crossfade ile birleştiriliyor ({media.fmt_long(total)})")
            d = self._dir(f"video_{video_id}")
            vol = self.db.get_int("fire_volume") if self.db.get_setting("fire_volume") else 0
            bed = None
            if vol > 0:
                progress("🔥 Ateş çıtırtısı sesi hazırlanıyor")
                bed = fireplace.ambience_bed()
            paths = [Path(c["audio_path"]) for c in chosen]
            starts = media.crossfade_concat(paths, d / "mix.mp3", xfade=self._fades(paths, x),
                                            bed=bed, bed_volume=vol / 100)
            with self.db.tx() as c:
                for pos, (ch, st) in enumerate(zip(chosen, starts)):
                    c.execute("INSERT INTO compilation_tracks(video_id, track_id, position, start_sec) "
                              "VALUES (?, ?, ?, ?)", (video_id, ch["id"], pos, st))
            progress("🔥 Şömine arka planı seçiliyor" if self.fireplace_on() else "🖼 Görsel hazırlanıyor")
            self._compilation_visuals(video_id, style, rng, render=False)
            progress("✍️ Başlık, açıklama ve parça listesi yazılıyor")
            self._compilation_meta(video_id, style)
            progress("🎬 Uzun video render ediliyor (birkaç dakika sürebilir)")
            self._compilation_render(video_id)
            if self.db.get_setting("make_shorts") == "1":
                progress("📱 Short hazırlanıyor")
                self._make_short(video_id)
            self.db.update_video(video_id, status="pending")
        except Exception as e:
            self.db.update_video(video_id, status="failed", error=str(e)[:1000])
            raise
        return video_id

    def prune_library(self, now: datetime | None = None) -> int:
        """`library_keep_days`'ten eski parça seslerini sil (disk dolmasın). Silinen parça sayısını döndürür."""
        raw = self.db.get_setting("library_keep_days")
        if not raw or int(raw) <= 0:
            return 0
        cutoff = iso((now or utcnow()) - timedelta(days=int(raw)))
        busy = {r["track_id"] for r in self.db.query(
            "SELECT ct.track_id FROM compilation_tracks ct JOIN videos v ON v.id = ct.video_id "
            "WHERE v.status IN ('pending', 'building', 'uploading') UNION "
            "SELECT track_id FROM videos WHERE status IN ('pending', 'building', 'uploading') "
            "AND track_id IS NOT NULL")}
        n = 0
        for t in self.db.query("SELECT id FROM tracks WHERE audio_path IS NOT NULL AND created_at < ?", (cutoff,)):
            if t["id"] in busy:
                continue
            shutil.rmtree(CONFIG.media_dir / f"track_{t['id']}", ignore_errors=True)
            self.db.update_track(t["id"], audio_path=None, image_path=None)
            n += 1
        return n

    # ------------------------------------------------------------------ upload
    def approve(self, video_id: int, progress: Progress = _noop, publish_now: bool = False) -> list[str]:
        """Videoyu (ve varsa Short'unu) YouTube'a yükle. Yüklenen YouTube id'lerini döndürür.

        publish_now: yayın saatini beklemeden hemen herkese açık yükle (Short yine gecikmeyle)."""
        from .youtube import YouTube  # Google kütüphanesi testlerde gerekmesin

        v = self.db.video(video_id)
        children = [c for c in self.db.children(video_id) if c["status"] == "pending" and not c["youtube_id"]]
        if v["status"] == "pending" and v["youtube_id"]:   # eski hatadan kalan: zaten YouTube'da
            self.db.update_video(video_id, status="scheduled")
            v = self.db.video(video_id)
        if v["status"] != "pending" and not children:
            raise ValueError(f"Video #{video_id} onay beklemiyor (durum: {v['status']})")
        items = []
        if v["status"] == "pending":
            publish_at = None if publish_now else self.next_publish_at()
            items.append((v, publish_at))
        else:  # ana video önceden yüklendi, yalnızca Short kaldıysa
            publish_at = parse_iso(v["publish_at"])
        base = max(publish_at or utcnow(), utcnow())
        for child in children:
            items.append((child, base + timedelta(hours=self.db.get_int("short_delay_hours"))))

        yt = None if CONFIG.dry_run else YouTube()
        ids: list[str] = []
        for row, when in items:
            self.db.update_video(row["id"], status="uploading")
            try:
                if not row["youtube_id"] and yt is not None:
                    self.ensure_rendered(row, progress)
                progress(f"⬆️ Yükleniyor: {row['title']}")
                description = row["description"] or ""
                if self.FULL_LINK_TOKEN in description:  # Short: ana videonun linki (az önce yüklendi)
                    pid = self.db.video(row["parent_id"])["youtube_id"] if row["parent_id"] else None
                    if pid and not str(pid).startswith("dryrun"):
                        description = description.replace(self.FULL_LINK_TOKEN, f"https://youtu.be/{pid}")
                    else:
                        description = description.replace(": " + self.FULL_LINK_TOKEN, " on our channel")
                    self.db.update_video(row["id"], description=description)
                if row["youtube_id"]:   # daha önce yüklenmiş (sonraki adımda hata olmuş): ASLA tekrar yükleme
                    yid = row["youtube_id"]
                elif yt is None:
                    yid = f"dryrun-{row['id']}"
                elif (found := self._already_on_channel(yt, row["title"])):
                    yid = found   # önceki denemede yüklenmiş ama kaydedilememiş: tekrar yükleme
                    log.info("#%s zaten kanalda (%s), yeniden yüklenmedi", row["id"], yid)
                else:
                    ai_free = bool(row["ai_free"]) if "ai_free" in row.keys() else False
                    yid = yt.upload(Path(row["video_path"]), row["title"], description, tags_of(row), when,
                                    synthetic=not ai_free)
                # yükleme bitti: kimliği hemen kaydet ki kapak/playlist hatası tekrar yüklemeye yol açmasın
                self.db.update_video(row["id"], youtube_id=yid, status="scheduled" if when else "published",
                                     publish_at=iso(when or utcnow()), error=None)
                if yt is not None:
                    try:
                        if row["thumb_path"]:
                            yt.set_thumbnail(yid, Path(row["thumb_path"]))
                    except Exception as e:  # noqa: BLE001
                        log.warning("Kapak ayarlanamadı (%s): %s", yid, e)
                    try:
                        self._add_to_playlists(yt, row, yid)
                    except Exception as e:  # noqa: BLE001 — ör. YouTube 429 hız sınırı: video yine de yüklendi
                        log.warning("Playlist'e eklenemedi (%s): %s", yid, e)
                    self._localize(yt, row, yid, description)
                    ref = row["ref_video_id"] if "ref_video_id" in row.keys() else None
                    src = self.db.video(ref) if ref else None
                    if src is not None and src["youtube_id"]:
                        try:   # orijinal videonun açıklamasına "devamı" linki
                            yt.append_description(src["youtube_id"],
                                                  f"🎧 Part II (extended version): https://youtu.be/{yid}")
                        except Exception as e:  # noqa: BLE001
                            log.warning("Orijinal videoya link eklenemedi: %s", e)
                ids.append(yid)
                self._cleanup_after_upload(row)
            except Exception as e:
                if not self.db.video(row["id"])["youtube_id"]:
                    self.db.update_video(row["id"], status="pending", error=str(e)[:1000])
                raise
        return ids

    def _localize(self, yt, row, yid: str, description: str) -> bool:
        """Yüklenen videoya 15 dilde başlık/açıklama ekle (ayar: localize=1). Hata yüklemeyi bozmaz."""
        if self.db.get_setting("localize") == "0":
            return False
        try:
            loc = metadata.localize(row["title"] or "", description or row["description"] or "")
            if loc:
                yt.set_localizations(yid, loc)
                self.db.set_setting(f"localized:{yid}", str(len(loc)))
                return True
        except Exception as e:  # noqa: BLE001
            log.warning("Çeviriler eklenemedi (%s): %s", yid, e)
        return False

    def localize_existing(self, progress: Progress = _noop, limit: int = 40) -> int:
        """Daha önce yüklenmiş videolara (çevirisi olmayanlara) çok dilli başlık/açıklama ekle."""
        from .youtube import YouTube
        yt = YouTube()
        rows = [r for r in self.db.query("SELECT * FROM videos WHERE youtube_id IS NOT NULL AND youtube_id NOT LIKE "
                                         "'dryrun%' AND status IN ('scheduled', 'published') ORDER BY id DESC")
                if not self.db.get_setting(f"localized:{r['youtube_id']}")][:limit]
        done = 0
        for k, r in enumerate(rows, 1):
            progress(f"🌍 {k}/{len(rows)} çevriliyor: {(r['title'] or '')[:50]}")
            if self._localize(yt, r, r["youtube_id"], r["description"] or ""):
                done += 1
        return done

    @staticmethod
    def _already_on_channel(yt, title: str) -> str | None:
        try:
            return yt.find_uploaded(title)
        except Exception as e:  # noqa: BLE001 — kontrol yapılamazsa normal yüklemeye devam
            log.warning("Kanal yüklemeleri kontrol edilemedi: %s", e)
            return None

    def duplicate_uploads(self) -> list[dict]:
        """Kanalda aynı başlıkla birden fazla yüklenmiş videolar: en eskisi kalır, fazlalar listelenir."""
        from .youtube import YouTube
        groups: dict[str, list[dict]] = {}
        for u in YouTube().channel_uploads(300):
            groups.setdefault(u["title"].strip(), []).append(u)
        extras = []
        for title, items in groups.items():
            if len(items) > 1:
                keep = min(items, key=lambda u: u["published"])
                for row in self.db.query("SELECT id FROM videos WHERE title = ? AND youtube_id IS NULL", (title,)):
                    self.db.update_video(row["id"], youtube_id=keep["id"], status="scheduled")
                extras += [u for u in items if u["id"] != keep["id"]]
        return extras

    def delete_uploads(self, ids: list[str]) -> int:
        from .youtube import YouTube
        yt, n = YouTube(), 0
        for i in ids:
            try:
                yt.delete(i)
                n += 1
            except Exception as e:  # noqa: BLE001
                log.warning("Video silinemedi (%s): %s", i, e)
        return n

    def _add_to_playlists(self, yt, row, yid: str) -> None:
        prof = profiles.current()
        style_list = STYLE_BY_KEY[row["style_key"]].label + prof.style_playlist_suffix if row["style_key"] else None
        series_list = series_mod.get(row["series"]).playlist if row["series"] else None
        names = {"daily": [series_list, style_list], "compilation": [series_list or prof.long_playlist,
                                                                     prof.long_playlist],
                 "mix": [prof.long_playlist, style_list], "short": []}
        names = {k: list(dict.fromkeys(v)) for k, v in names.items()}  # aynı listeye iki kez ekleme
        for name in names.get(row["kind"], []):
            if not name:
                continue
            key = f"playlist:{name}"
            pid = self.db.get_setting(key)
            if not pid:
                pid = yt.ensure_playlist(name, f"{name} — {profiles.channel_name()}")
                self.db.set_setting(key, pid)
            yt.add_to_playlist(pid, yid)

    def _cleanup_after_upload(self, row) -> None:
        """Yüklenen mp4'leri sil (yer kazanmak için); ses ve görseller derleme için kalır."""
        if row["video_path"]:
            Path(row["video_path"]).unlink(missing_ok=True)
        if row["kind"] == "short":
            shutil.rmtree(CONFIG.media_dir / f"video_{row['id']}", ignore_errors=True)
        if row["kind"] in LONG_KINDS:
            for f in ("preview.mp4", "loop_src.mp4", "fire_bed.wav", "fire_bed.m4a"):
                (CONFIG.media_dir / f"video_{row['id']}" / f).unlink(missing_ok=True)
        if row["kind"] == "daily":
            for f in ("collage.mp4", "collage_v.mp4", "audio.mp3", "preview.mp4"):
                (CONFIG.media_dir / f"video_{row['id']}" / f).unlink(missing_ok=True)
        if row["kind"] in LONG_KINDS:
            (CONFIG.media_dir / f"video_{row['id']}" / "mix.mp3").unlink(missing_ok=True)

    def reject(self, video_id: int) -> None:
        for row in [self.db.video(video_id), *self.db.children(video_id)]:
            self.db.update_video(row["id"], status="rejected")
            if row["video_path"]:
                Path(row["video_path"]).unlink(missing_ok=True)
            if row["kind"] in LONG_KINDS:  # parçalar kütüphanede kalır, büyük mix dosyası silinir
                for f in ("mix.mp3", "loop_src.mp4"):
                    (CONFIG.media_dir / f"video_{row['id']}" / f).unlink(missing_ok=True)

    # ------------------------------------------------------------------ stats
    def refresh_stats(self) -> int:
        if CONFIG.dry_run:
            return 0
        from .youtube import YouTube

        rows = self.db.query("SELECT id, youtube_id, status, publish_at FROM videos "
                             "WHERE youtube_id IS NOT NULL AND status IN ('scheduled', 'published')")
        if not rows:
            return 0
        stats = YouTube().stats([r["youtube_id"] for r in rows])
        now = utcnow()
        for r in rows:
            s = stats.get(r["youtube_id"])
            if not s:
                continue
            status = r["status"]
            pub = parse_iso(r["publish_at"])
            if status == "scheduled" and pub and pub <= now and s["privacy"] == "public":
                status = "published"
            self.db.update_video(r["id"], views=s["views"], likes=s["likes"], privacy=s["privacy"],
                                 status=status, stats_updated_at=iso(now))
        return len(rows)

    def locked_private(self) -> list:
        """Yayın zamanı geçtiği halde hâlâ 'private' olanlar: API denetimi (audit) yapılmamış olabilir."""
        now = utcnow()
        return [r for r in self.db.query(
            "SELECT * FROM videos WHERE status = 'scheduled' AND privacy = 'private' AND youtube_id IS NOT NULL")
            if parse_iso(r["publish_at"]) and parse_iso(r["publish_at"]) < now - timedelta(hours=2)]


def order_for_flow(tracks: list[dict]) -> list[dict]:
    """En popüler parçayla başla, sonra enerji seviyesi en yakın parçayla devam et (yumuşak geçişler)."""
    if len(tracks) <= 2:
        return list(tracks)
    remaining = sorted(tracks, key=lambda x: -x["score"])
    order = [remaining.pop(0)]
    while remaining:
        cur = STYLE_BY_KEY[order[-1]["style_key"]].energy
        nxt = min(remaining, key=lambda x: (abs(STYLE_BY_KEY[x["style_key"]].energy - cur),
                                            x["style_key"] == order[-1]["style_key"], -x["score"]))
        remaining.remove(nxt)
        order.append(nxt)
    return order


def spread_in(base: list[dict], extra: list[dict]) -> list[dict]:
    """`extra` parçalarını `base` içine eşit aralıklarla yerleştir (tekrar kullanılanlar dağılsın)."""
    out = list(base)
    if not extra:
        return out
    step = (len(base) + len(extra)) / (len(extra) + 1)
    for i, e in enumerate(extra, 1):
        out.insert(min(len(out), round(step * i)), e)
    return out
