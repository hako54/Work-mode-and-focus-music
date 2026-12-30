"""Telegram botu: onay akışı, komutlar ve zamanlanmış işler."""
from __future__ import annotations

import asyncio
import html
import os
import random
import re
import secrets
from urllib.parse import parse_qs, urlparse
import shutil
import logging
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Awaitable, Callable
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto, Update
from telegram.constants import ParseMode
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

from . import fireplace, firesound, fx, livestream, media, metadata, paintings, profiles, rainsound, stock, youtube
from .config import CONFIG
from .db import Database, iso, parse_iso, utcnow
from .media import fmt_ts
from .pipeline import LONG_KINDS, Pipeline
from .profiles import SETTING_HELP, default_settings
from .styles import STYLE_BY_KEY, active_styles
from .series import SERIES, find_series
from .themes import EN_LABEL, THEMES, find_theme

log = logging.getLogger(__name__)

# loş, sinematik şömine: gölgeler koyulaşır, ateş parlak ve sıcak kalır, kenarlar hafif kararır
EMBER_GRADE = ("curves=all='0/0 0.18/0.08 0.5/0.42 0.8/0.82 1/1',eq=saturation=1.08:gamma_r=1.03:gamma_b=0.95,"
               "vignette=PI/5")
KIND_TR = {"daily": "Günlük", "short": "Short", "compilation": "Derleme", "mix": "Uzun Mix"}
STATUS_TR = {"pending": "⏳ onay bekliyor", "scheduled": "🗓 zamanlandı", "published": "✅ yayında",
             "rejected": "🗑 reddedildi", "failed": "⚠️ hata", "building": "🔧 hazırlanıyor",
             "uploading": "⬆️ yükleniyor"}

HELP_PRODUCTION = {
    "focus": """<b>🎧 Focus Music Otomasyonu</b>

<b>Üretim</b>
/uret [stil] – şimdi günlük video üret
/derleme – şimdi uzun derleme üret
""",
    "romantic": """<b>💕 Evermore Romance Piano – Komutlar</b>

<i>Otomatik: 3 günde bir ~5 dk parça + Short (💕→☕→😴→🍃 sırayla), 15 günde bir 80–180 dk derleme
(şömine). Yayın 08:00. Her video onayınıza gelir.</i>

<b>🎵 Üretim</b>
/uret [seri] [tema] [sahne|kolaj|kendi|ai|insan] – yeni parça + Short (kredi harcar; takvimi kaydırmaz)
   ör. /uret jazz kafe sahne · /uret uyku yagmur · /uret sonbahar
   kendi = kendi şömine videon · insan = çiftli/kadınlı stok video · ai = yapay zeka görseli (durağan)
/derleme [seri] – en çok dinlenenlerden uzun video (kredisiz)
/benzer &lt;link|başlık&gt; – beğendiğin videonun benzeri (aynı tema ve sahne türü)
/devam &lt;link|başlık&gt; – beğendiğin videonun 1-2 saatlik Part II devamı (kredisiz)
/noel [n] – gerçek karlı Alp/Hallstatt sokaklarıyla 1-2 saatlik Noel videosu (n yeni Noel parçası, varsayılan 3)
/canli baslat | durdur | durum – 7/24 şömine canlı yayını · /canli muzik | sade – müzikli / yalnız çıtırtı · /canli yenile – hemen yeni sahne · /canli somine – yalnız şömine + çıtırtı (loş, sade) · /canli baslik [kasaba|oda|somine] – başlığı ekrandaki sahneye göre şimdi güncelle
/oda [n] – yapay zeka ile kar yağan pencereli şömineli oda sahneleri (kar pencerede yağar, ateş titrer)
/cevir – yüklenmiş videolara 15 dilde başlık/açıklama ekle (yenilere otomatik)
/somine [muzik|karanlik] [dk] (karanlik: 6 saate kadar loş, yalnız ateş) – 2-3 saatlik şömine videosu (gerçek şömine + çıtırtı) · /somine ornek
/noel sokak | oda – 1) süslü evler, karlı sokaklar  2) şömineli süslü oda, dışarıda kar
/noel ornek [oda|sokak] – iki seçeneğin örnek videoları
/tablo uret [n] – yapay zeka ile yeni Noel kasabası tabloları · /tablo &lt;resim linki&gt; – tablo ekle (kar yağar, ışıklar pırıldar) · /tablo liste · /tablo sil &lt;ad&gt;
/yogun [gün] – o kadar gün günde 2 video (önce hazır parçalar) · /yogun kapat
/kapakornek [tema] [seri] – örnek kapaklar (çift/kadın fotoğraflı, kredisiz)
/mix [dk] – tamamı yeni parçalardan uzun mix (çok kredi harcar)

<b>🎧 Parçalar</b>
/parcalar – kullanılmamış parçaları dinle → Video yap / Sil (kredisiz)
/kullanilan – yayınlananlar, en çok izlenenden aza
/dinle &lt;#no&gt; – bir parçayı tekrar dinle

<b>🗂 Seçenekler</b>
/seriler · /temalar · /stiller · /stil &lt;anahtar&gt; ac|kapat

<b>🔥 Arka plan (şömine)</b>
Bota video/fotoğraf gönder (en fazla 20 MB)
/video &lt;link&gt; [link2 …] – 4K/büyük videoları Drive/Dropbox linkiyle ekle
/arkaplan · /arkaplan sil &lt;ad&gt; · /arkaplan yenile [1.25] – yeniden işle + önizleme
/youtube – YouTube bağlantısı düştüyse yeniden bağla
/kopyalar – kanalda iki kez yüklenen videoları bul ve sil
/hepsiniyukle – onay bekleyen tüm videoları yükle (cevap verilmezse 6 saat sonra kendiliğinden yüklenir)
/yagmursesi – kullanılan yağmur sesini dinlet · /yagmursesi ara – gerçek kayıtları dinle, seç
/atessesi – kullanılan ateş sesini dinlet · /atessesi ara – gerçek kayıtları dinle, seç · /atessesi sifirla
   Kendi ateş sesinizi kullanmak için bota ses dosyası gönderin (en az 15 sn)

<b>✅ Onay</b>
Kartta: ✅ Onayla (08:00) · ⚡ Hemen yayınla · ❌ Reddet · 🎵 Müzik / 🖼 Görsel / ✏️ Metin yenile
""",
}

HELP_COMMON = """/bekleyenler – onay bekleyenleri tekrar göster
/onayla &lt;id&gt; · /reddet &lt;id&gt;
/baslik &lt;id&gt; &lt;yeni başlık&gt; – başlığı elle değiştir

<b>Durum</b>
/durum – genel durum ve sıradaki işler
/istatistik – kanal ve video istatistikleri
/log – son log satırları
/test – API bağlantılarını kontrol et

<b>Ayarlar</b>
/ayar – ayarları göster · /ayar &lt;anahtar&gt; &lt;değer&gt;
/stiller – stiller ve performansları · /stil &lt;anahtar&gt; ac|kapat
/duraklat · /devam – otomasyonu durdur / sürdür"""


def help_text() -> str:
    return HELP_PRODUCTION[profiles.current().key] + HELP_COMMON


class Bot:
    def __init__(self, db: Database):
        self.db = db
        self.pipe = Pipeline(db)
        self.tz = ZoneInfo(CONFIG.timezone)
        self.busy = asyncio.Lock()
        self.live = livestream.LiveStream()
        # concurrent_updates: uzun süren bir komut (ör. /arkaplan yenile) diğer komutları bekletmesin;
        # ağır işler yine self.busy kilidiyle sırayla çalışır.
        self.app = (Application.builder().token(CONFIG.telegram_token).post_init(self._post_init)
                    .concurrent_updates(True).build())
        self.loop: asyncio.AbstractEventLoop | None = None
        self._register()

    # ------------------------------------------------------------------ setup
    def _register(self) -> None:
        admin = filters.User(user_id=list(CONFIG.admin_ids)) if CONFIG.admin_ids else filters.User(user_id=[])
        cmds: dict[str, Callable[[Update, ContextTypes.DEFAULT_TYPE], Awaitable[None]]] = {
            "start": self.cmd_help, "yardim": self.cmd_help, "help": self.cmd_help,
            "durum": self.cmd_status, "uret": self.cmd_generate, "derleme": self.cmd_compilation,
            "bekleyenler": self.cmd_pending, "onayla": self.cmd_approve, "reddet": self.cmd_reject,
            "baslik": self.cmd_title, "istatistik": self.cmd_stats, "log": self.cmd_log, "test": self.cmd_test,
            "ayar": self.cmd_settings, "stiller": self.cmd_styles, "stil": self.cmd_style_toggle,
            "duraklat": self.cmd_pause, "devam": self.cmd_resume, "kutuphane": self.cmd_library,
            "demo": self.cmd_generate, "mix": self.cmd_demo, "parcalar": self.cmd_tracks, "temalar": self.cmd_themes,
            "kullanilan": self.cmd_used, "dinle": self.cmd_listen, "seriler": self.cmd_series,
            "video": self.cmd_video_link, "yogun": self.cmd_boost,
            "kapakornek": self.cmd_cover_examples, "arkaplan": self.cmd_backgrounds, "atessesi": self.cmd_fire_sound, "yagmursesi": self.cmd_rain_sound, "youtube": self.cmd_youtube, "hepsiniyukle": self.cmd_upload_all, "kopyalar": self.cmd_duplicates, "benzer": self.cmd_similar, "canli": self.cmd_live, "oda": self.cmd_rooms, "cevir": self.cmd_localize, "somine": self.cmd_fireplace, "tablo": self.cmd_painting, "noel": self.cmd_christmas, "devam": self.cmd_continuation,
        }
        for name, fn in cmds.items():
            self.app.add_handler(CommandHandler(name, fn, filters=admin))
        self._cmds = cmds
        # Kopyala-yapıştırla "kod" biçiminde gelen komutlarda Telegram /komut'u işaretlemez;
        # bunları metinden çözüp aynı komuta yönlendir.
        self.app.add_handler(MessageHandler(admin & filters.TEXT & filters.Regex(r"^\s*/[A-Za-z_]+")
                                            & ~filters.COMMAND, self.on_text_command))
        media_filter = (filters.VIDEO | filters.PHOTO | filters.ANIMATION | filters.Document.VIDEO
                        | filters.Document.IMAGE)
        self.app.add_handler(MessageHandler(admin & media_filter, self.on_media))
        sound_filter = filters.AUDIO | filters.VOICE | filters.Document.AUDIO
        self.app.add_handler(MessageHandler(admin & sound_filter, self.on_fire_sound))
        self.app.add_handler(CallbackQueryHandler(self.on_button))
        # Yetkisiz kullanıcıya kendi ID'sini söyle (ilk kurulum için).
        self.app.add_handler(CommandHandler("start", self.cmd_whoami, filters=~admin))
        self.app.add_handler(MessageHandler(filters.ALL, self._log_update), group=-1)
        self.app.add_handler(CallbackQueryHandler(self._log_update), group=-1)
        self.app.add_error_handler(self.on_error)

    async def on_text_command(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """Biçimlendirilmiş (kod/kalın) metin olarak gelen '/komut arg…' mesajlarını çalıştır."""
        words = update.message.text.split()
        name = words[0].lstrip("/").split("@")[0].lower()
        fn = self._cmds.get(name)
        if not fn:
            await update.message.reply_text(f"Bilinmeyen komut: /{name} · /yardim")
            return
        log.info("Biçimli metinden komut çözüldü: /%s", name)
        ctx.args = words[1:]
        await fn(update, ctx)

    async def _log_update(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """Gelen her mesaj/düğme loglanır (komut bota ulaştı mı, Railway loglarından görülebilsin)."""
        if update.callback_query:
            log.info("Düğme: %s (kullanıcı %s)", update.callback_query.data, update.effective_user.id)
        elif update.message:
            kind = "metin" if update.message.text else "medya"
            log.info("Mesaj (%s): %s (kullanıcı %s)", kind, (update.message.text or "")[:120],
                     update.effective_user.id if update.effective_user else "?")

    async def on_error(self, update: object, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        log.error("Telegram işleyici hatası", exc_info=ctx.error)

    async def _post_init(self, app: Application) -> None:
        self.loop = asyncio.get_running_loop()
        self._recover()
        self.schedule_jobs()
        await self._start_web()
        if self.db.get_setting("live_on") == "1" and livestream.key_problem(livestream.stream_key()):
            self.db.set_setting("live_on", "0")
            await self.notify("🔑 Canlı yayın başlatılamadı: " + livestream.key_problem(livestream.stream_key()))
        if self.db.get_setting("live_on") == "1":   # yeniden başlatmada canlı yayın kaldığı yerden sürer
            try:
                v, a = self.db.get_setting("live_video"), self.db.get_setting("live_audio")
                if v and Path(v).exists():
                    self.live.start(Path(v), Path(a) if a and Path(a).exists() else None)
            except Exception as e:  # noqa: BLE001
                log.warning("Canlı yayın sürdürülemedi: %s", e)
        asyncio.create_task(self._announce_paintings())
        if self.db.get_setting("fire_hd_samples") != "4k2":
            asyncio.create_task(self._send_fire_samples(first_time=True))
        if self.db.get_setting("xmas_samples_v2") != "1":
            asyncio.create_task(self._send_christmas_samples(first_time=True))
        await self.notify(f"🤖 Bot başladı ({profiles.current().key} · {html.escape(profiles.channel_name())}). " + ("(DRY_RUN: YouTube'a yükleme yapılmayacak)" if CONFIG.dry_run else "")
                          + "\n/yardim ile komutları görebilirsiniz.")

    def _recover(self) -> None:
        """Yeniden başlatmada yarım kalan işleri düzelt."""
        for r in self.db.query("SELECT id, status FROM videos WHERE status IN ('building', 'uploading')"):
            self.db.update_video(r["id"], status="failed" if r["status"] == "building" else "pending",
                                 error="Servis yeniden başladı, iş yarıda kaldı")

    def schedule_jobs(self) -> None:
        jq = self.app.job_queue
        for job in jq.jobs():
            job.schedule_removal()
        gh, gm = (int(x) for x in self.db.get_setting("generate_time").split(":"))
        gen = time(gh, gm, tzinfo=self.tz)
        comp = (datetime.combine(datetime.now(self.tz).date(), gen) + timedelta(minutes=30)).timetz()
        if profiles.current().main_kind == "mix":
            jq.run_daily(self.job_mix, gen, name="mix")
            jq.run_daily(self.job_prune, time(4, 0, tzinfo=self.tz), name="prune")
        else:
            jq.run_daily(self.job_daily, gen, name="daily", data=0)
            if self.pipe.boost_active():  # /yogun: günde 2 üretim (ör. 09:00 ve 16:00)
                times = self.pipe._times(self.db.get_setting("boost_generate_times")) or [time(16, 0)]
                for n, t in enumerate(t for t in times if (t.hour, t.minute) != (gh, gm)):
                    jq.run_daily(self.job_daily, time(t.hour, t.minute, tzinfo=self.tz), name=f"daily_{n + 2}",
                                 data=n + 1)
            jq.run_daily(self.job_compilation, comp, name="compilation")
            if datetime.now(self.tz).time() > comp.replace(tzinfo=None):  # bugünkü uzun video kaçtıysa (hata/yeniden başlatma) telafi
                jq.run_once(self.job_compilation, 180, name="compilation_catchup")
            jq.run_daily(self.job_reschedule, time(0, 5, tzinfo=self.tz), name="reschedule")
        jq.run_repeating(self.job_stats, interval=6 * 3600, first=120, name="stats")
        jq.run_repeating(self.job_reminders, interval=1800, first=300, name="reminders")
        jq.run_daily(self.job_weekly, time(10, 0, tzinfo=self.tz), days=(1,), name="weekly")
        jq.run_daily(self.job_ember, time(13, 10, tzinfo=self.tz), name="ember")
        hours = float(self.db.get_setting("live_rotate_hours") or 3)
        if hours > 0:
            jq.run_repeating(self.job_live_rotate, interval=hours * 3600, first=hours * 3600, name="live_rotate")

    # ------------------------------------------------------------------ helpers
    async def notify(self, text: str, **kw) -> None:
        for uid in CONFIG.admin_ids:
            try:
                await self.app.bot.send_message(uid, text, parse_mode=ParseMode.HTML, **kw)
            except Exception as e:  # noqa: BLE001
                if "parse entities" in str(e):  # mesajda < > gibi karakter: biçimsiz olarak yine de gönder
                    try:
                        await self.app.bot.send_message(uid, re.sub(r"<[^>]{0,20}>", "", text), **kw)
                        continue
                    except Exception as e2:  # noqa: BLE001
                        e = e2
                log.warning("Telegram mesajı gönderilemedi (%s): %s", uid, e)

    def notify_threadsafe(self, text: str) -> None:
        if self.loop:
            asyncio.run_coroutine_threadsafe(self.notify(html.escape(text)), self.loop)

    async def run_heavy(self, label: str, fn: Callable, *args):
        """Ağır işi ayrı thread'de, tek seferde bir tane olacak şekilde çalıştır."""
        if self.busy.locked():
            await self.notify(f"⏳ Başka bir iş sürüyor; <i>{html.escape(label)}</i> sıraya alındı.")
        async with self.busy:
            return await asyncio.to_thread(fn, *args, self.notify_threadsafe)

    def local(self, value: str | None) -> str:
        dt = parse_iso(value)
        return dt.astimezone(self.tz).strftime("%d.%m %H:%M") if dt else "-"

    def paused(self) -> bool:
        return self.db.get_setting("paused") == "1"

    # ------------------------------------------------------------------ approval card
    def _keyboard(self, vid: int, kind: str) -> InlineKeyboardMarkup:
        when = self.pipe.next_publish_at()
        rows = [[InlineKeyboardButton("✅ Onayla" + (f" ({when.astimezone(self.tz):%H:%M})" if when else ""),
                                      callback_data=f"ap:{vid}"),
                 InlineKeyboardButton("⚡ Hemen yayınla", callback_data=f"an:{vid}"),
                 InlineKeyboardButton("❌ Reddet", callback_data=f"rj:{vid}")]]
        regen = [InlineKeyboardButton("🖼 Görsel", callback_data=f"ri:{vid}"),
                 InlineKeyboardButton("✏️ Metin", callback_data=f"rt:{vid}")]
        if kind not in LONG_KINDS:
            regen.insert(0, InlineKeyboardButton("🎵 Müzik", callback_data=f"rm:{vid}"))
        rows.append(regen)
        rows.append([InlineKeyboardButton("🖼 Kapak seç", callback_data=f"tc:{vid}")])
        return InlineKeyboardMarkup(rows)

    async def send_card(self, vid: int) -> None:
        v = self.db.video(vid)
        style = STYLE_BY_KEY.get(v["style_key"] or "")
        dur = 0.0
        if v["track_id"]:
            dur = self.db.track(v["track_id"])["duration_sec"] or 0
        elif v["preview_path"]:
            dur = self._comp_duration(vid)
        pub = self.pipe.next_publish_at()
        if pub:
            local_pub = pub.astimezone(self.tz)
            day = "bugün" if local_pub.date() == datetime.now(self.tz).date() else "yarın"
            when = f"{day} {local_pub:%H:%M}"
        else:
            when = "onaylanınca hemen"
        shorts = [c for c in self.db.children(vid) if c["status"] == "pending"]
        desc = (v["description"] or "")[:420]
        caption = (
            f"🆕 <b>#{vid} · {KIND_TR[v['kind']]}</b> · {html.escape(style.label if style else '')}\n"
            f"<b>{html.escape(v['title'] or '')}</b>\n"
            f"⏱ {fmt_ts(dur)} · 📅 Yayın: {when}" + (" · 📱 + Short" if shorts else "") +
            f"\n\n{html.escape(desc)}"
        )[:1020]
        for uid in CONFIG.admin_ids:
            if v["thumb_path"] and Path(v["thumb_path"]).exists():
                with open(v["thumb_path"], "rb") as f:
                    await self.app.bot.send_photo(uid, f, caption=caption, parse_mode=ParseMode.HTML)
            else:
                await self.app.bot.send_message(uid, caption, parse_mode=ParseMode.HTML)
            for path, caption_v in await self._video_previews(v, shorts):  # görüntüyü görmeden karar verilmesin
                with open(path, "rb") as f:
                    await self.app.bot.send_video(uid, f, caption=caption_v, supports_streaming=True,
                                                  read_timeout=120, write_timeout=120)
            if v["preview_path"] and Path(v["preview_path"]).exists():
                with open(v["preview_path"], "rb") as f:
                    await self.app.bot.send_audio(uid, f, title=v["title"] or "preview", performer=profiles.channel_name(),
                                                  read_timeout=120, write_timeout=120)
            await self.app.bot.send_message(uid, f"#{vid} için karar:", reply_markup=self._keyboard(vid, v["kind"]))

    async def send_thumb_choices(self, vid: int) -> None:
        """Kapak adaylarını (0 = videodan sahne, 1-3 = çift/kadın fotoğrafları) albüm olarak gönder + seçim düğmeleri."""
        opts = self.pipe.thumb_options(vid)
        if not opts:
            await self.notify(f"#{vid} için kapak adayı yok.")
            return
        current = (self.db.video(vid)["thumb_path"] or "")
        labels = {0: "Sahne"}
        entries = []
        for p in opts:
            n = int(p.stem.split("_")[1])
            mark = " ✅ şu an" if str(p) == current else ""
            entries.append((p, f"{n} · {labels.get(n, 'Aday ' + str(n))}{mark}"))
        kb = InlineKeyboardMarkup([[InlineKeyboardButton(labels.get(int(p.stem.split('_')[1]),
                                                                    f"Aday {p.stem.split('_')[1]}"),
                                                         callback_data=f"ts:{vid}:{p.stem.split('_')[1]}")
                                    for p in opts]])
        for uid in CONFIG.admin_ids:
            handles = [open(p, "rb") for p, _ in entries]
            try:
                await self.app.bot.send_media_group(uid, [InputMediaPhoto(h, caption=c) for h, (_, c) in
                                                          zip(handles, entries)], read_timeout=120, write_timeout=120)
            finally:
                for h in handles:
                    h.close()
            await self.app.bot.send_message(uid, f"#{vid} için kapak seçin "
                                                 "(YouTube Studio'da 'Test & Compare' ile de deneyebilirsiniz):",
                                            reply_markup=kb)

    async def cmd_cover_examples(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """/kapakornek [tema] [seri]: video üretmeden, kredi harcamadan örnek kapaklar."""
        from . import stock, visuals
        from .themes import THEME_BY_KEY, people_queries
        theme = next((find_theme(a) for a in ctx.args if find_theme(a)), None)
        ser = next((find_series(a) for a in ctx.args if find_series(a)), None)
        if not stock.available():
            await update.message.reply_text("PEXELS_API_KEY yok; kapak fotoğrafı aranamıyor.")
            return
        theme = theme or THEME_BY_KEY["fireplace"]
        await update.message.reply_text(f"🔎 {theme.emoji} {theme.label}" + (f" · {ser.emoji} {ser.label}" if ser else "")
                                        + " için örnek kapaklar hazırlanıyor…")
        work = fireplace.cache_dir() / "thumb_examples"
        shutil.rmtree(work, ignore_errors=True)

        def build(progress):
            import random as _r
            items = stock.fetch_photos(people_queries(theme.key, ser.key if ser else None), work, set(), _r.Random())
            head = {"jazz": "COZY JAZZ", "sleep": "DEEP SLEEP", "relax": "RELAX"}.get(ser.key if ser else "",
                                                                                     "LOVE BY THE FIRE")
            return [visuals.make_thumbnail(it.path, work / f"ex_{n}.jpg", head, EN_LABEL[theme.key].upper())
                    for n, it in enumerate(items, 1)]
        try:
            paths = await self.run_heavy("örnek kapak", build)
            if not paths:
                await update.message.reply_text("Uygun fotoğraf bulunamadı; başka bir tema deneyin (/temalar).")
                return
            handles = [open(p, "rb") for p in paths]
            try:
                await update.message.reply_media_group([InputMediaPhoto(h, caption=f"Örnek {n}")
                                                        for n, h in enumerate(handles, 1)])
            finally:
                for h in handles:
                    h.close()
        finally:
            shutil.rmtree(work, ignore_errors=True)

    async def _video_previews(self, v, shorts) -> list[tuple[Path, str]]:
        """Ana video (~20 sn) ve Short (~15 sn) için küçük önizlemeler; hata olursa kart yine gider."""
        out = []
        jobs = []
        if v["video_path"] and Path(v["video_path"]).exists():
            start = 8.0 if v["kind"] == "daily" else 30.0
            jobs.append((Path(v["video_path"]), start, 20.0, 480, "🎬 Görüntü önizlemesi (20 sn)"))
        for c in shorts[:1]:
            if c["video_path"] and Path(c["video_path"]).exists():
                jobs.append((Path(c["video_path"]), 0.0, 15.0, 640, "📱 Short önizlemesi (15 sn)"))
        for src, start, secs, height, label in jobs:
            try:
                p = await asyncio.to_thread(media.make_video_preview, src, src.parent / "preview.mp4",
                                            start, secs, height)
                out.append((p, label))
            except Exception as e:  # noqa: BLE001
                log.warning("Video önizlemesi hazırlanamadı (%s): %s", src, e)
        return out

    def _comp_duration(self, vid: int) -> float:
        rows = self.db.query("SELECT ct.start_sec, t.duration_sec FROM compilation_tracks ct JOIN tracks t "
                             "ON t.id = ct.track_id WHERE ct.video_id = ? ORDER BY ct.position DESC LIMIT 1", (vid,))
        return (rows[0]["start_sec"] + rows[0]["duration_sec"]) if rows else 0.0

    # ------------------------------------------------------------------ actions
    async def do_generate(self, style_key: str | None = None, theme_key: str | None = None,
                          auto: bool = False, visual: str | None = None, series_key: str | None = None) -> None:
        try:
            def work(key, progress):
                return self.pipe.create_daily(key, progress, theme_key=theme_key, auto=auto, visual=visual,
                                              series_key=series_key)
            vid = await self.run_heavy("günlük video", work, style_key)
            await self.send_card(vid)
        except Exception as e:  # noqa: BLE001
            log.exception("Günlük üretim hatası")
            await self.notify(f"⚠️ Günlük video üretilemedi:\n<code>{html.escape(str(e)[:800])}</code>")

    async def do_mix(self, style_key: str | None = None, minutes: int | None = None) -> None:
        try:
            def work(key, progress):
                return self.pipe.create_mix(key, progress, minutes)
            vid = await self.run_heavy("deneme mix" if minutes else "uzun mix", work, style_key)
            await self.send_card(vid)
        except Exception as e:  # noqa: BLE001
            log.exception("Mix üretim hatası")
            await self.notify(f"⚠️ Uzun mix üretilemedi:\n<code>{html.escape(str(e)[:800])}</code>\n"
                              "Üretilen parçalar kütüphanede kaldı; bir sonraki /uret onları kullanır.")

    async def _announce_paintings(self) -> None:
        """Repoya yeni tablo eklendiyse: her biri için kar + pırıltı önizlemesini Telegram'a bir kez gönder."""
        names = ",".join(p.name for p in paintings.bundled())
        if not names or self.db.get_setting("paintings_announced") == names:
            return
        await asyncio.sleep(30)  # bot açılışı otursun
        try:
            await self.notify(f"🎄 {len(paintings.bundled())} yeni Noel tablosu eklendi; kar + pırıltı örnekleri "
                              "hazırlanıyor (birkaç dk)…")
            for img in paintings.bundled():
                loop = await self.run_heavy("tablo örneği", lambda progress, i=img: paintings.loop_for(i, (1920, 1080)))
                prev = await asyncio.to_thread(media.make_video_preview, loop, loop.with_name("preview_" + loop.name),
                                               0.0, 20.0, 720)
                for uid in CONFIG.admin_ids:
                    with open(prev, "rb") as fh:
                        await self.app.bot.send_video(uid, fh, caption=f"🎨 {img.stem.replace('_', ' ').title()}",
                                                      read_timeout=120, write_timeout=120)
            short = await self.run_heavy("Short örneği",
                                         lambda progress: paintings.loop_for(paintings.bundled()[0], (1080, 1920)))
            sprev = await asyncio.to_thread(media.make_video_preview, short, short.with_name("preview_" + short.name),
                                            0.0, 15.0, 1280)
            for uid in CONFIG.admin_ids:
                with open(sprev, "rb") as fh:
                    await self.app.bot.send_video(uid, fh, caption="📱 Dikey (Shorts) örneği",
                                                  read_timeout=120, write_timeout=120)
            self.db.set_setting("paintings_announced", names)
            await self.notify("✅ Tablolar hazır. Noel uzun videosu için /noel yazın (yalnız kütüphaneden: /noel 0).")
        except Exception as e:  # noqa: BLE001
            log.warning("Tablo örnekleri gönderilemedi: %s", e)

    async def _send_christmas_samples(self, first_time: bool = False, variants: tuple[str, ...] = ("street", "room")
                                      ) -> None:
        """Gerçek Noel örnekleri: 1) süslü evler ve karlı sokaklar  2) şömineli süslü oda, dışarıda kar."""
        if first_time:
            await asyncio.sleep(60)
        if not stock.available():
            await self.notify("⚠️ Pexels anahtarı olmadan gerçek çekim örneği alınamıyor.")
            return
        from .themes import XMAS_LABEL
        try:
            await self.notify("🎄 Noel örnekleri hazırlanıyor: her seçenekten aynı çekimden, birbirinin devamı "
                              "çekimler (kış + ışıklar; yaz çekimleri elenir)…")
            dest = fireplace.cache_dir() / "xmas_samples"
            for k, var in enumerate(variants, 1):
                f = await self.run_heavy("Noel örneği", lambda progress, v=var: self.pipe.christmas_samples(dest, v))
                if f is None:
                    await self.notify(f"😕 {k}. seçenek ({XMAS_LABEL[var]}) için uygun çekim bulunamadı.")
                    continue
                for uid in CONFIG.admin_ids:
                    with open(f, "rb") as fh:
                        await self.app.bot.send_video(
                            uid, fh, caption=f"🎬 {k}. seçenek: {XMAS_LABEL[var]}"
                            + (" — /noel sokak" if var == "street" else " — /noel oda"),
                            read_timeout=120, write_timeout=120)
                f.unlink(missing_ok=True)
            self.db.set_setting("xmas_samples_v2", "1")
            await self.notify("Uzun video: /noel sokak ya da /noel oda (yazmazsanız sırayla). Başka örnek: "
                              "/noel ornek · yalnız oda örneği: /noel ornek oda")
        except Exception as e:  # noqa: BLE001
            log.warning("Noel örnekleri gönderilemedi: %s", e)
            await self.notify(f"⚠️ Örnekler hazırlanamadı: {html.escape(str(e)[:300])}")

    async def _add_painting_file(self, msg, room: bool = False) -> None:
        f = msg.photo[-1] if msg.photo else msg.document
        tmp = fireplace.cache_dir() / f"painting_{f.file_unique_id}.img"
        try:
            await (await f.get_file()).download_to_drive(tmp)
            img = await asyncio.to_thread(paintings.add_file, tmp, "room" if room else "tablo")
            await self._painting_preview(msg, img)
        except Exception as e:  # noqa: BLE001
            await msg.reply_text(f"⚠️ Tablo eklenemedi: {str(e)[:300]}")
        finally:
            tmp.unlink(missing_ok=True)

    async def _painting_preview(self, msg, img) -> None:
        await msg.reply_text("🎨 Tablo eklendi; kar + pırıltı animasyonu hazırlanıyor (~1-2 dk)…")
        loop = await self.run_heavy("tablo animasyonu", lambda progress: paintings.loop_for(img, (1920, 1080)))
        prev = await asyncio.to_thread(media.make_video_preview, loop, loop.with_name("preview_" + loop.name), 0.0,
                                       15.0, 540)
        with open(prev, "rb") as fh:
            await msg.reply_video(fh, caption=f"✅ {img.name} · toplam {len(paintings.paintings())} tablo\n"
                                              "Noel temalı videolarda ve /noel uzun videosunda kullanılacak.",
                                  read_timeout=120, write_timeout=120)

    async def cmd_painting(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """/tablo <resim linki> ekle · /tablo liste · /tablo sil <ad>"""
        args = ctx.args or []
        if args and args[0].lower() in ("sil", "kaldir", "kaldır") and len(args) > 1:
            ok = paintings.remove(args[1])
            await update.message.reply_text("🗑 Silindi." if ok else "Bu adda tablo yok (/tablo liste).")
            return
        if args and args[0].lower() in ("uret", "üret", "ciz", "çiz"):
            if not CONFIG.stability_api_key:
                await update.message.reply_text("⚠️ Railway'e STABILITY_API_KEY eklenmeli (platform.stability.ai).")
                return
            n = int(args[1]) if len(args) > 1 and args[1].isdigit() else 4
            start = len(paintings.paintings())
            imgs = []
            for i in range(max(1, min(n, 8))):
                img = await asyncio.to_thread(paintings.make_street, start + i, random.randint(1, 2**31))
                if img:
                    imgs.append(img)
            for img in imgs:
                await self._painting_preview(update.message, img)
            return
        if not args or args[0].lower() in ("liste", "list"):
            items = paintings.paintings()
            lines = "\n".join(f"• {p.name}" for p in items) or "—"
            await update.message.reply_text(
                f"🎨 Tablolar ({len(items)}):\n{lines}\n\nEklemek: /tablo <resim linki> ya da bota 'tablo' "
                "açıklamalı fotoğraf gönderin. Silmek: /tablo sil <ad>")
            return
        await update.message.reply_text("⬇️ Resim indiriliyor…")
        try:
            imgs = [await asyncio.to_thread(paintings.add_from_url, a) for a in args if a.startswith("http")]
        except Exception as e:  # noqa: BLE001
            await update.message.reply_text(f"⚠️ Resim alınamadı: {str(e)[:300]}")
            return
        for img in imgs:
            await self._painting_preview(update.message, img)

    async def cmd_christmas(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """/noel [yeni parça sayısı]: Noel tablolarıyla 1-2 saatlik uzun video (varsayılan 3 yeni Noel parçası)."""
        args = [a.lower() for a in (ctx.args or [])]
        variant = "room" if any(a in ("oda", "ic", "iç", "room", "sömine", "şömine") for a in args) else (
            "street" if any(a in ("sokak", "dis", "dış", "street", "ev", "evler") for a in args) else None)
        if args and args[0] in ("ornek", "örnek", "sample"):
            asyncio.create_task(self._send_christmas_samples(variants=(variant,) if variant else ("street", "room")))
            return
        nums = [a for a in args if a.isdigit()]
        n = int(nums[0]) if nums else 3
        n = min(n, 8)
        note = ""
        if n and CONFIG.elevenlabs_api_key and not CONFIG.dry_run:
            try:
                left, _ = await asyncio.to_thread(elevenlabs_credits)
                if left < int(self.db.get_setting("credit_reserve") or 0) + 6000 * n:
                    note, n = f" (ElevenLabs kredisi az: {left:,}; yeni parça üretilmeden kütüphaneden)", 0
            except Exception:  # noqa: BLE001
                pass
        await update.message.reply_text(
            f"🎄 Noel uzun videosu hazırlanıyor: {n} yeni Noel parçası + kütüphanedeki kış/şömine/kafe parçaları, "
            f"tablolar 10-15 dk'da bir değişir{note}. 20-60 dk sürebilir.")

        async def run() -> None:
            try:
                vid = await self.run_heavy("Noel videosu",
                                           lambda progress: self.pipe.create_christmas(progress, n, variant))
                await self.send_card(vid)
            except Exception as e:  # noqa: BLE001
                log.exception("Noel videosu hatası")
                await self.notify(f"⚠️ Noel videosu üretilemedi:\n<code>{html.escape(str(e)[:800])}</code>")
        asyncio.create_task(run())

    async def cmd_fireplace(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """/somine [muzik] [dk]: 2-3 saatlik yakın plan şömine videosu · /somine ornek: örnekler."""
        args = [a.lower() for a in (ctx.args or [])]
        if args and args[0] in ("ornek", "örnek", "sample"):
            asyncio.create_task(self._send_fire_samples())
            return
        if args and args[0] in ("sifirla", "sıfırla", "reset"):
            self.db.set_setting("fire_hd_choice", "")
            await update.message.reply_text("🔄 Seçili şömine kaldırıldı; bot her videoda en uygununu kendisi seçer.")
            return
        music = any(a in ("muzik", "müzik", "music", "muzikli", "müzikli") for a in args)
        ember = any(a in ("karanlik", "karanlık", "sade", "los", "loş", "uyku") for a in args)
        nums = [int(a) for a in args if a.isdigit()]
        minutes = max(30, min(360 if ember else 240, nums[0])) if nums else (
            self.db.get_int("ember_minutes") if ember else None)
        await update.message.reply_text(
            "🔥 Şömine videosu hazırlanıyor: şöminenin kendisi görünen doğal gerçek çekimler, gerçek çıtırtı sesi"
            + (", altında yumuşak müzik" if music else ", müziksiz") + ". 20-60 dk sürebilir.")

        async def run() -> None:
            try:
                vid = await self.run_heavy("şömine videosu", lambda progress: self.pipe.create_fireplace_long(
                    progress, with_music=music, minutes=minutes, ember=ember))
                await self.send_card(vid)
            except Exception as e:  # noqa: BLE001
                log.exception("Şömine videosu hatası")
                await self.notify(f"⚠️ Şömine videosu üretilemedi:\n<code>{html.escape(str(e)[:800])}</code>")
        asyncio.create_task(run())

    async def _send_fire_samples(self, first_time: bool = False) -> None:
        if first_time:
            await asyncio.sleep(90)
        if not stock.available():
            return
        try:
            await self.notify("🔥 4K şömine örnekleri hazırlanıyor: sabit kamera, sıcak ışık, ateşi gerçekten yanan "
                              "çekimler; mümkünse çekimin kendi çıtırtı sesiyle (görüntüyle birebir)…")
            dest = fireplace.cache_dir() / "fire_samples"
            items = await self.run_heavy("şömine örnekleri", lambda progress: self.pipe.fire_samples(dest))
            if not items:
                await self.notify("😕 Uygun şömine çekimi bulunamadı; tekrar: /somine ornek")
                return
            for it in items:
                k = it["k"]
                cap = (f"🔥 Şömine {k} ({'gerçek 4K' if it.get('uhd') else '1080p, 4K bulunamadı'}) — " + ("çekimin kendi sesi (senkron)" if it["own_audio"]
                                              else "eklenen gerçek çıtırtı sesi"))
                kb = InlineKeyboardMarkup([[InlineKeyboardButton(f"✅ Şömine {k}'i kullan", callback_data=f"fh:{k}")]])
                for uid in CONFIG.admin_ids:
                    with open(it["file"], "rb") as fh:
                        await self.app.bot.send_video(uid, fh, caption=cap, reply_markup=kb,
                                                      read_timeout=120, write_timeout=120)
                it["file"].unlink(missing_ok=True)
            self.db.set_setting("fire_hd_samples", "4k2")
            await self.notify("Beğendiğiniz şömineyi düğmeyle seçin; sıradaki videonun tamamı o şömineyle "
                              "olur: /somine (müziksiz) · /somine muzik · başka örnekler: /somine ornek")
        except Exception as e:  # noqa: BLE001
            log.warning("Şömine örnekleri gönderilemedi: %s", e)
            await self.notify(f"⚠️ Şömine örnekleri hazırlanamadı: {html.escape(str(e)[:300])}")

    async def cmd_live(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """/canli [baslat|durdur|durum]: 7/24 şömine canlı yayını (seçili şömine + kendi çıtırtısı)."""
        arg = (ctx.args[0].lower() if ctx.args else "durum")
        if arg in ("durdur", "kapat", "stop"):
            await asyncio.to_thread(self.live.stop)
            self.db.set_setting("live_on", "0")
            await update.message.reply_text("⏹ Canlı yayın durduruldu.")
            return
        if arg in ("somine", "şömine", "ates", "ateş"):
            self.db.set_setting("live_style", "ember")
            self.db.set_setting("live_music", "0")
            if not self.live.running:
                await update.message.reply_text("🔥 Yalnız şömine + çıtırtı modu açıldı; /canli baslat ile başlatın.")
                return
            await update.message.reply_text("🔥 Yalnız şömine + gerçek çıtırtı: loş odada geniş ateşli gerçek çekim "
                                            "aranıyor (müzik yok, yapay zeka yok). Birkaç dakika sonra yayın geçer…")
            asyncio.create_task(self.job_live_rotate(ctx))
            return
        if arg in ("baslik", "başlık"):
            kinds = {"kasaba": "street", "koy": "street", "köy": "street", "oda": "room", "somine": "fire",
                     "şömine": "fire"}
            if len(ctx.args) > 1 and ctx.args[1].lower() in kinds:   # ekrandaki sahneyi elle bildir
                self.db.set_setting("live_scene_kind", kinds[ctx.args[1].lower()])
            vid = await self._live_update_meta()
            await update.message.reply_text("📝 Başlık/açıklama güncellendi." if vid else
                                            "⚠️ Aktif yayın bulunamadı ya da otomatik başlık kapalı (live_auto_meta).")
            return
        if arg in ("yenile", "degistir", "değiştir", "sonraki"):
            if not self.live.running:
                await update.message.reply_text("Yayın kapalı; önce /canli baslat")
                return
            await update.message.reply_text("🔄 Yeni sahne hazırlanıyor (romantik gece şöminesi"
                                            + (" + yeni müzik sırası" if self.db.get_setting("live_music") == "1" else "")
                                            + "); birkaç dakika sonra yayın geçiş yapacak…")
            asyncio.create_task(self.job_live_rotate(ctx))
            return
        if arg in ("muzik", "müzik", "muziksiz", "müziksiz", "sade"):
            want = arg in ("muzik", "müzik")
            self.db.set_setting("live_music", "1" if want else "0")
            if not self.live.running:
                await update.message.reply_text(("🎵 Müzik açıldı" if want else "🔥 Yalnız şömine sesi")
                                                + "; /canli baslat ile yayın bu şekilde açılır.")
                return
            await update.message.reply_text("🎵 Müzikli ses hazırlanıyor (kütüphane parçaları + çıtırtı, ~3 saat; "
                                            "birkaç dakika sürer), sonra yayın kısa bir an yenilenecek…"
                                            if want else "🔥 Yayın yalnız şömine sesiyle yenileniyor…")
            arg = "baslat"
        if arg in ("baslat", "başlat", "ac", "aç", "start"):
            if livestream.stream_key() and (problem := livestream.key_problem(livestream.stream_key())):
                await update.message.reply_text(f"🔑 {problem}")
                return
            if not livestream.stream_key():
                await update.message.reply_html(
                    "🔑 Önce yayın anahtarı lazım:\n1) YouTube Studio → <b>Oluştur → Canlı yayına geç</b> (ilk kez "
                    "açılıyorsa YouTube 24 saat bekletir)\n2) <b>Yayın</b> sekmesinde <b>Yayın anahtarı</b>'nı kopyalayın"
                    "\n3) Railway → romance-bot → <b>Variables</b> → <code>YOUTUBE_STREAM_KEY</code> adıyla ekleyin "
                    "(sohbete yazmayın)\n4) Bot yeniden başlayınca /canli baslat")
                return
            await update.message.reply_text("🔴 Canlı yayın hazırlanıyor (şömine döngüsü + çıtırtı)…")
            try:
                video, audio = await self.run_heavy("canlı yayın", lambda progress: self._live_source())
                if self.db.get_setting("live_music") == "1":
                    mix = CONFIG.data_dir / "live" / "live_music.m4a"
                    if not mix.exists() or mix.stat().st_mtime < video.stat().st_mtime:
                        await self.run_heavy("canlı yayın müziği", lambda progress: self.pipe.live_music_mix(
                            audio or video, mix, progress=progress))
                    audio = mix
                await asyncio.to_thread(self.live.start, video, audio)
            except Exception as e:  # noqa: BLE001
                await update.message.reply_text(f"⚠️ Canlı yayın başlatılamadı: {str(e)[:300]}")
                return
            self.db.set_setting("live_on", "1")
            self.db.set_setting("live_video", str(video))
            self.db.set_setting("live_audio", str(audio) if audio else "")
            await update.message.reply_text(
                ("🎵 Müzikli (altta şömine çıtırtısı).\n" if self.db.get_setting("live_music") == "1" else "")
                + "🔴 Yayın gönderiliyor; Studio'da 10-30 sn içinde görüntü gelir. Başlık/açıklama ve yapay içerik "
                f"beyanı birkaç dakika içinde otomatik ayarlanacak; sahne {self.db.get_setting('live_rotate_hours') or 3} "
                "saatte bir değişir. Durdurmak: /canli durdur")
            vid = await self._live_update_meta()
            if vid:
                await update.message.reply_text("📝 Başlık, açıklama, 15 dil çevirisi ve yapay içerik beyanı "
                                                f"otomatik ayarlandı ({'müzikli: EVET' if self.db.get_setting('live_music') == '1' else 'müziksiz: HAYIR'}).")
            return
        stats = ""
        if self.live.running:
            def look() -> str:
                yt = youtube.YouTube()
                vid = yt.active_broadcast()
                if not vid:
                    return "\nYouTube'da aktif yayın görünmüyor (Studio'yu kontrol edin)."
                st = yt.live_stats(vid)
                return (f"\n👀 Şu an izleyen: {st.get('now', 0)} · toplam görüntüleme: {st.get('views', 0)} · "
                        f"beğeni: {st.get('likes', 0)}\n📝 {st.get('title', '')}\nhttps://youtu.be/{vid}")
            try:
                stats = await asyncio.to_thread(look)
            except Exception as e:  # noqa: BLE001
                stats = f"\n(İzleyici sayısı alınamadı: {str(e)[:120]})"
        await update.message.reply_text(f"📡 Canlı yayın: {self.live.status()}{stats}"
                                        + (f"\nSon hata: {self.live.last_error[-200:]}" if self.live.last_error else ""))

    def _live_new_scene(self, live_dir: Path) -> tuple[Path, Path | None]:
        """Yayında kullanılmamış yeni bir şömine sahnesi -> live_next.mp4 (+ gerekirse çıtırtı).

        live_style=romantic (varsayılan): önce romantik gece sahneleri (şarap, mum, çift); 'oda' görselleri
        (kar yağan pencereli şömineli oda) varsa sırayla onlar da kullanılır."""
        used = {u for u in self.db.get_setting("live_used_pids").split(",") if u}
        romantic = (self.db.get_setting("live_style") or "romantic") == "romantic"
        style = self.db.get_setting("live_style") or "romantic"
        all_rooms = paintings.rooms()
        rooms = [r for r in all_rooms if f"room:{r.name}" not in used] or all_rooms
        n = int(self.db.get_setting("live_scene_n") or 0) + 1
        self.db.set_setting("live_scene_n", str(n))
        streets = [p for p in paintings.paintings() if not paintings.is_room(p)]
        if streets and style not in ("real", "ember") and n % 2 == 0 and livestream._season() in ("christmas", "newyear"):
            street = streets[(n // 2) % len(streets)]   # Noel/yılbaşı: karlı Noel kasabası tablosu (kar + pırıltı)
            self.db.set_setting("live_scene_kind_next", "street")
            video, bed = live_dir / "live_next.mp4", live_dir / "live_audio_next.m4a"
            self._live_transcode(paintings.loop_for(street, (1920, 1080)), video)
            shutil.copyfile(fireplace.ambience_bed(), bed)
            return video, bed
        if rooms and style not in ("real", "ember"):                # oda sahnesi öncelikli: kar pencerede, ateş ve mumlar titrer
            used = {u for u in used if not u.startswith("room:")} if rooms == all_rooms else used
            room = rooms[0]
            self.db.set_setting("live_used_pids", ",".join([*used, f"room:{room.name}"][-40:]))
            self.db.set_setting("live_scene_kind_next", "room")
            return self._live_room_scene(room, live_dir)
        ember = style == "ember"
        found = self.pipe.fire_clips(fireplace.cache_dir() / "live_dl", n=1, skip=used, romantic=romantic,
                                     ember=ember)
        if not found and used:                       # hepsi kullanıldı: baştan
            self.db.set_setting("live_used_pids", "")
            found = self.pipe.fire_clips(fireplace.cache_dir() / "live_dl", n=1, romantic=romantic, ember=ember)
        if not found:
            raise ValueError("Yeni şömine sahnesi bulunamadı")
        scene = found[0]
        self.db.set_setting("live_used_pids", ",".join([*used, str(scene["pid"])][-40:]))
        self.db.set_setting("live_scene_kind_next", "fire")
        video = live_dir / "live_next.mp4"
        self._live_transcode(scene["loop"], video, grade=EMBER_GRADE if ember else "")
        audio = None
        if not scene["own_audio"]:
            audio = live_dir / "live_audio_next.m4a"
            shutil.copyfile(fireplace.ambience_bed(), audio)
        return video, audio

    def _live_room_scene(self, room: Path, live_dir: Path) -> tuple[Path, Path | None]:
        """Oda görseli + şömineye yerleştirilmiş gerçek alev çekimi (ateş gerçekten yanar) + o çekimin kendi
        çıtırtısı. Kar pencerede yağar, mumlar pırıldar; döngü alev çekimiyle aynı uzunlukta (dikişsiz)."""
        flame, flame_audio = live_dir / "live_flame.mp4", live_dir / "live_flame_audio.m4a"
        try:
            found = self.pipe.fire_clips(fireplace.cache_dir() / "live_dl", n=1)
            if found:
                media.run(["ffmpeg", "-y", "-i", str(found[0]["loop"]), "-vf", "scale=-2:1080", "-c:v", "libx264",
                           "-preset", "fast", "-crf", "18", "-an", str(flame)])
                if found[0]["own_audio"]:
                    media.run(["ffmpeg", "-y", "-i", str(found[0]["loop"]), "-vn", "-c:a", "aac", "-b:a", "160k",
                               str(flame_audio)])
                else:
                    shutil.copyfile(fireplace.ambience_bed(), flame_audio)
                Path(found[0]["loop"]).unlink(missing_ok=True)
        except Exception as e:  # noqa: BLE001
            log.warning("Alev çekimi yenilenemedi, eskisi kullanılacak: %s", e)
        video = live_dir / "live_next.mp4"
        bed = live_dir / "live_audio_next.m4a"
        if flame.exists():
            L = media.duration(flame)                   # alev döngüsüyle aynı uzunluk: dikişsiz
            base = live_dir / "live_room_base.mp4"
            fx.painting_loop(room, base, (1920, 1080), length=L, indoor=True)
            try:
                fx.fire_composite(base, flame, room, video)
            except media.MediaError as e:              # görselde şömine bulunamadı: animasyonlu hali
                log.warning("Alev yerleştirilemedi: %s", e)
                self._live_transcode(base, video)
            finally:
                base.unlink(missing_ok=True)
            shutil.copyfile(flame_audio if flame_audio.exists() else fireplace.ambience_bed(), bed)
        else:
            self._live_transcode(paintings.loop_for(room, (1920, 1080)), video)
            shutil.copyfile(fireplace.ambience_bed(), bed)
        return video, bed

    @staticmethod
    def _live_transcode(src: Path, video: Path, grade: str = "") -> None:
        # canlı yayın için 1080p ~3 Mbps kopya: 4K/12 Mbps kesintisiz yayın günde ~130 GB veri demek
        media.run(["ffmpeg", "-y", "-i", str(src), "-vf", "scale=-2:1080" + (f",{grade}" if grade else ""), "-c:v", "libx264", "-preset",
                   "medium", "-b:v", "3000k", "-maxrate", "3500k", "-bufsize", "7000k", "-g", str(media.FPS * 2),
                   "-keyint_min", str(media.FPS * 2), "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k",
                   "-ar", "44100", str(video)])

    def _live_rotate_files(self) -> tuple[Path, Path | None]:
        """Yeni sahne (+ müzik açıksa yeni parça sırası) hazırla ve yayın dosyalarının yerine koy."""
        live_dir = CONFIG.data_dir / "live"
        live_dir.mkdir(parents=True, exist_ok=True)
        video, audio = self._live_new_scene(live_dir)
        if self.db.get_setting("live_music") == "1":
            mix = live_dir / "live_music_next.m4a"
            self.pipe.live_music_mix(audio or video, mix)
            (live_dir / "live_music_next.m4a").replace(live_dir / "live_music.m4a")
        video.replace(live_dir / "live.mp4")
        self.db.set_setting("live_scene_kind", self.db.get_setting("live_scene_kind_next") or "fire")
        if audio:
            audio.replace(live_dir / "live_audio.m4a")
        else:
            (live_dir / "live_audio.m4a").unlink(missing_ok=True)
        self.db.set_setting("live_audio", str(live_dir / "live_audio.m4a") if audio else "")
        final_audio = (live_dir / "live_music.m4a" if self.db.get_setting("live_music") == "1"
                       else (live_dir / "live_audio.m4a" if audio else None))
        return live_dir / "live.mp4", final_audio

    async def job_ember(self, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """Birkaç günde bir 6 saatlik loş şömine videosu (yalnız gerçek ateş + çıtırtı, müzik yok)."""
        every = int(self.db.get_setting("ember_every_days") or 0)
        if every <= 0 or self.paused():
            return
        last = parse_iso(self.db.get_setting("ember_last") or "")
        if last and utcnow() - last < timedelta(days=every) - timedelta(hours=2):
            return
        self.db.set_setting("ember_last", iso(utcnow()))
        try:
            minutes = self.db.get_int("ember_minutes") or 360
            vid = await self.run_heavy("6 saatlik şömine", lambda progress: self.pipe.create_fireplace_long(
                progress, minutes=minutes, ember=True))
            await self.send_card(vid)
        except Exception as e:  # noqa: BLE001
            log.exception("Loş şömine videosu hatası")
            await self.notify(f"⚠️ 6 saatlik şömine videosu üretilemedi:\n<code>{html.escape(str(e)[:600])}</code>")

    async def job_live_rotate(self, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """Birkaç saatte bir: yeni şömine sahnesi + yeni müzik sırası, başlık/beyan güncellenir."""
        if not self.live.running or self.db.get_setting("live_on") != "1":
            return
        try:
            async with self.busy:
                video, audio = await asyncio.to_thread(self._live_rotate_files)
            await asyncio.to_thread(self.live.start, video, audio)
            self.db.set_setting("live_video", str(video))
            self.db.set_setting("live_audio", str(audio) if audio else "")
            await self._live_update_meta()
            log.info("Canlı yayın sahnesi değişti")
        except Exception as e:  # noqa: BLE001
            log.warning("Canlı yayın değişimi yapılamadı: %s", e)

    async def _live_update_meta(self) -> str | None:
        """Yayındaki canlı yayının başlık/açıklama/yapay içerik beyanını otomatik ayarla (+15 dil)."""
        if self.db.get_setting("live_auto_meta") == "0":
            return None
        music = self.db.get_setting("live_music") == "1"
        n = int(self.db.get_setting("live_meta_n") or 0) + 1
        self.db.set_setting("live_meta_n", str(n))
        scene = self.db.get_setting("live_scene_kind") or "fire"
        title, desc = livestream.live_meta(music, n, scene=scene)
        synthetic = music or scene in ("room", "street")      # yapay zeka görseli de beyan edilir

        def work() -> str | None:
            yt = youtube.YouTube()
            vid = None
            for _ in range(8):                      # yayın YouTube'da 'aktif' olana kadar biraz bekle
                vid = yt.active_broadcast()
                if vid:
                    break
                import time as _t
                _t.sleep(30)
            if not vid:
                return None
            yt.update_live(vid, title, desc, synthetic=synthetic)
            try:
                loc = metadata.localize(title, desc)
                if loc:
                    yt.set_localizations(vid, loc)
            except Exception as e:  # noqa: BLE001
                log.warning("Canlı yayın çevirileri eklenemedi: %s", e)
            return vid
        try:
            return await asyncio.to_thread(work)
        except Exception as e:  # noqa: BLE001
            log.warning("Canlı yayın başlığı güncellenemedi: %s", e)
            return None

    def _live_source(self) -> tuple[Path, Path | None]:
        """Canlı yayın kaynağı: seçili (ya da en iyi) şömine döngüsü; kendi sesi yoksa gerçek çıtırtı kaydı."""
        live_dir = CONFIG.data_dir / "live"
        prev = live_dir / "live.mp4"
        if prev.exists() and prev.stat().st_size > 1_000_000 and self.pipe.chosen_fireplace() is None:
            a = live_dir / "live_audio.m4a"   # hazır yayın dosyası: aramayı tekrarlama
            return prev, (a if self.db.get_setting("live_audio") and a.exists() else None)
        scene = self.pipe.chosen_fireplace()
        if scene is None:
            found = self.pipe.fire_clips(fireplace.cache_dir() / "live_dl", n=1)
            if not found:
                raise ValueError("Uygun şömine çekimi bulunamadı; /somine ornek ile bir şömine seçin.")
            scene = found[0]
        live_dir = CONFIG.data_dir / "live"
        live_dir.mkdir(parents=True, exist_ok=True)
        video = live_dir / "live.mp4"
        # canlı yayın için bir kez 1080p ~3 Mbps kopya: 4K/12 Mbps kesintisiz yayın günde ~130 GB veri demek
        self._live_transcode(scene["loop"], video)
        audio = None
        if not scene["own_audio"]:
            audio = live_dir / "live_audio.m4a"
            shutil.copyfile(fireplace.ambience_bed(), audio)
        return video, audio

    async def cmd_rooms(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """/oda [n]: yapay zeka ile n 'kar yağan pencereli şömineli oda' sahnesi çiz ve önizlemesini gönder."""
        n = int(ctx.args[0]) if ctx.args and ctx.args[0].isdigit() else 4
        n = max(1, min(n, 8))
        await update.message.reply_text(f"🏡 {n} oda sahnesi çiziliyor (Stability AI), sonra kar + ateş "
                                        "animasyonuyla önizlemeleri gelecek…")
        try:
            imgs = await self.run_heavy("oda sahneleri", lambda progress: self.pipe.make_rooms(n, progress))
        except Exception as e:  # noqa: BLE001
            await update.message.reply_text(f"⚠️ {str(e)[:300]}")
            return
        for img in imgs:
            await self._painting_preview(update.message, img)
        await update.message.reply_text("Noel/kış videolarının 'oda' seçeneğinde bu sahneler kullanılacak: "
                                        "/noel oda · beğenmediğinizi silmek: /tablo sil <ad>")

    async def cmd_localize(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """/cevir: daha önce yüklenen videolara 15 dilde başlık/açıklama ekle."""
        await update.message.reply_text("🌍 Yüklenmiş videolara 15 dilde başlık ve açıklama ekleniyor…")
        try:
            n = await self.run_heavy("çeviriler", lambda progress: self.pipe.localize_existing(progress))
            await update.message.reply_text(f"✅ {n} videoya çeviriler eklendi. Yeni videolara otomatik eklenecek.")
        except Exception as e:  # noqa: BLE001
            await update.message.reply_text(f"⚠️ Çeviriler eklenemedi: {str(e)[:300]}")

    async def cmd_similar(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """/benzer <YouTube linki | #numara | başlıktan kelime>: beğenilen videonun benzeri (yeni parça)."""
        await self._from_liked(update, ctx, "similar")

    async def cmd_continuation(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """/devam <YouTube linki | #numara | başlıktan kelime>: o videonun 1-2 saatlik 'Part II' devamı."""
        await self._from_liked(update, ctx, "continuation")

    async def _from_liked(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE, what: str) -> None:
        ref = " ".join(ctx.args or []).strip()
        cmd = "/benzer" if what == "similar" else "/devam"
        if not ref:
            await update.message.reply_html(f"Kullanım: <code>{cmd} https://youtu.be/…</code> ya da "
                                            f"<code>{cmd} raindrops</code> (başlıktan bir kelime) ya da <code>{cmd} 54</code>")
            return
        try:
            src = self.pipe.find_video(ref)
        except ValueError as e:
            await update.message.reply_text(str(e))
            return
        label = ("benzeri üretiliyor (yeni parça, aynı seri/tema/sahne türü)" if what == "similar" else
                 "devamı hazırlanıyor (1-2 saat, Part II; kredisiz, 20-40 dk sürebilir)")
        await update.message.reply_html(f"🎯 #{src['id']} <b>{html.escape(src['title'] or '')}</b>\n{label}")

        async def run() -> None:
            try:
                fn = self.pipe.create_similar if what == "similar" else self.pipe.create_continuation
                vid = await self.run_heavy("benzer video" if what == "similar" else "devam videosu",
                                           lambda progress: fn(ref, progress))
                await self.send_card(vid)
            except Exception as e:  # noqa: BLE001
                log.exception("Beğenilen videodan üretim hatası")
                await self.notify(f"⚠️ Üretilemedi:\n<code>{html.escape(str(e)[:800])}</code>")
        asyncio.create_task(run())

    async def do_compilation(self, series_key: str | None = None) -> None:
        try:
            def work(progress):
                return self.pipe.create_compilation(progress, series_key=series_key)
            vid = await self.run_heavy("derleme", work)
            await self.send_card(vid)
        except Exception as e:  # noqa: BLE001
            log.exception("Derleme hatası")
            await self.notify(f"⚠️ Derleme üretilemedi:\n<code>{html.escape(str(e)[:800])}</code>")

    async def do_approve(self, vid: int, now: bool = False) -> None:
        if self.db.get_setting("warned_yt_expired") == "1" and not CONFIG.dry_run:
            problem = await asyncio.to_thread(youtube.check_token)
            if problem is not None:
                await self.notify(f"⏸ #{vid} bekliyor: {self.YT_EXPIRED}")
                return
            self.db.set_setting("warned_yt_expired", "0")
        try:
            def work(video_id, progress):
                return self.pipe.approve(video_id, progress, publish_now=now)
            ids = await self.run_heavy("yükleme", work, vid)
            links = "\n".join(f"▶️ https://youtu.be/{i}\n✏️ Studio: https://studio.youtube.com/video/{i}/edit"
                              for i in ids)
            v = self.db.video(vid)
            await self.notify(f"✅ #{vid} yüklendi ({STATUS_TR.get(v['status'], v['status'])}, "
                              f"yayın {self.local(v['publish_at'])})\n{links}\n\n"
                              "ℹ️ Video gizli (private) kalırsa Studio bağlantısından "
                              "<b>Visibility → Public</b> yapın (API audit olmadan YouTube böyle kilitler).")
        except Exception as e:  # noqa: BLE001
            log.exception("Yükleme hatası")
            if youtube.is_expired_error(e):
                if self.db.get_setting("warned_yt_expired") != "1":  # aynı uyarıyı her video için tekrarlama
                    self.db.set_setting("warned_yt_expired", "1")
                    await self.notify(f"⚠️ #{vid} yüklenemedi: {self.YT_EXPIRED}")
                return
            await self.notify(f"⚠️ #{vid} yüklenemedi, onay bekliyor olarak kaldı:\n"
                              f"<code>{html.escape(str(e)[:800])}</code>\nTekrar denemek için /onayla {vid}")

    async def do_regen(self, vid: int, part: str) -> None:
        def work(video_id: int, p: str, progress):
            self.pipe.regenerate(video_id, p, progress)
            return video_id
        try:
            await self.run_heavy("yenileme", work, vid, part)
            await self.send_card(vid)
        except Exception as e:  # noqa: BLE001
            log.exception("Yenileme hatası")
            await self.notify(f"⚠️ #{vid} yenilenemedi:\n<code>{html.escape(str(e)[:800])}</code>")

    async def on_button(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        q = update.callback_query
        if not q or q.from_user.id not in CONFIG.admin_ids:
            if q:
                await q.answer("Yetkiniz yok")
            return
        action, _, raw = (q.data or "").partition(":")
        if action == "dupdel":  # /kopyalar onayı
            ids = getattr(self, "_dup_ids", [])
            if not ids:
                await q.answer("Liste eski; /kopyalar yeniden yazın", show_alert=True)
                return
            self._dup_ids = []
            await q.answer("Siliniyor…")
            n = await asyncio.to_thread(self.pipe.delete_uploads, ids)
            await q.message.reply_text(f"🗑 {n}/{len(ids)} kopya video silindi.")
            return
        if action == "fh":  # şömine sahnesi seçimi: fh:<k>
            try:
                await asyncio.to_thread(self.pipe.choose_fireplace, int(raw))
                await q.answer("Şömine seçildi")
                await q.message.reply_text(f"✅ Şömine {raw} seçildi. /somine ile 2-3 saatlik videosu hazırlanır "
                                           "(seçimi kaldırmak: /somine sifirla).")
            except Exception as e:  # noqa: BLE001
                await q.answer(str(e)[:150], show_alert=True)
            return
        if action == "rs":  # yağmur sesi adayı seçimi: rs:<n>
            try:
                await asyncio.to_thread(rainsound.choose, int(raw))
                await q.answer("Yağmur sesi seçildi")
                await q.message.reply_text(f"✅ {raw}. yağmur sesi seçildi; yağmurlu videolarda bu kullanılacak.")
            except Exception as e:  # noqa: BLE001
                await q.answer(str(e)[:150], show_alert=True)
            return
        if action == "fs":  # ateş sesi adayı seçimi: fs:<n>
            try:
                await asyncio.to_thread(firesound.choose, int(raw))
                await q.answer("Ateş sesi seçildi")
                await q.message.reply_text(f"✅ {raw}. ses seçildi; bundan sonraki tüm şömineli videolarda bu "
                                           "kullanılacak. Dinlemek: /atessesi")
            except Exception as e:  # noqa: BLE001
                await q.answer(str(e)[:150], show_alert=True)
            return
        if action == "bgr":  # arka plan puanı: bgr:<id>:<0-5>
            await self.on_bg_rating(q, raw)
            return
        if action == "ts":  # kapak seçimi: ts:<vid>:<n>
            vid_s, _, n = raw.partition(":")
            try:
                self.pipe.set_thumb(int(vid_s), int(n))
                await q.answer("Kapak seçildi")
                await q.edit_message_text(f"✅ #{vid_s} kapağı: {'videodan sahne' if n == '0' else 'aday ' + n}. "
                                          "Yüklemede bu kullanılacak.")
            except Exception as e:  # noqa: BLE001
                await q.answer(str(e)[:150])
            return
        vid = int(raw)
        await q.answer()
        if action in ("tv", "td"):  # kütüphane parçası: videoya çevir / sil
            await self.on_track_button(q, action, vid)
            return
        if action == "tc":  # kapak adaylarını göster
            await self.send_thumb_choices(vid)
            return
        try:
            v = self.db.video(vid)
        except KeyError:
            await q.edit_message_text("Bu video artık yok.")
            return
        has_pending = v["status"] == "pending" or any(c["status"] == "pending" for c in self.db.children(vid))
        if not has_pending:
            await q.edit_message_text(f"#{vid}: {STATUS_TR.get(v['status'], v['status'])}")
            return
        labels = {"ap": "✅ Onaylandı, yükleniyor…", "an": "⚡ Onaylandı, hemen yayınlanmak üzere yükleniyor…",
                  "rj": "🗑 Reddedildi", "rm": "🎵 Müzik yenileniyor…",
                  "ri": "🖼 Görsel yenileniyor…", "rt": "✏️ Metin yenileniyor…"}
        await q.edit_message_text(f"#{vid}: {labels.get(action, action)}")
        if action in ("ap", "an"):
            asyncio.create_task(self.do_approve(vid, now=action == "an"))
        elif action == "rj":
            self.pipe.reject(vid)
        elif action in ("rm", "ri", "rt"):
            part = {"rm": "music", "ri": "image", "rt": "meta"}[action]
            asyncio.create_task(self.do_regen(vid, part))

    async def on_track_button(self, q, action: str, track_id: int) -> None:
        if track_id not in {t["id"] for t in self.pipe.unused_tracks()}:
            await q.edit_message_caption(f"Parça #{track_id} artık kullanılamaz (zaten videoya çevrilmiş ya da silinmiş).")
            return
        if action == "td":
            self.pipe.discard_track(track_id)
            await q.edit_message_caption(f"🗑 Parça #{track_id} silindi.")
            return
        await q.edit_message_caption(f"✅ Parça #{track_id} onaylandı; video hazırlanıyor, kart birazdan gelecek…")
        asyncio.create_task(self.do_track_video(track_id))

    async def do_track_video(self, track_id: int) -> None:
        try:
            vid = await self.run_heavy("parçadan video", self.pipe.create_daily_from_track, track_id)
            await self.send_card(vid)
        except Exception as e:  # noqa: BLE001
            log.exception("Parçadan video hatası")
            await self.notify(f"⚠️ Parça #{track_id} videoya çevrilemedi:\n<code>{html.escape(str(e)[:800])}</code>")

    async def cmd_used(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """/kullanilan: daha önce videoya dönüşmüş parçalar, en çok izlenenden aza."""
        if not CONFIG.dry_run:
            try:
                await asyncio.to_thread(self.pipe.refresh_stats)
            except Exception as e:  # noqa: BLE001
                log.warning("İstatistik güncellenemedi: %s", e)
        rows = self.pipe.used_tracks()
        if not rows:
            await update.message.reply_text("Henüz videoya dönüşmüş parça yok. /parcalar ile kullanılmamışlara bakın.")
            return
        from .themes import THEME_BY_KEY
        total_views = sum(r["views"] or 0 for r in rows)
        lines = []
        for n, r in enumerate(rows, 1):
            th = THEME_BY_KEY.get(r["theme"] or "")
            style = STYLE_BY_KEY.get(r["style_key"])
            state = {"pending": "⏳ onay bekliyor", "uploading": "⬆️ yükleniyor"}.get(r["status"])
            if not state and r["privacy"] == "private":
                state = "🔒 gizli"
            head = (f"<b>{n}.</b> 👁 {r['views'] or 0:,} · ❤️ {r['likes'] or 0}"
                    + (f" · {state}" if state else ""))
            body = (f"#{r['id']} <b>{html.escape(r['name'] or 'Parça')}</b> ({fmt_ts(r['duration_sec'] or 0)})"
                    f" · {th.emoji + ' ' + th.label if th else ''} · {html.escape(style.label if style else '')}")
            extra = []
            if r["publish_at"]:
                extra.append(f"📅 {self.local(r['publish_at'])}")
            if r["compilations"]:
                extra.append(f"🔁 {r['compilations']} derlemede")
            if r["youtube_id"] and not str(r["youtube_id"]).startswith("dryrun"):
                extra.append(f"https://youtu.be/{r['youtube_id']}")
            lines.append(f"{head}\n{body}\n" + " · ".join(extra))
        header = (f"<b>Kullanılmış parçalar</b> ({len(rows)} parça · toplam 👁 {total_views:,})\n"
                  "En çok izlenenden aza. Dinlemek: /dinle &lt;#numara&gt;\n\n")
        chunk = header
        for line in lines:  # Telegram mesaj sınırı 4096
            if len(chunk) + len(line) + 2 > 3900:
                await update.message.reply_html(chunk, disable_web_page_preview=True)
                chunk = ""
            chunk += line + "\n\n"
        if chunk.strip():
            await update.message.reply_html(chunk, disable_web_page_preview=True)

    async def cmd_listen(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        tid = self._arg_id(ctx)
        if tid is None:
            await update.message.reply_text("Kullanım: /dinle <parça #numarası>")
            return
        try:
            t = self.db.track(tid)
        except KeyError:
            await update.message.reply_text(f"Parça #{tid} yok.")
            return
        if not t["audio_path"] or not Path(t["audio_path"]).exists():
            await update.message.reply_text(f"Parça #{tid} ses dosyası artık sunucuda yok.")
            return
        with open(t["audio_path"], "rb") as fh:
            await update.message.reply_audio(fh, title=t["name"] or f"Track {tid}", performer=profiles.channel_name(),
                                              caption=f"#{tid} · {fmt_ts(t['duration_sec'] or 0)}",
                                              read_timeout=120, write_timeout=120)

    async def cmd_tracks(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """/parcalar: kullanılmamış parçaları tek tek dinlet; onaylananlar kredisiz videoya çevrilir."""
        tracks = self.pipe.unused_tracks()
        if not tracks:
            await update.message.reply_text("Kütüphanede kullanılmamış parça yok. "
                                            "Yayınlanmış parçalar için /kullanilan yazın.")
            return
        await update.message.reply_text(
            f"🎧 {len(tracks)} kullanılmamış parça var. Her birini dinleyin:\n"
            "✅ Video yap → şömineli video + Short hazırlanır, onay kartı gelir (kredi harcamaz)\n"
            "🗑 Sil → parça kalıcı olarak silinir")
        for t in tracks[:15]:
            style = STYLE_BY_KEY.get(t["style_key"])
            caption = (f"#{t['id']} · {t['name'] or 'Parça'} · {style.label if style else t['style_key']} · "
                       f"{fmt_ts(t['duration_sec'] or 0)}")
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("✅ Video yap", callback_data=f"tv:{t['id']}"),
                                        InlineKeyboardButton("🗑 Sil", callback_data=f"td:{t['id']}")]])
            with open(t["audio_path"], "rb") as fh:
                await update.message.reply_audio(fh, title=t["name"] or f"Track {t['id']}",
                                                  performer=profiles.channel_name(), caption=caption,
                                                  reply_markup=kb, read_timeout=120, write_timeout=120)
        if len(tracks) > 15:
            await update.message.reply_text(f"…ve {len(tracks) - 15} parça daha. Bunları bitirince tekrar /parcalar.")

    # ------------------------------------------------------------------ commands
    async def cmd_whoami(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        await update.message.reply_text(
            f"Bu bot özel. Sahibiyseniz Railway'de TELEGRAM_ADMIN_IDS değişkenine şu ID'yi ekleyin: "
            f"{update.effective_user.id}")

    async def cmd_help(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        await update.message.reply_html(help_text())

    async def cmd_status(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        jobs = sorted((j for j in self.app.job_queue.jobs() if j.next_t), key=lambda j: j.next_t)
        nxt = "\n".join(f"• {j.name}: {j.next_t.astimezone(self.tz).strftime('%d.%m %H:%M')}" for j in jobs)
        recent = self.db.query("SELECT * FROM videos WHERE kind != 'short' ORDER BY id DESC LIMIT 6")
        lines = "\n".join(f"#{r['id']} {KIND_TR[r['kind']]} · {STATUS_TR.get(r['status'], r['status'])} · "
                          f"{html.escape((r['title'] or '-')[:40])}" for r in recent)
        if profiles.current().main_kind == "mix":
            due = "Mix zamanı geldi mi: " + ("evet" if self.pipe.mix_due() else "hayır")
        else:
            due = "Derleme zamanı geldi mi: " + ("evet" if self.pipe.compilation_due() else "hayır")
        await update.message.reply_html(
            f"<b>Durum</b>: {'⏸ DURAKLATILDI' if self.paused() else '▶️ çalışıyor'}"
            f"{' · DRY_RUN' if CONFIG.dry_run else ''}\n"
            f"Meşgul: {'evet' if self.busy.locked() else 'hayır'} · {due}\n"
            f"💾 Disk (GB): {self.pipe.disk_report()}\n\n"
            f"<b>Sıradaki işler</b>\n{nxt}\n\n<b>Son videolar</b>\n{lines or '-'}")

    async def cmd_generate(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        key, theme, visual, ser = None, None, None, None
        modes = {"sahne": "scene", "scene": "scene", "tek": "scene", "kolaj": "collage", "collage": "collage",
                 "kendi": "own", "tablo": "painting", "ai": "ai", "yz": "ai",
                 "yapay": "ai", "insan": "people", "insanlı": "people", "insanli": "people", "cift": "people",
                 "çift": "people"}
        ignored = []
        for a in ctx.args:  # /uret [seri] [stil] [tema] [sahne|kolaj] — sıra fark etmez
            if a.lower() in modes:
                visual = modes[a.lower()]
            elif find_series(a):
                ser = find_series(a)
            elif a in {s.key for s in active_styles()}:
                key = a
            elif find_theme(a):
                theme = find_theme(a)
            else:
                ignored.append(a)  # "oda", "bir", "ile" gibi kelimeler hata vermesin
        if profiles.current().main_kind == "mix":
            await update.message.reply_text("💕 Uzun mix üretimi başladı. Parça sayısına göre 20–60 dk sürebilir; "
                                            "adımlar buraya gelecek.")
            asyncio.create_task(self.do_mix(key))
            return
        picked = " · ".join(x for x in (f"{ser.emoji} {ser.label}" if ser else "",
                                        f"{theme.emoji} {theme.label}" if theme else "",
                                        {"scene": "tek sahne", "collage": "kolaj", "fireplace": "şömine videon",
                                         "own": "kendi videon", "ai": "yapay zeka sahnesi", "people": "insanlı sahne",
                                         "painting": "tablo sahnesi"}
                                        .get(visual, "")) if x)
        await update.message.reply_text(
            "🎬 Yeni parça üretimi başladı" + (f" ({picked})" if picked else "") +
            ", adımlar buraya gelecek. Bu ekstra video otomatik takvimi değiştirmez." +
            (f"\nℹ️ Anlaşılmayan kelimeler atlandı: {', '.join(ignored)} (/temalar)" if ignored else ""))
        asyncio.create_task(self.do_generate(key, theme.key if theme else None, visual=visual,
                                             series_key=ser.key if ser else None))

    async def cmd_themes(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        lines = [f"{t.emoji} <code>{t.key}</code> – {t.label} ({EN_LABEL[t.key]})" for t in THEMES]
        await update.message.reply_html("<b>Temalar</b>\n" + "\n".join(lines) +
                                        "\n\nÖrnek: <code>/uret sonbahar</code> · <code>/uret deniz</code> · "
                                        "<code>/uret moonlight_piano kar</code>")

    async def cmd_compilation(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if profiles.current().main_kind == "mix":
            await update.message.reply_text("Bu kanalda her video zaten uzun bir mix. /uret kullanın.")
            return
        ser = find_series(ctx.args[0]) if ctx.args else None
        if ctx.args and not ser:
            await update.message.reply_text("Bilinmeyen seri. /seriler ile listeye bakın.")
            return
        await update.message.reply_text("🎚 Derleme üretimi başladı" + (f" ({ser.emoji} {ser.label})" if ser else
                                                                        " (sıradaki seri)") + ".")
        asyncio.create_task(self.do_compilation(ser.key if ser else None))

    async def cmd_series(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        nxt = self.pipe.next_series()
        counts = {r["s"]: r["n"] for r in self.db.query(
            "SELECT COALESCE(t.series, 'romance') s, COUNT(*) n FROM videos v JOIN tracks t ON t.id = v.track_id "
            "WHERE v.kind = 'daily' AND v.status IN ('scheduled', 'published') GROUP BY s")}
        lines = [f"{s.emoji} <code>{s.key}</code> – {s.label} ({html.escape(s.genre)}) · {counts.get(s.key, 0)} video"
                 + (" ← sıradaki" if s.key == nxt.key else "") for s in SERIES]
        await update.message.reply_html(
            "<b>Seriler</b> (otomatik üretim sırayla döner)\n" + "\n".join(lines) +
            "\n\nÖrnek: <code>/uret jazz</code> · <code>/uret uyku yagmur</code> · <code>/derleme sleep</code>")

    async def cmd_pending(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        rows = self.db.pending()
        if not rows:
            await update.message.reply_text("Onay bekleyen video yok.")
            return
        for r in rows:
            await self.send_card(r["id"])

    def _arg_id(self, ctx: ContextTypes.DEFAULT_TYPE) -> int | None:
        try:
            return int(ctx.args[0].lstrip("#"))
        except (IndexError, ValueError):
            return None

    async def cmd_approve(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        vid = self._arg_id(ctx)
        if vid is None:
            await update.message.reply_text("Kullanım: /onayla <id>")
            return
        await update.message.reply_text(f"#{vid} yükleniyor…")
        asyncio.create_task(self.do_approve(vid))

    async def cmd_reject(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        vid = self._arg_id(ctx)
        if vid is None:
            await update.message.reply_text("Kullanım: /reddet <id>")
            return
        self.pipe.reject(vid)
        await update.message.reply_text(f"#{vid} reddedildi.")

    async def cmd_title(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        vid = self._arg_id(ctx)
        title = " ".join(ctx.args[1:]).strip()
        if vid is None or not title:
            await update.message.reply_text("Kullanım: /baslik <id> <yeni başlık>")
            return
        self.db.update_video(vid, title=title[:100])
        for c in self.db.children(vid):
            if c["status"] == "pending":
                self.db.update_video(c["id"], title=metadata.short_title(title))
        await update.message.reply_text(f"#{vid} başlığı güncellendi: {title[:100]}")

    async def cmd_stats(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        text = ""
        if not CONFIG.dry_run:
            try:
                await asyncio.to_thread(self.pipe.refresh_stats)
                from .youtube import YouTube
                ch = await asyncio.to_thread(lambda: YouTube().channel())
                text += (f"<b>{html.escape(ch['title'])}</b>\n👥 {ch.get('subscriberCount', 0):,} abone · "
                         f"👁 {ch.get('viewCount', 0):,} izlenme · 🎬 {ch.get('videoCount', 0)} video\n\n")
            except Exception as e:  # noqa: BLE001
                text += f"⚠️ YouTube verisi alınamadı: {html.escape(str(e)[:300])}\n\n"
        top = self.db.query("SELECT * FROM videos WHERE youtube_id IS NOT NULL ORDER BY views DESC LIMIT 5")
        text += "<b>En çok izlenenler</b>\n" + ("\n".join(
            f"👁 {r['views']:,} · ❤️ {r['likes']} · {html.escape((r['title'] or '')[:45])}" for r in top) or "-")
        perf = self.pipe.style_performance()
        if perf:
            text += "\n\n<b>Stil ortalamaları</b>\n" + "\n".join(
                f"{STYLE_BY_KEY[k].label}: {v:,.0f}" for k, v in sorted(perf.items(), key=lambda x: -x[1]))
        await update.message.reply_html(text)

    async def cmd_log(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        try:
            lines = CONFIG.log_path.read_text(errors="replace").splitlines()[-25:]
        except FileNotFoundError:
            lines = ["(log yok)"]
        await update.message.reply_html("<pre>" + html.escape("\n".join(lines))[-3800:] + "</pre>")

    async def cmd_test(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        fire = profiles.current().key == "romantic" and self.pipe.fireplace_on()
        lines = [("✅" if CONFIG.anthropic_api_key else "❌") + " Claude (metin)"
                 + ("" if CONFIG.anthropic_api_key else " – yoksa şablon başlıklar kullanılır")]
        if CONFIG.elevenlabs_api_key:
            try:
                left, limit = await asyncio.to_thread(elevenlabs_credits)
                warn = " ⚠️ az kaldı" if left < 60_000 else ""
                lines.append(f"✅ ElevenLabs (müzik): {left:,} / {limit:,} kredi kaldı{warn}")
            except Exception as e:  # noqa: BLE001
                lines.append(f"⚠️ ElevenLabs: anahtar var ama kredi okunamadı ({html.escape(str(e)[:150])})")
        else:
            lines.append("❌ ElevenLabs (müzik) – zorunlu")
        if self.db.get_setting("daily_visual") in ("collage", "scene", "both"):
            lines.append(("✅ Pexels (temalı klip kolajı)" if CONFIG.pexels_api_key else
                          "❌ Pexels – PEXELS_API_KEY yok; kısa videolarda şömineye geçilir"))
        if fire:
            lines.append("➖ Stability (görsel) – şömine modunda gerekmiyor")
        else:
            lines.append(("✅" if CONFIG.stability_api_key else "❌") + " Stability (görsel)"
                         + ("" if CONFIG.stability_api_key else " – yoksa prosedürel görsel"))
        if CONFIG.youtube_client_id and CONFIG.youtube_client_secret and youtube.refresh_token():
            try:  # DRY_RUN açıkken de bağlantıyı doğrula (yükleme yapmadan)
                from .youtube import YouTube
                ch = await asyncio.to_thread(lambda: YouTube().channel())
                lines.append(f"✅ YouTube: {html.escape(ch['title'])}")
            except Exception as e:  # noqa: BLE001
                lines.append(f"❌ YouTube: {html.escape(str(e)[:300])}")
        else:
            lines.append("❌ YouTube – YOUTUBE_CLIENT_ID / _SECRET / _REFRESH_TOKEN eksik")
        if CONFIG.dry_run:
            lines.append("ℹ️ DRY_RUN açık: videolar YouTube'a yüklenmez")
        await update.message.reply_html("\n".join(lines))

    async def cmd_settings(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if len(ctx.args) >= 2:
            key, value = ctx.args[0], " ".join(ctx.args[1:])
            if key not in default_settings():
                await update.message.reply_text("Bilinmeyen ayar. /ayar ile listeyi görün.")
                return
            err = validate_setting(key, value)
            if err:
                await update.message.reply_text(f"Geçersiz değer: {err}")
                return
            self.db.set_setting(key, value)
            if key in ("generate_time", "boost_until", "boost_generate_times"):
                self.schedule_jobs()
            await update.message.reply_text(f"✅ {key} = {value}")
            return
        lines = [f"<code>{k}</code> = <b>{html.escape(self.db.get_setting(k))}</b>\n   {SETTING_HELP[k]}"
                 for k in default_settings()]
        await update.message.reply_html("<b>Ayarlar</b> (değiştirmek: /ayar anahtar değer)\n\n" + "\n".join(lines))

    async def cmd_styles(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        perf = self.pipe.style_performance()
        disabled = self.pipe.disabled_styles()
        counts = {r["style_key"]: r["n"] for r in self.db.query(
            "SELECT style_key, COUNT(*) n FROM videos WHERE kind IN ('daily', 'mix') AND youtube_id IS NOT NULL "
            "GROUP BY style_key")}
        lines = [f"{'🚫' if s.key in disabled else '🎵'} <code>{s.key}</code> – {s.label} · "
                 f"{counts.get(s.key, 0)} video · ort. 👁 {perf.get(s.key, 0):,.0f}" for s in active_styles()]
        await update.message.reply_html("<b>Stiller</b>\n" + "\n".join(lines) +
                                        "\n\nTek seferlik: /uret &lt;anahtar&gt; · Kapat/aç: /stil &lt;anahtar&gt; kapat|ac")

    async def cmd_style_toggle(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        keys = {s.key for s in active_styles()}
        if len(ctx.args) != 2 or ctx.args[0] not in keys or ctx.args[1] not in ("ac", "kapat"):
            await update.message.reply_text("Kullanım: /stil <anahtar> ac|kapat")
            return
        disabled = self.pipe.disabled_styles()
        (disabled.add if ctx.args[1] == "kapat" else disabled.discard)(ctx.args[0])
        if len(disabled & keys) >= len(keys):
            await update.message.reply_text("En az bir stil açık kalmalı.")
            return
        self.db.set_setting("disabled_styles", ",".join(sorted(disabled)))
        await update.message.reply_text(f"✅ {ctx.args[0]} {'kapatıldı' if ctx.args[1] == 'kapat' else 'açıldı'}")

    async def cmd_demo(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """/mix: tamamı yeni parçalardan uzun mix (romantic). Dakika başına ~600-900 ElevenLabs kredisi."""
        if profiles.current().key != "romantic":
            await update.message.reply_text("/mix yalnızca romantic profilinde var; burada /uret kullanın.")
            return
        minutes, key = 10, None
        for a in ctx.args:
            if a.isdigit():
                minutes = max(3, min(30, int(a)))
            elif a in {s.key for s in active_styles()}:
                key = a
        await update.message.reply_text(
            f"🎧 {minutes} dk'lık mix üretiliyor (~{minutes * 750:,} ElevenLabs kredisi). Hazır olunca ses "
            "önizlemesi gelecek. Yayınlamak istemezseniz kartta ❌ Reddet deyin.")
        asyncio.create_task(self.do_mix(key, minutes))

    async def on_media(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        msg = update.message
        cap = (msg.caption or "").lower()
        if (msg.photo or (msg.document and (msg.document.mime_type or "").startswith("image/"))) and \
                any(w in cap for w in ("tablo", "noel", "resim", "oda", "şömine", "somine")):
            await self._add_painting_file(msg, room=any(w in cap for w in ("oda", "şömine", "somine")))
            return
        if msg.photo:
            f, name = msg.photo[-1], "photo.jpg"
        else:
            f = msg.video or msg.animation or msg.document
            name = getattr(f, "file_name", None) or ("fireplace.mp4" if (msg.video or msg.animation) else "upload")
        if (f.file_size or 0) > 20 * 1024 * 1024:
            await msg.reply_text("⚠️ Telegram botları 20 MB'tan büyük dosyayı indiremez. Büyük (4K) videoları "
                                 "Google Drive'a yükleyip linkini gönderin: /video <link>")
            return
        await msg.reply_text("🔥 Alındı. Dikişsiz döngü hazırlanıyor (fotoğrafta ~5 dk, videoda ~1 dk)…")
        suffix = Path(name).suffix or ".bin"
        tmp = fireplace.cache_dir() / f"upload_{f.file_unique_id}{suffix}"
        try:
            await (await f.get_file()).download_to_drive(tmp)
            bg = await self.run_heavy("şömine arka planı", lambda progress: fireplace.save_upload(tmp, name))
            await self._reply_background(msg, bg)
        except Exception as e:  # noqa: BLE001
            log.exception("Arka plan yüklenemedi")
            tmp.unlink(missing_ok=True)
            await msg.reply_text(f"⚠️ Arka plan eklenemedi: {str(e)[:500]}")

    async def on_fire_sound(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """Gönderilen ses dosyası: tüm videolarda kullanılacak ateş sesi olur."""
        msg = update.message
        if any(w in (msg.caption or "").lower() for w in ("yağmur", "yagmur", "rain")):
            f = msg.audio or msg.voice or msg.document
            tmp = fireplace.cache_dir() / f"rainup_{f.file_unique_id}.bin"
            try:
                await (await f.get_file()).download_to_drive(tmp)
                await asyncio.to_thread(rainsound.save_upload, tmp)
                await msg.reply_text("🌧 Bundan sonra yağmurlu videolarda bu yağmur sesi kullanılacak.")
            except Exception as e:  # noqa: BLE001
                await msg.reply_text(f"⚠️ Yağmur sesi kullanılamadı: {str(e)[:300]}")
            finally:
                tmp.unlink(missing_ok=True)
            return
        f = msg.audio or msg.voice or msg.document
        if (f.file_size or 0) > 20 * 1024 * 1024:
            await msg.reply_text("⚠️ Telegram botları 20 MB'tan büyük dosyayı indiremez.")
            return
        name = getattr(f, "file_name", None) or "fire.ogg"
        tmp = fireplace.cache_dir() / f"sound_{f.file_unique_id}{Path(name).suffix or '.ogg'}"
        try:
            await (await f.get_file()).download_to_drive(tmp)
            out = await self.run_heavy("ateş sesi", lambda progress: fireplace.save_fire_sound(tmp))
            with open(out, "rb") as fh:
                await msg.reply_audio(fh, title="Ateş sesi", caption="🔥 Bundan sonra tüm videolarda bu ateş sesi "
                                      "kullanılacak. Eski sese dönmek: /atessesi sifirla")
        except Exception as e:  # noqa: BLE001
            log.exception("Ateş sesi kaydedilemedi")
            await msg.reply_text(f"⚠️ Ateş sesi kullanılamadı: {str(e)[:400]}")
        finally:
            tmp.unlink(missing_ok=True)

    async def upload_all_pending(self) -> None:
        """Onay bekleyen tüm videoları sırayla yükle (her biri sıradaki boş yayın saatine zamanlanır)."""
        pend = [r for r in self.db.pending() if r["kind"] != "short"]
        if not pend:
            return
        await self.notify(f"⬆️ Bekleyen {len(pend)} video sırayla yükleniyor; her biri sıradaki yayın saatine "
                          "zamanlanacak.")
        for r in pend:
            await self.do_approve(r["id"])
            if self.db.get_setting("warned_yt_expired") == "1":
                break

    async def cmd_duplicates(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """/kopyalar: kanalda iki kez yüklenmiş videoları bul; onaylarsanız fazlalarını sil (en eskisi kalır)."""
        extras = await asyncio.to_thread(self.pipe.duplicate_uploads)
        if not extras:
            await update.message.reply_text("✅ Kanalda aynı başlıkla iki kez yüklenmiş video yok.")
            return
        self._dup_ids = [e["id"] for e in extras]
        lines = "\n".join(f"• {html.escape(e['title'][:70])} — https://youtu.be/{e['id']}" for e in extras[:30])
        await update.message.reply_html(
            f"⚠️ <b>{len(extras)} kopya video</b> bulundu (her başlığın ilk yüklenen hali kalacak):\n{lines}",
            disable_web_page_preview=True,
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(f"🗑 {len(extras)} kopyayı sil",
                                                                     callback_data="dupdel:go")]]))

    async def cmd_upload_all(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """/hepsiniyukle: onay bekleyen tüm videoları yükle."""
        if self.db.get_setting("warned_yt_expired") == "1":
            await update.message.reply_html("⚠️ " + self.YT_EXPIRED)
            return
        await self.upload_all_pending()

    YT_EXPIRED = ("<b>YouTube bağlantısı çalışmıyor</b> (Google izni geçersiz). Videolar silinmedi; bağlantı "
                  "kurulunca kendiliğinden yüklenecek. /youtube yazıp linke dokunun.")

    async def cmd_youtube(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """/youtube: durum + bağlanma linki · /youtube <yönlendirilen adres ya da kod>: elle bağlantı (yedek yol)."""
        args = ctx.args or []
        kind = "playground" if args and args[0].lower() == "playground" else (
            "web" if youtube.web_redirect() else "localhost")
        if args and args[0].lower() == "playground":
            args = args[1:]
        if args:
            await self._finish_youtube_connect(" ".join(args), "localhost" if kind == "web" else kind, update)
            return
        problem = await asyncio.to_thread(youtube.check_token)
        status = ("✅ Şu anki bağlantı çalışıyor." if problem is None else
                  f"❌ Şu anki bağlantı çalışmıyor: <code>{html.escape(problem[:160])}</code>")
        state = secrets.token_urlsafe(16)
        self.db.set_setting("oauth_state", state)
        url = youtube.auth_url(kind, state)
        steps = ("2) Kanal hesabını (Evermore Romance Piano) seçin, izin verin. \"Google bu uygulamayı doğrulamadı\" "
                 "çıkarsa <i>Advanced → Go to … → Continue</i>.\n")
        if kind == "web":
            steps += ("3) Bitti! \"✅ Bağlandı\" sayfası açılır, bot bekleyen videoları kendisi yükler.\n\n"
                      f"ℹ️ Google <b>redirect_uri_mismatch</b> derse: Google Cloud → Clients → istemciniz → "
                      f"Authorized redirect URIs → <b>+ Add URI</b> → <code>{html.escape(youtube.web_redirect())}</code>"
                      " → Save, 5 dk bekleyip /youtube tekrar.")
        else:
            steps += ("3) Sonunda açılmayan bir sayfa (localhost) gelir; <b>adres çubuğundaki tüm adresi</b> kopyalayıp "
                      "buraya yazın: <code>/youtube http://localhost/?code=...</code>")
        await update.message.reply_html(
            f"🔗 <b>YouTube bağlantısı</b>\n{status}\nKullanılan: {html.escape(youtube.token_info())}\n\n"
            f"1) <a href=\"{html.escape(url)}\">Google ile giriş</a> linkini açın.\n{steps}",
            disable_web_page_preview=True)

    async def _finish_youtube_connect(self, code_text: str, kind: str, update: Update | None = None) -> bool:
        async def say(text: str) -> None:
            if update:
                await update.message.reply_html(text)
            else:
                await self.notify(text)
        try:
            await asyncio.to_thread(youtube.exchange_code, code_text, kind)
            ch = await asyncio.to_thread(lambda: youtube.YouTube().channel())
        except Exception as e:  # noqa: BLE001
            log.warning("YouTube yeniden bağlanamadı: %s", e)
            await say(f"⚠️ Bağlanamadı: {html.escape(str(e)[:400])}\nLinki yeniden almak için /youtube")
            return False
        self.db.set_setting("warned_yt_expired", "0")
        await say(f"✅ YouTube yeniden bağlandı: <b>{html.escape(str(ch.get('title', ch)))}</b>")
        asyncio.create_task(self.upload_all_pending())
        return True

    async def _start_web(self) -> None:
        """Google'ın geri döndüğü küçük sayfa (/oauth): kopyala-yapıştır gerekmeden YouTube bağlantısı."""
        port = int(os.environ.get("PORT", "8080"))

        async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                line = (await asyncio.wait_for(reader.readline(), 10)).decode(errors="replace")
                while (await asyncio.wait_for(reader.readline(), 10)) not in (b"\r\n", b"\n", b""):
                    pass
                path = line.split(" ")[1] if line.count(" ") >= 2 else "/"
                q = parse_qs(urlparse(path).query)
                if path.startswith("/oauth"):
                    if q.get("state", [""])[0] != (self.db.get_setting("oauth_state") or "-"):
                        body, code = "Bu bağlantı linki eski. Telegram'da /youtube yazıp yeni linki kullanın.", 400
                    elif "code" not in q:
                        body, code = f"Google izin vermedi: {html.escape(q.get('error', ['?'])[0])}", 400
                    else:
                        self.db.set_setting("oauth_state", "")
                        ok = await self._finish_youtube_connect(q["code"][0], "web")
                        body, code = (("✅ YouTube bağlandı! Telegram'a dönebilirsiniz; bekleyen videolar yükleniyor.", 200)
                                      if ok else ("⚠️ Bağlanamadı, ayrıntı Telegram'da.", 500))
                else:
                    body, code = "Evermore Romance Bot çalışıyor.", 200
                page = (f"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'>"
                        f"<body style='font-family:sans-serif;padding:32px;font-size:20px'>{body}</body>").encode()
                writer.write(f"HTTP/1.1 {code} OK\r\nContent-Type: text/html; charset=utf-8\r\n"
                             f"Content-Length: {len(page)}\r\nConnection: close\r\n\r\n".encode() + page)
                await writer.drain()
            except Exception as e:  # noqa: BLE001
                log.warning("Web isteği işlenemedi: %s", e)
            finally:
                writer.close()

        try:
            self._web = await asyncio.start_server(handle, "0.0.0.0", port)
            log.info("OAuth sayfası %s portunda (%s)", port, youtube.web_redirect() or "alan adı yok")
        except OSError as e:
            log.warning("Web sunucusu açılamadı: %s", e)

    async def cmd_rain_sound(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """/yagmursesi: kullanılan yağmur sesini dinlet · ara: gerçek kayıtları dinle, seç · sifirla"""
        arg = (ctx.args[0].lower() if ctx.args else "")
        if arg in ("sifirla", "sıfırla", "reset"):
            rainsound.reset()
            await update.message.reply_text("🔄 Yağmur sesi sıfırlandı; gerçek kayıt yeniden aranacak.")
        if arg in ("ara", "bul", "alternatif"):
            await update.message.reply_text("🔎 Gerçek yağmur kayıtları aranıyor (Freesound + Pexels); her biri "
                                            "'gerçek, düzgün yağmur' ölçüsüyle sınanıyor. 2-4 dk…")
            cands = await self.run_heavy("yağmur sesi adayları", lambda progress: rainsound.find_candidates())
            if not cands:
                await update.message.reply_text("😕 Uygun kayıt bulunamadı. Kendi yağmur kaydınızı bota "
                                                "'yağmur' açıklamasıyla ses dosyası olarak gönderebilirsiniz.")
                return
            for n, c in enumerate(cands, 1):
                prev = Path(c["path"]).with_suffix(".preview.mp3")
                await asyncio.to_thread(media.run, ["ffmpeg", "-y", "-i", c["path"], "-t", "30", "-c:a", "libmp3lame",
                                                    "-b:a", "128k", str(prev)])
                with open(prev, "rb") as fh:
                    await update.message.reply_audio(
                        fh, title=f"Yağmur sesi {n}", caption=f"🌧 {n}. {c['title']}\n{c['source']}",
                        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(f"✅ {n}. sesi kullan",
                                                                                 callback_data=f"rs:{n}")]]))
                prev.unlink(missing_ok=True)
            return
        bed = await self.run_heavy("yağmur sesi", lambda progress: fireplace.rain_bed())
        prev = bed.with_name("preview_" + bed.stem + ".mp3")
        await asyncio.to_thread(media.run, ["ffmpeg", "-y", "-i", str(bed), "-t", "30", "-c:a", "libmp3lame",
                                            "-b:a", "128k", str(prev)])
        with open(prev, "rb") as fh:
            await update.message.reply_audio(fh, title="Yağmur sesi",
                                             caption=f"🌧 Kullanılan: {rainsound.source_label()}\n"
                                                     "Başka seçenekler: /yagmursesi ara")
        prev.unlink(missing_ok=True)

    async def cmd_fire_sound(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """/atessesi: şu anki ateş sesini dinlet · /atessesi ara: gerçek kayıt adaylarını dinle, seç ·
        /atessesi sifirla: seçileni sil (otomatik en çıtırtılı kayıt kullanılır)."""
        if ctx.args and ctx.args[0].lower() in ("ara", "bul", "secenek", "seçenek", "alternatif"):
            await self._fire_sound_choices(update)
            return
        if ctx.args and ctx.args[0].lower() in ("sifirla", "sıfırla", "reset", "sil"):
            fireplace.reset_fire_sound()
            await update.message.reply_text("🔄 Ateş sesi sıfırlandı; gerçek şömine kaydı yeniden aranıyor…")
        bed = await self.run_heavy("ateş sesi", lambda progress: fireplace.ambience_bed())
        preview = bed.with_name("preview_" + bed.stem + ".mp3")
        await asyncio.to_thread(media.run, ["ffmpeg", "-y", "-i", str(bed), "-t", "30", "-c:a", "libmp3lame",
                                            "-b:a", "128k", str(preview)])
        with open(preview, "rb") as fh:
            await update.message.reply_audio(
                fh, title="Ateş sesi", caption=f"🔥 Kullanılan: {fireplace.fire_sound_source()}\n"
                f"Seviye: %{self.db.get_setting('fire_volume') or 0} (/ayar fire_volume 20)\n"
                "Kendi kaydınızı kullanmak için bota ses dosyası gönderin.")
        preview.unlink(missing_ok=True)

    async def _fire_sound_choices(self, update: Update) -> None:
        src = ["Pexels şömine videolarının gerçek sesi"] + (["Freesound CC0 kayıtları"]
                                                         if CONFIG.freesound_api_key else [])
        await update.message.reply_text(f"🔎 Gerçek şömine sesleri aranıyor ({' + '.join(src)}); her biri "
                                        "çıtırtıya göre ölçülüyor. 2-4 dk sürebilir…")
        cands = await self.run_heavy("ateş sesi adayları", lambda progress: firesound.find_candidates())
        if not cands:
            await update.message.reply_text(
                "😕 Yeterince çıtırtılı gerçek kayıt bulunamadı. En iyi sonuç için telefonla şöminenin yanında "
                "30-60 sn kayıt alıp bota ses dosyası olarak gönderin." +
                ("" if CONFIG.freesound_api_key else "\nℹ️ Railway'e FREESOUND_API_KEY eklenirse binlerce CC0 "
                 "şömine kaydı da aranır (ücretsiz: freesound.org/apiv2/apply)."))
            return
        for n, c in enumerate(cands, 1):
            preview = Path(c["path"]).with_suffix(".preview.mp3")
            await asyncio.to_thread(media.run, ["ffmpeg", "-y", "-i", c["path"], "-t", "30", "-c:a", "libmp3lame",
                                                "-b:a", "128k", str(preview)])
            with open(preview, "rb") as fh:
                await update.message.reply_audio(
                    fh, title=f"Ateş sesi {n}", caption=f"🔥 {n}. {c['title']}\n{c['source']} · "
                    f"{c['crackle']} çıtırtı/sn",
                    reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(f"✅ {n}. sesi kullan",
                                                                             callback_data=f"fs:{n}")]]))
            preview.unlink(missing_ok=True)

    STARS = {0: "🚫 kullanılmıyor", 1: "⭐", 2: "⭐⭐", 3: "⭐⭐⭐", 4: "⭐⭐⭐⭐", 5: "⭐⭐⭐⭐⭐"}

    def _rating_keyboard(self, bg) -> InlineKeyboardMarkup:
        bid = fireplace.bg_id(bg)
        return InlineKeyboardMarkup([
            [InlineKeyboardButton(f"{n}⭐", callback_data=f"bgr:{bid}:{n}") for n in range(1, 6)],
            [InlineKeyboardButton("🚫 Kullanma", callback_data=f"bgr:{bid}:0")]])

    async def on_bg_rating(self, q, raw: str) -> None:
        bid, _, score = raw.partition(":")
        bg = fireplace.find_by_id(bid)
        if not bg:
            await q.answer("Bu arka plan artık yok")
            return
        self.pipe.set_bg_rating(bg.name, int(score))
        await q.answer(f"Puan: {self.STARS[int(score)]}")
        base = (q.message.caption or "").split("\n🏷 Puan:")[0]
        try:
            await q.edit_message_caption(f"{base}\n🏷 Puan: {self.STARS[int(score)]}",
                                         reply_markup=self._rating_keyboard(bg))
        except Exception:  # noqa: BLE001 — aynı puana tekrar basılırsa Telegram "değişiklik yok" der
            pass

    async def _reply_background(self, msg, bg) -> None:
        loop = fireplace.loop_for(bg, (1920, 1080))
        note = ("Bu video(lar) varken fotoğraflar kullanılmaz. Videonun kendi sesi kullanılmaz; altına gerçek "
                "şömine sesi eklenir (/atessesi)." if bg.kind == "video" else
                "Fotoğraf hafif ışık titremesiyle döngüye çevrildi.")
        with open(loop, "rb") as fh:
            await msg.reply_video(fh, caption=f"✅ Arka plan eklendi: {bg.name}\n{note}\n"
                                              f"Toplam: {len(fireplace.backgrounds())} · /arkaplan\nPuan verin:",
                                  reply_markup=self._rating_keyboard(bg), read_timeout=120, write_timeout=120)

    async def cmd_video_link(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """/video <link> [link2 ...]: Drive/Dropbox/doğrudan linklerle büyük (4K, 300 MB+) videolar ekle."""
        msg = update.message
        links = [a for a in (msg.text or "").split() if a.startswith("http")]  # satır satır da yapıştırılabilir
        if not links:
            await msg.reply_text("Kullanım: /video <link> [link2 link3 …]\n"
                                 "Google Drive ya da Dropbox paylaşım linkleri; her biri ayrı satırda da olabilir.\n"
                                 "Drive'da dosyaları 'Bağlantıya sahip olan herkes' ile paylaşın.")
            return
        await msg.reply_text(f"⬇️ {len(links)} video sırayla indirilip 1080p'ye küçültülecek "
                             "(büyük dosyalarda her biri birkaç dakika)…")
        ok = 0
        for n, link in enumerate(links, 1):
            try:
                bg = await self.run_heavy(f"linkten arka plan {n}/{len(links)}",
                                          lambda progress, u=link: fireplace.import_url(u))
                await self._reply_background(msg, bg)
                ok += 1
            except Exception as e:  # noqa: BLE001
                log.exception("Linkten arka plan eklenemedi")
                await msg.reply_text(f"⚠️ {n}. video eklenemedi:\n{link[:80]}\n{str(e)[:400]}")
        if len(links) > 1:
            await msg.reply_text(f"✅ {ok}/{len(links)} video eklendi. Toplam arka plan: "
                                 f"{len(fireplace.backgrounds())} · /arkaplan")

    async def cmd_backgrounds(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if ctx.args and ctx.args[0] in ("yenile", "onizle", "önizle"):
            await self._refresh_backgrounds(update, ctx.args[1:])
            return
        if len(ctx.args) == 2 and ctx.args[0] == "sil":
            ok = fireplace.remove(ctx.args[1])
            await update.message.reply_text("🗑 Silindi." if ok else "Bulunamadı (repodaki varsayılan fotoğraf silinemez).")
            return
        bgs = fireplace.backgrounds()
        ratings = self.pipe.bg_ratings()
        lines = [f"{'🎬' if b.kind == 'video' else '🖼'} <code>{html.escape(b.name)}</code> "
                 f"{self.STARS[ratings.get(b.name, 3)]}{'' if b.name in ratings else ' (puansız)'}"
                 + (" (varsayılan)" if b.path.parent == fireplace.BUNDLED_DIR else "") for b in bgs]
        state = "açık" if self.db.get_setting("fireplace") == "1" else "kapalı"
        await update.message.reply_html(
            f"<b>Şömine arka planları</b> (mod: {state}, çıtırtı: %{self.db.get_setting('fire_volume') or 0})\n"
            + ("\n".join(lines) or "Yok") +
            f"\nAğır çekim: {self.db.get_setting('bg_slow') or '1.0'}x"
            "\n\nYeni eklemek için bota video ya da fotoğraf gönderin. Silmek: /arkaplan sil &lt;ad&gt;\n"
            "Yeniden işle + önizleme ve puanlama: /arkaplan yenile [1.0–2.0]")

    async def _refresh_backgrounds(self, update: Update, args: list[str]) -> None:
        """/arkaplan yenile [yavaşlık]: şömine videolarını güncel ayarlarla yeniden işle, önizlemelerini gönder."""
        msg = update.message
        if args:
            try:
                slow = float(args[0].replace(",", "."))
                assert 1.0 <= slow <= 2.0
            except (ValueError, AssertionError):
                await msg.reply_text("Yavaşlık 1.0 ile 2.0 arasında olmalı (ör. /arkaplan yenile 1.25)")
                return
            self.db.set_setting("bg_slow", f"{slow:g}")
        self.pipe._sync_bg_slow()
        bgs = [b for b in fireplace.backgrounds() if b.path.parent != fireplace.BUNDLED_DIR or b.kind == "video"]
        if not bgs:
            await msg.reply_text("Yüklenmiş şömine videosu yok. /video <link> ile ekleyin.")
            return
        await msg.reply_text(f"🔄 {len(bgs)} arka plan {fireplace.BG_SLOW:g}x hızla yeniden işleniyor; "
                             "her biri hazır olunca önizlemesi gelecek…")
        for n, bg in enumerate(bgs, 1):
            try:
                prev = await self.run_heavy(f"arka plan {n}/{len(bgs)}", lambda progress, b=bg: fireplace.preview_of(b))
                loop_len = media.duration(fireplace.loop_for(bg, (1920, 1080)))
                score = self.pipe.bg_ratings().get(bg.name)
                with open(prev, "rb") as fh:
                    await msg.reply_video(fh, supports_streaming=True, read_timeout=120, write_timeout=120,
                                          reply_markup=self._rating_keyboard(bg),
                                          caption=f"🎬 {n}/{len(bgs)} · {bg.name}\n"
                                                  f"{'🐢 ' + format(fireplace.BG_SLOW, 'g') + 'x ağır çekim · ' if bg.kind == 'video' and fireplace.BG_SLOW > 1 else ''}"
                                                  f"döngü {loop_len:.0f} sn (uzun videolarda bu döngü tekrar eder)"
                                                  + (f"\n🏷 Puan: {self.STARS[score]}" if score is not None else
                                                     "\nPuan verin (yüksek puanlılar daha sık kullanılır):"))
            except Exception as e:  # noqa: BLE001
                log.exception("Arka plan yenilenemedi")
                await msg.reply_text(f"⚠️ {bg.name} işlenemedi: {str(e)[:300]}")
        await msg.reply_text("✅ Bitti. Daha yavaş/hızlı denemek için: /arkaplan yenile 1.0 · 1.25 · 1.5\n"
                             "Seçtiğiniz değer kaydedildi; yeni uzun videolarda bu kullanılır.")

    async def cmd_library(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        lines = []
        for s in active_styles():
            unused, reusable = self.pipe.library_tracks(s.key)
            if unused or reusable:
                mins = sum(t["duration"] for t in unused + reusable) / 60
                lines.append(f"🎹 {s.label}: {len(unused)} yeni · {len(reusable)} tekrar kullanılabilir "
                             f"(~{mins:.0f} dk)")
        await update.message.reply_html(
            "<b>Parça kütüphanesi</b>\n" + ("\n".join(lines) or "Henüz parça yok.") +
            f"\n\nMix'in en fazla %{self.db.get_setting('mix_reuse_pct')}'i yayınlanmış parçalardan oluşur; "
            "hiç yayınlanmamış parçalar (reddedilen / yarıda kalan mixlerden) önce kullanılır.")

    async def cmd_pause(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        self.db.set_setting("paused", "1")
        await update.message.reply_text("⏸ Otomasyon duraklatıldı. Elle /uret hâlâ çalışır. Sürdürmek: /devam")

    async def cmd_resume(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        self.db.set_setting("paused", "0")
        await update.message.reply_text("▶️ Otomasyon sürüyor.")

    # ------------------------------------------------------------------ jobs
    async def job_reschedule(self, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """Gece yarısı: yoğun dönem başladı/bittiyse üretim saatlerini yeniden kur; diski temizle."""
        self.schedule_jobs()
        try:
            await asyncio.to_thread(self.pipe.housekeeping)
        except Exception as e:  # noqa: BLE001
            log.warning("Disk temizliği yapılamadı: %s", e)

    async def job_daily(self, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if self.paused():
            return
        slot = (ctx.job.data if ctx and ctx.job else 0) or 0
        boost = self.pipe.boost_active()
        if slot > 0 and not boost:
            return  # yoğun dönem bitti: yalnızca ana saat çalışır
        today = datetime.now(self.tz).date()
        autos_today = sum(1 for r in self.db.query(
            "SELECT created_at FROM videos WHERE kind = 'daily' AND COALESCE(source, 'auto') = 'auto' "
            "AND status NOT IN ('rejected', 'failed') ORDER BY id DESC LIMIT 5")
            if parse_iso(r["created_at"]).astimezone(self.tz).date() == today)
        if boost:
            if autos_today > slot:
                return  # bu saatin videosu zaten üretilmiş
        else:
            if autos_today:
                return
            if not self.pipe.daily_due():
                return  # daily_every_days dolmadı (romantic: 3 günde bir)
        await self.do_auto_daily()

    async def do_auto_daily(self) -> None:
        """Önce kullanılmamış hazır parçalar (kredisiz); bitince kredi yeterliyse yeni parça."""
        if not self.pipe.unused_tracks() and CONFIG.elevenlabs_api_key:
            reserve = int(self.db.get_setting("credit_reserve") or 0)
            try:
                left, _ = await asyncio.to_thread(elevenlabs_credits)
            except Exception as e:  # noqa: BLE001 — okunamazsa üretim denenir
                log.warning("ElevenLabs kredisi okunamadı: %s", e)
                left = None
            if left is not None and left < reserve:
                today = datetime.now(self.tz).date().isoformat()
                if self.db.get_setting("credit_warned") != today:
                    self.db.set_setting("credit_warned", today)
                    await self.notify(
                        f"⛽ ElevenLabs kredisi azaldı ({left:,} < {reserve:,}); yeni parça üretimi durduruldu.\n"
                        "Kota yenilenince otomatik devam eder. Bu arada /parcalar ya da /derleme kredisiz çalışır. "
                        "Eşiği değiştirmek: /ayar credit_reserve 5000")
                return
        try:
            vid = await self.run_heavy("otomatik video", self.pipe.create_auto_daily)
            await self.send_card(vid)
        except Exception as e:  # noqa: BLE001
            log.exception("Otomatik üretim hatası")
            await self.notify(f"⚠️ Otomatik video üretilemedi:\n<code>{html.escape(str(e)[:800])}</code>")

    async def cmd_boost(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """/yogun [gün|kapat]: belirtilen gün boyunca günde 2 video."""
        arg = (ctx.args[0].lower() if ctx.args else "30")
        if arg in ("kapat", "0", "off"):
            self.db.set_setting("boost_until", "")
            self.schedule_jobs()
            await update.message.reply_text("⏹ Yoğun dönem kapatıldı; normal düzen (3 günde bir) sürüyor.")
            return
        if not arg.isdigit() or not 1 <= int(arg) <= 90:
            await update.message.reply_text("Kullanım: /yogun 30 (1–90 gün) · /yogun kapat")
            return
        until = datetime.now(self.tz).date() + timedelta(days=int(arg) - 1)
        self.db.set_setting("boost_until", until.isoformat())
        self.schedule_jobs()
        unused = len(self.pipe.unused_tracks())
        gens = self.db.get_setting("boost_generate_times")
        pubs = self.db.get_setting("boost_publish_times")
        await update.message.reply_html(
            f"🚀 <b>Yoğun dönem</b>: {until:%d.%m.%Y} tarihine kadar günde 2 video.\n"
            f"Üretim: {gens} · Yayın: {pubs}\n"
            f"Önce {unused} kullanılmamış hazır parça videoya çevrilecek (kredisiz), sonra yeni parça üretilecek.\n"
            f"Kredi {int(self.db.get_setting('credit_reserve') or 0):,} altına inerse yeni üretim durur ve haber veririm.\n"
            "Kapatmak: /yogun kapat")

    async def job_mix(self, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if self.paused() or not self.pipe.mix_due():
            return
        if self.db.one("SELECT id FROM videos WHERE kind = 'mix' AND status IN ('pending', 'building')"):
            return  # önceki mix hâlâ onay bekliyor
        await self.do_mix()

    async def job_prune(self, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        try:
            n = await asyncio.to_thread(self.pipe.prune_library)
            if n:
                log.info("Kütüphaneden %s eski parça sesi silindi", n)
        except Exception as e:  # noqa: BLE001
            log.warning("Kütüphane temizliği başarısız: %s", e)

    async def job_compilation(self, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if self.paused() or not self.pipe.compilation_due():
            return
        if not self.pipe.compilation_ready():  # parça birikene kadar sessizce bekle (her hafta hata atmasın)
            log.info("Derleme için yeterli parça yok; bekleniyor")
            return
        if self.db.one("SELECT id FROM videos WHERE kind = 'compilation' AND status IN ('pending', 'building')"):
            return
        await self.do_compilation()

    async def job_stats(self, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        try:
            n = await asyncio.to_thread(self.pipe.refresh_stats)
            if n and self.db.get_setting("warned_yt_expired") == "1":   # bağlantı başka yoldan düzeldi
                self.db.set_setting("warned_yt_expired", "0")
        except Exception as e:  # noqa: BLE001
            log.warning("İstatistik güncellenemedi: %s", e)
            if youtube.is_expired_error(e) and self.db.get_setting("warned_yt_expired") != "1":
                self.db.set_setting("warned_yt_expired", "1")
                await self.notify(f"⚠️ {self.YT_EXPIRED}")
            return
        locked = self.pipe.locked_private()
        if locked and self.db.get_setting("warned_locked") != "1":
            self.db.set_setting("warned_locked", "1")
            await self.notify(
                "⚠️ Yayın zamanı geçtiği halde <b>gizli (private)</b> kalan videolar var. Bu genellikle Google Cloud "
                "projesinin YouTube API denetiminden (audit) geçmediği anlamına gelir. README'deki "
                "'API Audit' adımına bakın. Videoları geçici olarak YouTube Studio'dan elle herkese açık yapabilirsiniz.")

    async def job_reminders(self, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        now = utcnow()
        remind_h = self.db.get_int("reminder_hours")
        auto_h = self.db.get_int("auto_approve_hours")
        yt_down = self.db.get_setting("warned_yt_expired") == "1"   # bağlantı yokken otomatik yükleme denenmez
        for r in self.db.pending():
            age = now - parse_iso(r["created_at"])
            if auto_h > 0 and not yt_down and age >= timedelta(hours=auto_h) and not self.busy.locked():
                await self.notify(f"⏱ #{r['id']} {auto_h} saattir cevapsız; ayar gereği otomatik onaylanıyor.")
                await self.do_approve(r["id"])
                continue
            last = parse_iso(r["last_reminder_at"]) or parse_iso(r["created_at"])
            if remind_h > 0 and not yt_down and now - last >= timedelta(hours=remind_h):
                self.db.update_video(r["id"], last_reminder_at=now.isoformat(timespec="seconds"))
                await self.app.bot.send_message(
                    next(iter(CONFIG.admin_ids)),
                    f"🔔 #{r['id']} hâlâ onay bekliyor: {r['title']}",
                    reply_markup=self._keyboard(r["id"], r["kind"]))

    async def job_weekly(self, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        week_ago = (utcnow() - timedelta(days=7)).isoformat(timespec="seconds")
        rows = self.db.query("SELECT * FROM videos WHERE youtube_id IS NOT NULL AND publish_at >= ? "
                             "ORDER BY views DESC", (week_ago,))
        if not rows:
            await self.notify("📊 Haftalık rapor: bu hafta yayınlanan video yok.")
            return
        total = sum(r["views"] for r in rows)
        best = rows[0]
        await self.notify(
            f"📊 <b>Haftalık rapor</b>\n{len(rows)} video · toplam 👁 {total:,}\n"
            f"🏆 En iyi: {html.escape(best['title'] or '')} ({best['views']:,} izlenme, "
            f"{STYLE_BY_KEY[best['style_key']].label if best['style_key'] in STYLE_BY_KEY else '-'})\n"
            "Stil seçimi bu verilere göre otomatik ağırlıklandırılıyor.")

    def run(self) -> None:
        self.app.run_polling(allowed_updates=Update.ALL_TYPES)


def validate_setting(key: str, value: str) -> str | None:
    if key == "compilation_fill":
        return None if value in ("repeat", "generate") else "repeat ya da generate olmalı"
    if key == "boost_until":
        if value in ("", "-"):
            return None
        try:
            datetime.strptime(value, "%Y-%m-%d")
            return None
        except ValueError:
            return "YYYY-AA-GG biçiminde olmalı (ör. 2026-12-05) ya da /yogun 30 kullanın"
    if key in ("boost_generate_times", "boost_publish_times"):
        import re
        return None if re.fullmatch(r"\d{1,2}:\d{2}(,\s*\d{1,2}:\d{2})*", value) else "ör. 09:00,16:00"
    if key == "bg_slow":
        try:
            return None if 1.0 <= float(value.replace(",", ".")) <= 2.0 else "1.0–2.0 arası olmalı"
        except ValueError:
            return "sayı olmalı (ör. 1.25)"
    if key == "scene_loop":
        return None if value in ("auto", "pingpong", "sequence", "loop") else "auto, pingpong, sequence ya da loop"
    if key == "own_video_themes":
        from .themes import THEME_BY_KEY as _TB
        bad = [x for x in value.replace(" ", "").split(",") if x and x not in _TB]
        return f"bilinmeyen tema: {', '.join(bad)} (/temalar)" if bad else None
    if key == "xmas_visual":
        return None if value in ("real", "street", "room", "both", "painting") else \
            "street, room, both ya da painting olmalı"
    if key == "long_focus_series":
        from .series import SERIES_BY_KEY as _SB
        bad = [x for x in value.replace(" ", "").split(",") if x and x not in _SB]
        return f"bilinmeyen seri: {', '.join(bad)} (romance, jazz, sleep, relax)" if bad else None
    if key == "own_video_min_rating":
        return None if value in ("1", "2", "3", "4", "5") else "1-5 arası olmalı"
    if key == "daily_visual":
        ok = ("both", "scene", "collage", "fireplace", "image")
        return None if value in ok else "both, scene, collage, fireplace ya da image olmalı"
    if key.endswith("_time"):
        try:
            hh, mm = (int(x) for x in value.split(":"))
            assert 0 <= hh < 24 and 0 <= mm < 60
        except (ValueError, AssertionError):
            return "SS:DD biçiminde olmalı (ör. 09:00)"
        return None
    if not value.isdigit():
        return "pozitif tam sayı olmalı"
    n = int(value)
    if key in ("make_shorts", "paused", "cinematic", "scene_people", "long_focus_titles") and n not in (0, 1):
        return "0 veya 1 olmalı"
    if key in ("daily_min_sec", "daily_max_sec") and not 60 <= n <= 600:
        return "60–600 sn arası olmalı"
    if key == "short_seconds" and not 15 <= n <= 59:
        return "15–59 sn arası olmalı"
    if key in ("compilation_min_min", "compilation_max_min", "sleep_compilation_min_min",
               "sleep_compilation_max_min") and not 10 <= n <= 480:
        return "10–480 dk arası olmalı"
    if key == "compilation_min_tracks" and not 1 <= n <= 30:
        return "1–30 arası olmalı"
    if key in ("mix_min_min", "mix_max_min") and not 30 <= n <= 360:
        return "30–360 dk arası olmalı"
    if key == "mix_every_days" and not 1 <= n <= 30:
        return "1–30 gün arası olmalı"
    if key == "daily_every_days" and not 1 <= n <= 14:
        return "1–14 gün arası olmalı"
    if key == "mix_reuse_pct" and not 0 <= n <= 80:
        return "0–80 arası olmalı"
    if key in ("fireplace", "publish_roll", "bg_rotate") and n not in (0, 1):
        return "0 veya 1 olmalı"
    if key in ("bg_rotate_min_min", "bg_rotate_max_min") and not 5 <= n <= 120:
        return "5–120 dk arası olmalı"
    if key in ("fire_volume", "rain_volume") and not 0 <= n <= 100:
        return "0–100 arası olmalı"
    if key == "soft_master" and n not in (0, 1):
        return "0 veya 1 olmalı"
    if key == "mix_crossfade_sec" and not 4 <= n <= 20:
        return "4–20 sn arası olmalı"
    if key == "compilation_every_days" and not 1 <= n <= 90:
        return "1–90 gün arası olmalı"
    return None


def elevenlabs_credits() -> tuple[int, int]:
    """ElevenLabs hesabında (kalan, aylık limit) kredi."""
    import requests
    r = requests.get("https://api.elevenlabs.io/v1/user/subscription",
                     headers={"xi-api-key": CONFIG.elevenlabs_api_key}, timeout=15)
    r.raise_for_status()
    d = r.json()
    used, limit = int(d.get("character_count", 0)), int(d.get("character_limit", 0))
    return max(0, limit - used), limit
