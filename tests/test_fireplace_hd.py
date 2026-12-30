"""Yakın plan şömine videosu: gerçek ateş çekimi seçimi, iyileştirilmiş döngü, 2-3 saat, AI beyanı doğru."""
import subprocess
from pathlib import Path

import pytest

from app import fireplace, media, profiles, stock
from app.db import Database
from app.pipeline import Pipeline
from tests.test_pipeline import FakeMusic


@pytest.fixture(autouse=True)
def romantic():
    profiles.set_active("romantic")
    yield
    profiles.set_active(None)


@pytest.fixture
def pipe(tmp_path, monkeypatch):
    db = Database(tmp_path / "f.db")
    monkeypatch.setattr("app.pipeline.get_provider", lambda: FakeMusic())
    db.set_setting("daily_min_sec", "60")
    db.set_setting("daily_max_sec", "60")
    return Pipeline(db)


def _clip(path: Path, color: str, secs: int = 8) -> Path:
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
                    f"color=c={color}:size=640x360:rate=30:duration={secs}", "-vf", "noise=alls=20:allf=t",
                    "-pix_fmt", "yuv420p", str(path)], check=True)
    return path


def _fireplace(path: Path, audio: Path | None = None, burning: bool = True) -> Path:
    """Koyu taş şömine gövdesi, ortasında titreyen ateş (karenin ~%15'i); istenirse çıtırtı sesiyle."""
    fire = "color=c=0xff6a10:size=200x110:rate=30:duration=10" + (",noise=alls=90:allf=t" if burning else "")
    cmd = ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=c=0x3a3632:size=640x360:rate=30:duration=10",
           "-f", "lavfi", "-i", fire]
    if audio:
        cmd += ["-i", str(audio)]
    cmd += ["-filter_complex", "[0][1]overlay=220:170,format=yuv420p[v]", "-map", "[v]"]
    if audio:
        cmd += ["-map", "2:a", "-c:a", "aac", "-shortest"]
    subprocess.run([*cmd, "-t", "10", str(path)], check=True)
    return path


def test_fireplace_must_be_visible_not_only_flames(tmp_path):
    assert stock.fireplace_framing(_fireplace(tmp_path / "fp.mp4"))                     # şömine + ateş: kabul
    assert not stock.fireplace_framing(_clip(tmp_path / "fire.mp4", "0xff6a10"))         # yalnız alev: elenir
    assert not stock.fireplace_framing(_clip(tmp_path / "room.mp4", "0x404050"))         # ateş yok: elenir
    assert not stock.fireplace_framing(_fireplace(tmp_path / "cold.mp4", burning=False))  # turuncu ama yanmıyor


def test_enhanced_fire_loop(tmp_path):
    out = fireplace.enhanced_fire_loop(_clip(tmp_path / "f.mp4", "0xff6a10"))
    assert out.exists() and 5 <= media.duration(out) <= 9
    assert fireplace.enhanced_fire_loop(tmp_path / "f.mp4") == out          # önbellekten


@pytest.mark.parametrize("music", [False, True])
def test_long_fireplace_video(pipe, monkeypatch, tmp_path, music):
    got = {}

    def clips(queries, dest, used, rng, n=3, **k):
        got.update(k)
        dest.mkdir(parents=True, exist_ok=True)
        return [stock.StockItem(f"v{i}", "video", _fireplace(dest / f"v{i}.mp4"), 1.0) for i in range(2)]
    monkeypatch.setattr(stock, "fetch_scene_clips", clips)
    monkeypatch.setattr(pipe, "FIRE_SEG_SEC", (5, 8))
    if music:
        for _ in range(2):
            pipe.create_daily(series_key="romance", theme_key="fireplace")
    vid = pipe.create_fireplace_long(with_music=music, minutes=1)
    v = pipe.db.video(vid)
    assert "fireplace" in got["require_words"] and "close-up" in got["exclude_words"]
    assert got["accept"] is stock.fireplace_framing
    assert v["status"] == "pending" and "Fireplace" in v["title"] and len(v["title"]) <= 100
    assert media.duration(Path(v["video_path"])) >= 55
    assert bool(v["ai_free"]) is (not music)                           # müziksiz: yapay zeka içeriği yok
    assert ("Music is composed with AI" in v["description"]) is music


def test_own_crackle_audio_stays_in_sync(pipe, monkeypatch, tmp_path):
    from tests.test_fireplace import _crackle
    clip = _fireplace(tmp_path / "own.mp4", audio=_crackle(tmp_path / "c.wav", seconds=12))
    loop, own = fireplace.fire_av_loop(clip)
    assert own                                                         # çekimin kendi çıtırtısı kullanılır
    wav = fireplace.loop_audio_exact(loop, tmp_path / "a.wav")
    vdur = float(subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                                 "stream=duration", "-of", "csv=p=0", str(loop)], capture_output=True,
                                text=True).stdout)
    assert abs(media.duration(wav) - vdur) < 0.002                     # saatlerce döngüde kayma olmaz

    monkeypatch.setattr(stock, "fetch_scene_clips",
                        lambda q, dest, used, rng, n=3, **k: [stock.StockItem("v9", "video", clip, 1.0)])
    items = pipe.fire_samples(tmp_path / "s", n=1)
    assert items and items[0]["own_audio"]
    pipe.choose_fireplace(1)
    assert pipe.chosen_fireplace()["own_audio"]
    vid = pipe.create_fireplace_long(minutes=1)
    assert media.duration(Path(pipe.db.video(vid)["video_path"])) >= 55


def test_dark_ember_fireplace_video_no_music(pipe, monkeypatch, tmp_path):
    def clips(queries, dest, used, rng, n=3, **k):
        dest.mkdir(parents=True, exist_ok=True)
        return [stock.StockItem("v1", "video", _fireplace(dest / "v1.mp4"), 1.0)]
    monkeypatch.setattr(stock, "fetch_scene_clips", clips)
    vid = pipe.create_fireplace_long(minutes=1, ember=True)
    v = pipe.db.video(vid)
    assert v["status"] == "pending" and bool(v["ai_free"])            # gerçek ateş + gerçek ses: yapay içerik yok
    assert any(v["title"].startswith(t[0][:12]) for t in pipe.EMBER_TEXTS) and len(v["title"]) <= 100
    assert media.duration(Path(v["video_path"])) >= 55
