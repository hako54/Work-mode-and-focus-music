"""Çok dilli başlık/açıklama, kar yağan pencereli oda animasyonu, 7/24 canlı yayın komutu."""
import dataclasses
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from app import fx, livestream, metadata, paintings


def test_split_description_keeps_tracklist_and_links():
    body, tail = metadata.split_description("Warm piano.\n\nTracklist:\n00:00 A\n\n🔔 Subscribe: x")
    assert body == "Warm piano." and tail.startswith("\n\nTracklist:")


def test_localize_uses_claude_and_keeps_tail(monkeypatch):
    class Resp:
        stop_reason = "end_turn"
        parsed_output = metadata.Localizations(items=[
            metadata.LocalizedText(lang="tr", title="Şömine Başında Caz 🔥", description="Sıcak piyano."),
            metadata.LocalizedText(lang="xx", title="ignored", description="-")])

    class Client:
        class messages:  # noqa: N801
            @staticmethod
            def parse(**k):
                assert "Turkish" in k["messages"][0]["content"]
                return Resp()
    monkeypatch.setattr(metadata, "_client", lambda: Client())
    loc = metadata.localize("Jazz by the Fire 🔥", "Warm piano.\n\nTracklist:\n00:00 A")
    assert list(loc) == ["tr"] and loc["tr"]["title"] == "Şömine Başında Caz 🔥"
    assert loc["tr"]["description"].endswith("Tracklist:\n00:00 A")       # tracklist çevrilmez, korunur


def test_localize_without_key_is_empty(monkeypatch):
    monkeypatch.setattr(metadata, "_client", lambda: None)
    assert metadata.localize("t", "d") == {}


def _room(path: Path) -> Path:
    a = np.zeros((540, 960, 3), np.float32)
    a[...] = (0.45, 0.30, 0.18)                        # sıcak oda
    a[60:330, 420:900] = (0.72, 0.75, 0.80)            # kar yağan pencere (serin gri)
    a[380:460, 150:260] = (1.0, 0.6, 0.2)              # şömine ateşi
    Image.fromarray((a * 255).astype(np.uint8)).save(path)
    return path


def test_indoor_masks_put_snow_in_window_and_flicker_on_fire(tmp_path):
    outside, fire = fx.indoor_masks(_room(tmp_path / "room_1.png"))
    assert outside[150:250, 500:800].mean() > 0.8 and outside[400:500, 0:300].mean() < 0.1
    assert fire[400:440, 170:240].mean() > 0.5 and fire[100:200, 500:800].mean() < 0.05
    out = fx.painting_loop(tmp_path / "room_1.png", tmp_path / "loop.mp4", (640, 360), length=3.0, indoor=True)
    assert out.exists()
    assert paintings.is_room(tmp_path / "room_1.png") and not paintings.is_room(tmp_path / "village.png")


def test_rooms_need_stability_key(tmp_path, monkeypatch):
    import app.pipeline as pl
    from app.db import Database
    monkeypatch.setattr(pl, "CONFIG", dataclasses.replace(pl.CONFIG, stability_api_key=""))
    with pytest.raises(ValueError, match="STABILITY"):
        pl.Pipeline(Database(tmp_path / "x.db")).make_rooms(1)


def test_livestream_command_and_key(monkeypatch, tmp_path):
    monkeypatch.delenv("YOUTUBE_STREAM_KEY", raising=False)
    with pytest.raises(ValueError, match="YOUTUBE_STREAM_KEY"):
        livestream.LiveStream().start(tmp_path / "v.mp4")
    cmd = livestream.build_cmd(Path("/d/live.mp4"), None, "abcd-1234")
    assert cmd[cmd.index("-c:v") + 1] == "copy" and "-stream_loop" in cmd and "0:a:0" in cmd
    assert cmd[-1] == "rtmp://a.rtmp.youtube.com/live2/abcd-1234"
    with_bed = livestream.build_cmd(Path("/d/live.mp4"), Path("/d/fire.m4a"), "k")
    assert "1:a:0" in with_bed and with_bed.count("-stream_loop") == 2


def test_stream_url_pasted_instead_of_key_is_caught():
    assert "URL" in livestream.key_problem("rtmp://a.rtmp.youtube.com/live2")
    assert "URL" in livestream.key_problem("rtmp://a.rtmp.youtube.com/live2/")
    assert livestream.key_problem("abcd-efgh-ijkl-mnop-qrst") is None
    assert livestream.key_problem("rtmp://a.rtmp.youtube.com/live2/abcd-efgh-ijkl-mnop") is None
    assert livestream.output_url("rtmp://a.rtmp.youtube.com/live2/abcd-efgh") == "rtmp://a.rtmp.youtube.com/live2/abcd-efgh"
    assert livestream.output_url("abcd-efgh") == "rtmp://a.rtmp.youtube.com/live2/abcd-efgh"


def test_live_music_mix_uses_library_tracks_with_fire_bed(tmp_path, monkeypatch):
    import subprocess
    import app.pipeline as pl
    from app.db import Database
    db = Database(tmp_path / "x.db")
    p = pl.Pipeline(db)
    for i in range(3):
        f = tmp_path / f"t{i}.mp3"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"sine=f={300 + i * 100}:d=8", str(f)],
                       check=True)
        with db.tx() as c:
            c.execute("INSERT INTO tracks(style_key, prompt, theme, audio_path, duration_sec, created_at) VALUES "
                      "('x', 'p', 'fireplace', ?, 8, '2026-01-01')", (str(f),))
    fire = tmp_path / "fire.wav"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "anoisesrc=d=3:a=0.1", str(fire)], check=True)
    out = p.live_music_mix(fire, tmp_path / "live_music.m4a", hours=0.01)
    from app import media
    assert out.exists() and 15 < media.duration(out) < 40
    assert len(db.get_setting("live_tracks").split(",")) >= 3


def test_live_meta_rotates_titles_and_disclosure_text():
    t1, d1 = livestream.live_meta(True, 1)
    t2, _ = livestream.live_meta(True, 2)
    tf, df = livestream.live_meta(False, 1)
    assert t1 != t2 and "AI" in d1 and "no AI" in df and "Fireplace" in tf
    import datetime as dt
    ts, ds = livestream.live_meta(True, 1, today=dt.date(2026, 12, 30), scene="street")
    assert "Village" in ts and "Fireplace" not in ts and "illustrated with AI" in ds
    tr, dr = livestream.live_meta(False, 1, scene="room")
    assert "no AI" not in dr and "illustrated with AI" in dr


def test_update_live_sets_title_and_synthetic_flag():
    from app.youtube import YouTube
    sent = {}

    class Req:
        def __init__(self, r): self.r = r
        def execute(self): return self.r

    class Videos:
        def list(self, **k):
            return Req({"items": [{"snippet": {"title": "old", "categoryId": "10"},
                                   "status": {"privacyStatus": "public", "selfDeclaredMadeForKids": False}}]})
        def update(self, part, body):
            sent.update(body, part=part)
            return Req({})

    class Api:
        def videos(self): return Videos()

    yt = YouTube.__new__(YouTube)
    yt.api = Api()
    yt.update_live("vid1", "New title", "desc", synthetic=True)
    assert sent["snippet"]["title"] == "New title" and sent["status"]["containsSyntheticMedia"] is True
    assert sent["status"]["privacyStatus"] == "public" and "status" in sent["part"]


def test_romantic_live_scene_searches_wine_and_candles_first(tmp_path, monkeypatch):
    import app.pipeline as pl
    from app import stock
    from app.db import Database
    calls = []

    def fake(queries, dest, used, n, req, exc, **k):
        calls.append((queries, exc, k))
        return []
    monkeypatch.setattr(stock, "fetch_uhd_fireplaces", fake)
    monkeypatch.setattr(stock, "fetch_scene_clips", lambda *a, **k: [])
    p = pl.Pipeline(Database(tmp_path / "x.db"))
    assert p.fire_clips(tmp_path / "d", n=1, romantic=True) == []
    q, exc, k = calls[0]
    assert "wine by the fireplace" in q and "candle" not in exc and k["need_uhd"] is False
    assert "wine" in k["bonus_words"]
    assert "romantic fireplace" not in calls[1][0]          # ikinci deneme: klasik şömine


def test_new_year_titles_first_at_year_end():
    import datetime as dt
    t, _ = livestream.live_meta(True, 1, today=dt.date(2026, 12, 30))
    assert "New Year" in t and "2027" in t
    t2, _ = livestream.live_meta(True, 1, today=dt.date(2027, 3, 3))
    assert "New Year" not in t2


def test_real_flames_are_placed_inside_the_painted_fireplace(tmp_path):
    import subprocess
    room = tmp_path / "room_x.png"
    a = np.zeros((540, 960, 3), np.float32)
    a[...] = (0.30, 0.20, 0.14)
    a[300:420, 600:760] = (1.0, 0.6, 0.2)          # resimdeki şömine ateşi
    a[440:450, 100:106] = (1.0, 0.6, 0.2)          # küçük mum: seçilmemeli
    Image.fromarray((a * 255).astype(np.uint8)).save(room)
    x, y, w, h = fx._fire_box(fx.indoor_masks(room)[1])
    assert 0.58 < x < 0.64 and 0.45 < y < 0.58 and 0.15 < w < 0.22
    fire = tmp_path / "fire.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=0xff8020:s=320x180:d=2", "-pix_fmt",
                    "yuv420p", str(fire)], check=True)
    base = fx.painting_loop(room, tmp_path / "base.mp4", (640, 360), length=2.0, indoor=True)
    out = fx.fire_composite(base, fire, room, tmp_path / "comp.mp4", size=(640, 360))
    from app import media
    assert out.exists() and abs(media.duration(out) - media.duration(base)) < 0.2


def test_ember_scene_prefers_dark_rooms_with_wide_fire(tmp_path):
    import subprocess
    from app import stock
    dark = tmp_path / "dark.mp4"
    bright = tmp_path / "bright.mp4"
    flames = "drawbox=x=10:y=50:w=140:h=20:color=0xff7a20:t=fill"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=0x0c0806:s=160x90:d=1", "-vf",
                    flames, "-pix_fmt", "yuv420p", str(dark)], check=True)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=0xd8d0c8:s=160x90:d=1", "-vf",
                    "drawbox=x=70:y=50:w=20:h=20:color=0xff7a20:t=fill", "-pix_fmt", "yuv420p", str(bright)],
                   check=True)
    assert stock.ember_score(dark) > 0.8 > stock.ember_score(bright)


def test_live_fire_only_mode_command_uses_ember_search(tmp_path, monkeypatch):
    import app.pipeline as pl
    from app.db import Database
    calls = []
    monkeypatch.setattr(pl.stock, "fetch_uhd_fireplaces", lambda q, *a, **k: calls.append((q, k)) or [])
    monkeypatch.setattr(pl.stock, "fetch_scene_clips", lambda *a, **k: [])
    pl.Pipeline(Database(tmp_path / "x.db")).fire_clips(tmp_path / "d", n=1, ember=True)
    assert "linear fireplace" in calls[0][0] and calls[0][1]["prefer_dark"] is True
