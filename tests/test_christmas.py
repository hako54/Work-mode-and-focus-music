"""Noel tablo sahneleri (kar + pırıltı, kamera sabit) ve /noel uzun videosu."""
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from app import fx, media, paintings, profiles
from app.db import Database
from app.pipeline import Pipeline
from tests.test_pipeline import FakeMusic


@pytest.fixture(autouse=True)
def romantic():
    profiles.set_active("romantic")
    yield
    profiles.set_active(None)


def _painting(path: Path) -> Path:
    a = np.zeros((720, 1280, 3), np.uint8)
    a[..., 2] = 90                                   # gece mavisi
    rng = np.random.default_rng(1)
    for x, y in rng.integers(0, [1280, 720], size=(300, 2)):
        a[max(0, y - 2):y + 2, max(0, x - 2):x + 2] = (255, 220, 120)   # sıcak ışık noktaları
    Image.fromarray(a).save(path)
    return path


@pytest.fixture
def pipe(tmp_path, monkeypatch):
    db = Database(tmp_path / "x.db")
    monkeypatch.setattr("app.pipeline.get_provider", lambda: FakeMusic())
    monkeypatch.setattr(fx, "PAINTING_LOOP_SEC", 6.0)
    monkeypatch.setattr(paintings, "BUNDLED_DIR", tmp_path / "no_bundled")   # repodaki tablolar testte yok
    db.set_setting("daily_min_sec", "60")
    db.set_setting("daily_max_sec", "60")
    for p in paintings.paintings():
        p.unlink()
    yield Pipeline(db)
    for p in paintings.paintings():
        p.unlink()


def test_painting_loop_is_static_with_twinkles_and_snow(tmp_path):
    img = _painting(tmp_path / "v.png")
    pts = fx.light_points(img)
    assert len(pts) > 50                                          # ışık noktaları bulundu
    field = fx._Particles("snow", 6.0, size=(fx.PAINT_W, fx.PAINT_H), lights=pts)
    assert np.array_equal(field.frame(0.0), field.frame(6.0))     # döngü atlamaz
    assert not np.array_equal(field.frame(0.0), field.frame(1.0))
    out = fx.painting_loop(img, tmp_path / "loop.mp4", (640, 360), length=2.0)
    assert abs(media.duration(out) - 2.0) < 0.2


def test_paintings_library_and_daily_christmas_scene(pipe, tmp_path):
    with pytest.raises(ValueError):
        Image.new("RGB", (100, 100)).save(tmp_path / "tiny.png")
        paintings.add_file(tmp_path / "tiny.png")
    img = paintings.add_file(_painting(tmp_path / "village.png"))
    assert img.exists() and paintings.paintings() == [img]
    vid = pipe.create_daily(series_key="jazz", theme_key="christmas")
    d = Path(pipe.db.video(vid)["video_path"]).parent
    assert (d / "visual.txt").read_text() == "painting"
    assert pipe._collage(vid) and pipe._collage(vid, "v")
    assert not list(d.glob("thumb_src_*"))                        # kapak tablodan, stok fotoğraf yok
    assert pipe.theme_weights().get("christmas", 1) >= (4 if __import__("datetime").date.today().month == 12 else 1)


def test_christmas_long_video(pipe, tmp_path, monkeypatch):
    monkeypatch.setattr(pipe, "CONT_MIN_MIN", 1)
    monkeypatch.setattr(pipe, "CONT_MAX_MIN", 1)
    monkeypatch.setattr(pipe, "XMAS_SEG_SEC", (5, 8))
    with pytest.raises(ValueError, match="tablo"):
        pipe.create_christmas()
    paintings.add_file(_painting(tmp_path / "a.png"))
    b = np.array(Image.open(_painting(tmp_path / "b.png")))
    Image.fromarray(255 - b).save(tmp_path / "b2.png")
    paintings.add_file(tmp_path / "b2.png")
    vid = pipe.create_christmas(new_tracks=2)                     # 2 yeni Noel parçası üretilir
    v = pipe.db.video(vid)
    assert v["kind"] == "compilation" and v["status"] == "pending"
    assert "christmas" in v["title"].lower() and len(v["title"]) <= 100
    assert "#ChristmasMusic" in v["description"]
    xmas = pipe.db.query("SELECT id FROM tracks WHERE theme = 'christmas'")
    assert len(xmas) == 2
    assert media.duration(Path(v["video_path"])) >= 55


def test_bundled_paintings_are_available_and_hideable(tmp_path, monkeypatch):
    b = tmp_path / "bundled"
    b.mkdir()
    _painting(b / "christmas_a.png")
    monkeypatch.setattr(paintings, "BUNDLED_DIR", b)
    for p in paintings.paintings():
        if p.parent != b:
            p.unlink()
    (paintings.paint_dir() / ".hidden").unlink(missing_ok=True)
    assert [p.name for p in paintings.paintings()] == ["christmas_a.png"]
    assert paintings.remove("christmas_a") and paintings.paintings() == []   # gizlendi, dosya duruyor
    assert (b / "christmas_a.png").exists()
    (paintings.paint_dir() / ".hidden").unlink()


def _clip(dest: Path, name: str, color: str) -> "object":
    import subprocess
    from app import stock
    dest.mkdir(parents=True, exist_ok=True)
    p = dest / f"{name}.mp4"
    subprocess.run(["ffmpeg", "-y", "-f", "lavfi", "-i", f"color=c={color}:size=640x360:rate=30:duration=8",
                    "-pix_fmt", "yuv420p", str(p)], check=True, capture_output=True)
    return stock.StockItem(name, "video", p, 1.0)


def test_real_alpine_streets_for_christmas(pipe, monkeypatch, tmp_path):
    from app import stock
    from app.themes import SCENES
    asked = []

    def clips(queries, dest, used, rng, n=3, **k):
        asked.append(queries)
        assert k.get("require_words") and k.get("accept")      # Noel: ışık filtresi açık
        assert k.get("same_shoot") and "summer" in k.get("exclude_words", ())   # devamlılık + yaz elenir
        return [_clip(dest, f"r{i}", c) for i, c in enumerate(("white", "gray", "blue"))][:n]
    monkeypatch.setattr(stock, "available", lambda: True)
    monkeypatch.setattr(stock, "fetch_scene_clips", clips)
    monkeypatch.setattr(stock, "fetch_scene", lambda *a, **k: None)
    monkeypatch.setattr(stock, "fetch_photos", lambda *a, **k: [])
    monkeypatch.setattr(pipe, "SCENE_SHOT_SEC", 4.0)
    monkeypatch.setattr(pipe, "SCENE_SHOT_XFADE", 1.0)
    from app.themes import XMAS_VARIANTS
    assert any("fireplace" in q for q in XMAS_VARIANTS["room"]) and any("snow" in q for q in XMAS_VARIANTS["street"])
    # günlük: gerçek çekim (stok), tablo değil
    vid = pipe.create_daily(series_key="jazz", theme_key="christmas")
    assert (Path(pipe.db.video(vid)["video_path"]).parent / "visual.txt").read_text() == "scene"
    # uzun /noel: tablo olmadan da gerçek çekimle
    monkeypatch.setattr(pipe, "CONT_MIN_MIN", 1)
    monkeypatch.setattr(pipe, "CONT_MAX_MIN", 1)
    cid = pipe.create_christmas(new_tracks=1)
    c = pipe.db.video(cid)
    assert c["status"] == "pending" and "christmas" in c["title"].lower()
    assert media.duration(Path(c["video_path"])) >= 55 and asked[-1] in XMAS_VARIANTS.values()
    # oda seçeneği
    pipe.create_christmas(new_tracks=0, variant="room")
    assert asked[-1] == XMAS_VARIANTS["room"]
    # örnek: art arda, geçişli tek video
    f = pipe.christmas_samples(tmp_path / "s", "room", n=2)
    assert f is not None and media.duration(f) > 10
    # tabloya dönmek mümkün
    pipe.db.set_setting("xmas_visual", "painting")
    with pytest.raises(ValueError, match="tablo"):
        pipe.create_christmas()


def test_festive_filter_keeps_decorated_houses(tmp_path, monkeypatch):
    import random
    import subprocess
    from app import stock

    def vid(name, arr):
        Image.fromarray(arr).save(tmp_path / f"{name}.png")
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-loop", "1", "-i", str(tmp_path / f"{name}.png"), "-t", "4",
                        "-r", "30", "-pix_fmt", "yuv420p", str(tmp_path / f"{name}.mp4")], check=True)
        return tmp_path / f"{name}.mp4"
    lit = np.zeros((360, 640, 3), np.uint8)
    lit[..., 2] = 70                                            # gece; pencereler ve süs ışıkları
    for x, y in np.random.default_rng(2).integers(0, [640, 360], size=(120, 2)):
        lit[max(0, y - 3):y + 3, max(0, x - 3):x + 3] = (255, 210, 120)
    road = np.full((360, 640, 3), 150, np.uint8)
    assert stock.festive_score(vid("lit", lit)) >= stock.FESTIVE_MIN > stock.festive_score(vid("road", road))
    summer = lit.copy()
    summer[180:, :] = (60, 170, 70)                              # yemyeşil çimen/yaprak: yaz
    assert stock.festive_score(vid("summer", summer)) == 0.0

    files = {"1": tmp_path / "lit.mp4", "2": tmp_path / "road.mp4", "3": tmp_path / "lit.mp4"}

    def fake_get(path, params):
        return {"videos": [
            {"id": 1, "duration": 20, "url": "https://www.pexels.com/video/christmas-lights-on-houses-1/",
             "video_files": [{"link": "1"}]},
            {"id": 2, "duration": 20, "url": "https://www.pexels.com/video/christmas-road-in-snow-2/",
             "video_files": [{"link": "2"}]},
            {"id": 3, "duration": 20, "url": "https://www.pexels.com/video/mountain-road-at-night-3/",
             "video_files": [{"link": "3"}]}]}
    monkeypatch.setattr(stock, "available", lambda: True)
    monkeypatch.setattr(stock, "_get", fake_get)
    monkeypatch.setattr(stock, "_calm", lambda v: True)
    monkeypatch.setattr(stock, "_best_file", lambda files_: files_[0])
    monkeypatch.setattr(stock, "slow_factor", lambda f: 1.0)
    monkeypatch.setattr(stock, "_download", lambda url, out: (out.write_bytes(files[url].read_bytes()), out)[1])
    from app.themes import FESTIVE_WORDS
    got = stock.fetch_scene_clips(("christmas lights house night",), tmp_path / "dl", set(), random.Random(1), n=3,
                                  require_words=FESTIVE_WORDS,
                                  accept=lambda p: stock.festive_score(p) >= stock.FESTIVE_MIN)
    assert [g.provider_id for g in got] == ["v1"]   # ışıksız yol (v2) ve Noel kelimesi olmayan (v3) elendi


def test_same_shoot_first_and_similar_look_order(tmp_path):
    from app import stock
    vids = [{"id": 10, "user": {"id": "a"}}, {"id": 5000, "user": {"id": "b"}}, {"id": 5100, "user": {"id": "b"}},
            {"id": 5150, "user": {"id": "b"}}, {"id": 90000, "user": {"id": "c"}}]
    assert [v["id"] for v in stock._shoot_first(vids)][:3] == [5000, 5100, 5150]   # aynı çekim önce
    items = [_clip(tmp_path, "dark", "0x101030"), _clip(tmp_path, "bright", "0xf0f0f0"),
             _clip(tmp_path, "dark2", "0x151535")]
    assert [i.provider_id for i in stock.order_by_look(items)] == ["dark", "dark2", "bright"]
