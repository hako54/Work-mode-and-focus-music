"""Uzun videolarda tekrar yok (en fazla 2 kez, farklı sırayla), benzer parça adı yok, gerçek yağmur sesi."""
import random
import subprocess
from pathlib import Path

import numpy as np
import pytest

from app import media, profiles, rainsound
from app.db import Database
from app.pipeline import Pipeline
from app.styles import ROMANTIC_STYLES, STYLE_BY_KEY, build_music_prompt
from tests.test_pipeline import FakeMusic


@pytest.fixture(autouse=True)
def romantic():
    profiles.set_active("romantic")
    yield
    profiles.set_active(None)


@pytest.fixture
def pipe(tmp_path, monkeypatch):
    db = Database(tmp_path / "v.db")
    monkeypatch.setattr("app.pipeline.get_provider", lambda: FakeMusic())
    db.set_setting("daily_min_sec", "60")
    db.set_setting("daily_max_sec", "60")
    db.set_setting("daily_visual", "fireplace")
    return Pipeline(db)


def test_sequence_never_plays_a_track_three_times(pipe):
    base = [{"id": i, "duration": 300} for i in range(5)]
    chosen, total = pipe._sequence(base, 10 * 3600, 6, random.Random(1))
    ids = [c["id"] for c in chosen]
    assert max(ids.count(i) for i in range(5)) <= 2                  # en fazla 2 kez
    assert ids[:5] == [0, 1, 2, 3, 4] and ids[5:] != ids[:5]          # ikinci tur farklı sırayla
    assert all(a != b for a, b in zip(ids, ids[1:]))                  # aynı parça art arda yok
    assert total < 10 * 3600                                          # yetmezse video kısalır


def test_compilation_uses_library_tracks_before_repeating(pipe):
    db = pipe.db
    for _ in range(3):
        v = pipe.create_daily(series_key="jazz")
        pipe.approve(v)
        db.update_video(v, status="published", views=5)
    for _ in range(3):                                                # yayınlanmamış ama hazır jazz parçaları
        pipe.create_daily(series_key="jazz")
    db.set_setting("compilation_min_tracks", "3")
    db.set_setting("compilation_min_min", "5")
    db.set_setting("compilation_max_min", "5")
    vid = pipe.create_compilation(series_key="jazz")
    ids = [r["track_id"] for r in db.query("SELECT track_id FROM compilation_tracks WHERE video_id = ? "
                                           "ORDER BY position", (vid,))]
    assert len(set(ids)) >= 5 and max(ids.count(i) for i in ids) <= 2


def test_track_names_do_not_look_alike(pipe):
    db = pipe.db
    db.add_track(style_key=ROMANTIC_STYLES[0].key, prompt="p", name="Lamplight and Rain")
    rng = random.Random(3)
    name = pipe.unique_track_name(rng, "Lamplight Over Rain")
    assert name != "Lamplight Over Rain" and not name.lower().startswith("lamplight")
    assert pipe.unique_track_name(rng, "Velvet Hour") == "Velvet Hour"


def test_music_prompt_forbids_fake_rain():
    p = build_music_prompt(STYLE_BY_KEY["rainy_jazz_night"], random.Random(1))
    assert "no rain" in p and "with rain" not in p and "rain ambience" not in p


def _audio(path: Path, src: str) -> Path:
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", src, "-t", "20", str(path)], check=True)
    return path


def test_rain_score_prefers_steady_broadband_rain(tmp_path):
    rain = rainsound.rain_score(_audio(tmp_path / "rain.wav", "anoisesrc=c=pink:a=0.3:d=20"))
    tone = rainsound.rain_score(_audio(tmp_path / "tone.wav", "sine=f=440:d=20"))
    assert rain[0] >= rainsound.MIN_RAIN > tone[0]


def test_rainy_style_gets_real_rain_bed(pipe, monkeypatch):
    from app import fireplace
    pipe.db.set_setting("fireplace", "0")
    pipe.db.set_setting("daily_visual", "image")
    calls = []
    orig = media.add_bed
    monkeypatch.setattr(media, "add_bed", lambda src, bed, out, vol, soft=True: calls.append(bed.name) or
                        orig(src, bed, out, vol, soft))
    pipe.create_daily("rainy_jazz_night", series_key="jazz", theme_key="cafe")
    assert calls and calls[-1].startswith("rain_")
    assert fireplace.rain_bed().exists()
