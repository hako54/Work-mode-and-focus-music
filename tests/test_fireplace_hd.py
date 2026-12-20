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


def _fireplace(path: Path) -> Path:
    """Koyu taş şömine gövdesi, ortasında ateş (karenin ~%15'i)."""
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=c=0x3a3632:size=640x360:rate=30:duration=8",
                    "-vf", "drawbox=x=220:y=170:w=200:h=110:color=0xff6a10:t=fill,noise=alls=15:allf=t",
                    "-pix_fmt", "yuv420p", str(path)], check=True)
    return path


def test_fireplace_must_be_visible_not_only_flames(tmp_path):
    assert stock.fireplace_framing(_fireplace(tmp_path / "fp.mp4"))                     # şömine + ateş: kabul
    assert not stock.fireplace_framing(_clip(tmp_path / "fire.mp4", "0xff6a10"))         # yalnız alev: elenir
    assert not stock.fireplace_framing(_clip(tmp_path / "room.mp4", "0x404050"))         # ateş yok: elenir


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
