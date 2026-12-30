"""7/24 YouTube canlı yayını: hazır bir döngüyü (ör. şömine + kendi çıtırtısı) sonsuza kadar RTMP ile gönderir.

Görüntü yeniden kodlanmaz (-c:v copy): sunucu neredeyse hiç zorlanmaz. Ses AAC'ye çevrilir. ffmpeg düşerse
kendiliğinden yeniden başlar. Yayın anahtarı Railway'de YOUTUBE_STREAM_KEY değişkeninde durur.
"""
from __future__ import annotations

import logging
import os
import subprocess
import threading
import time
from pathlib import Path

log = logging.getLogger(__name__)

RTMP_URL = "rtmp://a.rtmp.youtube.com/live2"


def stream_key() -> str:
    return os.environ.get("YOUTUBE_STREAM_KEY", "").strip()


def key_problem(key: str) -> str | None:
    """Yaygın yapıştırma hataları: anahtar yerine yayın URL'si vb."""
    if not key:
        return "YOUTUBE_STREAM_KEY boş."
    tail = key.rstrip("/").rsplit("/", 1)[-1] if key.startswith("rtmp") else key
    if key.startswith("rtmp") and tail in ("live2", "live", ""):
        return ("YOUTUBE_STREAM_KEY'e yayın anahtarı yerine Yayın URL'si yapıştırılmış. Studio'da 'Yayın anahtarı' "
                "kutusunun yanındaki Kopyala ile anahtarı (xxxx-xxxx-xxxx-xxxx-xxxx) alıp değişkeni değiştirin.")
    if " " in tail or len(tail) < 8:
        return "YOUTUBE_STREAM_KEY geçersiz görünüyor; Studio'daki 'Yayın anahtarı'nı yeniden kopyalayın."
    return None


def output_url(key: str) -> str:
    """Anahtar ya da (yanlışlıkla) anahtarlı tam URL verildiyse doğru RTMP adresi."""
    if key.startswith("rtmp"):
        return key
    return f"{RTMP_URL}/{key}"


def build_cmd(video: Path, audio: Path | None, key: str) -> list[str]:
    """Döngü videosu (kendi sesiyle ya da ayrı ses döngüsüyle) -> YouTube RTMP."""
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-re", "-stream_loop", "-1", "-i", str(video)]
    if audio is not None:
        cmd += ["-stream_loop", "-1", "-i", str(audio), "-map", "0:v:0", "-map", "1:a:0"]
    else:
        cmd += ["-map", "0:v:0", "-map", "0:a:0"]
    cmd += ["-c:v", "copy", "-c:a", "aac", "-b:a", "160k", "-ar", "44100", "-ac", "2",
            "-f", "flv", output_url(key)]
    return cmd


class LiveStream:
    def __init__(self) -> None:
        self.proc: subprocess.Popen | None = None
        self.thread: threading.Thread | None = None
        self.stop_flag = threading.Event()
        self.video: Path | None = None
        self.audio: Path | None = None
        self.started_at: float | None = None
        self.restarts = 0
        self.last_error = ""

    @property
    def running(self) -> bool:
        return self.thread is not None and self.thread.is_alive()

    def start(self, video: Path, audio: Path | None = None) -> None:
        key = stream_key()
        if not key:
            raise ValueError("Railway'e YOUTUBE_STREAM_KEY eklenmeli (YouTube Studio → Canlı yayına geç → Yayın → "
                             "Yayın anahtarı).")
        if problem := key_problem(key):
            raise ValueError(problem)
        self.stop()
        self.video, self.audio = video, audio
        self.stop_flag.clear()
        self.restarts = 0
        self.started_at = time.time()
        self.thread = threading.Thread(target=self._run, args=(key,), daemon=True)
        self.thread.start()

    def _run(self, key: str) -> None:
        while not self.stop_flag.is_set():
            cmd = build_cmd(self.video, self.audio, key)
            log.info("Canlı yayın başlıyor: %s", self.video.name if self.video else "?")
            self.proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            _, err = self.proc.communicate()
            if self.stop_flag.is_set():
                break
            self.last_error = (err or b"").decode(errors="replace")[-400:].replace(key, "<anahtar>")
            self.restarts += 1
            if self.restarts >= 30 and time.time() - (self.started_at or 0) < 30 * 60:
                log.error("Canlı yayın 30 dk içinde 30 kez koptu; durduruldu: %s", self.last_error)
                self.stop_flag.set()
                break
            log.warning("Canlı yayın koptu (%d. kez), 10 sn sonra yeniden: %s", self.restarts, self.last_error)
            self.stop_flag.wait(10)

    def stop(self) -> None:
        self.stop_flag.set()
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        if self.thread:
            self.thread.join(timeout=15)
        self.thread = None
        self.proc = None

    def status(self) -> str:
        if not self.running:
            return "kapalı"
        up = int(time.time() - (self.started_at or time.time()))
        return (f"yayında: {self.video.name if self.video else '?'} · {up // 3600} sa {up % 3600 // 60} dk"
                + (f" · {self.restarts} kez yeniden bağlandı" if self.restarts else ""))


TITLES_MUSIC = (
    "Romantic Fireplace Night 🍷🔥 Soft Piano & Jazz for Two | 24/7 Live",
    "Candlelight & Fireplace 🕯️🔥 Romantic Piano Music for Love & Relaxing | Live 24/7",
    "Cozy Fireplace & Soft Piano Jazz 🔥 24/7 Relaxing Music for Sleep, Study & Work",
    "Warm Fireplace Jazz Lounge 🔥 Smooth Piano & Crackling Fire | 24/7 Live",
    "Winter Night by the Fire ❄️🔥 Soft Jazz Piano for Relaxing & Sleep | Live 24/7",
    "Fireside Piano Evenings 🔥 Calm Romantic Music & Crackling Fire | 24/7 Live",
)
TITLES_FIRE = (
    "Dark Cozy Fireplace 🔥 Soft Crackling Fire Sounds for Deep Sleep & Calm | 24/7 Live",
    "Warm Fireplace Glow 🔥 Gentle Crackling Fire for Stress Relief & Quiet Nights | 24/7 Live",
    "Cozy Fireplace 🔥 24/7 Crackling Fire Sounds for Sleep & Relaxation",
    "Crackling Fireplace Live 🔥 Real Fire Sounds, No Music | 24/7",
    "Warm Fireplace Ambience 🔥 Relaxing Fire Crackle for Deep Sleep | 24/7 Live",
)


def _season(today=None) -> str | None:
    import datetime as _dt
    d = today or _dt.date.today()
    if (d.month == 12 and d.day >= 26) or (d.month == 1 and d.day <= 1):
        return "newyear"
    if d.month == 12:
        return "christmas"
    if d.month == 2 and 7 <= d.day <= 15:
        return "valentine"
    return None


def _seasonal_titles(music: bool, today=None) -> tuple[str, ...]:
    import datetime as _dt
    d = today or _dt.date.today()
    year = d.year + 1 if d.month == 12 else d.year
    s = _season(d)
    if s == "newyear":
        return ((f"New Year's Eve by the Fireplace {year} 🥂🔥 Romantic Piano & Soft Jazz | 24/7 Live",
                 f"Cozy New Year's Night {year} ✨🔥 Fireplace, Wine & Soft Piano for Two | Live 24/7")
                if music else
                (f"New Year's Eve Fireplace {year} 🥂🔥 Crackling Fire Sounds | 24/7 Live",))
    if s == "christmas":
        return (("Christmas Night by the Fireplace 🎄🔥 Romantic Piano & Soft Jazz | 24/7 Live",)
                if music else ("Christmas Fireplace 🎄🔥 Crackling Fire Sounds for Sleep | 24/7 Live",))
    if s == "valentine":
        return (("Valentine's Night by the Fireplace 🌹🔥 Romantic Piano for Two | 24/7 Live",)
                if music else ())
    return ()


def _village_titles(music: bool, today=None) -> tuple[str, ...]:
    import datetime as _dt
    d = today or _dt.date.today()
    year = d.year + 1 if d.month == 12 else d.year
    s = _season(d)
    if s == "newyear":
        return ((f"New Year's Eve in a Snowy Christmas Village {year} ❄️✨ Romantic Piano & Soft Jazz | 24/7 Live",
                 f"Snowy Village on New Year's Night {year} 🌙❄️ Soft Piano & Jazz | Live 24/7")
                if music else (f"Snowy Christmas Village on New Year's Eve {year} ❄️ Gentle Snowfall | 24/7 Live",))
    if s == "christmas":
        return (("Snowy Christmas Village at Night 🎄❄️ Soft Piano & Jazz | 24/7 Live",)
                if music else ("Snowy Christmas Village at Night 🎄❄️ Gentle Snowfall Ambience | 24/7 Live",))
    return (("Snowy Winter Village at Night ❄️ Soft Piano & Jazz for Relaxing | 24/7 Live",)
            if music else ("Snowy Winter Village ❄️ Gentle Snowfall Ambience | 24/7 Live",))


def live_meta(music: bool, n: int, today=None, scene: str = "fire") -> tuple[str, str]:
    """Canlı yayın başlığı ve açıklaması, ekrandaki sahneye göre (fire: gerçek şömine çekimi, room: şömineli oda
    görseli, street: karlı Noel kasabası tablosu). Yılbaşı/Noel/Sevgililer Günü'nde o güne özel başlıklar önce."""
    if scene == "street":
        titles = _village_titles(music, today)
    else:
        titles = _seasonal_titles(music, today) or (TITLES_MUSIC if music else TITLES_FIRE)
    title = titles[n % len(titles)]
    painted = scene in ("room", "street")
    if scene == "street":
        desc = ("A painted snowy Christmas village at night with gentle snowfall and twinkling lights, streaming "
                "24/7" + (" with soft piano and gentle jazz" if music else "") + ". Perfect for sleep, study, "
                "reading or a cozy winter evening.\n\n❄️ Falling snow and glowing windows\n"
                + ("🎹 Calm, warm music without lyrics\n" if music else "")
                + "🔁 The scene changes every few hours")
    elif music:
        desc = (("Settle in by a cozy fireplace room with real flames" if painted else
                 "Settle in by a real crackling fireplace")
                + " with soft piano and gentle jazz, streaming 24/7. "
                "Perfect for sleep, study, work, reading or a quiet evening at home.\n\n"
                "🔥 Real fire footage and natural fire sounds\n🎹 Calm, warm music without lyrics\n"
                "🔁 The scene and music change every few hours")
    else:
        desc = ("A real fireplace with natural crackling fire sounds, streaming 24/7 with no music. "
                "Perfect for sleep, relaxation, study and cozy evenings.\n\n"
                + ("🔥 Real fire footage and real fire sounds\n" if painted else
                   "🔥 Real fireplace footage and real fire sounds — no AI, no music\n")
                + "🔁 The scene changes every few hours")
    notes = []
    if painted:
        notes.append("The room and village scenes are illustrated with AI tools.")
    if music:
        notes.append("Music is composed with AI tools and curated for this channel.")
    if notes:
        desc += "\n\n" + " ".join(notes)
    tags = "#christmasvillage #snow" if scene == "street" else "#fireplace #cozy"
    return title, desc + f"\n\n{tags} #relaxingmusic #sleep #livestream"
