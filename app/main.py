"""Giriş noktası: `python -m app.main`"""
from __future__ import annotations

import logging
import sys
from logging.handlers import RotatingFileHandler

from .config import CONFIG


def setup_logging() -> None:
    CONFIG.data_dir.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for h in (logging.StreamHandler(sys.stdout),
              RotatingFileHandler(CONFIG.log_path, maxBytes=2_000_000, backupCount=3)):
        h.setFormatter(fmt)
        root.addHandler(h)
    for noisy in ("httpx", "googleapiclient.discovery_cache", "apscheduler"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def apply_trial_settings(db) -> None:
    """Patronun onayladığı 4 haftalık deneme (28.12.2026-24.01.2027), bir kez uygulanır: otomatik üretim ve
    Short kapalı, cevapsız video kendiliğinden yayınlanmaz. Telegram'dan /devam ve /ayar ile geri alınabilir."""
    from . import profiles
    if profiles.current().key != "romantic" or db.get_setting("trial_2026_12") == "1":
        return
    for key, value in (("paused", "1"), ("make_shorts", "0"), ("auto_approve_hours", "0"),
                       ("fire_hd_choice", ""), ("trial_2026_12", "1")):
        db.set_setting(key, value)


def free_unused_samples(db) -> None:
    """26.12.2026'daki ilk 4K sürüm, gösterilip seçilmeyen sahneleri de kullanıldı saymıştı: bir kez geri al."""
    if db.get_setting("fire_pool_fixed") == "1":
        return
    with db.tx() as c:
        c.execute("DELETE FROM stock_used WHERE theme = 'fireplace_hd' AND used_at >= '2026-12-26'")
    db.set_setting("fire_pool_fixed", "1")


def main() -> None:
    setup_logging()
    log = logging.getLogger("main")
    if not CONFIG.telegram_token:
        log.error("TELEGRAM_BOT_TOKEN tanımlı değil")
        sys.exit(1)
    if not CONFIG.admin_ids:
        log.warning("TELEGRAM_ADMIN_IDS boş: bota /start yazın, ID'nizi öğrenip bu değişkene ekleyin")

    from .bot import Bot
    from .db import Database

    db = Database(CONFIG.db_path)
    apply_trial_settings(db)
    free_unused_samples(db)
    Bot(db).run()


if __name__ == "__main__":
    main()
