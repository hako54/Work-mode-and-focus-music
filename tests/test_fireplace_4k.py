"""4K şömine: kaynak seçimi, sabit kamera/ışık puanı, 4K çıktı, yeniden kurma, deneme ayarları."""
import subprocess
from pathlib import Path

import pytest

from app import fireplace, main, media, profiles, stock
from app.config import CONFIG
from app.db import Database
from app.pipeline import Pipeline
from tests.test_pipeline import FakeMusic


@pytest.fixture(autouse=True)
def romantic(tmp_path):
    profiles.set_active("romantic")
    old = CONFIG.work_dir
    object.__setattr__(CONFIG, "work_dir", tmp_path / "work")
    yield
    object.__setattr__(CONFIG, "work_dir", old)
    profiles.set_active(None)


@pytest.fixture
def pipe(tmp_path, monkeypatch):
    monkeypatch.setattr("app.pipeline.get_provider", lambda: FakeMusic())
    return Pipeline(Database(tmp_path / "f.db"))


def _room(path: Path, size="1280x720", rate="24000/1001", secs=8, pan=False, dark=False, preset="ultrafast") -> Path:
    """Tuğla dokulu loş oda + titreyen ateş + ateş ışığının dalgalanması; istenirse kayan kamera ya da kapkara oda."""
    w, h = map(int, size.split("x"))
    room = "0x0a0806" if dark else "0x5a3f30"
    brick = "" if dark else f",drawgrid=w={w // 16}:h={h // 14}:t={max(2, w // 320)}:c=0x20140e"
    crop = f",scale={w * 5 // 4}:{h * 5 // 4},crop={w}:{h}:x='t*{w // 30}':y=0" if pan else ""
    fc = (f"[0]null{brick},eq=brightness='0.02*sin(t*9)':eval=frame{crop}[r];"
          f"[r][1]overlay={w * 2 // 5}:{h // 2},format=yuv420p[v]")
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"color=c={room}:size={size}:rate={rate}",
                    "-f", "lavfi", "-i", f"color=c=0xff7a18:size={w // 4}x{h // 4}:rate={rate},noise=alls=90:allf=t",
                    "-filter_complex", fc, "-map", "[v]", "-t", str(secs), "-c:v", "libx264", "-preset", preset,
                    str(path)], check=True)
    return path


def _width_fps(p: Path) -> str:
    return subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                           "stream=width,height,r_frame_rate", "-of", "csv=p=0", str(p)], capture_output=True,
                          text=True).stdout.strip()


def test_cinema_score_prefers_steady_lit_rooms(tmp_path):
    assert stock.cinema_score(_room(tmp_path / "ok.mp4")) >= stock.CINEMA_MIN
    assert stock.cinema_score(_room(tmp_path / "pan.mp4", pan=True)) == 0      # kayan kamera: döngüde sıçrar
    assert stock.cinema_score(_room(tmp_path / "dark.mp4", dark=True)) < stock.CINEMA_MIN


def _v(vid, url="cozy-fireplace", dur=30, widths=(1280, 3840)):
    return {"id": vid, "url": f"https://x/{url}-{vid}/", "duration": dur, "video_files": [
        {"file_type": "video/mp4", "width": w, "height": w * 9 // 16, "link": f"{vid}/{w}"} for w in widths]}


def test_fetch_uhd_checks_small_copy_then_downloads_4k(tmp_path, monkeypatch):
    vids = [_v(1), _v(2, widths=(1280, 1920)), _v(3, dur=9), _v(4, url="candle-fireplace"), _v(5), _v(6),
            _v(7, url="ai-generated-fireplace"), _v(8, url="beach")]
    monkeypatch.setattr(stock, "available", lambda: True)
    monkeypatch.setattr(stock, "_get", lambda *a, **k: {"videos": vids})
    got = []

    def dl(url, out):
        got.append(url)
        out.write_text(url)
        return out
    monkeypatch.setattr(stock, "_download", dl)
    monkeypatch.setattr(stock, "fireplace_framing", lambda p, **k: True)
    monkeypatch.setattr(stock, "cinema_score", lambda p: {"1": 0.5, "5": 0.9, "6": 0.1}[p.read_text().split("/")[0]])
    out = stock.fetch_uhd_fireplaces(("a", "b"), tmp_path, {"v99"}, 4, ("fireplace",), ("candle",))
    assert [i.provider_id for i in out] == ["v5", "v1"]                        # en güzeli önce; 6 yetersiz
    assert got == ["1/1280", "5/1280", "6/1280", "5/3840", "1/3840"]           # 4K yalnız seçilenlerde iner
    assert not list(tmp_path.glob("probe_*"))


def test_4k_video_end_to_end(pipe, tmp_path, monkeypatch):
    clip = _room(tmp_path / "uhd.mp4", size="3840x2160", secs=7)
    monkeypatch.setattr(stock, "fetch_uhd_fireplaces",
                        lambda q, dest, used, n, *a, **k: [stock.StockItem("v1", "video", clip)])
    monkeypatch.setattr(fireplace, "bed_kind", lambda: "real")
    vid = pipe.create_fireplace_long(minutes=1)
    v = pipe.db.video(vid)
    out = Path(v["video_path"])
    assert _width_fps(out) == "3840,2160,24000/1001" and media.duration(out) >= 55
    assert out.parent == CONFIG.work_dir                                       # kalıcı diski doldurmaz
    assert "4K" in v["title"] and len(v["title"]) <= 100
    assert not pipe.db.children(vid)                                           # Short üretilmez
    out.unlink()                                                               # bot yeniden başladı
    pipe.ensure_rendered(pipe.db.video(vid))
    assert _width_fps(out) == "3840,2160,24000/1001"
    pipe.reject(vid)
    assert not out.exists() and not (CONFIG.media_dir / f"video_{vid}" / "loop_src.mp4").exists()


def test_texts_rotate_and_fit(pipe):
    seen = []
    for _ in pipe.FIRE_TEXTS:
        title, head, _intro = pipe._fire_text("2 Hours 45 Min", " 4K")
        pipe.db.add_video(kind="compilation", title=title, status="published", style_key="x")
        assert len(title) <= 100 and "2 Hours 45 Min" in title and len(head) <= 22
        seen.append((title, head))
    assert len(set(seen)) == len(pipe.FIRE_TEXTS)
    assert pipe._fire_text("2 Hours 45 Min", " 4K")[0] == seen[0][0]           # en uzun süredir kullanılmayan


def test_housekeeping_keeps_pending_4k_only(pipe):
    CONFIG.work_dir.mkdir(parents=True)
    a = pipe.db.add_video(kind="compilation", status="pending", style_key="x")
    b = pipe.db.add_video(kind="compilation", status="published", style_key="x")
    for i in (a, b):
        pipe._work_file(i).write_text("x")
    pipe.housekeeping()
    assert pipe._work_file(a).exists() and not pipe._work_file(b).exists()


def test_only_the_used_scene_leaves_the_pool(pipe, tmp_path, monkeypatch):
    base = _room(tmp_path / "s.mp4", size="640x360", secs=7)
    asked = []

    def fetch(q, dest, used, n, *a, **k):
        asked.append(set(used))
        dest.mkdir(parents=True, exist_ok=True)
        out = []
        for pid in [p for p in ("v1", "v2", "v3") if p not in used][:n]:
            f = dest / f"{pid}.mp4"
            f.write_bytes(base.read_bytes() + pid.encode())
            out.append(stock.StockItem(pid, "video", f))
        return out
    monkeypatch.setattr(stock, "fetch_uhd_fireplaces", fetch)
    monkeypatch.setattr(fireplace, "is_uhd", lambda p: True)
    monkeypatch.setattr(fireplace, "UHD", (640, 360))
    used = lambda: {r["provider_id"] for r in pipe.db.query("SELECT provider_id FROM stock_used")}  # noqa: E731
    pipe.fire_samples(tmp_path / "a", n=2)
    assert used() == set()                                     # göstermek harcamaz
    pipe.fire_samples(tmp_path / "b", n=2)
    assert asked[-1] == {"v1", "v2"}                           # ikinci istek başka sahneler getirir
    pipe.fire_samples(tmp_path / "c", n=2)                     # hepsi gösterildi: baştan
    pipe.choose_fireplace(2)
    pipe.create_fireplace_long(minutes=1)
    assert used() == {"v2"}


def test_published_scene_is_recognised_without_a_record(pipe, tmp_path, monkeypatch):
    a, b = _room(tmp_path / "a.mp4", secs=7), _room(tmp_path / "b.mp4", secs=7, pan=True)

    def fetch(q, dest, used, n, *x, **k):
        dest.mkdir(parents=True, exist_ok=True)
        out = []
        for pid, src in (("v1", a), ("v2", b)):
            if pid not in used:
                (dest / f"{pid}.mp4").write_bytes(src.read_bytes())
                out.append(stock.StockItem(pid, "video", dest / f"{pid}.mp4"))
        return out[:n]
    monkeypatch.setattr(stock, "fetch_uhd_fireplaces", fetch)
    pipe.create_fireplace_long(minutes=1)                      # v1 kullanıldı
    with pipe.db.tx() as c:
        c.execute("DELETE FROM stock_used")                    # kaydı silinmiş olsa bile
    assert [c["pid"] for c in pipe.fire_clips(tmp_path / "s", n=2)] == ["v2"]
    assert [r["provider_id"] for r in pipe.db.query("SELECT provider_id FROM stock_used")] == ["v1"]


def test_free_unused_samples_once(pipe):
    with pipe.db.tx() as c:
        for pid, theme, at in (("v1", "fireplace_hd", "2026-12-20T10:00:00+00:00"),
                               ("v2", "fireplace_hd", "2026-12-26T10:30:00+00:00"), ("v3", "rain", "2026-12-26T10:30:00")):
            c.execute("INSERT INTO stock_used(provider_id, theme, used_at) VALUES (?, ?, ?)", (pid, theme, at))
    main.free_unused_samples(pipe.db)
    assert {r["provider_id"] for r in pipe.db.query("SELECT provider_id FROM stock_used")} == {"v1", "v3"}


def test_trial_settings_applied_once(pipe):
    main.apply_trial_settings(pipe.db)
    assert [pipe.db.get_setting(k) for k in ("paused", "make_shorts", "auto_approve_hours")] == ["1", "0", "0"]
    pipe.db.set_setting("paused", "0")
    main.apply_trial_settings(pipe.db)
    assert pipe.db.get_setting("paused") == "0"                                # sonradan yapılan değişiklik ezilmez
