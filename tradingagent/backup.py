"""Dagelijkse back-up van de database en de geleerde parameters.

Alles wat de Review Agent leert staat in data/trading.db en data/strategy_params.json.
Eén keer per dag (in je eigen tijdzone) maakt de bot een kopie, standaard in iCloud Drive
(map "TradingAgent-backup") zodat een kapotte Mac je leergeschiedenis niet kost.
Lukt iCloud niet, dan komt de back-up in data/backups. De laatste `keep` dagen blijven bewaard.
"""
from __future__ import annotations

import logging
import shutil
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path

from .config import Config, tzinfo_from

log = logging.getLogger(__name__)
ICLOUD = Path.home() / "Library" / "Mobile Documents" / "com~apple~CloudDocs"


def backup_dir(cfg: Config) -> Path:
    if cfg.backup.dir:
        return Path(cfg.backup.dir).expanduser()
    from .config import base_asset
    asset = base_asset(cfg.exchange.symbol)
    sub = "" if asset == "BTC" else asset          # ETH-bot: eigen submap, zodat de bestanden niet botsen
    if ICLOUD.is_dir():
        return ICLOUD / "TradingAgent-backup" / sub
    return Path(cfg.data_dir) / "backups"


def make_backup(cfg: Config, now_ms: int | None = None, target: Path | None = None) -> Path:
    """Consistente kopie via de SQLite backup-API (veilig terwijl de bot schrijft)."""
    now_ms = now_ms or int(time.time() * 1000)
    day = datetime.fromtimestamp(now_ms / 1000, tz=tzinfo_from(cfg.schedule.timezone)).date().isoformat()
    d = target or backup_dir(cfg)
    d.mkdir(parents=True, exist_ok=True)
    dst = d / f"trading-{day}.db"
    tmp = d / f".trading-{day}.db.tmp"
    src = sqlite3.connect(f"file:{cfg.db_path}?mode=ro", uri=True, timeout=30)
    try:
        out = sqlite3.connect(tmp)
        try:
            src.backup(out)
        finally:
            out.close()
    finally:
        src.close()
    tmp.replace(dst)
    if Path(cfg.params_path).exists():
        shutil.copy2(cfg.params_path, d / f"strategy_params-{day}.json")
    _prune(d, cfg.backup.keep)
    return dst


def _prune(d: Path, keep: int) -> None:
    for pattern in ("trading-*.db", "strategy_params-*.json"):
        files = sorted(d.glob(pattern))
        for f in files[:-keep] if keep > 0 else []:
            f.unlink(missing_ok=True)


class BackupService:
    """Start één keer per dag (op de achtergrond) een back-up; blokkeert de bot nooit."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.tz = tzinfo_from(cfg.schedule.timezone)
        self._done_day = None
        self._thread: threading.Thread | None = None
        self.last_path: Path | None = None

    def _run(self, now_ms: int) -> None:
        try:
            self.last_path = make_backup(self.cfg, now_ms)
            log.info("Back-up gemaakt: %s", self.last_path)
        except Exception as e:
            fallback = Path(self.cfg.data_dir) / "backups"
            log.warning("Back-up naar %s mislukt (%s), nu naar %s", backup_dir(self.cfg), e, fallback)
            try:
                self.last_path = make_backup(self.cfg, now_ms, target=fallback)
            except Exception:
                log.exception("Back-up mislukt")
                self._done_day = None   # volgende cyclus opnieuw proberen

    def maybe_run(self, now_ms: int | None = None) -> bool:
        if not self.cfg.backup.enabled or not Path(self.cfg.db_path).exists():
            return False
        now_ms = now_ms or int(time.time() * 1000)
        day = datetime.fromtimestamp(now_ms / 1000, tz=self.tz).date()
        if day == self._done_day or (self._thread and self._thread.is_alive()):
            return False
        self._done_day = day
        self._thread = threading.Thread(target=self._run, args=(now_ms,), daemon=True, name="backup")
        self._thread.start()
        return True
